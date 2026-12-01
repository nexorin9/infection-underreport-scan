"""产出件安全审计：PII 扫描 + 病例主键脱敏复核。

**这个模块干什么**：院感科要把台账导出、步骤账、周报、逐例清单、待人工处理
清单、运行日志**交出去**（给科里、给院感监测系统、给信息科排障）。交出去之前
必须过一道机器检查：**产出件里不得含姓名 / 床号 / 身份证等可识别明细**，
且病例主键必须是脱敏形态。

**三条纪律**：

1. **黑名单只有一份**：``audit_denylist.json`` 是唯一真源（字段名 + 值形态正则 +
   病例主键形态），扫描器与测试共用它 —— 扫描器和被扫的清单不会各写各的。
2. **两种口径都要扫**：**字段名口径**（键名 / 表头命中「姓名 / 床号 / 身份证 /
   门诊号」等）与**值形态口径**（18 位身份证样式、11 位手机号样式）。只扫其中
   一种会漏：字段名改了但值还在，或字段名没改但值是手抄的。
3. **命中即失败，不静默改**：扫描器**只报告**，不改产出件 —— 静默改值比静默丢
   字段更危险（改过的数据没人知道被改过）。修复是人的动作。

**为什么病例主键也要复核**：``case_key`` 是 HMAC 派生的 16 位十六进制 + ``#`` +
住院次数。它不含原始住院号，也不可反解 —— 但**前提是每一处产出件里的 case_key
都确实是这个形态**。一旦某个夹具把手写的占位串当成 case_key 落进周报，产出件
就带上了「看着像脱敏、其实不是」的主键，审计必须把它挑出来。

**文本 vs 结构化**：结构化文件（JSON / JSONL / CSV）走**键位**口径（键名命中即
算）；文本文件（Markdown / HTML / 日志）走**标签-值**口径（``姓名：张三`` 这种
才算；「不含姓名 / 床号 / 身份证」这种**免责声明**不算）。两种口径都不放过
值形态正则。
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

__all__ = [
    "AUDIT_ERROR_CODES",
    "PiiDenylist",
    "PiiFinding",
    "DEFAULT_DENYLIST_PATH",
    "canonical_case_key",
    "load_denylist",
    "mask_value",
    "scan_file",
    "scan_targets",
    "scan_text",
    "summarize_findings",
]


# ---------------------------------------------------------------------------
# 稳定错误码（界面 / CI 按错误码归类，不解析文案）
# ---------------------------------------------------------------------------

#: 审计层会发出的错误码（含义取自稳定错误码总表，两处不各写一份）
AUDIT_CODE_LIST: tuple[str, ...] = (
    "PII_FIELD_NAME",
    "PII_FIELD_NAME_IN_VALUE",
    "PII_LABEL_VALUE",
    "PII_VALUE_SHAPE",
    "PII_VALUE_ID_CARD_18",
    "PII_VALUE_PHONE_11",
    "CASE_KEY_NOT_DESENSITIZED",
)


def _audit_error_codes() -> dict[str, str]:
    """审计层错误码 → 含义（真源在 ``error_codes.py`` 的稳定错误码总表）。"""

    from .error_codes import meaning_for

    return {code: meaning_for(code) or code for code in AUDIT_CODE_LIST}


class _AuditErrorCodes(dict):
    """``AUDIT_ERROR_CODES`` 的惰性视图（含义表就绪后再填内容）。

    做成 dict 子类是为了**调用面不变**（``AUDIT_ERROR_CODES["PII_FIELD_NAME"]``
    与 ``.items()`` 都照旧能用），但内容只从稳定错误码总表取一处。
    """

    def _ensure(self) -> "_AuditErrorCodes":
        if not dict.__len__(self):
            dict.update(self, _audit_error_codes())
        return self

    def __getitem__(self, key):  # type: ignore[override]
        return dict.__getitem__(self._ensure(), key)

    def __iter__(self):
        return dict.__iter__(self._ensure())

    def __len__(self):
        return dict.__len__(self._ensure())

    def get(self, key, default=None):  # type: ignore[override]
        return dict.get(self._ensure(), key, default)

    def items(self):  # type: ignore[override]
        return dict.items(self._ensure())

    def keys(self):  # type: ignore[override]
        return dict.keys(self._ensure())

    def values(self):  # type: ignore[override]
        return dict.values(self._ensure())


#: 审计层稳定错误码 → 含义（与 ``docs/error-codes.md``、界面告警文案同源）
AUDIT_ERROR_CODES = _AuditErrorCodes()


#: 默认黑名单路径（随包发布；``tests/fixtures/pii_denylist.json`` 指向同一份）
DEFAULT_DENYLIST_PATH = Path(__file__).resolve().parent / "audit_denylist.json"

#: 环境变量：覆盖黑名单路径（换一份院内自定义黑名单时用）
DENYLIST_ENV_VAR = "INFECTION_SCAN_PII_DENYLIST"


# ---------------------------------------------------------------------------
# 黑名单
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PiiDenylist:
    """PII 黑名单（机读）。"""

    schema_version: str
    field_name_tokens: tuple[str, ...]
    field_name_exact: frozenset[str]
    value_patterns: tuple[tuple[str, str, re.Pattern[str]], ...]
    label_value: re.Pattern[str]
    case_key_canonical: re.Pattern[str]
    case_key_candidate: re.Pattern[str]
    artifact_targets: tuple[str, ...]
    text_suffixes: frozenset[str]
    structured_suffixes: frozenset[str]
    source_path: str = ""

    # -- 判定口径 -----------------------------------------------------------

    def matches_field_name(self, name: str) -> bool:
        """字段名是否命中黑名单（中文按「含即命中」，英文按精确匹配）。"""

        text = str(name or "").strip()
        if not text:
            return False
        if text.lower() in self.field_name_exact:
            return True
        return any(token in text for token in self.field_name_tokens)

    def is_canonical_case_key(self, value: str) -> bool:
        """是否脱敏形态的病例主键（HMAC 派生 + 住院次数）。"""

        return bool(self.case_key_canonical.match(str(value or "").strip()))

    def find_case_key_candidates(self, text: str) -> list[str]:
        """找出文本里所有「像 case_key」的值（用于形态复核）。"""

        return [match.group(0) for match in self.case_key_candidate.finditer(str(text or ""))]

    def as_spec(self) -> dict[str, Any]:
        """机读导出（供 doctor 自检与文档引用）。"""

        return {
            "schema_version": self.schema_version,
            "field_name_tokens": list(self.field_name_tokens),
            "field_name_exact": sorted(self.field_name_exact),
            "value_patterns": [
                {"code": code, "description": description, "regex": pattern.pattern}
                for code, description, pattern in self.value_patterns
            ],
            "case_key_canonical_regex": self.case_key_canonical.pattern,
            "artifact_targets": list(self.artifact_targets),
            "source_path": self.source_path,
        }


def load_denylist(path: str | Path | None = None) -> PiiDenylist:
    """读黑名单（默认随包那份；可用 ``$INFECTION_SCAN_PII_DENYLIST`` 覆盖）。"""

    target = Path(path) if path else None
    if target is None:
        env_value = (os.environ.get(DENYLIST_ENV_VAR) or "").strip()
        target = Path(env_value) if env_value else DEFAULT_DENYLIST_PATH
    target = Path(target)
    if not target.is_file():
        raise FileNotFoundError(
            f"PII 黑名单文件不存在：{target}；"
            f"可用环境变量 {DENYLIST_ENV_VAR} 指向院内自定义黑名单"
        )
    payload = json.loads(target.read_text(encoding="utf-8"))
    value_patterns = tuple(
        (
            str(item.get("code", "PII_VALUE_SHAPE")),
            str(item.get("description", "")),
            re.compile(str(item["regex"])),
        )
        for item in payload.get("value_patterns", [])
    )
    case_key = payload.get("case_key", {}) or {}
    return PiiDenylist(
        schema_version=str(payload.get("schema_version", "0")),
        field_name_tokens=tuple(str(t) for t in payload.get("field_name_tokens", ())),
        field_name_exact=frozenset(str(t).lower() for t in payload.get("field_name_exact", ())),
        value_patterns=value_patterns,
        label_value=re.compile(str(payload.get("label_value_regex", r"(?!x)x"))),
        case_key_canonical=re.compile(str(case_key.get("canonical_regex", r"^[0-9a-f]{16}#[0-9]+$"))),
        case_key_candidate=re.compile(str(case_key.get("candidate_regex", r"[0-9a-f]{6,}#[0-9]+"))),
        artifact_targets=tuple(str(t) for t in payload.get("artifact_targets", ())),
        text_suffixes=frozenset(str(s).lower() for s in payload.get("text_suffixes", ())),
        structured_suffixes=frozenset(str(s).lower() for s in payload.get("structured_suffixes", ())),
        source_path=str(target),
    )


# ---------------------------------------------------------------------------
# 命中
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PiiFinding:
    """一条命中（**只报告，不改产出件**）。"""

    code: str
    file: str
    line: int
    rule: str
    snippet: str
    detail: str = ""

    @property
    def message(self) -> str:
        """人读的一行（掩码片段）。"""

        location = f"{self.file}:{self.line}"
        return f"{location} [{self.code}] {self.rule} → {self.snippet}"

    def as_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "file": self.file,
            "line": self.line,
            "rule": self.rule,
            "snippet": self.snippet,
            "detail": self.detail,
        }


def mask_value(text: str) -> str:
    """掩码：保留首尾各 2 位，中间用 ``*`` 代替。

    命中片段要能让人定位，**不能把值再抄一遍** —— 报告本身也是一份产出件，
    报告里带出身份证号等于又泄漏一次。
    """

    raw = str(text or "")
    if len(raw) <= 4:
        return "*" * len(raw)
    return f"{raw[:2]}{'*' * (len(raw) - 4)}{raw[-2:]}"


def _mask_snippet(line: str, start: int, end: int) -> str:
    """把命中位置的值掩码掉，其余上下文原样保留。"""

    raw = str(line or "")
    left = max(0, start - 12)
    right = min(len(raw), end + 12)
    prefix = ("…" if left > 0 else "") + raw[left:start]
    middle = mask_value(raw[start:end])
    suffix = raw[end:right] + ("…" if right < len(raw) else "")
    return f"{prefix}{middle}{suffix}"


def _schema_snippet(name: str, denylist: "PiiDenylist") -> str:
    """字段名（schema 标签）片段。

    **字段名不是患者明细** —— 「姓名」这一列名就是要报给院方去改的东西，
    掩成 ``**`` 反而让人定位不到是哪一列，所以这里给全（截断到 40 字）。

    但有一种例外：字段名里**嵌了值形态**（有人把「张三 110101199003078515」
    写进了键名），那就仍按值形态掩码 —— 键名也可能夹带明细。
    """

    text = str(name or "")[:40]
    for _code, _description, pattern in denylist.value_patterns:
        if pattern.search(text):
            return mask_value(text)
    return text


def canonical_case_key(value: str) -> bool:
    """病例主键是否脱敏形态（HMAC 派生 + 住院次数）。"""

    return bool(re.fullmatch(r"[0-9a-f]{16}#[0-9]+", str(value or "").strip()))


# ---------------------------------------------------------------------------
# 扫描
# ---------------------------------------------------------------------------


def _relative(path: Path, root: Path) -> str:
    """相对项目根的路径（报告里用相对路径，可直接点回文件）。"""

    try:
        return str(path.resolve().relative_to(root.resolve()))
    except ValueError:
        return str(path)


def _read_text(path: Path) -> str | None:
    """读文本；读不出（二进制 / 编码异常）返回 ``None`` —— 不硬解。"""

    try:
        return path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        return None


def _walk_json(node: Any, path: str, denylist: PiiDenylist, findings: list[PiiFinding], file: str) -> None:
    """在 JSON 结构里找命中键与命中取值。"""

    if isinstance(node, dict):
        for key, value in node.items():
            key_text = str(key)
            if denylist.matches_field_name(key_text):
                findings.append(
                    PiiFinding(
                        code="PII_FIELD_NAME",
                        file=file,
                        line=0,
                        rule=AUDIT_ERROR_CODES["PII_FIELD_NAME"],
                        snippet=_schema_snippet(key_text, denylist),
                        detail=f"JSON 键命中：{path}.{key_text}",
                    )
                )
            else:
                _walk_json(value, f"{path}.{key_text}", denylist, findings, file)
    elif isinstance(node, list):
        for index, item in enumerate(node):
            _walk_json(item, f"{path}[{index}]", denylist, findings, file)
    elif isinstance(node, str):
        text = node.strip()
        if text and denylist.matches_field_name(text):
            findings.append(
                PiiFinding(
                    code="PII_FIELD_NAME_IN_VALUE",
                    file=file,
                    line=0,
                    rule=AUDIT_ERROR_CODES["PII_FIELD_NAME_IN_VALUE"],
                    snippet=_schema_snippet(text, denylist),
                    detail=f"取值位置出现可识别字段名：{path}",
                )
            )
        for match in denylist.label_value.finditer(node):
            findings.append(
                PiiFinding(
                    code="PII_LABEL_VALUE",
                    file=file,
                    line=0,
                    rule=AUDIT_ERROR_CODES["PII_LABEL_VALUE"],
                    snippet=_mask_snippet(node, match.start("value"), match.end("value")),
                    detail=f"标签-值形态：{match.group('label')}={mask_value(match.group('value'))}",
                )
            )


def _scan_structured(path: Path, text: str, denylist: PiiDenylist, file: str) -> list[PiiFinding]:
    """结构化文件（JSON / JSONL / CSV）：走键位口径。"""

    findings: list[PiiFinding] = []
    suffix = path.suffix.lower()
    if suffix in {".json", ".jsonl"}:
        text_io = io.StringIO(text)
        payloads: list[Any] = []
        if suffix == ".jsonl":
            for raw in text_io:
                line = raw.strip()
                if not line:
                    continue
                try:
                    payloads.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        else:
            try:
                payloads.append(json.loads(text))
            except json.JSONDecodeError:
                payloads = []
        for index, payload in enumerate(payloads):
            _walk_json(payload, f"$[{index}]" if suffix == ".jsonl" else "$", denylist, findings, file)
        return findings

    if suffix in {".csv", ".tsv"}:
        delimiter = "\t" if suffix == ".tsv" else ","
        reader = csv.reader(io.StringIO(text), delimiter=delimiter)
        rows = list(reader)
        if rows:
            header = [str(cell).strip() for cell in rows[0]]
            for column_index, name in enumerate(header):
                if denylist.matches_field_name(name):
                    findings.append(
                        PiiFinding(
                            code="PII_FIELD_NAME",
                            file=file,
                            line=1,
                            rule=AUDIT_ERROR_CODES["PII_FIELD_NAME"],
                            snippet=_schema_snippet(name, denylist),
                            detail=f"表头第 {column_index + 1} 列命中可识别字段名",
                        )
                    )
            for row_index, row in enumerate(rows[1:], start=2):
                for cell in row:
                    text_value = str(cell).strip()
                    if not text_value:
                        continue
                    if denylist.matches_field_name(text_value):
                        findings.append(
                            PiiFinding(
                                code="PII_FIELD_NAME_IN_VALUE",
                                file=file,
                                line=row_index,
                                rule=AUDIT_ERROR_CODES["PII_FIELD_NAME_IN_VALUE"],
                                snippet=mask_value(text_value),
                                detail=f"第 {row_index} 行取值位置出现可识别字段名",
                            )
                        )
                    for match in denylist.label_value.finditer(text_value):
                        findings.append(
                            PiiFinding(
                                code="PII_LABEL_VALUE",
                                file=file,
                                line=row_index,
                                rule=AUDIT_ERROR_CODES["PII_LABEL_VALUE"],
                                snippet=_mask_snippet(text_value, match.start("value"), match.end("value")),
                                detail=f"标签-值形态：{match.group('label')}",
                            )
                        )
    return findings


def _scan_text_lines(text: str, denylist: PiiDenylist, file: str) -> list[PiiFinding]:
    """文本文件：走标签-值口径 + 值形态口径。"""

    findings: list[PiiFinding] = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        for match in denylist.label_value.finditer(line):
            findings.append(
                PiiFinding(
                    code="PII_LABEL_VALUE",
                    file=file,
                    line=line_number,
                    rule=AUDIT_ERROR_CODES["PII_LABEL_VALUE"],
                    snippet=_mask_snippet(line, match.start("value"), match.end("value")),
                    detail=f"标签-值形态：{match.group('label')}",
                )
            )
    return findings


def _scan_value_shapes(text: str, denylist: PiiDenylist, file: str) -> list[PiiFinding]:
    """值形态口径（两种文件都跑）：身份证 / 手机号样式。"""

    findings: list[PiiFinding] = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        for code, description, pattern in denylist.value_patterns:
            for match in pattern.finditer(line):
                findings.append(
                    PiiFinding(
                        code=code,
                        file=file,
                        line=line_number,
                        rule=description,
                        snippet=_mask_snippet(line, match.start(), match.end()),
                        detail=f"值形态命中：{code}",
                    )
                )
    return findings


def _scan_case_keys(text: str, denylist: PiiDenylist, file: str) -> list[PiiFinding]:
    """病例主键形态复核：像 case_key 但不是脱敏形态 → 命中。"""

    findings: list[PiiFinding] = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        for candidate in denylist.find_case_key_candidates(line):
            if denylist.is_canonical_case_key(candidate):
                continue
            findings.append(
                PiiFinding(
                    code="CASE_KEY_NOT_DESENSITIZED",
                    file=file,
                    line=line_number,
                    rule=AUDIT_ERROR_CODES["CASE_KEY_NOT_DESENSITIZED"],
                    snippet=mask_value(candidate),
                    detail=(
                        f"病例主键不是脱敏形态：{mask_value(candidate)}"
                        f"（期望 <16 位十六进制>#<住院次数>）"
                    ),
                )
            )
    return findings


def scan_text(
    text: str,
    denylist: PiiDenylist,
    *,
    file: str = "<内存产出件>",
    suffix: str = "",
) -> list[PiiFinding]:
    """扫一段**已经在内存里**的产出件文本。

    **为什么要单开一个函数**：周报导出（CSV / HTML）是在内存里拼出来的，
    还没落盘 —— 但**导出前必须先过一遍同一份黑名单**，否则「导出件脱敏」
    就只是嘴上说说。这里走的是与 :func:`scan_file` **完全相同**的四条口径
    （结构化键位 / 文本标签-值 / 值形态 / 病例主键形态），**同一份黑名单**，
    不另写一套判断。

    ``suffix`` 决定走哪种口径（``.csv`` 走键位口径，``.html`` / ``.md`` 走
    标签-值口径）；留空则两种都不走，只跑值形态与病例主键复核。
    """

    body = str(text or "")
    if body.startswith("﻿"):
        # Excel 的 BOM：扫之前先摘掉，否则首个表头会被当成「﻿case_key」
        body = body[1:]
    findings: list[PiiFinding] = []
    suffix_text = str(suffix or "").lower()
    if suffix_text in denylist.structured_suffixes:
        findings.extend(_scan_structured(Path("memory" + suffix_text), body, denylist, file))
    elif suffix_text in denylist.text_suffixes:
        findings.extend(_scan_text_lines(body, denylist, file))
    findings.extend(_scan_value_shapes(body, denylist, file))
    findings.extend(_scan_case_keys(body, denylist, file))
    return findings


def scan_file(
    path: str | Path,
    denylist: PiiDenylist,
    *,
    root: str | Path | None = None,
) -> list[PiiFinding]:
    """扫一个文件。

    读不出文本（二进制 / 编码异常）→ 返回空列表（**不硬解**）。产出件里的
    图片 / 二进制不含可读明细，强行按字节猜只会产出误报。
    """

    target = Path(path)
    if not target.is_file():
        return []
    text = _read_text(target)
    if text is None:
        return []
    base = Path(root) if root else target.parent
    file = _relative(target, base)
    return scan_text(text, denylist, file=file, suffix=target.suffix.lower())


def scan_targets(
    targets: Sequence[str | Path],
    denylist: PiiDenylist,
    *,
    root: str | Path | None = None,
) -> list[PiiFinding]:
    """扫一批目标（目录递归 / 单文件），返回全部命中。"""

    base = Path(root) if root else Path.cwd()
    findings: list[PiiFinding] = []
    seen: set[Path] = set()
    for target in targets:
        path = Path(target)
        if not path.is_absolute():
            path = base / path
        if path.is_dir():
            for child in sorted(path.rglob("*")):
                if child.is_file() and child not in seen:
                    seen.add(child)
                    findings.extend(scan_file(child, denylist, root=base))
        elif path.is_file() and path not in seen:
            seen.add(path)
            findings.extend(scan_file(path, denylist, root=base))
    return findings


def summarize_findings(findings: Sequence[PiiFinding]) -> dict[str, int]:
    """按错误码汇总命中数。"""

    summary: dict[str, int] = {}
    for finding in findings:
        summary[finding.code] = summary.get(finding.code, 0) + 1
    return dict(sorted(summary.items()))
