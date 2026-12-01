"""上报写回的失败恢复：指数退避重试 → ``pending`` → 界面顶部告警 + 回执台账。

**这一层解决什么**

写回院感监测系统这一路 outbound HTTP 天然会失败：网络抖一下、对端在跑长事务、
token 过期、限流。失败之后如果只抛一个异常就没了，院感科看到的只是「报不上去」，
既不知道**试了几次**、**最后一次错在哪**、也不知道**要不要重投**。这一层把
三件事钉死：

1. **该重试的才重试**（超时 / 5xx / 429），**不该重试的一次都不试**
   （401 / 403 与 4xx —— 重试只会拿到同样的错，还白占对端的配额）；
2. **退避是指数的**（不是固定间隔连打三次把对端打挂），间隔可配；
3. **重试用尽之后不留黑箱**：稳定错误码 ``OUTBOUND_RETRY_EXHAUSTED`` 落回执
   台账，上报意向转 ``pending``，界面顶部告警区出现这条待重投的候选，
   文案里写清**错误码**与**院方该做什么**。

**机制来源（源产品同构）**

源产品用 ``utils.py:528-606`` 的 ``Retrying`` 控制模型端点的重试：
``max_attempts`` / ``wait_seconds`` / ``exponential_base`` / ``jitter`` /
``retry_predicate`` / ``reraise``，退避公式是
``delay *= exponential_base * (1 + jitter * random())``。本轮**同构换对象**：

===================  ==================================================
源产品（模型端点）    本轮（院感监测系统上报接口）
===================  ==================================================
``Retrying``          :func:`submit_with_retry`
``retry_predicate``   ``ReportClientError.retryable``（任务 id 14 已落）
``max_attempts``      :attr:`RetryPolicy.max_attempts`（默认 3 = 首发 + ≤2 次退避）
``exponential_base``  :attr:`RetryPolicy.exponential_base`
``jitter``            :attr:`RetryPolicy.jitter`
``reraise``           始终把最后一个错原样抛出（**不吞异常**）
===================  ==================================================

**有意改写三处**：①源产品的重试是**闭包内**的、只管重试本身，本轮把它接到
**回执台账**上——每次尝试都落一条可复核的记录（错误码 / 对端原码 / 退避间隔）；
②源产品重试用尽后只抛最后一个异常，本轮抛
:class:`RetryExhaustedError`（带 ``last_code`` / ``peer_error_code`` /
``attempts`` / ``delays``），**最后那次的错不会被重试过程吃掉**；
③源产品的退避对象是模型请求，本轮的对象是**院内上报**——因此重试预算很小
（≤2 次），宁可让人工重投，也不占着对端的写接口连续打三次。

**三条纪律**：

1. **失败不静默改数据** —— 重试用尽后候选**仍为 ``confirmed``**
   （它仍是漏报率分子里的一条：已确认但没报出去，正是漏报率要抓的）；
   转 ``pending`` 的是**上报意向**与**回执行**；
2. **对端业务错误码原样留档** —— 对端给什么码就记什么码
   （``peer_error_code``），本地的稳定错误码另记一栏，
   **不把对端的码翻译掉**（院方要拿原码去找厂商追查）；
3. **同幂等键重投不产生第二条记录** —— 回执台账的幂等键唯一索引 +
   写前检查双保险（见 :meth:`infection_scan.store.Store.ensure_report`）。
"""

from __future__ import annotations

import random
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Sequence

from .client import ReportClientError, ReportErrorCode

__all__ = [
    "AttemptRecord",
    "OutboundErrorCode",
    "PendingAlert",
    "RetryExhaustedError",
    "RetryOutcome",
    "RetryPolicy",
    "build_pending_alerts",
    "submit_with_retry",
]


class OutboundErrorCode:
    """写回失败恢复这条路的稳定错误码（界面告警文案与 docs 同源）。"""

    #: 退避重试用尽（超时 / 5xx / 429 连着失败）—— 转 pending，等人工重投
    OUTBOUND_RETRY_EXHAUSTED = "OUTBOUND_RETRY_EXHAUSTED"
    #: 业务错误不重试（401 / 403 与 4xx）—— 一次都不试，直接记错误码
    OUTBOUND_NOT_RETRYABLE = "OUTBOUND_NOT_RETRYABLE"
    #: 对端给了业务错误码 —— 映射到本地稳定码，**原码另行留档**
    OUTBOUND_PEER_ERROR = "OUTBOUND_PEER_ERROR"
    #: 重试策略配置非法（次数、退避间隔等）
    OUTBOUND_POLICY_INVALID = "OUTBOUND_POLICY_INVALID"


#: 各类失败的院方可执行建议（界面顶部告警文案与 doctor 自检共用同一份）
HINTS: Mapping[str, str] = {
    OutboundErrorCode.OUTBOUND_RETRY_EXHAUSTED: (
        "已按指数退避自动重试仍失败；请院感科核对院感监测系统状态后，"
        "在候选列表里对这条执行「重投」"
    ),
    OutboundErrorCode.OUTBOUND_NOT_RETRYABLE: (
        "对端拒绝了这笔上报（业务错误，重试无意义）；请按错误码找院感监测系统厂商核对，"
        "修正后再重投"
    ),
    OutboundErrorCode.OUTBOUND_PEER_ERROR: (
        "对端回了业务错误码（原码已留档在回执台账）；请拿原码找院感监测系统厂商核对"
    ),
    OutboundErrorCode.OUTBOUND_POLICY_INVALID: (
        "重试策略配置非法；请核对 INFECTION_SCAN_REPORT_MAX_ATTEMPTS / "
        "INFECTION_SCAN_REPORT_RETRY_BASE_S / INFECTION_SCAN_REPORT_RETRY_MAX_S"
    ),
}


# ---------------------------------------------------------------------------
# 重试策略
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RetryPolicy:
    """退避重试策略（参数全从环境变量读，代码里不写死值）。"""

    #: 总尝试次数（1 = 只首发不重试；默认 3 = 首发 + ≤2 次退避重试）
    max_attempts: int = 3
    #: 首次退避等待秒数（之后按 ``exponential_base`` 指数增长）
    base_delay_s: float = 0.5
    #: 指数底数（2 = 0.5s → 1s → 2s）
    exponential_base: float = 2.0
    #: 是否加随机抖动（避免多个候选同时重投撞在同一个点上）
    jitter: bool = True
    #: 单次退避的最长等待秒数（封顶，防退避越等越久）
    max_delay_s: float = 30.0

    def validate(self) -> None:
        """策略非法 → 抛 ``OUTBOUND_POLICY_INVALID``（不带着错配置去外发）。"""

        if int(self.max_attempts) < 1:
            raise ReportClientError(
                f"重试次数非法：{self.max_attempts!r}（须 ≥ 1）",
                OutboundErrorCode.OUTBOUND_POLICY_INVALID,
            )
        if float(self.base_delay_s) < 0:
            raise ReportClientError(
                f"退避起始间隔非法：{self.base_delay_s!r}（须 ≥ 0）",
                OutboundErrorCode.OUTBOUND_POLICY_INVALID,
            )
        if float(self.exponential_base) < 1:
            raise ReportClientError(
                f"退避指数底数非法：{self.exponential_base!r}（须 ≥ 1）",
                OutboundErrorCode.OUTBOUND_POLICY_INVALID,
            )
        if float(self.max_delay_s) < 0:
            raise ReportClientError(
                f"退避最长间隔非法：{self.max_delay_s!r}（须 ≥ 0）",
                OutboundErrorCode.OUTBOUND_POLICY_INVALID,
            )

    @classmethod
    def from_config(cls, config: Any) -> "RetryPolicy":
        """从 :class:`infection_scan.config.Config` 读策略。

        环境变量：``INFECTION_SCAN_REPORT_MAX_ATTEMPTS`` /
        ``INFECTION_SCAN_REPORT_RETRY_BASE_S`` / ``INFECTION_SCAN_REPORT_RETRY_MAX_S``。
        """

        policy = cls(
            max_attempts=int(getattr(config, "infection_scan_report_max_attempts", 3) or 3),
            base_delay_s=float(
                getattr(config, "infection_scan_report_retry_base_s", 0.5) or 0.0
            ),
            exponential_base=float(
                getattr(config, "infection_scan_report_retry_exponential_base", 2.0) or 2.0
            ),
            jitter=bool(getattr(config, "infection_scan_report_retry_jitter", True)),
            max_delay_s=float(
                getattr(config, "infection_scan_report_retry_max_s", 30.0) or 0.0
            ),
        )
        policy.validate()
        return policy

    def delay_for(self, attempt: int, *, rng: Callable[[], float] = random.random) -> float:
        """第 ``attempt`` 次失败后该等多久（秒）。

        公式与源产品 ``Retrying`` 同构：``delay = base × base^(n-1)``，
        再乘一个 ``(1 + jitter × random())`` 的抖动因子，最后按
        ``max_delay_s`` 封顶。
        """

        if attempt < 1:
            raise ReportClientError(
                f"尝试序号非法：{attempt!r}（须 ≥ 1）",
                OutboundErrorCode.OUTBOUND_POLICY_INVALID,
            )
        raw = float(self.base_delay_s) * (float(self.exponential_base) ** (attempt - 1))
        if self.jitter:
            raw *= 1.0 + float(rng())
        return min(raw, float(self.max_delay_s))


# ---------------------------------------------------------------------------
# 尝试留痕
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AttemptRecord:
    """一次失败尝试的留痕（落回执台账用）。"""

    #: 第几次尝试（从 1 起）
    attempt: int
    #: 本地稳定错误码（如 ``REPORT_TIMEOUT``）
    error_code: str
    #: 对端业务错误码（原样留档；没有则空串）
    peer_error_code: str = ""
    #: 原因摘要（截断到 200 字符）
    detail: str = ""
    #: 这次失败后等了多久才重试（秒；最后一次失败为空）
    delay_s: float = 0.0
    #: 该错是否值得重试
    retryable: bool = False


@dataclass(frozen=True)
class RetryOutcome:
    """一次成功写回的留痕。"""

    #: 对端回执号
    receipt: str
    #: 总共试了几次
    attempts: int
    #: 每次重试前的等待秒数
    delays: tuple[float, ...] = ()
    #: 逐次尝试的失败留痕（成功的第一次不算失败，故可能为空）
    attempt_records: tuple[AttemptRecord, ...] = ()

    @property
    def delays_text(self) -> str:
        """退避序列的台账表示（逗号分隔的秒数）。"""

        return ",".join(f"{value:g}" for value in self.delays)


class RetryExhaustedError(ReportClientError):
    """退避重试用尽：最后一次的错原样带出来，外加重试过程留痕。

    ``code`` 固定为 :data:`OutboundErrorCode.OUTBOUND_RETRY_EXHAUSTED`
    （界面与台账认这个码），**最后一次的原始错误码**在 ``last_code``，
    **对端的业务错误码**在 ``peer_error_code`` —— 两者都留档，
    不让重试过程把根因吃掉。
    """

    def __init__(
        self,
        message: str,
        *,
        last_code: str = "",
        peer_error_code: str = "",
        attempts: int = 0,
        delays: Sequence[float] = (),
        detail: str = "",
    ) -> None:
        super().__init__(
            message,
            OutboundErrorCode.OUTBOUND_RETRY_EXHAUSTED,
            detail=detail,
            retryable=False,
        )
        self.last_code = str(last_code or "")
        self.peer_error_code = str(peer_error_code or "")
        self.attempts = int(attempts)
        self.delays = tuple(float(value) for value in delays)

    @property
    def hint(self) -> str:
        return HINTS.get(self.code, "")


# ---------------------------------------------------------------------------
# 重试循环
# ---------------------------------------------------------------------------


def submit_with_retry(
    submit: Callable[[], str],
    *,
    policy: RetryPolicy | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    rng: Callable[[], float] = random.random,
    on_attempt: Callable[[AttemptRecord], None] | None = None,
) -> RetryOutcome:
    """发一次上报，失败按指数退避重试。

    * ``submit`` —— 无参可调用，发一次返回回执号；失败时抛
      :class:`~infection_scan.outbound.client.ReportClientError`；
    * ``policy`` —— 退避策略（默认 3 次尝试 = 首发 + ≤2 次退避）；
    * ``sleep_fn`` —— 等待函数（**测试注入假 sleep，不真等**）；
    * ``rng`` —— 抖动随机源（测试注入固定值，退避序列可复现）；
    * ``on_attempt`` —— 每次失败尝试的回调（落台账用）。

    **返回** :class:`RetryOutcome`（回执号 + 尝试次数 + 退避序列）。

    **抛**：

    * :class:`RetryExhaustedError` —— 重试用尽（带最后一次的错与留痕）；
    * :class:`~infection_scan.outbound.client.ReportClientError` ——
      业务错误（不可重试）**原样抛出**，一次都不重试。
    """

    active = policy or RetryPolicy()
    active.validate()

    delays: list[float] = []
    records: list[AttemptRecord] = []
    attempts = 0
    last_error: ReportClientError | None = None

    for attempt in range(1, int(active.max_attempts) + 1):
        attempts = attempt
        try:
            receipt = str(submit() or "").strip()
        except ReportClientError as exc:
            last_error = exc
            peer_code = str(getattr(exc, "peer_error_code", "") or "")
            if not exc.retryable:
                # 业务错误：重试只会拿到同样的错 —— 一次都不试。
                record = AttemptRecord(
                    attempt=attempt,
                    error_code=exc.code,
                    peer_error_code=peer_code,
                    detail=str(exc.detail or exc.message)[:200],
                    delay_s=0.0,
                    retryable=False,
                )
                records.append(record)
                if on_attempt is not None:
                    on_attempt(record)
                raise
            if attempt >= int(active.max_attempts):
                record = AttemptRecord(
                    attempt=attempt,
                    error_code=exc.code,
                    peer_error_code=peer_code,
                    detail=str(exc.detail or exc.message)[:200],
                    delay_s=0.0,
                    retryable=True,
                )
                records.append(record)
                if on_attempt is not None:
                    on_attempt(record)
                break
            delay = active.delay_for(attempt, rng=rng)
            record = AttemptRecord(
                attempt=attempt,
                error_code=exc.code,
                peer_error_code=peer_code,
                detail=str(exc.detail or exc.message)[:200],
                delay_s=delay,
                retryable=True,
            )
            records.append(record)
            if on_attempt is not None:
                on_attempt(record)
            delays.append(delay)
            if delay > 0:
                sleep_fn(delay)
            continue

        if not receipt:
            # 「发出去了但没回执号」不算成功（出站客户端已按此分类，
            # 这里再兜一层，防止注入的 submit 返回空串）。
            exc = ReportClientError(
                "上报未返回回执号，不算已上报",
                ReportErrorCode.REPORT_RECEIPT_MISSING,
                detail="出站返回空回执号",
            )
            last_error = exc
            record = AttemptRecord(
                attempt=attempt,
                error_code=exc.code,
                detail=str(exc.detail)[:200],
                delay_s=0.0,
                retryable=False,
            )
            records.append(record)
            if on_attempt is not None:
                on_attempt(record)
            raise exc
        return RetryOutcome(
            receipt=receipt,
            attempts=attempts,
            delays=tuple(delays),
            attempt_records=tuple(records),
        )

    # 走到这里 = 重试用尽
    assert last_error is not None  # noqa: S101 - 循环里必然记录过最后一次错
    peer_code = str(getattr(last_error, "peer_error_code", "") or "")
    detail = str(last_error.detail or last_error.message)[:200]
    raise RetryExhaustedError(
        f"上报写回失败（已退避重试 {attempts} 次）：[{last_error.code}] {last_error.message}",
        last_code=last_error.code,
        peer_error_code=peer_code,
        attempts=attempts,
        delays=tuple(delays),
        detail=detail,
    ) from last_error


# ---------------------------------------------------------------------------
# pending 告警
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PendingAlert:
    """一条待重投告警（界面顶部告警区的一行）。

    **三重表达**：``severity``（色）+ ``icon``（图标）+ ``message``（文字）——
    颜色**不单独承载信息**，色盲用户与截图打印都能读懂。
    """

    #: 病例主键（脱敏形态）
    case_key: str
    #: 监测月份
    period: str
    #: 科室名
    dept_name: str
    #: 本地稳定错误码
    error_code: str
    #: 对端业务错误码（原样留档）
    peer_error_code: str = ""
    #: 已重试次数
    attempts: int = 0
    #: 严重度（danger / warning）—— 与图标、文字一起表达
    severity: str = "danger"
    #: 图标名（本地 Lucide 精灵里的符号 id）
    icon: str = "i-triangle-alert"
    #: 一句话说清发生了什么
    message: str = ""
    #: 院方该做什么（可执行建议）
    action: str = ""
    #: 最后一次尝试时刻
    last_attempt_at: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "case_key": self.case_key,
            "period": self.period,
            "dept_name": self.dept_name,
            "error_code": self.error_code,
            "peer_error_code": self.peer_error_code,
            "attempts": int(self.attempts),
            "severity": self.severity,
            "icon": self.icon,
            "message": self.message,
            "action": self.action,
            "last_attempt_at": self.last_attempt_at,
        }


def build_pending_alerts(rows: Iterable[Mapping[str, Any]]) -> list[PendingAlert]:
    """回执台账里的待重投行 → 界面顶部告警项。

    * 只收「**还没拿到回执号**」的行（已报成功的不告警）；
    * 告警文案**必含错误码**与**建议动作** —— 界面照抄就能读；
    * 对端业务错误码原样带出（院方拿原码找厂商追查）。
    """

    alerts: list[PendingAlert] = []
    for row in rows:
        error_code = str(row.get("error_code") or "").strip()
        peer_code = str(row.get("peer_error_code") or "").strip()
        if not error_code:
            error_code = OutboundErrorCode.OUTBOUND_RETRY_EXHAUSTED
        attempts = int(row.get("attempts") or 0)
        dept_name = str(row.get("dept_name") or "").strip()
        case_key = str(row.get("case_key") or "").strip()
        message = (
            f"{dept_name or '未分科室'} 的候选 {case_key} 上报未成功"
            f"（{error_code}，已试 {attempts} 次）"
        )
        if peer_code:
            message += f"；对端错误码 {peer_code}"
        action = HINTS.get(error_code) or HINTS.get(
            OutboundErrorCode.OUTBOUND_RETRY_EXHAUSTED, ""
        )
        alerts.append(
            PendingAlert(
                case_key=case_key,
                period=str(row.get("period") or ""),
                dept_name=dept_name,
                error_code=error_code,
                peer_error_code=peer_code,
                attempts=attempts,
                severity="danger",
                icon="i-triangle-alert",
                message=message,
                action=action,
                last_attempt_at=str(row.get("last_attempt_at") or ""),
            )
        )
    return alerts
