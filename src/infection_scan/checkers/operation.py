"""手术要素检查器（WS/T 312—2023 附录 A.2.1「切口类型」）。

**这个要素管什么**：附录 A.2.1「基本情况」里与手术有关的字段是**切口类型**，
原文列了四个取值——**清洁切口、清洁－污染切口、污染切口、感染切口**。院感科做
漏报筛查时，手术要素只在**本次住院有手术**时才成为必需要素；没有手术的住院，
手术要素**不适用**，不能报成「缺手术记录」——那会把一大片根本没做手术的病例
推进「退回补录」的队列里去。

**判定算子（按优先级，先到先得）**：

============================  ==========================================  ==========
条件                          结论                                        依据
============================  ==========================================  ==========
主键不可派生                  ``undetermined``（挂起，不猜、不合并）        附录 A.1
要素分散跨科室                ``undetermined``（不跨科室借用）              附录 A.3.5
来源未取到（``None``）        ``undetermined``（不判缺失）                  附录 A.3.5
手术视图空集合                口径已声明 → ``complete``（要素不适用）      附录 A.2.1
                              口径未声明 → ``undetermined``（不猜）
切口类型取值越出 4 值域      ``conflict``（列实际取值 + 允许值域）        附录 A.2.1
有手术记录但切口类型为空      ``missing``（列缺「切口类型」）                附录 A.2.1
手术时间与感染日期越窗        口径已声明 → ``conflict``；未声明 → ``undetermined``  附录 A.2.1
其余                          ``complete``                                  附录 A.2.1
============================  ==========================================  ==========

**三处刻意的不猜**：

1. **无手术不判缺失**：手术要素只���「本次住院有手术」时才必填。院内视图返回
   空集合，究竟是「这次住院没做手术」还是「手术视图压根没取到」，得由**院内
   口径规则表**声明（见 :class:`OperationApplicabilityPolicy`）；口径未声明
   时一律判 ``undetermined``——既不判缺失（会把没做手术的病例推进补录队列），
   也不判齐备（那是替院感科认领了「确实没做手术」这个事实）。
2. **切口类型越界不替院感科归类**：回报单上写「Ⅱ类切口」「深部切口」时，本
   产品**不猜**它对应附录 A.2.1 的哪一类（临床上的 Ⅱ 类 ≈ 清洁－污染切口，
   但那是院内映射口径，不是标准原文），只报 ``conflict`` 并列出实际取值与
   附录 A.2.1 的允许值域，由院感科人工归位。
3. **手术时间与感染日期的先后关系，窗���没声明就不核对**：见
   :class:`OperationTimeWindowPolicy` 的说明——连「哪一天算感染日期」在标准里
   都没定义（见 spec.md「判不了的清单」），基准定不下来时无法判断是否越窗。

**与源产品的对应关系**：源产品对工具入参做**声明式白名单校验**
（``tools.py`` 的 ``Tool.validate_arguments``：入参取值必须落在声明的授权类型
白名单内，越界即报错而不是静默通过）。本轮把这条纪律落到业务语义上——切口类
型的 4 值白名单化：**越出附录 A.2.1 的 4 值域即显式报冲突**，并把实际取值与
允许值域一并列出来，绝不静默通过、也绝不替院感科归类。

**模块边界**：本模块只依赖 ``registry`` / ``rule_spec`` / ``guards`` / ``verdict``，
不 import ``checkers.rules``（避免与规则表互相 import 成环）。``checkers/rules.py``
保留 ``check_operation`` 这个名字做转发，既有引用不用改。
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
    ELEMENT_OPERATION,
    INFECTION_DATE_BASIS_FIELDS,
    RULE_R1_BASIC_CASE,
    RULE_R1_OPERATION_APPLICABILITY,
    RULE_R1_OPERATION_INCISION_TYPE,
    RULE_R1_OPERATION_TIME_ORDER,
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
# 值域与字段口径
# ---------------------------------------------------------------------------

#: 切口类型值域（附录 A.2.1 原文，**4 值**）
#:
#: 附录 A.2.1 原文：「切口类型（清洁切口、清洁－污染切口、污染切口、
#: 感染切口）」——逐字照录，**四值**。中间那个是**全角减号** ``－``
#: （U+FF0D），不是连字符；写成半角 ``-`` 会把院内回报单上的合法取值判成
#: 冲突，这是值域抄写最容易踩的一个坑。
INCISION_TYPE_VALUES: tuple[str, ...] = (
    "清洁切口",
    "清洁－污染切口",
    "污染切口",
    "感染切口",
)

#: 切口类型缺失时的缺失要素名（与金标准 ``expected_missing_elements`` 对齐）
INCISION_TYPE_MISSING_LABEL = "切口类型"

#: 附录 A.2.1 的依据条款号（结论里逐条带出来）
OPERATION_BASIS_REF = "WS/T 312—2023 附录 A.2.1"

#: 感染日期的可选基准（口径规则表声明「哪一天算感染日期」时只能取这些）
#:
#: 附录 A.2.2 把「感染日期」列进最小数据量，但**没定义**它取送检日、回报日
#: 还是采集日（见 spec.md「判不了的清单」）。本轮只认院内可取的两个基准；
#: 将来院内若把感染日期提成独立字段，在这张表里加一项即可。
#:
#: 这张表由手术要素与抗菌药物要素共用，真源在 ``checkers/rule_spec.py``；
#: 此处从那里导入并保留本模块的同名引用，既有引用不用改。


# ---------------------------------------------------------------------------
# 口径规则表里的两条声明
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OperationApplicabilityPolicy:
    """口径规则表里的**手术要素适用性**声明。

    声明手术视图返回空集合时该判什么：

    * ``empty_view_means_no_operation=True`` —— 院内已确认「手术视图空集合 =
      该次住院无手术」，此时手术要素**不适用**（本次住院没有手术，也就没有
      切口类型要填），结论判 ``complete``（该要素无缺口），**不得判 missing**；
    * ``empty_view_means_no_operation=False`` —— 院内已确认空集合**不等于**
      无手术（例如视图只收录部分手术），空集合仍然不可判读 → ``undetermined``。

    **本轮口径规则表里这一条尚未由院感科填写**（任务 id 9 的首批条目），
    因此 :data:`OPERATION_APPLICABILITY_POLICY` 为 ``None``——「未声明」，
    代码据此判 ``undetermined``（不猜是不是没做手术）。院感科把口径填上之后，
    同一处代码按声明改判，**不改判定逻辑**。
    """

    policy_id: str
    empty_view_means_no_operation: bool
    verdict_when_not_applicable: str = VERDICT_COMPLETE
    basis_ref: str = OPERATION_BASIS_REF
    rule_version: str = RULE_VERSION
    note: str = ""
    confirmed: bool = True


#: 院内口径**未声明**手术要素适用性（本轮默认）→ 手术视图空集合判不可判定
OPERATION_APPLICABILITY_POLICY: OperationApplicabilityPolicy | None = None


@dataclass(frozen=True)
class OperationTimeWindowPolicy:
    """口径规则表里的**手术时间 vs 感染日期允许窗**声明。

    声明三件事：哪一天算感染日期（``infection_date_basis``，取值见
    :data:`INFECTION_DATE_BASIS_FIELDS`）、手术时间最多可以早于感染日期多少天
    （``max_days_before_infection``）、越窗后判什么（``verdict``）。

    **``max_days_before_infection`` 允许为 ``None``** —— 表示「基准已知
    （哪一天算感染日期已定），但允许窗还没定」。这时手术时间晚于感染日期
    判 ``undetermined``：方向已经不对（切口类型不可能是本次感染的来源），
    但差多少算异常还没有院内口径，不猜一个窗。

    **本轮口径规则表里这一条尚未由院感科填写**，因此
    :data:`OPERATION_TIME_WINDOW_POLICY` 为 ``None``——连比较基准都定不下来
    （标准未定义感染日期取哪一天），无法判断是否越窗，这条算子**不触发**：
    把每条手术记录都降级成不可判定，会让手术要素彻底失去筛选能力，那是把
    「口径待确认」误报成「证据不足」。院感科把基准与窗填上之后，同一处代码
    按声明核对，**不改判定逻辑**。
    """

    policy_id: str
    infection_date_basis: str
    max_days_before_infection: int | None = None
    verdict: str = VERDICT_CONFLICT
    basis_ref: str = OPERATION_BASIS_REF
    rule_version: str = RULE_VERSION
    note: str = ""
    confirmed: bool = True

    def __post_init__(self) -> None:
        if self.infection_date_basis not in INFECTION_DATE_BASIS_FIELDS:
            raise ValueError(
                f"感染日期基准非法：{self.infection_date_basis!r} 不在 "
                f"{tuple(INFECTION_DATE_BASIS_FIELDS)} 内"
            )


#: 院内口径**未声明**手术时间允许窗（本轮默认）→ 时间序算子不触发
OPERATION_TIME_WINDOW_POLICY: OperationTimeWindowPolicy | None = None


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


def _incision_types(entries: Sequence[dict[str, Any]]) -> list[str]:
    """逐条取手术记录上的切口类型原文（**不归一、不猜**）。"""

    return [text_value(entry.get("incision_type")) for entry in entries]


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


def check_operation(
    record: CaseRecord,
    *,
    source_views: Sequence[str],
    rule: RuleSpec = RULE_R1_BASIC_CASE,
    applicability_policy: OperationApplicabilityPolicy | None = OPERATION_APPLICABILITY_POLICY,
    time_window_policy: OperationTimeWindowPolicy | None = OPERATION_TIME_WINDOW_POLICY,
) -> Verdict:
    """手术要素检查器（附录 A.2.1「切口类型」，4 值枚举）。

    判定算子的顺序与理由见模块 docstring 的表格。要点：

    * **冲突优先于缺失**：切口类型越出 4 值域是「两处打架」，必须先定以哪边
      为准；缺切口类型可以在人工核对时顺手补上。
    * **证据不足一律 ``undetermined``**：来源未取到、主键不可派生、口径未
      声明的适用性与时间窗，都不猜。
    """

    started = time.perf_counter()
    views = tuple(source_views)

    guard = primary_key_guard(
        record,
        RULE_R3_INPATIENT_UNIT,
        views,
        started,
        element=ELEMENT_OPERATION,
    )
    if guard is not None:
        return guard

    guard = cross_dept_guard(record, rule, views, record.operation, started)
    if guard is not None:
        return guard

    guard = not_retrieved_guard(record, rule, views, "手术", record.operation, started)
    if guard is not None:
        return guard

    # —— 适用性：手术视图空集合（取到了，但里面没有手术记录）——
    if not record.operation:
        if applicability_policy is None:
            return verdict_from_rule(
                record,
                RULE_R1_OPERATION_APPLICABILITY,
                views,
                VERDICT_UNDETERMINED,
                detail=(
                    "手术视图返回空集合：手术要素仅在本次住院有手术时才适用，"
                    "而院内口径规则表尚未声明「空集合 = 该次住院无手术」，"
                    "分不清「没做手术」与「没取到手术记录」，不判缺失也不判齐备。"
                ),
                started=started,
            )
        if applicability_policy.empty_view_means_no_operation:
            return verdict_from_rule(
                record,
                RuleSpec(
                    rule_id=applicability_policy.policy_id,
                    element=ELEMENT_OPERATION,
                    operator="手术要素适用性（视图空集合语义）",
                    basis_ref=applicability_policy.basis_ref,
                    rule_version=applicability_policy.rule_version,
                    title="手术视图空集合 = 该次住院无手术",
                ),
                views,
                applicability_policy.verdict_when_not_applicable,
                detail=(
                    "本次住院无手术记录，手术要素不适用（无缺口）。"
                    + (applicability_policy.note or "")
                ),
                started=started,
            )
        return verdict_from_rule(
            record,
            RuleSpec(
                rule_id=applicability_policy.policy_id,
                element=ELEMENT_OPERATION,
                operator="手术要素适用性（视图空集合语义）",
                basis_ref=applicability_policy.basis_ref,
                rule_version=applicability_policy.rule_version,
                title="手术视图空集合不等于无手术",
            ),
            views,
            VERDICT_UNDETERMINED,
            detail=(
                "手术视图返回空集合，但院内口径声明空集合不等于「该次住院无手术」，"
                "无法判断手术要素是否适用，不判缺失也不判齐备。"
                + (applicability_policy.note or "")
            ),
            started=started,
        )

    # —— 冲突：切口类型取值越出附录 A.2.1 的 4 值域 ——
    out_of_domain = [
        value
        for value in _incision_types(record.operation)
        if value and value not in INCISION_TYPE_VALUES
    ]
    if out_of_domain:
        conflict_items = [f"切口类型实际取值: {value}" for value in out_of_domain]
        conflict_items.append("附录 A.2.1 允许值域: " + " / ".join(INCISION_TYPE_VALUES))
        return verdict_from_rule(
            record,
            RULE_R1_OPERATION_INCISION_TYPE,
            views,
            VERDICT_CONFLICT,
            detail=(
                "切口类型取值不在附录 A.2.1 的 4 值域内（清洁切口 / 清洁－污染切口 / "
                "污染切口 / 感染切口），不猜它对应哪一类。"
            ),
            conflict=conflict_items,
            started=started,
        )

    # —— 缺失：有手术记录但切口类型为空（附录 A.2.1 必需要素）——
    if any(_is_blank(value) for value in _incision_types(record.operation)):
        return verdict_from_rule(
            record,
            RULE_R1_OPERATION_INCISION_TYPE,
            views,
            VERDICT_MISSING,
            detail="有手术记录但切口类型为空：附录 A.2.1 必需要素缺失",
            missing=[INCISION_TYPE_MISSING_LABEL],
            started=started,
        )

    # —— 时间序：手术时间 vs 感染日期（口径未声明则不触发）——
    time_verdict = _check_time_order(record, views, rule, time_window_policy, started)
    if time_verdict is not None:
        return time_verdict

    return verdict_from_rule(
        record,
        rule,
        views,
        VERDICT_COMPLETE,
        detail="手术要素齐备：切口类型在附录 A.2.1 的 4 值域内",
        started=started,
    )


def _check_time_order(
    record: CaseRecord,
    views: Sequence[str],
    rule: RuleSpec,
    policy: OperationTimeWindowPolicy | None,
    started: float,
) -> Verdict | None:
    """手术时间与感染日期的先后关系核对。

    * 口径**未声明**（``policy is None``）→ 本算子**不触发**：连「哪一天算
      感染日期」都没定（附录 A.2.2 只列了字段，没定义取值），无法判断是否
      越窗；把每条手术记录降级成不可判定会让该要素失去筛选能力。
    * 口径已声明基准与允许窗 → 手术时间晚于感染日期（方向矛盾：切口类型
      不可能是本次感染的来源）或早于感染日期超过允许天数 → 按声明判；
    * 口径只声明了基准、允许窗未声明 → 方向矛盾时判 ``undetermined``
      （不猜一个窗）；方向正常时不判。

    手术时间解析不出来（非空但不是合法日期）→ 无法核对时间序，判
    ``undetermined``：连时间序都核不了，不猜。
    """

    if policy is None:
        return None

    infection_date = _resolve_infection_date(record, policy.infection_date_basis)
    if infection_date is None:
        # 基准日期取不到 → 时间序无从核对；这一项不属手术要素的齐备性，
        # 交给培养要素判（送检日期缺失是培养要素的 missing）。
        return None

    unparsable: list[str] = []
    parsed: list[tuple[str, dt.date]] = []
    for entry in record.operation:
        name = text_value(entry.get("name")) or "(未填手术名)"
        raw = text_value(entry.get("time"))
        if not raw:
            unparsable.append(f"{name}（缺手术时间）")
            continue
        moment = parse_date_text(raw)
        if moment is None:
            unparsable.append(f"{name}（手术时间 {raw} 无法解析为日期）")
            continue
        parsed.append((name, moment))

    if not parsed:
        return verdict_from_rule(
            record,
            RULE_R1_OPERATION_TIME_ORDER,
            views,
            VERDICT_UNDETERMINED,
            detail=(
                "手术时间无法解析为日期，无法核对与感染日期的先后关系："
                + "、".join(unparsable)
            ),
            started=started,
        )

    conflict_items: list[str] = []
    undetermined_items: list[str] = []
    for name, moment in parsed:
        deviation = (infection_date - moment).days
        if policy.max_days_before_infection is None:
            # 允许窗未声明 → 一律不猜一个窗：方向矛盾（手术晚于感染日期）与
            # 提前天数不明都判不可判定，不擅自按冲突报。
            if deviation < 0:
                undetermined_items.append(
                    f"{name}: 手术时间 {moment.isoformat()} 晚于"
                    f"{policy.infection_date_basis} {infection_date.isoformat()}"
                    "（方向矛盾：切口类型不可能是本次感染的来源），"
                    "但院内口径尚未声明允许的提前天数，不猜一个窗"
                )
            else:
                undetermined_items.append(
                    f"{name}: 手术时间 {moment.isoformat()} 早于"
                    f"{policy.infection_date_basis} {infection_date.isoformat()} "
                    f"（相差 {deviation} 日），院内口径尚未声明允许的提前天数"
                )
        elif deviation < 0:
            conflict_items.append(
                f"{name}: 手术时间 {moment.isoformat()} 晚于"
                f"{policy.infection_date_basis} {infection_date.isoformat()}"
            )
        elif deviation > policy.max_days_before_infection:
            conflict_items.append(
                f"{name}: 手术时间 {moment.isoformat()} 早于"
                f"{policy.infection_date_basis} {infection_date.isoformat()} "
                f"（相差 {deviation} 日），超出口径允许的 "
                f"{policy.max_days_before_infection} 日"
            )

    if undetermined_items:
        return verdict_from_rule(
            record,
            RULE_R1_OPERATION_TIME_ORDER,
            views,
            VERDICT_UNDETERMINED,
            detail=(
                "手术时间与感染日期的先后关系超出院内口径允许窗，但院内口径规则表"
                "尚未声明允许的提前天数，不猜一个窗，判不可判定交人工核对。"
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
                operator="手术时间 vs 感染日期 允许窗",
                basis_ref=policy.basis_ref,
                rule_version=policy.rule_version,
                title="手术时间与感染日期的先后关系",
            ),
            views,
            policy.verdict,
            detail=(
                "手术时间与感染日期的先后关系不在院内口径允许窗内："
                + (policy.note or "")
            ),
            conflict=conflict_items,
            started=started,
        )

    return None


# ---------------------------------------------------------------------------
# 检查器注册
# ---------------------------------------------------------------------------


class OperationChecker(ElementChecker):
    """手术要素检查器（附录 A.2.1「切口类型」，4 值枚举）。"""

    element = ELEMENT_OPERATION
    name = "operation-element"
    description = (
        "判切口类型是否齐备且在附录 A.2.1 的 4 值域内；"
        "无手术时该要素不适用（不判缺失）"
    )
    basis_ref = OPERATION_BASIS_REF
    source_views = ("HIS_手术视图",)
    inputs = {
        "operation": InputField(
            name="operation",
            type="array",
            description=(
                "手术记录列表 [{name, code, time, incision_type, dept}]；"
                "incision_type ∈ 清洁切口 / 清洁－污染切口 / 污染切口 / 感染切口"
            ),
            required=True,
        ),
    }

    def check(self, record: CaseRecord, source_views: Sequence[str] | None = None) -> Verdict:
        return check_operation(record, source_views=tuple(source_views or self.source_views))


REGISTRY.register(OperationChecker())


def get_checker() -> OperationChecker:
    """取已注册的手术要素检查器。"""

    return REGISTRY.get(ELEMENT_OPERATION)  # type: ignore[return-value]
