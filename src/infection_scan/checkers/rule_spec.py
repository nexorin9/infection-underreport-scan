"""院内口径规则条目（``RuleSpec``）与口径规则表里的规则常量。

**为什么单独一层**：五个要素检查器（诊断 / 培养 / 手术 / 抗菌药物 / 体温）各判各的
要素，但都要引用同一条「依据条款号 + 口径版本」的规则条目。若规则条目只写在
``checkers/rules.py`` 里，别的检查器模块就得 ``import rules``，而 ``rules``
又要 ``import`` 各要素检查器 —— 两边互相 import 即成环，模块根本导不进来。

本模块只依赖 ``checkers/verdict.py``（口径版本号的真源），因此：

* ``checkers/guards.py``（共享守卫）→ 本模块
* ``checkers/diagnosis.py``（诊断要素）→ 本模块
* ``checkers/rules.py``（规则表 + 其余四要素）→ 本模块

依赖是单向的，导入顺序不会踩环。``checkers/rules.py`` 仍然转发
``RuleSpec`` / ``basis_of`` / 各 ``RULE_*`` 常量，既有引用不用改。

**规则条目的字段**：

* ``rule_id`` —— 规则标识（进步骤账与幂等键的上下文，kebab-case 风格）
* ``element`` —— 该规则服务于哪个要素
* ``operator`` —— 判定算子的文字描述（人读）
* ``basis_ref`` —— 依据条款号（WS/T 312—2023 的节 / 附录条目）
* ``rule_version`` —— 口径版本（进幂等键 ``case_key|period|rule_version``）
* ``title`` —— 一句话说明这条规则管什么
* ``confirmed`` —— ``False`` 表示「经验推断 · 待院方确认」：**不参与正式判定**，
  只在界面提示口径待确认
* ``effective_from`` / ``effective_to`` —— 生效期 / 失效期（ISO 日期
  ``YYYY-MM-DD``；空 = 不设边界）。规则表按生效期过滤，院方换年度口径时
  只需改生效期，不必改判定代码
* ``expression`` —— 齐备口径表达式（受限表达式 DSL，见 ``checkers/sandbox.py``）。
  **空** = 该条目的判定算子由要素检查器代码实现（附录 A.2.1 / A.2.2 的最小
  数据量清单本身）；**非空** = 该条目是一条院内自写的口径细则，表达式在受限
  求值器里求值，求值不成立 → 该规则判不可判定（不静默当齐备）
* ``true_verdict`` / ``false_verdict`` —— 表达式求值为真 / 为假时落哪个结论值。
  默认「真 = 齐备、假 = 缺失」；院内细则若把「为假」判成「不可判定」
  （例如「药敏未回报 ≠ 阴性」，口径见 v2），把 ``false_verdict`` 显式写成
  ``undetermined``，**不要**靠代码里的 if 硬改
"""

from __future__ import annotations

from dataclasses import dataclass

from .verdict import (
    RULE_VERSION,
    VERDICT_COMPLETE,
    VERDICT_CONFLICT,
    VERDICT_MISSING,
    VERDICT_UNDETERMINED,
)

# ---------------------------------------------------------------------------
# 五要素名（与院内「医院感染监测」五要素一一对应）
# ---------------------------------------------------------------------------

ELEMENT_DIAGNOSIS = "诊断"
ELEMENT_CULTURE = "培养"
ELEMENT_OPERATION = "手术"
ELEMENT_ANTIBIOTIC = "抗菌药物"
ELEMENT_TEMPERATURE = "体温"

#: 候选级结论的要素名。候选**不是**第六个要素检查器（注册表仍只有五要素），
#: 它是由五要素结论归并出来的**候选结论**，要素名用它自己。
ELEMENT_CANDIDATE = "候选"


# ---------------------------------------------------------------------------
# 规则条目
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RuleSpec:
    """一条院内口径规则。

    ``confirmed=False`` 表示「经验推断 · 待院方确认」：不参与正式判定，
    只在界面提示口径待确认。
    """

    rule_id: str
    element: str
    operator: str
    basis_ref: str
    rule_version: str
    title: str
    confirmed: bool = True
    #: 生效期（ISO 日期 ``YYYY-MM-DD``；空 = 不设下界）
    effective_from: str = ""
    #: 失效期（ISO 日期 ``YYYY-MM-DD``；空 = 现行有效，不设上界）
    effective_to: str = ""
    #: 齐备口径表达式（受限表达式 DSL）；空 = 判定算子由要素检查器代码实现
    expression: str = ""
    #: 表达式求值为真时落的结论值
    true_verdict: str = VERDICT_COMPLETE
    #: 表达式求值为假时落的结论值（院内细则把「为假」判成不可判定时改这里）
    false_verdict: str = VERDICT_MISSING
    #: 候选级结论的**归并优先级**（仅归并口径条目 R12 用）。
    #:
    #: 形如 ``"conflict>missing>undetermined>complete"`` —— 用 ``>`` 连接四个结论值，
    #: **必须恰好是结论四值的一个排列**（构造期校验，见 ``checkers/rule_table.py``）。
    #:
    #: 为什么把它写进数据而不是留在代码里：归并顺序决定「同一条候选最终落哪个结论」，
    #: 它是**院内口径**（附录 A.2 只规定最小数据量，没规定四值之间的归并顺序）。
    #: 写在规则表里，升版时它就是一个**可被差异集看见**的字段 —— 口径变更影响分析
    #: 才能说清「这条候选的结论为什么从 missing 变成 conflict」。
    #: 空 = 沿用代码里的默认顺序（本轮为 冲突 > 缺失 > 不可判定 > 齐备）。
    priority: str = ""
    #: **滑动窗长度（天）** —— 仅聚集信号口径条目（R28）用；0 = 该条目不声明窗口。
    #:
    #: 为什么把它写进数据而不是留在代码里：窗口多长算「一段时间内集中」是**院内
    #: 细则**（标准未规定），写在规则表里，升版时它就是一个**可被差异集看见**的
    #: 字段 —— 口径变更影响分析能说清「为什么上周报了聚集信号、这周没报」。
    window_days: int = 0
    #: **聚集阈值（窗口内例次数）** —— 仅聚集信号口径条目（R28）用；0 = 不声明。
    threshold: int = 0
    #: **阈值包含关系** —— ``True`` = 窗口内例次数 **≥** 阈值即触发；
    #: ``False`` = **>** 阈值才触发。
    #:
    #: 「恰好等于阈值算不算」必须写死，不能含糊 —— 含糊的边界会让同一批数据在两台
    #: 机器上给出不同结论（本轮默认 **≥**，即恰好等于阈值即触发）。
    threshold_inclusive: bool = True


def basis_of(rule: RuleSpec) -> str:
    """依据条款号 + 口径版本（幂等键与审计留痕共用同一格式）。"""

    return f"{rule.basis_ref}@{rule.rule_version}"


# ---------------------------------------------------------------------------
# 口径规则表条目
# ---------------------------------------------------------------------------

#: R1 基本情况 —— 依据 WS/T 312—2023 附录 A.2.1
RULE_R1_BASIC_CASE = RuleSpec(
    rule_id="R1-BASIC-CASE",
    element=ELEMENT_OPERATION,
    operator="字段存在性 + 枚举值域（切口类型 4 值）",
    basis_ref="WS/T 312—2023 附录 A.2.1",
    rule_version=RULE_VERSION,
    title="基本情况最小数据量：疾病诊断、切口类型等",
)

#: R1 疾病诊断 —— 依据 WS/T 312—2023 附录 A.2.1
RULE_R1_DIAGNOSIS = RuleSpec(
    rule_id="R1-DIAGNOSIS",
    element=ELEMENT_DIAGNOSIS,
    operator="疾病诊断存在性 + 感染诊断交集核对 + 时间序核对",
    basis_ref="WS/T 312—2023 附录 A.2.1",
    rule_version=RULE_VERSION,
    title="疾病诊断要素齐备（疾病诊断 + 感染诊断 + 感染与原发疾病的关系）",
)

#: R2 感染与原发疾病的关系 —— 依据 WS/T 312—2023 附录 A.2.2
RULE_R2_INFECTION_RELATION = RuleSpec(
    rule_id="R2-INFECTION-RELATION",
    element=ELEMENT_DIAGNOSIS,
    operator="枚举值域（关系 4 值）",
    basis_ref="WS/T 312—2023 附录 A.2.2",
    rule_version=RULE_VERSION,
    title="感染与原发疾病的关系取值域",
)

#: R2 感染诊断与疾病诊断的交集核对 —— 依据 WS/T 312—2023 附录 A.2.2
RULE_R2_DIAGNOSIS_INTERSECTION = RuleSpec(
    rule_id="R2-DIAGNOSIS-INTERSECTION",
    element=ELEMENT_DIAGNOSIS,
    operator="感染诊断 ∩ 疾病诊断 集合比对",
    basis_ref="WS/T 312—2023 附录 A.2.2",
    rule_version=RULE_VERSION,
    title="感染诊断与疾病诊断的取值必须可对上",
)

#: R1 诊断时间与送检日期的时间序 —— 依据 WS/T 312—2023 附录 A.2.1
RULE_R1_DIAGNOSIS_TIME_ORDER = RuleSpec(
    rule_id="R1-DIAGNOSIS-TIME-ORDER",
    element=ELEMENT_DIAGNOSIS,
    operator="诊断时间 ≤ 送检日期（允许窗由口径规则表声明）",
    basis_ref="WS/T 312—2023 附录 A.2.1",
    rule_version=RULE_VERSION,
    title="诊断时间与送检日期的先后关系",
)

#: R1 切口类型值域 —— 依据 WS/T 312—2023 附录 A.2.1
RULE_R1_OPERATION_INCISION_TYPE = RuleSpec(
    rule_id="R1-OPERATION-INCISION-TYPE",
    element=ELEMENT_OPERATION,
    operator="切口类型存在性 + 值域（清洁切口 / 清洁－污染切口 / 污染切口 / 感染切口）",
    basis_ref="WS/T 312—2023 附录 A.2.1",
    rule_version=RULE_VERSION,
    title="切口类型 4 值枚举与存在性",
)

#: R1 手术要素适用性 —— 依据 WS/T 312—2023 附录 A.2.1
RULE_R1_OPERATION_APPLICABILITY = RuleSpec(
    rule_id="R1-OPERATION-APPLICABILITY",
    element=ELEMENT_OPERATION,
    operator="手术要素适用性（视图空集合 = 该次住院无手术？）",
    basis_ref="WS/T 312—2023 附录 A.2.1",
    rule_version=RULE_VERSION,
    title="手术要素仅在本次住院有手术时适用；无手术不判缺失",
)

#: R1 手术时间与感染日期的先后关系 —— 依据 WS/T 312—2023 附录 A.2.1
RULE_R1_OPERATION_TIME_ORDER = RuleSpec(
    rule_id="R1-OPERATION-TIME-ORDER",
    element=ELEMENT_OPERATION,
    operator="手术时间 vs 感染日期 允许窗（基准与窗由口径规则表声明）",
    basis_ref="WS/T 312—2023 附录 A.2.1",
    rule_version=RULE_VERSION,
    title="手术时间与感染日期的先后关系",
)

#: R2 培养核心 —— 依据 WS/T 312—2023 附录 A.2.2
RULE_R2_CULTURE_CORE = RuleSpec(
    rule_id="R2-CULTURE-CORE",
    element=ELEMENT_CULTURE,
    operator="存在性 + 药敏非空",
    basis_ref="WS/T 312—2023 附录 A.2.2",
    rule_version=RULE_VERSION,
    title="病原体培养标本名称 / 送检日期 / 病原体名称 / 药物敏感试验结果",
)

#: R2 药敏结果 —— 依据 WS/T 312—2023 附录 A.2.2「药物敏感试验结果」
RULE_R2_CULTURE_SUSCEPTIBILITY = RuleSpec(
    rule_id="R2-CULTURE-SUSCEPTIBILITY",
    element=ELEMENT_CULTURE,
    operator="药敏回报完整性 + 结果值域（敏感 / 中介 / 耐药）",
    basis_ref="WS/T 312—2023 附录 A.2.2",
    rule_version=RULE_VERSION,
    title="药物敏感试验结果：未回报不等于阴性",
)

#: R2 送检与回报的时间序 —— 依据 WS/T 312—2023 附录 A.2.2
RULE_R2_CULTURE_TIME_ORDER = RuleSpec(
    rule_id="R2-CULTURE-TIME-ORDER",
    element=ELEMENT_CULTURE,
    operator="送检日期 ≤ 回报时间",
    basis_ref="WS/T 312—2023 附录 A.2.2",
    rule_version=RULE_VERSION,
    title="送检日期与回报时间的先后关系",
)

#: R2 医院感染风险因素的空值语义 —— 依据 WS/T 312—2023 附录 A.2.2
RULE_R2_CULTURE_RISK_FACTORS = RuleSpec(
    rule_id="R2-CULTURE-RISK-FACTORS",
    element=ELEMENT_CULTURE,
    operator="风险因素空值语义可判性（区分「无」与「未记录」）",
    basis_ref="WS/T 312—2023 附录 A.2.2",
    rule_version=RULE_VERSION,
    title="医院感染风险因素：空数组不可按「无」采信",
)

#: R2-体温 —— 体温记录是附录 A.2.2「相关风险因素」的采集来源
RULE_R2_TEMPERATURE = RuleSpec(
    rule_id="R2-TEMPERATURE",
    element=ELEMENT_TEMPERATURE,
    operator="体温单可取 + 采样窗命中",
    basis_ref="WS/T 312—2023 附录 A.2.2",
    rule_version=RULE_VERSION,
    title="体温记录取到 + 送检日期采样窗内有体温采样时点",
)

#: R2-体温采样时点 —— 依据 WS/T 312—2023 附录 A.2.2
#:
#: 与 :data:`RULE_R2_TEMPERATURE` 分开一条，是因为两者的**结论落点不同**：
#: 体温单取到即齐备（``complete``），而采样窗内无记录是**采样时点缺口**
#: （``undetermined`` + 缺口清单），不是要素缺失。两条依据同属附录 A.2.2，
#: 但算子不同、结论不同，进步骤账时也要能分开看。
RULE_R2_TEMPERATURE_SAMPLING = RuleSpec(
    rule_id="R2-TEMPERATURE-SAMPLING",
    element=ELEMENT_TEMPERATURE,
    operator="送检日期 ±N 日采样窗内是否存在体温记录（绝对时间窗）",
    basis_ref="WS/T 312—2023 附录 A.2.2",
    rule_version=RULE_VERSION,
    title="体温采样时点缺口：体温单在，缺的是时点，不判要素缺失",
)

#: 感染日期的可选基准（口径规则表声明「哪一天算感染日期」时只能取这些）
#:
#: 附录 A.2.2 把「感染日期」列进最小数据量，但**没定义**它取送检日、回报日
#: 还是采集日（见 spec.md「判不了的清单」）。本轮只认院内可取的两个基准；
#: 将来院内若把感染日期提成独立字段，在这张表里加一项即可。
#:
#: 这张表由手术要素（``checkers/operation.py``）与抗菌药物要素
#: （``checkers/antibiotic.py``）共用，放在本模块避免两个要素各写一份而漂移。
INFECTION_DATE_BASIS_FIELDS: dict[str, str] = {
    "送检日期": "culture_send_date",
    "回报时间": "culture_report_time",
}

#: R3 监测对象为住院患者 —— 依据 WS/T 312—2023 附录 A.1
RULE_R3_INPATIENT_UNIT = RuleSpec(
    rule_id="R3-INPATIENT-UNIT",
    element=ELEMENT_CULTURE,
    operator="(住院号, 住院次数) 二元组存在性",
    basis_ref="WS/T 312—2023 附录 A.1",
    rule_version=RULE_VERSION,
    title="监测对象为住院患者：主键 (住院号, 住院次数) 可派生",
)

#: R4 药敏结果与抗菌药物使用情况 —— 依据 WS/T 312—2023 §6.3.5
RULE_R4_ANTIBIOTIC = RuleSpec(
    rule_id="R4-ANTIBIOTIC",
    element=ELEMENT_ANTIBIOTIC,
    operator="医嘱可取 ∧ 状态位可区分停嘱/未开",
    basis_ref="WS/T 312—2023 §6.3.5",
    rule_version=RULE_VERSION,
    title="收集病原菌药敏结果与抗菌药物使用情况",
)

#: R4 抗菌药物状态位语义 —— 依据 WS/T 312—2023 §6.3.5
RULE_R4_ANTIBIOTIC_STATUS = RuleSpec(
    rule_id="R4-ANTIBIOTIC-STATUS",
    element=ELEMENT_ANTIBIOTIC,
    operator="状态位存在性 + 值域（已开未停 / 已停 / 未开具）+ 与起止时间互相印证",
    basis_ref="WS/T 312—2023 §6.3.5",
    rule_version=RULE_VERSION,
    title="抗菌药物医嘱状态位：停嘱与未开须由视图区分",
)

#: R4 抗菌药物要素适用性 —— 依据 WS/T 312—2023 §6.3.5
RULE_R4_ANTIBIOTIC_APPLICABILITY = RuleSpec(
    rule_id="R4-ANTIBIOTIC-APPLICABILITY",
    element=ELEMENT_ANTIBIOTIC,
    operator="抗菌药物要素适用性（视图空列表 = 该次住院未开具？）",
    basis_ref="WS/T 312—2023 §6.3.5",
    rule_version=RULE_VERSION,
    title="该次住院未开具抗菌药物也是「使用情况已核清」；未声明不猜",
)

#: R4 用药时间与感染日期的先后关系 —— 依据 WS/T 312—2023 §6.3.5
RULE_R4_ANTIBIOTIC_TIME_ORDER = RuleSpec(
    rule_id="R4-ANTIBIOTIC-TIME-ORDER",
    element=ELEMENT_ANTIBIOTIC,
    operator="用药时间 vs 感染日期 允许窗（基准与窗由口径规则表声明）",
    basis_ref="WS/T 312—2023 §6.3.5",
    rule_version=RULE_VERSION,
    title="用药时间与感染日期的先后关系",
)

#: R6 多来源比对 —— 依据 WS/T 312—2023 §6.3.5 + 附录 A.3.5
RULE_R6_MULTI_SOURCE = RuleSpec(
    rule_id="R6-MULTI-SOURCE",
    element=ELEMENT_TEMPERATURE,
    operator="同要素多来源取值集合差",
    basis_ref="WS/T 312—2023 附录 A.3.5",
    rule_version=RULE_VERSION,
    title="医院感染信息的来源：同要素多来源取值不一致须显式报冲突",
)

#: R12 候选级结论归并 —— 依据 WS/T 312—2023 附录 A.2「监测内容（最小数据量要求）」
#:
#: 附录 A.2 规定了上报一条医院感染监测记录所需的最小数据量（A.2.1 基本情况 +
#: A.2.2 医院感染情况）；本轮把「这条病例的监测最小数据量齐不齐」这条判断落到
#: **候选级结论**上：五要素结论按固定优先级归并成一条候选结论。
#:
#: **依据与推断的边界**：附录 A.2 规定的是**最小数据量清单**，**没有规定**四个
#: 结论值之间的**归并顺序**。顺序本身是院内口径（经验推断 · 待院感科确认），
#: 声明在 :data:`SUMMARY_PRIORITY`，本轮取值「冲突 > 缺失 > 不可判定 > 齐备」。
#: 院方若要改顺序，只改 :data:`SUMMARY_PRIORITY` 一处常量即可，不必动判定逻辑。
RULE_R12_SUMMARY_PRIORITY = RuleSpec(
    rule_id="R12-SUMMARY-PRIORITY",
    element=ELEMENT_CANDIDATE,
    operator="五要素结论按 冲突 > 缺失 > 不可判定 > 齐备 归并为候选级结论",
    basis_ref="WS/T 312—2023 附录 A.2",
    rule_version=RULE_VERSION,
    title="候选级结论归并：附录 A.2 最小数据量要求下的四值归并优先级",
    priority="conflict>missing>undetermined>complete",
)

# ---------------------------------------------------------------------------
# R13–R18 表达式口径条目（院内口径细则写在规则表里，判定走受限求值器）
#
# 这六条与上面 R1–R12 的区别：**判定算子不是写在代码里的 if，而是规则表里的一
# 条受限表达式**。表达式在 ``checkers/sandbox.py`` 的受限求值器里求值（禁 import
# / 禁未定义名 / 禁未注册函数 / 有界执行），求值不成立时该规则判**不可判定**
# 并记稳定错误码 —— **不静默当齐备**。
#
# 表达式语义是「这条要素的最小数据量齐不齐」：
#
# * 求值为真 → ``true_verdict``（默认「要素齐备」）
# * 求值为假 → ``false_verdict``（默认「要素缺失」）
# * 求值被拒 / 结果非布尔 → ``undetermined``（拒判，不猜）
#
# ``false_verdict`` 逐条对齐现行口径 v2：药敏未回报、手术记录未取到、体温采样
# 时点缺口、抗菌药物状态位不可区分 —— 这四种「为假」在 v2 里都判**不可判定**
# 而不是「缺失」（见 :data:`RULE_VERSION_HISTORY`），所以它们的 ``false_verdict``
# 显式写成 ``undetermined``，**口径写在数据里，不藏在代码的 if 里**。
# ---------------------------------------------------------------------------

#: R13 培养核心三字段齐备口径 —— 依据 WS/T 312—2023 附录 A.2.2
RULE_R13_CULTURE_CORE_EXPR = RuleSpec(
    rule_id="R13-CULTURE-CORE-EXPR",
    element=ELEMENT_CULTURE,
    operator="齐备口径（表达式求值）：标本名称 ∧ 送检日期 ∧ 病原体名称",
    basis_ref="WS/T 312—2023 附录 A.2.2",
    rule_version=RULE_VERSION,
    title="培养要素最小数据量：病原体培养标本名称 / 送检日期 / 病原体名称",
    effective_from="2026-01-01",
    expression=(
        "present(specimen_type) and present(culture_send_date) "
        "and present(pathogen_name)"
    ),
    true_verdict=VERDICT_COMPLETE,
    false_verdict=VERDICT_MISSING,
)

#: R14 药敏已回报口径 —— 依据 WS/T 312—2023 附录 A.2.2
#:
#: **未回报 ≠ 阴性**（v2 口径）：表达式的「为假」落 ``undetermined``，不落缺失。
RULE_R14_CULTURE_SUSCEPTIBILITY_EXPR = RuleSpec(
    rule_id="R14-CULTURE-SUS-EXPR",
    element=ELEMENT_CULTURE,
    operator="齐备口径（表达式求值）：药物敏感试验结果是否已回报",
    basis_ref="WS/T 312—2023 附录 A.2.2",
    rule_version=RULE_VERSION,
    title="药物敏感试验结果：未回报不等于阴性，为假判不可判定",
    effective_from="2026-01-01",
    expression="present(susceptibility) and size(susceptibility) > 0",
    true_verdict=VERDICT_COMPLETE,
    false_verdict=VERDICT_UNDETERMINED,
)

#: R15 体温采样时点口径 —— 依据 WS/T 312—2023 附录 A.2.2
#:
#: 体温单本身在、缺的是 38.5℃ 采样时点 → 不可判定 + 采样时点缺口（v2 口径）。
RULE_R15_TEMPERATURE_SAMPLING_EXPR = RuleSpec(
    rule_id="R15-TEMPERATURE-SAMPLING-EXPR",
    element=ELEMENT_TEMPERATURE,
    operator="齐备口径（表达式求值）：体温单内是否存在 38.5℃ 及以上采样时点",
    basis_ref="WS/T 312—2023 附录 A.2.2",
    rule_version=RULE_VERSION,
    title="体温采样时点缺口：体温单在，缺的是时点，不判要素缺失",
    effective_from="2026-01-01",
    expression=(
        'any_of([present(field(t, "value")) and field(t, "value") >= 38.5 '
        "for t in temperature])"
    ),
    true_verdict=VERDICT_COMPLETE,
    false_verdict=VERDICT_UNDETERMINED,
)

#: R16 抗菌药物状态位口径 —— 依据 WS/T 312—2023 §6.3.5
#:
#: 停嘱与未开不可区分 → 不可判定（v2 口径），不落缺失。
RULE_R16_ANTIBIOTIC_STATUS_EXPR = RuleSpec(
    rule_id="R16-ANTIBIOTIC-STATUS-EXPR",
    element=ELEMENT_ANTIBIOTIC,
    operator="齐备口径（表达式求值）：医嘱是否都带状态位（停嘱与未开可区分）",
    basis_ref="WS/T 312—2023 §6.3.5",
    rule_version=RULE_VERSION,
    title="抗菌药物医嘱状态位：停嘱与未开须由视图区分，为假判不可判定",
    effective_from="2026-01-01",
    expression=(
        'present(antibiotic_order) and all_of([present(field(o, "status")) '
        "for o in antibiotic_order])"
    ),
    true_verdict=VERDICT_COMPLETE,
    false_verdict=VERDICT_UNDETERMINED,
)

#: R17 手术记录口径 —— 依据 WS/T 312—2023 附录 A.2.1
#:
#: 「无手术记录」与「手术信息没取到」不可区分 → 不可判定（v2 口径）。
RULE_R17_OPERATION_RECORD_EXPR = RuleSpec(
    rule_id="R17-OPERATION-RECORD-EXPR",
    element=ELEMENT_OPERATION,
    operator="齐备口径（表达式求值）：手术记录是否取到",
    basis_ref="WS/T 312—2023 附录 A.2.1",
    rule_version=RULE_VERSION,
    title="手术记录是否取到：无手术与未取到不可区分，为假判不可判定",
    effective_from="2026-01-01",
    expression="present(operation)",
    true_verdict=VERDICT_COMPLETE,
    false_verdict=VERDICT_UNDETERMINED,
)

#: R18 感染诊断分出口径 —— 依据 WS/T 312—2023 附录 A.2.2
RULE_R18_DIAGNOSIS_INFECTION_EXPR = RuleSpec(
    rule_id="R18-DIAGNOSIS-INFECTION-EXPR",
    element=ELEMENT_DIAGNOSIS,
    operator="齐备口径（表达式求值）：诊断条目里是否已分出感染诊断",
    basis_ref="WS/T 312—2023 附录 A.2.2",
    rule_version=RULE_VERSION,
    title="感染诊断是否已从疾病诊断中分出，未分出即要素缺失",
    effective_from="2026-01-01",
    expression=(
        'present(diagnosis) and any_of([field(d, "category") == "感染诊断" '
        "for d in diagnosis])"
    ),
    true_verdict=VERDICT_COMPLETE,
    false_verdict=VERDICT_MISSING,
)

# ---------------------------------------------------------------------------
# R19–R22 首批待院感科共同填写的口径条目（**经验推断 · 待院方确认**）
#
# WS/T 312—2023 只给最小数据量清单，**没规定**下面这几件事 —— 它们是院内细则，
# 必须由院感科填写后才算数。填写指引见 ``docs/rules.md``。
#
# 这几条一律 ``confirmed=False``：
#
# * **不参与正式判定**（正式判定路径直接跳过它们，见 ``checkers/rule_table.py``
#   的 :meth:`RuleTable.official_expression_rules`）；
# * **只在界面提示「口径待确认」**（``RuleTable.pending_rules``），让院感科知道
#   哪几处细则还没定，而不是让系统在细则未定的情况下替院方认领事实。
#
# 填写方式：把 ``expression`` 填成一条受限表达式（模板见
# ``checkers/sandbox.py`` 的 :data:`EXPRESSION_SAMPLES`），把 ``confirmed`` 改成
# ``True``，把 ``basis_ref`` 写成院方文件依据，然后升一次口径版本。
# ---------------------------------------------------------------------------

#: R19 体温采样窗口径（待填）—— 依据 WS/T 312—2023 附录 A.2.2
RULE_R19_HOUSE_TEMPERATURE_WINDOW = RuleSpec(
    rule_id="R19-HOUSE-TEMPERATURE-WINDOW",
    element=ELEMENT_TEMPERATURE,
    operator="待填：体温采样窗宽度（送检日期 ±N 日）与是否要求 38.5℃ 采样时点",
    basis_ref="WS/T 312—2023 附录 A.2.2",
    rule_version=RULE_VERSION,
    title="【待院感科填写】体温采样窗与采样时点要求",
    confirmed=False,
)

#: R20 药敏与抗菌药物匹配口径（待填）—— 依据 WS/T 312—2023 §6.3.5
RULE_R20_HOUSE_SUSCEPTIBILITY_MATCH = RuleSpec(
    rule_id="R20-HOUSE-SUS-MATCH",
    element=ELEMENT_ANTIBIOTIC,
    operator="待填：药敏回报与抗菌药物使用的匹配口径（哪几类药必须配）",
    basis_ref="WS/T 312—2023 §6.3.5",
    rule_version=RULE_VERSION,
    title="【待院感科填写】药敏回报与抗菌药物使用的匹配口径",
    confirmed=False,
)

#: R21 再入院是否纳入筛查范围（待填）—— 依据 WS/T 312—2023 附录 A.1
RULE_R21_HOUSE_READMIT_SCOPE = RuleSpec(
    rule_id="R21-HOUSE-READMIT-SCOPE",
    element=ELEMENT_CULTURE,
    operator="待填：同一住院号再次入院是否纳入本次漏报筛查范围",
    basis_ref="WS/T 312—2023 附录 A.1",
    rule_version=RULE_VERSION,
    title="【待院感科填写】再入院是否纳入漏报筛查范围",
    confirmed=False,
)

#: R22 纳入漏报筛查的科室范围（待填）—— 依据 WS/T 312—2023 §5.6
RULE_R22_HOUSE_REPORT_SCOPE = RuleSpec(
    rule_id="R22-HOUSE-REPORT-SCOPE",
    element=ELEMENT_CANDIDATE,
    operator="待填：哪些科室纳入漏报筛查范围（其余科室只入库不产出候选）",
    basis_ref="WS/T 312—2023 §5.6",
    rule_version=RULE_VERSION,
    title="【待院感科填写】纳入漏报筛查的科室范围",
    confirmed=False,
)

# ---------------------------------------------------------------------------
# R23–R24 漏报候选层的口径条目（差异比对，见 ``diff/reconcile.py``）
#
# 这两条管的是**候选怎么计数**，不是「要素齐不齐」：
#
# * **R23 候选去重** —— 同一条病例、同一监测月份、同一口径版本，只产出一条
#   候选；同一次住院送检多个标本（痰液 + 血培养）是**一条候选的多个标本行**，
#   不是多条候选。依据附录 A.2：最小数据量是按**一次住院的监测记录**计的，
#   按标本计会把同一次住院数成好几种病。
# * **R24 候选单标签** —— 候选结论是「来源冲突」时，**不再叠加**「要素缺失」
#   标签。一条候选挂两个标签，「漏报候选数」与「待补录数」各算一遍，同一例
#   被数两次。依据附录 A.3.5：来源不一致时须先确定以哪张表为准，冲突没定
#   之前谈缺哪个字段没有意义。
#
# **依据与推断的边界**：附录 A.2 规定了最小数据量清单、A.3.5 规定了来源口径，
# 但**都没规定候选的计数口径**（按标本还是按病例、冲突与缺失能不能同时挂）。
# 顺序与计数口径本身是院内细则（经验推断 · 待院感科确认），声明在
# :data:`CANDIDATE_DEDUP_KEY_FIELDS` 与本模块的两条规则条目里，院方要改只改
# 这两处，不必动差异比对的代码。
# ---------------------------------------------------------------------------

#: 候选去重的键字段（幂等键三段）。口径写进规则表（R23），代码从规则表取。
CANDIDATE_DEDUP_KEY_FIELDS: tuple[str, ...] = ("case_key", "period", "rule_version")

#: R23 漏报候选去重口径 —— 依据 WS/T 312—2023 附录 A.2
RULE_R23_CANDIDATE_DEDUP = RuleSpec(
    rule_id="R23-CANDIDATE-DEDUP",
    element=ELEMENT_CANDIDATE,
    operator="同 (病例主键, 监测月份, 口径版本) 只产出一条候选；多标本按标本分行列出",
    basis_ref="WS/T 312—2023 附录 A.2",
    rule_version=RULE_VERSION,
    title="漏报候选去重：同一病例同一监测月份同一口径版本只计一条",
)

#: R24 漏报候选单标签口径（冲突优先于缺失）—— 依据 WS/T 312—2023 附录 A.3.5
RULE_R24_CANDIDATE_LABEL = RuleSpec(
    rule_id="R24-CANDIDATE-LABEL",
    element=ELEMENT_CANDIDATE,
    operator="候选结论为来源冲突时不叠加要素缺失标签，一条候选只挂一个标签",
    basis_ref="WS/T 312—2023 附录 A.3.5",
    rule_version=RULE_VERSION,
    title="漏报候选单标签口径：来源冲突优先于要素缺失",
)

# ---------------------------------------------------------------------------
# R9 周报层的口径条目（周报必备字段，见 ``diff/report.py``）
#
# 这条管的是**周报上必须有什么**，不是「要素齐不齐」：
#
# * **R9 周报必备字段** —— 依据 WS/T 312—2023 §5.6（漏报率调查所在章的
#  章前条款）：「医院应使用漏报率指标来评估医院感染发病率监测的质量」。
#   院内的落法：**周报必须同时带漏报率与已确认例次数**；缺任一项 →
#   **周报生成失败并报明确原因**（``REPORT_FIELD_MISSING``），不出半份稿 ——
#   缺漏报率的周报会被当成「本期没有漏报」，那比不出稿更坏。
#
# **与 R25 的分工**：R25 管漏报率**怎么算**（分子分母只取已确认记录）；
# R9 管周报**必须报这个数**。两者都挂在 §6.2.2 这条线上，但一个管算法、
# 一个管出稿闸门，改一个不必改另一个。
# ---------------------------------------------------------------------------

#: R9 周报必备字段 —— 依据 WS/T 312—2023 §5.6
RULE_R9_WEEKLY_REPORT_FIELDS = RuleSpec(
    rule_id="R9-WEEKLY-REPORT-FIELDS",
    element=ELEMENT_CANDIDATE,
    operator="周报必备字段：漏报率 + 已确认例次数；缺任一项 → 不出稿",
    basis_ref="WS/T 312—2023 §5.6",
    rule_version=RULE_VERSION,
    title="应使用漏报率指标评估监测质量：周报必备漏报率与已确认例次数",
)


# ---------------------------------------------------------------------------
# R25–R27 复算层的口径条目（漏报率 / 发病例次率，见 ``diff/metrics.py``）
#
# 这两条管的是**周报里的数怎么算**，不是「要素齐不齐」：
#
# * **R25 漏报率** —— 依据 WS/T 312—2023 §6.2.2：
#   「漏报率 =（指定时间段内实际发生医院感染病例数 − 同期报告的医院感染病例数）/
#   同期实际发生医院感染病例总数 × 100%」。院内的落法：**「实际发生」= 医师已确认**
#   （``confirmed`` / ``reported`` 两种状态），**候选草稿不算** —— 未经医师确认的
#   候选进分母，漏报率立刻虚高。
# * **R26 发病(例次)率** —— 依据 WS/T 312—2023 附录 A.4.1：
#   「医院感染发病(例次)率 =（指定时间段内医院感染新发病例(例次)数）/ 同期住院
#   患者总数 × 100%」。分母**只从住院视图按监测月份统计**，不从候选表反推
#   （候选表里只有感染病例，把它当分母会把分母缩成感染面）。
#
# **R27 是院内细则**：标准只写「同期住院患者总数」，**没规定**按入院日期落月还是
# 出院日期落月、也没规定按患者数还是住院人次。它跟 R19–R22 一样是
# 「经验推断 · 待院方确认」条目 —— 不参与正式判定，只在界面提示口径待确认；
# 院方填了之后把 ``confirmed`` 改成 ``True`` 并升一次口径版本即可。
# ---------------------------------------------------------------------------

#: R25 漏报率口径 —— 依据 WS/T 312—2023 §6.2.2
RULE_R25_UNDERREPORT_RATE = RuleSpec(
    rule_id="R25-UNDERREPORT-RATE",
    element=ELEMENT_CANDIDATE,
    operator="(已确认感染病例数 − 已报告数) / 已确认感染病例总数 × 100；分子分母只取已确认记录",
    basis_ref="WS/T 312—2023 §6.2.2",
    rule_version=RULE_VERSION,
    title="漏报率复算口径：分子分母均只取已确认记录，未确认候选不进分母",
)

#: R26 发病(例次)率口径 —— 依据 WS/T 312—2023 附录 A.4.1
RULE_R26_INCIDENCE_RATE = RuleSpec(
    rule_id="R26-INCIDENCE-RATE",
    element=ELEMENT_CANDIDATE,
    operator="已确认例次数 / 同期住院患者总数 × 100；分母由住院视图按监测月份统计",
    basis_ref="WS/T 312—2023 附录 A.4.1",
    rule_version=RULE_VERSION,
    title="发病(例次)率复算口径：分母取住院视图统计的同期住院患者总数",
)

#: 住院患者总数的计数基准（按哪一天落月）。取值域见 :data:`CENSUS_BASIS_VALUES`。
CENSUS_BASIS_ADMISSION = "admission_date"
CENSUS_BASIS_DISCHARGE = "discharge_date"
CENSUS_BASIS_VALUES: tuple[str, ...] = (
    CENSUS_BASIS_ADMISSION,
    CENSUS_BASIS_DISCHARGE,
)

#: 本轮采用的计数基准（默认按**入院日期**落月）。
#:
#: 标准只写「同期住院患者总数」，没规定落月基准 —— 这是院内口径，
#: 与 R19–R22 同性质：**经验推断 · 待院方确认**（见 :data:`RULE_R27_INPATIENT_CENSUS`）。
DEFAULT_CENSUS_BASIS: str = CENSUS_BASIS_ADMISSION

#: R27 住院患者总数的计数口径（待填）—— 依据 WS/T 312—2023 附录 A.4.1
RULE_R27_INPATIENT_CENSUS = RuleSpec(
    rule_id="R27-INPATIENT-CENSUS",
    element=ELEMENT_CANDIDATE,
    operator=(
        "待填：同期住院患者总数按哪一天落月（入院日期 / 出院日期）"
        "、按患者数还是住院人次统计"
    ),
    basis_ref="WS/T 312—2023 附录 A.4.1",
    rule_version=RULE_VERSION,
    title="【待院感科填写】同期住院患者总数的统计口径",
    confirmed=False,
)

#: 候选级结论的**归并优先级**（口径规则表声明，版本化）。
#:
#: 取值域与顺序含义：
#:
#: 1. ``conflict`` —— 同要素多来源打架时，必须先定「以哪张表为准」，
#:    否则补齐了缺失字段还是要推倒重来；依据附录 A.3.5（医院感染信息的来源）。
#: 2. ``missing`` —— 最小数据量缺项（附录 A.2），退回责任科室补录即可闭合。
#: 3. ``undetermined`` —— 证据不足，拒判不猜（宁可挂起，不替院感科认领事实）。
#: 4. ``complete`` —— 五要素齐备且取值域合法，才可能进上报确认门。
SUMMARY_PRIORITY: tuple[str, ...] = (
    VERDICT_CONFLICT,
    VERDICT_MISSING,
    VERDICT_UNDETERMINED,
    VERDICT_COMPLETE,
)

#: 归并优先级的口径版本（进幂等键与步骤账；口径升版后旧结论失效，须重跑）。
SUMMARY_PRIORITY_VERSION: str = RULE_VERSION

#: 归并顺序**本身**是否为标准明文：否。附录 A.2 只规定最小数据量，未规定四值
#: 之间的归并顺序，故本轮按「经验推断 · 待院感科确认」对待（改顺序只改常量）。
SUMMARY_PRIORITY_CONFIRMED: bool = False


#: 聚集信号的默认**滑动窗长度（天）** —— **经验推断 · 待院感科确认**。
#:
#: 标准未规定「多长时间算集中」；本轮取 7 天（一周）作为占位值，院方按本院
#: 暴发处置流程的时限改这一个数即可，统计代码不动。
CLUSTER_DEFAULT_WINDOW_DAYS: int = 7

#: 聚集信号的默认**阈值（窗口内例次数）** —— **经验推断 · 待院感科确认**。
#:
#: 标准未规定「几例算聚集」；本轮取 3 例作为占位值（同一科室同一病原体一周内
#: 3 例及以上触发信号），院方改这一个数即可。
CLUSTER_DEFAULT_THRESHOLD: int = 3



# ---------------------------------------------------------------------------
# R28 聚集信号口径（科室 × 病原体滑动窗 · 见 ``diff/cluster.py``）
#
# **依据与边界**：WS/T 312—2023 §2「规范性引用文件」把**医院感染暴发控制**
# 指向 **WS/T 524《医院感染暴发控制指南》** —— 也就是说，「什么情况算暴发、
# 暴发怎么处置」是**另一份标准**的事，而 WS/T 524 的正文**不在**本项目资产层
# （与 WS 670 同性质：外部规范引用，不得臆造其条款号）。
#
# 因此本轮**只做计数与聚集信号**：
#
# * 窗口多长（``window_days``）、阈值多少（``threshold``）、等于阈值算不算
#   （``threshold_inclusive``）—— 三项全是**院内细则**，标准未规定 ⇒ 本条目
#   标「**经验推断 · 待院感科确认**」（``confirmed=False``），院方填了之后把
#   ``confirmed`` 改成 ``True`` 并升一次口径版本即可，**统计代码不动**；
# * 本模块**不下感染暴发结论**：暴发判定与处置按院内暴发处置流程走；
# * 本模块**不外发**：信号只进界面与周报。
# ---------------------------------------------------------------------------

#: R28 聚集信号口径 —— 依据 WS/T 312—2023 §2（规范性引用文件：WS/T 524）
RULE_R28_CLUSTER_SIGNAL = RuleSpec(
    rule_id="R28-CLUSTER-SIGNAL",
    element=ELEMENT_CANDIDATE,
    operator=(
        "按 (科室编码, 病原体名称) 在滑动窗口内计数；"
        "窗口内例次数达到阈值 → 聚集信号（非暴发结论，不外发）"
    ),
    basis_ref="WS/T 312—2023 §2（规范性引用文件：WS/T 524 医院感染暴发控制指南）",
    rule_version=RULE_VERSION,
    title="科室 × 病原体滑动窗聚集信号：只计数出信号，暴发判定与处置按院内流程走",
    confirmed=False,
    window_days=CLUSTER_DEFAULT_WINDOW_DAYS,
    threshold=CLUSTER_DEFAULT_THRESHOLD,
    threshold_inclusive=True,
)

#: 口径规则表全量条目（``checkers/rules.py`` 转发这张表）
RULES: tuple[RuleSpec, ...] = (
    RULE_R1_BASIC_CASE,
    RULE_R1_DIAGNOSIS,
    RULE_R1_OPERATION_INCISION_TYPE,
    RULE_R1_OPERATION_APPLICABILITY,
    RULE_R1_OPERATION_TIME_ORDER,
    RULE_R2_INFECTION_RELATION,
    RULE_R2_DIAGNOSIS_INTERSECTION,
    RULE_R1_DIAGNOSIS_TIME_ORDER,
    RULE_R2_CULTURE_CORE,
    RULE_R2_CULTURE_RISK_FACTORS,
    RULE_R2_CULTURE_SUSCEPTIBILITY,
    RULE_R2_CULTURE_TIME_ORDER,
    RULE_R2_TEMPERATURE,
    RULE_R2_TEMPERATURE_SAMPLING,
    RULE_R3_INPATIENT_UNIT,
    RULE_R4_ANTIBIOTIC,
    RULE_R4_ANTIBIOTIC_APPLICABILITY,
    RULE_R4_ANTIBIOTIC_STATUS,
    RULE_R4_ANTIBIOTIC_TIME_ORDER,
    RULE_R6_MULTI_SOURCE,
    RULE_R12_SUMMARY_PRIORITY,
    RULE_R13_CULTURE_CORE_EXPR,
    RULE_R14_CULTURE_SUSCEPTIBILITY_EXPR,
    RULE_R15_TEMPERATURE_SAMPLING_EXPR,
    RULE_R16_ANTIBIOTIC_STATUS_EXPR,
    RULE_R17_OPERATION_RECORD_EXPR,
    RULE_R18_DIAGNOSIS_INFECTION_EXPR,
    RULE_R19_HOUSE_TEMPERATURE_WINDOW,
    RULE_R20_HOUSE_SUSCEPTIBILITY_MATCH,
    RULE_R21_HOUSE_READMIT_SCOPE,
    RULE_R22_HOUSE_REPORT_SCOPE,
    RULE_R23_CANDIDATE_DEDUP,
    RULE_R24_CANDIDATE_LABEL,
    RULE_R9_WEEKLY_REPORT_FIELDS,
    RULE_R25_UNDERREPORT_RATE,
    RULE_R26_INCIDENCE_RATE,
    RULE_R27_INPATIENT_CENSUS,
    RULE_R28_CLUSTER_SIGNAL,
)
