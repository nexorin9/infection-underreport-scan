"""体温要素检查器（WS/T 312—2023 附录 A.2.2「相关风险因素」的采集来源 +
附录 A.3.5「医院感染信息的来源」）。

**这个要素管什么**：附录 A.2.2 把「医院感染风险因素」列进最小数据量，但**没有**
把体温单单列成一栏——体温是感染相关风险因素（发热）的**采集来源**：护理体温单上
有没有一次「送检那天的采样时点」，是院感科判断「这条病原学回报是不是伴随感染」
的旁证。院感科漏报筛查时最常见的现场是：检验科回报里写着「发热患者痰培养
阳性」，但护理体温单上那天根本没有一次发热采样记录——这单要么漏了体温，要么
根本不是感染。

**判定算子（按优先级，先到先得）**：

============================  ==========================================  ==========
条件                          结论                                        依据
============================  ==========================================  ==========
主键不可派生                  ``undetermined``（挂起，不猜、不合并）        附录 A.1
要素分散跨科室                ``undetermined``（不跨科室借用）              附录 A.3.5
来源未取到（``None``）        ``undetermined``（不判缺失）                  附录 A.3.5
体温记录为空（``[]``）        ``undetermined``（分不清「没测」与「没取到」） 附录 A.2.2
体温取值非数值 / 越出值域     ``conflict``（列实际取值 + 允许值域）          附录 A.2.2
同一时刻多来源取值不一致      ``conflict``（并列各来源取值）                附录 A.3.5
体温时刻无法解析              ``undetermined``（采样窗无法完整核对）        附录 A.2.2
采样窗内无体温记录            ``undetermined`` + 报**采样时点缺口**          附录 A.2.2
                              （**不判 missing**）
其余                          ``complete``（记录最近的采样时点）            附录 A.2.2
============================  ==========================================  ==========

**四处刻意的不猜**：

1. **缺采样时点 ≠ 缺体温单**：体温单本身在，缺的是「送检那天附近有没有一次
   采样」。把它报成 ``missing`` 会让「有体温但缺关键采样」被当成缺件推进补录
   队列——这正是口径 v1 的错法（v1 报 missing），v2 起改为报**采样时点缺口**
   并落 ``undetermined``（标注指南 §2 注 2、金标准 ``NEG-TEMP-SAMPLING``）。
2. **体温单为空 → 不可判定**：空集合分不清「这次住院没测体温」与「体温视图没取
   到」。判 ``missing`` 等于凭空造出一个缺口；判 ``complete`` 等于替院感科认领
   了「体温情况已核清」。
3. **值域越界不替护理科归一**：45.6℃ / 28℃ 这类取值可能是设备坏掉、也可能是
   手写笔误，本产品不猜它该是多少，只报冲突并列出实际取值与允许值域。
4. **同一时刻两条取值不替院感科选边**：护理体温单（手写）与设备采集各记一条时，
   两条取值不一样就是「两处打架」，差集非空即冲突（附录 A.3.5），不自行取其
   一当作采样值。

**采样窗是绝对时间窗**：按口径规则表声明的窗口（默认送检日期当日 ±1 日）核对，
**不用「序号第几条」这类位置口径**——位置口径在体温记录条数变化时含义就变了
（同一条记录在不同批次里排第几，含义完全不同）。窗内多条体温取**离送检日期
最近**的一条并记录采样时间（同距时取更早的一条，保证结论可复现）。

**缺口名的口径**：缺口名固定为「38.5℃ 采样时点」（院感科对该采样时点的院内
命名，与标注指南 §2 注 2、金标准 ``expected_missing_elements`` 逐字一致）。判定
算子核对的是**采样窗内是否存在体温记录**，**不**再按体温值阈值二次筛（那是
另一条口径，本轮未声明；强行加会把「窗内只有 37.1℃」的病例也报成缺口，与金
标准口径相抵触）。

**与源产品的对应关系**：源产品对工具入参做**声明式白名单校验**
（``tools.py`` 的 ``Tool.validate_arguments``：入参取值必须落在声明的授权类型
白名单内，越界即报错而不是静默通过）与**注册期校验**
（``__init_subclass__ → validate_after_init``：写错的工具在注册时就报错）。本轮
把这两条纪律落到业务语义上——体温取值**值域白名单化**：越出 ``[30, 45] ℃``
即显式报冲突，并把实际取值与允许值域一并列出来，绝不静默通过、也绝不替护理科
把 45.6℃ 悄悄归一成 45.0℃。

**模块边界**：本模块只依赖 ``registry`` / ``rule_spec`` / ``guards`` / ``verdict``，
不 import ``checkers.rules``（避免与规则表互相 import 成环）。``checkers/rules.py``
保留 ``check_temperature`` 这个名字做转发，既有引用不用改。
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
    parse_datetime_text,
    primary_key_guard,
    text_value,
    verdict_from_rule,
)
from .registry import REGISTRY, ElementChecker, InputField
from .rule_spec import (
    ELEMENT_TEMPERATURE,
    RULE_R2_TEMPERATURE,
    RULE_R2_TEMPERATURE_SAMPLING,
    RULE_R3_INPATIENT_UNIT,
    RULE_R6_MULTI_SOURCE,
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
# 值域与依据
# ---------------------------------------------------------------------------

#: 附录 A.2.2 的依据条款号（体温作为「相关风险因素」的采集来源）
TEMPERATURE_BASIS_REF = "WS/T 312—2023 附录 A.2.2"

#: 附录 A.3.5 的依据条款号（同要素多来源取值不一致）
TEMPERATURE_MULTI_SOURCE_BASIS_REF = "WS/T 312—2023 附录 A.3.5"

#: 体温值域（℃，**院内口径**：人体体温的合理区间）
#:
#: 越界即 ``conflict``——设备坏掉、手写笔误、单位写错（例如把华氏度当摄氏
#: 度记成 105）都会落到这里。**不归一、不截断**：把 45.6℃ 悄悄改成 45.0℃ 就
#: 是替护理科认领了一个它没测过的值。
TEMPERATURE_MIN = 30.0
TEMPERATURE_MAX = 45.0

#: 采样窗半宽（送检日期 ±N 日）。N=1 依据标注指南 §2 注 2 与金标准
#: ``NEG-TEMP-SAMPLING`` 负样本（送检日期当日 ±1 日内无体温记录 → 报时点缺口）。
TEMPERATURE_SAMPLING_WINDOW_DAYS = 1

#: 采样时点缺口的期望缺失要素名（与金标准 ``expected_missing_elements`` 逐字对齐）
TEMPERATURE_SAMPLING_MISSING_LABEL = "38.5℃ 采样时点"

#: 采样窗基准字段：送检日期（附录 A.2.2 最小数据量里的「送检日期」）
TEMPERATURE_SAMPLING_BASIS_FIELD = "culture_send_date"


# ---------------------------------------------------------------------------
# 口径规则表里的声明
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TemperatureSamplingPolicy:
    """口径规则表里的**体温采样窗**声明。

    声明三件事：

    * ``window_days`` —— 采样窗半宽（送检日期 ±N 日）。默认 1（送检当日 ±1 日）；
    * ``basis_field`` —— 采样窗基准字段（目前只有送检日期一种）；
    * ``verdict_when_gap`` —— 窗内无记录时判什么（默认 ``undetermined``：
      体温单本身在，缺的是时点，**不判 missing**）。

    **本轮已声明**：采样窗的 ±1 日口径来自标注指南 §2 注 2 与金标准
    ``NEG-TEMP-SAMPLING`` 负样本（4 条），是**已确认口径**，因此默认实例
    :data:`TEMPERATURE_SAMPLING_POLICY` 直接生效。院内若把采样窗改宽或改窄，
    改这一处即可，**不改判定逻辑**。

    口径**未声明**（``policy is None``）时，采样时点算子**不触发**：分不清
    「没测到」与「窗定得太窄」，此时体温要素只核「体温单是否可取」，并在结论
    里写明采样窗未声明——不拿一个猜出来的窗去报缺口。
    """

    policy_id: str
    window_days: int = TEMPERATURE_SAMPLING_WINDOW_DAYS
    basis_field: str = TEMPERATURE_SAMPLING_BASIS_FIELD
    verdict_when_gap: str = VERDICT_UNDETERMINED
    basis_ref: str = TEMPERATURE_BASIS_REF
    rule_version: str = RULE_VERSION
    note: str = ""
    confirmed: bool = True

    def __post_init__(self) -> None:
        if self.window_days < 0:
            raise ValueError(f"采样窗半宽非法：{self.window_days!r} 不能为负")
        if self.basis_field != TEMPERATURE_SAMPLING_BASIS_FIELD:
            raise ValueError(
                f"采样窗基准字段非法：{self.basis_field!r} 不在 "
                f"{(TEMPERATURE_SAMPLING_BASIS_FIELD,)} 内"
            )
        if self.verdict_when_gap not in (VERDICT_UNDETERMINED, VERDICT_MISSING):
            raise ValueError(
                f"采样时点缺口的结论取值非法：{self.verdict_when_gap!r}"
                "（缺口只允许判不可判定或缺失，不得判齐备或冲突）"
            )


#: 院内已确认的采样窗声明（送检日期 ±1 日）
TEMPERATURE_SAMPLING_POLICY = TemperatureSamplingPolicy(
    policy_id="R2-TEMPERATURE-SAMPLING",
    window_days=TEMPERATURE_SAMPLING_WINDOW_DAYS,
    basis_field=TEMPERATURE_SAMPLING_BASIS_FIELD,
    verdict_when_gap=VERDICT_UNDETERMINED,
    note="送检日期当日 ±1 日为采样窗（标注指南 §2 注 2 与金标准 NEG-TEMP-SAMPLING 口径）",
)


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TemperatureSample:
    """一条可解析的体温采样。

    * ``moment`` —— 采样时刻（datetime）
    * ``value_text`` —— 取值原始文本（冲突明细按它逐条列出，不改写）
    * ``value`` —— 数值取值（已解析为 float；无值时为 ``None``）
    * ``delta_days`` —— 与送检日期相差的天数（绝对值）
    """

    moment: dt.datetime
    value_text: str
    value: float | None
    delta_days: int


def _numeric_value(raw: Any) -> tuple[float | None, str]:
    """把体温取值解析成数值。

    返回 ``(数值, 原始文本)``：解析不出来时数值为 ``None``（调用方报冲突）。
    **不猜、不四舍五入到一位小数**——38.95℃ 就按 38.95 记。
    """

    text = text_value(raw)
    if not text:
        return None, ""
    try:
        return float(text), text
    except (TypeError, ValueError):
        return None, text


def _parse_samples(
    entries: Sequence[dict[str, Any]],
    send_date: dt.date | None,
) -> tuple[list[TemperatureSample], list[str]]:
    """把体温记录解析成可参与采样窗核对的样本列表。

    返回 ``(样本列表, 无法解析时刻的说明列表)``。时刻解析不出来的记录**不**被
    悄悄丢掉——它会进「无法解析」清单，由调用方判不可判定（否则一条时刻坏掉的
    记录会让采样窗核对看起来「窗内没记录」，把「核不了」误报成「缺时点」）。
    """

    samples: list[TemperatureSample] = []
    unparsable: list[str] = []
    for entry in entries:
        raw_time = text_value(entry.get("time"))
        if not raw_time:
            unparsable.append("（缺测量时间）")
            continue
        moment = parse_datetime_text(raw_time)
        if moment is None:
            unparsable.append(f"测量时间 {raw_time} 无法解析")
            continue
        value, value_text = _numeric_value(entry.get("value"))
        delta = abs((moment.date() - send_date).days) if send_date else 0
        samples.append(
            TemperatureSample(
                moment=moment,
                value_text=value_text,
                value=value,
                delta_days=delta,
            )
        )
    return samples, unparsable


def _out_of_domain(samples: Sequence[TemperatureSample]) -> list[str]:
    """挑出取值越界（低于 30℃ 或高于 45℃）与取���非数值的样本。"""

    problems: list[str] = []
    for sample in samples:
        if not sample.value_text:
            continue  # 空取值不是越界，是没测到数值（另行在结论里说明）
        if sample.value is None:
            problems.append(f"体温取值不是数值: {sample.value_text}")
            continue
        if sample.value < TEMPERATURE_MIN or sample.value > TEMPERATURE_MAX:
            problems.append(f"体温实际取值: {sample.value}")
    return problems


def _same_moment_conflicts(samples: Sequence[TemperatureSample]) -> list[str]:
    """同一时刻出现不同取值 → 冲突明细（附录 A.3.5 多来源比对）。

    **按数值比，不按文本比**：``38.9`` 与 ``38.90`` 是同一个取值，只是写法不同，
    按文本比会把写法差异误报成冲突（与 ``checkers/conflict.py`` 的规范化口径
    一致）。明细按 ``(数值, 原始文本)`` 排序，保证结论可复现。
    """

    by_moment: dict[str, list[TemperatureSample]] = {}
    for sample in samples:
        if sample.value is None:
            continue
        by_moment.setdefault(sample.moment.isoformat(), []).append(sample)

    conflicts: list[str] = []
    for moment, group in by_moment.items():
        distinct = {round(sample.value, 6) for sample in group}
        if len(distinct) <= 1:
            continue
        for sample in sorted(group, key=lambda item: (item.value, item.value_text)):
            conflicts.append(f"体温 {moment}: {sample.value_text}")
    return conflicts


def _nearest(samples: Sequence[TemperatureSample]) -> TemperatureSample | None:
    """取离送检日期**最近**的一条采样。

    * 先按**绝对天数差**取最小（离送检日期最近的那一天）；
    * 同距（多条都在同一天）时取**时刻更晚**的那一条 —— 标本多在当日采集，
      当日最后一次测量是离采样最近的一次观察。

    两条规则都是确定的：同一份输入必得同一条采样时点，结论可复现。
    """

    if not samples:
        return None
    min_delta = min(sample.delta_days for sample in samples)
    group = [sample for sample in samples if sample.delta_days == min_delta]
    return max(group, key=lambda item: item.moment)


# ---------------------------------------------------------------------------
# 判定
# ---------------------------------------------------------------------------


def check_temperature(
    record: CaseRecord,
    *,
    source_views: Sequence[str],
    rule: RuleSpec = RULE_R2_TEMPERATURE,
    sampling_policy: TemperatureSamplingPolicy | None = TEMPERATURE_SAMPLING_POLICY,
) -> Verdict:
    """体温要素检查器（附录 A.2.2 风险因素采集来源 + 附录 A.3.5 多来源比对）。

    判定算子的顺序与理由见模块 docstring 的表格。要点：

    * **冲突优先于缺口**：取值越界或同一时刻两处打架，先定以哪边为准；
    * **证据不足一律 ``undetermined``**：来源未取到、主键不可派生、体温单为空、
      时刻无法解析，都不猜。
    """

    started = time.perf_counter()
    views = tuple(source_views)

    guard = primary_key_guard(
        record,
        RULE_R3_INPATIENT_UNIT,
        views,
        started,
        element=ELEMENT_TEMPERATURE,
    )
    if guard is not None:
        return guard

    guard = cross_dept_guard(record, rule, views, record.temperature, started)
    if guard is not None:
        return guard

    guard = not_retrieved_guard(record, rule, views, "体温", record.temperature, started)
    if guard is not None:
        return guard

    # —— 体温单为空：分不清「没测」与「没取到」，不判缺失也不判齐备 ——
    if not record.temperature:
        return verdict_from_rule(
            record,
            rule,
            views,
            VERDICT_UNDETERMINED,
            detail=(
                "体温记录为空：无法区分「本次住院没测体温」与「体温视图没取到」，"
                "不判缺失也不判齐备。"
            ),
            started=started,
        )

    send_date = getattr(record, sampling_policy.basis_field, None) if sampling_policy else None
    samples, unparsable = _parse_samples(record.temperature, send_date)

    # —— 冲突：取值越界 / 取值非数值（附录 A.2.2）——
    domain_problems = _out_of_domain(samples)
    if domain_problems:
        conflict_items = list(domain_problems)
        conflict_items.append(
            f"体温允许值域: {TEMPERATURE_MIN} ~ {TEMPERATURE_MAX} ℃"
        )
        return verdict_from_rule(
            record,
            rule,
            views,
            VERDICT_CONFLICT,
            detail=(
                "体温取值不在院内值域内（设备故障 / 手写笔误 / 单位写错都可能），"
                "不归一、不截断，列实际取值与允许值域交人工核对。"
            ),
            conflict=conflict_items,
            started=started,
        )

    # —— 冲突：同一时刻多来源取值不一致（附录 A.3.5）——
    moment_conflicts = _same_moment_conflicts(samples)
    if moment_conflicts:
        return verdict_from_rule(
            record,
            RULE_R6_MULTI_SOURCE,
            views,
            VERDICT_CONFLICT,
            detail=(
                "同一时刻体温取值不一致（护理体温单与设备采集各记一条），"
                "按附录 A.3.5「医院感染信息的来源」须逐来源比对，不自行取其一。"
            ),
            conflict=moment_conflicts,
            started=started,
        )

    # —— 时刻无法解析 → 采样窗核不全（不猜）——
    if unparsable:
        return verdict_from_rule(
            record,
            rule,
            views,
            VERDICT_UNDETERMINED,
            detail=(
                "体温记录的测量时间无法解析，采样窗无法完整核对："
                + "、".join(unparsable)
            ),
            started=started,
        )

    # —— 采样窗核对（口径声明了才触发）——
    if sampling_policy is None:
        return verdict_from_rule(
            record,
            rule,
            views,
            VERDICT_COMPLETE,
            detail=(
                "体温单可取；院内口径规则表尚未声明采样窗，未核对采样时点缺口"
                "（不拿猜出来的窗报缺口）。"
            ),
            started=started,
        )

    if send_date is None:
        # 采样窗基准取不到 → 这条算子不触发；「送检日期缺失」由培养要素判 missing，
        # 不在本要素重复报一次（同一件事只有一个判定口径）。
        return verdict_from_rule(
            record,
            rule,
            views,
            VERDICT_COMPLETE,
            detail=(
                "体温单可取；送检日期缺失，采样窗无法计算"
                "（送检日期缺失由培养要素判缺失），本要素只核体温单可取性。"
            ),
            started=started,
        )

    window = sampling_policy.window_days
    in_window = [sample for sample in samples if sample.delta_days <= window]
    if not in_window:
        return verdict_from_rule(
            record,
            RULE_R2_TEMPERATURE_SAMPLING,
            views,
            sampling_policy.verdict_when_gap,
            detail=(
                f"送检日期 {send_date.isoformat()} 的 ±{window} 日采样窗内无体温记录："
                "体温单本身在，缺的是采样时点，不判要素缺失。"
            ),
            missing=[TEMPERATURE_SAMPLING_MISSING_LABEL],
            started=started,
        )

    nearest = _nearest(in_window)
    blank_values = sum(1 for sample in in_window if not sample.value_text)
    detail = (
        f"体温单可取，送检日期 {send_date.isoformat()} 的 ±{window} 日采样窗内"
        f"有 {len(in_window)} 条体温记录"
    )
    if nearest is not None:
        detail += (
            f"，最近采样时点 {nearest.moment.isoformat()}"
            f"（距送检日期 {nearest.delta_days} 日"
            + (f"，体温 {nearest.value_text}℃" if nearest.value_text else "，体温值未填")
            + "）"
        )
    if blank_values:
        detail += f"；其中 {blank_values} 条只记了时刻未记体温值"
    return verdict_from_rule(
        record,
        rule,
        views,
        VERDICT_COMPLETE,
        detail=detail,
        started=started,
    )


# ---------------------------------------------------------------------------
# 检查器注册
# ---------------------------------------------------------------------------


class TemperatureChecker(ElementChecker):
    """体温要素检查器（附录 A.2.2 风险因素采集来源 + 附录 A.3.5 多来源比对）。"""

    element = ELEMENT_TEMPERATURE
    name = "temperature-element"
    description = (
        "判体温单是否可取、送检日期采样窗内是否有体温采样时点；"
        "缺采样时点报时点缺口，不报要素缺失"
    )
    basis_ref = TEMPERATURE_BASIS_REF
    source_views = ("护理_体温视图",)
    inputs = {
        "temperature": InputField(
            name="temperature",
            type="array",
            description=(
                "体温记录列表 [{time, value, dept}]；"
                f"value ∈ 体温值域 [{TEMPERATURE_MIN}, {TEMPERATURE_MAX}] ℃"
            ),
            required=True,
        ),
        "culture_send_date": InputField(
            name="culture_send_date",
            type="date",
            description="送检日期（采样窗基准）",
        ),
    }

    def check(self, record: CaseRecord, source_views: Sequence[str] | None = None) -> Verdict:
        return check_temperature(record, source_views=tuple(source_views or self.source_views))


REGISTRY.register(TemperatureChecker())


def get_checker() -> TemperatureChecker:
    """取已注册的体温要素检查器。"""

    return REGISTRY.get(ELEMENT_TEMPERATURE)  # type: ignore[return-value]
