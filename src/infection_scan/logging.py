"""结构化运行日志：JSON 行（每行一个 JSON 对象）。

**为什么是 JSON 行**：院方自己排障时，能把日志直接丢进 Excel / 检索工具按
「错误码」「载体」「耗时」筛，而不是在一堆人读的句子里翻。信息科问「昨天
哪批取数失败过、失败在哪个视图」，答案应当是**一条可检索的记录**，不是一段
需要靠眼睛扫的输出。

**每行固定字段**（顺序固定，便于人读与机器解析）：

``ts`` 时间 · ``level`` 级别 · ``event`` 事件名 · ``code`` 稳定错误码 ·
``carrier`` 载体（视图名 / 文件名 / 接口路径）· ``case_key`` 脱敏病例键 ·
``duration_ms`` 耗时 · ``message`` 一句说明

**脱敏纪律（本模块的第一职责）**：日志会被长期留存、会被贴进工单、会被
截图。因此：

1. **字段白名单** —— 只有白名单里的字段能落盘，其余字段直接丢弃；
2. **值形态清洗** —— 连接串里的口令、``token=`` / ``Bearer`` 后的串、
   18 位身份证样式、11 位手机号样式、``姓名:`` / ``床号:`` / ``身份证:``
   后面的取值，一律替换成 ``***``；
3. **病例键只落脱敏形态** —— 必须是 ``<16 位十六进制>#<住院次数>``，
   形态不符一律丢空（不落原始住院号）。

清洗在**写盘之前**做：写出去的每一行都已经干净，不依赖调用方自觉。

**与产出件扫描器共用一份黑名单**：``audit_denylist.json`` 是字段名口径的唯一
真源（产出件审计的扫描器与本模块读同一份），本模块在此之上**只加不减** ——
日志侧多丢几个键（``住院号`` / ``电话`` / ``联系方式`` / ``email``）更安全，
不会与扫描器口径漂移。
"""

from __future__ import annotations

import datetime as dt
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, TextIO

__all__ = [
    "ALLOWED_EXTRA_FIELDS",
    "JsonLineLogger",
    "LogEvent",
    "build_logger",
    "configure",
    "get_logger",
    "redact_case_key",
    "scrub_mapping",
    "scrub_text",
]


#: 日志级别（从低到高）
LEVELS: tuple[str, ...] = ("DEBUG", "INFO", "WARNING", "ERROR")

#: 除固定字段外，还允许落盘的扩展字段（白名单；不在表内的一律丢弃）
ALLOWED_EXTRA_FIELDS: tuple[str, ...] = (
    "check",
    "status",
    "element",
    "verdict",
    "basis_ref",
    "rule_version",
    "period",
    "count",
    "view",
    "path",
    "exit_code",
    "retryable",
    "rejected_batch",
)

#: 脱敏病例键的形态：16 位十六进制 + '#' + 住院次数
_CASE_KEY_RE = re.compile(r"^[0-9a-f]{16}#\d+$")

#: 字段名黑名单：命中即**丢整个键**（不落值，也不落键名）
_PII_FIELD_NAMES: tuple[str, ...] = (
    "姓名",
    "患者姓名",
    "病人姓名",
    "床号",
    "住院号",
    "身份证",
    "门诊号",
    "电话",
    "联系方式",
    "patient_name",
    "patientName",
    "bed_no",
    "bedNo",
    "bed_number",
    "id_card",
    "idCard",
    "id_number",
    "outpatient_no",
    "phone",
    "mobile",
    "email",
)

#: 连接串里的口令：scheme://user:pass@host
_URI_CREDENTIAL_RE = re.compile(
    r"(?P<scheme>[A-Za-z][A-Za-z0-9+.\-]*://)(?P<user>[^:/\s@]+):(?P<pw>[^@/\s]+)@"
)

#: key=value 形态的凭据
_KV_CREDENTIAL_RE = re.compile(
    r"(?i)\b(password|passwd|pwd|token|secret|api_key|apikey|access_key)\s*=\s*[^\s,;'\"]+"
)

#: Authorization: Bearer <token>
_BEARER_RE = re.compile(r"(?i)\b(bearer)\s+[^\s,;'\"]+")

#: 18 位身份证样式
_ID_NUMBER_RE = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")

#: 11 位手机号样式
_PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")

#: 中文「字段名：取值」形态的 PII
_PII_LABEL_RE = re.compile(
    r"(姓名|患者姓名|床号|身份证|门诊号|联系电话|手机号)\s*[:：=]\s*[^\s,;，；、]+"
)

_REDACTED = "***"


def redact_case_key(case_key: str | None) -> str:
    """病例键只留脱敏形态；形态不符一律丢空（不落原始住院号）。"""

    text = (case_key or "").strip()
    if not text:
        return ""
    return text if _CASE_KEY_RE.match(text) else ""


def scrub_text(text: Any) -> str:
    """清洗一段自由文本里的凭据与 PII 形态。"""

    if text is None:
        return ""
    value = str(text)
    if not value:
        return ""
    value = _URI_CREDENTIAL_RE.sub(lambda m: f"{m.group('scheme')}{_REDACTED}:{_REDACTED}@", value)
    value = _KV_CREDENTIAL_RE.sub(lambda m: f"{m.group(1)}={_REDACTED}", value)
    value = _BEARER_RE.sub(lambda m: f"{m.group(1)} {_REDACTED}", value)
    value = _ID_NUMBER_RE.sub(_REDACTED, value)
    value = _PHONE_RE.sub(_REDACTED, value)
    value = _PII_LABEL_RE.sub(lambda m: f"{m.group(1)}:{_REDACTED}", value)
    return value


#: 共享黑名单（与产出件审计扫描器同一份）—— 惰性加载，读不到就退回本地名单
_SHARED_DENYLIST: Any = None


def _shared_denylist() -> Any:
    """取共享 PII 黑名单（读不到返回 ``None`` —— 不因缺文件崩日志）。"""

    global _SHARED_DENYLIST
    if _SHARED_DENYLIST is None:
        try:
            from .audit import load_denylist

            _SHARED_DENYLIST = load_denylist()
        except Exception:  # noqa: BLE001 —— 黑名单读不出不该让日志挂掉
            _SHARED_DENYLIST = False
    return _SHARED_DENYLIST or None


def _is_pii_field_name(name: str, lowered: str) -> bool:
    """字段名是否命中 PII 黑名单。

    两条口径**取并集**：本地名单（按子串，日志侧更严）与共享名单
    （产出件审计那份，判定规则与扫描器一致）。共用一份清单才不会两处漂移。
    """

    if any(bad.lower() in lowered for bad in _PII_FIELD_NAMES):
        return True
    denylist = _shared_denylist()
    if denylist is not None and denylist.matches_field_name(name):
        return True
    return False


def scrub_mapping(payload: Mapping[str, Any]) -> dict[str, Any]:
    """清洗一整个字典：键命中黑名单直接丢键，其余值按文本清洗。"""

    cleaned: dict[str, Any] = {}
    for key, value in payload.items():
        name = str(key)
        lowered = name.lower()
        if _is_pii_field_name(name, lowered):
            continue
        if isinstance(value, Mapping):
            cleaned[name] = scrub_mapping(value)
        elif isinstance(value, (list, tuple)):
            cleaned[name] = [
                scrub_mapping(item) if isinstance(item, Mapping) else scrub_text(item)
                for item in value
            ]
        else:
            cleaned[name] = scrub_text(value)
    return cleaned


@dataclass(frozen=True)
class LogEvent:
    """一条结构化日志。"""

    ts: str
    level: str
    event: str
    code: str = ""
    carrier: str = ""
    case_key: str = ""
    duration_ms: float | None = None
    message: str = ""
    extra: Mapping[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ts": self.ts,
            "level": self.level,
            "event": self.event,
            "code": self.code,
            "carrier": self.carrier,
            "case_key": self.case_key,
            "duration_ms": self.duration_ms,
            "message": self.message,
        }
        for key, value in self.extra.items():
            if key in ALLOWED_EXTRA_FIELDS:
                payload[key] = value
        return payload

    def to_json(self) -> str:
        return json.dumps(self.as_dict(), ensure_ascii=False, sort_keys=False)


class JsonLineLogger:
    """JSON 行日志器：写 stderr + 日志文件。"""

    def __init__(
        self,
        *,
        path: str | Path | None = None,
        stream: TextIO | None = None,
        to_stderr: bool = True,
        level: str = "INFO",
        clock: Any | None = None,
    ) -> None:
        self.path = Path(path) if path else None
        self._stream = stream
        self.to_stderr = bool(to_stderr)
        self.level = self._normalize_level(level)
        self._clock = clock
        #: 文件不可写时置位（调用方可据此提示「日志没落盘」）
        self.file_broken = False

    # -- 基础 ---------------------------------------------------------------

    @staticmethod
    def _normalize_level(level: str) -> str:
        text = str(level or "").strip().upper()
        return text if text in LEVELS else "INFO"

    def _now(self) -> str:
        moment = self._clock() if self._clock is not None else dt.datetime.now(dt.timezone.utc)
        if isinstance(moment, dt.datetime):
            return moment.isoformat(timespec="milliseconds")
        return str(moment)

    # -- 写入 ---------------------------------------------------------------

    def log(
        self,
        level: str,
        event: str,
        *,
        code: str = "",
        carrier: str = "",
        case_key: str = "",
        duration_ms: float | None = None,
        message: str = "",
        **extra: Any,
    ) -> LogEvent:
        """落一条日志（写盘前已完成脱敏）。"""

        level_text = self._normalize_level(level)
        record = LogEvent(
            ts=self._now(),
            level=level_text,
            event=scrub_text(event),
            code=scrub_text(code),
            carrier=scrub_text(carrier),
            case_key=redact_case_key(case_key),
            duration_ms=None if duration_ms is None else float(duration_ms),
            message=scrub_text(message),
            extra=scrub_mapping(extra),
        )
        if LEVELS.index(level_text) < LEVELS.index(self.level):
            return record
        line = record.to_json()
        if self.to_stderr:
            stream = self._stream if self._stream is not None else sys.stderr
            try:
                stream.write(line + "\n")
                stream.flush()
            except Exception:  # noqa: BLE001 - 日志失败不能拖垮主流程
                pass
        self._write_file(line)
        return record

    def _write_file(self, line: str) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError:
            # 日志文件写不了**不能**让主流程失败：只标记一次，交给调用方提示
            self.file_broken = True

    def debug(self, event: str, **kwargs: Any) -> LogEvent:
        return self.log("DEBUG", event, **kwargs)

    def info(self, event: str, **kwargs: Any) -> LogEvent:
        return self.log("INFO", event, **kwargs)

    def warning(self, event: str, **kwargs: Any) -> LogEvent:
        return self.log("WARNING", event, **kwargs)

    def error(self, event: str, **kwargs: Any) -> LogEvent:
        return self.log("ERROR", event, **kwargs)


#: 模块级默认日志器（未配置前只落 stderr）
_DEFAULT_LOGGER = JsonLineLogger()


def get_logger() -> JsonLineLogger:
    """取当前默认日志器。"""

    return _DEFAULT_LOGGER


def configure(
    config: Any,
    *,
    stream: TextIO | None = None,
    to_stderr: bool = True,
    level: str = "INFO",
) -> JsonLineLogger:
    """按配置面装配默认日志器（日志落 ``$infection_scan_log`` 与 stderr）。"""

    global _DEFAULT_LOGGER
    path = getattr(config, "infection_scan_log", None)
    _DEFAULT_LOGGER = JsonLineLogger(
        path=path,
        stream=stream,
        to_stderr=to_stderr,
        level=level,
    )
    return _DEFAULT_LOGGER


def build_logger(
    config: Any,
    *,
    stream: TextIO | None = None,
    to_stderr: bool = True,
    level: str = "INFO",
) -> JsonLineLogger:
    """按配置面新建一个日志器（不替换模块级默认）。"""

    path = getattr(config, "infection_scan_log", None)
    return JsonLineLogger(
        path=path,
        stream=stream,
        to_stderr=to_stderr,
        level=level,
    )
