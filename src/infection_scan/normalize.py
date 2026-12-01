"""病原学回报 → 统一内部结构 CaseRecord 的归一化。

本模块定义**三路入站共同的内部契约**（只读 SQL 视图 / 文件投递 / 正式接口
产出同一结构，后续由一致性对拍测试逐字段核对）。本轮竖切实现**文件投递形态**
的 xlsx 读取；数据库视图与正式接口的 adapter 在后续任务接入，产出同样的
``CaseRecord``。

判定输入只有病例事实，**不含任何判定标签**：归一化层不读口径规则表、
不产出 complete/missing/conflict/undetermined。
"""

from __future__ import annotations

import datetime as dt
import hmac
import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable, Mapping, Sequence

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter

# Excel 1900 日期系统基准（Excel 把 1900-01-01 当作第 2 天，故基准取 1899-12-30）
_EXCEL_EPOCH = dt.date(1899, 12, 30)
_EXCEL_SERIAL_MIN = 1
_EXCEL_SERIAL_MAX = 2958465  # 9999-12-31

# 本院检验科回报单的期望列（缺任一列 → 整批拒收，不按位置猜列）
EXPECTED_COLUMNS: tuple[str, ...] = (
    "标本号",
    "标本类型",
    "病原体名称",
    "药物名称",
    "敏感结果",
    "送检日期",
    "回报时间",
    "住院号",
    "住院次数",
    "科室编码",
    "科室名称",
)

# 一行构成一条病例事实所必需的列
REQUIRED_CELLS: tuple[str, ...] = ("标本号", "病原体名称", "住院号", "住院次数")


class IngestErrorCode:
    """摄入失败路径的稳定错误码。"""

    FILE_NOT_FOUND = "FILE_NOT_FOUND"
    FILE_UNREADABLE = "FILE_UNREADABLE"
    FILE_ENCODING_ERROR = "FILE_ENCODING_ERROR"
    FILE_MISSING_COLUMN = "FILE_MISSING_COLUMN"
    FILE_EMPTY_ROW = "FILE_EMPTY_ROW"
    FILE_MISSING_VALUE = "FILE_MISSING_VALUE"
    FILE_DUPLICATE_ROW = "FILE_DUPLICATE_ROW"
    FILE_BAD_DATE = "FILE_BAD_DATE"
    FILE_BAD_ROW_TYPE = "FILE_BAD_ROW_TYPE"


@dataclass(frozen=True)
class IngestIssue:
    """一条摄入问题：定位到文件 + 行列坐标，便于检验科与信息科分头处理。"""

    error_code: str
    source: str
    row: int | None
    column: str | None
    detail: str
    retryable: bool = False

    def as_row(self) -> dict[str, str]:
        return {
            "来源": self.source,
            "行号": "" if self.row is None else str(self.row),
            "列名": self.column or "",
            "原因码": self.error_code,
            "说明": self.detail,
            "可重投": "是" if self.retryable else "否",
        }


def _entry_pairs(entries: list[dict[str, Any]] | None) -> list[tuple[str, str]] | None:
    """把上下文条目压成 ``(名称, 编码)`` 对；``None``（未取到）原样保留。"""

    if entries is None:
        return None
    return [(entry.get("name", ""), entry.get("code", "")) for entry in entries]


@dataclass
class CaseRecord:
    """内部统一结构：三路摄入产出同一结构，逐字段相等。"""

    case_key: str
    inpatient_times: int
    dept_code: str
    dept_name: str
    specimen_no: str
    specimen_type: str
    pathogen_name: str
    susceptibility: list[dict[str, str]] = field(default_factory=list)
    culture_send_date: dt.date | None = None
    culture_report_time: dt.datetime | None = None
    #: 四组上下文事实。``None`` = **该来源未取到**（不可判，不是要素缺失）；
    #: ``[]`` = 取到了但为空集合（要素缺失 / 视图语义另议）。
    diagnosis: list[dict[str, Any]] | None = field(default_factory=list)
    operation: list[dict[str, Any]] | None = field(default_factory=list)
    antibiotic_order: list[dict[str, Any]] | None = field(default_factory=list)
    temperature: list[dict[str, Any]] | None = field(default_factory=list)
    #: 医院感染风险因素（附录 A.2.2）。``None`` = 该来源**未取到**该字段；
    #: ``[]`` = 取到了但值为空 —— 院内视图尚未区分「无风险因素」与「未记录」，
    #: 两种情况不可区分时该要素不可判（``undetermined``），不得按「无」采信。
    risk_factors: list[str] | None = None
    #: 感染与原发疾病的关系（附录 A.2.2，4 值域：影响 / 加重病情 / 直接死亡 /
    #: 间接死亡）。取值越界 → ``conflict``；缺省（``None``）不影响要素齐备性。
    infection_relation: str | None = None
    #: 住院次数原始文本。非法住院次数（如 ``0``、``"第一次"``）在摄入层被拒，
    #: 但从「病例事实」构造记录时保留原文，由判定阶段按附录 A.1 拒判
    #: （``inpatient_times`` 此时为 ``0``，见 :func:`case_record_from_facts`）。
    inpatient_times_raw: str = ""
    #: 记录级来源清单：实际读到的来源 + 标了「（未取到）」的来源。
    #: 各路载体不同（视图名 / 投递文件名 / 接口路径），因此**不参与**逐字段
    #: 对拍（见 :meth:`as_row`），单独核对。
    source_views: tuple[str, ...] = ()
    #: 病例绑定状态：``bound`` / ``pending_binding``（绑定不上，交人工）。
    binding_status: str = "bound"
    #: 绑定备注（如「住院次缺失，按当前在院匹配为第 2 次住院」）。
    binding_note: str = ""

    def as_row(self) -> dict[str, Any]:
        """展开成可比较的标量字典（一致性对拍逐字段比较用）。

        **只含内容字段**：来源清单与绑定状态各路载体不同（视图名 / 投递文件名 /
        接口路径），不参与逐字段对拍，另行核对。
        """

        return {
            "case_key": self.case_key,
            "inpatient_times": self.inpatient_times,
            "inpatient_times_raw": self.inpatient_times_raw,
            "dept_code": self.dept_code,
            "dept_name": self.dept_name,
            "specimen_no": self.specimen_no,
            "specimen_type": self.specimen_type,
            "pathogen_name": self.pathogen_name,
            "susceptibility": [(d.get("drug", ""), d.get("result", "")) for d in self.susceptibility],
            "culture_send_date": self.culture_send_date.isoformat() if self.culture_send_date else None,
            "culture_report_time": self.culture_report_time.isoformat() if self.culture_report_time else None,
            "diagnosis": _entry_pairs(self.diagnosis),
            "operation": _entry_pairs(self.operation),
            "antibiotic_order": [
                (a.get("name", ""), a.get("status", "")) for a in (self.antibiotic_order or [])
            ],
            "temperature": [(t.get("value"),) for t in (self.temperature or [])],
            "risk_factors": None if self.risk_factors is None else list(self.risk_factors),
            "infection_relation": self.infection_relation,
        }


@dataclass
class IngestResult:
    """一次文件摄入的结果：可用记录 + 问题清单 + 表头溯源。"""

    records: list[CaseRecord] = field(default_factory=list)
    issues: list[IngestIssue] = field(default_factory=list)
    source: str = ""
    header_row: int | None = None
    columns: tuple[str, ...] = ()
    duplicate_rows: int = 0

    @property
    def rejected_batch(self) -> bool:
        """整批拒收标记：列不齐 / 文件不可读 → 不得入库任何一条。"""

        return any(
            issue.error_code
            in {
                IngestErrorCode.FILE_MISSING_COLUMN,
                IngestErrorCode.FILE_UNREADABLE,
                IngestErrorCode.FILE_ENCODING_ERROR,
                IngestErrorCode.FILE_NOT_FOUND,
            }
            for issue in self.issues
        )


def derive_case_key(inpatient_no: str, inpatient_times: int, secret: str) -> str:
    """病例主键 = HMAC(住院号) + '#' + 住院次数。

    * HMAC 输入做规范化：去首尾空格、去掉大小写差异、去掉内部空白。
    * 住院次数缺失或非法 → 抛错（由调用方判 undetermined，不猜、不合并）。
    * 产物不含姓名 / 床号 / 身份证，也不可反解出原始住院号。
    """

    normalized = "".join(str(inpatient_no).split()).casefold()
    if not normalized:
        raise ValueError("住院号为空，无法派生 case_key")
    try:
        times = int(inpatient_times)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"住院次数非法：{inpatient_times!r}") from exc
    digest = hmac.new(secret.encode("utf-8"), normalized.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{digest[:16]}#{times}"


def _raw_inpatient_times(value: Any) -> int | None:
    """住院次数只认整数类型；字符串（哪怕是 "2"）一律判非法。

    源端的字符串可能已经被编码或全角处理改过，硬转会把别人的数据改成我们的
    口径；非法值交给判定阶段按附录 A.1 拒判。
    """

    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def _cell_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _as_date(value: Any) -> dt.date | None:
    """把 ISO 文本日期/时间解析成日期；解析不出来就返回 None（不猜）。"""

    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    parsed, _error = _parse_date(value)
    return parsed


def _as_datetime(value: Any) -> dt.datetime | None:
    """把 ISO 文本时间解析成 datetime；解析不出来就返回 None（不猜）。"""

    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, dt.datetime):
        return value
    if isinstance(value, dt.date):
        return dt.datetime.combine(value, dt.time.min)
    parsed, _error = _parse_datetime(value)
    return parsed


def case_record_from_facts(
    facts: Mapping[str, Any],
    *,
    case_key_secret: str = "dev-insecure-secret",
) -> CaseRecord:
    """从「病例事实」字典构造 :class:`CaseRecord`。

    输入**只含事实与数据质量噪声**，不含任何判定标签（字段口径见
    ``tests/gold/schema.json`` 的 ``input_rules``）：本函数不读口径规则表、
    不产出 complete/missing/conflict/undetermined。

    非法住院次数**不在这里抛错**：原始文本留在 ``inpatient_times_raw``，
    ``inpatient_times`` 记 0，由判定阶段按 WS/T 312—2023 附录 A.1 拒判
    （挂起待人工处理，不猜、不与同住院号其他住院次合并）。
    """

    inpatient_no = _cell_text(facts.get("inpatient_no"))
    raw_times = facts.get("inpatient_times")
    raw_times_text = "" if raw_times is None else _cell_text(raw_times)
    inpatient_times = 0
    # 住院次数必须是**整数类型**：字符串（哪怕是 "2"）一律判非法——源端的
    # 字符串可能已经被编码或全角处理改过，硬转会把别人的数据改成我们的口径。
    # 非法 → inpatient_times 记 0，由判定阶段按附录 A.1 拒判（挂起待人工处理）。
    if isinstance(raw_times, int) and not isinstance(raw_times, bool) and raw_times >= 1:
        inpatient_times = raw_times

    case_key = ""
    if inpatient_no and inpatient_times >= 1:
        try:
            case_key = derive_case_key(inpatient_no, inpatient_times, case_key_secret)
        except ValueError:
            case_key = ""

    def _nested(key: str) -> list[dict[str, Any]] | None:
        """上下文事实：``None`` = 该来源未取到；``[]`` = 取到了但为空集合。"""

        raw = facts.get(key)
        if not isinstance(raw, list):
            return None
        return [dict(item) for item in raw if isinstance(item, dict)]

    risk_factors_raw = facts.get("risk_factors")
    risk_factors: list[str] | None
    if risk_factors_raw is None:
        risk_factors = None
    elif isinstance(risk_factors_raw, list):
        risk_factors = [_cell_text(item) for item in risk_factors_raw]
    else:
        risk_factors = None

    relation_raw = facts.get("infection_relation")
    infection_relation = _cell_text(relation_raw) if relation_raw is not None else None

    susceptibility_raw = facts.get("susceptibility")
    susceptibility: list[dict[str, str]] = []
    if isinstance(susceptibility_raw, list):
        for item in susceptibility_raw:
            if isinstance(item, dict):
                susceptibility.append(
                    {
                        "drug": _cell_text(item.get("drug")),
                        "result": _cell_text(item.get("result")),
                    }
                )

    return CaseRecord(
        case_key=case_key,
        inpatient_times=inpatient_times,
        dept_code=_cell_text(facts.get("dept_code")),
        dept_name=_cell_text(facts.get("dept_name")),
        specimen_no=_cell_text(facts.get("specimen_no")),
        specimen_type=_cell_text(facts.get("specimen_type")),
        pathogen_name=_cell_text(facts.get("pathogen_name")),
        susceptibility=susceptibility,
        culture_send_date=_as_date(facts.get("culture_send_date")),
        culture_report_time=_as_datetime(facts.get("culture_report_time")),
        diagnosis=_nested("diagnosis"),
        operation=_nested("operation"),
        antibiotic_order=_nested("antibiotic_order"),
        temperature=_nested("temperature"),
        risk_factors=risk_factors,
        infection_relation=infection_relation,
        inpatient_times_raw=raw_times_text,
    )


def _parse_date(value: Any) -> tuple[dt.date | None, str | None]:
    """把单元格值解析成日期；返回 (日期, 错误说明)。"""

    if value is None or (isinstance(value, str) and not value.strip()):
        return None, None
    if isinstance(value, dt.datetime):
        return value.date(), None
    if isinstance(value, dt.date):
        return value, None
    if isinstance(value, bool):
        return None, "布尔值不是合法日期"
    if isinstance(value, (int, float)):
        serial = int(value)
        if not (_EXCEL_SERIAL_MIN <= serial <= _EXCEL_SERIAL_MAX):
            return None, f"Excel 日期序列号越界：{serial}"
        try:
            return _EXCEL_EPOCH + dt.timedelta(days=serial), None
        except OverflowError:
            return None, f"Excel 日期序列号越界：{serial}"
    if isinstance(value, str):
        text = value.strip().replace("/", "-").replace(".", "-").replace("T", " ")
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d", "%Y-%m", "%Y年%m月%d日"):
            try:
                return dt.datetime.strptime(text, fmt).date(), None
            except ValueError:
                continue
        return None, f"无法解析日期：{value!r}"
    return None, f"无法解析日期：{value!r}"


def _parse_datetime(value: Any) -> tuple[dt.datetime | None, str | None]:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None, None
    if isinstance(value, dt.datetime):
        return value, None
    if isinstance(value, dt.date):
        return dt.datetime.combine(value, dt.time.min), None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        day, error = _parse_date(value)
        if day is None:
            return None, error
        return dt.datetime.combine(day, dt.time.min), None
    if isinstance(value, str):
        text = value.strip().replace("/", "-").replace(".", "-").replace("T", " ")
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d", "%Y/%m/%d %H:%M:%S"):
            try:
                return dt.datetime.strptime(text, fmt), None
            except ValueError:
                continue
        day, error = _parse_date(value)
        if day is not None:
            return dt.datetime.combine(day, dt.time.min), None
        return None, error or f"无法解析时间：{value!r}"
    return None, f"无法解析时间：{value!r}"


def _expand_merged_cells(worksheet) -> None:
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


def _detect_header_row(worksheet, max_scan: int = 12) -> tuple[int, dict[int, str]]:
    """在表头区找出「非空且唯一值最多」的行作为表头行。

    返回 (表头行号, {列号: 扁平列名})。列名取该列自上而下最后一个非空表头
    单元格（多表头合并场景下即叶子表头）。
    """

    best_row = 1
    best_score: tuple[int, int] = (0, 0)
    for row_idx in range(1, min(max_scan, worksheet.max_row) + 1):
        values = [
            _cell_text(worksheet.cell(row=row_idx, column=col).value)
            for col in range(1, worksheet.max_column + 1)
        ]
        non_empty = [v for v in values if v]
        score = (len(set(non_empty)), len(non_empty))
        if score > best_score:
            best_score = score
            best_row = row_idx

    header_row = best_row
    columns: dict[int, str] = {}
    for col in range(1, worksheet.max_column + 1):
        name = ""
        for row_idx in range(1, header_row + 1):
            candidate = _cell_text(worksheet.cell(row=row_idx, column=col).value)
            if candidate:
                name = candidate
        if name:
            columns[col] = name
    return header_row, columns


def read_culture_report_xlsx(
    path: str | Path,
    *,
    case_key_secret: str,
    expected_columns: Sequence[str] = EXPECTED_COLUMNS,
) -> IngestResult:
    """读取检验科投递的病原学回报 xlsx，产出统一 ``CaseRecord``。

    失败路径（全部落到 ``IngestResult.issues``，不静默丢数据）：

    * 文件不存在 → ``FILE_NOT_FOUND``
    * 文件不可读 / 不是 xlsx → ``FILE_UNREADABLE``
    * 缺期望列 → ``FILE_MISSING_COLUMN``（整批拒收，并给出期望列 vs 实际列）
    * 空值行 → ``FILE_EMPTY_ROW``（行号）
    * 必填单元格缺失 → ``FILE_MISSING_VALUE``（行号 + 列名）
    * 重复行 → ``FILE_DUPLICATE_ROW``（按 标本号 + 病原体 + 送检日期 去重）
    * 日期非法 → ``FILE_BAD_DATE``（行号 + 列名）
    """

    # 局部导入避免与 ingest 层形成环依赖（ingest.normalize 依赖本模块的结构定义）
    from .ingest.normalize import (  # noqa: PLC0415
        NormalizeErrorCode,
        RawCultureRow,
        normalize_records,
    )

    source = Path(path).name
    result = IngestResult(source=source)
    file_path = Path(path)
    if not file_path.exists():
        result.issues.append(
            IngestIssue(
                IngestErrorCode.FILE_NOT_FOUND,
                source,
                None,
                None,
                f"投递文件不存在：{file_path}",
                retryable=True,
            )
        )
        return result

    try:
        workbook = load_workbook(file_path, data_only=True)
    except Exception as exc:  # noqa: BLE001 - 统一转成稳定错误码
        result.issues.append(
            IngestIssue(
                IngestErrorCode.FILE_UNREADABLE,
                source,
                None,
                None,
                f"文件无法解析：{type(exc).__name__}: {exc}"[:200],
            )
        )
        return result

    try:
        worksheet = workbook.active
        _expand_merged_cells(worksheet)
        header_row, columns = _detect_header_row(worksheet)
        result.header_row = header_row
        result.columns = tuple(columns[col] for col in sorted(columns))

        actual = set(columns.values())
        missing = [c for c in expected_columns if c not in actual]
        if missing:
            result.issues.append(
                IngestIssue(
                    IngestErrorCode.FILE_MISSING_COLUMN,
                    source,
                    header_row,
                    None,
                    "缺少期望列：" + "、".join(missing) + "；实际列：" + "、".join(sorted(actual)),
                )
            )
            return result

        col_index = {name: col for col, name in columns.items()}
        raw_rows: list[RawCultureRow] = []

        for row_idx in range(header_row + 1, worksheet.max_row + 1):
            row_values = {
                name: worksheet.cell(row=row_idx, column=col).value for name, col in col_index.items()
            }
            if all(_cell_text(v) == "" for v in row_values.values()):
                result.issues.append(
                    IngestIssue(
                        IngestErrorCode.FILE_EMPTY_ROW,
                        source,
                        row_idx,
                        None,
                        "空值行：无任何有效字段",
                    )
                )
                continue

            absent = [name for name in REQUIRED_CELLS if _cell_text(row_values.get(name)) == ""]
            if absent:
                result.issues.append(
                    IngestIssue(
                        IngestErrorCode.FILE_MISSING_VALUE,
                        source,
                        row_idx,
                        absent[0],
                        "必填字段为空：" + "、".join(absent),
                    )
                )
                continue

            send_date, date_error = _parse_date(row_values.get("送检日期"))
            if date_error:
                result.issues.append(
                    IngestIssue(
                        IngestErrorCode.FILE_BAD_DATE,
                        source,
                        row_idx,
                        "送检日期",
                        date_error,
                    )
                )
                continue
            report_time, time_error = _parse_datetime(row_values.get("回报时间"))
            if time_error:
                result.issues.append(
                    IngestIssue(
                        IngestErrorCode.FILE_BAD_DATE,
                        source,
                        row_idx,
                        "回报时间",
                        time_error,
                    )
                )
                continue

            raw_rows.append(
                RawCultureRow(
                    specimen_no=_cell_text(row_values.get("标本号")),
                    pathogen_name=_cell_text(row_values.get("病原体名称")),
                    specimen_type=_cell_text(row_values.get("标本类型")),
                    drug_name=_cell_text(row_values.get("药物名称")),
                    susceptibility_result=_cell_text(row_values.get("敏感结果")),
                    culture_send_date=send_date,
                    culture_report_time=report_time,
                    inpatient_no=_cell_text(row_values.get("住院号")),
                    inpatient_times=_raw_inpatient_times(row_values.get("住院次数")),
                    dept_code=_cell_text(row_values.get("科室编码")),
                    dept_name=_cell_text(row_values.get("科室名称")),
                    source=source,
                    row_number=row_idx,
                )
            )

        # 归一化与实体绑定交给共享层（局部导入避免与 ingest 层的环依赖）：
        # 文件投递、只读视图、集成接口三路走同一段代码，才谈得上产出同一个
        # 内部结构。绑定不上的记录不入库（只留问题清单）。
        normalized = normalize_records(
            raw_rows,
            case_key_secret=case_key_secret,
            culture_source=f"文件投递:{source}",
            keep_unbound=False,
            issue_codes={
                NormalizeErrorCode.MISSING_INPATIENT_NO: IngestErrorCode.FILE_MISSING_VALUE,
                NormalizeErrorCode.MISSING_INPATIENT_TIMES: IngestErrorCode.FILE_MISSING_VALUE,
                NormalizeErrorCode.AMBIGUOUS_INPATIENT_TIMES: IngestErrorCode.FILE_MISSING_VALUE,
                NormalizeErrorCode.DUPLICATE_ROW: IngestErrorCode.FILE_DUPLICATE_ROW,
            },
        )
        result.records.extend(normalized.records)
        result.issues.extend(normalized.issues)
        result.duplicate_rows += normalized.duplicate_rows
        return result
    finally:
        workbook.close()


def iter_expected_columns() -> Iterable[str]:
    """期望列清单（供 doctor 与测试引用同一份真源）。"""

    return EXPECTED_COLUMNS


def parse_date_value(value: Any) -> tuple[dt.date | None, str | None]:
    """解析日期（公开入口）：解析不出来返回 ``(None, 错误说明)``，不猜。"""

    return _parse_date(value)


def parse_datetime_value(value: Any) -> tuple[dt.datetime | None, str | None]:
    """解析时间（公开入口）：解析不出来返回 ``(None, 错误说明)``，不猜。"""

    return _parse_datetime(value)
