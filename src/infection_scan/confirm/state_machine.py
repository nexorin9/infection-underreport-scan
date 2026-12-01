"""人工确认门状态机：候选从「草稿」到「已确认」到「已上报」的生命周期。

**这一层是什么**：判定链只回答「要素齐不齐」，**不回答「是不是感染」**——
后者是临床判断，只能由院感医师下。确认门就是把这条责任边界**写进代码**的
地方：候选的生命周期由一张**状态迁移表**约束，非法迁移一律被拒并返回稳定
错误码，每一次迁移都留下操作人、时刻与理由。

**七态词表**（与 :mod:`infection_scan.diff.metrics` 共用同一份定义 —— metrics
从本模块转发，两处不各写一份）::

    draft ──confirm──► confirmed ──report──► reported
      │                   │                        │
      │                   │                        └──withdraw──► withdrawn
      │                   └──withdraw──► withdrawn
      ├──reject──► rejected（终态）
      ├──return_for_completion──► returned ──reopen──► draft
      └──withdraw──► withdrawn（终态）

**`pending` 落在上报意向上，不落在候选行上**（这是本模块最容易被写错的一点）：
写回失败那一刻，**候选本身仍然是 ``confirmed``**（已确认未上报）——这正是
漏报率分子要抓的那一类。若把候选写成 ``pending``，它就掉出了漏报率的分母，
等于把一次上报失败从账上抹掉了。``pending`` 是**上报意向**的状态
（写回失败待重投），落在 ``chain_report_intent`` 上，与
:mod:`infection_scan.diff.metrics` 的口径一致（意向行不进分子分母）。

**为什么是「只增不改的确认账」**：院感科要回答的是「**当时**是谁、在什么口径下、
把这条候选判成了什么、谁确认的、谁上报的、拿的哪个回执号」。所以每一次迁移
都追加一行（:class:`TransitionEntry` 是 frozen dataclass，改不动），既有行
一个字节都不改 —— 与判定链的步骤账（:mod:`infection_scan.chain.steps`）同一
条纪律。

**与源产品的对应**：源产品把「多步执行」做成**可回看的一等留痕对象**
（``github_ref/smolagents/src/smolagents/memory.py:51-90`` ``ActionStep`` 带
``step_number`` / ``timing`` / ``error``；``:214-277`` ``AgentMemory`` 用
``get_full_steps()``（``:242``）取回全量步骤、``replay()``（``:248``）回放历史）。
本轮把这套「步骤一等留痕」的思路改写成**院内状态迁移留痕**：源产品的一步是
「模型做了一次动作」，本轮的一条迁移是「院感医师把一条候选推到了下一个状态」，
两边都要回答「当时发生了什么、谁做的、依据是什么」。

错误码、字段清单与迁移矩阵见 ``docs/CONFIRM.md``。
"""

from __future__ import annotations

import datetime as dt
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

from ..chain.steps import assert_desensitized_case_key

__all__ = [
    "ACTION_CANCEL",
    "ACTION_CONFIRM",
    "ACTION_REJECT",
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


# ---------------------------------------------------------------------------
# 稳定错误码（界面与 doctor 自检按错误码归类，不解析文案）
# ---------------------------------------------------------------------------

CONFIRM_ERROR_CODES: dict[str, str] = {
    "CONFIRM_STATE_INVALID": "状态取值不在七态词表内",
    "CONFIRM_ACTION_UNKNOWN": "动作名不在动作取值域内",
    "CONFIRM_TRANSITION_ILLEGAL": "非法状态迁移：该状态下的该动作不在迁移表内",
    "CONFIRM_OPERATOR_REQUIRED": "缺少操作人（唯一推进者是院感医师，系统不自动推进）",
    "CONFIRM_REASON_REQUIRED": "缺少理由（驳回 / 退回 / 撤回都要写清理由）",
    "CONFIRM_MISSING_ELEMENTS_REQUIRED": "退回补录必须带「需补哪些要素」",
    "CONFIRM_SUPPLEMENTED_ELEMENTS_REQUIRED": "补录后重新判定必须带「补齐了哪些要素」",
    "CONFIRM_RETURN_ELEMENTS_UNRESOLVED": "退回需补要素尚未补齐，不放行重新判定",
    "CONFIRM_NO_PENDING_RETURN": "当前没有待补录的退回记录，不能重新判定",
    "CONFIRM_RECEIPT_REQUIRED": "已上报必须有回执号为凭",
    "CONFIRM_DETAIL_REQUIRED": "写回失败必须留错误摘要",
    "CONFIRM_CASE_KEY_INVALID": "病例主键不是脱敏形态，拒绝落账",
    "CONFIRM_RECORD_MISSING": "台账里没有这条候选",
    "CONFIRM_RECORD_EXISTS": "这条候选已存在，不覆盖既有记录",
    "CONFIRM_GATE_NOT_CONFIRMED": "未经医师确认，不得触发上报（零外发）",
    "CONFIRM_REPORT_FAILED": "写回失败：候选仍为已确认未上报，上报意向转待重投",
    "CONFIRM_LEDGER_READ_FAILED": "确认账读不出（格式非法或编码异常）",
}


class StateMachineError(RuntimeError):
    """确认门状态机错误（带稳定错误码 ``code``）。"""

    def __init__(self, message: str, code: str) -> None:
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------
# 状态词表（七态）
# ---------------------------------------------------------------------------

#: 候选草稿：要素未齐，医师还没看过。
STATUS_DRAFT = "draft"
#: 院内事实：医师已确认（要素齐备 + 确认是感染病例）。
STATUS_CONFIRMED = "confirmed"
#: 已上报：以**回执号**为凭。
STATUS_REPORTED = "reported"
#: 医师驳回：不是感染病例（终态）。
STATUS_REJECTED = "rejected"
#: 退回补录：带「需补哪些要素」，补齐后回到 ``draft``。
STATUS_RETURNED = "returned"
#: 写回失败待重投（**上报意向**的状态，不是候选的状态）。
STATUS_PENDING = "pending"
#: 撤回：保留原记录，不物理删除（终态）。
STATUS_WITHDRAWN = "withdrawn"

#: 候选台账里可能出现的全部状态（**七态词表**，与指标层共用）。
LIFECYCLE_STATUSES: tuple[str, ...] = (
    STATUS_DRAFT,
    STATUS_CONFIRMED,
    STATUS_REPORTED,
    STATUS_REJECTED,
    STATUS_RETURNED,
    STATUS_PENDING,
    STATUS_WITHDRAWN,
)

#: **候选行**可能取到的状态（``pending`` 不在其中 —— 见模块文档）。
CANDIDATE_STATUSES: tuple[str, ...] = (
    STATUS_DRAFT,
    STATUS_CONFIRMED,
    STATUS_REPORTED,
    STATUS_REJECTED,
    STATUS_RETURNED,
    STATUS_WITHDRAWN,
)

#: **上报意向**可能取到的状态。
INTENT_STATUSES: tuple[str, ...] = (
    STATUS_PENDING,
    STATUS_REPORTED,
    STATUS_WITHDRAWN,
)

#: 终态：再无合法出边（``reported`` 可被撤回，是唯一例外）。
TERMINAL_STATUSES: tuple[str, ...] = (STATUS_REJECTED, STATUS_WITHDRAWN)

#: **计入「已确认」的状态**：漏报率的分子分母都只取这些。
CONFIRMED_STATUSES: tuple[str, ...] = (STATUS_CONFIRMED, STATUS_REPORTED)

#: 计入「已报告」的状态（分子里要减掉的那部分）。
REPORTED_STATUSES: tuple[str, ...] = (STATUS_REPORTED,)


# ---------------------------------------------------------------------------
# 动作
# ---------------------------------------------------------------------------

#: 医师确认：要素齐备且确认是感染病例 → 院内事实。
ACTION_CONFIRM = "confirm"
#: 医师驳回：不是感染病例（终态）。
ACTION_REJECT = "reject"
#: 退回补录：带需补要素 → 等责任科室补录。
ACTION_RETURN = "return_for_completion"
#: 补录完成后重新进入判定链（回到 ``draft``）。
ACTION_REOPEN = "reopen"
#: 上报成功：以回执号为凭。
ACTION_REPORT = "report"
#: 撤回：保留原记录，不物理删除。
ACTION_WITHDRAW = "withdraw"

#: 候选行上的合法动作。
CANDIDATE_ACTIONS: tuple[str, ...] = (
    ACTION_CONFIRM,
    ACTION_REJECT,
    ACTION_RETURN,
    ACTION_REOPEN,
    ACTION_REPORT,
    ACTION_WITHDRAW,
)

#: 上报意向上的合法动作（意向对象的状态词表与候选不同）。
ACTION_REGISTER = "register"
ACTION_REPORT_FAILED = "report_failed"
ACTION_CANCEL = "cancel"

INTENT_ACTIONS: tuple[str, ...] = (
    ACTION_REGISTER,
    ACTION_REPORT,
    ACTION_REPORT_FAILED,
    ACTION_CANCEL,
)


# ---------------------------------------------------------------------------
# 迁移矩阵
# ---------------------------------------------------------------------------

#: 候选状态迁移表：``(当前状态, 动作) -> 目标状态``。
#:
#: 表里**没有**的组合一律非法 —— 不在表里 = 不许走，不靠 if 判断散落在各处。
CANDIDATE_TRANSITIONS: dict[tuple[str, str], str] = {
    (STATUS_DRAFT, ACTION_CONFIRM): STATUS_CONFIRMED,
    (STATUS_DRAFT, ACTION_REJECT): STATUS_REJECTED,
    (STATUS_DRAFT, ACTION_RETURN): STATUS_RETURNED,
    (STATUS_DRAFT, ACTION_WITHDRAW): STATUS_WITHDRAWN,
    (STATUS_CONFIRMED, ACTION_REPORT): STATUS_REPORTED,
    (STATUS_CONFIRMED, ACTION_WITHDRAW): STATUS_WITHDRAWN,
    (STATUS_REPORTED, ACTION_WITHDRAW): STATUS_WITHDRAWN,
    (STATUS_RETURNED, ACTION_REOPEN): STATUS_DRAFT,
}

#: 上报意向状态迁移表。
INTENT_TRANSITIONS: dict[tuple[str, str], str] = {
    (STATUS_PENDING, ACTION_REPORT): STATUS_REPORTED,
    (STATUS_PENDING, ACTION_REPORT_FAILED): STATUS_PENDING,
    (STATUS_PENDING, ACTION_CANCEL): STATUS_WITHDRAWN,
}

#: 状态机口径版本（迁移表本身也可版本化 —— 改了矩阵就得升版本）。
STATE_MACHINE_VERSION = "v1"

#: 记账主体：候选行 / 上报意向。
SUBJECT_CANDIDATE = "candidate"
SUBJECT_INTENT = "intent"

#: 「此前没有这条意向」时 ``from_state`` 用的占位（首次登记上报意向）。
NO_PRIOR_STATE = ""


def legal_actions(status: str) -> tuple[str, ...]:
    """某状态下**允许**的动作（按迁移表列出，顺序稳定）。"""

    state = str(status or "").strip()
    return tuple(
        action for (from_state, action) in CANDIDATE_TRANSITIONS if from_state == state
    )


def legal_targets(status: str) -> tuple[str, ...]:
    """某状态下**可以到达**的目标状态（按迁移表列出，顺序稳定）。"""

    state = str(status or "").strip()
    return tuple(
        target for (from_state, _action), target in CANDIDATE_TRANSITIONS.items()
        if from_state == state
    )


def is_legal_transition(current_status: str, action: str) -> bool:
    """这条迁移是否合法（不抛异常，供界面做按钮可用性判断）。"""

    return (str(current_status or "").strip(), str(action or "").strip()) in CANDIDATE_TRANSITIONS


def resolve_transition(current_status: str, action: str) -> str:
    """查迁移表，返回目标状态。

    非法迁移 → 抛 :class:`StateMachineError`（``CONFIRM_TRANSITION_ILLEGAL``）：
    **不被拒就不落账**，也不静默当成「什么都没发生」。
    """

    state = str(current_status or "").strip()
    if state not in LIFECYCLE_STATUSES:
        raise StateMachineError(
            f"状态取值非法：{current_status!r} 不在七态词表 {list(LIFECYCLE_STATUSES)} 内",
            "CONFIRM_STATE_INVALID",
        )
    act = str(action or "").strip()
    if act not in CANDIDATE_ACTIONS:
        raise StateMachineError(
            f"动作名非法：{action!r} 不在候选动作取值域 {list(CANDIDATE_ACTIONS)} 内",
            "CONFIRM_ACTION_UNKNOWN",
        )
    target = CANDIDATE_TRANSITIONS.get((state, act))
    if target is None:
        allowed = legal_actions(state)
        raise StateMachineError(
            f"非法状态迁移：{state} --{act}--> ?（不在迁移表内）；"
            f"当前状态只允许 {list(allowed) if allowed else '无（终态）'}",
            "CONFIRM_TRANSITION_ILLEGAL",
        )
    return target


def resolve_intent_transition(current_status: str, action: str) -> str:
    """查**上报意向**迁移表，返回目标状态。

    非法迁移同样抛 :class:`StateMachineError`（``CONFIRM_TRANSITION_ILLEGAL``）：
    已上报的意向不能再被当成「待重投」重试。
    """

    state = str(current_status or "").strip()
    if state not in INTENT_STATUSES:
        raise StateMachineError(
            f"上报意向状态非法：{current_status!r} 不在 {list(INTENT_STATUSES)} 内",
            "CONFIRM_STATE_INVALID",
        )
    act = str(action or "").strip()
    if act not in INTENT_ACTIONS:
        raise StateMachineError(
            f"上报意向动作非法：{action!r} 不在 {list(INTENT_ACTIONS)} 内",
            "CONFIRM_ACTION_UNKNOWN",
        )
    target = INTENT_TRANSITIONS.get((state, act))
    if target is None:
        raise StateMachineError(
            f"非法的上报意向迁移：{state} --{act}--> ?（不在迁移表内）",
            "CONFIRM_TRANSITION_ILLEGAL",
        )
    return target


# ---------------------------------------------------------------------------
# 迁移条目（只增不改）
# ---------------------------------------------------------------------------

#: 确认账的列（顺序固定，CSV / JSONL 通用）。
TRANSITION_LEDGER_COLUMNS: tuple[str, ...] = (
    "seq",
    "case_key",
    "subject",
    "from_state",
    "to_state",
    "action",
    "operator",
    "created_at",
    "reason",
    "missing_elements",
    "supplemented_elements",
    "receipt",
    "detail",
    "verdict",
    "basis_ref",
    "rule_version",
)


def now_stamp(moment: dt.datetime | None = None) -> str:
    """确认账用的写入时刻（``YYYY-MM-DD HH:MM:SS``）。"""

    return (moment or dt.datetime.now()).strftime("%Y-%m-%d %H:%M:%S")


@dataclass(frozen=True)
class TransitionEntry:
    """确认账里的一行（**不可变**：写进去就不改）。

    必备字段：

    * ``case_key`` —— 脱敏病例主键（HMAC 派生 + 住院次数）；
    * ``subject`` —— 记账主体（候选行 / 上报意向）；
    * ``from_state`` / ``to_state`` —— 迁移的两端（意向首次登记时 ``from_state`` 为空串）；
    * ``action`` —— 触发的动作；
    * ``operator`` —— **操作人**（唯一推进者是院感医师，系统不自动推进）；
    * ``created_at`` —— 操作时刻；
    * ``reason`` —— 理由（驳回 / 退回 / 撤回必填）；
    * ``missing_elements`` —— 退回时「需补哪些要素」；
    * ``supplemented_elements`` —— 补录后「补齐了哪些要素」；
    * ``receipt`` —— 上报成功后的**回执号**（``reported`` 的凭）；
    * ``detail`` —— 错误摘要 / 出站说明；
    * ``verdict`` / ``basis_ref`` / ``rule_version`` —— 迁移当时的结论与口径，
      便于事后回答「这条候选是在哪一版口径、判成什么的时候被确认的」。
    """

    case_key: str
    subject: str
    from_state: str
    to_state: str
    action: str
    operator: str
    created_at: str
    reason: str = ""
    missing_elements: tuple[str, ...] = ()
    supplemented_elements: tuple[str, ...] = ()
    receipt: str = ""
    detail: str = ""
    verdict: str = ""
    basis_ref: str = ""
    rule_version: str = ""
    seq: int = 0

    def as_row(self) -> dict[str, str]:
        """展开成可落盘的标量行（列序 = :data:`TRANSITION_LEDGER_COLUMNS`）。"""

        return {
            "seq": str(self.seq),
            "case_key": self.case_key,
            "subject": self.subject,
            "from_state": self.from_state,
            "to_state": self.to_state,
            "action": self.action,
            "operator": self.operator,
            "created_at": self.created_at,
            "reason": self.reason,
            "missing_elements": ";".join(self.missing_elements),
            "supplemented_elements": ";".join(self.supplemented_elements),
            "receipt": self.receipt,
            "detail": self.detail,
            "verdict": self.verdict,
            "basis_ref": self.basis_ref,
            "rule_version": self.rule_version,
        }

    def to_json(self) -> dict[str, Any]:
        """落 JSONL 用（列表字段保持数组形态，不拼串）。"""

        return {
            "seq": self.seq,
            "case_key": self.case_key,
            "subject": self.subject,
            "from_state": self.from_state,
            "to_state": self.to_state,
            "action": self.action,
            "operator": self.operator,
            "created_at": self.created_at,
            "reason": self.reason,
            "missing_elements": list(self.missing_elements),
            "supplemented_elements": list(self.supplemented_elements),
            "receipt": self.receipt,
            "detail": self.detail,
            "verdict": self.verdict,
            "basis_ref": self.basis_ref,
            "rule_version": self.rule_version,
        }

    @classmethod
    def from_json(cls, payload: dict[str, Any]) -> "TransitionEntry":
        """从 JSONL 的一行读回（字段缺失即报读失败，不填默认值蒙混过去）。"""

        try:
            return cls(
                seq=int(payload.get("seq", 0)),
                case_key=str(payload["case_key"]),
                subject=str(payload["subject"]),
                from_state=str(payload.get("from_state", "")),
                to_state=str(payload["to_state"]),
                action=str(payload["action"]),
                operator=str(payload["operator"]),
                created_at=str(payload.get("created_at", "")),
                reason=str(payload.get("reason", "")),
                missing_elements=tuple(str(x) for x in payload.get("missing_elements", ())),
                supplemented_elements=tuple(
                    str(x) for x in payload.get("supplemented_elements", ())
                ),
                receipt=str(payload.get("receipt", "")),
                detail=str(payload.get("detail", "")),
                verdict=str(payload.get("verdict", "")),
                basis_ref=str(payload.get("basis_ref", "")),
                rule_version=str(payload.get("rule_version", "")),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise StateMachineError(
                f"确认账行格式非法：{exc}", "CONFIRM_LEDGER_READ_FAILED"
            ) from exc


@dataclass
class TransitionLedger:
    """确认账：**只增不改**的迁移留痕台账。

    * 写入 :meth:`append` —— **永远追加**，既有行一个字节都不改；
    * 取数 :meth:`transitions_for` / :meth:`latest_for` / :meth:`actions_for`；
    * 落盘 :meth:`append_jsonl`（追加写）/ :meth:`load_jsonl`（读回）。

    ``entries`` 里的 :class:`TransitionEntry` 是 **frozen dataclass**，改不动 ——
    「只增不改」不靠约定，靠类型。
    """

    entries: list[TransitionEntry] = field(default_factory=list)
    #: 账内序号计数器（单调递增，查询排序的稳定依据）。
    _seq: int = 0

    # -- 写入 ---------------------------------------------------------------

    def append(
        self,
        *,
        case_key: str,
        subject: str,
        from_state: str,
        to_state: str,
        action: str,
        operator: str,
        reason: str = "",
        missing_elements: Sequence[str] = (),
        supplemented_elements: Sequence[str] = (),
        receipt: str = "",
        detail: str = "",
        verdict: str = "",
        basis_ref: str = "",
        rule_version: str = "",
        created_at: str = "",
    ) -> TransitionEntry:
        """追加一条迁移记录（**不覆盖任何既有行**）。

        校验逐条对应「不落半条迁移」：

        1. ``case_key`` 必须是脱敏形态（HMAC 派生 + 住院次数）；
        2. ``operator`` 非空 —— 没有操作人的迁移等于没人推进，责任落不了地；
        3. ``to_state`` 必须在七态词表内；
        4. ``subject`` 只能是候选行或上报意向。
        """

        assert_desensitized_case_key(case_key)

        if not str(operator or "").strip():
            raise StateMachineError(
                "缺少操作人：确认门只认院感医师的显式动作，系统不自动推进",
                "CONFIRM_OPERATOR_REQUIRED",
            )
        target = str(to_state or "").strip()
        if target not in LIFECYCLE_STATUSES:
            raise StateMachineError(
                f"目标状态非法：{to_state!r} 不在七态词表 {list(LIFECYCLE_STATUSES)} 内",
                "CONFIRM_STATE_INVALID",
            )
        subject_key = str(subject or "").strip()
        if subject_key not in (SUBJECT_CANDIDATE, SUBJECT_INTENT):
            raise StateMachineError(
                f"记账主体非法：{subject!r}（只能是 {SUBJECT_CANDIDATE} / {SUBJECT_INTENT}）",
                "CONFIRM_STATE_INVALID",
            )

        self._seq += 1
        entry = TransitionEntry(
            case_key=str(case_key).strip(),
            subject=subject_key,
            from_state=str(from_state or "").strip(),
            to_state=target,
            action=str(action or "").strip(),
            operator=str(operator).strip(),
            created_at=created_at or now_stamp(),
            reason=str(reason or "").strip(),
            missing_elements=tuple(str(x).strip() for x in missing_elements if str(x).strip()),
            supplemented_elements=tuple(
                str(x).strip() for x in supplemented_elements if str(x).strip()
            ),
            receipt=str(receipt or "").strip(),
            detail=str(detail or "").strip(),
            verdict=str(verdict or "").strip(),
            basis_ref=str(basis_ref or "").strip(),
            rule_version=str(rule_version or "").strip(),
            seq=self._seq,
        )
        self.entries.append(entry)
        return entry

    def append_entry(self, entry: TransitionEntry) -> TransitionEntry:
        """把一条已构造好的 :class:`TransitionEntry` 追加进来（读回 / 补录用）。"""

        return self.append(
            case_key=entry.case_key,
            subject=entry.subject,
            from_state=entry.from_state,
            to_state=entry.to_state,
            action=entry.action,
            operator=entry.operator,
            reason=entry.reason,
            missing_elements=entry.missing_elements,
            supplemented_elements=entry.supplemented_elements,
            receipt=entry.receipt,
            detail=entry.detail,
            verdict=entry.verdict,
            basis_ref=entry.basis_ref,
            rule_version=entry.rule_version,
            created_at=entry.created_at,
        )

    def extend(self, entries: Iterable[TransitionEntry]) -> None:
        """批量追加。"""

        for entry in entries:
            self.append_entry(entry)

    # -- 查询 ---------------------------------------------------------------

    def transitions_for(self, case_key: str) -> tuple[TransitionEntry, ...]:
        """按 ``case_key`` 取**全迁移序列**（按写入顺序）。"""

        key = str(case_key).strip()
        return tuple(entry for entry in self.entries if entry.case_key == key)

    def latest_for(
        self, case_key: str, subject: str = SUBJECT_CANDIDATE
    ) -> TransitionEntry | None:
        """取某主体**最后一次**迁移（没有则 ``None``）。"""

        candidates = [
            entry
            for entry in self.transitions_for(case_key)
            if entry.subject == str(subject)
        ]
        if not candidates:
            return None
        return max(candidates, key=lambda entry: entry.seq)

    def actions_for(self, case_key: str, action: str) -> tuple[TransitionEntry, ...]:
        """按 ``case_key`` + 动作取迁移序列（如「这条候选被退回过几次」）。"""

        return tuple(
            entry
            for entry in self.transitions_for(case_key)
            if entry.action == str(action)
        )

    # -- 落盘 ---------------------------------------------------------------

    def append_jsonl(self, path: str | Path) -> int:
        """把账追加落盘（JSONL，**追加写**：既有行不重写）。

        返回本次写入的行数。
        """

        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        persisted = self._persisted_seq(target)
        written = 0
        with target.open("a", encoding="utf-8") as handle:
            for entry in self.entries:
                if entry.seq <= persisted:
                    continue
                handle.write(json.dumps(entry.to_json(), ensure_ascii=False) + "\n")
                written += 1
        return written

    def _persisted_seq(self, path: Path) -> int:
        """文件里已落盘的最大 ``seq``（用于追加写时跳过旧行）。"""

        if not path.exists():
            return 0
        largest = 0
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                largest = max(largest, int(json.loads(line).get("seq", 0)))
            except (ValueError, TypeError, json.JSONDecodeError):
                continue
        return largest

    @classmethod
    def load_jsonl(cls, path: str | Path) -> "TransitionLedger":
        """读回确认账（逐行校验；行格式非法 → ``CONFIRM_LEDGER_READ_FAILED``）。"""

        source = Path(path)
        if not source.exists():
            raise StateMachineError(
                f"确认账不存在：{source}", "CONFIRM_LEDGER_READ_FAILED"
            )
        ledger = cls()
        try:
            raw_lines = source.read_text(encoding="utf-8").splitlines()
        except UnicodeDecodeError as exc:
            raise StateMachineError(
                f"确认账编码异常（{exc}）：{source}", "CONFIRM_LEDGER_READ_FAILED"
            ) from exc
        for raw in raw_lines:
            line = raw.strip()
            if not line:
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError as exc:
                raise StateMachineError(
                    f"确认账行不是合法 JSON：{exc}", "CONFIRM_LEDGER_READ_FAILED"
                ) from exc
            if not isinstance(payload, dict):
                raise StateMachineError(
                    "确认账行不是 JSON 对象", "CONFIRM_LEDGER_READ_FAILED"
                )
            entry = TransitionEntry.from_json(payload)
            ledger.entries.append(entry)
            ledger._seq = max(ledger._seq, entry.seq)
        return ledger
