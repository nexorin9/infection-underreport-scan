"""确认门：**未经医师确认不得触发上报**（零外发）。

**这一层在钉什么**：本产品能把「判定链说要素齐了」变成「院感监测系统里多了一条
上报记录」，这中间隔着一道**人工确认门**。门一旦形同虚设，产品就变成了一个
「自动往监管系统写数据」的机器 —— 责任落不到人身上，出了问题没人认。

所以这里钉死一条纪律：

    **候选不在 ``confirmed`` 状态时，:meth:`ConfirmGate.submit` 在调用出站
    客户端之前就抛错，出站请求数保持 0。**

计数用真的出站客户端替身（一个带调用计数的函数），不是靠断言「没抛异常」
来暗示 —— 必须**数得出来**是 0 次。

另钉三条：

* 写回失败 → 上报意向转 ``pending``（待重投），**候选仍是 ``confirmed``**
  （已确认未上报，正是漏报率分子要抓的那一类），异常照抛，不静默改数据；
* 系统**不自动推进**：登记候选后它就是草稿，没人动它就一直是草稿；
* 重复上报不重复外发（幂等）。
"""

from __future__ import annotations

import pytest

from infection_scan.confirm.gate import (
    CandidateRecord,
    CandidateStore,
    ConfirmGate,
    ConfirmGateError,
)
from infection_scan.confirm.state_machine import (
    SUBJECT_CANDIDATE,
    StateMachineError,
    STATUS_CONFIRMED,
    STATUS_DRAFT,
    STATUS_PENDING,
    STATUS_REJECTED,
    STATUS_REPORTED,
    STATUS_RETURNED,
    STATUS_WITHDRAWN,
    TransitionLedger,
)

CASE_KEY = "04e0a31d4d408a55#1"
OPERATOR = "院感医师-甲"
RECEIPT = "RCPT-2026-0001"


class CountingReporter:
    """出站客户端替身：**带调用计数**（用来数「到底外发了没有」）。

    真实出站客户端由任务 id 14 落地（字段契约 + Bearer + 幂等键）；本轮只
    固定**调用形态**：接收候选记录、返回回执号。
    """

    def __init__(self, receipt: str = RECEIPT, fail: bool = False) -> None:
        self.receipt = receipt
        self.fail = fail
        self.calls = 0
        self.seen: list[CandidateRecord] = []

    def __call__(self, record: CandidateRecord) -> str:
        self.calls += 1
        self.seen.append(record)
        if self.fail:
            raise RuntimeError("院感监测系统返回 503")
        return self.receipt


@pytest.fixture()
def gate() -> ConfirmGate:
    store = CandidateStore()
    conf = ConfirmGate(store, TransitionLedger())
    conf.register(
        CandidateRecord(
            case_key=CASE_KEY,
            period="2026-02",
            rule_version="v2",
            idempotency_key=f"{CASE_KEY}|2026-02|v2",
            verdict="complete",
            basis_ref="WS/T 312—2023 附录 A.2@v2",
        )
    )
    return conf


# ---------------------------------------------------------------------------
# 1. 未确认候选调用上报 → 零外发
# ---------------------------------------------------------------------------


class Test确认门闸住未确认候选:
    def test_草稿候选上报被拒且零外发(self, gate):
        reporter = CountingReporter()
        with pytest.raises(StateMachineError) as excinfo:
            gate.submit(CASE_KEY, reporter)
        assert excinfo.value.code == "CONFIRM_GATE_NOT_CONFIRMED"
        assert reporter.calls == 0
        assert gate.status(CASE_KEY) == STATUS_DRAFT

    def test_退回补录中的候选上报被拒且零外发(self, gate):
        gate.return_for_completion(CASE_KEY, OPERATOR, ["体温"], "缺体温采样时点")
        reporter = CountingReporter()
        with pytest.raises(StateMachineError) as excinfo:
            gate.submit(CASE_KEY, reporter)
        assert excinfo.value.code == "CONFIRM_GATE_NOT_CONFIRMED"
        assert reporter.calls == 0

    def test_已驳回候选上报被拒且零外发(self, gate):
        gate.reject(CASE_KEY, OPERATOR, "污染标本")
        reporter = CountingReporter()
        with pytest.raises(StateMachineError) as excinfo:
            gate.submit(CASE_KEY, reporter)
        assert excinfo.value.code == "CONFIRM_GATE_NOT_CONFIRMED"
        assert reporter.calls == 0

    def test_已撤回候选上报被拒且零外发(self, gate):
        gate.withdraw(CASE_KEY, OPERATOR, "撤回")
        reporter = CountingReporter()
        with pytest.raises(StateMachineError) as excinfo:
            gate.submit(CASE_KEY, reporter)
        assert excinfo.value.code == "CONFIRM_GATE_NOT_CONFIRMED"
        assert reporter.calls == 0

    def test_已上报候选不重复外发(self, gate):
        gate.confirm(CASE_KEY, OPERATOR)
        reporter = CountingReporter()
        assert gate.submit(CASE_KEY, reporter) == RECEIPT
        assert reporter.calls == 1

        # 再提交一次：候选已不在 confirmed → 拒，且不再外发
        with pytest.raises(StateMachineError) as excinfo:
            gate.submit(CASE_KEY, reporter)
        assert excinfo.value.code == "CONFIRM_GATE_NOT_CONFIRMED"
        assert reporter.calls == 1

    def test_台账里没有的候选上报被拒且零外发(self, gate):
        reporter = CountingReporter()
        with pytest.raises(StateMachineError) as excinfo:
            gate.submit("ffffffffffffffff#9", reporter)
        assert excinfo.value.code == "CONFIRM_RECORD_MISSING"
        assert reporter.calls == 0


# ---------------------------------------------------------------------------
# 2. 已确认 → 上报（唯一一次外发）
# ---------------------------------------------------------------------------


class Test已确认候选上报:
    def test_确认后提交触发一次外发并拿回执号(self, gate):
        gate.confirm(CASE_KEY, OPERATOR)
        reporter = CountingReporter()

        receipt = gate.submit(CASE_KEY, reporter)

        assert receipt == RECEIPT
        assert reporter.calls == 1
        # 出站客户端拿到的是**已确认**的候选
        assert reporter.seen[0].status == STATUS_CONFIRMED
        assert reporter.seen[0].confirmed_by == OPERATOR

        record = gate.store.get(CASE_KEY)
        assert record.status == STATUS_REPORTED
        assert record.receipt == RECEIPT
        assert record.reported_by == OPERATOR
        assert record.reported_at

        # 上报意向也落到了「已上报」
        intent = gate.store.intent_for(CASE_KEY)
        assert intent is not None
        assert intent.status == STATUS_REPORTED
        assert intent.receipt == RECEIPT
        assert intent.attempts == 1

    def test_确认账记录了确认与上报两笔(self, gate):
        gate.confirm(CASE_KEY, OPERATOR)
        gate.submit(CASE_KEY, CountingReporter())
        candidate_rows = [
            entry
            for entry in gate.history(CASE_KEY)
            if entry.subject == SUBJECT_CANDIDATE
        ]
        assert [entry.action for entry in candidate_rows] == ["confirm", "report"]
        assert [entry.to_state for entry in candidate_rows] == [
            STATUS_CONFIRMED,
            STATUS_REPORTED,
        ]

    def test_出站未返回回执号不算已上报(self, gate):
        gate.confirm(CASE_KEY, OPERATOR)

        class NoReceipt(CountingReporter):
            def __call__(self, record: CandidateRecord) -> str:
                self.calls += 1
                return "   "

        reporter = NoReceipt()
        with pytest.raises(StateMachineError) as excinfo:
            gate.submit(CASE_KEY, reporter)
        assert excinfo.value.code == "CONFIRM_REPORT_FAILED"
        assert reporter.calls == 1
        # 候选没有被推进到「已上报」——没有回执号就不算上报
        assert gate.status(CASE_KEY) == STATUS_CONFIRMED
        assert gate.store.intent_for(CASE_KEY).status == STATUS_PENDING


# ---------------------------------------------------------------------------
# 3. 写回失败：意向 pending，候选仍 confirmed
# ---------------------------------------------------------------------------


class Test写回失败:
    def test_写回失败候选仍是已确认(self, gate):
        gate.confirm(CASE_KEY, OPERATOR)
        reporter = CountingReporter(fail=True)

        with pytest.raises(StateMachineError) as excinfo:
            gate.submit(CASE_KEY, reporter)
        assert excinfo.value.code == "CONFIRM_REPORT_FAILED"
        assert reporter.calls == 1

        # 候选仍然是「已确认未上报」——漏报率分子要抓的就是这一类
        record = gate.store.get(CASE_KEY)
        assert record.status == STATUS_CONFIRMED
        assert record.receipt == ""

        # 上报意向转 pending（待重投），并留了错误摘要
        intent = gate.store.intent_for(CASE_KEY)
        assert intent.status == STATUS_PENDING
        assert "503" in intent.detail
        assert intent.attempts == 1

    def test_重投成功后转已上报(self, gate):
        gate.confirm(CASE_KEY, OPERATOR)
        failing = CountingReporter(fail=True)
        with pytest.raises(StateMachineError):
            gate.submit(CASE_KEY, failing)

        working = CountingReporter(receipt="RCPT-2026-0002")
        receipt = gate.submit(CASE_KEY, working)

        assert receipt == "RCPT-2026-0002"
        assert working.calls == 1
        assert failing.calls == 1
        assert gate.status(CASE_KEY) == STATUS_REPORTED
        intent = gate.store.intent_for(CASE_KEY)
        assert intent.status == STATUS_REPORTED
        assert intent.receipt == "RCPT-2026-0002"
        assert intent.attempts == 2

    def test_撤回上报意向后候选仍已确认(self, gate):
        gate.confirm(CASE_KEY, OPERATOR)
        with pytest.raises(StateMachineError):
            gate.submit(CASE_KEY, CountingReporter(fail=True))
        gate.cancel_report(CASE_KEY, OPERATOR, "院感监测系统停机，先不报了")
        intent = gate.store.intent_for(CASE_KEY)
        assert intent.status == STATUS_WITHDRAWN
        # 候选没动：仍是「已确认未上报」
        assert gate.status(CASE_KEY) == STATUS_CONFIRMED


# ---------------------------------------------------------------------------
# 4. 系统不自动推进
# ---------------------------------------------------------------------------


class Test系统不自动推进:
    def test_登记候选后就是草稿(self, gate):
        assert gate.status(CASE_KEY) == STATUS_DRAFT
        assert gate.legal_actions(CASE_KEY) == (
            "confirm",
            "reject",
            "return_for_completion",
            "withdraw",
        )
        assert gate.history(CASE_KEY) == ()

    def test_没有操作人就不推进(self, gate):
        with pytest.raises(StateMachineError) as excinfo:
            gate.confirm(CASE_KEY, "")
        assert excinfo.value.code == "CONFIRM_OPERATOR_REQUIRED"
        assert gate.status(CASE_KEY) == STATUS_DRAFT

    def test_确认动作不会被自动触发(self, gate):
        # 取数、判定、比对都不经过确认门 —— 候选落库后状态不变
        assert gate.status(CASE_KEY) == STATUS_DRAFT
        assert gate.store.intent_for(CASE_KEY) is None


# ---------------------------------------------------------------------------
# 5. 脱敏
# ---------------------------------------------------------------------------


class Test脱敏:
    def test_产出件不含姓名床号身份证(self, gate):
        gate.confirm(CASE_KEY, OPERATOR)
        gate.submit(CASE_KEY, CountingReporter())
        rows = [record.as_row() for record in gate.store.all()]
        rows += [entry.as_row() for entry in gate.history(CASE_KEY)]
        for row in rows:
            for banned in ("姓名", "床号", "身份证", "住院号"):
                assert banned not in row
        assert CASE_KEY.split("#")[0] in rows[0]["case_key"]
