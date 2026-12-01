"""出站：把已确认的漏报候选写回院感监测系统。

**这一层是什么**：:mod:`infection_scan.confirm.gate` 给的是「能不能写回」这道门
（未经医师确认不得外发），这一层给的是**怎么写回** —— 按什么字段、什么头、
什么幂等键、失败怎么分类。

**协议**（与 ``spec.md``「上报字段规范」逐条对齐，机读契约见同目录
``field_contract.json``）::

    POST {INFECTION_REPORT_BASE_URL}/api/v1/infection-cases
    Authorization: Bearer {INFECTION_REPORT_TOKEN}
    Idempotency-Key: {case_key}|{period}|{rule_version}
    Content-Type: application/json

**凭据纪律**：``$infection_report_base_url`` / ``$infection_report_token`` 只从
环境变量读（:class:`infection_scan.config.Config`），代码里不出现任何地址或
token 字面量；缺凭据时**拒绝外发**（``REPORT_CREDENTIAL_MISSING``），**不落到
本地默认端点** —— 静默改投本地地址等于把上报悄悄做没。

**三条纪律**（本模块的硬约束）：

1. **只写已确认的候选**：``status != confirmed`` → 在发请求**之前**抛错
   （``REPORT_STATUS_NOT_CONFIRMED``），出站请求数保持 0。
2. **字段不合契约就不发**：必填缺项 / 类型不对 / 取值越出标准值域 / 来源不可
   判定（``None``）→ 逐条报稳定错误码，**不猜、不填默认值**。
3. **没有回执号就不算已上报**：2xx 但响应体不是 JSON、或没有回执号 → 报
   ``REPORT_BAD_RESPONSE`` / ``REPORT_RECEIPT_MISSING``，**不把「发出去了」
   当成功**。

**幂等**：键取 :func:`infection_scan.checkers.rule_table.idempotency_key`（唯一
真源），三段 ``case_key|period|rule_version``。口径升版后旧键不再命中 ——
同一病例在新口径下重新出候选，会被当成一条新的上报。重放同一次写回，键与
请求体**逐字节相同**（``tests/test_replay_writeback.py``）。

**重试**：本任务只做「**哪些错该重试**」的分类（``retryable`` 标记），退避
重试循环由任务 id 41 落地（指数退避 ≤2 次 → ``pending`` + 界面告警）。
分类沿用源产品的同一条纪律：**401/403 与 4xx 不重试**（重试只会拿到同样的
错误），超时 / 5xx / 429 才重试。

**WS 670**：§6.3.6 要求上报资料至少满足 WS 670，但 **WS 670 正文不在
``domain/`` 资产层**，字段名待院方核版本号后补齐。本轮请求体**不含任何
WS 670 扩展字段**（契约里以 ``external_references`` 占位并显式标注），**严禁
臆造字段名**。
"""

from __future__ import annotations

import json
import hashlib
import re
import threading
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence

from ..checkers.rule_table import idempotency_key as build_idempotency_key
from ..config import Config, ConfigError
from ..ingest.normalize import assert_report_body_allowed, bed_no_for_report

try:  # pragma: no cover - 依赖缺失时给出可操作的报错，而不是 ImportError 栈
    import httpx
except ImportError:  # pragma: no cover
    httpx = None  # type: ignore[assignment]

__all__ = [
    "BuildResult",
    "PEER_CODE_KEYS",
    "ReportCase",
    "ReportClient",
    "ReportClientError",
    "ReportErrorCode",
    "ReportCandidate",
    "ReportSubmitter",
    "Transport",
    "TransportResponse",
    "HttpxTransport",
    "build_body",
    "load_contract",
    "make_reporter",
    "outbound_write_attempt_count",
    "report_case_from_rows",
    "reset_outbound_write_counter",
    "validate_body",
]


#: 上报接口路径（相对 ``$infection_report_base_url``）
REPORT_CASES_PATH = "/api/v1/infection-cases"

#: 已发出的**出站写请求**计数（线程安全）。
#:
#: doctor 自检必须证明「体检过程没有产生任何写回」——光靠「代码里没调
#: submit()」不够，得有一个能被断言的计数。因此每次真正把请求发出去之前
#: 自增 1，doctor 跑完对一次差值即可。
_OUTBOUND_WRITE_ATTEMPTS = 0
_OUTBOUND_WRITE_LOCK = threading.Lock()


def outbound_write_attempt_count() -> int:
    """已发出的出站写请求数（自进程启动起累计）。"""

    with _OUTBOUND_WRITE_LOCK:
        return _OUTBOUND_WRITE_ATTEMPTS


def reset_outbound_write_counter() -> None:
    """把计数清零（测试与 doctor 自身取差值用）。"""

    global _OUTBOUND_WRITE_ATTEMPTS
    with _OUTBOUND_WRITE_LOCK:
        _OUTBOUND_WRITE_ATTEMPTS = 0

#: 出站请求超时上限（秒）
DEFAULT_REPORT_TIMEOUT_S = 20.0

#: 契约文件路径（随包分发）
CONTRACT_PATH = Path(__file__).with_name("field_contract.json")

#: 监测月份格式
PERIOD_PATTERN = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")

#: 日期格式
DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class ReportErrorCode:
    """出站路径的稳定错误码（界面告警文案与 docs/error-codes.md 同源）。"""

    #: 环境变量没配（不落到本地默认端点）
    REPORT_CREDENTIAL_MISSING = "REPORT_CREDENTIAL_MISSING"
    #: 候选不是已确认状态 → 拒绝外发
    REPORT_STATUS_NOT_CONFIRMED = "REPORT_STATUS_NOT_CONFIRMED"
    #: 必填字段缺项
    REPORT_FIELD_MISSING = "REPORT_FIELD_MISSING"
    #: 字段来源不可判定（未取到 / 「无」与「未记录」不可区分）
    REPORT_FIELD_UNDETERMINED = "REPORT_FIELD_UNDETERMINED"
    #: 字段类型不符
    REPORT_FIELD_TYPE_INVALID = "REPORT_FIELD_TYPE_INVALID"
    #: 取值越出标准值域
    REPORT_FIELD_ENUM_OUT_OF_DOMAIN = "REPORT_FIELD_ENUM_OUT_OF_DOMAIN"
    #: 脱敏口径取值非法
    REPORT_POLICY_INVALID = "REPORT_POLICY_INVALID"
    #: 幂等键与 (case_key, period, rule_version) 对不上
    REPORT_IDEMPOTENCY_KEY_MISMATCH = "REPORT_IDEMPOTENCY_KEY_MISMATCH"
    #: 监测月份格式非法
    REPORT_PERIOD_INVALID = "REPORT_PERIOD_INVALID"
    #: 契约文件读不到 / 解析失败
    REPORT_CONTRACT_UNREADABLE = "REPORT_CONTRACT_UNREADABLE"
    #: token 过期（401 / 403）—— 不重试
    REPORT_TOKEN_EXPIRED = "REPORT_TOKEN_EXPIRED"
    #: 被限流（429）—— 可重试
    REPORT_RATE_LIMITED = "REPORT_RATE_LIMITED"
    #: 请求超时 —— 可重试
    REPORT_TIMEOUT = "REPORT_TIMEOUT"
    #: 连不上 —— 可重试
    REPORT_UNREACHABLE = "REPORT_UNREACHABLE"
    #: 服务端 5xx —— 可重试
    REPORT_SERVER_ERROR = "REPORT_SERVER_ERROR"
    #: 其他 4xx —— 不重试
    REPORT_BAD_STATUS = "REPORT_BAD_STATUS"
    #: 响应体不是合法 JSON / 结构不符 —— 不重试
    REPORT_BAD_RESPONSE = "REPORT_BAD_RESPONSE"
    #: 响应里没有回执号 —— 不重试
    REPORT_RECEIPT_MISSING = "REPORT_RECEIPT_MISSING"
    #: 对端回了业务错误码 —— 不重试（**原码另存** ``peer_error_code``）
    REPORT_PEER_ERROR = "REPORT_PEER_ERROR"


#: 各类失败的院方可执行建议（doctor 自检与界面告警共用）
HINTS: Mapping[str, str] = {
    ReportErrorCode.REPORT_CREDENTIAL_MISSING: "在部署环境的 .env 中补齐 INFECTION_REPORT_BASE_URL 与 INFECTION_REPORT_TOKEN 后重启服务",
    ReportErrorCode.REPORT_STATUS_NOT_CONFIRMED: "先由院感医师在界面上确认该候选；未经确认的候选不会写回",
    ReportErrorCode.REPORT_FIELD_MISSING: "按提示补齐该字段后重投；本产品不替院感科填默认值",
    ReportErrorCode.REPORT_FIELD_UNDETERMINED: "该字段来源不可判定（如风险因素分不清「无」与「未记录」），请信息科调整视图口径后重投",
    ReportErrorCode.REPORT_FIELD_TYPE_INVALID: "按字段契约核对取值类型（字段名 / 类型 / 必填见 outbound/field_contract.json）",
    ReportErrorCode.REPORT_FIELD_ENUM_OUT_OF_DOMAIN: "取值越出 WS/T 312—2023 附录 A.2 的值域，请核对源端数据",
    ReportErrorCode.REPORT_POLICY_INVALID: "床号脱敏口径只接受 omit / raw / masked",
    ReportErrorCode.REPORT_IDEMPOTENCY_KEY_MISMATCH: "候选的幂等键与 (case_key, period, rule_version) 不一致，请重跑判定链生成候选",
    ReportErrorCode.REPORT_PERIOD_INVALID: "监测月份格式应为 YYYY-MM",
    ReportErrorCode.REPORT_CONTRACT_UNREADABLE: "契约文件 field_contract.json 缺失或损坏，请重新部署本产品",
    ReportErrorCode.REPORT_TOKEN_EXPIRED: "向院感监测系统重新申请 token 并更新 INFECTION_REPORT_TOKEN；本产品不会拿旧 token 静默重试",
    ReportErrorCode.REPORT_RATE_LIMITED: "对端限流，稍后重投；本产品按可重试处理",
    ReportErrorCode.REPORT_TIMEOUT: "调大 INFECTION_SCAN_REPORT_TIMEOUT_S，或联系信息科确认院感监测系统是否被长事务拖住",
    ReportErrorCode.REPORT_UNREACHABLE: "核对 INFECTION_REPORT_BASE_URL 与院内网络策略；确认后重投（可重投）",
    ReportErrorCode.REPORT_SERVER_ERROR: "把出错时间点报给院感监测系统厂商；候选仍为已确认未上报，可重投",
    ReportErrorCode.REPORT_BAD_STATUS: "按状态码核对上报接口路径与账号权限；本产品不猜测未定义的状态码语义",
    ReportErrorCode.REPORT_BAD_RESPONSE: "按上报接口规范核对响应体；本产品不按位置猜字段",
    ReportErrorCode.REPORT_RECEIPT_MISSING: "响应里没有回执号，不算已上报；请院感监测系统侧确认返回结构",
    ReportErrorCode.REPORT_PEER_ERROR: "对端回了业务错误码（原码已留档在回执台账的 peer_error_code 列）；请拿原码找院感监测系统厂商核对",
}

#: 对端业务错误码可能出现的字段名（按优先级）。
#:
#: **只认「码」字段，不认 ``error`` 这类消息字段** —— 消息是给人看的，
#: 拿去跟厂商对账没有意义，还容易把一句报错文案误当成错误码存进台账。
PEER_CODE_KEYS: tuple[str, ...] = (
    "code",
    "error_code",
    "errorCode",
    "errcode",
    "errCode",
    "bizCode",
    "biz_code",
    "resultCode",
    "result_code",
)


def _peer_error_code(body: bytes) -> str:
    """从响应体里取**对端的业务错误码**（取不到就返回空串）。

    只在**确实是码形态**时才认（大写字母 / 数字 / 下划线 / 中划线 / 点，
    长度 ≤ 64）—— 防止把一句中文报错文案当成错误码存进台账。
    """

    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return ""

    def _pick(source: Any) -> str:
        if not isinstance(source, dict):
            return ""
        for name in PEER_CODE_KEYS:
            value = source.get(name)
            if value is None:
                continue
            text = str(value).strip()
            if not text or len(text) > 64:
                continue
            if not all(ch.isalnum() or ch in "._-" for ch in text):
                continue
            return text
        return ""

    found = _pick(payload)
    if found:
        return found
    if isinstance(payload, dict):
        nested = payload.get("error")
        if isinstance(nested, dict):
            return _pick(nested)
    return ""


class ReportClientError(RuntimeError):
    """一次出站失败：稳定错误码 + 原因摘要 + 可重投标记。

    ``retryable`` 只表示「**同一份请求再发一次有意义**」：401 / 403 与 4xx 不
    重试（重试只会拿到同样的错误），超时 / 5xx / 429 才重试。退避重试循环由
    :mod:`infection_scan.outbound.retry` 落地。

    ``peer_error_code`` 是**对端给的业务错误码，原样留档**（任务 id 41）：
    对端回什么就记什么，**不翻译、不丢弃** —— 院方要拿原码去找厂商追查；
    本地的稳定错误码另记一栏（``code``），两者分开存。
    """

    def __init__(
        self,
        message: str,
        code: str,
        *,
        detail: str = "",
        retryable: bool = False,
        status: int | None = None,
        peer_error_code: str = "",
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail
        self.retryable = retryable
        self.status = status
        self.peer_error_code = str(peer_error_code or "")

    @property
    def hint(self) -> str:
        """院方可执行的修复建议（无建议时返回空串）。"""

        return HINTS.get(self.code, "")

    def __str__(self) -> str:  # pragma: no cover - 仅用于日志展示
        return f"[{self.code}] {self.message}"



# ---------------------------------------------------------------------------
# 契约
# ---------------------------------------------------------------------------


def load_contract(path: Path | None = None) -> dict[str, Any]:
    """读出上报字段契约（随包分发的那一份）。

    契约读不到 → 抛 ``REPORT_CONTRACT_UNREADABLE``：**没有契约就不写回**
    （宁可不上报，也不按一份不明来源的字段表发出去）。
    """

    target = Path(path) if path is not None else CONTRACT_PATH
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ReportClientError(
            f"上报字段契约读不到：{target}",
            ReportErrorCode.REPORT_CONTRACT_UNREADABLE,
            detail=f"{type(exc).__name__}: {exc}"[:200],
        ) from exc
    if not isinstance(payload, dict) or "fields" not in payload:
        raise ReportClientError(
            f"上报字段契约结构不对：{target}",
            ReportErrorCode.REPORT_CONTRACT_UNREADABLE,
        )
    return payload


def _contract_fields(contract: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [dict(item) for item in contract.get("fields", [])]


def _enum_values(contract: Mapping[str, Any], name: str) -> tuple[str, ...]:
    enums = contract.get("enums", {})
    values = enums.get(name) if isinstance(enums, Mapping) else None
    if not values:
        raise ReportClientError(
            f"契约里没有枚举 {name!r}",
            ReportErrorCode.REPORT_CONTRACT_UNREADABLE,
        )
    return tuple(str(item) for item in values)


# ---------------------------------------------------------------------------
# 上报字段集
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ReportCase:
    """一条待上报病例的**上报字段集**（附录 A.2 最小数据量）。

    字段名与 :mod:`outbound.field_contract` 的契约逐条对应。**不要在别处
    再写一份**：构造 body 与契约校验都读这一份。

    ``None`` 与「空」是两回事：

    * ``None`` —— 该来源**未取到**（不可判定）→ 拒绝写回，不按空值采信；
    * ``""`` / ``[]`` —— 取到了但值为空 → 该字段按契约的必填规则处理。
    """

    monitor_month: str = ""
    inpatient_no: str = ""
    inpatient_times: int | None = None
    dept_code: str = ""
    dept_name: str = ""
    bed_no: str | None = None
    sex: str = ""
    age: int | None = None
    admission_date: str = ""
    discharge_date: str = ""
    inpatient_days: int | None = None
    cost_total: Decimal | float | int | None = None
    diagnosis: list[dict[str, Any]] = field(default_factory=list)
    disease_outcome: str = ""
    incision_type: str = ""
    infection_date: str = ""
    infection_diagnosis: list[str] = field(default_factory=list)
    infection_relation: str = ""
    risk_factors: list[str] | None = None
    culture_specimen: str = ""
    culture_send_date: str = ""
    pathogen_name: str = ""
    susceptibility_result: list[dict[str, Any]] = field(default_factory=list)
    antibiotic_usage: list[dict[str, Any]] = field(default_factory=list)
    temperature_record: list[dict[str, Any]] = field(default_factory=list)

    def as_mapping(self) -> dict[str, Any]:
        """按契约字段顺序展开成字典（顺序固定 → 请求体逐字节可复现）。"""

        contract = load_contract()
        order = contract.get("field_order") or [item["name"] for item in contract["fields"]]
        values = {
            "monitor_month": self.monitor_month,
            "inpatient_no": self.inpatient_no,
            "inpatient_times": self.inpatient_times,
            "dept_code": self.dept_code,
            "dept_name": self.dept_name,
            "bed_no": self.bed_no,
            "sex": self.sex,
            "age": self.age,
            "admission_date": self.admission_date,
            "discharge_date": self.discharge_date,
            "inpatient_days": self.inpatient_days,
            "cost_total": self.cost_total,
            "diagnosis": self.diagnosis,
            "disease_outcome": self.disease_outcome,
            "incision_type": self.incision_type,
            "infection_date": self.infection_date,
            "infection_diagnosis": self.infection_diagnosis,
            "infection_relation": self.infection_relation,
            "risk_factors": self.risk_factors,
            "culture_specimen": self.culture_specimen,
            "culture_send_date": self.culture_send_date,
            "pathogen_name": self.pathogen_name,
            "susceptibility_result": self.susceptibility_result,
            "antibiotic_usage": self.antibiotic_usage,
            "temperature_record": self.temperature_record,
        }
        return {name: values.get(name) for name in order if name in values}


@dataclass(frozen=True)
class BuildResult:
    """body 构造结果。

    * ``body`` —— 请求体（字段顺序固定，可逐字节复现）；
    * ``waived`` —— 因院内脱敏口径未随上报带出的字段（**可审计**：被豁免的
      字段名落在回执台账里，不静默丢）。
    """

    body: dict[str, Any]
    waived: tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# 字段校验
# ---------------------------------------------------------------------------


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float, Decimal)) and not isinstance(value, bool)


def _type_ok(value: Any, type_name: str) -> bool:
    if type_name == "string":
        return isinstance(value, str)
    if type_name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if type_name == "decimal":
        return _is_number(value)
    if type_name == "number":
        return _is_number(value)
    if type_name == "date":
        if not isinstance(value, str) or not DATE_PATTERN.match(value):
            return False
        try:
            date.fromisoformat(value)
        except ValueError:
            return False
        return True
    if type_name == "array":
        return isinstance(value, list)
    if type_name == "object":
        return isinstance(value, Mapping)
    return False


def _item_ok(item: Any, item_type: str, item_fields: Mapping[str, str]) -> bool:
    if item_type == "string":
        return isinstance(item, str)
    if item_type == "object":
        if not isinstance(item, Mapping):
            return False
        for key, type_name in item_fields.items():
            if key not in item:
                return False
            if not _type_ok(item[key], type_name):
                return False
        return True
    return True


def validate_body(
    body: Mapping[str, Any], contract: Mapping[str, Any] | None = None
) -> list[tuple[str, str, str]]:
    """按契约逐条校验 body。

    返回**问题清单**（``(错误码, 字段名, 原因)``）；空清单 = 契约通过。
    校验是**只读**的：不改 body、不填默认值 —— 不合契约就由调用方拒绝外发。
    """

    contract = contract if contract is not None else load_contract()
    problems: list[tuple[str, str, str]] = []
    enums = contract.get("enums", {}) if isinstance(contract.get("enums"), Mapping) else {}

    for spec in _contract_fields(contract):
        name = str(spec.get("name", ""))
        required = bool(spec.get("required"))
        present = name in body
        if not present:
            # 可按院内脱敏口径豁免的字段（床号）不在 body 里是**允许**的：
            # 豁免事实记进 BuildResult.waived，不算缺项。
            if required and not spec.get("waivable_by_policy"):
                problems.append(
                    (ReportErrorCode.REPORT_FIELD_MISSING, name, "必填字段不在请求体里")
                )
            continue

        value = body[name]
        if value is None:
            if required:
                problems.append(
                    (
                        ReportErrorCode.REPORT_FIELD_UNDETERMINED,
                        name,
                        "该来源未取到（不可判定），不按空值写回",
                    )
                )
            continue

        type_name = str(spec.get("type", ""))
        if not _type_ok(value, type_name):
            problems.append(
                (
                    ReportErrorCode.REPORT_FIELD_TYPE_INVALID,
                    name,
                    f"类型应为 {type_name}，实际 {type(value).__name__}",
                )
            )
            continue

        if isinstance(value, str) and not value.strip() and required:
            problems.append(
                (ReportErrorCode.REPORT_FIELD_MISSING, name, "必填字段为空")
            )
            continue

        if type_name == "array":
            item_type = str(spec.get("item_type", "string"))
            item_fields = spec.get("item_fields", {}) or {}
            enum_name = spec.get("enum")
            allowed = (
                tuple(str(x) for x in enums.get(enum_name, []))
                if isinstance(enum_name, str)
                else ()
            )
            if not value and required and spec.get("empty_not_allowed"):
                problems.append(
                    (
                        ReportErrorCode.REPORT_FIELD_UNDETERMINED,
                        name,
                        "取值不可判定（「无」与「未记录」不可区分），不按空列表写回",
                    )
                )
                continue
            for index, item in enumerate(value):
                if not _item_ok(item, item_type, item_fields):
                    problems.append(
                        (
                            ReportErrorCode.REPORT_FIELD_TYPE_INVALID,
                            name,
                            f"第 {index + 1} 项不符合 {item_type} 结构",
                        )
                    )
                    break
                if allowed and isinstance(item, str) and item not in allowed:
                    problems.append(
                        (
                            ReportErrorCode.REPORT_FIELD_ENUM_OUT_OF_DOMAIN,
                            name,
                            f"第 {index + 1} 项取值越出允许值域：{item}",
                        )
                    )
                    break
            continue

        enum_name = spec.get("enum")
        if isinstance(enum_name, str):
            allowed = _enum_values(contract, enum_name)
            if value not in allowed:
                problems.append(
                    (
                        ReportErrorCode.REPORT_FIELD_ENUM_OUT_OF_DOMAIN,
                        name,
                        f"取值越出允许值域：{value}（允许：{' / '.join(allowed)}）",
                    )
                )

    return problems


def build_body(
    case: ReportCase,
    *,
    contract: Mapping[str, Any] | None = None,
    bed_no_policy: str = "omit",
) -> BuildResult:
    """按契约构造上报 body（**不合契约就抛错，绝不发出去**）。

    * ``bed_no_policy`` —— ``omit``（默认，不带床号）/ ``raw`` / ``masked``；
      被口径豁免的字段记进 :attr:`BuildResult.waived`（可审计）。
    * **姓名 / 身份证不出现在 body 里**（上报体白名单校验）。
    """

    contract = contract if contract is not None else load_contract()
    values = case.as_mapping()

    waived: list[str] = []
    for spec in _contract_fields(contract):
        name = str(spec.get("name", ""))
        if not spec.get("waivable_by_policy"):
            continue
        policy = str(spec.get("policy", ""))
        if policy != "bed_no_policy":
            continue
        try:
            resolved = bed_no_for_report(values.get(name), bed_no_policy)
        except ValueError as exc:
            raise ReportClientError(
                str(exc),
                ReportErrorCode.REPORT_POLICY_INVALID,
                detail=str(exc),
            ) from exc
        if resolved is None:
            values.pop(name, None)
            waived.append(name)
        else:
            values[name] = resolved

    # 契约里没有的字段不进 body（多传字段 = 把院内口径外的东西发出去）
    allowed_names = {str(spec.get("name", "")) for spec in _contract_fields(contract)}
    body = {name: value for name, value in values.items() if name in allowed_names}

    assert_report_body_allowed(body)

    problems = validate_body(body, contract)
    if problems:
        code, field_name, reason = problems[0]
        raise ReportClientError(
            f"上报字段不合契约：{field_name} —— {reason}",
            code,
            detail="；".join(f"{item[1]}：{item[2]}" for item in problems),
        )

    if not PERIOD_PATTERN.match(str(body.get("monitor_month", ""))):
        raise ReportClientError(
            f"监测月份格式非法：{body.get('monitor_month')!r}（应为 YYYY-MM）",
            ReportErrorCode.REPORT_PERIOD_INVALID,
        )

    return BuildResult(body=body, waived=tuple(waived))


# ---------------------------------------------------------------------------
# 传输层
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TransportResponse:
    """一次 HTTP 响应（只保留状态码、原始字节与响应头）。"""

    status: int
    body: bytes = b""
    headers: Mapping[str, str] = field(default_factory=dict)


class Transport(Protocol):
    """出站 HTTP 传输协议。

    超时抛 ``TimeoutError``、连不上抛 ``ConnectionError``；HTTP 错误状态**不抛
    异常**，按 :attr:`TransportResponse.status` 返回，由调用方判错误码。
    """

    def post_json(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        body: bytes,
        timeout_s: float,
    ) -> TransportResponse:
        """发一次 POST；返回状态码与原始响应体。"""


class HttpxTransport:
    """默认传输实现：``httpx``（出站专用，plan.md 技术栈已列该依赖）。

    * 超时 → ``TimeoutError``；连接失败 → ``ConnectionError``。
    * 4xx / 5xx **不抛异常**，按状态码返回，由 :class:`ReportClient` 判错误码。
    """

    def post_json(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        body: bytes,
        timeout_s: float,
    ) -> TransportResponse:
        if httpx is None:  # pragma: no cover - 依赖缺失路径
            raise ReportClientError(
                "出站写回需要 httpx 依赖，请在部署环境执行 pip install -r requirements.txt",
                ReportErrorCode.REPORT_CREDENTIAL_MISSING,
                detail="httpx 未安装",
            )
        try:
            response = httpx.post(
                url, content=body, headers=dict(headers), timeout=timeout_s
            )
        except httpx.TimeoutException as exc:
            raise TimeoutError(f"请求超时：{exc}") from exc
        except httpx.HTTPError as exc:
            raise ConnectionError(f"无法连接院感监测系统：{exc}") from exc
        return TransportResponse(
            status=int(response.status_code),
            body=response.content,
            headers={k.lower(): v for k, v in response.headers.items()},
        )


# ---------------------------------------------------------------------------
# 候选（结构化类型，确认门与出站之间不互相 import）
# ---------------------------------------------------------------------------


class ReportCandidate(Protocol):
    """出站只认候选的这几个属性（确认门那侧的 ``CandidateRecord`` 满足）。"""

    case_key: str
    period: str
    rule_version: str
    status: str
    idempotency_key: str


#: 已确认状态（唯一允许写回的候选状态）
STATUS_CONFIRMED = "confirmed"


# ---------------------------------------------------------------------------
# 客户端
# ---------------------------------------------------------------------------


class ReportClient:
    """院感监测系统上报客户端。

    用法::

        client = ReportClient.from_config(Config.from_env())
        receipt = client.submit(candidate, report_case)

    **凭据只从环境变量读**：``from_config`` 取 ``$infection_report_base_url`` /
    ``$infection_report_token``；缺任一项 → 构造期就报
    ``REPORT_CREDENTIAL_MISSING``，**不落到任何默认地址**。
    """

    def __init__(
        self,
        *,
        base_url: str | None,
        token: str | None,
        transport: Transport | None = None,
        timeout_s: float = DEFAULT_REPORT_TIMEOUT_S,
        bed_no_policy: str = "omit",
        endpoint_path: str = REPORT_CASES_PATH,
    ) -> None:
        self.base_url = (base_url or "").rstrip("/")
        self.token = token or ""
        self.timeout_s = float(timeout_s)
        self.bed_no_policy = bed_no_policy
        self.endpoint_path = endpoint_path
        self._transport = transport if transport is not None else HttpxTransport()
        #: 最近一次请求的摘要（回执台账留档用；**不含字段明文**）。
        self.last_request_summary: dict[str, Any] = {}
        #: 最近一次响应的摘要（HTTP 状态 + 对端错误码）。
        self.last_response_summary: str = ""

    @classmethod
    def from_config(
        cls,
        config: Config,
        *,
        transport: Transport | None = None,
        bed_no_policy: str | None = None,
    ) -> "ReportClient":
        """从环境变量装载的 :class:`Config` 构造客户端。

        缺凭据 → 抛 ``REPORT_CREDENTIAL_MISSING``（**不**用本地默认端点兜底）。
        """

        try:
            base_url = config.require("INFECTION_REPORT_BASE_URL")
            token = config.require("INFECTION_REPORT_TOKEN")
        except ConfigError as exc:
            raise ReportClientError(
                f"上报凭据缺失：{exc.message}",
                ReportErrorCode.REPORT_CREDENTIAL_MISSING,
                detail=exc.message,
            ) from exc
        return cls(
            base_url=base_url,
            token=token,
            transport=transport,
            timeout_s=float(
                getattr(config, "infection_scan_report_timeout_s", DEFAULT_REPORT_TIMEOUT_S)
                or DEFAULT_REPORT_TIMEOUT_S
            ),
            bed_no_policy=bed_no_policy
            or str(
                getattr(config, "infection_report_bed_no_policy", "omit") or "omit"
            ),
        )

    # -- 幂等键 -------------------------------------------------------------

    @staticmethod
    def idempotency_key(case_key: str, period: str, rule_version: str) -> str:
        """幂等键 = ``case_key|period|rule_version``（唯一真源在 checkers/rule_table）。"""

        try:
            return build_idempotency_key(case_key, period, rule_version)
        except Exception as exc:  # noqa: BLE001 - RuleTableError 的 code 透传
            raise ReportClientError(
                f"幂等键构造失败：{exc}",
                ReportErrorCode.REPORT_IDEMPOTENCY_KEY_MISMATCH,
                detail=str(exc),
            ) from exc

    # -- 出站 ---------------------------------------------------------------

    def submit(self, candidate: ReportCandidate, case: ReportCase) -> str:
        """把一条**已确认**候选写回院感监测系统，返回**回执号**。

        顺序是刻意的：**先自检、后外发** ——

        1. 凭据齐不齐；
        2. 候选是不是 ``confirmed``（不是 → 抛错，出站请求数保持 0）；
        3. 幂等键与 ``(case_key, period, rule_version)`` 对不对得上；
        4. body 合不合契约（不合 → 抛错，一个字节都不发）；
        5. 发请求、判状态码、收回执号。
        """

        if not self.base_url or not self.token:
            raise ReportClientError(
                "上报凭据未配置（地址或 token 为空），拒绝外发",
                ReportErrorCode.REPORT_CREDENTIAL_MISSING,
            )

        status = str(getattr(candidate, "status", "") or "")
        if status != STATUS_CONFIRMED:
            raise ReportClientError(
                f"候选状态 {status!r} 不是 {STATUS_CONFIRMED!r}：未经医师确认不得写回",
                ReportErrorCode.REPORT_STATUS_NOT_CONFIRMED,
                detail=f"status={status}",
            )

        case_key = str(getattr(candidate, "case_key", "") or "")
        period = str(getattr(candidate, "period", "") or "")
        rule_version = str(getattr(candidate, "rule_version", "") or "")
        if not PERIOD_PATTERN.match(period):
            raise ReportClientError(
                f"监测月份格式非法：{period!r}（应为 YYYY-MM）",
                ReportErrorCode.REPORT_PERIOD_INVALID,
            )
        key = self.idempotency_key(case_key, period, rule_version)
        declared = str(getattr(candidate, "idempotency_key", "") or "")
        if declared and declared != key:
            raise ReportClientError(
                f"幂等键与 (case_key, period, rule_version) 不一致：候选记 {declared!r}，实算 {key!r}",
                ReportErrorCode.REPORT_IDEMPOTENCY_KEY_MISMATCH,
                detail=key,
            )

        built = build_body(case, bed_no_policy=self.bed_no_policy)
        payload = json.dumps(built.body, ensure_ascii=False, sort_keys=False)
        body_bytes = payload.encode("utf-8")
        url = f"{self.base_url}{self.endpoint_path}"
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Idempotency-Key": key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        # 请求摘要（回执台账留档）：记**字段名 + 报文 sha256 + 字段数**，
        # **不记字段明文** —— 报文里可能有住院号等业务字段，明文不进台账。
        self.last_request_summary = {
            "endpoint": self.endpoint_path,
            "idempotency_key": key,
            "field_count": len(built.body),
            "field_names": ",".join(sorted(built.body.keys())),
            "body_sha256": hashlib.sha256(body_bytes).hexdigest(),
        }
        self.last_response_summary = ""

        # 出站写请求计数：**真的把请求发出去之前**才自增。
        # 前面的四道自检（凭据 / 状态 / 幂等键 / 字段契约）任一不过，
        # 都不会走到这里，计数保持 0。
        global _OUTBOUND_WRITE_ATTEMPTS
        with _OUTBOUND_WRITE_LOCK:
            _OUTBOUND_WRITE_ATTEMPTS += 1

        try:
            response = self._transport.post_json(
                url, headers=headers, body=body_bytes, timeout_s=self.timeout_s
            )
        except TimeoutError as exc:
            raise ReportClientError(
                f"上报请求超时：{exc}",
                ReportErrorCode.REPORT_TIMEOUT,
                detail=str(exc)[:200],
                retryable=True,
            ) from exc
        except ConnectionError as exc:
            raise ReportClientError(
                f"连不上院感监测系统：{exc}",
                ReportErrorCode.REPORT_UNREACHABLE,
                detail=str(exc)[:200],
                retryable=True,
            ) from exc

        return self._read_receipt(response)

    # -- 响应 ---------------------------------------------------------------

    def _read_receipt(self, response: TransportResponse) -> str:
        """按契约从响应体取回执号（取不到就是失败，不当成功）。

        **对端业务错误码原样留档**：响应体里带码（``code`` / ``error_code``
        一类字段）就把原码带走，映射成本地稳定码 ``REPORT_PEER_ERROR``
        —— 院方拿原码找厂商追查，本地码用于界面分类。
        """

        status = int(response.status)
        peer_code = _peer_error_code(response.body)
        self.last_response_summary = f"HTTP {status}" + (
            f" / 对端错误码 {peer_code}" if peer_code else ""
        )
        if status in (401, 403):
            raise ReportClientError(
                f"上报被拒（HTTP {status}）：token 过期或无权限",
                ReportErrorCode.REPORT_TOKEN_EXPIRED,
                detail=f"HTTP {status}",
                status=status,
                retryable=False,
                peer_error_code=peer_code,
            )
        if status == 429:
            raise ReportClientError(
                "上报被限流（HTTP 429）",
                ReportErrorCode.REPORT_RATE_LIMITED,
                detail="HTTP 429",
                status=status,
                retryable=True,
                peer_error_code=peer_code,
            )
        if status >= 500:
            raise ReportClientError(
                f"院感监测系统报错（HTTP {status}）",
                ReportErrorCode.REPORT_SERVER_ERROR,
                detail=f"HTTP {status}",
                status=status,
                retryable=True,
                peer_error_code=peer_code,
            )
        if status >= 400:
            if peer_code:
                raise ReportClientError(
                    f"上报被拒（HTTP {status}）：对端业务错误码 {peer_code}",
                    ReportErrorCode.REPORT_PEER_ERROR,
                    detail=f"HTTP {status} / 对端错误码 {peer_code}",
                    status=status,
                    retryable=False,
                    peer_error_code=peer_code,
                )
            raise ReportClientError(
                f"上报被拒（HTTP {status}）",
                ReportErrorCode.REPORT_BAD_STATUS,
                detail=f"HTTP {status}",
                status=status,
                retryable=False,
                peer_error_code=peer_code,
            )
        if not 200 <= status < 300:
            raise ReportClientError(
                f"上报响应状态异常（HTTP {status}）",
                ReportErrorCode.REPORT_BAD_STATUS,
                detail=f"HTTP {status}",
                status=status,
                peer_error_code=peer_code,
            )

        try:
            payload = json.loads(response.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ReportClientError(
                "上报响应体不是合法 JSON",
                ReportErrorCode.REPORT_BAD_RESPONSE,
                detail=f"{type(exc).__name__}: {exc}"[:200],
                status=status,
            ) from exc
        if not isinstance(payload, dict):
            raise ReportClientError(
                "上报响应体不是 JSON 对象",
                ReportErrorCode.REPORT_BAD_RESPONSE,
                detail=f"顶层类型 {type(payload).__name__}",
                status=status,
            )

        receipt = str(payload.get("receipt_no") or "").strip()
        if not receipt:
            raise ReportClientError(
                "上报响应里没有回执号（receipt_no），不算已上报",
                ReportErrorCode.REPORT_RECEIPT_MISSING,
                detail="响应字段名与契约不符",
                status=status,
            )
        return receipt


class ReportSubmitter:
    """一次性上报函数（可调用对象），额外暴露**请求 / 响应摘要**。

    回执台账要留「报出去的到底是什么、对端回了什么」，但**不落字段明文**
    （报文里可能有住院号等业务字段）。这里把摘要挂在提交器上，
    写回流程在成功 / 失败时各取一次，落进 ``reports`` 表。
    """

    def __init__(
        self,
        client: ReportClient,
        case_lookup: Callable[[Any], ReportCase],
    ) -> None:
        self.client = client
        self.case_lookup = case_lookup
        #: 已发次数（供自检与测试断言）
        self.calls = 0

    def __call__(self, candidate: Any) -> str:
        self.calls += 1
        return self.client.submit(candidate, self.case_lookup(candidate))

    @property
    def last_request_summary(self) -> dict[str, Any]:
        """最近一次请求的摘要（字段名 + sha256 + 字段数，**无明文**）。"""

        return dict(self.client.last_request_summary or {})

    @property
    def last_response_summary(self) -> str:
        """最近一次响应的摘要（HTTP 状态 + 对端错误码）。"""

        return str(self.client.last_response_summary or "")


def make_reporter(
    client: ReportClient,
    case_lookup: Callable[[Any], ReportCase],
) -> "ReportSubmitter":
    """造一个能直接塞进 :meth:`confirm.gate.ConfirmGate.submit` 的上报函数。

    ``case_lookup`` 把候选行解析成上报字段集（病例基础视图 + 病原学事实）。
    返回的对象**签名与 ``confirm.gate.Reporter`` 一致**（收候选行、返回回执号），
    另附 :attr:`ReportSubmitter.last_request_summary` /
    :attr:`ReportSubmitter.last_response_summary` 两个摘要属性，
    供回执台账留档。
    """

    return ReportSubmitter(client, case_lookup)


# ---------------------------------------------------------------------------
# 上报字段集装配
# ---------------------------------------------------------------------------


def report_case_from_rows(
    *,
    period: str,
    base_row: Mapping[str, Any],
    facts: Mapping[str, Any],
) -> ReportCase:
    """把「病例基础视图行 + 病原学回报事实」装配成 :class:`ReportCase`。

    * ``base_row`` —— 病例基础视图的一行（住院号 / 性别 / 年龄 / 床号 /
      入院出院日期 / 住院天数 / 住院费用 / 科室 / 疾病转归 / 切口类型）；
    * ``facts`` —— 病原学回报事实（标本 / 送检日期 / 病原体 / 药敏 / 诊断 /
      抗菌药物 / 体温 / 感染日期 / 感染诊断 / 关系 / 风险因素）。

    两个来源**分开放**：视图给「谁、什么时候、多少钱」，回报给「查到了什么」。
    缺项一律落 ``None``（不可判定），**不拿别的字段顶替**。
    """

    def _text(source: Mapping[str, Any], *keys: str) -> str:
        for key in keys:
            if key in source and source[key] is not None:
                return str(source[key]).strip()
        return ""

    def _int(source: Mapping[str, Any], *keys: str) -> int | None:
        for key in keys:
            if key not in source or source[key] is None:
                continue
            value = source[key]
            if isinstance(value, bool):
                continue
            if isinstance(value, int):
                return value
            try:
                return int(str(value).strip())
            except (TypeError, ValueError):
                continue
        return None

    def _number(source: Mapping[str, Any], *keys: str) -> Decimal | float | int | None:
        for key in keys:
            if key not in source or source[key] is None:
                continue
            value = source[key]
            if isinstance(value, bool):
                continue
            if _is_number(value):
                return value
            try:
                return Decimal(str(value).strip())
            except Exception:  # noqa: BLE001 - 非法数值按「取不到」处理
                continue
        return None

    def _date(source: Mapping[str, Any], *keys: str) -> str:
        for key in keys:
            if key not in source or source[key] is None:
                continue
            value = source[key]
            if isinstance(value, (date, datetime)):
                return value.isoformat()[:10]
            text = str(value).strip()
            if DATE_PATTERN.match(text):
                return text
        return ""

    def _list(source: Mapping[str, Any], *keys: str) -> Any:
        for key in keys:
            if key in source:
                value = source[key]
                if value is None:
                    return None
                if isinstance(value, list):
                    return list(value)
                if isinstance(value, tuple):
                    return list(value)
                return [value]
        return None

    def _diagnosis(source: Mapping[str, Any], *keys: str) -> list[dict[str, Any]]:
        rows = _list(source, *keys) or []
        result: list[dict[str, Any]] = []
        for row in rows:
            if isinstance(row, Mapping):
                result.append(
                    {
                        "name": str(row.get("name", row.get("诊断名称", "")) or "").strip(),
                        "code": str(row.get("code", row.get("诊断编码", "")) or "").strip(),
                    }
                )
            else:
                result.append({"name": str(row).strip(), "code": ""})
        return result

    def _named_pairs(source: Mapping[str, Any], *keys: str) -> list[dict[str, Any]]:
        rows = _list(source, *keys) or []
        result: list[dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            result.append({k: v for k, v in row.items()})
        return result

    risk_factors = _list(facts, "risk_factors", "风险因素")
    if risk_factors is None:
        risk_factors = _list(base_row, "risk_factors", "风险因素")

    return ReportCase(
        monitor_month=period,
        inpatient_no=_text(base_row, "inpatient_no", "住院号"),
        inpatient_times=_int(base_row, "inpatient_times", "住院次数"),
        dept_code=_text(base_row, "dept_code", "科室编码"),
        dept_name=_text(base_row, "dept_name", "科室名称", "科室"),
        bed_no=_text(base_row, "bed_no", "床号") or None,
        sex=_text(base_row, "sex", "性别"),
        age=_int(base_row, "age", "年龄"),
        admission_date=_date(base_row, "admission_date", "入院日期"),
        discharge_date=_date(base_row, "discharge_date", "出院日期"),
        inpatient_days=_int(base_row, "inpatient_days", "住院天数"),
        cost_total=_number(base_row, "cost_total", "住院费用"),
        diagnosis=_diagnosis(facts, "diagnosis", "疾病诊断")
        or _diagnosis(base_row, "diagnosis", "疾病诊断"),
        disease_outcome=_text(base_row, "disease_outcome", "疾病转归"),
        incision_type=_text(facts, "incision_type", "切口类型")
        or _text(base_row, "incision_type", "切口类型"),
        infection_date=_date(facts, "infection_date", "感染日期"),
        infection_diagnosis=[
            str(item).strip()
            for item in (_list(facts, "infection_diagnosis", "感染诊断") or [])
            if str(item).strip()
        ],
        infection_relation=_text(facts, "infection_relation", "感染与原发疾病的关系"),
        risk_factors=[str(item).strip() for item in risk_factors]
        if risk_factors is not None
        else None,
        culture_specimen=_text(facts, "culture_specimen", "标本名称", "标本类型"),
        culture_send_date=_date(facts, "culture_send_date", "送检日期"),
        pathogen_name=_text(facts, "pathogen_name", "病原体名称"),
        susceptibility_result=_named_pairs(
            facts, "susceptibility_result", "药敏结果", "susceptibility"
        ),
        antibiotic_usage=_named_pairs(facts, "antibiotic_usage", "抗菌药物", "antibiotic_order"),
        temperature_record=_named_pairs(facts, "temperature_record", "体温记录", "temperature"),
    )
