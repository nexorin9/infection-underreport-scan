"""候选级结论汇总（五要素结论 → 一条可核对的候选结论）。

**为什么单独一层**：五个要素检查器（诊断 / 培养 / 手术 / 抗菌药物 / 体温）各判各的
要素，各自带依据条款号、来源视图与耗时；但院感科要的不是五张分开的结论，而是
**「这条病例现在能不能上报」**这一条候选结论 —— 界面的主屏表格每行是一例候选、
每行一个结论值，点了要能点回「缺哪个要素 / 跟哪条口径冲突 / 依据哪一节」。
本模块就是把五张分开的结论归并成这一行。

**归并口径（写进口径规则表并版本化）**：**冲突 > 缺失 > 不可判定 > 齐备**。
优先级声明在 ``checkers/rule_spec.py`` 的 :data:`SUMMARY_PRIORITY`（口径版本
:data:`SUMMARY_PRIORITY_VERSION`），本模块只读不改 —— 院方要改顺序，改那一处
常量即可，不必动判定逻辑。

* 为什么冲突排第一：同要素两处登记打架时，必须先定「以哪张表为准」，否则把
  缺失字段补齐了还是要推倒重来（依据附录 A.3.5）。
* 为什么缺失排第二：最小数据量缺项（附录 A.2）退回责任科室补录即可闭合。
* 为什么不可判定排第三：**证据不足宁可拒判，不猜** —— 替院感科认领「药敏未回报
  就是阴性」这类事实，比晚报一天更糟。

**依据条款号**：候选级结论的依据是 **WS/T 312—2023 附录 A.2**（监测内容·最小
数据量要求）—— 候选结论回答的就是「这条病例的监测最小数据量齐不齐」。

**三字段兜底（不允许半条结论）**：每条要素结论与候选结论都必须带齐
``basis_ref``（依据条款号 + 口径版本）/ ``source_views``（读了哪几张表）/
``duration_ms``（本步耗时）。**缺任一 → 该结论降级为 ``undetermined``**，
不静默按「齐备」通过。本模块在归并前对每条要素结论**重新核一遍**三字段：
要素结论可能被别处直接构造（绕过 :func:`build_verdict`），汇总层是最后一道闸。

**耗时口径**：``duration_ms`` **只计判定本身**（五要素判定 + 本次归并），
**不计取数**；取数耗时分列在 ``source_duration_ms``。这样「查得慢」（接口慢、
视图慢）与「判得慢」（口径规则复杂）能分开看，不会把取数超时算成判定慢。

**与源产品的对应关系**：源产品（``agents.py``）把多步执行的结果收成一条最终
答案，收口点是「取最后一步的输出」并用 ``final_answer_checks`` 过一道闸门
（``:589-591`` / ``:613-618``）—— 不合格就抛错，绝不静默通过。本轮**改写这一处
语义**：候选结论不是「最后一步说了算」，而是**按优先级归并全部五要素结论**，
且过闸方式从「抛错」改成「降级为不可判定并写明原因」（院内流程要的是挂起交
人工，不是让整批崩掉）。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Iterable, Sequence

from .registry import ELEMENTS, REGISTRY
from .rule_spec import (
    ELEMENT_CANDIDATE,
    RULE_R12_SUMMARY_PRIORITY,
    SUMMARY_PRIORITY,
    SUMMARY_PRIORITY_CONFIRMED,
    SUMMARY_PRIORITY_VERSION,
    basis_of,
)
from .verdict import (
    VERDICT_COMPLETE,
    VERDICT_CONFLICT,
    VERDICT_MISSING,
    VERDICT_UNDETERMINED,
    VERDICT_VALUES,
    Verdict,
    build_verdict,
)

if TYPE_CHECKING:  # pragma: no cover - 仅供类型检查
    from ..normalize import CaseRecord

# 五个要素检查器各自在 ``checkers/`` 下的同名模块里注册（导入即注册）。
# 这里显式导入是为了让「跑五要素 → 归并成候选结论」这条路径**开箱即用**：
# 只 import 本模块就能拿到注册表里齐备的五要素，不必调用方记得先 import rules。
from . import antibiotic  # noqa: E402,F401 - 导入副作用：注册抗菌药物要素检查器
from . import culture  # noqa: E402,F401 - 导入副作用：注册培养要素检查器
from . import diagnosis  # noqa: E402,F401 - 导入副作用：注册诊断要素检查器
from . import operation  # noqa: E402,F401 - 导入副作用：注册手术要素检查器
from . import temperature  # noqa: E402,F401 - 导入副作用：注册体温要素检查器

__all__ = [
    "CandidateSummary",
    "DEFAULT_SUMMARY_POLICY",
    "ELEMENT_CANDIDATE",
    "SummaryPolicy",
    "aggregate_value",
    "merge_source_views",
    "normalize_verdict",
    "summarize",
    "summarize_record",
    "verify_fields",
]


# ---------------------------------------------------------------------------
# 归并口径（优先级写在口径规则表里，本模块只读）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SummaryPolicy:
    """候选级归并口径。

    * ``priority`` —— 四值归并优先级（先到先得），取值域必须是结论四值。
    * ``version`` —— 口径版本（进幂等键；升版后旧候选结论失效，须重跑）。
    * ``confirmed`` —— 归并顺序**本身**是否为标准明文。附录 A.2 只规定最小数据
      量，未规定四值之间的归并顺序，故本轮为 ``False``（经验推断 · 待院感科
      确认），改顺序只改 :data:`SUMMARY_PRIORITY` 一处常量。
    * ``basis_ref`` —— 候选级结论的依据条款号 + 口径版本。
    """

    priority: tuple[str, ...]
    version: str
    confirmed: bool
    basis_ref: str
    rule_id: str


#: 默认归并口径（口径规则表声明的那一套）
DEFAULT_SUMMARY_POLICY = SummaryPolicy(
    priority=tuple(SUMMARY_PRIORITY),
    version=SUMMARY_PRIORITY_VERSION,
    confirmed=SUMMARY_PRIORITY_CONFIRMED,
    basis_ref=basis_of(RULE_R12_SUMMARY_PRIORITY),
    rule_id=RULE_R12_SUMMARY_PRIORITY.rule_id,
)


# ---------------------------------------------------------------------------
# 三字段核验与兜底降级
# ---------------------------------------------------------------------------


def verify_fields(verdict: Verdict) -> tuple[str, ...]:
    """核一条结论的三字段齐不齐，返回问题清单（空清单 = 齐备）。

    * ``basis_ref`` —— 依据条款号 + 口径版本；空 → 没法复核。
    * ``source_views`` —— 读了哪几张表；空 → 说不清结论从哪来。
    * ``duration_ms`` —— 本步耗时；缺失或不是数值 → 这条结论不是完整产物。
    """

    problems: list[str] = []
    if not str(getattr(verdict, "basis_ref", "") or "").strip():
        problems.append("缺依据条款号（basis_ref 为空）")
    if not getattr(verdict, "source_views", None):
        problems.append("缺来源视图清单（source_views 为空）")
    duration = getattr(verdict, "duration_ms", None)
    if isinstance(duration, bool) or not isinstance(duration, (int, float)):
        problems.append("缺本步耗时（duration_ms 缺失或不是数值）")
    return tuple(problems)


def normalize_verdict(verdict: Verdict) -> tuple[Verdict, str]:
    """三字段不齐的结论**降级为不可判定**（拒判，不猜），返回 (结论, 降级原因)。

    降级而不是直接丢：元素结论里的**缺口清单**（``expected_missing_elements``）
    与**冲突明细**（``conflict_detail``）仍然有用 —— 界面证据卡与「退回补录」
    动作要靠它们告诉临床科室缺哪一条、跟哪张表打架。只是这条结论**不可作为
    「齐备」或「可上报」的依据**。
    """

    problems = verify_fields(verdict)
    if not problems:
        return verdict, ""

    reason = "结论三字段不齐（" + "；".join(problems) + "）→ 降级为不可判定"
    duration = getattr(verdict, "duration_ms", None)
    if isinstance(duration, bool) or not isinstance(duration, (int, float)):
        duration = 0.0
    fixed = build_verdict(
        case_key=verdict.case_key,
        element=verdict.element,
        verdict=VERDICT_UNDETERMINED,
        basis_ref=verdict.basis_ref,
        source_views=tuple(verdict.source_views or ()),
        duration_ms=float(duration),
        detail=(verdict.detail + "｜" if verdict.detail else "") + reason,
        missing=tuple(verdict.expected_missing_elements or ()),
        conflict=tuple(verdict.conflict_detail or ()),
        rule_id=verdict.rule_id,
        rule_version=verdict.rule_version,
    )
    return fixed, reason


# ---------------------------------------------------------------------------
# 归并
# ---------------------------------------------------------------------------


def aggregate_value(
    element_verdicts: Sequence[Verdict],
    policy: SummaryPolicy = DEFAULT_SUMMARY_POLICY,
) -> str:
    """按优先级把五要素结论归并成一个结论值。

    * 任一要素 ``conflict`` → 候选 ``conflict``；
    * 无 conflict 而有 ``missing`` → 候选 ``missing``；
    * 含 ``undetermined`` 而无 conflict/missing → 候选 ``undetermined``；
    * 全 ``complete`` → 候选 ``complete``。

    **一条要素结论都没有 → 候选 ``undetermined``**（不是齐备）：没有证据就没有
    结论，拒判。
    """

    for value in policy.priority:
        if value not in VERDICT_VALUES:
            raise ValueError(
                f"归并优先级含非法结论值：{value!r} 不在 {VERDICT_VALUES} 内"
            )
    present = {verdict.verdict for verdict in element_verdicts}
    for value in policy.priority:
        if value in present:
            return value
    return VERDICT_UNDETERMINED


def merge_source_views(element_verdicts: Sequence[Verdict]) -> tuple[str, ...]:
    """合并各要素的来源视图清单，**顺序稳定**。

    稳定口径：按五要素的固定顺序（诊断 / 培养 / 手术 / 抗菌药物 / 体温）排，
    同一要素内的视图保持原顺序，重复视图只留第一次出现的位置。这样无论调用方
    按什么顺序把要素结论传进来，候选结论的来源清单都一样 —— 步骤账、回放对拍
    与幂等键都对得上。
    """

    def _rank(element: str) -> int:
        try:
            return ELEMENTS.index(element)
        except ValueError:
            return len(ELEMENTS)

    ordered = sorted(
        enumerate(element_verdicts),
        key=lambda item: (_rank(item[1].element), item[0]),
    )
    views: list[str] = []
    seen: set[str] = set()
    for _index, verdict in ordered:
        for view in verdict.source_views or ():
            if view and view not in seen:
                seen.add(view)
                views.append(view)
    return tuple(views)


@dataclass(frozen=True)
class CandidateSummary:
    """一次候选级汇总的结果。

    * ``verdict`` —— 候选级结论（四值 + 三字段 + 依据条款号 + 缺口与冲突明细）。
    * ``element_verdicts`` —— 五要素结论（已按三字段兜底归一），顺序按固定要素序。
    * ``degraded_elements`` —— 因三字段不齐被降级为不可判定的要素名。
    * ``missing_elements`` —— **缺哪些要素**（要素级），供证据卡与退回补录用。
    * ``conflict_items`` —— 冲突明细（带要素名前缀），供「点回差集内容」用。
    * ``source_duration_ms`` —— **取数耗时**（与判定耗时分列）。
    """

    case_key: str
    verdict: Verdict
    element_verdicts: tuple[Verdict, ...]
    degraded_elements: tuple[str, ...]
    missing_elements: tuple[str, ...]
    conflict_items: tuple[str, ...]
    source_duration_ms: float
    policy_version: str

    @property
    def judgment_duration_ms(self) -> float:
        """判定耗时（五要素判定 + 本次归并），**不含取数**。"""

        return self.verdict.duration_ms

    @property
    def total_duration_ms(self) -> float:
        """判定耗时 + 取数耗时（分列后相加，供运行摘要用）。"""

        return self.verdict.duration_ms + self.source_duration_ms

    def element_gaps(self) -> tuple[tuple[str, tuple[str, ...]], ...]:
        """逐要素的缺口清单（要素名 + 缺哪些字段），供界面证据卡渲染。"""

        gaps: list[tuple[str, tuple[str, ...]]] = []
        for verdict in self.element_verdicts:
            if verdict.expected_missing_elements:
                gaps.append((verdict.element, tuple(verdict.expected_missing_elements)))
        return tuple(gaps)

    def as_row(self) -> dict[str, str]:
        """展开成可落盘的标量行（CSV / JSON 通用）。"""

        row = self.verdict.as_row()
        row["source_duration_ms"] = f"{self.source_duration_ms:.3f}"
        row["degraded_elements"] = ";".join(self.degraded_elements)
        row["element_verdicts"] = ";".join(
            f"{verdict.element}={verdict.verdict}" for verdict in self.element_verdicts
        )
        return row


def summarize(
    record: CaseRecord,
    element_verdicts: Iterable[Verdict],
    *,
    source_duration_ms: float = 0.0,
    policy: SummaryPolicy = DEFAULT_SUMMARY_POLICY,
) -> CandidateSummary:
    """把五要素结论归并成一条候选级结论。

    流程：

    1. **逐条核三字段**（:func:`verify_fields`）——不齐的降级为 ``undetermined``
       （:func:`normalize_verdict`），不允许半条结论进归并；
    2. **按优先级归并**（:func:`aggregate_value`）；
    3. **合并来源清单**（:func:`merge_source_views`），顺序稳定；
    4. **汇总缺口与冲突**：缺哪些要素、差集内容分别成清单；
    5. **出候选结论**：三字段齐备（依据条款号 = 附录 A.2 + 口径版本 /
       来源清单 / 判定耗时），缺任一由 :func:`build_verdict` 兜底降级。
    """

    started = time.perf_counter()

    normalized: list[Verdict] = []
    degraded: list[str] = []
    for verdict in element_verdicts:
        fixed, reason = normalize_verdict(verdict)
        normalized.append(fixed)
        if reason:
            degraded.append(fixed.element)

    # 要素顺序按固定序（诊断 / 培养 / 手术 / 抗菌药物 / 体温），与来源清单口径一致
    def _rank(element: str) -> int:
        try:
            return ELEMENTS.index(element)
        except ValueError:
            return len(ELEMENTS)

    normalized.sort(key=lambda verdict: _rank(verdict.element))
    element_verdicts_ordered = tuple(normalized)

    value = aggregate_value(element_verdicts_ordered, policy)
    views = merge_source_views(element_verdicts_ordered)

    missing_elements: list[str] = []
    for verdict in element_verdicts_ordered:
        if verdict.expected_missing_elements and verdict.element not in missing_elements:
            missing_elements.append(verdict.element)
    conflict_items: tuple[str, ...] = tuple(
        f"{verdict.element}：{entry}"
        for verdict in element_verdicts_ordered
        for entry in (verdict.conflict_detail or ())
    )

    judgment_ms = sum(
        float(verdict.duration_ms or 0.0) for verdict in element_verdicts_ordered
    ) + (time.perf_counter() - started) * 1000.0

    detail = "候选级汇总（{}）：{}".format(
        " > ".join(policy.priority),
        "；".join(
            f"{verdict.element}={verdict.verdict}" for verdict in element_verdicts_ordered
        )
        or "（无要素结论）",
    )
    if missing_elements:
        detail += "。缺要素：" + "、".join(missing_elements)
    if conflict_items:
        detail += "。冲突：" + "；".join(conflict_items)
    if degraded:
        detail += "。三字段不齐被降级的要素：" + "、".join(degraded)

    candidate = build_verdict(
        case_key=record.case_key,
        element=ELEMENT_CANDIDATE,
        verdict=value,
        basis_ref=policy.basis_ref,
        source_views=views,
        duration_ms=judgment_ms,
        detail=detail,
        missing=tuple(missing_elements),
        conflict=conflict_items,
        rule_id=policy.rule_id,
        rule_version=policy.version,
    )

    return CandidateSummary(
        case_key=record.case_key,
        verdict=candidate,
        element_verdicts=element_verdicts_ordered,
        degraded_elements=tuple(degraded),
        missing_elements=tuple(missing_elements),
        conflict_items=conflict_items,
        source_duration_ms=float(source_duration_ms),
        policy_version=policy.version,
    )


def summarize_record(
    record: CaseRecord,
    *,
    source_duration_ms: float = 0.0,
    policy: SummaryPolicy = DEFAULT_SUMMARY_POLICY,
) -> CandidateSummary:
    """跑一遍五要素检查器，再归并成候选级结论。

    这是判定链（``checkers/chain.py``）与评测脚本要用的统一入口：要素顺序固定
    （注册表枚举序 = 五要素固定序），结论带齐三字段。
    """

    element_verdicts = [
        REGISTRY.get(element).run(record) for element in REGISTRY.elements()
    ]
    return summarize(
        record,
        element_verdicts,
        source_duration_ms=source_duration_ms,
        policy=policy,
    )
