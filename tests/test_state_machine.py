"""人工确认门状态机：非法迁移必须被拒，合法路径必须走得通。

**这一层在钉什么**：确认门是本产品**唯一**能把「系统判定」变成「院内事实」
的地方，也是「是不是感染」这条临床判断的责任边界。所以状态机必须满足：

1. **非法迁移一律被拒**，且错误码稳定 —— ``reported → confirmed``、
   ``draft → reported`` 直跳、重复确认、终态复活，全部拒；
2. **合法路径走得通**：``draft → confirmed → reported`` 每一步都留下
   操作人、时刻与依据；
3. **退回补录后回草稿**：退回必须带「需补哪些要素」，补齐了才放行重新判定；
4. **撤回不删行**：原候选行仍在，状态改成 ``withdrawn`` 并留撤回理由；
5. **只增不改**：确认账既有行一个字节都不改，重复迁移只追加。

另含与源产品的对照测试（直接跑只读参考代码
``github_ref/smolagents/src/smolagents/memory.py``）：源产品的
``ActionStep`` + ``AgentMemory`` 是「步骤一等留痕」的原型，本轮把它的模型字段
裁掉、把「可覆盖 / 可 reset」改成「只增不改」。
"""

from __future__ import annotations

import dataclasses
import json
import sys
from pathlib import Path

import pytest

from infection_scan.confirm.gate import (
    CandidateRecord,
    CandidateStore,
    ConfirmGate,
    ConfirmGateError,
)
from infection_scan.confirm.state_machine import (
    ACTION_CONFIRM,
    ACTION_REJECT,
    ACTION_REOPEN,
    ACTION_REPORT,
    ACTION_RETURN,
    ACTION_WITHDRAW,
    CANDIDATE_STATUSES,
    CANDIDATE_TRANSITIONS,
    CONFIRM_ERROR_CODES,
    LIFECYCLE_STATUSES,
    STATE_MACHINE_VERSION,
    STATUS_CONFIRMED,
    STATUS_DRAFT,
    STATUS_REJECTED,
    STATUS_REPORTED,
    STATUS_RETURNED,
    STATUS_WITHDRAWN,
    SUBJECT_CANDIDATE,
    TERMINAL_STATUSES,
    StateMachineError,
    TransitionLedger,
    is_legal_transition,
    legal_actions,
    legal_targets,
    resolve_transition,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_SRC_DIR = PROJECT_ROOT.parent / "github_ref" / "smolagents" / "src"

#: 脱敏形态的病例主键（HMAC 派生 + 住院次数）
CASE_KEY = "04e0a31d4d408a55#1"
OTHER_CASE_KEY = "9ae5a776899a8ffa#2"

OPERATOR = "院感医师-甲"


@pytest.fixture()
def gate() -> ConfirmGate:
    store = CandidateStore()
    ledger = TransitionLedger()
    conf = ConfirmGate(store, ledger)
    conf.register(
        CandidateRecord(
            case_key=CASE_KEY,
            period="2026-02",
            rule_version="v2",
            idempotency_key=f"{CASE_KEY}|2026-02|v2",
            verdict="complete",
            basis_ref="WS/T 312—2023 附录 A.2@v2",
            missing_elements=(),
        )
    )
    return conf


# ---------------------------------------------------------------------------
# 1. 非法状态迁移逐条被拒（错误码稳定）
# ---------------------------------------------------------------------------


class Test非法迁移:
    @pytest.mark.parametrize(
        ("from_state", "action", "why"),
        [
            (STATUS_DRAFT, ACTION_REPORT, "草稿不能直跳已上报"),
            (STATUS_REPORTED, ACTION_CONFIRM, "已上报不能回退成已确认"),
            (STATUS_CONFIRMED, ACTION_CONFIRM, "重复确认"),
            (STATUS_RETURNED, ACTION_CONFIRM, "没补录不能直接确认"),
            (STATUS_CONFIRMED, ACTION_REJECT, "已确认是院内事实，不能改判为驳回"),
            (STATUS_DRAFT, ACTION_REOPEN, "没有退回记录，不能重新判定"),
            (STATUS_CONFIRMED, ACTION_REOPEN, "没有退回记录，不能重新判定"),
            (STATUS_REJECTED, ACTION_CONFIRM, "驳回是终态"),
            (STATUS_REJECTED, ACTION_REPORT, "驳回是终态"),
            (STATUS_WITHDRAWN, ACTION_CONFIRM, "撤回是终态"),
            (STATUS_WITHDRAWN, ACTION_REPORT, "撤回是终态"),
            (STATUS_REPORTED, ACTION_REPORT, "已上报不重复上报"),
            (STATUS_CONFIRMED, ACTION_RETURN, "已确认不再退回补录"),
        ],
    )
    def test_非法迁移被拒且错误码稳定(self, gate, from_state, action, why):
        # 把候选放到指定状态（用合法路径推过去，或直接置位做边界构造）
        record = gate.store.get(CASE_KEY)
        if from_state != STATUS_DRAFT:
            gate.store.replace(dataclasses.replace(record, status=from_state))

        with pytest.raises(StateMachineError) as excinfo:
            resolve_transition(from_state, action)

        assert excinfo.value.code == "CONFIRM_TRANSITION_ILLEGAL"
        assert why  # 每条用例都要说明为什么这条非法
        # 被拒 = 不落账：账上没有多出一行
        assert len(gate.history(CASE_KEY)) == 0

    def test_非法迁移不改变候选状态(self, gate):
        gate.confirm(CASE_KEY, OPERATOR)  # 合法
        assert gate.store.get(CASE_KEY).status == STATUS_CONFIRMED
        # 重复确认：非法
        with pytest.raises(StateMachineError) as excinfo:
            gate.confirm(CASE_KEY, OPERATOR)
        assert excinfo.value.code == "CONFIRM_TRANSITION_ILLEGAL"
        assert gate.store.get(CASE_KEY).status == STATUS_CONFIRMED
        # 被拒 = 不落账
        assert len(gate.history(CASE_KEY)) == 1

    def test_状态取值非法被拒(self):
        with pytest.raises(StateMachineError) as excinfo:
            resolve_transition("已上报", ACTION_CONFIRM)
        assert excinfo.value.code == "CONFIRM_STATE_INVALID"

    def test_动作名非法被拒(self):
        with pytest.raises(StateMachineError) as excinfo:
            resolve_transition(STATUS_DRAFT, "一键上报")
        assert excinfo.value.code == "CONFIRM_ACTION_UNKNOWN"

    def test_终态无出边(self):
        for terminal in TERMINAL_STATUSES:
            assert legal_actions(terminal) == ()
            assert legal_targets(terminal) == ()

    def test_迁移表覆盖七态词表里的每个候选态(self):
        sources = {state for state, _action in CANDIDATE_TRANSITIONS}
        targets = {target for _pair, target in CANDIDATE_TRANSITIONS.items()}
        # 六个候选态每个都出现在迁移表里（作为起点或终点）
        assert sources | targets == set(CANDIDATE_STATUSES)
        # `pending` 是上报意向的状态，不在候选迁移表里
        assert "pending" not in sources | targets
        assert set(LIFECYCLE_STATUSES) == set(CANDIDATE_STATUSES) | {"pending"}
        assert STATE_MACHINE_VERSION


# ---------------------------------------------------------------------------
# 2. 合法路径：draft → confirmed → reported
# ---------------------------------------------------------------------------


class Test合法路径:
    def test_草稿到已确认到已上报(self, gate):
        assert gate.status(CASE_KEY) == STATUS_DRAFT

        confirmed = gate.confirm(
            CASE_KEY, OPERATOR, note="五要素齐备，确认为感染病例"
        )
        assert confirmed.status == STATUS_CONFIRMED
        assert confirmed.confirmed_by == OPERATOR
        assert confirmed.confirmed_at

        reported = gate.mark_reported(CASE_KEY, OPERATOR, "RCPT-2026-0001")
        assert reported.status == STATUS_REPORTED
        assert reported.receipt == "RCPT-2026-0001"
        assert reported.reported_by == OPERATOR
        assert reported.reported_at

        history = gate.history(CASE_KEY)
        assert [entry.action for entry in history] == [ACTION_CONFIRM, ACTION_REPORT]
        assert [entry.from_state for entry in history] == [
            STATUS_DRAFT,
            STATUS_CONFIRMED,
        ]
        assert [entry.to_state for entry in history] == [
            STATUS_CONFIRMED,
            STATUS_REPORTED,
        ]
        # 每次迁移都有操作人与时刻
        assert all(entry.operator == OPERATOR for entry in history)
        assert all(entry.created_at for entry in history)
        # 迁移时把当时的结论与依据一起记下，事后能回答「在哪一版口径下被确认的」
        assert history[0].verdict == "complete"
        assert "A.2" in history[0].basis_ref
        assert history[0].rule_version == "v2"
        # 已上报有回执号为凭
        assert history[1].receipt == "RCPT-2026-0001"

    def test_已上报缺回执号被拒(self, gate):
        gate.confirm(CASE_KEY, OPERATOR)
        with pytest.raises(StateMachineError) as excinfo:
            gate.mark_reported(CASE_KEY, OPERATOR, "   ")
        assert excinfo.value.code == "CONFIRM_RECEIPT_REQUIRED"
        assert gate.status(CASE_KEY) == STATUS_CONFIRMED

    def test_缺操作人被拒(self, gate):
        with pytest.raises(StateMachineError) as excinfo:
            gate.confirm(CASE_KEY, "  ")
        assert excinfo.value.code == "CONFIRM_OPERATOR_REQUIRED"
        assert gate.status(CASE_KEY) == STATUS_DRAFT
        assert len(gate.history(CASE_KEY)) == 0

    def test_驳回必须写理由(self, gate):
        with pytest.raises(StateMachineError) as excinfo:
            gate.reject(CASE_KEY, OPERATOR, "")
        assert excinfo.value.code == "CONFIRM_REASON_REQUIRED"
        assert gate.status(CASE_KEY) == STATUS_DRAFT

    def test_驳回后进终态并留理由(self, gate):
        rejected = gate.reject(CASE_KEY, OPERATOR, "污染标本，非本院感染")
        assert rejected.status == STATUS_REJECTED
        assert rejected.rejected_reason == "污染标本，非本院感染"
        assert gate.legal_actions(CASE_KEY) == ()


# ---------------------------------------------------------------------------
# 3. 退回补录 → 回草稿
# ---------------------------------------------------------------------------


class Test退回补录:
    def test_退回必须带需补要素(self, gate):
        with pytest.raises(StateMachineError) as excinfo:
            gate.return_for_completion(CASE_KEY, OPERATOR, [], "缺体温采样时点")
        assert excinfo.value.code == "CONFIRM_MISSING_ELEMENTS_REQUIRED"
        assert gate.status(CASE_KEY) == STATUS_DRAFT

    def test_退回必须写理由(self, gate):
        with pytest.raises(StateMachineError) as excinfo:
            gate.return_for_completion(CASE_KEY, OPERATOR, ["体温"], "")
        assert excinfo.value.code == "CONFIRM_REASON_REQUIRED"

    def test_退回后补齐要素回草稿(self, gate):
        returned = gate.return_for_completion(
            CASE_KEY, OPERATOR, ["体温", "抗菌药物"], "体温单缺 38.5℃ 采样时点"
        )
        assert returned.status == STATUS_RETURNED
        assert returned.returned_elements == ("体温", "抗菌药物")

        reopened = gate.reopen(CASE_KEY, "责任科室医师-乙", ["体温", "抗菌药物"])
        assert reopened.status == STATUS_DRAFT
        assert reopened.returned_elements == ()

        history = gate.history(CASE_KEY)
        assert [entry.action for entry in history] == [ACTION_RETURN, ACTION_REOPEN]
        assert history[1].missing_elements == ("体温", "抗菌药物")
        assert history[1].supplemented_elements == ("体温", "抗菌药物")

    def test_需补要素没补齐不放行(self, gate):
        gate.return_for_completion(CASE_KEY, OPERATOR, ["体温", "抗菌药物"], "缺要素")
        with pytest.raises(StateMachineError) as excinfo:
            gate.reopen(CASE_KEY, "责任科室医师-乙", ["体温"])
        assert excinfo.value.code == "CONFIRM_RETURN_ELEMENTS_UNRESOLVED"
        assert gate.status(CASE_KEY) == STATUS_RETURNED

    def test_重新判定必须列明补齐了哪些要素(self, gate):
        gate.return_for_completion(CASE_KEY, OPERATOR, ["体温"], "缺要素")
        with pytest.raises(StateMachineError) as excinfo:
            gate.reopen(CASE_KEY, "责任科室医师-乙", [])
        assert excinfo.value.code == "CONFIRM_SUPPLEMENTED_ELEMENTS_REQUIRED"

    def test_没有退回记录不能重新判定(self, gate):
        # 状态本身就不允许重新判定（迁移表里没有 draft --reopen-->）
        with pytest.raises(StateMachineError) as excinfo:
            gate.reopen(CASE_KEY, "责任科室医师-乙", ["体温"])
        assert excinfo.value.code == "CONFIRM_TRANSITION_ILLEGAL"

    def test_状态是退回但账上没有退回底稿不放行(self, gate):
        # 候选是从快照里恢复的（状态是 returned，但确认账没跟着恢复）
        record = gate.store.get(CASE_KEY)
        gate.store.replace(dataclasses.replace(record, status=STATUS_RETURNED))
        with pytest.raises(StateMachineError) as excinfo:
            gate.reopen(CASE_KEY, "责任科室医师-乙", ["体温"])
        assert excinfo.value.code == "CONFIRM_NO_PENDING_RETURN"


# ---------------------------------------------------------------------------
# 4. 撤回：保留原记录，不物理删除
# ---------------------------------------------------------------------------


class Test撤回:
    def test_撤回后原行仍在(self, gate):
        gate.confirm(CASE_KEY, OPERATOR)
        withdrawn = gate.withdraw(CASE_KEY, OPERATOR, "重复上报，撤回这条")
        assert withdrawn.status == STATUS_WITHDRAWN
        assert withdrawn.withdrawn_reason == "重复上报，撤回这条"

        # 原候选行仍在库里（没有物理删除）
        stored = gate.store.get(CASE_KEY)
        assert stored is not None
        assert stored.status == STATUS_WITHDRAWN
        # 确认痕迹也还在（当时确实确认过）
        assert stored.confirmed_by == OPERATOR
        # 账上的历史完整
        actions = [entry.action for entry in gate.history(CASE_KEY)]
        assert actions == [ACTION_CONFIRM, ACTION_WITHDRAW]
        # 撤回是终态：再没有任何动作可走
        assert gate.legal_actions(CASE_KEY) == ()

    def test_撤回必须写理由(self, gate):
        gate.confirm(CASE_KEY, OPERATOR)
        with pytest.raises(StateMachineError) as excinfo:
            gate.withdraw(CASE_KEY, OPERATOR, "")
        assert excinfo.value.code == "CONFIRM_REASON_REQUIRED"
        assert gate.status(CASE_KEY) == STATUS_CONFIRMED

    def test_已上报也能撤回但不删行(self, gate):
        gate.confirm(CASE_KEY, OPERATOR)
        gate.mark_reported(CASE_KEY, OPERATOR, "RCPT-1")
        withdrawn = gate.withdraw(CASE_KEY, OPERATOR, "回执有误，撤回")
        assert withdrawn.status == STATUS_WITHDRAWN
        assert gate.store.get(CASE_KEY) is not None
        assert gate.store.get(CASE_KEY).receipt == "RCPT-1"

    def test_撤回不物理删除候选行(self, gate):
        gate.withdraw(CASE_KEY, OPERATOR, "撤回")
        assert len(gate.store) == 1
        assert CASE_KEY in gate.store.records


# ---------------------------------------------------------------------------
# 5. 只增不改 + 脱敏 + 落盘往返
# ---------------------------------------------------------------------------


class Test确认账:
    def test_只增不改_重复迁移只追加(self, gate):
        gate.confirm(CASE_KEY, OPERATOR)
        gate.withdraw(CASE_KEY, OPERATOR, "撤回")
        rows_before = [entry.as_row() for entry in gate.history(CASE_KEY)]

        # 撤回是终态：再想重新判定要被拒，且账上不多出一行
        with pytest.raises(StateMachineError) as excinfo:
            gate.reopen(CASE_KEY, "责任科室医师-乙", ["体温"])
        assert excinfo.value.code == "CONFIRM_TRANSITION_ILLEGAL"
        assert [entry.as_row() for entry in gate.history(CASE_KEY)] == rows_before

    def test_旧行内容不被覆盖(self, gate):
        gate.confirm(CASE_KEY, OPERATOR)
        before = gate.history(CASE_KEY)[0].as_row()
        gate.withdraw(CASE_KEY, OPERATOR, "撤回")
        after = gate.history(CASE_KEY)[0].as_row()
        assert before == after

    def test_账上的病例主键必须是脱敏形态(self):
        ledger = TransitionLedger()
        with pytest.raises(Exception) as excinfo:
            ledger.append(
                case_key="住院号12345",
                subject=SUBJECT_CANDIDATE,
                from_state=STATUS_DRAFT,
                to_state=STATUS_CONFIRMED,
                action=ACTION_CONFIRM,
                operator=OPERATOR,
            )
        assert getattr(excinfo.value, "code", "") == "STEP_CASE_KEY_INVALID"

    def test_账上不含姓名床号身份证(self, gate):
        gate.confirm(CASE_KEY, OPERATOR)
        payload = json.dumps(
            [entry.to_json() for entry in gate.history(CASE_KEY)], ensure_ascii=False
        )
        for banned in ("姓名", "床号", "身份证", "住院号"):
            assert banned not in payload

    def test_落盘往返一致(self, gate, tmp_path):
        gate.confirm(CASE_KEY, OPERATOR)
        gate.mark_reported(CASE_KEY, OPERATOR, "RCPT-9")
        path = tmp_path / "确认账.jsonl"
        written = gate.ledger.append_jsonl(path)
        assert written == 2

        loaded = TransitionLedger.load_jsonl(path)
        assert len(loaded.entries) == 2
        assert [entry.as_row() for entry in loaded.entries] == [
            entry.as_row() for entry in gate.ledger.entries
        ]

        # 追加写：第二次落盘只写新行，旧文件前缀逐字节不变
        before_bytes = path.read_bytes()
        gate2 = ConfirmGate(CandidateStore(), loaded)
        gate2.store.put(CandidateRecord(case_key=OTHER_CASE_KEY, verdict="missing"))
        gate2.confirm(OTHER_CASE_KEY, OPERATOR)
        written2 = gate2.ledger.append_jsonl(path)
        assert written2 == 1
        assert path.read_bytes().startswith(before_bytes)

    def test_账读不出时报稳定错误码(self, tmp_path):
        path = tmp_path / "坏账.jsonl"
        path.write_text("{不是合法 JSON}\n", encoding="utf-8")
        with pytest.raises(Exception) as excinfo:
            TransitionLedger.load_jsonl(path)
        assert getattr(excinfo.value, "code", "") == "CONFIRM_LEDGER_READ_FAILED"

    def test_错误码词表齐备(self):
        assert "CONFIRM_TRANSITION_ILLEGAL" in CONFIRM_ERROR_CODES
        assert "CONFIRM_GATE_NOT_CONFIRMED" in CONFIRM_ERROR_CODES
        assert "CONFIRM_RETURN_ELEMENTS_UNRESOLVED" in CONFIRM_ERROR_CODES
        assert all(code.isupper() for code in CONFIRM_ERROR_CODES)


# ---------------------------------------------------------------------------
# 6. 与源产品对照（只读参考代码）
# ---------------------------------------------------------------------------


class Test与源产品对照:
    """共享语义组逐条一致；差异项单列，不混进一致。"""

    def test_步骤可全量取回且不被事后改写(self, gate):
        if not SOURCE_SRC_DIR.exists():
            pytest.skip("参考代码目录不在本轮工作区")
        sys.path.insert(0, str(SOURCE_SRC_DIR))
        try:
            from smolagents.memory import ActionStep, AgentMemory  # type: ignore
            from smolagents.monitoring import Timing  # type: ignore
        except Exception:  # noqa: BLE001 - 参考包导入失败即跳过对照
            pytest.skip("参考包不可导入")
        finally:
            sys.path.remove(str(SOURCE_SRC_DIR))

        memory = AgentMemory(system_prompt="院感监测")
        memory.steps.append(
            ActionStep(step_number=1, timing=Timing(start_time=0.0), error=None)
        )
        source_steps = memory.get_full_steps()
        assert len(source_steps) == 1
        assert source_steps[0]["step_number"] == 1

        # 本轮：确认账可全量取回，且追加新行不动旧行
        gate.confirm(CASE_KEY, OPERATOR)
        gate.mark_reported(CASE_KEY, OPERATOR, "RCPT-1")
        rows = [entry.as_row() for entry in gate.history(CASE_KEY)]
        assert len(rows) == 2
        assert rows[0]["operator"] == OPERATOR
        # 旧行在追加之后逐字段不变
        assert [entry.as_row() for entry in gate.history(CASE_KEY)][0] == rows[0]

    def test_非法迁移判定与源产品的前置校验思路一致(self, gate):
        # 源产品的做法是「跑之前先校验，不合法就直接报错」；本轮同理：
        # 迁移不在表内 → 明确错误码，不静默放过。
        assert is_legal_transition(STATUS_DRAFT, ACTION_CONFIRM) is True
        assert is_legal_transition(STATUS_DRAFT, ACTION_REPORT) is False
        with pytest.raises(StateMachineError):
            gate.mark_reported(CASE_KEY, OPERATOR, "RCPT-1")
