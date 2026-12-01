"""确认门：把候选的临床裁决与「能不能上报」绑在一起。

**这一层是什么**：:mod:`infection_scan.confirm.state_machine` 给的是**迁移表**
（哪些状态之间能走），这一层给的是**候选行本身 + 一次具体裁决**：

* :class:`CandidateRecord` —— 一条候选的当前状态（草稿 / 已确认 / 已上报 /
  驳回 / 退回补录 / 撤回）与它身上的责任痕迹（谁确认的、谁上报的、什么回执号、
  撤回理由）；
* :class:`CandidateStore` —— 候选行的存放处。**只增不删**：撤回是把状态改成
  ``withdrawn``，**不是把行删掉** —— 院感科要能回答「这条候选当初为什么被撤」；
* :class:`ConfirmGate` —— 唯一能推进状态的入口。**系统不自动推进**：每一个
  方法都要显式给出操作人；没有操作人的动作直接被拒。

**确认门最重要的一条纪律**：**未经医师确认的候选不得触发上报**。
:meth:`ConfirmGate.submit` 是本产品**唯一**的外发入口 —— 候选不在
``confirmed`` 状态时，它**在调用出站客户端之前**就抛错（``CONFIRM_GATE_NOT_CONFIRMED``），
出站请求数保持 **0**。这条纪律由 ``tests/test_confirm_gate.py`` 用调用计数钉死。

**`pending` 落点**：写回失败时，**候选仍然是 ``confirmed``**（已确认未上报），
转 ``pending`` 的是**上报意向**。理由见 :mod:`infection_scan.confirm.state_machine`
的模块文档：候选若写成 ``pending`` 就会掉出漏报率的分母，等于把一次上报失败
从账上抹掉了。

**上报意向与 SQLite 的对应**：本模块的 :class:`ReportIntent` 对应
``chain/persist.py`` 里已有的 ``chain_report_intent`` 表（``status='pending'``
+ ``receipt`` + ``detail``）；任务 id 39 落 SQLite 存储层时按同一组字段落盘，
不在两处各造一张表。
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Callable, Sequence

from ..checkers.verdict import VERDICT_VALUES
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
    CANDIDATE_STATUSES,
    STATUS_CONFIRMED,
    STATUS_DRAFT,
    STATUS_PENDING,
    STATUS_REPORTED,
    SUBJECT_CANDIDATE,
    SUBJECT_INTENT,
    StateMachineError,
    TransitionEntry,
    TransitionLedger,
    legal_actions as _legal_actions,
    now_stamp,
    resolve_intent_transition,
    resolve_transition,
)

__all__ = [
    "CandidateRecord",
    "CandidateStore",
    "ConfirmGate",
    "ConfirmGateError",
    "ReportIntent",
    "Reporter",
]


class ConfirmGateError(StateMachineError):
    """确认门业务错误（带稳定错误码 ``code``）。"""


#: 出站客户端的调用形态：接收候选记录，返回**回执号**。
#:
#: 本轮（任务 id 13）只定义**调用形态**与**调用纪律**：真正的出站 HTTP 客户端
#: 由任务 id 14 落地（字段契约 + 幂等键 + Bearer）。此处不实现网络调用。
Reporter = Callable[["CandidateRecord"], str]


@dataclass(frozen=True)
class CandidateRecord:
    """一条漏报候选的当前状态与责任痕迹（**不可变**：靠 :func:`replace` 换新）。

    字段：

    * ``case_key`` —— 脱敏病例主键（HMAC 派生 + 住院次数）；
    * ``period`` / ``rule_version`` —— 监测月份 / 口径版本（幂等键的三段）；
    * ``idempotency_key`` —— ``case_key|period|rule_version``；
    * ``verdict`` / ``basis_ref`` —— 判定链给出的结论与依据条款号；
    * ``missing_elements`` —— 缺哪些要素（退回补录时就是「需补哪些要素」的底稿）；
    * ``status`` —— **候选行**的状态（七态里除 ``pending`` 外的六态）；
    * ``confirmed_by`` / ``confirmed_at`` —— 谁在什么时候确认的；
    * ``reported_by`` / ``reported_at`` / ``receipt`` —— 谁在什么时候上报的、
      拿的哪个回执号；
    * ``rejected_reason`` / ``withdrawn_reason`` / ``returned_elements`` ——
      驳回 / 撤回 / 退回补录的理由与要素清单；
    * ``payload`` —— 候选原始载荷（JSON 文本），界面展开证据卡用。
    """

    case_key: str
    period: str = ""
    rule_version: str = ""
    idempotency_key: str = ""
    verdict: str = ""
    basis_ref: str = ""
    missing_elements: tuple[str, ...] = ()
    status: str = STATUS_DRAFT
    confirmed_by: str = ""
    confirmed_at: str = ""
    reported_by: str = ""
    reported_at: str = ""
    receipt: str = ""
    rejected_reason: str = ""
    withdrawn_reason: str = ""
    returned_elements: tuple[str, ...] = ()
    payload: str = ""
    updated_at: str = ""

    def __post_init__(self) -> None:
        if self.status not in CANDIDATE_STATUSES:
            raise ConfirmGateError(
                f"候选状态非法：{self.status!r} 不在候选状态取值域 "
                f"{list(CANDIDATE_STATUSES)} 内（`pending` 是上报意向的状态，不落在候选行上）",
                "CONFIRM_STATE_INVALID",
            )
        if self.verdict and self.verdict not in VERDICT_VALUES:
            raise ConfirmGateError(
                f"结论值非法：{self.verdict!r} 不在四值取值域 {list(VERDICT_VALUES)} 内",
                "CONFIRM_STATE_INVALID",
            )

    @property
    def is_confirmed(self) -> bool:
        """候选是否是「院内事实」（已确认 / 已上报）—— 漏报率只认这一类。"""

        return self.status in (STATUS_CONFIRMED, STATUS_REPORTED)

    @property
    def is_reported(self) -> bool:
        """候选是否已上报（以回执号为凭）。"""

        return self.status == STATUS_REPORTED

    def as_row(self) -> dict[str, str]:
        """展开成可落盘的标量行（CSV / JSON 通用）。"""

        return {
            "case_key": self.case_key,
            "period": self.period,
            "rule_version": self.rule_version,
            "idempotency_key": self.idempotency_key,
            "verdict": self.verdict,
            "basis_ref": self.basis_ref,
            "missing_elements": ";".join(self.missing_elements),
            "status": self.status,
            "confirmed_by": self.confirmed_by,
            "confirmed_at": self.confirmed_at,
            "reported_by": self.reported_by,
            "reported_at": self.reported_at,
            "receipt": self.receipt,
            "rejected_reason": self.rejected_reason,
            "withdrawn_reason": self.withdrawn_reason,
            "returned_elements": ";".join(self.returned_elements),
            "updated_at": self.updated_at,
        }

    def to_json(self) -> dict[str, Any]:
        """落 JSONL / API 用。"""

        return {
            "case_key": self.case_key,
            "period": self.period,
            "rule_version": self.rule_version,
            "idempotency_key": self.idempotency_key,
            "verdict": self.verdict,
            "basis_ref": self.basis_ref,
            "missing_elements": list(self.missing_elements),
            "status": self.status,
            "confirmed_by": self.confirmed_by,
            "confirmed_at": self.confirmed_at,
            "reported_by": self.reported_by,
            "reported_at": self.reported_at,
            "receipt": self.receipt,
            "rejected_reason": self.rejected_reason,
            "withdrawn_reason": self.withdrawn_reason,
            "returned_elements": list(self.returned_elements),
            "payload": self.payload,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class ReportIntent:
    """上报意向：确认之后、真正写回之前的那一段。

    * ``status`` —— ``pending``（待重投）/ ``reported``（已上报）/ ``withdrawn``（已撤回）；
    * ``receipt`` —— 写回成功后的回执号（``reported`` 的凭）；
    * ``detail`` —— 写回失败的错误摘要；
    * ``attempts`` —— 写回尝试次数（退避重试由任务 id 41 落地）。

    **意向不是「已上报」**：登记意向只是把「医师确认了这条」记下来，
    **不外发**。真正的 ``POST`` 由 :meth:`ConfirmGate.submit` 在确认之后发起。
    """

    case_key: str
    idempotency_key: str = ""
    status: str = STATUS_PENDING
    receipt: str = ""
    detail: str = ""
    attempts: int = 0
    updated_at: str = ""

    def as_row(self) -> dict[str, str]:
        """展开成可落盘的标量行。"""

        return {
            "case_key": self.case_key,
            "idempotency_key": self.idempotency_key,
            "status": self.status,
            "receipt": self.receipt,
            "detail": self.detail,
            "attempts": str(self.attempts),
            "updated_at": self.updated_at,
        }


@dataclass
class CandidateStore:
    """候选行的存放处：**只增不删**。

    * :meth:`put` —— 登记一条新候选（同一 ``case_key`` 已存在 → 报错，
      **不静默覆盖**既有行）；
    * :meth:`replace` —— 状态推进后替换既有行（推进必然发生，所以这里是覆盖）；
    * :meth:`get` / :meth:`all` / :meth:`by_status` —— 取数。

    **撤回不删行**：撤回走的是 :meth:`replace`（状态改成 ``withdrawn`` + 留理由），
    原候选行仍在库里 —— 院感科要能回答「这条候选当初为什么被撤」。
    """

    records: dict[str, CandidateRecord] = field(default_factory=dict)
    intents: dict[str, ReportIntent] = field(default_factory=dict)

    # -- 候选行 -------------------------------------------------------------

    def put(self, record: CandidateRecord) -> CandidateRecord:
        """登记一条新候选（``case_key`` 已存在 → ``CONFIRM_RECORD_EXISTS``）。"""

        key = str(record.case_key).strip()
        if key in self.records:
            raise ConfirmGateError(
                f"候选已存在：{key}；不覆盖既有记录", "CONFIRM_RECORD_EXISTS"
            )
        self.records[key] = record
        return record

    def replace(self, record: CandidateRecord) -> CandidateRecord:
        """替换既有候选行（状态推进时用；行不存在 → ``CONFIRM_RECORD_MISSING``）。"""

        key = str(record.case_key).strip()
        if key not in self.records:
            raise ConfirmGateError(
                f"台账里没有这条候选：{key}", "CONFIRM_RECORD_MISSING"
            )
        self.records[key] = record
        return record

    def get(self, case_key: str) -> CandidateRecord | None:
        """按 ``case_key`` 取候选行（没有则 ``None``）。"""

        return self.records.get(str(case_key).strip())

    def all(self) -> tuple[CandidateRecord, ...]:
        """全部候选行（按登记顺序）。"""

        return tuple(self.records.values())

    def by_status(self, status: str) -> tuple[CandidateRecord, ...]:
        """按状态取候选行（界面上的「待确认 / 已确认 / 已上报」分栏用）。"""

        target = str(status).strip()
        return tuple(record for record in self.records.values() if record.status == target)

    # -- 上报意向 -----------------------------------------------------------

    def intent_for(self, case_key: str) -> ReportIntent | None:
        """按 ``case_key`` 取上报意向（没有则 ``None``）。"""

        return self.intents.get(str(case_key).strip())

    def put_intent(self, intent: ReportIntent) -> ReportIntent:
        """登记 / 替换上报意向。"""

        self.intents[str(intent.case_key).strip()] = intent
        return intent

    def __len__(self) -> int:
        return len(self.records)


class ConfirmGate:
    """人工确认门：候选状态的**唯一**推进入口。

    **系统不自动推进**：每个动作都要显式给出操作人；``submit`` 只是把「医师
    已经确认过」这件事变成一次写回，不自己确认。

    用法::

        gate = ConfirmGate(store, ledger)
        gate.register(CandidateRecord(case_key=..., verdict="complete"))
        gate.confirm(case_key, operator="院感医师-甲")
        receipt = gate.submit(case_key, reporter)     # 唯一的外发入口
    """

    def __init__(self, store: CandidateStore, ledger: TransitionLedger) -> None:
        self.store = store
        self.ledger = ledger

    # -- 取数 ---------------------------------------------------------------

    def status(self, case_key: str) -> str:
        """取候选当前状态（行不存在 → ``CONFIRM_RECORD_MISSING``）。"""

        return self._require(case_key).status

    def history(self, case_key: str) -> tuple[TransitionEntry, ...]:
        """取这条候选的**全迁移序列**（只增不改，可回看）。"""

        return self.ledger.transitions_for(case_key)

    def legal_actions(self, case_key: str) -> tuple[str, ...]:
        """当前状态下界面可点的动作（按钮可用性判断）。"""

        return _legal_actions(self.status(case_key))

    # -- 动作 ---------------------------------------------------------------

    def register(self, record: CandidateRecord) -> CandidateRecord:
        """登记一条新候选（进入 ``draft``）。

        登记本身**不算一次状态迁移**（候选从诞生就是草稿），所以不写迁移账；
        账上第一条记录是医师对它的第一次裁决。
        """

        if record.status != STATUS_DRAFT:
            raise ConfirmGateError(
                f"新登记的候选只能是草稿状态，收到 {record.status!r}",
                "CONFIRM_TRANSITION_ILLEGAL",
            )
        return self.store.put(record)

    def confirm(
        self,
        case_key: str,
        operator: str,
        *,
        note: str = "",
        verdict: str = "",
        basis_ref: str = "",
    ) -> CandidateRecord:
        """医师确认：草稿 → **院内事实**（``confirmed``）。

        这是整个产品里唯一能把「系统判定」变成「院内事实」的动作，
        所以操作人必须写清 —— 责任落在具体的人身上。
        """

        record = self._require(case_key)
        target = resolve_transition(record.status, ACTION_CONFIRM)
        stamp = now_stamp()
        self.ledger.append(
            case_key=record.case_key,
            subject=SUBJECT_CANDIDATE,
            from_state=record.status,
            to_state=target,
            action=ACTION_CONFIRM,
            operator=operator,
            reason=note,
            verdict=verdict or record.verdict,
            basis_ref=basis_ref or record.basis_ref,
            rule_version=record.rule_version,
            created_at=stamp,
        )
        updated = replace(
            record,
            status=target,
            confirmed_by=str(operator).strip(),
            confirmed_at=stamp,
            updated_at=stamp,
        )
        return self.store.replace(updated)

    def reject(self, case_key: str, operator: str, reason: str) -> CandidateRecord:
        """医师驳回：不是感染病例（草稿 → ``rejected``，终态）。

        **必须写理由**：驳回是「这条不是感染病例」的断言，没有理由就没人能复核。
        """

        record = self._require(case_key)
        reason_text = str(reason or "").strip()
        if not reason_text:
            raise ConfirmGateError(
                "驳回必须写明理由", "CONFIRM_REASON_REQUIRED"
            )
        target = resolve_transition(record.status, ACTION_REJECT)
        stamp = now_stamp()
        self.ledger.append(
            case_key=record.case_key,
            subject=SUBJECT_CANDIDATE,
            from_state=record.status,
            to_state=target,
            action=ACTION_REJECT,
            operator=operator,
            reason=reason_text,
            verdict=record.verdict,
            basis_ref=record.basis_ref,
            rule_version=record.rule_version,
            created_at=stamp,
        )
        updated = replace(
            record,
            status=target,
            rejected_reason=reason_text,
            updated_at=stamp,
        )
        return self.store.replace(updated)

    def return_for_completion(
        self,
        case_key: str,
        operator: str,
        missing_elements: Sequence[str],
        reason: str,
    ) -> CandidateRecord:
        """退回补录：草稿 → ``returned``。

        **必须带「需补哪些要素」**：责任科室医师要照着这张单子去补，
        没写清楚要补什么，退回就等于把活儿踢回去。
        """

        record = self._require(case_key)
        elements = tuple(str(x).strip() for x in missing_elements if str(x).strip())
        if not elements:
            raise ConfirmGateError(
                "退回补录必须写明「需补哪些要素」", "CONFIRM_MISSING_ELEMENTS_REQUIRED"
            )
        reason_text = str(reason or "").strip()
        if not reason_text:
            raise ConfirmGateError(
                "退回补录必须写明退回理由", "CONFIRM_REASON_REQUIRED"
            )
        target = resolve_transition(record.status, ACTION_RETURN)
        stamp = now_stamp()
        self.ledger.append(
            case_key=record.case_key,
            subject=SUBJECT_CANDIDATE,
            from_state=record.status,
            to_state=target,
            action=ACTION_RETURN,
            operator=operator,
            reason=reason_text,
            missing_elements=elements,
            verdict=record.verdict,
            basis_ref=record.basis_ref,
            rule_version=record.rule_version,
            created_at=stamp,
        )
        updated = replace(
            record,
            status=target,
            returned_elements=elements,
            updated_at=stamp,
        )
        return self.store.replace(updated)

    def reopen(
        self,
        case_key: str,
        operator: str,
        supplemented_elements: Sequence[str],
        *,
        note: str = "",
    ) -> CandidateRecord:
        """补录完成后重新进入判定链：``returned`` → **草稿**（``draft``）。

        **必须列明补齐了哪些要素**，且要**覆盖**退回时要求的全部要素 ——
        没补齐就不放行（``CONFIRM_RETURN_ELEMENTS_UNRESOLVED``），否则「退回补录」
        变成一句空话。

        回到 ``draft`` 之后，候选要**重新走一遍判定链**才能再次被确认 ——
        本方法只放它回到待判定状态，不代替判定链干活。
        """

        record = self._require(case_key)
        # 先过迁移表（状态不对就是不对），再查退回底稿
        target = resolve_transition(record.status, ACTION_REOPEN)
        returns = self.ledger.actions_for(case_key, ACTION_RETURN)
        if not returns:
            raise ConfirmGateError(
                "这条候选没有待补录的退回记录，不能重新判定",
                "CONFIRM_NO_PENDING_RETURN",
            )
        required = tuple(returns[-1].missing_elements)
        supplied = tuple(
            str(x).strip() for x in supplemented_elements if str(x).strip()
        )
        if not supplied:
            raise ConfirmGateError(
                "重新判定必须写明「补齐了哪些要素」", "CONFIRM_SUPPLEMENTED_ELEMENTS_REQUIRED"
            )
        unresolved = [item for item in required if item not in supplied]
        if unresolved:
            raise ConfirmGateError(
                f"退回要求的要素尚未补齐：{unresolved}；补齐后再重新判定",
                "CONFIRM_RETURN_ELEMENTS_UNRESOLVED",
            )
        stamp = now_stamp()
        self.ledger.append(
            case_key=record.case_key,
            subject=SUBJECT_CANDIDATE,
            from_state=record.status,
            to_state=target,
            action=ACTION_REOPEN,
            operator=operator,
            reason=note,
            missing_elements=required,
            supplemented_elements=supplied,
            verdict=record.verdict,
            basis_ref=record.basis_ref,
            rule_version=record.rule_version,
            created_at=stamp,
        )
        updated = replace(
            record,
            status=target,
            returned_elements=(),
            updated_at=stamp,
        )
        return self.store.replace(updated)

    def withdraw(self, case_key: str, operator: str, reason: str) -> CandidateRecord:
        """撤回：**保留原记录**，只把状态改成 ``withdrawn`` 并留撤回理由。

        已上报的候选也能撤回（``reported`` → ``withdrawn``），但本产品**不自动**
        向院感监测系统发撤销请求 —— 那是外部动作，由院感科按院内流程走；
        这里只把「我们撤了、为什么撤、谁撤的」记清楚。
        """

        record = self._require(case_key)
        reason_text = str(reason or "").strip()
        if not reason_text:
            raise ConfirmGateError(
                "撤回必须写明理由", "CONFIRM_REASON_REQUIRED"
            )
        target = resolve_transition(record.status, ACTION_WITHDRAW)
        stamp = now_stamp()
        self.ledger.append(
            case_key=record.case_key,
            subject=SUBJECT_CANDIDATE,
            from_state=record.status,
            to_state=target,
            action=ACTION_WITHDRAW,
            operator=operator,
            reason=reason_text,
            verdict=record.verdict,
            basis_ref=record.basis_ref,
            rule_version=record.rule_version,
            created_at=stamp,
        )
        updated = replace(
            record,
            status=target,
            withdrawn_reason=reason_text,
            updated_at=stamp,
        )
        return self.store.replace(updated)

    def mark_reported(
        self, case_key: str, operator: str, receipt: str
    ) -> CandidateRecord:
        """登记上报成功（**以回执号为凭**）：``confirmed`` → ``reported``。

        没有回执号就不算已上报 —— 「我们以为发出去了」不是回执。
        """

        record = self._require(case_key)
        receipt_text = str(receipt or "").strip()
        if not receipt_text:
            raise ConfirmGateError(
                "已上报必须有回执号为凭", "CONFIRM_RECEIPT_REQUIRED"
            )
        target = resolve_transition(record.status, ACTION_REPORT)
        stamp = now_stamp()
        self.ledger.append(
            case_key=record.case_key,
            subject=SUBJECT_CANDIDATE,
            from_state=record.status,
            to_state=target,
            action=ACTION_REPORT,
            operator=operator,
            receipt=receipt_text,
            verdict=record.verdict,
            basis_ref=record.basis_ref,
            rule_version=record.rule_version,
            created_at=stamp,
        )
        updated = replace(
            record,
            status=target,
            reported_by=str(operator).strip(),
            reported_at=stamp,
            receipt=receipt_text,
            updated_at=stamp,
        )
        return self.store.replace(updated)

    def mark_report_failed(
        self, case_key: str, operator: str, detail: str
    ) -> ReportIntent:
        """写回失败：上报意向转 ``pending``（待重投），**候选仍是 ``confirmed``**。"""

        record = self._require(case_key)
        detail_text = str(detail or "").strip()
        if not detail_text:
            raise ConfirmGateError(
                "写回失败必须留错误摘要", "CONFIRM_DETAIL_REQUIRED"
            )
        intent = self.store.intent_for(case_key)
        if intent is None:
            intent = ReportIntent(
                case_key=record.case_key,
                idempotency_key=record.idempotency_key,
                status=STATUS_PENDING,
            )
        target = resolve_intent_transition(intent.status, ACTION_REPORT_FAILED)
        stamp = now_stamp()
        self.ledger.append(
            case_key=record.case_key,
            subject=SUBJECT_INTENT,
            from_state=intent.status,
            to_state=target,
            action=ACTION_REPORT_FAILED,
            operator=operator,
            detail=detail_text,
            rule_version=record.rule_version,
            created_at=stamp,
        )
        updated_intent = replace(
            intent,
            status=target,
            detail=detail_text,
            attempts=intent.attempts + 1,
            updated_at=stamp,
        )
        self.store.put_intent(updated_intent)
        return updated_intent

    def cancel_report(self, case_key: str, operator: str, reason: str) -> ReportIntent:
        """撤回上报意向（``pending`` → ``withdrawn``）。

        候选本身**不动** —— 它仍然是「已确认未上报」，正是漏报率分子要抓的那一类。
        """

        record = self._require(case_key)
        intent = self.store.intent_for(case_key)
        if intent is None:
            raise ConfirmGateError(
                f"这条候选没有上报意向：{case_key}", "CONFIRM_RECORD_MISSING"
            )
        reason_text = str(reason or "").strip()
        if not reason_text:
            raise ConfirmGateError(
                "撤回上报意向必须写明理由", "CONFIRM_REASON_REQUIRED"
            )
        target = resolve_intent_transition(intent.status, ACTION_CANCEL)
        stamp = now_stamp()
        self.ledger.append(
            case_key=record.case_key,
            subject=SUBJECT_INTENT,
            from_state=intent.status,
            to_state=target,
            action=ACTION_CANCEL,
            operator=operator,
            reason=reason_text,
            rule_version=record.rule_version,
            created_at=stamp,
        )
        updated_intent = replace(intent, status=target, updated_at=stamp)
        self.store.put_intent(updated_intent)
        return updated_intent

    # -- 外发（唯一入口） ---------------------------------------------------

    def submit(self, case_key: str, reporter: Reporter) -> str:
        """把已确认的候选写回院感监测系统，返回**回执号**。

        **这是本产品唯一的外发入口**，也是确认门最要紧的一条纪律：

        * 候选不在 ``confirmed`` 状态 → **在调用出站客户端之前**抛错
          （``CONFIRM_GATE_NOT_CONFIRMED``），出站请求数保持 **0**；
        * 写回成功 → 上报意向转 ``reported``，候选转 ``reported``（记回执号）；
        * 写回失败 → 上报意向转 ``pending``（待重投），**候选仍是 ``confirmed``**，
          异常照抛（``CONFIRM_REPORT_FAILED``），**不静默改数据**。

        ``reporter`` 是出站客户端的调用形态（接收候选记录、返回回执号）；
        真正的 HTTP 客户端由任务 id 14 落地。
        """

        record = self._require(case_key)
        if record.status != STATUS_CONFIRMED:
            raise ConfirmGateError(
                f"候选 {case_key} 当前状态 {record.status}：未经医师确认不得触发上报",
                "CONFIRM_GATE_NOT_CONFIRMED",
            )

        intent = self.store.intent_for(case_key)
        stamp = now_stamp()
        if intent is None:
            intent = ReportIntent(
                case_key=record.case_key,
                idempotency_key=record.idempotency_key,
                status=STATUS_PENDING,
                updated_at=stamp,
            )
            self.store.put_intent(intent)
            self.ledger.append(
                case_key=record.case_key,
                subject=SUBJECT_INTENT,
                from_state="",
                to_state=STATUS_PENDING,
                action=ACTION_REGISTER,
                operator=record.confirmed_by,
                detail="登记上报意向（未外发）",
                rule_version=record.rule_version,
                created_at=stamp,
            )

        try:
            receipt = reporter(record)
        except Exception as exc:  # noqa: BLE001 - 出站异常统一转成稳定错误码
            self.mark_report_failed(
                case_key, record.confirmed_by, f"写回失败：{exc}"
            )
            raise ConfirmGateError(
                f"写回失败（{case_key}）：{exc}；候选仍为已确认未上报，上报意向待重投",
                "CONFIRM_REPORT_FAILED",
            ) from exc

        receipt_text = str(receipt or "").strip()
        if not receipt_text:
            self.mark_report_failed(
                case_key, record.confirmed_by, "写回失败：出站未返回回执号"
            )
            raise ConfirmGateError(
                f"写回未返回回执号（{case_key}），不算已上报",
                "CONFIRM_REPORT_FAILED",
            )

        # 上报成功的迁移只在**候选**侧记一行（动作 = report，带回执号）；
        # 上报意向的状态变化记在意向对象上，不再重复记一行 —— 同一件事记两遍
        # 会让「一共发生过几次状态推进」这个问题对不上。
        intent_target = resolve_intent_transition(intent.status, ACTION_REPORT)
        updated_intent = replace(
            intent,
            status=intent_target,
            receipt=receipt_text,
            attempts=intent.attempts + 1,
            updated_at=now_stamp(),
        )
        self.store.put_intent(updated_intent)
        self.mark_reported(case_key, record.confirmed_by, receipt_text)
        return receipt_text

    # -- 内部 ---------------------------------------------------------------

    def _require(self, case_key: str) -> CandidateRecord:
        """取候选行；没有 → ``CONFIRM_RECORD_MISSING``。"""

        key = str(case_key or "").strip()
        record = self.store.get(key)
        if record is None:
            raise ConfirmGateError(
                f"台账里没有这条候选：{key}", "CONFIRM_RECORD_MISSING"
            )
        return record
