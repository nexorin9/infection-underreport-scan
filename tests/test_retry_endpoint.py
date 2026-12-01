"""重投端点：把「写回失败待重投」的候选再发一次。

**这一层在钉什么**

退避重试用尽后，候选会挂在界面**顶部告警区**，告警文案里写着一句
「在候选列表里对这条执行『重投』」。这句话必须**兑现** —— 界面上要真有
一个「重投」动作能调它，而不是让院感科对着文案干瞪眼。

本文件钉死四件事：

1. **有东西可重投时才发** —— 没有待重投回执的候选（还没登记过上报 /
   已经拿到回执号上报成功了）→ **409** + 明确文案，**出站请求数保持 0**；
2. **重投走同一条写回主路径** —— 退避重试、幂等键、回执台账全部复用，
   不另开旁路；
3. **同幂等键不产生第二条上报记录** —— 重投成功是把**原来那一行**补上
   回执号，不是新增一行；
4. **重投仍失败 → 不静默改数据** —— 候选仍是 ``confirmed``，告警继续挂着。
"""

from __future__ import annotations

import datetime as dt

import pytest
from fastapi.testclient import TestClient

from fixtures.chain_support import make_record
from fixtures.report_samples import sample_case
from fixtures.stub_report_server import DEFAULT_TOKEN, StubReportServer
from infection_scan.outbound.client import ReportClient, ReportClientError, ReportErrorCode, make_reporter
from infection_scan.outbound.retry import OutboundErrorCode, RetryPolicy
from infection_scan.server import InfectionScanService, ServiceError, create_app
from infection_scan.store import open_store

CASE_KEY = "04e0a31d4d408a55#1"


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


def _service(tmp_path, reporter) -> InfectionScanService:
    """跑一条真判定链并确认它（走产品主路径，不手工塞行）。"""

    store = open_store(tmp_path / "retry-endpoint.sqlite3")
    service = InfectionScanService(
        store,
        reporter=reporter,
        retry_policy=RetryPolicy(max_attempts=2, base_delay_s=0.0, jitter=False),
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
    return service


def _always_timeout(_candidate) -> str:
    raise ReportClientError(
        "上报请求超时",
        ReportErrorCode.REPORT_TIMEOUT,
        detail="timeout",
        retryable=True,
    )


# ---------------------------------------------------------------------------
# 1. 有没有可重投的对象
# ---------------------------------------------------------------------------


def test_retry_without_prior_failure_is_rejected(tmp_path) -> None:
    """还没上报过 → **没有可重投的东西** → 409 + 出站请求数 0。"""

    service = _service(tmp_path, _always_timeout)
    with pytest.raises(ServiceError) as excinfo:
        service.retry_report(CASE_KEY, operator="院感监测员-甲")

    assert excinfo.value.code == "OUTBOUND_NOTHING_TO_RETRY"
    assert service.outbound_calls == 0, "没有可重投的对象时一个字节都不该发"
    assert service.store.reports_for() == (), "也不该凭空多出回执行"


def test_retry_of_already_reported_candidate_is_rejected(tmp_path) -> None:
    """已经上报成功 → 没什么可重投 → 409，不重复外发。"""

    with StubReportServer() as stub:
        client = ReportClient(base_url=stub.base_url, token=DEFAULT_TOKEN)
        service = _service(tmp_path, make_reporter(client, lambda _c: sample_case()))
        service.submit_report(CASE_KEY, operator="院感监测员-甲")

        requests_before = len(stub.requests)
        with pytest.raises(ServiceError) as excinfo:
            service.retry_report(CASE_KEY, operator="院感监测员-乙")

        assert excinfo.value.code == "OUTBOUND_NOTHING_TO_RETRY"
        assert len(stub.requests) == requests_before, "已上报成功的候选不该再外发"


def test_retry_of_unknown_candidate_is_404(tmp_path) -> None:
    """台账里没这条候选 → 404。"""

    service = _service(tmp_path, _always_timeout)
    with pytest.raises(ServiceError) as excinfo:
        service.retry_report("ffffffffffffffff#1", operator="院感监测员-甲")
    assert excinfo.value.code == "CANDIDATE_NOT_FOUND"


# ---------------------------------------------------------------------------
# 2. 重投走同一条写回主路径
# ---------------------------------------------------------------------------


def test_retry_after_failure_succeeds_and_reuses_one_ledger_row(tmp_path) -> None:
    """失败 → 待重投 → 重投成功：**回执台账仍然只有一行**（补回执号，不新增）。"""

    with StubReportServer(fail_status=503) as stub:
        client = ReportClient(base_url=stub.base_url, token=DEFAULT_TOKEN)
        service = _service(tmp_path, make_reporter(client, lambda _c: sample_case()))

        with pytest.raises(ServiceError):
            service.submit_report(CASE_KEY, operator="院感监测员-甲")
        assert service.pending_alerts()["total"] == 1, "失败后要进告警区"

        rows = service.store.reports_for()
        assert len(rows) == 1
        assert rows[0]["status"] == "failed"
        assert rows[0]["receipt"] == ""

        # 对端恢复 → 重投
        stub.fail_status = None
        result = service.retry_report(CASE_KEY, operator="院感监测员-乙")

        assert result["receipt"].startswith("RCPT-")
        assert result["retried"] is True
        rows_after = service.store.reports_for()
        assert len(rows_after) == 1, f"同幂等键重投不该产生第二条记录，实际 {len(rows_after)} 条"
        assert rows_after[0]["status"] == "reported"
        assert rows_after[0]["receipt"] == result["receipt"]
        assert rows_after[0]["reported_at"], "上报时刻要留痕"
        assert service.store.get_candidate(CASE_KEY)["status"] == "reported"
        assert service.pending_alerts()["total"] == 0, "报出去了就不该再响"


def test_retry_still_failing_keeps_candidate_confirmed(tmp_path) -> None:
    """重投仍失败 → 候选**仍是 confirmed**（不静默改数据），告警继续挂着。"""

    with StubReportServer(fail_status=503) as stub:
        client = ReportClient(base_url=stub.base_url, token=DEFAULT_TOKEN)
        service = _service(tmp_path, make_reporter(client, lambda _c: sample_case()))

        with pytest.raises(ServiceError):
            service.submit_report(CASE_KEY, operator="院感监测员-甲")
        with pytest.raises(ServiceError) as excinfo:
            service.retry_report(CASE_KEY, operator="院感监测员-乙")

        assert excinfo.value.code == OutboundErrorCode.OUTBOUND_RETRY_EXHAUSTED
        assert service.store.get_candidate(CASE_KEY)["status"] == "confirmed", (
            "写回失败不等于候选作废 —— 它仍要计入漏报率分子"
        )
        assert service.pending_alerts()["total"] == 1, "还没报成，告警就该继续挂着"
        rows = service.store.reports_for()
        assert len(rows) == 1, "重投不新增回执行行"
        assert rows[0]["status"] == "failed"


# ---------------------------------------------------------------------------
# 3. REST 端点
# ---------------------------------------------------------------------------


def test_retry_endpoint_round_trip(tmp_path) -> None:
    """REST 端点：失败 → 409/502 → 对端恢复 → 200 + 回执号。"""

    with StubReportServer(fail_status=503) as stub:
        client = ReportClient(base_url=stub.base_url, token=DEFAULT_TOKEN)
        service = _service(tmp_path, make_reporter(client, lambda _c: sample_case()))
        app = create_app(service=service)
        with TestClient(app) as http:
            first = http.post(
                f"/api/candidates/{CASE_KEY.replace('#', '%23')}/report",
                json={"operator": "院感监测员-甲"},
            )
            assert first.status_code == 502

            alerts = http.get("/api/alerts").json()
            assert alerts["total"] == 1

            stub.fail_status = None
            retried = http.post(
                f"/api/candidates/{CASE_KEY.replace('#', '%23')}/retry",
                json={"operator": "院感监测员-乙"},
            )
            assert retried.status_code == 200, retried.text
            body = retried.json()
            assert body["ok"] is True
            assert body["receipt"].startswith("RCPT-")
            assert body["retried"] is True

            assert http.get("/api/alerts").json()["total"] == 0


def test_retry_endpoint_without_pending_is_409(tmp_path) -> None:
    """没有待重投 → 409 + 明确文案（不是 500）。"""

    service = _service(tmp_path, _always_timeout)
    app = create_app(service=service)
    with TestClient(app) as http:
        response = http.post(
            f"/api/candidates/{CASE_KEY.replace('#', '%23')}/retry",
            json={"operator": "院感监测员-甲"},
        )
        assert response.status_code == 409
        body = response.json()
        assert body["error_code"] == "OUTBOUND_NOTHING_TO_RETRY"
        assert body["message"], "409 要说清为什么不能重投"
        assert body["hint"], "409 要给出可执行的下一步"
        assert service.outbound_calls == 0


def test_retry_endpoint_of_unknown_candidate_is_404(tmp_path) -> None:
    """台账里没这条 → 404。"""

    service = _service(tmp_path, _always_timeout)
    app = create_app(service=service)
    with TestClient(app) as http:
        response = http.post(
            "/api/candidates/ffffffffffffffff%231/retry",
            json={"operator": "院感监测员-甲"},
        )
        assert response.status_code == 404
        assert response.json()["error_code"] == "CANDIDATE_NOT_FOUND"


def test_retry_endpoint_never_reports_without_prior_confirmation(tmp_path) -> None:
    """未经确认 → 确认门挡下（出站请求数 0），重投也不绕过。"""


    with StubReportServer() as stub:
        client = ReportClient(base_url=stub.base_url, token=DEFAULT_TOKEN)
        store = open_store(tmp_path / "unconfirmed.sqlite3")
        service = InfectionScanService(store, reporter=make_reporter(client, lambda _c: sample_case()))
        record = make_record(
            case_key=CASE_KEY,
            dept_code="0301",
            dept_name="呼吸内科",
            culture_send_date=dt.date(2026, 2, 1),
            culture_report_time=dt.datetime(2026, 2, 3, 9, 0),
        )
        service.run_chain_for(record)

        app = create_app(service=service)
        with TestClient(app) as http:
            response = http.post(
                f"/api/candidates/{CASE_KEY.replace('#', '%23')}/retry",
                json={"operator": "院感监测员-甲"},
            )
            assert response.status_code == 409
            assert len(stub.requests) == 0
            assert service.outbound_calls == 0


def test_failure_message_is_not_duplicated(tmp_path) -> None:
    """失败文案不重复同一句话（退避层与确认门各说各的职责）。"""

    with StubReportServer(fail_status=503) as stub:
        client = ReportClient(base_url=stub.base_url, token=DEFAULT_TOKEN)
        service = _service(tmp_path, make_reporter(client, lambda _c: sample_case()))
        app = create_app(service=service)
        with TestClient(app) as http:
            response = http.post(
                f"/api/candidates/{CASE_KEY.replace('#', '%23')}/report",
                json={"operator": "院感监测员-甲"},
            )
            assert response.status_code == 502
            message = response.json()["message"]

    assert message.count("候选仍为已确认未上报") == 1, f"状态说明重复了：{message}"
    assert "OUTBOUND_RETRY_EXHAUSTED" in message, "文案里要带稳定错误码"
