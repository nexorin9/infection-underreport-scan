"""入站③：集成平台 REST + HL7 v2 前置机 adapter。

院感筛查的第三条真实取数形态：**院内集成平台**。形态有两种落法：

* **REST 分页拉取**：``GET {lis_base_url}/api/v1/culture-results``，
  ``Authorization: Bearer $lis_token``；分页逐页取，取到的页**照常入库**，
  中断的页记为「待补取」并带页码 —— **不得把半批当全批**。
* **HL7 v2 前置机落盘**：前置机把 ORU^R01 报文落成文件（见
  :mod:`infection_scan.ingest.hl7`），由 ``$infection_scan_hl7_inbox`` 指定目录。

两条落法归一成与其他两路入站（只读 SQL 视图、文件投递）**同一个**内部结构
``CaseRecord``，供一致性对拍（id 5）与判定链使用。

**只读**：本模块只对院内集成平台发 ``GET``；不写 LIS / HIS。
**凭据**：``$lis_base_url`` / ``$lis_token`` 只从环境变量读（:class:`Config`），
代码里不出现任何 token 字面量；测试只连 ``tests/`` 数据层的本地协议替身。

**五条失败路径**（各有稳定错误码；出问题不静默、不猜）：

==========================  ==============================  ==========================
失败                        错误码                          处理
==========================  ==============================  ==========================
token 过期（401）            ``LIS_API_TOKEN_EXPIRED``       整批挂起，提示重新取 token
请求超时                    ``LIS_API_TIMEOUT``             标出页码，已取页照常入库
连不上                      ``LIS_API_UNREACHABLE``         整批挂起，可重投
服务端 5xx                  ``LIS_API_SERVER_ERROR``        标出页码，该页记为待补取
响应结构不符                ``LIS_API_BAD_RESPONSE``        该页不猜字段，整批不采信
==========================  ==============================  ==========================

另有工程性错误码：``LIS_API_CREDENTIAL_MISSING``（环境变量没配）、
``LIS_API_BAD_STATUS``（非 2xx 且非 5xx）、``LIS_API_ITEM_INVALID``（单条记录字段非法）、
``LIS_API_PAGE_MISSING``（待补取页）、``LIS_API_DUPLICATE_MESSAGE``（幂等重投被去重）、
``LIS_API_SNAPSHOT_FAILED``（原始报文快照落盘失败）、以及 HL7 侧的
``HL7_MISSING_SEGMENT`` 等（见 :mod:`infection_scan.ingest.hl7`）。

**幂等**：按 ``msg_control_id`` 去重。同一条报文重复投递 **N 次只产出一条记录**，
去重计数写在结果里；持久化去重表在 id 39 的 SQLite 层落地（通过
:protocol:`MessageDedupeStore` 接口注入，本模块自带内存实现供本轮使用）。
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Protocol, Sequence

from ..config import (
    DEFAULT_API_MAX_PAGES,
    DEFAULT_API_PAGE_SIZE,
    DEFAULT_API_TIMEOUT_S,
    DEFAULT_HL7_INBOX_DIR,
    Config,
)
from ..normalize import CaseRecord, IngestIssue
from .normalize import (
    NormalizeErrorCode,
    NormalizeResult,
    RawCaseContext,
    records_from_facts,
)
from .file_adapter import FileAdapterError, decode_bytes
from .hl7 import Hl7ErrorCode, Hl7ParseError, parse_oru_r01

LOGGER = logging.getLogger(__name__)

#: 集成平台的病原学回报接口路径（相对 ``$lis_base_url``）
CULTURE_RESULTS_PATH = "/api/v1/culture-results"

#: 异常摘要截断长度（防止把长响应体写进台账与日志）
SUMMARY_MAX_LEN = 200


# ---------------------------------------------------------------------------
# 错误码与异常
# ---------------------------------------------------------------------------


class ApiErrorCode:
    """正式接口路径的稳定错误码（界面告警文案与 docs/error-codes.md 同源）。"""

    LIS_API_CREDENTIAL_MISSING = "LIS_API_CREDENTIAL_MISSING"
    LIS_API_TOKEN_EXPIRED = "LIS_API_TOKEN_EXPIRED"
    LIS_API_TIMEOUT = "LIS_API_TIMEOUT"
    LIS_API_UNREACHABLE = "LIS_API_UNREACHABLE"
    LIS_API_SERVER_ERROR = "LIS_API_SERVER_ERROR"
    LIS_API_BAD_STATUS = "LIS_API_BAD_STATUS"
    LIS_API_BAD_RESPONSE = "LIS_API_BAD_RESPONSE"
    LIS_API_PAGE_MISSING = "LIS_API_PAGE_MISSING"
    LIS_API_DUPLICATE_MESSAGE = "LIS_API_DUPLICATE_MESSAGE"
    LIS_API_ITEM_INVALID = "LIS_API_ITEM_INVALID"
    #: 同一批次内出现行级重复（标本号 + 病原体 + 送检日期 + 药物 全同）
    LIS_API_DUPLICATE_ROW = "LIS_API_DUPLICATE_ROW"
    LIS_API_SNAPSHOT_FAILED = "LIS_API_SNAPSHOT_FAILED"


#: 各类失败的院方可执行建议（doctor 自检与界面告警共用）
HINTS: Mapping[str, str] = {
    ApiErrorCode.LIS_API_CREDENTIAL_MISSING: "在部署环境的 .env 中补齐 LIS_BASE_URL 与 LIS_TOKEN 后重启服务",
    ApiErrorCode.LIS_API_TOKEN_EXPIRED: "向集成平台重新申请 token 并更新 LIS_TOKEN；本产品不会拿旧 token 静默重试",
    ApiErrorCode.LIS_API_TIMEOUT: "调大 INFECTION_SCAN_API_TIMEOUT_S，或联系信息科确认集成平台是否被长事务拖住",
    ApiErrorCode.LIS_API_UNREACHABLE: "核对 LIS_BASE_URL 与院内网络策略；确认后重跑本批（可重投）",
    ApiErrorCode.LIS_API_SERVER_ERROR: "把出错页码与时间点报给集成平台厂商；本批已取到的页照常入库，缺失页可重投",
    ApiErrorCode.LIS_API_BAD_STATUS: "按状态码核对接口路径与账号权限；本产品不猜测未定义的状态码语义",
    ApiErrorCode.LIS_API_BAD_RESPONSE: "按接口字段规范核对响应体；本产品不按位置猜字段",
    ApiErrorCode.LIS_API_PAGE_MISSING: "按页码重投缺失页；已取到的页不会重复入库",
    ApiErrorCode.LIS_API_DUPLICATE_MESSAGE: "无需处理：同一条消息控制号已入库，本产品已按 msg_control_id 去重",
    ApiErrorCode.LIS_API_ITEM_INVALID: "按提示补齐该条记录的必填字段后重投该条；其余条目不受影响",
    ApiErrorCode.LIS_API_DUPLICATE_ROW: "确认该条是否重复投递；重复行已按业务键去重，不会产生第二条候选",
    ApiErrorCode.LIS_API_SNAPSHOT_FAILED: "检查快照目录的可写权限；快照仅用于复现，不影响入库",
}


class ApiAdapterError(RuntimeError):
    """一条接口取数失败：稳定错误码 + 载体 + 页码 + 原因摘要 + 可重投标记。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        source: str = "",
        page: int | None = None,
        hint: str = "",
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.source = source
        self.page = page
        self.hint = hint or HINTS.get(code, "")
        self.retryable = retryable

    def as_issue(self) -> IngestIssue:
        """转成统一的摄入问题登记结构（供待人工处理清单落地）。"""

        parts = [self.code, self.source or "集成平台接口"]
        if self.page is not None:
            parts.append(f"第 {self.page} 页")
        parts.append(self.message)
        if self.hint:
            parts.append(f"建议：{self.hint}")
        return IngestIssue(
            error_code=self.code,
            source=self.source or "集成平台接口",
            row=None,
            column=None if self.page is None else f"page={self.page}",
            detail="｜".join(part for part in parts if part),
            retryable=self.retryable,
        )


# ---------------------------------------------------------------------------
# 传输层：协议与实现分离，测试可用本地协议替身，产线用真实 HTTP
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HttpResponse:
    """一次 HTTP 响应（只保留状态码、原始字节与响应头）。"""

    status: int
    body: bytes = b""
    headers: Mapping[str, str] = field(default_factory=dict)


class Transport(Protocol):
    """出站 HTTP 传输协议。"""

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        params: Mapping[str, str],
        timeout_s: float,
    ) -> HttpResponse:
        """发一次请求；超时抛 ``TimeoutError``，连不上抛 ``ConnectionError``。"""


class UrllibTransport:
    """默认传输实现：标准库 ``urllib``（不引入额外依赖）。

    * 只发 ``GET``（入站一律只读）。
    * 超时 → ``TimeoutError``；连接失败 → ``ConnectionError``。
    * HTTP 错误状态**不抛异常**，按 ``HttpResponse.status`` 返回，由调用方判定。
    """

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        params: Mapping[str, str],
        timeout_s: float,
    ) -> HttpResponse:
        if params:
            query = urllib.parse.urlencode(dict(params))
            url = f"{url}?{query}"
        request = urllib.request.Request(url, method=method.upper())
        for key, value in headers.items():
            request.add_header(key, value)
        try:
            with urllib.request.urlopen(request, timeout=timeout_s) as response:
                body = response.read()
                return HttpResponse(
                    status=int(response.status),
                    body=body,
                    headers={k.lower(): v for k, v in response.headers.items()},
                )
        except urllib.error.HTTPError as exc:  # 4xx / 5xx：交由调用方判错误码
            body = b""
            try:
                body = exc.read()
            except Exception:  # noqa: BLE001 - 读不到响应体也要报状态码
                body = b""
            return HttpResponse(
                status=int(exc.code),
                body=body,
                headers={k.lower(): v for k, v in (exc.headers or {}).items()},
            )
        except urllib.error.URLError as exc:
            reason = exc.reason
            if isinstance(reason, TimeoutError) or "timed out" in str(reason).lower():
                raise TimeoutError(f"请求超时：{reason}") from exc
            raise ConnectionError(f"无法连接集成平台：{reason}") from exc
        except TimeoutError:
            raise
        except OSError as exc:  # socket 超时在部分平台走 OSError
            if "timed out" in str(exc).lower():
                raise TimeoutError(f"请求超时：{exc}") from exc
            raise ConnectionError(f"无法连接集成平台：{exc}") from exc


# ---------------------------------------------------------------------------
# 幂等去重
# ---------------------------------------------------------------------------


class MessageDedupeStore(Protocol):
    """消息控制号去重存储（id 39 落 SQLite 唯一索引，本轮用内存实现）。"""

    def seen(self, message_id: str) -> bool:
        """该消息控制号是否已入库。"""

    def remember(self, message_id: str) -> None:
        """登记该消息控制号已入库。"""


class InMemoryDedupeStore:
    """内存去重实现：跨批次传入 ``known`` 即可延续已入库的消息控制号。"""

    def __init__(self, known: Iterable[str] = ()) -> None:
        self._seen: set[str] = {item for item in known if item}

    def seen(self, message_id: str) -> bool:
        return bool(message_id) and message_id in self._seen

    def remember(self, message_id: str) -> None:
        if message_id:
            self._seen.add(message_id)


# ---------------------------------------------------------------------------
# 结果结构
# ---------------------------------------------------------------------------


@dataclass
class ApiIngestResult:
    """一次接口摄入的结果：可用记录 + 问题清单 + 分页状态。"""

    records: list[CaseRecord] = field(default_factory=list)
    issues: list[IngestIssue] = field(default_factory=list)
    pages_fetched: list[int] = field(default_factory=list)
    missing_pages: list[int] = field(default_factory=list)
    duplicate_messages: int = 0
    snapshots: list[str] = field(default_factory=list)
    source: str = "集成平台 REST"

    @property
    def rejected_batch(self) -> bool:
        """整批拒收标记：凭据缺失 / token 过期 → 一条都不可用。"""

        return any(
            issue.error_code
            in {
                ApiErrorCode.LIS_API_CREDENTIAL_MISSING,
                ApiErrorCode.LIS_API_TOKEN_EXPIRED,
            }
            for issue in self.issues
        )

    @property
    def partial(self) -> bool:
        """部分成功标记：有页没取到（已取到的页照常入库）。"""

        return bool(self.missing_pages)

    def source_views(self) -> tuple[str, ...]:
        return (f"集成平台:{self.source}",)


# ---------------------------------------------------------------------------
# 字段映射：集成平台的报文 → 病例事实
# ---------------------------------------------------------------------------

_SPECIMEN_NO_KEYS = ("标本号", "specimen_no", "specimenNo", "specimen_id")
_SPECIMEN_TYPE_KEYS = ("标本类型", "specimen_type", "specimenType")
_PATHOGEN_KEYS = ("病原体名称", "pathogen_name", "pathogenName")
_SEND_DATE_KEYS = ("送检日期", "culture_send_date", "send_date", "sendDate")
_REPORT_TIME_KEYS = ("回报时间", "culture_report_time", "report_time", "reportTime")
_INPATIENT_NO_KEYS = ("住院号", "inpatient_no", "inpatientNo")
_INPATIENT_TIMES_KEYS = ("住院次数", "inpatient_times", "inpatientTimes", "visit_number")
_DEPT_CODE_KEYS = ("科室编码", "dept_code", "deptCode")
_DEPT_NAME_KEYS = ("科室名称", "dept_name", "deptName")
_MSG_ID_KEYS = ("msg_control_id", "msgControlId", "message_control_id", "消息控制号")
_HL7_KEYS = ("hl7", "hl7_message", "hl7Message")
_SUSCEPTIBILITY_KEYS = ("susceptibility", "药敏结果", "susceptibility_results", "药敏")
_DRUG_KEYS = ("drug", "药物名称", "drug_name")
_RESULT_KEYS = ("result", "敏感结果", "susceptibility_result")

#: 上下文四组的报文键（集成平台可随病原学回报一并返回病例上下文）
_CONTEXT_KEYS: tuple[tuple[tuple[str, ...], str, str], ...] = (
    (("诊断", "diagnosis"), "diagnosis", "HIS_诊断视图"),
    (("手术", "operation"), "operation", "HIS_手术视图"),
    (("抗菌药物", "antibiotic_order"), "antibiotic_order", "HIS_抗菌药物医嘱视图"),
    (("体温", "temperature"), "temperature", "护理_体温视图"),
)


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _first(item: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in item and item[key] not in (None, ""):
            return item[key]
    return None


def _susceptibility_of(item: Mapping[str, Any]) -> list[dict[str, str]]:
    """药敏结果：既支持数组形态，也支持扁平的单药形态。"""

    pairs: list[dict[str, str]] = []
    raw = _first(item, *_SUSCEPTIBILITY_KEYS)
    if isinstance(raw, list):
        for entry in raw:
            if not isinstance(entry, Mapping):
                continue
            drug = _text(_first(entry, *_DRUG_KEYS))
            result = _text(_first(entry, *_RESULT_KEYS))
            if drug or result:
                pairs.append({"drug": drug, "result": result})
    flat_drug = _text(_first(item, *_DRUG_KEYS))
    flat_result = _text(_first(item, *_RESULT_KEYS))
    if flat_drug and flat_result:
        pairs.append({"drug": flat_drug, "result": flat_result})
    return pairs


def _context_of(item: Mapping[str, Any]) -> RawCaseContext | None:
    """把报文里的上下文四组事实装配成 ``RawCaseContext``。

    键在 → 该来源「取到了」（列表可为空 = 该病例没有这类事实）；键不在 →
    该来源「未取到」（不可判）。**不猜、不拿别的来源顶替**：报文没给就是
    没给，按「未取到」走，比「当成没有」稳。

    报文没带任何上下文键时返回 ``None``（整个上下文都未取到）。
    """

    context = RawCaseContext()
    read_views: list[str] = []
    missing_views: list[str] = []
    for keys, field_name, source_name in _CONTEXT_KEYS:
        raw = _first(item, *keys)
        if not isinstance(raw, list):
            missing_views.append(source_name)
            continue
        read_views.append(f"集成平台:{source_name}")
        setattr(
            context,
            field_name,
            [dict(entry) for entry in raw if isinstance(entry, Mapping)],
        )
    if not read_views:
        return None
    context.source_views = tuple(read_views)
    context.missing_sources = tuple(missing_views)
    return context


# ---------------------------------------------------------------------------
# Adapter
# ---------------------------------------------------------------------------


class ApiAdapter:
    """集成平台 REST + HL7 前置机的入站 adapter。"""

    def __init__(
        self,
        config: Config,
        *,
        transport: Transport | None = None,
        timeout_s: float | None = None,
        max_pages: int | None = None,
        page_size: int | None = None,
        snapshot_dir: str | Path | None = None,
        dedupe_store: MessageDedupeStore | None = None,
    ) -> None:
        self.config = config
        self.transport = transport or UrllibTransport()
        self.timeout_s = timeout_s if timeout_s is not None else config.infection_scan_api_timeout_s
        self.max_pages = max_pages if max_pages is not None else config.infection_scan_api_max_pages
        self.page_size = page_size if page_size is not None else config.infection_scan_api_page_size
        self.snapshot_dir = Path(snapshot_dir) if snapshot_dir else None
        self.dedupe_store = dedupe_store or InMemoryDedupeStore()
        #: 本批累积的「病例事实」（一批一次归一化，见 :meth:`_flush`）
        self._facts: list[dict[str, Any]] = []
        #: 本批累积的上下文事实：``(住院号, 住院次数)`` → 上下文
        self._contexts: dict[tuple[str, int], RawCaseContext] = {}

    # -- 内部工具 ---------------------------------------------------------

    def _endpoint(self) -> str:
        base = (self.config.lis_base_url or "").rstrip("/")
        return f"{base}{CULTURE_RESULTS_PATH}"

    def _snapshot(self, page: int, body: bytes, suffix: str = ".json") -> str | None:
        """把原始报文落盘（复现用；失败不影响入库）。"""

        if self.snapshot_dir is None:
            return None
        try:
            self.snapshot_dir.mkdir(parents=True, exist_ok=True)
            path = self.snapshot_dir / f"page-{page:03d}{suffix}"
            path.write_bytes(body)
            return str(path)
        except OSError as exc:
            LOGGER.warning("原始报文快照落盘失败：%s（不影响入库）", exc)
            return None

    def _record_from_facts(
        self,
        facts: Mapping[str, Any],
        source: str,
        contexts: Mapping[tuple[str, int], RawCaseContext] | None = None,
    ) -> NormalizeResult:
        """把接口侧的一条「病例事实」交给共享归一化层。

        归一化、实体绑定（住院号 × 住院次数 → case_key）与来源清单都在
        ``ingest/normalize.py`` 里做 —— 与另两路同一段代码。
        """

        return records_from_facts(
            [facts],
            case_key_secret=self.config.case_key_secret,
            contexts=contexts,
            culture_source=source,
            keep_unbound=False,
            issue_codes={
                NormalizeErrorCode.MISSING_INPATIENT_NO: ApiErrorCode.LIS_API_ITEM_INVALID,
                NormalizeErrorCode.MISSING_INPATIENT_TIMES: ApiErrorCode.LIS_API_ITEM_INVALID,
                NormalizeErrorCode.AMBIGUOUS_INPATIENT_TIMES: ApiErrorCode.LIS_API_ITEM_INVALID,
                NormalizeErrorCode.DUPLICATE_ROW: ApiErrorCode.LIS_API_DUPLICATE_ROW,
            },
        )

    def _flush(self, result: ApiIngestResult) -> None:
        """把本批累积的病例事实**一次性**归一化。

        为什么不能一条一条归一：同一份标本的多行药敏（同一标本号 + 病原体，
        不同药物）在只读视图路与文件投递路都会归成**一条**记录、多条药敏。
        接口路若逐条归一，同一份标本就会变成 N 条记录 —— 与另两路对不上，
        候选数也会翻倍。归一化必须整批做，分组口径由共享层统一。
        """

        if not self._facts:
            return
        normalized = records_from_facts(
            self._facts,
            case_key_secret=self.config.case_key_secret,
            contexts=self._contexts or None,
            culture_source=result.source,
            keep_unbound=False,
            issue_codes={
                NormalizeErrorCode.MISSING_INPATIENT_NO: ApiErrorCode.LIS_API_ITEM_INVALID,
                NormalizeErrorCode.MISSING_INPATIENT_TIMES: ApiErrorCode.LIS_API_ITEM_INVALID,
                NormalizeErrorCode.AMBIGUOUS_INPATIENT_TIMES: ApiErrorCode.LIS_API_ITEM_INVALID,
                NormalizeErrorCode.DUPLICATE_ROW: ApiErrorCode.LIS_API_DUPLICATE_ROW,
            },
        )
        result.records.extend(normalized.records)
        result.issues.extend(normalized.issues)
        self._facts.clear()
        self._contexts.clear()

    def _dedupe(self, message_id: str, result: ApiIngestResult) -> bool:
        """按 msg_control_id 去重；返回 True 表示这条是重复投递（应跳过）。"""

        if not message_id:
            return False
        if self.dedupe_store.seen(message_id):
            result.duplicate_messages += 1
            result.issues.append(
                IngestIssue(
                    error_code=ApiErrorCode.LIS_API_DUPLICATE_MESSAGE,
                    source=result.source,
                    row=None,
                    column="msg_control_id",
                    detail=(
                        f"{ApiErrorCode.LIS_API_DUPLICATE_MESSAGE}｜消息控制号 {message_id} 已入库，"
                        "本条按幂等去重，不再产出第二条记录"
                    ),
                    retryable=False,
                )
            )
            return True
        self.dedupe_store.remember(message_id)
        return False

    def _record_from_item(self, item: Mapping[str, Any], result: ApiIngestResult) -> None:
        """把接口返回的单条记录转成「病例事实」（HL7 形态走 HL7 解析器）。

        这里**只收集事实**，不归一化：归一化整批做（见 :meth:`_flush`），
        这样同一份标本的多行药敏与另两路一样归成一条记录。
        """

        raw_hl7 = _first(item, *_HL7_KEYS)
        if isinstance(raw_hl7, str) and raw_hl7.strip():
            self._record_from_hl7_text(raw_hl7, source=result.source, result=result)
            return

        message_id = _text(_first(item, *_MSG_ID_KEYS))
        if self._dedupe(message_id, result):
            return

        inpatient_no = _text(_first(item, *_INPATIENT_NO_KEYS))
        raw_times = _first(item, *_INPATIENT_TIMES_KEYS)
        inpatient_times: int | None = None
        if isinstance(raw_times, int) and not isinstance(raw_times, bool):
            inpatient_times = raw_times
        elif isinstance(raw_times, str) and raw_times.strip().isdigit():
            inpatient_times = int(raw_times.strip())

        facts = {
            "inpatient_no": inpatient_no,
            "inpatient_times": inpatient_times,
            "dept_code": _text(_first(item, *_DEPT_CODE_KEYS)),
            "dept_name": _text(_first(item, *_DEPT_NAME_KEYS)),
            "specimen_no": _text(_first(item, *_SPECIMEN_NO_KEYS)),
            "specimen_type": _text(_first(item, *_SPECIMEN_TYPE_KEYS)),
            "pathogen_name": _text(_first(item, *_PATHOGEN_KEYS)),
            "susceptibility": _susceptibility_of(item),
            "culture_send_date": _text(_first(item, *_SEND_DATE_KEYS)) or None,
            "culture_report_time": _text(_first(item, *_REPORT_TIME_KEYS)) or None,
        }
        # 报文带了上下文四组 → 挂到该病例上（键集与只读视图路逐字段一致）
        context = _context_of(item)
        if context is not None and inpatient_no and inpatient_times is not None:
            self._contexts.setdefault((inpatient_no, inpatient_times), context)
        self._facts.append(facts)

    def _record_from_hl7_text(self, text: str, *, source: str, result: ApiIngestResult) -> None:
        try:
            message = parse_oru_r01(text, source=source)
        except Hl7ParseError as exc:
            result.issues.append(exc.as_issue())
            return

        if self._dedupe(message.msg_control_id, result):
            return

        self._facts.append(dict(message.to_facts()))
        if message.missing_fields:
            result.issues.append(
                IngestIssue(
                    error_code=Hl7ErrorCode.HL7_MISSING_FIELD,
                    source=source,
                    row=None,
                    column="、".join(message.missing_fields),
                    detail=(
                        f"{Hl7ErrorCode.HL7_MISSING_FIELD}｜报文 {message.msg_control_id or '（无控制号）'} "
                        f"缺 {'、'.join(message.missing_fields)}；该字段留空，不猜值"
                    ),
                    retryable=True,
                )
            )

    # -- REST 分页拉取 -----------------------------------------------------

    def read(self) -> ApiIngestResult:
        """按页拉取集成平台的病原学回报。

        已取到的页**照常入库**；中断的页记为「待补取」（带页码、可重投）。
        """

        result = ApiIngestResult()
        base_url = (self.config.lis_base_url or "").strip()
        token = (self.config.lis_token or "").strip()
        if not base_url or not token:
            missing = [
                name
                for name, value in (("LIS_BASE_URL", base_url), ("LIS_TOKEN", token))
                if not value
            ]
            result.issues.append(
                ApiAdapterError(
                    ApiErrorCode.LIS_API_CREDENTIAL_MISSING,
                    f"缺少环境变量：{'、'.join(missing)}",
                    source=result.source,
                    retryable=False,
                ).as_issue()
            )
            return result

        endpoint = self._endpoint()
        page = 1
        known_total_pages: int | None = None

        def _mark_missing(failed_page: int) -> list[int]:
            """一页取失败 → 该页及其之后未取到的页都记为「待补取」。"""

            if known_total_pages and known_total_pages >= failed_page:
                pages = list(range(failed_page, known_total_pages + 1))
            else:
                pages = [failed_page]
            result.missing_pages.extend(pages)
            return pages

        while page <= self.max_pages:
            try:
                response = self.transport.request(
                    "GET",
                    endpoint,
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Accept": "application/json",
                    },
                    params={"page": str(page), "page_size": str(self.page_size)},
                    timeout_s=self.timeout_s,
                )
            except TimeoutError as exc:
                result.issues.append(
                    ApiAdapterError(
                        ApiErrorCode.LIS_API_TIMEOUT,
                        f"请求超时：{str(exc)[:SUMMARY_MAX_LEN]}",
                        source=result.source,
                        page=page,
                        retryable=True,
                    ).as_issue()
                )
                _mark_missing(page)
                break
            except ConnectionError as exc:
                result.issues.append(
                    ApiAdapterError(
                        ApiErrorCode.LIS_API_UNREACHABLE,
                        f"无法连接集成平台：{str(exc)[:SUMMARY_MAX_LEN]}",
                        source=result.source,
                        page=page,
                        retryable=True,
                    ).as_issue()
                )
                _mark_missing(page)
                break

            if response.status in (401, 403):
                # token 过期：提示重新取 token，**不拿旧 token 静默重试**
                result.issues.append(
                    ApiAdapterError(
                        ApiErrorCode.LIS_API_TOKEN_EXPIRED,
                        f"集成平台返回 {response.status}，token 已失效",
                        source=result.source,
                        page=page,
                        retryable=False,
                    ).as_issue()
                )
                _mark_missing(page)
                break

            if response.status >= 500:
                result.issues.append(
                    ApiAdapterError(
                        ApiErrorCode.LIS_API_SERVER_ERROR,
                        f"集成平台返回 {response.status}",
                        source=result.source,
                        page=page,
                        retryable=True,
                    ).as_issue()
                )
                _mark_missing(page)
                break

            if response.status != 200:
                result.issues.append(
                    ApiAdapterError(
                        ApiErrorCode.LIS_API_BAD_STATUS,
                        f"集成平台返回未定义状态码 {response.status}",
                        source=result.source,
                        page=page,
                        retryable=True,
                    ).as_issue()
                )
                _mark_missing(page)
                break

            snapshot = self._snapshot(page, response.body)
            if snapshot:
                result.snapshots.append(snapshot)

            try:
                payload = json.loads(response.body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                result.issues.append(
                    ApiAdapterError(
                        ApiErrorCode.LIS_API_BAD_RESPONSE,
                        f"响应体不是合法 JSON：{str(exc)[:SUMMARY_MAX_LEN]}",
                        source=result.source,
                        page=page,
                        retryable=True,
                    ).as_issue()
                )
                result.missing_pages.append(page)
                break

            if not isinstance(payload, Mapping):
                result.issues.append(
                    ApiAdapterError(
                        ApiErrorCode.LIS_API_BAD_RESPONSE,
                        "响应体不是 JSON 对象",
                        source=result.source,
                        page=page,
                        retryable=True,
                    ).as_issue()
                )
                result.missing_pages.append(page)
                break

            items = _first(payload, "items", "data", "results", "records")
            if not isinstance(items, list):
                result.issues.append(
                    ApiAdapterError(
                        ApiErrorCode.LIS_API_BAD_RESPONSE,
                        "响应体缺少 items 数组（期望 items / data / results 之一）",
                        source=result.source,
                        page=page,
                        retryable=True,
                    ).as_issue()
                )
                result.missing_pages.append(page)
                break

            for item in items:
                if not isinstance(item, Mapping):
                    result.issues.append(
                        ApiAdapterError(
                            ApiErrorCode.LIS_API_BAD_RESPONSE,
                            f"页内条目不是对象：{_text(item)[:SUMMARY_MAX_LEN]}",
                            source=result.source,
                            page=page,
                            retryable=True,
                        ).as_issue()
                    )
                    continue
                self._record_from_item(item, result)

            result.pages_fetched.append(page)

            total_pages = _first(payload, "total_pages", "totalPages", "page_count")
            if isinstance(total_pages, int) and total_pages > 0:
                known_total_pages = total_pages
                if page >= total_pages:
                    break
                page += 1
                continue

            next_page = _first(payload, "next", "next_page")
            if isinstance(next_page, int) and next_page > page:
                page = next_page
                continue

            if not items:
                break
            page += 1

        if result.missing_pages:
            result.issues.append(
                ApiAdapterError(
                    ApiErrorCode.LIS_API_PAGE_MISSING,
                    "待补取页：" + "、".join(str(p) for p in result.missing_pages),
                    source=result.source,
                    retryable=True,
                ).as_issue()
            )
        self._flush(result)
        return result

    # -- HL7 前置机落盘 ---------------------------------------------------

    def read_hl7_dir(self, inbox: str | Path | None = None) -> ApiIngestResult:
        """读取前置机落盘的 HL7 报文目录（``$infection_scan_hl7_inbox``）。"""

        directory = Path(inbox) if inbox else Path(self.config.infection_scan_hl7_inbox)
        result = ApiIngestResult(source=f"HL7 落盘 {directory.name}")
        if not directory.exists():
            result.issues.append(
                ApiAdapterError(
                    ApiErrorCode.LIS_API_CREDENTIAL_MISSING,
                    f"HL7 落盘目录不存在：{directory}",
                    source=result.source,
                    retryable=True,
                ).as_issue()
            )
            return result

        for path in sorted(directory.iterdir()):
            if not path.is_file() or path.suffix.lower() not in {".hl7", ".txt", ".dat"}:
                continue
            raw = path.read_bytes()
            try:
                text, _encoding = decode_bytes(raw, source=path.name)
            except FileAdapterError as exc:
                result.issues.append(exc.as_issue())
                continue
            self._record_from_hl7_text(text, source=path.name, result=result)
        self._flush(result)
        return result


def default_hl7_inbox(config: Config) -> str:
    """HL7 落盘目录（环境变量 ``INFECTION_SCAN_HL7_INBOX``）。"""

    return config.infection_scan_hl7_inbox or DEFAULT_HL7_INBOX_DIR
