"""抗菌药物要素检查器（WS/T 312—2023 §6.3.5）。

**这个要素管什么**：§6.3.5 原文只有一句——「收集和登记患者基本资料、医院感染
信息、相关风险因素、病原菌的药物敏感试验结果和**抗菌药物的使用情况**」。附录
A.2.1 / A.2.2 的最小数据量里**没有**抗菌药物这一栏，但 §6.3.5 把它列为必收
项：院感科做漏报筛查时，「这个病人用了抗菌药物没有、用了多久」是**必答项**——
不查抗菌药物使用情况的监测表，等于把「用药史」这一维度整块漏掉。

**判定算子（按优先级，先到先得）**：

============================  ==========================================  ==========
条件                          结论                                        依据
============================  ==========================================  ==========
主键不可派生                  ``undetermined``（挂起，不猜、不合并）        附录 A.1
要素分散跨科室                ``undetermined``（不跨科室借用）              附录 A.3.5
来源未取到（``None``）        ``undetermined``（不判缺失）                  附录 A.3.5
医嘱列表为空（``[]``）        口径已声明「空集合 = 该次住院未开具」        §6.3.5
                              → ``complete``；口径未声明 → ``undetermined``
状态位缺失（无 ``status``）   ``undetermined``（**停嘱与未开不可区分**）    §6.3.5
状态位取值不在院内词表内      ``undetermined``（口径未定义该取值语义）      §6.3.5
状态位与起止时间互相印证不符  ``conflict``（列异常医嘱名与时间）            §6.3.5
停嘱时间早于开嘱时间          ``conflict``（时间倒挂）                      §6.3.5
用药时间与感染日期越窗        口径已声明 → ``conflict``；未声明 → 不触发    §6.3.5
其余                          ``complete``（**信息取到了**，不是「用过药」）  §6.3.5
============================  ==========================================  ==========

**四处刻意的不猜**：

1. **停嘱与未开必须由视图区分**：抗菌药物医嘱视图有的只给一张药名列表（无状态
   位），有的给「已开未停 / 已停 / 未开具」三态。**只有一张药名列表时**，本产品
   分不清「这条医嘱已经停了」与「这条医嘱根本就没开」——前者是本次感染的用药，
   后者是干扰项；判 ``complete`` 等于替院感科认领了「用药情况已核清」，判
   ``missing`` 等于凭空造出一个不存在的缺口。只能判 ``undetermined``，并在结论
   里写明「停嘱与未开不可区分」，由院感科人工核。
2. **「要素齐备」指的是「信息取到了」，不是「用过药」**：§6.3.5 收的是「抗菌
   药物的**使用情况**」，但本要素的齐备性判的是**这条信息有没有取到**。本次
   住院确实没开过抗菌药物（视图明确这么说），同样是 ``complete``——没有缺口，
   不该进退回补录队列。反过来，**空列表不等于「没开过药」**：视图语义没声明时，
   空列表一律判 ``undetermined``。
3. **状态位与起止时间互相印证**：视图给了状态位却和起止时间打架（说「已停」却
   没有停嘱时间、说「已开未停」却填了停嘱时间、说了开嘱却没有开嘱时间），
   判 ``conflict`` 并逐条列出异常医嘱——这是「两处打架」，必须人工定以哪边
   为准。注意：**「已开未停」且停嘱时间为空是正常的**，不是缺失。
4. **用药时间是否跨越感染日期，由口径规则表声明**：附录 A.2.2 把「感染日期」
   列进最小数据量，却**没定义**它取送检日、回报日还是采集日（见 spec.md
   「判不了的清单」）。基准定不下来时无法判断用药是否对得上本次感染，这条算子
   在本轮**不触发**——把每条医嘱都降级成不可判定，会让抗菌药物要素彻底失去
   筛选能力，那是把「口径待确认」误报成「证据不足」。

**与源产品的对应关系**：源产品对工具入参做**声明式白名单校验**
（``tools.py`` 的 ``Tool.validate_arguments``：入参取值必须落在声明的授权类型
白名单内，越界即报错而不是静默通过）与**注册期校验**（``tools.py`` 的
``__init_subclass__ → validate_after_init``：写错的工具在注册时就报错）。本轮把
这两条纪律落到业务语义上——状态位词表**白名单化**：取值不在院内已声明的词表内
即显式报出（口径未定义该取值的语义 → ``undetermined``），并且**状态位与时间
字段互相印证**：自相矛盾即 ``conflict``，绝不静默通过。

**模块边界**：本模块只依赖 ``registry`` / ``rule_spec`` / ``guards`` / ``verdict``，
不 import ``checkers.rules``（避免与规则表互相 import 成环）。``checkers/rules.py``
保留 ``check_antibiotic`` 这个名字做转发，既有引用不用改。
"""

from __future__ import annotations

import datetime as dt
import time
from dataclasses import dataclass
from typing import Any, Sequence

from ..normalize import CaseRecord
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
    ELEMENT_ANTIBIOTIC,
    INFECTION_DATE_BASIS_FIELDS,
    RULE_R3_INPATIENT_UNIT,
    RULE_R4_ANTIBIOTIC,
    RULE_R4_ANTIBIOTIC_APPLICABILITY,
    RULE_R4_ANTIBIOTIC_STATUS,
    RULE_R4_ANTIBIOTIC_TIME_ORDER,
    RuleSpec,
)
from .verdict import (
    RULE_VERSION,
    VERDICT_COMPLETE,
    VERDICT_CONFLICT,
    VERDICT_UNDETERMINED,
    Verdict,
)

# ---------------------------------------------------------------------------
# 值域与依据
# ---------------------------------------------------------------------------

#: §6.3.5 的依据条款号（结论里逐条带出来）
ANTIBIOTIC_BASIS_REF = "WS/T 312—2023 §6.3.5"

#: 抗菌药物医嘱**状态位词表**（**院内口径**，不是标准原文）
#:
#: §6.3.5 只说要收集「抗菌药物的使用情况」，**没有枚举状态位取值**——状态位
#: 的词表是院内视图自己的约定（见 ``tests/samples/视图导出快照/
#: HIS_抗菌药物医嘱视图.csv`` 的「医嘱状态」列）。三个取值分别对应三种事实：
#:
#: * ``已开未停`` —— 医嘱已开具且尚未停嘱（本次住院正在用）
#: * ``已停`` —— 医嘱已停嘱（用过了，疗程已结束）
#: * ``未开具`` —— 未开具（本产品主要用它做自检：视图自己声称「没开」时，
#:   就不该同时给出起止时间）
#:
#: 取值落在词表外 → **不猜**它对应哪一种 → 判 ``undetermined``（口径未定义
#: 该取值的语义），而不是 ``conflict``：状态位词表是院内约定而非标准原文，
#: 词表外取值属于「口径未定义」，不是「两处打架」。
ANTIBIOTIC_STATUS_VALUES: tuple[str, ...] = (
    "已开未停",
    "已停",
    "未开具",
)

#: 已开具且未停嘱（本次住院正在用）
ANTIBIOTIC_STATUS_ACTIVE = "已开未停"

#: 已停嘱（用过了，疗程已结束）
ANTIBIOTIC_STATUS_STOPPED = "已停"

#: 未开具
ANTIBIOTIC_STATUS_NOT_ORDERED = "未开具"


# ---------------------------------------------------------------------------
# 口径规则表里的三条声明
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AntibioticApplicabilityPolicy:
    """口径规则表里的**抗菌药物要素适用性**声明。

    声明抗菌药物医嘱视图返回空列表时该判什么：

    * ``empty_view_means_no_order=True`` —— 院内已确认「空列表 = 该次住院未开具
      抗菌药物」，此时**要素齐备**（该次住院没用过药，这条信息是齐的，没有缺口），
      结论判 ``complete``；
    * ``empty_view_means_no_order=False`` —— 院内已确认空列表**不等于**未开具
      （例如视图只收录部分科室的医嘱），空列表仍然不可判读 → ``undetermined``。

    **本轮口径规则表里这一条尚未由院感科填写**，因此
    :data:`ANTIBIOTIC_APPLICABILITY_POLICY` 为 ``None``——「未声明」，代码据此
    判 ``undetermined``（不猜是不是没开过药）。院感科把口径填上之后，同一处
    代码按声明改判，**不改判定逻辑**。
    """

    policy_id: str
    empty_view_means_no_order: bool
    verdict_when_not_applicable: str = VERDICT_COMPLETE
    basis_ref: str = ANTIBIOTIC_BASIS_REF
    rule_version: str = RULE_VERSION
    note: str = ""
    confirmed: bool = True


#: 院内口径**未声明**抗菌药物要素适用性（本轮默认）→ 空列表判不可判定
ANTIBIOTIC_APPLICABILITY_POLICY: AntibioticApplicabilityPolicy | None = None


@dataclass(frozen=True)
class AntibioticStatusPolicy:
    """口径规则表里的**医嘱状态位语义**声明。

    声明两件事：

    * ``known_status_values`` —— 院内视图的状态位词表（本产品默认按
      :data:`ANTIBIOTIC_STATUS_VALUES` 三值判定；院内若另有一套词表，改这一处
      即可，**不改判定逻辑**）；
    * ``distinguishes_stopped_from_unordered`` —— 该视图能否区分「已停」与
      「未开具」。**分不清就等于没状态位**：此时即便 ``status`` 列有值，也判
      ``undetermined``（停嘱与未开不可区分）。

    本轮默认实例 :data:`ANTIBIOTIC_STATUS_POLICY` 按院内视图导出快照的
    「医嘱状态」列取值声明（三态可区分），因此状态位齐备的医嘱判 ``complete``。
    """

    policy_id: str
    known_status_values: tuple[str, ...] = ANTIBIOTIC_STATUS_VALUES
    distinguishes_stopped_from_unordered: bool = True
    basis_ref: str = ANTIBIOTIC_BASIS_REF
    rule_version: str = RULE_VERSION
    note: str = ""
    confirmed: bool = True


#: 院内视图状态位语义声明（三态可区分；与视图导出快照一致）
ANTIBIOTIC_STATUS_POLICY = AntibioticStatusPolicy(
    policy_id="R4-ANTIBIOTIC-STATUS",
    known_status_values=ANTIBIOTIC_STATUS_VALUES,
    distinguishes_stopped_from_unordered=True,
    note="院内视图「医嘱状态」列取三态：已开未停 / 已停 / 未开具",
)


@dataclass(frozen=True)
class AntibioticTimeWindowPolicy:
    """口径规则表里的**用药时间 vs 感染日期允许窗**声明。

    声明三件事：哪一天算感染日期（``infection_date_basis``，取值见
    :data:`infection_scan.checkers.rule_spec.INFECTION_DATE_BASIS_FIELDS`）、
    用药起始最多可以早于感染日期多少天（``max_days_before_infection``）、
    越窗后判什么（``verdict``）。

    **``max_days_before_infection`` 允许为 ``None``** —— 表示「基准已知（哪一天
    算感染日期已定），但允许窗还没定」。这时「用药起始早于感染日期、但疗程
    仍覆盖感染日期」判 ``undetermined``：方向说不清，但差多少算异常还没有
    院内口径，不猜一个窗。

    **本轮口径规则表里这一条尚未由院感科填写**，因此
    :data:`ANTIBIOTIC_TIME_WINDOW_POLICY` 为 ``None``——连比较基准都定不下来
    （标准未定义感染日期取哪一天），无法判断是否越窗，这条算子**不触发**：
    把每条医嘱都降级成不可判定，会让抗菌药物要素彻底失去筛选能力，那是把
    「口径待确认」误报成「证据不足」。院感科把基准与窗填上之后，同一处代码
    按声明核对，**不改判定逻辑**。
    """

    policy_id: str
    infection_date_basis: str
    max_days_before_infection: int | None = None
    verdict: str = VERDICT_CONFLICT
    basis_ref: str = ANTIBIOTIC_BASIS_REF
    rule_version: str = RULE_VERSION
    note: str = ""
    confirmed: bool = True

    def __post_init__(self) -> None:
        if self.infection_date_basis not in INFECTION_DATE_BASIS_FIELDS:
            raise ValueError(
                f"感染日期基准非法：{self.infection_date_basis!r} 不在 "
                f"{tuple(INFECTION_DATE_BASIS_FIELDS)} 内"
            )


#: 院内口径**未声明**用药时间允许窗（本轮默认）→ 时间窗算子不触发
ANTIBIOTIC_TIME_WINDOW_POLICY: AntibioticTimeWindowPolicy | None = None


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------


def _is_blank(value: Any) -> bool:
    """取值是否「等于没填」：``None`` 或纯空白字符串。"""

    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    return False


def _order_status(entry: dict[str, Any]) -> str:
    """取医嘱状态位原文（**不归一、不猜**）。"""

    return text_value(entry.get("status"))


def _order_name(entry: dict[str, Any]) -> str:
    """取药名（空则给个占位名，便于结论里点名到这条医嘱）。"""

    return text_value(entry.get("name")) or "(未填药名)"


def _resolve_infection_date(record: CaseRecord, basis: str) -> dt.date | None:
    """按口径声明的基准取感染日期；取不到返回 ``None``（不猜）。"""

    field = INFECTION_DATE_BASIS_FIELDS.get(basis)
    if field is None:
        return None
    value = getattr(record, field, None)
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    return None


# ---------------------------------------------------------------------------
# 判定
# ---------------------------------------------------------------------------


def check_antibiotic(
    record: CaseRecord,
    *,
    source_views: Sequence[str],
    rule: RuleSpec = RULE_R4_ANTIBIOTIC,
    applicability_policy: AntibioticApplicabilityPolicy | None = ANTIBIOTIC_APPLICABILITY_POLICY,
    status_policy: AntibioticStatusPolicy | None = ANTIBIOTIC_STATUS_POLICY,
    time_window_policy: AntibioticTimeWindowPolicy | None = ANTIBIOTIC_TIME_WINDOW_POLICY,
) -> Verdict:
    """抗菌药物要素检查器（§6.3.5「收集……抗菌药物的使用情况」）。

    判定算子的顺序与理由见模块 docstring 的表格。要点：

    * **冲突优先于缺失**：状态位与时间字段互相矛盾是「两处打架」，必须先定
      以哪边为准；信息没取齐可以在人工核对时顺手补上。
    * **证据不足一律 ``undetermined``**：来源未取到、主键不可派生、状态位缺失、
      状态位取值口径未定义、口径未声明的适用性与时间窗，都不猜。
    * **「齐备」判的是信息取到了，不是「用过药」**：本次住院确实没开过药
      （视图明确这么说）同样是 ``complete``。
    """

    started = time.perf_counter()
    views = tuple(source_views)

    guard = primary_key_guard(
        record,
        RULE_R3_INPATIENT_UNIT,
        views,
        started,
        element=ELEMENT_ANTIBIOTIC,
    )
    if guard is not None:
        return guard

    guard = cross_dept_guard(record, rule, views, record.antibiotic_order, started)
    if guard is not None:
        return guard

    guard = not_retrieved_guard(
        record, rule, views, "抗菌药物", record.antibiotic_order, started
    )
    if guard is not None:
        return guard

    # —— 适用性：抗菌药物医嘱视图空列表（取到了，但里面没有医嘱）——
    if not record.antibiotic_order:
        if applicability_policy is None:
            return verdict_from_rule(
                record,
                RULE_R4_ANTIBIOTIC_APPLICABILITY,
                views,
                VERDICT_UNDETERMINED,
                detail=(
                    "抗菌药物医嘱列表为空：无法区分「该次住院未开具抗菌药物」与"
                    "「医嘱视图未取到」，不按未用药采信。"
                ),
                started=started,
            )
        if applicability_policy.empty_view_means_no_order:
            return verdict_from_rule(
                record,
                RuleSpec(
                    rule_id=applicability_policy.policy_id,
                    element=ELEMENT_ANTIBIOTIC,
                    operator="抗菌药物要素适用性（视图空列表语义）",
                    basis_ref=applicability_policy.basis_ref,
                    rule_version=applicability_policy.rule_version,
                    title="抗菌药物视图空列表 = 该次住院未开具抗菌药物",
                ),
                views,
                applicability_policy.verdict_when_not_applicable,
                detail=(
                    "该次住院未开具抗菌药物：使用情况已核清，抗菌药物要素无缺口。"
                    + (applicability_policy.note or "")
                ),
                started=started,
            )
        return verdict_from_rule(
            record,
            RuleSpec(
                rule_id=applicability_policy.policy_id,
                element=ELEMENT_ANTIBIOTIC,
                operator="抗菌药物要素适用性（视图空列表语义）",
                basis_ref=applicability_policy.basis_ref,
                rule_version=applicability_policy.rule_version,
                title="抗菌药物视图空列表不等于未开具",
            ),
            views,
            VERDICT_UNDETERMINED,
            detail=(
                "抗菌药物医嘱列表为空，但院内口径声明空列表不等于「该次住院未开具"
                "抗菌药物」，无法判断使用情况，不判缺失也不判齐备。"
                + (applicability_policy.note or "")
            ),
            started=started,
        )

    # —— 状态位：没有状态位 = 停嘱与未开不可区分 ——
    without_status = [
        _order_name(entry)
        for entry in record.antibiotic_order
        if _is_blank(_order_status(entry))
    ]
    if without_status:
        return verdict_from_rule(
            record,
            RULE_R4_ANTIBIOTIC_STATUS,
            views,
            VERDICT_UNDETERMINED,
            detail=(
                "医嘱视图无状态位：无法区分「已开未停」与「已停」，更无法区分"
                "「停嘱」与「未开具」，抗菌药物使用情况不可判读。缺状态位的医嘱："
                + "、".join(without_status)
            ),
            started=started,
        )

    # —— 状态位：取值不在院内词表内 → 口径未定义该取值的语义，不猜 ——
    known_statuses = (
        status_policy.known_status_values if status_policy is not None else ANTIBIOTIC_STATUS_VALUES
    )
    unknown_status = [
        f"{_order_name(entry)}（状态位 {status}）"
        for entry in record.antibiotic_order
        for status in [_order_status(entry)]
        if status and status not in known_statuses
    ]
    if unknown_status:
        return verdict_from_rule(
            record,
            RULE_R4_ANTIBIOTIC_STATUS,
            views,
            VERDICT_UNDETERMINED,
            detail=(
                "状态位取值不在院内已声明的词表内，无法判断它对应「已开未停 / "
                "已停 / 未开具」中的哪一种，抗菌药物使用情况不可判读（口径未定义，"
                "不猜）。词表外状态位："
                + "、".join(unknown_status)
            ),
            started=started,
        )

    # —— 状态位语义声明：视图分不清「已停」与「未开具」→ 与没有状态位等价 ——
    if status_policy is not None and not status_policy.distinguishes_stopped_from_unordered:
        return verdict_from_rule(
            record,
            RuleSpec(
                rule_id=status_policy.policy_id,
                element=ELEMENT_ANTIBIOTIC,
                operator="状态位语义声明（视图能否区分停嘱与未开）",
                basis_ref=status_policy.basis_ref,
                rule_version=status_policy.rule_version,
                title="视图分不清「已停」与「未开具」",
            ),
            views,
            VERDICT_UNDETERMINED,
            detail=(
                "院内口径声明该视图分不清「已停」与「未开具」，即使状态位有值，"
                "抗菌药物使用情况仍不可判读。"
                + (status_policy.note or "")
            ),
            started=started,
        )

    # —— 冲突：状态位与起止时间互相印证不符 ——
    inconsistency = _status_time_inconsistency(record.antibiotic_order)
    if inconsistency:
        return verdict_from_rule(
            record,
            RULE_R4_ANTIBIOTIC_STATUS,
            views,
            VERDICT_CONFLICT,
            detail=(
                "医嘱状态位与起止时间互相矛盾，需人工定以哪边为准"
                "（不替院感科选边）。"
            ),
            conflict=inconsistency,
            started=started,
        )

    # —— 冲突：停嘱时间早于开嘱时间（时间倒挂）——
    reversed_time = _reversed_time_detail(record.antibiotic_order)
    if reversed_time:
        return verdict_from_rule(
            record,
            RULE_R4_ANTIBIOTIC_STATUS,
            views,
            VERDICT_CONFLICT,
            detail="抗菌药物医嘱起止时间倒挂。",
            conflict=reversed_time,
            started=started,
        )

    # —— 时间窗：用药时间 vs 感染日期（口径未声明则不触发）——
    time_verdict = _check_time_window(record, views, rule, time_window_policy, started)
    if time_verdict is not None:
        return time_verdict

    return verdict_from_rule(
        record,
        rule,
        views,
        VERDICT_COMPLETE,
        detail=(
            "抗菌药物医嘱可取且带状态位：停嘱与未开可区分，"
            "使用情况已核清（要素齐备指的是「信息取到了」，不是「用过药」）"
        ),
        started=started,
    )


def _status_time_inconsistency(entries: Sequence[dict[str, Any]]) -> list[str]:
    """状态位与起止时间**互相印证**不成立的条目。

    逐条核对：

    * 状态位「已开未停」却填了停嘱时间 —— 自相矛盾（还没停怎么会有停嘱时间）；
    * 状态位「已停」却没有停嘱时间 —— 自相矛盾（停了却没停嘱时间）；
    * 状态位「已开未停 / 已停」却没有开嘱时间 —— 自相矛盾（开了却没开嘱时间）；
    * 状态位「未开具」却给了起止时间 —— 自相矛盾（没开哪来的疗程）。

    注意**「已开未停」且停嘱时间为空是正常的**，不算矛盾：未停嘱本来就没有
    停嘱时间。
    """

    problems: list[str] = []
    for entry in entries:
        name = _order_name(entry)
        status = _order_status(entry)
        start = text_value(entry.get("start"))
        stop = text_value(entry.get("stop"))
        if status == ANTIBIOTIC_STATUS_ACTIVE and stop:
            problems.append(
                f"{name}: 状态位「已开未停」却有停嘱时间 {stop}（未停嘱不应有停嘱时间）"
            )
        elif status == ANTIBIOTIC_STATUS_STOPPED and not stop:
            problems.append(f"{name}: 状态位「已停」却没有停嘱时间")
        elif status == ANTIBIOTIC_STATUS_NOT_ORDERED and (start or stop):
            problems.append(
                f"{name}: 状态位「未开具」却有起止时间（开嘱 {start or '空'} / "
                f"停嘱 {stop or '空'}）"
            )
        elif status in (ANTIBIOTIC_STATUS_ACTIVE, ANTIBIOTIC_STATUS_STOPPED) and not start:
            problems.append(f"{name}: 状态位「{status}」却没有开嘱时间")
    return problems


def _reversed_time_detail(entries: Sequence[dict[str, Any]]) -> list[str]:
    """停嘱时间早于开嘱时间（时间倒挂）的条目。

    起止时间**都解析不出来**时不在这里报——那属于「时间字段读不出来」，
    由状态位与起止时间的一致性核对负责（缺时间即矛盾）。可解析但倒挂的，
    是真正的时间序矛盾 → ``conflict``。
    """

    problems: list[str] = []
    for entry in entries:
        start = parse_date_text(entry.get("start"))
        stop = parse_date_text(entry.get("stop"))
        if start and stop and stop < start:
            problems.append(
                f"{_order_name(entry)}: 停嘱 {stop.isoformat()} 早于开嘱 {start.isoformat()}"
            )
    return problems


def _check_time_window(
    record: CaseRecord,
    views: Sequence[str],
    rule: RuleSpec,
    policy: AntibioticTimeWindowPolicy | None,
    started: float,
) -> Verdict | None:
    """用药时间与感染日期的先后关系核对。

    * 口径**未声明**（``policy is None``）→ 本算子**不触发**：连「哪一天算
      感染日期」都没定（附录 A.2.2 只列了字段，没定义取值），无法判断用药是否
      对得上本次感染；把每条医嘱降级成不可判定会让该要素失去筛选能力。
    * 口径已声明基准与允许窗 → 用药起始早于感染日期超过允许天数 → 按声明判；
      整个用药疗程在感染日期之前就已结束 → 方向矛盾（用药疗程与本次感染无关）
      → 按声明判；
    * 口径只声明了基准、允许窗未声明 → 「疗程整体早于感染日期」这个方向矛盾
      仍可判（用药疗程在感染之前就结束了，与本次感染对不上）；「提前若干天算
      异常」判 ``undetermined``（不猜一个窗）。
    """

    if policy is None:
        return None

    infection_date = _resolve_infection_date(record, policy.infection_date_basis)
    if infection_date is None:
        # 基准日期取不到 → 无从核对；这一项不属抗菌药物要素的齐备性。
        return None

    conflict_items: list[str] = []
    undetermined_items: list[str] = []
    for entry in record.antibiotic_order:
        name = _order_name(entry)
        start = parse_date_text(entry.get("start"))
        stop = parse_date_text(entry.get("stop"))
        if start is None:
            continue
        if start > infection_date:
            # 用药晚于感染日期：治疗后用药是正常情形，不判。
            continue
        deviation = (infection_date - start).days
        if stop is not None and stop < infection_date:
            conflict_items.append(
                f"{name}: 用药疗程 {start.isoformat()} ~ {stop.isoformat()} 整体早于"
                f"{policy.infection_date_basis} {infection_date.isoformat()}"
                "（疗程在感染之前就结束了，与本次感染对不上）"
            )
            continue
        if policy.max_days_before_infection is None:
            undetermined_items.append(
                f"{name}: 用药起始 {start.isoformat()} 早于"
                f"{policy.infection_date_basis} {infection_date.isoformat()}"
                f"（相差 {deviation} 日），院内口径尚未声明允许的提前天数，不猜一个窗"
            )
        elif deviation > policy.max_days_before_infection:
            conflict_items.append(
                f"{name}: 用药起始 {start.isoformat()} 早于"
                f"{policy.infection_date_basis} {infection_date.isoformat()}"
                f"（相差 {deviation} 日），超出口径允许的 "
                f"{policy.max_days_before_infection} 日"
            )

    if undetermined_items:
        return verdict_from_rule(
            record,
            RULE_R4_ANTIBIOTIC_TIME_ORDER,
            views,
            VERDICT_UNDETERMINED,
            detail=(
                "用药起始时间与感染日期的先后关系超出院内口径允许窗，但院内口径"
                "规则表尚未声明允许的提前天数，不猜一个窗，判不可判定交人工核对。"
            ),
            conflict=undetermined_items,
            started=started,
        )

    if conflict_items:
        return verdict_from_rule(
            record,
            RuleSpec(
                rule_id=policy.policy_id,
                element=rule.element,
                operator="用药时间 vs 感染日期 允许窗",
                basis_ref=policy.basis_ref,
                rule_version=policy.rule_version,
                title="用药时间与感染日期的先后关系",
            ),
            views,
            policy.verdict,
            detail=(
                "用药时间与感染日期的先后关系不在院内口径允许窗内："
                + (policy.note or "")
            ),
            conflict=conflict_items,
            started=started,
        )

    return None


# ---------------------------------------------------------------------------
# 检查器注册
# ---------------------------------------------------------------------------


class AntibioticChecker(ElementChecker):
    """抗菌药物要素检查器（§6.3.5「抗菌药物的使用情况」）。"""

    element = ELEMENT_ANTIBIOTIC
    name = "antibiotic-element"
    description = (
        "判抗菌药物医嘱是否可取、停嘱与未开是否可区分（§6.3.5）；"
        "状态位与起止时间互相矛盾即显式报冲突"
    )
    basis_ref = ANTIBIOTIC_BASIS_REF
    source_views = ("HIS_抗菌药物医嘱视图",)
    inputs = {
        "antibiotic_order": InputField(
            name="antibiotic_order",
            type="array",
            description=(
                "抗菌药物医嘱列表 [{name, start, stop, status, dept}]；"
                "status ∈ 已开未停 / 已停 / 未开具（院内口径词表）"
            ),
            required=True,
        ),
    }

    def check(self, record: CaseRecord, source_views: Sequence[str] | None = None) -> Verdict:
        return check_antibiotic(record, source_views=tuple(source_views or self.source_views))


REGISTRY.register(AntibioticChecker())


def get_checker() -> AntibioticChecker:
    """取已注册的抗菌药物要素检查器。"""

    return REGISTRY.get(ELEMENT_ANTIBIOTIC)  # type: ignore[return-value]
