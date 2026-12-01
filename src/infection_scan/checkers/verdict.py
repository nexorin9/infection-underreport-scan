"""要素结论四值语义层（五要素共用）与结论生成契约。

**为什么单独一层**：五个要素检查器（诊断 / 培养 / 手术 / 抗菌药物 / 体温）各判各的
要素，但**结论只有四种**，且「什么算齐备 / 什么算缺失 / 什么算冲突 / 什么算判不出」
必须是同一套口径。口径不统一的后果很具体：同一个病例，A 检查器把「药敏没回报」
判成缺失、B 检查器把「视图没取到」判成缺失，C 检查器把「值域越界」判成齐备——
院感科看到的是三个互相打架的结论，只能退回人工逐条看。

本层提供三样东西：

* **四值取值域与语义**（:data:`VERDICT_VALUES` / :data:`VERDICT_SEMANTICS`）——
  一份机读真源，界面徽标、评测脚本、文档都从这儿取，避免各处各写一份。
* **判定算子的优先级**（:func:`resolve_verdict`）——冲突 > 缺失 > 不可判 > 齐备。
  「证据不足」永远落 ``undetermined``，**不会**静默落 ``complete``。
* **结论生成契约**（:func:`build_verdict`）——所有结论必须带齐
  ``basis_ref``（依据条款号 + 口径版本）/ ``source_views``（读了哪几张表）/
  ``duration_ms``（本步耗时）三字段；缺任一 → 该结论降级为 ``undetermined``，
  不允许出现「半条结论」。

**「缺哪个要素 / 缺在哪张表 / 依据哪一条款」三元组**由 :class:`EvidenceTriple`
承载，:func:`evidence_triples` 从任意结论里抽出这组三元组——界面的证据卡、
退回补录动作、周报附注都用它，一个字段名也不差。

**与源产品的对应关系**：源产品用 ``final_answer_checks``（``agents.py:613-618``
``_validate_final_answer``）把不合格的最终答案**挡下来并报错**——不合格的结论
绝不静默通过。本轮把「挡下来」细分成四值：可指认的冲突、缺失、齐备各归各位，
指认不出来的一律落到 ``undetermined``（拒判），并把「依据哪一条款 / 读了哪几张
表」一并交出去，让人工复核时不必再回头翻原始报文。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Sequence

if TYPE_CHECKING:  # pragma: no cover - 仅供类型检查
    from ..normalize import CaseRecord

# ---------------------------------------------------------------------------
# 口径版本
# ---------------------------------------------------------------------------

#: 口径版本号真源。进幂等键 ``case_key|period|rule_version``——口径升版后旧幂等键
#: 不得误命中（升版影响分析见 ``checkers/impact.py``）。
#:
#: 本模块是**基座层**：不 import 任何院内模块，因此口径版本号放在这里，
#: ``checkers/registry.py`` 与 ``checkers/rules.py`` 都从这里转发，历史引用
#: （``from infection_scan.checkers.rules import RULE_VERSION``）继续可用。
RULE_VERSION = "v2"

#: 口径版本演进史（语义变更摘要）。升版时旧结论失效，须重跑判定链。
RULE_VERSION_HISTORY: dict[str, str] = {
    "v1": "初版口径：药敏整段为空判 missing；手术视图空集合判 missing；"
    "抗菌药物医嘱列表为空判 complete；体温采样时点缺口判 missing。",
    "v2": "现行口径：药敏整段为空判 undetermined（未回报 ≠ 阴性）；手术要素在"
    "无手术记录时不适用、视图语义未声明时判 undetermined；抗菌药物医嘱列表为空"
    "判 undetermined（未开具与未取到不可区分）；体温采样时点缺口判 undetermined"
    "并报缺口（体温单本身在，缺的是时点）。",
}

# ---------------------------------------------------------------------------
# 结论四值：取值域与语义
# ---------------------------------------------------------------------------

#: 要素齐备：必需要素齐备且取值域合法。
VERDICT_COMPLETE = "complete"
#: 要素缺失：某必需要素在**所有来源中均缺失**（且已确认各来源都取到了）。
VERDICT_MISSING = "missing"
#: 来源冲突：同要素多来源取值不一致（集合差非空），或取值越界。
VERDICT_CONFLICT = "conflict"
#: 不可判定（拒判）：证据不足以判定——来源不可区分、口径未定义、字段语义不明。
VERDICT_UNDETERMINED = "undetermined"

#: 结论取值域。四值穷尽且互斥。
VERDICT_VALUES: tuple[str, ...] = (
    VERDICT_COMPLETE,
    VERDICT_MISSING,
    VERDICT_CONFLICT,
    VERDICT_UNDETERMINED,
)

#: 可判定的结论（能落到「齐备 / 缺失 / 冲突」上的人工动作）。
DECIDABLE_VERDICTS: tuple[str, ...] = (
    VERDICT_COMPLETE,
    VERDICT_MISSING,
    VERDICT_CONFLICT,
)

#: 拒判值：证据不足时唯一允许的落点。
REFUSAL_VERDICT = VERDICT_UNDETERMINED

#: 判定算子的优先级（先到先得）。冲突优先于缺失——同一要素既冲突又缺字段时，
#: 先报冲突：缺字段可以在人工核对时顺手补上，冲突必须先定「以哪张表为准」。
VERDICT_PRIORITY: tuple[str, ...] = (
    VERDICT_CONFLICT,
    VERDICT_MISSING,
    VERDICT_UNDETERMINED,
    VERDICT_COMPLETE,
)

#: 四值语义（机读真源）。界面徽标文案、评测脚本分组统计、文档都从这里取。
VERDICT_SEMANTICS: dict[str, dict[str, str]] = {
    VERDICT_COMPLETE: {
        "label": "要素齐备",
        "definition": "必需要素齐备且取值域合法",
        "operator": "必需要素全部存在 ∧ 取值都在声明的值域内",
        "human_action": "可直接进入上报确认",
    },
    VERDICT_MISSING: {
        "label": "要素缺失",
        "definition": "某必需要素在所有来源中均缺失（各来源均已取到）",
        "operator": "必需要素存在性检查不通过 ∧ 无来源冲突",
        "human_action": "退回责任科室补录该要素",
    },
    VERDICT_CONFLICT: {
        "label": "来源冲突",
        "definition": "同要素多来源取值不一致（集合差非空），或取值越界",
        "operator": "多来源规范化取值集合的差集非空 ∨ 取值不在声明值域内",
        "human_action": "人工核对来源，定以哪张表为准",
    },
    VERDICT_UNDETERMINED: {
        "label": "不可判定",
        "definition": "证据不足以判定（来源不可区分、口径未定义、字段语义不明）",
        "operator": "证据不足且无法指认缺失或冲突（拒判，不猜）",
        "human_action": "挂起交人工处理，不进入上报",
    },
}


# ---------------------------------------------------------------------------
# 结论结构
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Verdict:
    """一条可核对的判定结论。

    三字段强制齐全：``basis_ref``（依据条款号 + 口径版本）、``source_views``
    （读了哪几张表）、``duration_ms``（本步耗时毫秒，只计判定本身）。
    """

    case_key: str
    element: str
    verdict: str
    basis_ref: str
    source_views: tuple[str, ...]
    duration_ms: float
    detail: str = ""
    expected_missing_elements: tuple[str, ...] = ()
    conflict_detail: tuple[str, ...] = ()
    rule_id: str = ""
    rule_version: str = RULE_VERSION

    def as_row(self) -> dict[str, str]:
        """展开成可落盘的标量行（CSV / JSON 通用）。"""

        return {
            "case_key": self.case_key,
            "element": self.element,
            "verdict": self.verdict,
            "basis_ref": self.basis_ref,
            "source_views": ";".join(self.source_views),
            "duration_ms": f"{self.duration_ms:.3f}",
            "detail": self.detail,
            "expected_missing_elements": ";".join(self.expected_missing_elements),
            "conflict_detail": ";".join(self.conflict_detail),
            "rule_id": self.rule_id,
            "rule_version": self.rule_version,
        }


@dataclass(frozen=True)
class EvidenceTriple:
    """「缺哪个要素 / 缺在哪张表 / 依据哪一条款」三元组。

    * ``element`` —— 哪个要素（诊断 / 培养 / 手术 / 抗菌药物 / 体温）
    * ``field`` —— 要素内缺哪个字段（或哪条取值有冲突）
    * ``source_view`` —— 缺在哪张表（多来源时用「;」连接）
    * ``basis_ref`` —— 依据哪一条款（含口径版本）
    * ``kind`` —— ``missing``（缺失）/ ``conflict``（冲突）
    """

    element: str
    field: str
    source_view: str
    basis_ref: str
    kind: str = "missing"

    def as_row(self) -> dict[str, str]:
        return {
            "element": self.element,
            "field": self.field,
            "source_view": self.source_view,
            "basis_ref": self.basis_ref,
            "kind": self.kind,
        }


# ---------------------------------------------------------------------------
# 判定算子
# ---------------------------------------------------------------------------


def resolve_verdict(
    *,
    conflict: bool = False,
    missing: bool = False,
    insufficient: str = "",
    complete: bool = False,
) -> str:
    """四值判定的**唯一**优先级实现。

    优先级：冲突 > 缺失 > 不可判 > 齐备。

    关键性质：**任何「指认不出来」的情形都落 ``undetermined``**。
    即使一个条件都没给（四个参数全是默认的假值），返回的也是
    ``undetermined`` 而不是 ``complete``——证据不足时宁可拒判，不猜。
    """

    if conflict:
        return VERDICT_CONFLICT
    if missing:
        return VERDICT_MISSING
    if insufficient:
        return VERDICT_UNDETERMINED
    if complete:
        return VERDICT_COMPLETE
    return VERDICT_UNDETERMINED


def build_verdict(
    *,
    case_key: str,
    element: str,
    verdict: str,
    basis_ref: str,
    source_views: Sequence[str],
    started: float | None = None,
    duration_ms: float | None = None,
    detail: str = "",
    missing: Sequence[str] = (),
    conflict: Sequence[str] = (),
    rule_id: str = "",
    rule_version: str = RULE_VERSION,
) -> Verdict:
    """结论生成契约：**所有**结论都从这里出，不允许各检查器自己拼。

    兜底规则（逐条都会写进 ``detail``，不静默）：

    1. ``verdict`` 不在四值取值域内 → 抛 ``ValueError``（不是业务结论，是编码错）
    2. ``basis_ref`` 为空 → 降级 ``undetermined``（没有依据条款号的结论没法复核）
    3. ``source_views`` 为空 → 降级 ``undetermined``（说不清读了哪几张表的结论没法复核）
    4. 判 ``complete`` 却带了缺失字段 → 降级 ``missing``
    5. 判 ``complete`` 却带了冲突明细 → 降级 ``conflict``
    6. 判 ``missing`` 却没列缺失字段 → 降级 ``undetermined``（半条结论不算结论）
    """

    if verdict not in VERDICT_VALUES:
        raise ValueError(
            f"结论取值非法：{verdict!r} 不在 {VERDICT_VALUES} 内（要素 {element!r}）"
        )

    notes: list[str] = []
    effective = verdict
    views = tuple(source_views)

    if not str(basis_ref).strip():
        notes.append("缺少依据条款号（basis_ref 为空），结论降级为不可判定")
        effective = VERDICT_UNDETERMINED
    if not views:
        notes.append("缺少来源视图清单（source_views 为空），结论降级为不可判定")
        effective = VERDICT_UNDETERMINED

    if effective == VERDICT_COMPLETE and conflict:
        notes.append("判齐备却带冲突明细，结论降级为来源冲突")
        effective = VERDICT_CONFLICT
    if effective == VERDICT_COMPLETE and missing:
        notes.append("判齐备却带缺失字段，结论降级为要素缺失")
        effective = VERDICT_MISSING
    if effective == VERDICT_MISSING and not missing:
        notes.append("判缺失却未列明缺失字段，结论降级为不可判定")
        effective = VERDICT_UNDETERMINED

    if duration_ms is None:
        elapsed = 0.0 if started is None else (time.perf_counter() - started) * 1000.0
    else:
        elapsed = float(duration_ms)

    full_detail = detail
    if notes:
        full_detail = (detail + "｜" if detail else "") + "；".join(notes)

    return Verdict(
        case_key=case_key,
        element=element,
        verdict=effective,
        basis_ref=basis_ref,
        source_views=views,
        duration_ms=elapsed,
        detail=full_detail,
        expected_missing_elements=tuple(missing),
        conflict_detail=tuple(conflict),
        rule_id=rule_id,
        rule_version=rule_version,
    )


def judge_complete(**kwargs) -> Verdict:
    """判定算子：要素齐备。"""

    return build_verdict(verdict=VERDICT_COMPLETE, **kwargs)


def judge_missing(*, missing: Sequence[str], **kwargs) -> Verdict:
    """判定算子：要素缺失（必须列明缺哪个字段）。"""

    return build_verdict(verdict=VERDICT_MISSING, missing=missing, **kwargs)


def judge_conflict(*, conflict: Sequence[str], **kwargs) -> Verdict:
    """判定算子：来源冲突（必须列明差集内容）。"""

    return build_verdict(verdict=VERDICT_CONFLICT, conflict=conflict, **kwargs)


def judge_undetermined(*, detail: str, **kwargs) -> Verdict:
    """判定算子：不可判定（拒判）。``detail`` 必须写清为什么判不出。"""

    return build_verdict(verdict=VERDICT_UNDETERMINED, detail=detail, **kwargs)


# ---------------------------------------------------------------------------
# 证据三元组
# ---------------------------------------------------------------------------


def evidence_triples(verdict: Verdict) -> tuple[EvidenceTriple, ...]:
    """从一条结论抽出「缺哪个要素 / 缺在哪张表 / 依据哪一条款」三元组。

    缺失字段与冲突明细各出一条；齐备且无冲突的结论不产出三元组
    （没有缺口就没有可指认的证据卡）。
    """

    source_view = ";".join(verdict.source_views)
    triples: list[EvidenceTriple] = []
    for name in verdict.expected_missing_elements:
        triples.append(
            EvidenceTriple(
                element=verdict.element,
                field=name,
                source_view=source_view,
                basis_ref=verdict.basis_ref,
                kind="missing",
            )
        )
    for entry in verdict.conflict_detail:
        triples.append(
            EvidenceTriple(
                element=verdict.element,
                field=entry,
                source_view=source_view,
                basis_ref=verdict.basis_ref,
                kind="conflict",
            )
        )
    return tuple(triples)


def verdict_semantics(verdict: str) -> dict[str, str]:
    """取某个结论值的机读语义（未知取值 → 空字典，不猜）。"""

    return VERDICT_SEMANTICS.get(verdict, {})
