"""上报写回失败恢复：指数退避重试 → ``pending`` → 回执台账。

**这一层在钉什么**

写回院感监测系统这一路 outbound HTTP 天然会失败：网络抖一下、对端跑长事务、
token 过期、限流。失败之后如果只抛一个异常就没了 —— 院感科看到的只是
「报不上去」，既不知道**试了几次**、**最后一次错在哪**，也不知道**要不要重投**。

本文件逐条钉死四件事：

1. **该重试的才重试** —— 超时 / 5xx / 429 走指数退避；401 / 403 与 4xx
   **一次都不试**（重试只会拿到同样的错，还白占对端配额）；
2. **退避是指数的** —— 间隔可配、可注入假 sleep（测试不真等）、
   退避序列留痕可复核；
3. **重试用尽之后不留黑箱** —— 稳定错误码 ``OUTBOUND_RETRY_EXHAUSTED``
   落回执台账，上报意向转 ``pending``，**候选仍是 ``confirmed``**
   （它仍是漏报率分子里的一条：已确认但没报出去，正是漏报率要抓的）；
4. **同幂等键重投不产生第二条上报记录** —— 幂等键唯一索引 + 写前检查双保险。

**机制来源（源产品同构）**：源产品 ``utils.py:528-606`` 的 ``Retrying``
（``max_attempts`` / ``exponential_base`` / ``jitter`` / ``retry_predicate``），
本轮换对象到院内上报接口；退避公式与抖动策略见
:mod:`infection_scan.outbound.retry` 的模块文档。
"""

from __future__ import annotations

import datetime as dt

import pytest

from fixtures.chain_support import make_record
from fixtures.report_samples import (
    PERIOD,
    RULE_VERSION,
    sample_case,
    sample_candidate,
)
from fixtures.stub_report_server import DEFAULT_TOKEN, StubReportServer
from infection_scan.config import Config
from infection_scan.outbound.client import (
    ReportClient,
    ReportClientError,
    ReportErrorCode,
    make_reporter,
)
from infection_scan.outbound.retry import (
    OutboundErrorCode,
    RetryExhaustedError,
    RetryPolicy,
    submit_with_retry,
)
from infection_scan.server import InfectionScanService, ServiceError
from infection_scan.store import open_store

CASE_KEY = "04e0a31d4d408a55#1"


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


def _timeout_error() -> ReportClientError:
    """一次可重试的失败（超时）。"""

    return ReportClientError(
        "上报请求超时",
        ReportErrorCode.REPORT_TIMEOUT,
        detail="timeout",
        retryable=True,
    )


def _business_error() -> ReportClientError:
    """一次不可重试的失败（对端业务错误 400）。"""

    return ReportClientError(
        "上报被拒（HTTP 400）",
        ReportErrorCode.REPORT_BAD_STATUS,
        detail="HTTP 400",
        retryable=False,
    )


def _no_sleep() -> list[float]:
    """假 sleep：记录等待秒数，不真等。"""

    waited: list[float] = []
    return waited


# ---------------------------------------------------------------------------
# 1. 退避重试循环
# ---------------------------------------------------------------------------


def test_retryable_error_is_retried_until_exhausted() -> None:
    """超时（可重试）→ 退避重试到上限 → 抛 OUTBOUND_RETRY_EXHAUSTED。"""

    calls: list[int] = []

    def _submit() -> str:
        calls.append(1)
        raise _timeout_error()

    waited = _no_sleep()
    with pytest.raises(RetryExhaustedError) as excinfo:
        submit_with_retry(
            _submit,
            policy=RetryPolicy(max_attempts=3, base_delay_s=0.5, jitter=False),
            sleep_fn=waited.append,
        )

    assert len(calls) == 3, "超时是可重试的，应当试满 3 次"
    assert excinfo.value.code == OutboundErrorCode.OUTBOUND_RETRY_EXHAUSTED
    assert excinfo.value.last_code == ReportErrorCode.REPORT_TIMEOUT, "最后一次的错不能被吃掉"
    assert excinfo.value.attempts == 3
    assert waited == [0.5, 1.0], "退避序列必须是指数的（0.5s → 1s）"


def test_business_error_is_not_retried() -> None:
    """4xx 业务错误：**一次都不试**，原样抛出（不被包成重试耗尽）。"""

    calls: list[int] = []

    def _submit() -> str:
        calls.append(1)
        raise _business_error()

    waited = _no_sleep()
    with pytest.raises(ReportClientError) as excinfo:
        submit_with_retry(
            _submit,
            policy=RetryPolicy(max_attempts=3, base_delay_s=0.5, jitter=False),
            sleep_fn=waited.append,
        )

    assert len(calls) == 1, "业务错误重试只会拿到同样的错，一次都不该试"
    assert excinfo.value.code == ReportErrorCode.REPORT_BAD_STATUS
    assert not isinstance(excinfo.value, RetryExhaustedError)
    assert waited == [], "没重试就不该有等待"


def test_backoff_is_exponential_and_configurable() -> None:
    """退避间隔随配置变：底数 2 → 0.5s/1s；底数 3 → 0.5s/1.5s。"""

    def _run(base: float, exponential: float) -> list[float]:
        waited = _no_sleep()

        def _submit() -> str:
            raise _timeout_error()

        with pytest.raises(RetryExhaustedError):
            submit_with_retry(
                _submit,
                policy=RetryPolicy(
                    max_attempts=3,
                    base_delay_s=base,
                    exponential_base=exponential,
                    jitter=False,
                ),
                sleep_fn=waited.append,
            )
        return waited

    assert _run(0.5, 2.0) == [0.5, 1.0]
    assert _run(0.5, 3.0) == [0.5, 1.5]
    assert _run(2.0, 2.0) == [2.0, 4.0]


def test_jitter_stays_within_one_base_factor() -> None:
    """抖动只在 [基准, 2×基准] 之间（不会把退避打成随机长等待）。"""

    policy = RetryPolicy(max_attempts=3, base_delay_s=1.0, exponential_base=2.0, jitter=True)
    for _ in range(50):
        delay = policy.delay_for(1)
        assert 1.0 <= delay <= 2.0, f"抖动越界：{delay}"
        delay2 = policy.delay_for(2)
        assert 2.0 <= delay2 <= 4.0, f"抖动越界：{delay2}"


def test_max_delay_caps_the_wait() -> None:
    """单次退避有上限（防退避越等越久）。"""

    policy = RetryPolicy(
        max_attempts=5,
        base_delay_s=10.0,
        exponential_base=10.0,
        jitter=False,
        max_delay_s=15.0,
    )
    assert policy.delay_for(1) == 10.0
    assert policy.delay_for(2) == 15.0, "超过上限的退避要被封顶"


def test_success_after_transient_failure_returns_receipt() -> None:
    """第一次超时、第二次成功 → 拿到回执号，尝试次数与退避序列可复核。"""

    calls: list[int] = []

    def _submit() -> str:
        calls.append(1)
        if len(calls) == 1:
            raise _timeout_error()
        return "RCPT-0001"

    waited = _no_sleep()
    outcome = submit_with_retry(
        _submit,
        policy=RetryPolicy(max_attempts=3, base_delay_s=0.5, jitter=False),
        sleep_fn=waited.append,
    )

    assert outcome.receipt == "RCPT-0001"
    assert outcome.attempts == 2
    assert outcome.delays == (0.5,)
    assert waited == [0.5]
    assert outcome.delays_text == "0.5"


def test_empty_receipt_is_not_treated_as_success() -> None:
    """「发出去了但没回执号」不算成功（回执号是已上报的凭）。"""

    with pytest.raises(ReportClientError) as excinfo:
        submit_with_retry(lambda: "", policy=RetryPolicy(max_attempts=1))
    assert excinfo.value.code == ReportErrorCode.REPORT_RECEIPT_MISSING


def test_invalid_policy_is_refused_before_sending() -> None:
    """策略非法 → 构造期就拒（不带着错配置去外发）。"""

    with pytest.raises(ReportClientError) as excinfo:
        RetryPolicy(max_attempts=0).validate()
    assert excinfo.value.code == OutboundErrorCode.OUTBOUND_POLICY_INVALID

    calls: list[int] = []

    def _submit() -> str:
        calls.append(1)
        return "RCPT-0001"

    with pytest.raises(ReportClientError):
        submit_with_retry(_submit, policy=RetryPolicy(max_attempts=0))
    assert calls == [], "策略非法时一个字节都不该发"


def test_policy_reads_env_vars() -> None:
    """退避策略从环境变量读（代码里不写死值）。"""

    env = {
        "INFECTION_SCAN_REPORT_MAX_ATTEMPTS": "5",
        "INFECTION_SCAN_REPORT_RETRY_BASE_S": "1.5",
        "INFECTION_SCAN_REPORT_RETRY_EXPONENTIAL_BASE": "3",
        "INFECTION_SCAN_REPORT_RETRY_JITTER": "off",
        "INFECTION_SCAN_REPORT_RETRY_MAX_S": "9",
    }
    policy = RetryPolicy.from_config(Config.from_env(env))
    assert policy.max_attempts == 5
    assert policy.base_delay_s == 1.5
    assert policy.exponential_base == 3.0
    assert policy.jitter is False
    assert policy.max_delay_s == 9.0

    default = RetryPolicy.from_config(Config.from_env({}))
    assert default.max_attempts == 3, "默认首发 + ≤2 次退避重试"
    assert default.jitter is True


# ---------------------------------------------------------------------------
# 2. 服务层：失败 → pending + 回执台账
# ---------------------------------------------------------------------------


def _confirmed_service(
    tmp_path,
    reporter,
    *,
    policy: RetryPolicy | None = None,
) -> tuple[InfectionScanService, str]:
    """跑一条真判定链并确认它（走产品主路径，不手工塞行）。"""

    store = open_store(tmp_path / "retry.sqlite3")
    service = InfectionScanService(
        store,
        reporter=reporter,
        retry_policy=policy or RetryPolicy(max_attempts=3, base_delay_s=0.0, jitter=False),
        sleep_fn=lambda _seconds: None,
    )
    record = make_record(
        case_key=CASE_KEY,
        dept_code="0301",
        dept_name="呼吸内科",
        culture_send_date=dt.date(2026, 2, 1),
        culture_report_time=dt.datetime(2026, 2, 3, 9, 0),
    )
    service.run_chain_for(record)
    service.apply_action(CASE_KEY, "confirm", operator="院感监测员-甲")
    return service, CASE_KEY


def test_exhausted_retry_records_error_code_in_receipt_ledger(tmp_path) -> None:
    """退避重试用尽 → 回执台账记 OUTBOUND_RETRY_EXHAUSTED 与重试次数。"""

    attempts: list[int] = []

    def _reporter(_candidate) -> str:
        attempts.append(1)
        raise _timeout_error()

    service, case_key = _confirmed_service(tmp_path, _reporter)
    with pytest.raises(ServiceError) as excinfo:
        service.submit_report(case_key, operator="院感监测员-甲")

    assert len(attempts) == 3, "应按策略试满 3 次"
    assert excinfo.value.code == OutboundErrorCode.OUTBOUND_RETRY_EXHAUSTED

    rows = service.store.reports_for()
    assert len(rows) == 1, "回执台账里应只有一行"
    row = rows[0]
    assert row["status"] == "failed"
    assert row["error_code"] == OutboundErrorCode.OUTBOUND_RETRY_EXHAUSTED
    assert row["attempts"] == 3, "重试次数要留痕"
    assert row["receipt"] == "", "没拿到回执号就不算已上报"
    assert row["retry_delays"], "退避序列要留痕"
    assert row["last_attempt_at"], "最后一次尝试的时刻要留痕"


def test_exhausted_retry_keeps_candidate_confirmed_and_intent_pending(tmp_path) -> None:
    """重试用尽 → 候选**仍是 confirmed**（漏报率分子里的一条），意向转 pending。"""

    def _reporter(_candidate) -> str:
        raise _timeout_error()

    service, case_key = _confirmed_service(tmp_path, _reporter)
    with pytest.raises(ServiceError):
        service.submit_report(case_key, operator="院感监测员-甲")

    row = service.store.get_candidate(case_key)
    assert row["status"] == "confirmed", "写回失败不等于候选作废，它仍要计入漏报率分子"

    intent = service.gate.store.intent_for(case_key)
    assert intent is not None, "上报意向必须留痕"
    assert intent.status == "pending", "待重投的意向转 pending"
    assert intent.attempts >= 1


def test_same_idempotency_key_resubmission_keeps_one_report_row(tmp_path) -> None:
    """同幂等键重投 → 回执台账里**仍然只有一条**上报记录。"""

    def _reporter(_candidate) -> str:
        raise _timeout_error()

    service, case_key = _confirmed_service(tmp_path, _reporter)
    with pytest.raises(ServiceError):
        service.submit_report(case_key, operator="院感监测员-甲")
    with pytest.raises(ServiceError):
        service.submit_report(case_key, operator="院感监测员-乙")

    rows = service.store.reports_for()
    assert len(rows) == 1, f"同幂等键重投不该产生第二条上报记录，实际 {len(rows)} 条"
    assert rows[0]["attempts"] == 6, "两次重投各试 3 次，次数累加留痕"


def test_peer_error_code_is_preserved_verbatim(tmp_path) -> None:
    """对端业务错误码**原样留档**，本地另记一个稳定错误码。"""

    def _reporter(_candidate) -> str:
        raise ReportClientError(
            "上报被拒（HTTP 400）：对端业务错误码 E1001",
            ReportErrorCode.REPORT_PEER_ERROR,
            detail="HTTP 400 / 对端错误码 E1001",
            retryable=False,
            peer_error_code="E1001",
        )

    service, case_key = _confirmed_service(tmp_path, _reporter)
    with pytest.raises(ServiceError):
        service.submit_report(case_key, operator="院感监测员-甲")

    row = service.store.reports_for()[0]
    assert row["peer_error_code"] == "E1001", "对端原码必须原样留档"
    assert row["error_code"] == ReportErrorCode.REPORT_PEER_ERROR
    assert row["attempts"] == 1, "业务错误不重试"


def test_outbound_result_event_carries_retry_details(tmp_path) -> None:
    """出站结果事件带重试次数与对端原码（界面据此显示告警）。"""

    def _reporter(_candidate) -> str:
        raise _timeout_error()

    service, case_key = _confirmed_service(tmp_path, _reporter)
    with pytest.raises(ServiceError):
        service.submit_report(case_key, operator="院感监测员-甲")

    events = service.hub.events_after(0)
    outbound = [event for event in events if event.type == "outbound_result"]
    assert outbound, "写回失败必须留一条出站结果事件"
    data = outbound[-1].data
    assert data["ok"] is False
    assert data["error_code"] == OutboundErrorCode.OUTBOUND_RETRY_EXHAUSTED
    assert data["attempts"] == 3
    assert data["pending"] is True


# ---------------------------------------------------------------------------
# 3. 端到端：真 HTTP 协议替身
# ---------------------------------------------------------------------------


def test_real_stub_server_retries_then_succeeds(tmp_path) -> None:
    """对端先 503 两次、第三次成功 → 拿到回执号，台账记成功。"""

    with StubReportServer(fail_status=503, fail_times=2) as stub:
        client = ReportClient(base_url=stub.base_url, token=DEFAULT_TOKEN)
        reporter = make_reporter(client, lambda _candidate: sample_case())
        service, case_key = _confirmed_service(tmp_path, reporter)

        result = service.submit_report(case_key, operator="院感监测员-甲")

        assert result["receipt"].startswith("RCPT-")
        assert len(stub.requests) == 3, "两次失败 + 一次成功"
        row = service.store.reports_for()[0]
        assert row["status"] == "reported"
        assert row["receipt"] == result["receipt"]
        assert row["reported_at"], "上报时刻要留痕"
        assert row["attempts"] == 3


def test_real_stub_server_exhaustion_leaves_pending_alert(tmp_path) -> None:
    """对端一直 503 → 退避重试用尽 → 台账记失败、界面告警区出现这条。"""

    with StubReportServer(fail_status=503) as stub:
        client = ReportClient(base_url=stub.base_url, token=DEFAULT_TOKEN)
        reporter = make_reporter(client, lambda _candidate: sample_case())
        service, case_key = _confirmed_service(tmp_path, reporter)

        with pytest.raises(ServiceError) as excinfo:
            service.submit_report(case_key, operator="院感监测员-甲")

        assert excinfo.value.code == OutboundErrorCode.OUTBOUND_RETRY_EXHAUSTED
        assert len(stub.requests) == 3, "退避重试上限 2 次 + 首发 1 次"
        row = service.store.reports_for()[0]
        assert row["status"] == "failed"
        assert row["error_code"] == OutboundErrorCode.OUTBOUND_RETRY_EXHAUSTED
        assert row["receipt"] == ""

        alerts = service.pending_alerts()
        assert alerts["total"] == 1
        assert alerts["items"][0]["case_key"] == case_key


def test_request_summary_is_recorded_without_plaintext(tmp_path) -> None:
    """回执台账留**请求摘要**（字段名 + sha256），不留字段明文。"""

    with StubReportServer() as stub:
        client = ReportClient(base_url=stub.base_url, token=DEFAULT_TOKEN)
        reporter = make_reporter(client, lambda _candidate: sample_case())
        service, case_key = _confirmed_service(tmp_path, reporter)

        service.submit_report(case_key, operator="院感监测员-甲")

        row = service.store.reports_for()[0]
        summary = row["request_summary"]
        assert summary, "请求摘要要留痕"
        assert "monitor_month" in summary, "摘要里带字段名"
        assert "body_sha256" in summary
        assert "<INPATIENT_NO_A>" not in summary, "摘要里不得落住院号明文"
        assert row["response_summary"], "响应摘要要留痕"
        assert "HTTP" in row["response_summary"]


def test_business_error_is_not_retried_end_to_end(tmp_path) -> None:
    """对端 400 业务错误 → 端到端只发一次请求（真协议，不是 mock）。"""

    with StubReportServer(fail_status=400) as stub:
        client = ReportClient(base_url=stub.base_url, token=DEFAULT_TOKEN)
        reporter = make_reporter(client, lambda _candidate: sample_case())
        service, case_key = _confirmed_service(tmp_path, reporter)

        with pytest.raises(ServiceError):
            service.submit_report(case_key, operator="院感监测员-甲")

        assert len(stub.requests) == 1, "4xx 业务错误不该重试"


def test_unconfirmed_candidate_never_reaches_the_network(tmp_path) -> None:
    """未经确认 → 出站请求数 0（确认门是零外发闸门，退避层不得绕过它）。"""

    with StubReportServer() as stub:
        client = ReportClient(base_url=stub.base_url, token=DEFAULT_TOKEN)
        reporter = make_reporter(client, lambda _candidate: sample_case())
        store = open_store(tmp_path / "gate.sqlite3")
        service = InfectionScanService(store, reporter=reporter)
        record = make_record(
            case_key=CASE_KEY,
            dept_code="0301",
            dept_name="呼吸内科",
            culture_send_date=dt.date(2026, 2, 1),
            culture_report_time=dt.datetime(2026, 2, 3, 9, 0),
        )
        service.run_chain_for(record)

        with pytest.raises(ServiceError) as excinfo:
            service.submit_report(CASE_KEY, operator="院感监测员-甲")

        assert excinfo.value.code == "CONFIRM_GATE_NOT_CONFIRMED"
        assert len(stub.requests) == 0
        assert service.outbound_calls == 0
