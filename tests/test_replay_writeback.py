"""写回重放：同一份确认动作重发一次，报文必须**逐字节相同**。

为什么单独一组用例：写回是**真外发**。重发一次如果报文漂了（键序变了、
时间戳进去了、某次重试多带了一个字段），对端就会当成两条不同的上报 ——
漏报率的分母就多了一条。幂等键能挡住重复计数，但**挡不住报文漂移**，
所以要把「重放不漂移」单独钉死。

覆盖三条：

* 直接重放（同一条候选写回两次）→ 请求体逐字节相同、幂等键相同、对端回
  同一个回执号；
* 走确认门重放（``ConfirmGate.submit``）→ 第一次成功拿到回执号，第二次被
  状态闸门挡下（候选已 ``reported``），**出站请求数不增加**；
* 口径升版 → 幂等键换新（升版后旧键不再命中，同一病例按新口径重筛）。
"""

from __future__ import annotations

import json

from fixtures.report_samples import (
    CASE_KEY,
    PERIOD,
    RULE_VERSION,
    sample_case,
    sample_candidate,
)
from fixtures.stub_report_server import DEFAULT_TOKEN, StubReportServer
from infection_scan.confirm.gate import CandidateRecord, CandidateStore, ConfirmGate
from infection_scan.confirm.state_machine import TransitionLedger
from infection_scan.outbound.client import ReportClient, ReportClientError, make_reporter


def _client(stub: StubReportServer) -> ReportClient:
    return ReportClient(base_url=stub.base_url, token=DEFAULT_TOKEN)


def test_replay_sends_byte_identical_body():
    """同一份确认动作重放一次：请求体逐字节相同、幂等键相同。"""

    with StubReportServer() as stub:
        client = _client(stub)
        candidate = sample_candidate()

        first = client.submit(candidate, sample_case())
        second = client.submit(candidate, sample_case())

        assert first == second, "同一幂等键应拿到同一个回执号"
        assert len(stub.requests) == 2
        assert stub.requests[0]["body"] == stub.requests[1]["body"], "重放报文漂移了"
        assert (
            stub.headers_of(0)["idempotency-key"]
            == stub.headers_of(1)["idempotency-key"]
        )
        # 键序也固定（逐字节相同已经把这件事钉住了，这里再显式看一眼）
        first_body = json.loads(stub.requests[0]["body"].decode("utf-8"))
        second_body = json.loads(stub.requests[1]["body"].decode("utf-8"))
        assert list(first_body.keys()) == list(second_body.keys())


def test_replay_body_has_no_timestamp_inside():
    """报文体里不含任何时刻戳 —— 重放不能因为「现在是几点」而漂移。"""

    with StubReportServer() as stub:
        client = _client(stub)
        client.submit(sample_candidate(), sample_case())
        body = stub.request_bodies()[0]
        text = json.dumps(body, ensure_ascii=False)
        for token in ("timestamp", "created_at", "now", "2026-02-07T", "Z\""):
            assert token not in text, f"报文体里出现了会随时间变化的片段：{token}"


def test_confirm_gate_replay_does_not_send_twice():
    """走确认门：第一次写回拿到回执号，第二次被状态闸门挡下（不多发一次）。"""

    with StubReportServer() as stub:
        client = _client(stub)
        store = CandidateStore()
        ledger = TransitionLedger()
        gate = ConfirmGate(store, ledger)

        gate.register(
            CandidateRecord(
                case_key=CASE_KEY,
                period=PERIOD,
                rule_version=RULE_VERSION,
                idempotency_key=f"{CASE_KEY}|{PERIOD}|{RULE_VERSION}",
                verdict="complete",
                basis_ref="WS/T 312—2023 附录 A.2@v2",
            )
        )
        gate.confirm(CASE_KEY, operator="院感医师-甲")
        reporter = make_reporter(client, lambda _candidate: sample_case())

        receipt = gate.submit(CASE_KEY, reporter)
        assert receipt.startswith("RCPT-")
        assert len(stub.requests) == 1
        assert store.get(CASE_KEY).status == "reported"
        assert store.get(CASE_KEY).receipt == receipt

        # 再写回一次：候选已是 reported → 闸门挡下，出站请求数不增加
        try:
            gate.submit(CASE_KEY, reporter)
        except Exception as exc:  # noqa: BLE001 - 断言只看错误码与请求数
            assert getattr(exc, "code", "") == "CONFIRM_GATE_NOT_CONFIRMED"
        else:  # pragma: no cover - 闸门必须挡住
            raise AssertionError("已上报的候选被重复写回了")
        assert len(stub.requests) == 1, "重复写回多发了一次请求"


def test_rule_version_change_produces_new_idempotency_key():
    """口径升版 → 幂等键换新（升版后旧键不再命中）。"""

    with StubReportServer() as stub:
        client = _client(stub)
        client.submit(sample_candidate(), sample_case())
        client.submit(sample_candidate(rule_version="v3"), sample_case())

        assert len(stub.requests) == 2
        first_key = stub.headers_of(0)["idempotency-key"]
        second_key = stub.headers_of(1)["idempotency-key"]
        assert first_key == f"{CASE_KEY}|{PERIOD}|{RULE_VERSION}"
        assert second_key == f"{CASE_KEY}|{PERIOD}|v3"
        assert first_key != second_key


def test_replay_of_a_failed_writeback_keeps_same_body():
    """写回失败后重投：报文仍然是同一份（重试不改内容，只改次数）。"""

    with StubReportServer(fail_status=503) as stub:
        client = _client(stub)
        try:
            client.submit(sample_candidate(), sample_case())
        except ReportClientError as exc:
            assert exc.code == "REPORT_SERVER_ERROR"
            assert exc.retryable is True
        else:  # pragma: no cover - 替身固定回 503
            raise AssertionError("应当写回失败")

        assert len(stub.requests) == 1
        first_body = stub.requests[0]["body"]

    # 换个替身（不报错）重投同一份候选 → body 与失败那次逐字节相同
    with StubReportServer() as stub2:
        client2 = _client(stub2)
        receipt = client2.submit(sample_candidate(), sample_case())
        assert receipt.startswith("RCPT-")
        assert stub2.requests[0]["body"] == first_body
