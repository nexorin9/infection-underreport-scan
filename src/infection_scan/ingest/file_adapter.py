"""入站②：检验科 xlsx / csv / .xls 文件投递 adapter。

院感科最现实的拿料方式是检验科每天导一份病原学阳性回报，丢进一个约定好的
投递目录（``$infection_scan_inbox``）。本模块扫描该目录，把三种文件形态
（xlsx / csv / .xls）读成**同一个**内部结构 ``CaseRecord``，与只读视图路
（id 21）、集成平台接口路（id 23）产出同一份契约，供一致性对拍（id 5）。

**按内容嗅探判型，不看扩展名**：院内老系统导出的「Excel 97-2003」里有相当
一部分其实是 HTML 表格（扩展名 .xls、内容是文本），也有把 xlsx 改名成 .csv
的。只信扩展名会把好文件判成坏文件、把坏文件当好文件读进来。

**失败路径**（稳定错误码；出错不静默、不猜）：

===========================  ==============================  =========================
失败                          错误码                          处理
===========================  ==============================  =========================
投递目录不存在                 ``FILE_INBOX_NOT_FOUND``        整批挂起，可重投
文件读不出来                   ``FILE_UNREADABLE``            跳过该文件，其他文件照常
编码探测全部失败                ``FILE_ENCODING_ERROR``        整批拒收 + 第 N 行第 M 列
无法解析（坏文件）              ``FILE_UNREADABLE``            整批拒收
缺少期望列                    ``FILE_MISSING_COLUMN``        **整批拒收** + 期望/实际列对照
空值脏行                      ``FILE_EMPTY_ROW``             进待人工处理清单
必填单元格缺失                 ``FILE_MISSING_VALUE``         进待人工处理清单
重复行                        ``FILE_DUPLICATE_ROW``         去重并记去重条数
日期非法 / 换算越界             ``FILE_BAD_DATE``              进待人工处理清单
未知文件形态                  ``FILE_UNSUPPORTED_FORMAT``    提示另存为 xlsx / csv
旧版 .xls 缺读取器             ``FILE_LEGACY_XLS_READER_MISSING``  提示装 xlrd 或另存 xlsx
===========================  ==============================  =========================

**去重口径**：业务键是「标本号 + 病原体名称 + 送检日期」，标识一份
标本-病原体报告。同一业务键下**药物名不同**的各行是药敏明细（展开进
``susceptibility``），不是重复行；只有业务键与药物名都相同的行才是真重复行
（``FILE_DUPLICATE_ROW``）。这条口径与只读视图路（``db_adapter``）逐字段一致。
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import logging
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from openpyxl import load_workbook

from ..config import Config
from ..normalize import (
    EXPECTED_COLUMNS,
    CaseRecord,
    IngestErrorCode,
    IngestIssue,
)
from .normalize import (
    NormalizeErrorCode,
    RawCaseContext,
    RawCultureRow,
    normalize_records,
)

LOGGER = logging.getLogger(__name__)

#: 文本形态的编码探测顺序（按院内投递文件的常见编码排序）
ENCODING_PROBE_ORDER: tuple[str, ...] = ("utf-8-sig", "gbk", "gb18030")

#: 本院检验科回报单的期望列（与 normalize.EXPECTED_COLUMNS 同源，缺一即整批拒收）
EXPECTED_DELIVERY_COLUMNS: tuple[str, ...] = EXPECTED_COLUMNS


class DeliveryKind:
    """投递目录里一份文件的**种类**（按列名判型，不看文件名）。

    院内真实的投递目录不是一个文件，而是一堆文件：检验科丢培养回报单，
    护理部丢体温单，HIS 侧丢诊断 / 手术 / 抗菌药物导出。只读视图路一次读齐
    五张视图，文件投递路就得按**同样的口径**把五类文件读齐，否则两路产出的
    ``CaseRecord`` 永远对不上（上下文四组要素在文件路会全部落「未取到」，
    判定层只能判不可判）。
    """

    CULTURE = "culture"
    DIAGNOSIS = "diagnosis"
    OPERATION = "operation"
    ANTIBIOTIC = "antibiotic"
    TEMPERATURE = "temperature"
    UNKNOWN = "unknown"


#: 判型表：特征列（命中任一即判型）+ 必填列（缺一即拒收该文件）
DELIVERY_KINDS: tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...] = (
    (DeliveryKind.CULTURE, ("病原体名称",), EXPECTED_DELIVERY_COLUMNS),
    (DeliveryKind.DIAGNOSIS, ("诊断名称",), ("住院号", "住院次数", "诊断名称")),
    (DeliveryKind.OPERATION, ("手术名称",), ("住院号", "住院次数", "手术名称")),
    (DeliveryKind.ANTIBIOTIC, ("药品名称",), ("住院号", "住院次数", "药品名称")),
    (
        DeliveryKind.TEMPERATURE,
        ("测量时间", "体温值"),
        ("住院号", "住院次数", "测量时间", "体温值"),
    ),
)

#: 种类 → 必填列
KIND_REQUIRED_COLUMNS: Mapping[str, tuple[str, ...]] = {
    kind: required for kind, _signature, required in DELIVERY_KINDS
}

#: 种类 → ``RawCaseContext`` 上的字段名（与只读视图路逐字段一致）
KIND_FIELD_NAME: Mapping[str, str] = {
    DeliveryKind.DIAGNOSIS: "diagnosis",
    DeliveryKind.OPERATION: "operation",
    DeliveryKind.ANTIBIOTIC: "antibiotic_order",
    DeliveryKind.TEMPERATURE: "temperature",
}

#: 种类 → 规范来源名（与只读视图路同名：跨载体对拍与界面显示都认这套名字）
KIND_SOURCE_NAME: Mapping[str, str] = {
    DeliveryKind.DIAGNOSIS: "HIS_诊断视图",
    DeliveryKind.OPERATION: "HIS_手术视图",
    DeliveryKind.ANTIBIOTIC: "HIS_抗菌药物医嘱视图",
    DeliveryKind.TEMPERATURE: "护理_体温视图",
}

#: 上下文种类的固定顺序（与只读视图路的视图顺序一致，保证来源清单顺序稳定）
CONTEXT_KINDS: tuple[str, ...] = (
    DeliveryKind.DIAGNOSIS,
    DeliveryKind.OPERATION,
    DeliveryKind.ANTIBIOTIC,
    DeliveryKind.TEMPERATURE,
)


def classify_delivery(columns: Iterable[str]) -> str:
    """按列名判投递文件的种类。

    只信**列名**不��文件名：检验科每天的文件名都不一样（``回报单_0117.xlsx``
    / ``阳性培养_周报.csv``），按文件名判型等于没判。
    """

    names = set(columns)
    for kind, signature, _required in DELIVERY_KINDS:
        if any(name in names for name in signature):
            return kind
    return DeliveryKind.UNKNOWN


def build_context_entry(kind: str, row: Mapping[str, Any]) -> dict[str, Any]:
    """把一行翻译成上下文条目。

    键集与只读视图路（``db_adapter._build_records``）**逐字段一致**：多一个
    少一个键，三路对拍就会红。空列统一成 ``None``（可选列）或 ``""``（必填
    文本列），与视图路同一口径。
    """

    if kind == DeliveryKind.DIAGNOSIS:
        entry: dict[str, Any] = {
            "name": _text(row.get("诊断名称")),
            "code": _opt_text(row.get("诊断编码")),
            "time": _opt_text(row.get("诊断时间")),
            "dept": _text(row.get("科室编码")),
        }
        # 「诊断类别」是可选列：文件里有才带，没有就不带（键集与只读视图路
        # 逐字段一致——两边都没有这一列时都不出现 category 键）。
        category = _text(row.get("诊断类别"))
        if category:
            entry["category"] = category
        return entry
    if kind == DeliveryKind.OPERATION:
        return {
            "name": _text(row.get("手术名称")),
            "code": _opt_text(row.get("手术编码")),
            "time": _opt_text(row.get("手术时间")),
            "incision_type": _opt_text(row.get("切口类型")),
            "dept": _text(row.get("科室编码")),
        }
    if kind == DeliveryKind.ANTIBIOTIC:
        return {
            "name": _text(row.get("药品名称")),
            "start": _opt_text(row.get("开始时间")),
            "stop": _opt_text(row.get("停嘱时间")),
            "status": _text(row.get("医嘱状态")),
            "dept": _text(row.get("科室编码")),
        }
    if kind == DeliveryKind.TEMPERATURE:
        return {
            "time": _time_text(row.get("测量时间")),
            "value": row.get("体温值"),
            "dept": _text(row.get("科室编码")),
        }
    raise ValueError(f"未知的投递文件种类：{kind!r}")

#: 一行构成一条病例事实所必需的列
REQUIRED_CELLS: tuple[str, ...] = ("标本号", "病原体名称", "住院号", "住院次数")

#: Excel 1900 日期系统基准（Excel 把 1900-01-01 当作第 2 天，故基准取 1899-12-30）
_EXCEL_EPOCH = dt.date(1899, 12, 30)
#: Excel 序列号的合法取值上限（9999-12-31）
_EXCEL_SERIAL_MAX = 2958465
#: 日期合理区间：换算结果落此区间外即判脏值（不替检验科猜真实日期）
DATE_WINDOW_MIN = dt.date(1900, 1, 1)
DATE_WINDOW_MAX = dt.date(2100, 12, 31)

#: 表头探测的扫描行数上限
HEADER_SCAN_ROWS = 12

#: 会被当作投递文件读取的扩展名
HANDLED_SUFFIXES: frozenset[str] = frozenset(
    {".xlsx", ".xlsm", ".xls", ".csv", ".tsv", ".htm", ".html"}
)
#: 看着像数据、但本轮不支持的扩展名 → 明确报错，不静默跳过
REPORTED_SUFFIXES: frozenset[str] = frozenset({".txt", ".dat", ".log"})

#: 文件魔数
_ZIP_MAGIC = b"PK\x03\x04"
_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"

#: HTML 头部声明的字符集
_CHARSET_RE = re.compile(rb"charset\s*=\s*[\"']?\s*([A-Za-z0-9_\-]+)", re.IGNORECASE)


# ---------------------------------------------------------------------------
# 错误码与异常
# ---------------------------------------------------------------------------


class FileErrorCode:
    """文件投递路径的稳定错误码（界面告警文案与 docs/error-codes.md 同源）。"""

    FILE_NOT_FOUND = IngestErrorCode.FILE_NOT_FOUND
    FILE_UNREADABLE = IngestErrorCode.FILE_UNREADABLE
    FILE_ENCODING_ERROR = IngestErrorCode.FILE_ENCODING_ERROR
    FILE_MISSING_COLUMN = IngestErrorCode.FILE_MISSING_COLUMN
    FILE_EMPTY_ROW = IngestErrorCode.FILE_EMPTY_ROW
    FILE_MISSING_VALUE = IngestErrorCode.FILE_MISSING_VALUE
    FILE_DUPLICATE_ROW = IngestErrorCode.FILE_DUPLICATE_ROW
    FILE_BAD_DATE = IngestErrorCode.FILE_BAD_DATE
    FILE_BAD_ROW_TYPE = IngestErrorCode.FILE_BAD_ROW_TYPE
    FILE_INBOX_NOT_FOUND = "FILE_INBOX_NOT_FOUND"
    FILE_UNSUPPORTED_FORMAT = "FILE_UNSUPPORTED_FORMAT"
    FILE_LEGACY_XLS_READER_MISSING = "FILE_LEGACY_XLS_READER_MISSING"


#: 各类失败的院方可执行建议（doctor 自检与界面告警共用）
HINTS: Mapping[str, str] = {
    FileErrorCode.FILE_INBOX_NOT_FOUND: "确认 INFECTION_SCAN_INBOX 指向的投递目录存在且可读；确认后重投本批",
    FileErrorCode.FILE_NOT_FOUND: "确认检验科投递的文件名与路径；确认后重投",
    FileErrorCode.FILE_UNREADABLE: "让检验科重新导出该文件；本产品不做损坏文件的部分读取",
    FileErrorCode.FILE_ENCODING_ERROR: "让检验科另存为 UTF-8 或 GB18030 的 xlsx / csv 后重新投递",
    FileErrorCode.FILE_MISSING_COLUMN: "让检验科按「期望列」补齐表头后重新导出（不要改列名，本产品不按位置猜列）",
    FileErrorCode.FILE_EMPTY_ROW: "删除该空行后重新投递",
    FileErrorCode.FILE_MISSING_VALUE: "在源文件的该行该列补上取值后重新投递",
    FileErrorCode.FILE_DUPLICATE_ROW: "删除重复行后重新投递；本产品已按业务键去重，不会重复入库",
    FileErrorCode.FILE_BAD_DATE: "核对源文件的日期列；日期须落在 1900-01-01 ~ 2100-12-31 之间",
    FileErrorCode.FILE_UNSUPPORTED_FORMAT: "让检验科把该文件另存为 xlsx 或 csv 后投递",
    FileErrorCode.FILE_LEGACY_XLS_READER_MISSING: "在部署环境安装 xlrd（pip install xlrd），或让检验科另存为 xlsx",
}


class FileAdapterError(RuntimeError):
    """一条文件投递失败：稳定错误码 + 载体 + 行列坐标 + 修复建议。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        source: str = "",
        row: int | None = None,
        column: str | None = None,
        hint: str = "",
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.source = source
        self.row = row
        self.column = column
        self.hint = hint
        self.retryable = retryable

    def as_issue(self) -> IngestIssue:
        """转成统一的摄入问题登记结构（供待人工处理清单落地）。"""

        parts = [self.code, self.source or "投递文件", self.message]
        if self.hint:
            parts.append(f"建议：{self.hint}")
        return IngestIssue(
            error_code=self.code,
            source=self.source or "投递文件",
            row=self.row,
            column=self.column,
            detail="｜".join(part for part in parts if part),
            retryable=self.retryable,
        )


# ---------------------------------------------------------------------------
# 原始表：把三种文件形态读成统一的「行 + 行号」
# ---------------------------------------------------------------------------


class FileFormat:
    """投递文件的实际形态（按内容嗅探判定，与扩展名无关）。"""

    XLSX = "xlsx"
    CSV = "csv"
    HTML_TABLE = "html_table"
    LEGACY_XLS = "legacy_xls"


@dataclass(frozen=True)
class RawTable:
    """一个文件解析出的原始行（尚未做表头摊平与列名校验）。"""

    rows: list[list[Any]]
    row_numbers: list[int]
    format: str
    encoding: str = ""


def _text(value: Any) -> str:
    """单元格取文本；空值统一成空串。"""

    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _opt_text(value: Any) -> str | None:
    """可选文本列：空值统一成 ``None``（与只读视图路同一口径）。"""

    return _text(value) or None


def _time_text(value: Any) -> str | None:
    """时间列取值：日期 / 时间对象转 ISO 文本，文本原样，空值 ``None``。

    Excel 单元格里存的是**日期对象**，CSV 里是**文本**；两条路径必须落到
    同一个字符串上，否则文件投递路与只读视图路对拍时上下文条目的时间字段
    逐条不等。ISO 文本（``2026-01-31`` / ``2026-02-01T15:00:00``）正是
    视图导出 CSV 里的写法。
    """

    if value is None:
        return None
    if isinstance(value, (dt.datetime, dt.date)):
        return value.isoformat()
    return _text(value) or None


def _is_blank_row(row: Sequence[Any]) -> bool:
    return all(_text(cell) == "" for cell in row)


def _trim_trailing_blank_rows(table: RawTable) -> RawTable:
    """去掉尾部整片空行（Excel 里常被样式撑出来的空行不算脏行）。"""

    rows = list(table.rows)
    numbers = list(table.row_numbers)
    while rows and _is_blank_row(rows[-1]):
        rows.pop()
        numbers.pop()
    return RawTable(rows=rows, row_numbers=numbers, format=table.format, encoding=table.encoding)


def sniff_format(raw: bytes) -> str:
    """按**内容**判定文件形态：xlsx / 旧版 xls / HTML 表格 / CSV。"""

    if raw.startswith(_ZIP_MAGIC):
        return FileFormat.XLSX
    if raw.startswith(_OLE2_MAGIC):
        return FileFormat.LEGACY_XLS
    head = raw[:512].lstrip()
    if head[:1] == b"<":
        return FileFormat.HTML_TABLE
    return FileFormat.CSV


def _declared_charset(raw: bytes) -> str:
    """取 HTML 头部声明的字符集（找不到返回空串）。"""

    match = _CHARSET_RE.search(raw[:4096])
    if not match:
        return ""
    charset = match.group(1).decode("ascii", "ignore").strip().lower()
    if charset in ("utf8", "utf-8"):
        return "utf-8-sig"
    if charset in ("gb2312", "gb_2312-80"):
        return "gbk"
    return charset


def decode_bytes(raw: bytes, *, source: str, declared_encoding: str = "") -> tuple[str, str]:
    """按 utf-8-sig → gbk → gb18030 顺序探测解码。

    全部失败 → ``FILE_ENCODING_ERROR``，并把出错字节在源文件里的位置换算成
    「第 N 行第 M 列」，院方拿着这个坐标去源文件里改。

    :returns: (文本, 实际使用的编码名)
    """

    candidates: list[str] = []
    if declared_encoding:
        candidates.append(declared_encoding)
    candidates.extend(enc for enc in ENCODING_PROBE_ORDER if enc not in candidates)

    last_error: UnicodeDecodeError | None = None
    for encoding in candidates:
        try:
            return raw.decode(encoding), encoding
        except UnicodeDecodeError as exc:
            last_error = exc

    offset = last_error.start if last_error is not None else 0
    line, column = _byte_offset_to_line_col(raw, offset)
    raise FileAdapterError(
        FileErrorCode.FILE_ENCODING_ERROR,
        (
            f"文件编码无法识别（已依次尝试 {'、'.join(candidates)}）："
            f"第 {line} 行第 {column} 列的字节不是合法编码"
        ),
        source=source,
        row=line,
        column=str(column),
        hint=HINTS[FileErrorCode.FILE_ENCODING_ERROR],
    )


def _byte_offset_to_line_col(raw: bytes, offset: int) -> tuple[int, int]:
    """把字节偏移换算成 (行号, 列号)，均从 1 起算。"""

    offset = max(0, min(offset, len(raw)))
    line = raw.count(b"\n", 0, offset) + 1
    last_newline = raw.rfind(b"\n", 0, offset)
    column = offset - last_newline if last_newline >= 0 else offset + 1
    return line, column


def _expand_merged_cells(worksheet: Any) -> None:
    """把合并区域的左上角值铺满整个区域，使多表头可按列取到。

    openpyxl 里合并区域内的非左上角单元格是只读的 ``MergedCell``，
    因此先记录取值 → 解除合并 → 再逐格写回。
    """

    pending: list[tuple[Any, Any]] = []
    for merged in list(worksheet.merged_cells.ranges):
        top_left = worksheet.cell(row=merged.min_row, column=merged.min_col).value
        pending.append((merged, top_left))
    for merged, _ in pending:
        worksheet.unmerge_cells(str(merged))
    for merged, top_left in pending:
        if top_left is None:
            continue
        for row in range(merged.min_row, merged.max_row + 1):
            for col in range(merged.min_col, merged.max_col + 1):
                worksheet.cell(row=row, column=col).value = top_left


def _read_xlsx(raw: bytes, source: str) -> RawTable:
    """读 xlsx：铺平合并单元格 → 逐行取原始值（行号 = 工作表行号）。"""

    try:
        workbook = load_workbook(io.BytesIO(raw), data_only=True)
    except Exception as exc:  # noqa: BLE001 - 统一转成稳定错误码
        raise FileAdapterError(
            FileErrorCode.FILE_UNREADABLE,
            f"xlsx 无法解析：{type(exc).__name__}: {exc}"[:200],
            source=source,
            hint=HINTS[FileErrorCode.FILE_UNREADABLE],
        ) from exc
    try:
        worksheet = workbook.active
        _expand_merged_cells(worksheet)
        rows: list[list[Any]] = []
        row_numbers: list[int] = []
        for row_idx in range(1, worksheet.max_row + 1):
            values = [
                worksheet.cell(row=row_idx, column=col).value
                for col in range(1, worksheet.max_column + 1)
            ]
            rows.append(values)
            row_numbers.append(row_idx)
        return _trim_trailing_blank_rows(
            RawTable(rows=rows, row_numbers=row_numbers, format=FileFormat.XLSX)
        )
    finally:
        workbook.close()


def _read_csv(raw: bytes, source: str) -> RawTable:
    """读 csv / tsv：先按编码探测解码，再用 csv 模块切行。"""

    text, encoding = decode_bytes(raw, source=source)
    delimiter = "\t" if source.lower().endswith(".tsv") else ","
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    rows: list[list[Any]] = []
    row_numbers: list[int] = []
    for record in reader:
        rows.append(list(record))
        row_numbers.append(reader.line_num)
    return _trim_trailing_blank_rows(
        RawTable(rows=rows, row_numbers=row_numbers, format=FileFormat.CSV, encoding=encoding)
    )


class _HtmlTableParser(HTMLParser):
    """把 HTML 表格拍平成「行 → 单元格文本」。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[list[str]] = []
        self._row: list[str] | None = None
        self._cell: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "tr":
            self._row = []
        elif tag in ("td", "th"):
            self._cell = []

    def handle_endtag(self, tag: str) -> None:
        if tag in ("td", "th") and self._row is not None and self._cell is not None:
            self._row.append("".join(self._cell).strip())
            self._cell = None
        elif tag == "tr" and self._row is not None:
            self.rows.append(self._row)
            self._row = None

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.append(data)


#: HTML 表格里真正会被当标签解析的标签名
_HTML_KNOWN_TAGS: frozenset[str] = frozenset(
    {
        "html", "head", "meta", "title", "body", "table", "thead", "tbody", "tfoot",
        "tr", "td", "th", "p", "br", "div", "span", "b", "i", "u", "em", "strong",
        "font", "style", "script", "xml", "col", "colgroup", "caption", "a", "img",
    }
)
#: 「<」后跟一个看起来像标签名的片段
_HTML_TAG_LIKE_RE = re.compile(r"<\s*/?\s*([A-Za-z][A-Za-z0-9]*)")


def _escape_stray_lt(text: str) -> str:
    """把**不是**已知标签的 ``<`` 转义成 ``&lt;``。

    院内导出的表格里，单元格文本可能是 ``<SPECIMEN_NO_0001>`` 这种带尖括号
    的占位串。HTML 解析器会把它当成一个未知标签，从而把整段文字吃掉 ——
    表现出来就是「标本号列全是空的」。这里先把它们转义，解析器再按实体还原。
    """

    def _replace(match: re.Match[str]) -> str:
        name = match.group(1).lower()
        if name in _HTML_KNOWN_TAGS:
            return match.group(0)
        return "&lt;" + match.group(0)[1:]

    return _HTML_TAG_LIKE_RE.sub(_replace, text)



def _read_html_table(raw: bytes, source: str) -> RawTable:
    """读 HTML 表格（老系统「Excel 97-2003」的实际内容）。"""

    text, encoding = decode_bytes(raw, source=source, declared_encoding=_declared_charset(raw))
    parser = _HtmlTableParser()
    try:
        parser.feed(_escape_stray_lt(text))
        parser.close()
    except Exception as exc:  # noqa: BLE001 - 统一转成稳定错误码
        raise FileAdapterError(
            FileErrorCode.FILE_UNREADABLE,
            f"HTML 表格无法解析：{type(exc).__name__}: {exc}"[:200],
            source=source,
            hint=HINTS[FileErrorCode.FILE_UNREADABLE],
        ) from exc
    rows = [list(row) for row in parser.rows]
    row_numbers = list(range(1, len(rows) + 1))
    return _trim_trailing_blank_rows(
        RawTable(
            rows=rows,
            row_numbers=row_numbers,
            format=FileFormat.HTML_TABLE,
            encoding=encoding,
        )
    )


def _read_legacy_xls(raw: bytes, source: str) -> RawTable:
    """读真正的 BIFF 格式 .xls。

    需要 ``xlrd``（未随本产品默认安装）。**缺读取器不静默降级**：明确报
    ``FILE_LEGACY_XLS_READER_MISSING``，并给出「装 xlrd」与「另存为 xlsx」
    两条可执行动作。
    """

    try:
        import xlrd  # type: ignore[import-untyped]
    except ImportError as exc:
        raise FileAdapterError(
            FileErrorCode.FILE_LEGACY_XLS_READER_MISSING,
            "旧版 .xls（BIFF）需要 xlrd 读取器，当前环境未安装",
            source=source,
            hint=HINTS[FileErrorCode.FILE_LEGACY_XLS_READER_MISSING],
        ) from exc

    try:
        book = xlrd.open_workbook(file_contents=raw)
        sheet = book.sheet_by_index(0)
    except Exception as exc:  # noqa: BLE001 - 统一转成稳定错误码
        raise FileAdapterError(
            FileErrorCode.FILE_UNREADABLE,
            f"旧版 .xls 无法解析：{type(exc).__name__}: {exc}"[:200],
            source=source,
            hint=HINTS[FileErrorCode.FILE_UNREADABLE],
        ) from exc

    rows: list[list[Any]] = []
    for row_idx in range(sheet.nrows):
        row: list[Any] = []
        for col_idx in range(sheet.ncols):
            cell = sheet.cell(row_idx, col_idx)
            if cell.ctype == xlrd.XL_CELL_DATE:
                row.append(xlrd.xldate_as_datetime(cell.value, book.datemode))
            elif cell.ctype == xlrd.XL_CELL_EMPTY:
                row.append(None)
            else:
                row.append(cell.value)
        rows.append(row)
    return _trim_trailing_blank_rows(
        RawTable(
            rows=rows,
            row_numbers=list(range(1, len(rows) + 1)),
            format=FileFormat.LEGACY_XLS,
        )
    )


# ---------------------------------------------------------------------------
# 表头探测
# ---------------------------------------------------------------------------


def detect_header_row(
    table: RawTable, *, max_scan: int = HEADER_SCAN_ROWS
) -> tuple[int, dict[int, str], str]:
    """在前若干行里找「非空且唯一值最多」的行作为表头行。

    返回 ``(表头行在 rows 中的下标, {列下标: 扁平列名}, 判定依据说明)``。
    扁平列名取该列自上而下最后一个非空表头单元格 —— 多表头合并场景下即
    叶子表头（合并区域的组名只作判据，不作列名）。

    判定依据会写进日志与取数状态记录：出了「表头行认错」的问题时，
    院方要看的就是这句话。
    """

    if not table.rows:
        return 0, {}, "文件无数据行，无法判定表头行"

    best_index = 0
    best_score: tuple[int, int] = (-1, -1)
    scanned = min(max_scan, len(table.rows))
    for index in range(scanned):
        non_empty = [_text(cell) for cell in table.rows[index]]
        non_empty = [value for value in non_empty if value]
        score = (len(set(non_empty)), len(non_empty))
        if score > best_score:
            best_score = score
            best_index = index

    width = max((len(row) for row in table.rows[: best_index + 1]), default=0)
    columns: dict[int, str] = {}
    for col in range(width):
        name = ""
        for index in range(best_index + 1):
            row = table.rows[index]
            candidate = _text(row[col]) if col < len(row) else ""
            if candidate:
                name = candidate
        if name:
            columns[col] = name

    basis = (
        f"表头行取第 {table.row_numbers[best_index]} 行："
        f"该行非空单元格 {best_score[1]} 个、其中互不相同 {best_score[0]} 个，"
        f"为前 {scanned} 行候选中唯一值最多的一行"
    )
    return best_index, columns, basis


# ---------------------------------------------------------------------------
# 日期与取值
# ---------------------------------------------------------------------------


def _date_from_serial(serial: int) -> tuple[dt.date | None, str | None]:
    """Excel 1900 日期序列号 → 日期；换算结果越界判脏值。"""

    if serial < 1 or serial > _EXCEL_SERIAL_MAX:
        return None, f"Excel 日期序列号越界：{serial}"
    day = _EXCEL_EPOCH + dt.timedelta(days=serial)
    if not (DATE_WINDOW_MIN <= day <= DATE_WINDOW_MAX):
        return None, (
            f"日期换算结果 {day.isoformat()} 超出 "
            f"{DATE_WINDOW_MIN.isoformat()} ~ {DATE_WINDOW_MAX.isoformat()} 合理区间"
        )
    return day, None


_DATE_FORMATS = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d",
    "%Y-%m",
    "%Y年%m月%d日",
)


def parse_date_value(value: Any) -> tuple[dt.date | None, str | None]:
    """把单元格值解析成日期；解析不出就返回错误说明（不猜）。"""

    if value is None:
        return None, None
    if isinstance(value, dt.datetime):
        return _check_date_window(value.date())
    if isinstance(value, dt.date):
        return _check_date_window(value)
    if isinstance(value, bool):
        return None, "布尔值不是合法日期"
    if isinstance(value, (int, float)):
        return _date_from_serial(int(value))
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None, None
        if text.isdigit() and len(text) >= 5:
            return _date_from_serial(int(text))
        normalized = text.replace("/", "-").replace(".", "-").replace("T", " ")
        for fmt in _DATE_FORMATS:
            try:
                return _check_date_window(dt.datetime.strptime(normalized, fmt).date())
            except ValueError:
                continue
        return None, f"无法解析日期：{value!r}"
    return None, f"无法解析日期：{value!r}"


def _check_date_window(day: dt.date) -> tuple[dt.date | None, str | None]:
    """日期落在合理区间外 → 判脏值（不替检验科猜真实日期）。"""

    if not (DATE_WINDOW_MIN <= day <= DATE_WINDOW_MAX):
        return None, (
            f"日期 {day.isoformat()} 超出 "
            f"{DATE_WINDOW_MIN.isoformat()} ~ {DATE_WINDOW_MAX.isoformat()} 合理区间"
        )
    return day, None


def parse_datetime_value(value: Any) -> tuple[dt.datetime | None, str | None]:
    """把单元格值解析成时间；解析不出就返回错误说明（不猜）。"""

    if value is None:
        return None, None
    if isinstance(value, dt.datetime):
        checked, error = _check_date_window(value.date())
        return (None, error) if checked is None else (value, None)
    if isinstance(value, dt.date):
        checked, error = _check_date_window(value)
        if checked is None:
            return None, error
        return dt.datetime.combine(value, dt.time.min), None
    if isinstance(value, bool):
        return None, "布尔值不是合法时间"
    if isinstance(value, (int, float)):
        day, error = _date_from_serial(int(value))
        if day is None:
            return None, error
        return dt.datetime.combine(day, dt.time.min), None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None, None
        normalized = text.replace("/", "-").replace(".", "-").replace("T", " ")
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S"):
            try:
                parsed = dt.datetime.strptime(normalized, fmt)
            except ValueError:
                continue
            checked, error = _check_date_window(parsed.date())
            if checked is None:
                return None, error
            return parsed, None
        day, error = parse_date_value(text)
        if day is not None:
            return dt.datetime.combine(day, dt.time.min), None
        return None, error or f"无法解析时间：{value!r}"
    return None, f"无法解析时间：{value!r}"


def _int_or_none(value: Any) -> int | None:
    """住院次数：只认整数形态的单元格（Excel 数字 / 纯数字文本）。"""

    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return int(text)
    return None


# ---------------------------------------------------------------------------
# 结果结构
# ---------------------------------------------------------------------------


@dataclass
class FileState:
    """一个投递文件的取数状态。

    * ``ok`` —— 读到了数据
    * ``empty`` —— 读到文件但零条可用记录
    * ``rejected`` —— 整批拒收（缺列 / 编码 / 不可读）
    * ``skipped`` —— 不参与判定（形态不支持等）
    """

    source: str
    format: str
    status: str
    error_code: str = ""
    detail: str = ""
    row_count: int = 0
    header_row: int | None = None
    header_basis: str = ""
    encoding: str = ""
    #: 摊平后的列名（多表头已展开为叶子表头）
    columns: tuple[str, ...] = ()
    #: 文件种类（见 :class:`DeliveryKind`）：培养回报 / 诊断 / 手术 / 抗菌药物 / 体温
    kind: str = DeliveryKind.UNKNOWN


@dataclass
class _DeliveryPayload:
    """一份投递文件读出来的内容（培养行或上下文行）。

    读文件与归一化分两步走：先把目录里所有文件读完（分清种类），再组装
    上下文、最后统一归一化 —— 否则先读到的培养行看不到后面文件里的上下文。
    """

    kind: str
    source: str
    state: FileState
    rows: list[RawCultureRow] = field(default_factory=list)
    entries: dict[tuple[str, int], list[dict[str, Any]]] = field(default_factory=dict)


@dataclass
class FileIngestResult:
    """一次投递目录扫描的结果：可用记录 + 问题清单 + 每份文件的状态。"""

    records: list[CaseRecord] = field(default_factory=list)
    issues: list[IngestIssue] = field(default_factory=list)
    file_states: list[FileState] = field(default_factory=list)
    duplicate_rows: int = 0
    inbox: str = ""

    @property
    def rejected_batch(self) -> bool:
        """整批拒收：目录里有文件，但每一份都没读出可用记录。"""

        if not self.file_states:
            return False
        return all(state.status == "rejected" for state in self.file_states)

    def file_state(self, source: str) -> FileState | None:
        for state in self.file_states:
            if state.source == source:
                return state
        return None

    def source_views(self) -> tuple[str, ...]:
        """本批实际读到的文件清单（供结论的 ``source_views`` 用）。"""

        return tuple(
            f"文件投递:{state.source}"
            for state in self.file_states
            if state.status in ("ok", "empty")
        )


# ---------------------------------------------------------------------------
# Adapter
# ---------------------------------------------------------------------------


class FileAdapter:
    """检验科 xlsx / csv / .xls 文件投递 adapter。

    典型用法::

        result = FileAdapter(Config.from_env()).read()
        for record in result.records:
            ...  # 与只读视图路、接口路产出同一个 CaseRecord

    投递目录由 ``$infection_scan_inbox`` 指定（无凭据）。
    """

    def __init__(
        self,
        config: Config | None = None,
        *,
        inbox_dir: str | Path | None = None,
        expected_columns: Sequence[str] = EXPECTED_DELIVERY_COLUMNS,
    ) -> None:
        self._config = config or Config.from_env()
        self._inbox_dir = Path(inbox_dir or self._config.infection_scan_inbox)
        self._expected_columns = tuple(expected_columns)

    @property
    def inbox_dir(self) -> Path:
        return self._inbox_dir

    # -- 主流程 -------------------------------------------------------------

    def read(self) -> FileIngestResult:
        """扫描投递目录，把每份文件读成统一 ``CaseRecord``。

        投递目录里可能同时躺着**培养回报**与**上下文导出**（诊断 / 手术 /
        抗菌药物 / 体温）：检验科、护理部、HIS 侧各丢各的文件进来。上下文
        文件按列名判型，读进来后挂到对应病例上 —— 这样文件投递路与只读视图
        路产出的是同一份 ``CaseRecord``（逐字段对拍见
        ``tests/test_conformance.py``）。

        上下文文件**缺失**时不猜：该来源标「未取到」，对应要素不可判；
        上下文文件**读坏**时同样标「未取到」，并在待人工处理清单里登记
        （不静默丢数据）。
        """

        result = FileIngestResult(inbox=str(self._inbox_dir))
        if not self._inbox_dir.exists():
            error = FileAdapterError(
                FileErrorCode.FILE_INBOX_NOT_FOUND,
                f"投递目录不存在：{self._inbox_dir}",
                source=str(self._inbox_dir),
                hint=HINTS[FileErrorCode.FILE_INBOX_NOT_FOUND],
                retryable=True,
            )
            result.issues.append(error.as_issue())
            result.file_states.append(
                FileState(
                    source=str(self._inbox_dir),
                    format="",
                    status="rejected",
                    error_code=error.code,
                    detail=error.message,
                )
            )
            return result
        if not self._inbox_dir.is_dir():
            error = FileAdapterError(
                FileErrorCode.FILE_INBOX_NOT_FOUND,
                f"投递路径不是目录：{self._inbox_dir}",
                source=str(self._inbox_dir),
                hint=HINTS[FileErrorCode.FILE_INBOX_NOT_FOUND],
                retryable=True,
            )
            result.issues.append(error.as_issue())
            result.file_states.append(
                FileState(
                    source=str(self._inbox_dir),
                    format="",
                    status="rejected",
                    error_code=error.code,
                    detail=error.message,
                )
            )
            return result

        payloads: list[_DeliveryPayload] = []
        for path in sorted(self._inbox_dir.iterdir(), key=lambda item: item.name):
            if not path.is_file():
                continue
            if path.name.startswith(("~$", ".")):
                continue  # Excel 锁文件与隐藏文件
            suffix = path.suffix.lower()
            if suffix in REPORTED_SUFFIXES:
                error = FileAdapterError(
                    FileErrorCode.FILE_UNSUPPORTED_FORMAT,
                    f"不支持的文件形态：{path.name}（{suffix}）",
                    source=path.name,
                    hint=HINTS[FileErrorCode.FILE_UNSUPPORTED_FORMAT],
                )
                result.issues.append(error.as_issue())
                result.file_states.append(
                    FileState(
                        source=path.name,
                        format=suffix.lstrip("."),
                        status="skipped",
                        error_code=error.code,
                        detail=error.message,
                    )
                )
                continue
            if suffix not in HANDLED_SUFFIXES:
                continue
            payload = self._read_one(path, result)
            if payload is not None:
                payloads.append(payload)

        # 上下文先组装：各上下文文件「取到 / 未取到」的结论，决定上下文四组
        # 要素是空集合（缺要素）还是未取到（不可判）。
        contexts = self._build_contexts(payloads)

        # 培养行按文件分别归一（保留每份文件各自的来源标签；上下文对所有
        # 培养文件生效）。
        for payload in payloads:
            if payload.kind != DeliveryKind.CULTURE:
                continue
            normalized = normalize_records(
                payload.rows,
                case_key_secret=self._config.case_key_secret,
                contexts=contexts,
                culture_source=f"文件投递:{payload.source}",
                keep_unbound=True,
                issue_codes={
                    NormalizeErrorCode.MISSING_INPATIENT_NO: FileErrorCode.FILE_MISSING_VALUE,
                    NormalizeErrorCode.MISSING_INPATIENT_TIMES: FileErrorCode.FILE_MISSING_VALUE,
                    NormalizeErrorCode.AMBIGUOUS_INPATIENT_TIMES: FileErrorCode.FILE_MISSING_VALUE,
                    NormalizeErrorCode.DUPLICATE_ROW: FileErrorCode.FILE_DUPLICATE_ROW,
                },
            )
            result.records.extend(normalized.records)
            result.issues.extend(normalized.issues)
            result.duplicate_rows += normalized.duplicate_rows
            payload.state.row_count = len(normalized.records)
            payload.state.status = "ok" if normalized.records else "empty"
        return result

    # -- 上下文组装 ---------------------------------------------------------

    def _build_contexts(
        self, payloads: Sequence["_DeliveryPayload"]
    ) -> dict[tuple[str, int], RawCaseContext]:
        """把上下文文件挂到病例上，产出 ``(住院号, 住院次数)`` → 上下文。

        口径与只读视图路一致：

        * 某类上下文文件**读到**（哪怕零行）→ 该来源「取到了」；该病例没有
          行就是空集合 ``[]``（要素缺失）。
        * 某类上下文文件**缺失或读坏** → 该来源「未取到」→ ``None``
          （不可判）。**不猜、不拿别的来源顶替**。
        * 病例在所有上下文文件里都没有行 → 不进上下文索引 → 四组要素
          「未取到」（与只读视图路同一口径）。
        """

        entries_by_kind: dict[str, dict[tuple[str, int], list[dict[str, Any]]]] = {
            kind: {} for kind in CONTEXT_KINDS
        }
        available: dict[str, str] = {}
        for payload in payloads:
            if payload.kind not in KIND_FIELD_NAME:
                continue
            if payload.state.status == "rejected":
                continue  # 读坏 → 该来源未取到（问题已在问题清单里登记）
            available[payload.kind] = payload.source
            for key, entries in payload.entries.items():
                entries_by_kind[payload.kind].setdefault(key, []).extend(entries)

        all_keys: set[tuple[str, int]] = set()
        for entries in entries_by_kind.values():
            all_keys.update(entries.keys())

        contexts: dict[tuple[str, int], RawCaseContext] = {}
        for key in all_keys:
            context = RawCaseContext()
            read_views: list[str] = []
            missing_views: list[str] = []
            for kind in CONTEXT_KINDS:
                field_name = KIND_FIELD_NAME[kind]
                if kind not in available:
                    missing_views.append(KIND_SOURCE_NAME[kind])
                    continue
                read_views.append(f"文件投递:{available[kind]}")
                setattr(context, field_name, list(entries_by_kind[kind].get(key, [])))
            context.source_views = tuple(read_views)
            context.missing_sources = tuple(missing_views)
            contexts[key] = context
        return contexts

    # -- 单文件 -------------------------------------------------------------

    def _read_one(self, path: Path, result: FileIngestResult) -> "_DeliveryPayload | None":
        source = path.name
        try:
            raw = path.read_bytes()
        except OSError as exc:
            error = FileAdapterError(
                FileErrorCode.FILE_UNREADABLE,
                f"文件读不出来：{type(exc).__name__}: {exc}"[:200],
                source=source,
                hint=HINTS[FileErrorCode.FILE_UNREADABLE],
                retryable=True,
            )
            result.issues.append(error.as_issue())
            result.file_states.append(
                FileState(
                    source=source,
                    format="",
                    status="rejected",
                    error_code=error.code,
                    detail=error.message,
                )
            )
            return None

        fmt = sniff_format(raw)
        try:
            table = self._parse_table(raw, fmt, source)
        except FileAdapterError as exc:
            result.issues.append(exc.as_issue())
            result.file_states.append(
                FileState(
                    source=source,
                    format=fmt,
                    status="rejected",
                    error_code=exc.code,
                    detail=exc.message,
                )
            )
            return None

        header_index, columns, basis = detect_header_row(table)
        LOGGER.info("文件投递表头判定：%s｜%s", source, basis)

        kind = classify_delivery(columns.values())
        required = KIND_REQUIRED_COLUMNS.get(kind) or self._expected_columns
        actual_names = set(columns.values())
        missing = [name for name in required if name not in actual_names]
        if missing:
            error = FileAdapterError(
                FileErrorCode.FILE_MISSING_COLUMN,
                (
                    "缺少期望列：" + "、".join(missing) + "；实际列：" + "、".join(sorted(actual_names))
                ),
                source=source,
                row=table.row_numbers[header_index] if table.rows else None,
                hint=HINTS[FileErrorCode.FILE_MISSING_COLUMN],
            )
            result.issues.append(error.as_issue())
            result.file_states.append(
                FileState(
                    source=source,
                    format=table.format,
                    status="rejected",
                    error_code=error.code,
                    detail=error.message,
                    header_row=table.row_numbers[header_index] if table.rows else None,
                    header_basis=basis,
                    encoding=table.encoding,
                    kind=kind,
                )
            )
            return None

        state = FileState(
            source=source,
            format=table.format,
            status="ok",
            header_row=table.row_numbers[header_index] if table.rows else None,
            header_basis=basis,
            encoding=table.encoding,
            columns=tuple(sorted(columns.values())),
            kind=kind,
        )
        result.file_states.append(state)
        payload = _DeliveryPayload(kind=kind, source=source, state=state)

        if kind == DeliveryKind.CULTURE:
            payload.rows = self._collect_raw_rows(table, header_index, columns, source, result)
            state.row_count = len(payload.rows)
            state.status = "ok" if payload.rows else "empty"
        elif kind in KIND_FIELD_NAME:
            payload.entries = self._collect_context_entries(
                table, header_index, columns, source, result, kind
            )
            state.row_count = sum(len(items) for items in payload.entries.values())
            state.status = "ok" if state.row_count else "empty"
        return payload

    def _parse_table(self, raw: bytes, fmt: str, source: str) -> RawTable:
        if fmt == FileFormat.XLSX:
            return _read_xlsx(raw, source)
        if fmt == FileFormat.HTML_TABLE:
            return _read_html_table(raw, source)
        if fmt == FileFormat.LEGACY_XLS:
            return _read_legacy_xls(raw, source)
        return _read_csv(raw, source)

    # -- 行级处理 -----------------------------------------------------------

    def _collect_raw_rows(
        self,
        table: RawTable,
        header_index: int,
        columns: Mapping[int, str],
        source: str,
        result: FileIngestResult,
    ) -> list[RawCultureRow]:
        """把数据行装配成**路由中立**的培养原始行；脏行进问题清单，不静默丢。

        归一化、实体绑定（住院号 × 住院次数 → case_key）与来源清单交给共享层
        ``ingest/normalize.py`` —— 三路入站共用同一段代码，才谈得上「产出
        同一个内部结构」。
        """

        col_index = {name: col for col, name in columns.items()}
        raw_rows: list[RawCultureRow] = []

        for index in range(header_index + 1, len(table.rows)):
            row = table.rows[index]
            row_number = table.row_numbers[index]
            values = {
                name: (row[col] if col < len(row) else None) for name, col in col_index.items()
            }

            if all(_text(value) == "" for value in values.values()):
                result.issues.append(
                    IngestIssue(
                        FileErrorCode.FILE_EMPTY_ROW,
                        source,
                        row_number,
                        None,
                        "空值行：无任何有效字段",
                    )
                )
                continue

            specimen_no = _text(values.get("标本号"))
            pathogen = _text(values.get("病原体名称"))
            absent_identity = [name for name in ("标本号", "病原体名称") if not _text(values.get(name))]
            if absent_identity:
                # 缺标本号 / 病原体名称 → 连「哪一份标本-病原体报告」都定不下来，
                # 只能进待人工处理清单（不猜、不合并到别的记录上）。
                result.issues.append(
                    IngestIssue(
                        FileErrorCode.FILE_MISSING_VALUE,
                        source,
                        row_number,
                        absent_identity[0],
                        "标本身份字段为空：" + "、".join(absent_identity),
                    )
                )
                continue

            send_date, date_error = parse_date_value(values.get("送检日期"))
            if date_error:
                result.issues.append(
                    IngestIssue(
                        FileErrorCode.FILE_BAD_DATE,
                        source,
                        row_number,
                        "送检日期",
                        date_error,
                    )
                )
                continue
            report_time, time_error = parse_datetime_value(values.get("回报时间"))
            if time_error:
                result.issues.append(
                    IngestIssue(
                        FileErrorCode.FILE_BAD_DATE,
                        source,
                        row_number,
                        "回报时间",
                        time_error,
                    )
                )
                continue

            raw_rows.append(
                RawCultureRow(
                    specimen_no=specimen_no,
                    pathogen_name=pathogen,
                    specimen_type=_text(values.get("标本类型")),
                    drug_name=_text(values.get("药物名称")),
                    susceptibility_result=_text(values.get("敏感结果")),
                    culture_send_date=send_date,
                    culture_report_time=report_time,
                    inpatient_no=_text(values.get("住院号")),
                    inpatient_times=_int_or_none(values.get("住院次数")),
                    dept_code=_text(values.get("科室编码")),
                    dept_name=_text(values.get("科室名称")),
                    source=source,
                    row_number=row_number,
                )
            )
        return raw_rows

    def _collect_context_entries(
        self,
        table: RawTable,
        header_index: int,
        columns: Mapping[int, str],
        source: str,
        result: FileIngestResult,
        kind: str,
    ) -> dict[tuple[str, int], list[dict[str, Any]]]:
        """把上下文文件的数据行装配成「(住院号, 住院次数) → 条目列表」。

        键集与只读视图路逐字段一致（见 :func:`build_context_entry`）：多一个
        少一个键，三路对拍就会红。住院号 / 住院次数取不到的行不进索引 ——
        挂不到病例上的行没法归一，只能进待人工处理清单。
        """

        col_index = {name: col for col, name in columns.items()}
        entries: dict[tuple[str, int], list[dict[str, Any]]] = {}

        for index in range(header_index + 1, len(table.rows)):
            row = table.rows[index]
            row_number = table.row_numbers[index]
            values = {
                name: (row[col] if col < len(row) else None) for name, col in col_index.items()
            }

            if all(_text(value) == "" for value in values.values()):
                result.issues.append(
                    IngestIssue(
                        FileErrorCode.FILE_EMPTY_ROW,
                        source,
                        row_number,
                        None,
                        "空值行：无任何有效字段",
                    )
                )
                continue

            inpatient_no = _text(values.get("住院号"))
            inpatient_times = _int_or_none(values.get("住院次数"))
            if not inpatient_no or inpatient_times is None:
                result.issues.append(
                    IngestIssue(
                        FileErrorCode.FILE_MISSING_VALUE,
                        source,
                        row_number,
                        "住院号" if not inpatient_no else "住院次数",
                        "上下文行挂不到病例上（住院号 / 住院次数缺失），不猜、不并到别的住院次",
                    )
                )
                continue

            entries.setdefault((inpatient_no, inpatient_times), []).append(
                build_context_entry(kind, values)
            )
        return entries
