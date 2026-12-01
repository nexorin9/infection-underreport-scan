"""同要素多来源比对（集合差）与冲突判定的边界。

**院内为什么需要这一层**：同一条监测要素，院内往往有两处以上登记——诊断在
HIS 诊断视图和病历文书里各一份、体温在护理体温单和病历体温单里各一份、
药敏在检验回报和手工登记本里各一份。两处不一致时，**不能**由程序替院感科
选一个信哪个：要么两边一起错，要么一边是补录滞后。所以本层只做一件事——
**把差异显式报出来**：多来源的规范化取值集合做差，差集非空即判 ``conflict``，
并把差集内容与各来源取值一并交出去，人工去定「以哪张表为准」。

**差集怎么算**：各来源取值规范化成集合后，取「并集 − 交集」——
只要有一个取值不是所有来源都认，就算差集。举例：

* A={肺炎}，B={肺炎} → 并集 {肺炎}，交集 {肺炎} → 差集 ∅ → 无冲突
* A={肺炎}，B={肺炎, 胸腔积液} → 差集 {胸腔积液} → 冲突（多出来的那个值只在 B 有）
* A={肺炎}，B={} → 差集 {肺炎} → 冲突（A 报有、B 报无）

**四条边界（都写死，不猜）**：

1. **来源组合未被口径规则表声明** → ``undetermined``。院感科没定过
   「HIS 诊断视图 vs 体检系统」算不算同一口径，本层不替他们定。
2. **来源语义不可比**（样本显式标 ``comparable=False``）→ ``undetermined``。
3. **时间窗不重叠** → **不算冲突**，改按口径规则表声明的落点走
   （``window_mismatch_verdict``：``missing`` 或 ``complete``）。两个来源本来
   就登记不同时间窗的内容，取值不同是正常的，不是打架。
4. **时间窗声明不全**（只有一个来源声明了窗口）→ ``undetermined``：无法判断
   窗口是否重叠，不猜。

**依据**：WS/T 312—2023 附录 A.3.5（医院感染信息的来源，逐来源比对）。
"""

from __future__ import annotations

import datetime as dt
import unicodedata
from dataclasses import dataclass
from typing import Iterable, Mapping, Sequence

from .verdict import (
    RULE_VERSION,
    VERDICT_COMPLETE,
    VERDICT_CONFLICT,
    VERDICT_MISSING,
    VERDICT_UNDETERMINED,
    Verdict,
    build_verdict,
)

#: 多来源比对结论的依据条款号（WS/T 312—2023 附录 A.3.5 医院感染信息的来源）
CONFLICT_BASIS_REF = "WS/T 312—2023 附录 A.3.5"

#: 时间窗不重叠且口径声明改判 ``missing`` 时，列出的缺失要素名
WINDOW_MISSING_LABEL = "时间窗内要素记录"


# ---------------------------------------------------------------------------
# 来源样本
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SourceSample:
    """一个来源在某要素上的取值样本。

    * ``source`` —— 来源名（视图名 / 文件名 / 接口路径）
    * ``values`` —— 该来源登记的取值（原始形态，规范化在比对时做）
    * ``window`` —— 该来源登记的时间窗 ``(起, 止)``；``None`` = 未声明
    * ``comparable`` —— 该来源与同组来源语义是否可比；``False`` → 不可判
    * ``note`` —— 备注（如「手工登记本，仅登记阳性回报」）
    """

    source: str
    values: tuple[str, ...] = ()
    window: tuple[dt.datetime, dt.datetime] | None = None
    comparable: bool = True
    note: str = ""


@dataclass(frozen=True)
class SourceComparisonPolicy:
    """口径规则表里的**多来源比对声明**。

    声明一件三件事：哪些来源之间可比、时间窗不重叠时改判什么、依据哪一条款。
    """

    policy_id: str
    element: str
    comparable_sources: tuple[str, ...]
    window_mismatch_verdict: str
    window_mismatch_note: str
    basis_ref: str = CONFLICT_BASIS_REF
    rule_version: str = RULE_VERSION
    reason: str = ""
    confirmed: bool = True


#: 多来源比对声明表（口径规则表的一个段落）。
#:
#: 只声明院内**确实有两处独立登记**的要素；单来源要素不进这张表
#: （单来源没有跨来源差异可比，见 :func:`compare_sources` 的单来源分支）。
SOURCE_COMPARISON_POLICIES: tuple[SourceComparisonPolicy, ...] = (
    SourceComparisonPolicy(
        policy_id="CMP-DIAGNOSIS-VS-EMR",
        element="诊断",
        comparable_sources=("HIS_诊断视图", "病历文书_诊断记录"),
        window_mismatch_verdict=VERDICT_COMPLETE,
        window_mismatch_note=(
            "两个来源分别登记入院诊断与出院诊断，时间窗本就不重叠，"
            "取值不同属正常登记差异，不判冲突。"
        ),
        reason="诊断在 HIS 与病历文书两处登记，出院诊断常晚于入院诊断录入。",
    ),
    SourceComparisonPolicy(
        policy_id="CMP-CULTURE-VS-REGISTER",
        element="培养",
        comparable_sources=("LIS_培养视图", "检验科登记本_回报"),
        window_mismatch_verdict=VERDICT_MISSING,
        window_mismatch_note=(
            "两个来源登记的时间窗不重叠 → 该时间窗内两处都没有回报记录，"
            "判该时段要素缺失。"
        ),
        reason="检验科回报同时进 LIS 与手工登记本，两处需逐条对齐。",
    ),
    SourceComparisonPolicy(
        policy_id="CMP-OPERATION-VS-ANESTHESIA",
        element="手术",
        comparable_sources=("HIS_手术视图", "麻醉记录单_手术"),
        window_mismatch_verdict=VERDICT_MISSING,
        window_mismatch_note=(
            "两个来源登记的时间窗不重叠 → 该时间窗内两处都没有手术记录，"
            "判该时段要素缺失。"
        ),
        reason="手术记录同时在 HIS 手术视图与麻醉记录单登记。",
    ),
    SourceComparisonPolicy(
        policy_id="CMP-ANTIBIOTIC-VS-MAR",
        element="抗菌药物",
        comparable_sources=("HIS_抗菌药物医嘱视图", "病程记录_用药记录"),
        window_mismatch_verdict=VERDICT_MISSING,
        window_mismatch_note=(
            "两个来源登记的时间窗不重叠 → 该时间窗内两处都没有用药记录，"
            "判该时段要素缺失。"
        ),
        reason="抗菌药物使用情况需与医嘱、病程记录用药段对齐（§6.3.5）。",
    ),
    SourceComparisonPolicy(
        policy_id="CMP-TEMPERATURE-VS-CHART",
        element="体温",
        comparable_sources=("护理_体温视图", "病历文书_体温单"),
        window_mismatch_verdict=VERDICT_MISSING,
        window_mismatch_note=(
            "两个来源登记的时间窗不重叠 → 该采样时点两处都没有体温记录，"
            "判该时段要素缺失。"
        ),
        reason="体温采样时点在护理体温单与病历体温单两处登记。",
    ),
)


# ---------------------------------------------------------------------------
# 取值规范化与差集
# ---------------------------------------------------------------------------


def normalize_value(value: object) -> str:
    """规范化一个来源取值，使「写法差异」不被当成「取值冲突」。

    规范化内容：Unicode NFKC（全角/半角、兼容字形归一）、去首尾空白、
    连续空白折成一个空格、大小写折叠。院内两个来源写
    ``"肺炎"`` / ``" 肺炎 "`` / ``"ＰＮＥＵＭＯＮＩＡ"`` 应当视为同一条。
    """

    if value is None:
        return ""
    text = value if isinstance(value, str) else str(value)
    text = unicodedata.normalize("NFKC", text)
    text = " ".join(text.split())
    return text.casefold()


def normalized_value_set(values: Iterable[object]) -> frozenset[str]:
    """把一组取值规范化成集合（空值不计入）。"""

    normalized = {normalize_value(v) for v in values}
    normalized.discard("")
    return frozenset(normalized)


def value_difference(per_source: Mapping[str, frozenset[str]]) -> tuple[str, ...]:
    """多来源取值集合的差集：**并集 − 交集**（有界、已排序）。

    差集非空即表示「不是所有来源都认这些取值」→ 冲突。
    """

    if not per_source:
        return ()
    union: set[str] = set()
    intersection: set[str] | None = None
    for values in per_source.values():
        union |= values
        intersection = values if intersection is None else (intersection & values)
    if intersection is None:
        return ()
    return tuple(sorted(union - intersection))


def windows_overlap(samples: Sequence[SourceSample]) -> bool:
    """各来源时间窗是否有交集。调用方须先确认**所有**样本都声明了窗口。"""

    starts = [s.window[0] for s in samples if s.window]
    ends = [s.window[1] for s in samples if s.window]
    if not starts or not ends:
        return True
    return max(starts) <= min(ends)


# ---------------------------------------------------------------------------
# 口径声明查找
# ---------------------------------------------------------------------------


def find_policy(
    element: str,
    sources: Sequence[str],
    policies: Sequence[SourceComparisonPolicy] = SOURCE_COMPARISON_POLICIES,
) -> SourceComparisonPolicy | None:
    """查口径规则表：这组来源在该要素上有没有被声明为可比。

    没声明 → 返回 ``None``（调用方据此判 ``undetermined``，不猜）。
    """

    wanted = set(sources)
    candidates = [
        policy
        for policy in policies
        if policy.element == element and wanted.issubset(set(policy.comparable_sources))
    ]
    if not candidates:
        return None
    # 取「声明范围最小且覆盖这组来源」的那条：口径越贴近，差集口径越准。
    candidates.sort(key=lambda p: (len(p.comparable_sources), p.policy_id))
    return candidates[0]


# ---------------------------------------------------------------------------
# 比对结果
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ConflictOutcome:
    """一次多来源比对的结果。

    .. warning::
       ``verdict`` 回答的是**跨来源之间是否一致**这一件事，
       不是「该要素是否齐备」。要素齐备与否由各要素检查器自己判，
       两件事在 :func:`outcome_to_verdict` 里合成一条结论。
    """

    element: str
    verdict: str
    difference: tuple[str, ...] = ()
    per_source: tuple[tuple[str, tuple[str, ...]], ...] = ()
    reason: str = ""
    basis_ref: str = CONFLICT_BASIS_REF
    policy_id: str = ""
    declared: bool = True
    scope: str = "cross-source"

    def as_row(self) -> dict[str, str]:
        return {
            "element": self.element,
            "verdict": self.verdict,
            "difference": ";".join(self.difference),
            "per_source": " | ".join(
                f"{source}={'/'.join(values)}" for source, values in self.per_source
            ),
            "reason": self.reason,
            "basis_ref": self.basis_ref,
            "policy_id": self.policy_id,
            "declared": str(self.declared).lower(),
        }


def compare_sources(
    element: str,
    samples: Sequence[SourceSample],
    *,
    policies: Sequence[SourceComparisonPolicy] = SOURCE_COMPARISON_POLICIES,
) -> ConflictOutcome:
    """同要素多来源比对：取各来源的规范化值集合做差集。

    判定顺序（先到先得，每一步都写清理由）：

    1. 没有样本 → ``undetermined``（无来源可比）
    2. 只有一个来源 → ``complete``（无跨来源差异可比；**不代表要素齐备**）
    3. 该来源组合未被口径规则表声明 → ``undetermined``（不猜）
    4. 任一来源语义不可比 → ``undetermined``
    5. 时间窗声明不全 → ``undetermined``（无法判断是否重叠）
    6. 时间窗不重叠 → **不判冲突**，按口径声明改判 ``missing`` / ``complete``
    7. 差集非空 → ``conflict``（并列出差集内容与各来源取值）
    8. 差集为空 → ``complete``（跨来源取值一致）
    """

    if not samples:
        return ConflictOutcome(
            element=element,
            verdict=VERDICT_UNDETERMINED,
            reason="没有可比的来源样本，证据不足以判定跨来源一致性（不猜）",
            declared=False,
        )

    per_source_values = {
        sample.source: normalized_value_set(sample.values) for sample in samples
    }

    if len(samples) == 1:
        sample = samples[0]
        return ConflictOutcome(
            element=element,
            verdict=VERDICT_COMPLETE,
            per_source=((sample.source, tuple(sorted(per_source_values[sample.source]))),),
            reason=(
                f"只有一个来源（{sample.source}），没有第二个来源可比，跨来源无差异；"
                "要素是否齐备由该要素检查器另判"
            ),
            declared=False,
        )

    source_names = [sample.source for sample in samples]
    policy = find_policy(element, source_names, policies)
    if policy is None:
        return ConflictOutcome(
            element=element,
            verdict=VERDICT_UNDETERMINED,
            per_source=tuple(
                (sample.source, tuple(sorted(per_source_values[sample.source])))
                for sample in samples
            ),
            reason=(
                f"口径规则表未声明该来源组合（{' + '.join(source_names)}）在「{element}」"
                "要素上可比，不猜"
            ),
            declared=False,
        )

    incomparable = [sample.source for sample in samples if not sample.comparable]
    if incomparable:
        return ConflictOutcome(
            element=element,
            verdict=VERDICT_UNDETERMINED,
            per_source=tuple(
                (sample.source, tuple(sorted(per_source_values[sample.source])))
                for sample in samples
            ),
            reason=(
                f"来源语义不可比（{'、'.join(incomparable)}），无法做集合差比对，不猜"
            ),
            basis_ref=policy.basis_ref,
            policy_id=policy.policy_id,
        )

    declared_windows = [sample.window for sample in samples if sample.window is not None]
    if declared_windows and len(declared_windows) != len(samples):
        return ConflictOutcome(
            element=element,
            verdict=VERDICT_UNDETERMINED,
            per_source=tuple(
                (sample.source, tuple(sorted(per_source_values[sample.source])))
                for sample in samples
            ),
            reason="时间窗声明不全（有来源未声明时间窗），无法判断窗口是否重叠，不猜",
            basis_ref=policy.basis_ref,
            policy_id=policy.policy_id,
        )

    if declared_windows and not windows_overlap(samples):
        verdict = policy.window_mismatch_verdict
        return ConflictOutcome(
            element=element,
            verdict=verdict,
            per_source=tuple(
                (sample.source, tuple(sorted(per_source_values[sample.source])))
                for sample in samples
            ),
            reason=(
                f"来源时间窗不重叠（{_windows_text(samples)}），按口径规则表 "
                f"{policy.policy_id} 改判为{_verdict_label(verdict)}，不判冲突。"
                + policy.window_mismatch_note
            ),
            basis_ref=policy.basis_ref,
            policy_id=policy.policy_id,
        )

    difference = value_difference(per_source_values)
    per_source = tuple(
        (sample.source, tuple(sorted(per_source_values[sample.source]))) for sample in samples
    )
    if difference:
        return ConflictOutcome(
            element=element,
            verdict=VERDICT_CONFLICT,
            difference=difference,
            per_source=per_source,
            reason=(
                f"同要素多来源取值不一致（集合差非空）：差集 {'、'.join(difference)}；"
                + "；".join(f"{source}={'、'.join(values)}" for source, values in per_source)
                + "。需人工核对来源，定以哪张表为准。"
            ),
            basis_ref=policy.basis_ref,
            policy_id=policy.policy_id,
        )

    return ConflictOutcome(
        element=element,
        verdict=VERDICT_COMPLETE,
        per_source=per_source,
        reason=(
            "同要素多来源取值一致（集合差为空）："
            + "；".join(f"{source}={'、'.join(values)}" for source, values in per_source)
        ),
        basis_ref=policy.basis_ref,
        policy_id=policy.policy_id,
    )


def _windows_text(samples: Sequence[SourceSample]) -> str:
    parts = []
    for sample in samples:
        if not sample.window:
            continue
        parts.append(f"{sample.source} {sample.window[0].isoformat()}~{sample.window[1].isoformat()}")
    return "；".join(parts)


def _verdict_label(verdict: str) -> str:
    return {
        VERDICT_COMPLETE: "齐备",
        VERDICT_MISSING: "缺失",
        VERDICT_CONFLICT: "冲突",
        VERDICT_UNDETERMINED: "不可判定",
    }.get(verdict, verdict)


def outcome_to_verdict(
    record: CaseRecord,
    outcome: ConflictOutcome,
    *,
    started: float | None = None,
    duration_ms: float | None = None,
) -> Verdict:
    """把一次多来源比对结果落成一条可核对的结论。

    ``conflict`` → 结论 conflict（差集内容与各来源取值进 ``conflict_detail``）；
    ``missing`` → 结论 missing（列明缺的是时间窗内的要素记录）；
    ``complete`` / ``undetermined`` → 对应结论，``undetermined`` 带拒判理由。
    """

    basis_ref = f"{outcome.basis_ref}@{RULE_VERSION}"
    # 冲突明细只随 conflict 结论走；齐备 / 缺失 / 不可判定时不能挂冲突明细，
    # 否则结论生成契约会把它降级（判齐备却带冲突明细 → 降级为冲突）。
    conflict_detail: list[str] = []
    missing: list[str] = []
    if outcome.verdict == VERDICT_CONFLICT:
        conflict_detail.extend(outcome.difference)
        for source, values in outcome.per_source:
            conflict_detail.append(
                f"{source}: {'、'.join(values) if values else '（无记录）'}"
            )
    elif outcome.verdict == VERDICT_MISSING:
        missing.append(WINDOW_MISSING_LABEL)

    return build_verdict(
        case_key=record.case_key,
        element=outcome.element,
        verdict=outcome.verdict,
        basis_ref=basis_ref,
        source_views=tuple(source for source, _values in outcome.per_source)
        or tuple(record.source_views),
        started=started,
        duration_ms=duration_ms,
        detail=outcome.reason,
        missing=missing,
        conflict=conflict_detail,
        rule_id=outcome.policy_id or "R6-MULTI-SOURCE",
    )
