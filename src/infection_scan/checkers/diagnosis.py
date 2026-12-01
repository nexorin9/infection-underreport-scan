"""诊断要素检查器（WS/T 312—2023 附录 A.2.1「疾病诊断」+ 附录 A.2.2「感染诊断」）。

**这个要素管什么**：附录 A.2.1「基本情况」里列了**疾病诊断**，附录 A.2.2
「医院感染情况」里列了**感染诊断**、**感染与原发疾病的关系**（无影响、加重病情、
直接死亡、间接死亡）。院感科做漏报筛查时，这三样必须能在同一张监测表上对得上：
报了感染诊断，就得能说出它是哪一次住院、属于哪条疾病诊断；说不出来就不是「漏报」
问题，而是**记录本身对不上**。

**判定算子（按优先级，先到先得）**：

============================  ==========================================  ==========
条件                          结论                                        依据
============================  ==========================================  ==========
主键不可派生                  ``undetermined``（挂起，不猜、不合并）        附录 A.1
要素分散跨科室                ``undetermined``（不跨科室借用）              附录 A.3.5
来源未取到（``None``）        ``undetermined``（不判缺失）                  附录 A.3.5
关系取值越界                  ``conflict``（列实际取值 + 允许值域）         附录 A.2.2
疾病诊断列表为空              ``missing``（列缺「疾病诊断」）                附录 A.2.1
感染诊断与疾病诊断无交集      ``conflict``（列两侧取值）                    附录 A.2.2
诊断时间晚于送检日期          口径已声明 → ``conflict``；未声明 → ``undetermined``  附录 A.2.1
其余                          ``complete``                                  附录 A.2.1
============================  ==========================================  ==========

**两处刻意的不猜**：

1. **感染诊断与疾病诊断「无交集」只在疾病诊断非空时判**：疾病诊断为空是
   「没记」，不是「记了不一样的值」——空集合不参与跨集合比对。这种情况报
   ``missing``（可执行动作是退回补录疾病诊断），而不是报冲突。
2. **诊断时间晚于送检日期**（补录滞后 / 送检日期录错）在本轮**没有**院内口径
   声明允许多大滞后窗，因此判 ``undetermined`` 而不是猜一个窗。口径规则表
   （任务 id 9）里填上 :class:`DiagnosisTimeWindowPolicy` 之后，同一处代码
   就会按声明改判 ``conflict``——**改的是口径，不是代码**。

**感染诊断从哪来**：HIS 诊断视图里「疾病诊断」与「感染诊断」是**两条登记**
（附录 A.2.1 与 A.2.2），本产品用诊断条目的可选 ``category`` 字段区分：

* ``category == "感染诊断"`` → 感染诊断条目
* 其余（含没有 ``category`` 的条目）→ 疾病诊断条目

院内视图若还没登记「诊断类别」这一列（``category`` 缺失），全部条目都算疾病诊断，
交集核对这一条自动不适用——**不猜**感染诊断是谁。

**与源产品的对应关系**：源产品用 ``final_answer_checks``
（``agents.py:613-618`` ``_validate_final_answer``）把不合格的最终答案挡下来并
报错；本轮把「挡下来」细分成四值，并让每条结论都带上「依据哪一条款 / 读了哪
几张表」，人工复核时不必回头翻原始报文。
"""

from __future__ import annotations

import datetime as dt
import time
from dataclasses import dataclass
from typing import Any, Sequence

from ..normalize import CaseRecord
from .conflict import normalize_value
from .guards import (
    cross_dept_guard,
    not_retrieved_guard,
    parse_date_text,
    primary_key_guard,
    text_value,
    verdict_from_rule,
)
from .registry import REGISTRY, ElementChecker, InputField
from .rule_spec import (
    ELEMENT_DIAGNOSIS,
    RULE_R1_DIAGNOSIS,
    RULE_R1_DIAGNOSIS_TIME_ORDER,
    RULE_R2_DIAGNOSIS_INTERSECTION,
    RULE_R2_INFECTION_RELATION,
    RULE_R3_INPATIENT_UNIT,
    RuleSpec,
)
from .verdict import (
    RULE_VERSION,
    VERDICT_COMPLETE,
    VERDICT_CONFLICT,
    VERDICT_MISSING,
    VERDICT_UNDETERMINED,
    Verdict,
)

# ---------------------------------------------------------------------------
# 值域与类别
# ---------------------------------------------------------------------------

#: 感染与原发疾病的关系值域（附录 A.2.2 原文，**4 值**）
#:
#: 附录 A.2.2 原文：「感染与原发疾病的关系（无影响、加重病情、直接死亡、
#: 间接死亡）」——**四值**，不是五值。值域写错一个取���，判出来就会把
#: 合法记录判成冲突，所以这里逐字照录原文。
INFECTION_RELATION_VALUES: tuple[str, ...] = (
    "无影响",
    "加重病情",
    "直接死亡",
    "间接死亡",
)

#: 诊断条目的「诊断类别」取值（附录 A.2.1 疾病诊断 / 附录 A.2.2 感染诊断）
DIAGNOSIS_CATEGORY_DISEASE = "疾病诊断"
DIAGNOSIS_CATEGORY_INFECTION = "感染诊断"

#: 疾病诊断缺失时的缺失要素名（与金标准 ``expected_missing_elements`` 对齐）
DIAGNOSIS_MISSING_LABEL = "疾病诊断"

#: 附录 A.2.1 / A.2.2 的依据条款号（结论里逐条带出来）
DIAGNOSIS_BASIS_REF = "WS/T 312—2023 附录 A.2.1"
INFECTION_BASIS_REF = "WS/T 312—2023 附录 A.2.2"


# ---------------------------------------------------------------------------
# 口径规则表里的「诊断时间 vs 送检日期」允许窗声明
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DiagnosisTimeWindowPolicy:
    """口径规则表里的**时间序允许窗**声明。

    声明三件事：诊断时间最多可以比送检日期晚多少天（``max_days_after_send``）、
    越窗后判什么（``verdict``）、依据哪一条款（``basis_ref``）。

    **本轮口径规则表里这一条尚未由院感科填写**（任务 id 9 的首批条目），
    因此 :data:`DIAGNOSIS_TIME_WINDOW_POLICY` 为 ``None``——「未声明」，
    代码据此判 ``undetermined``（不猜一个窗）。院感科把窗填上之后，同一处
    代码按声明改判，**不改判定逻辑**。
    """

    policy_id: str
    max_days_after_send: int
    verdict: str
    basis_ref: str
    rule_version: str = RULE_VERSION
    note: str = ""
    confirmed: bool = True


#: 院内口径**未声明**该允许窗（本轮默认）→ 诊断时间晚于送检日期判不可判定
DIAGNOSIS_TIME_WINDOW_POLICY: DiagnosisTimeWindowPolicy | None = None


# ---------------------------------------------------------------------------
# 诊断条目拆分
# ---------------------------------------------------------------------------


def split_diagnosis(
    entries: Sequence[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """把诊断条目拆成 **（疾病诊断, 感染诊断）** 两组。

    判据是条目的可选 ``category`` 字段（诊断类别）：

    * ``category == "感染诊断"`` → 感染诊断（附录 A.2.2）
    * 其余（含没有 ``category`` 的条目）→ 疾病诊断（附录 A.2.1）

    **没有 ``category`` 时不猜**：全部条目都算疾病诊断，感染诊断那一组为空，
    交集核对自动不适用。院内视图还没登记「诊断类别」这一列时就是这个形态。
    """

    disease: list[dict[str, Any]] = []
    infection: list[dict[str, Any]] = []
    for entry in entries or []:
        if text_value(entry.get("category")) == DIAGNOSIS_CATEGORY_INFECTION:
            infection.append(entry)
        else:
            disease.append(entry)
    return disease, infection


def _name_index(entries: Sequence[dict[str, Any]]) -> dict[str, str]:
    """诊断名称 → 原始写法的索引（比对用规范化值，展示用原文）。"""

    index: dict[str, str] = {}
    for entry in entries:
        name = text_value(entry.get("name"))
        if not name:
            continue
        index.setdefault(normalize_value(name), name)
    return index


# ---------------------------------------------------------------------------
# 判定
# ---------------------------------------------------------------------------


def check_diagnosis(
    record: CaseRecord,
    *,
    source_views: Sequence[str],
    rule: RuleSpec = RULE_R1_DIAGNOSIS,
    time_window_policy: DiagnosisTimeWindowPolicy | None = DIAGNOSIS_TIME_WINDOW_POLICY,
) -> Verdict:
    """诊断要素检查器（附录 A.2.1 疾病诊断 + 附录 A.2.2 感染诊断）。

    判定算子的顺序与理由见模块 docstring 的表格。要点：

    * **冲突优先于缺失**：关系取值越界、感染诊断与疾病诊断对不上，都是「两处
      打架」，必须先定以哪边为准；缺字段可以在人工核对时顺手补上。
    * **证据不足一律 ``undetermined``**：来源未取到、主键不可派生、口径未声明
      的时间窗，都不猜。
    """

    started = time.perf_counter()
    views = tuple(source_views)

    guard = primary_key_guard(record, RULE_R3_INPATIENT_UNIT, views, started)
    if guard is not None:
        return guard

    guard = cross_dept_guard(record, rule, views, record.diagnosis, started)
    if guard is not None:
        return guard

    guard = not_retrieved_guard(record, rule, views, "诊断", record.diagnosis, started)
    if guard is not None:
        return guard

    disease_entries, infection_entries = split_diagnosis(record.diagnosis or [])

    # —— 冲突 ①：感染与原发疾病的关系取值越界（附录 A.2.2 的 4 值域）——
    relation = text_value(record.infection_relation)
    if relation and relation not in INFECTION_RELATION_VALUES:
        return verdict_from_rule(
            record,
            RULE_R2_INFECTION_RELATION,
            views,
            VERDICT_CONFLICT,
            detail="感染与原发疾病的关系取值不在附录 A.2.2 的 4 值域内。",
            conflict=[
                f"感染与原发疾病的关系实际取值: {relation}",
                "附录 A.2.2 允许值域: " + " / ".join(INFECTION_RELATION_VALUES),
            ],
            started=started,
        )

    # —— 缺失 ①：疾病诊断列表为空（附录 A.2.1 必需要素）——
    # 空集合不参与跨集合比对：「没记」不是「记了不一样的值」，这种情况报缺失，
    # 可执行动作是退回补录疾病诊断。
    if not disease_entries:
        return verdict_from_rule(
            record,
            rule,
            views,
            VERDICT_MISSING,
            detail="疾病诊断列表为空：附录 A.2.1 必需要素缺失",
            missing=[DIAGNOSIS_MISSING_LABEL],
            started=started,
        )

    # —— 冲突 ②：感染诊断与疾病诊断对不上（附录 A.2.2）——
    if infection_entries:
        disease_index = _name_index(disease_entries)
        infection_index = _name_index(infection_entries)
        if disease_index and infection_index:
            overlap = set(disease_index) & set(infection_index)
            if not overlap:
                return verdict_from_rule(
                    record,
                    RULE_R2_DIAGNOSIS_INTERSECTION,
                    views,
                    VERDICT_CONFLICT,
                    detail=(
                        "感染诊断与疾病诊断对不上：两侧取值的交集为空，"
                        "需人工核对以哪边为准。"
                    ),
                    conflict=[
                        "感染诊断实际取值: " + "、".join(infection_index.values()),
                        "疾病诊断实际取值: " + "、".join(disease_index.values()),
                    ],
                    started=started,
                )

    # —— 时间序：诊断时间晚于送检日期（附录 A.2.1）——
    time_verdict = _check_time_order(record, views, rule, time_window_policy, started)
    if time_verdict is not None:
        return time_verdict

    return verdict_from_rule(
        record,
        rule,
        views,
        VERDICT_COMPLETE,
        detail=(
            "疾病诊断要素齐备（附录 A.2.1）：疾病诊断存在，"
            + (
                "感染诊断与疾病诊断可对上；"
                if infection_entries
                else "本院视图未登记感染诊断类别，交集核对不适用；"
            )
            + "感染与原发疾病的关系取值合法。"
        ),
        started=started,
    )


def _check_time_order(
    record: CaseRecord,
    views: Sequence[str],
    rule: RuleSpec,
    policy: DiagnosisTimeWindowPolicy | None,
    started: float,
) -> Verdict | None:
    """诊断时间与送检日期的时间序核对。

    * 诊断时间**早于或等于**送检日期 → 正常（入院诊断本来就早于送检），不判；
    * 诊断时间晚于送检日期 → 补录滞后或送检日期录错：
      * 口径规则表**已声明**允许窗 → 超出即 ``conflict``；
      * 口径规则表**未声明** → ``undetermined``（不猜一个窗）。

    诊断时间解析不出来（非空但不是合法日期）→ ``undetermined``：连时间序都
    核不了，不猜。
    """

    send_date = record.culture_send_date
    if send_date is None:
        # 送检日期取不到 → 时间序无从核对；这一项不属诊断要素的齐备性，
        # 交给培养要素判（送检日期缺失是培养要素的 missing）。
        return None

    disease_entries, _infection = split_diagnosis(record.diagnosis or [])
    unparsable: list[str] = []
    latest: dt.date | None = None
    for entry in disease_entries:
        raw = text_value(entry.get("time"))
        if not raw:
            continue
        parsed = parse_date_text(raw)
        if parsed is None:
            unparsable.append(text_value(entry.get("name")) or "(未填诊断名)")
            continue
        if latest is None or parsed > latest:
            latest = parsed
    if unparsable:
        return verdict_from_rule(
            record,
            RULE_R1_DIAGNOSIS_TIME_ORDER,
            views,
            VERDICT_UNDETERMINED,
            detail=(
                "诊断时间无法解析为日期，无法核对与送检日期的先后关系："
                + "、".join(unparsable)
            ),
            started=started,
        )
    if latest is None or latest <= send_date:
        return None

    lag_days = (latest - send_date).days
    if policy is None:
        return verdict_from_rule(
            record,
            RULE_R1_DIAGNOSIS_TIME_ORDER,
            views,
            VERDICT_UNDETERMINED,
            detail=(
                f"诊断时间 {latest.isoformat()} 晚于送检日期 {send_date.isoformat()}"
                f"（相差 {lag_days} 日）：院内口径规则表尚未声明允许的补录滞后窗，"
                "不猜，判不可判定交人工核对。"
            ),
            started=started,
        )

    if lag_days <= policy.max_days_after_send:
        return None
    return verdict_from_rule(
        record,
        RuleSpec(
            rule_id=policy.policy_id,
            element=rule.element,
            operator="诊断时间 vs 送检日期 允许窗",
            basis_ref=policy.basis_ref,
            rule_version=policy.rule_version,
            title="诊断时间与送检日期的先后关系",
        ),
        views,
        policy.verdict,
        detail=(
            f"诊断时间 {latest.isoformat()} 晚于送检日期 {send_date.isoformat()}"
            f"（相差 {lag_days} 日），超出口径规则表允许的 {policy.max_days_after_send} 日。"
            + (policy.note or "")
        ),
        conflict=[
            f"诊断时间实际取值: {latest.isoformat()}",
            f"送检日期实际取值: {send_date.isoformat()}",
            f"口径允许窗: 送检日期后 {policy.max_days_after_send} 日内",
        ],
        started=started,
    )


# ---------------------------------------------------------------------------
# 检查器注册
# ---------------------------------------------------------------------------


class DiagnosisChecker(ElementChecker):
    """诊断要素检查器（附录 A.2.1 疾病诊断 + 附录 A.2.2 感染诊断）。"""

    element = ELEMENT_DIAGNOSIS
    name = "diagnosis-element"
    description = (
        "判疾病诊断是否齐备、感染诊断与疾病诊断是否对得上、"
        "感染与原发疾病的关系取值是否在附录 A.2.2 的 4 值域内"
    )
    basis_ref = DIAGNOSIS_BASIS_REF
    source_views = ("HIS_诊断视图",)
    inputs = {
        "diagnosis": InputField(
            name="diagnosis",
            type="array",
            description=(
                "疾病诊断与感染诊断条目列表 "
                "[{name, code, time, dept, category}]；"
                "category=感染诊断 的条目算感染诊断，其余算疾病诊断"
            ),
            required=True,
        ),
        "infection_relation": InputField(
            name="infection_relation",
            type="string",
            description="感染与原发疾病的关系（附录 A.2.2，4 值域）",
            enum=INFECTION_RELATION_VALUES,
        ),
        "culture_send_date": InputField(
            name="culture_send_date",
            type="date",
            description="送检日期（诊断时间序的核对基准）",
        ),
    }

    def check(self, record: CaseRecord, source_views: Sequence[str] | None = None) -> Verdict:
        return check_diagnosis(record, source_views=tuple(source_views or self.source_views))


REGISTRY.register(DiagnosisChecker())


def get_checker() -> DiagnosisChecker:
    """取已注册的诊断要素检查器。"""

    return REGISTRY.get(ELEMENT_DIAGNOSIS)  # type: ignore[return-value]
