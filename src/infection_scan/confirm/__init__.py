"""人工确认门：候选生命周期状态机 + 确认门（状态推进的唯一入口）。

* :mod:`~infection_scan.confirm.state_machine` —— 七态词表、候选与上报意向的
  迁移矩阵、只增不改的确认账；
* :mod:`~infection_scan.confirm.gate` —— 候选行、上报意向与
  :class:`~infection_scan.confirm.gate.ConfirmGate`（**唯一**能推进状态、
  **唯一**能触发上报的入口）。

这一层的存在意义：判定链只回答「要素齐不齐」，「是不是感染」是临床判断，
只能由院感医师下。确认门把这条责任边界写进代码 —— **未经医师确认的候选
不得触发上报**，且每一次状态迁移都留下操作人、时刻与理由。
"""

from __future__ import annotations

from .gate import (
    CandidateRecord,
    CandidateStore,
    ConfirmGate,
    ConfirmGateError,
    ReportIntent,
    Reporter,
)
from .state_machine import (
    ACTION_CANCEL,
    ACTION_CONFIRM,
    ACTION_REJECT,
    ACTION_REGISTER,
    ACTION_REOPEN,
    ACTION_REPORT,
    ACTION_REPORT_FAILED,
    ACTION_RETURN,
    ACTION_WITHDRAW,
    CANDIDATE_ACTIONS,
    CANDIDATE_STATUSES,
    CANDIDATE_TRANSITIONS,
    CONFIRM_ERROR_CODES,
    CONFIRMED_STATUSES,
    INTENT_ACTIONS,
    INTENT_STATUSES,
    INTENT_TRANSITIONS,
    LIFECYCLE_STATUSES,
    REPORTED_STATUSES,
    STATE_MACHINE_VERSION,
    STATUS_CONFIRMED,
    STATUS_DRAFT,
    STATUS_PENDING,
    STATUS_REJECTED,
    STATUS_REPORTED,
    STATUS_RETURNED,
    STATUS_WITHDRAWN,
    SUBJECT_CANDIDATE,
    SUBJECT_INTENT,
    TERMINAL_STATUSES,
    TRANSITION_LEDGER_COLUMNS,
    StateMachineError,
    TransitionEntry,
    TransitionLedger,
    is_legal_transition,
    legal_actions,
    legal_targets,
    now_stamp,
    resolve_intent_transition,
    resolve_transition,
)

__all__ = [
    "ACTION_CANCEL",
    "ACTION_CONFIRM",
    "ACTION_REJECT",
    "ACTION_REGISTER",
    "ACTION_REOPEN",
    "ACTION_REPORT",
    "ACTION_REPORT_FAILED",
    "ACTION_RETURN",
    "ACTION_WITHDRAW",
    "CANDIDATE_ACTIONS",
    "CANDIDATE_STATUSES",
    "CANDIDATE_TRANSITIONS",
    "CONFIRM_ERROR_CODES",
    "CONFIRMED_STATUSES",
    "INTENT_ACTIONS",
    "INTENT_STATUSES",
    "INTENT_TRANSITIONS",
    "LIFECYCLE_STATUSES",
    "REPORTED_STATUSES",
    "STATE_MACHINE_VERSION",
    "STATUS_CONFIRMED",
    "STATUS_DRAFT",
    "STATUS_PENDING",
    "STATUS_REJECTED",
    "STATUS_REPORTED",
    "STATUS_RETURNED",
    "STATUS_WITHDRAWN",
    "SUBJECT_CANDIDATE",
    "SUBJECT_INTENT",
    "TERMINAL_STATUSES",
    "TRANSITION_LEDGER_COLUMNS",
    "CandidateRecord",
    "CandidateStore",
    "ConfirmGate",
    "ConfirmGateError",
    "ReportIntent",
    "Reporter",
    "StateMachineError",
    "TransitionEntry",
    "TransitionLedger",
    "is_legal_transition",
    "legal_actions",
    "legal_targets",
    "now_stamp",
    "resolve_intent_transition",
    "resolve_transition",
]
