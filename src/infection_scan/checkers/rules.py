"""院内口径规则表（版本化）与五要素判定算子。

**依据**：``domain/corpus/records/wst312_2023_医院感染监测标准.txt``
（WS/T 312—2023）附录 A.2.1 / A.2.2 / A.1 / A.3.5 与 §6.3.5 原文照录：

    A.2.1 基本情况。监测月份、住院号、科室、床号、姓名、性别、年龄、入院日期、
    出院日期、住院天数、住院费用、疾病诊断、疾病转归、切口类型。
    A.2.2 医院感染情况。感染日期、感染诊断、感染与原发疾病的关系（无影响、
    加重病情、直接死亡、间接死亡）、医院感染风险因素（……）、病原体培养标本
    名称、送检日期、病原体名称、药物敏感试验结果。
    A.1   监测对象为住院患者。
    A.3.5 医院感染信息的来源。

结论四值语义（本轮写死，见 spec.md）：

* ``complete`` —— 必需要素齐备且取值域合法
* ``missing`` —— 某必需要素在所有来源中均缺失
* ``conflict`` —— 同要素多来源取值不一致（集合差非空），或取值越界
* ``undetermined`` —— 证据不足以判定（宁可拒判，不猜）

每条结论强制带三字段：``basis_ref``（依据条款号 + 口径版本）、``source_views``
（读了哪几张表）、``duration_ms``（本步耗时）。

**口径版本**：本表实现的是 **v2** 语义。v1 与 v2 的差异写在
:data:`RULE_VERSION_HISTORY` 里 —— 口径升版后旧结论失效，幂等键必须带
口径版本（``case_key|period|rule_version``），否则旧结论会误命中。
"""

from __future__ import annotations

from typing import Sequence

from ..normalize import CaseRecord
from .antibiotic import (  # noqa: F401 - 抗菌药物要素自成模块，此处转发保持既有引用可用
    ANTIBIOTIC_APPLICABILITY_POLICY,
    ANTIBIOTIC_BASIS_REF,
    ANTIBIOTIC_STATUS_POLICY,
    ANTIBIOTIC_STATUS_VALUES,
    ANTIBIOTIC_TIME_WINDOW_POLICY,
    AntibioticApplicabilityPolicy,
    AntibioticChecker,
    AntibioticStatusPolicy,
    AntibioticTimeWindowPolicy,
    check_antibiotic,
)
from .culture import (  # noqa: F401 - 培养要素自成模块，此处转发保持既有引用可用
    CULTURE_BASIS_REF,
    CULTURE_CORE_FIELDS,
    SUSCEPTIBILITY_MISSING_LABEL,
    SUSCEPTIBILITY_RESULT_VALUES,
    CultureChecker,
    check_culture,
)
from .diagnosis import (  # noqa: F401 - 诊断要素在本模块实现，转发保持既有引用可用
    DIAGNOSIS_BASIS_REF,
    DIAGNOSIS_CATEGORY_DISEASE,
    DIAGNOSIS_CATEGORY_INFECTION,
    DIAGNOSIS_MISSING_LABEL,
    DIAGNOSIS_TIME_WINDOW_POLICY,
    DiagnosisChecker,
    DiagnosisTimeWindowPolicy,
    INFECTION_RELATION_VALUES,
    check_diagnosis,
)
from .guards import (  # noqa: F401 - 共享守卫的真源在 guards.py，此处转发保持既有引用可用
    cross_dept_guard as _cross_dept_guard,
    not_retrieved_guard as _not_retrieved_guard,
    parse_date_text as _parse_date,
    parse_datetime_text as _parse_datetime,
    primary_key_guard as _primary_key_guard,
    text_value as _text,
    verdict_from_rule as _verdict,
)
from .operation import (  # noqa: F401 - 手术要素自成模块，此处转发保持既有引用可用
    INCISION_TYPE_MISSING_LABEL,
    INCISION_TYPE_VALUES,
    OPERATION_APPLICABILITY_POLICY,
    OPERATION_BASIS_REF,
    OPERATION_TIME_WINDOW_POLICY,
    OperationChecker,
    OperationApplicabilityPolicy,
    OperationTimeWindowPolicy,
    check_operation,
)
from .registry import REGISTRY, RULE_VERSION, ElementChecker, InputField
from .rule_table import (  # noqa: F401 - 版本化规则表与幂等键的真源在 rule_table.py
    IDEMPOTENCY_KEY_SEPARATOR,
    RULE_TABLE,
    RULE_TABLE_ERROR_CODES,
    RuleEvaluation,
    RuleTable,
    RuleTableApplication,
    RuleTableError,
    apply_rule_table,
    build_expression_context,
    evaluate_rule_expression,
    find_matching_idempotency_key,
    idempotency_key,
    is_already_reported,
    split_idempotency_key,
)
from .rule_spec import (  # noqa: F401 - 规则条目与要素名的真源在 rule_spec.py
    ELEMENT_ANTIBIOTIC,
    ELEMENT_CANDIDATE,
    ELEMENT_CULTURE,
    ELEMENT_DIAGNOSIS,
    ELEMENT_OPERATION,
    ELEMENT_TEMPERATURE,
    RULE_R1_BASIC_CASE,
    RULE_R1_DIAGNOSIS,
    RULE_R1_OPERATION_APPLICABILITY,
    RULE_R1_OPERATION_INCISION_TYPE,
    RULE_R1_OPERATION_TIME_ORDER,
    RULE_R2_CULTURE_CORE,
    RULE_R2_CULTURE_RISK_FACTORS,
    RULE_R2_CULTURE_SUSCEPTIBILITY,
    RULE_R2_CULTURE_TIME_ORDER,
    RULE_R2_TEMPERATURE,
    RULE_R2_TEMPERATURE_SAMPLING,
    RULE_R3_INPATIENT_UNIT,
    RULE_R4_ANTIBIOTIC,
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
    RULE_R25_UNDERREPORT_RATE,
    RULE_R26_INCIDENCE_RATE,
    RULE_R27_INPATIENT_CENSUS,
    CENSUS_BASIS_ADMISSION,
    CENSUS_BASIS_DISCHARGE,
    CENSUS_BASIS_VALUES,
    DEFAULT_CENSUS_BASIS,
    RULES,
    SUMMARY_PRIORITY,
    SUMMARY_PRIORITY_CONFIRMED,
    SUMMARY_PRIORITY_VERSION,
    RuleSpec,
    basis_of,
)
from .summary import (  # noqa: F401 - 候选级汇总自成模块，此处转发保持既有引用可用
    DEFAULT_SUMMARY_POLICY,
    CandidateSummary,
    SummaryPolicy,
    summarize,
    summarize_record,
)
from .temperature import (  # noqa: F401 - 体温要素自成模块，此处转发保持既有引用可用
    TEMPERATURE_BASIS_REF,
    TEMPERATURE_MAX,
    TEMPERATURE_MIN,
    TEMPERATURE_MULTI_SOURCE_BASIS_REF,
    TEMPERATURE_SAMPLING_MISSING_LABEL,
    TEMPERATURE_SAMPLING_POLICY,
    TEMPERATURE_SAMPLING_WINDOW_DAYS,
    TemperatureChecker,
    TemperatureSamplingPolicy,
    check_temperature,
)
from .verdict import (  # noqa: F401 - 结论四值与 Verdict 的真源在 verdict.py
    RULE_VERSION_HISTORY,
    VERDICT_COMPLETE,
    VERDICT_CONFLICT,
    VERDICT_MISSING,
    VERDICT_UNDETERMINED,
    VERDICT_VALUES,
    Verdict,
    build_verdict,
)

# ---------------------------------------------------------------------------
# 要素与结论取值域
# ---------------------------------------------------------------------------

# 结论四值（complete / missing / conflict / undetermined）的**真源**在
# ``checkers/verdict.py``：那里同时写了取值域、语义、判定算子优先级与结论
# 生成契约。此处只做转发，便于既有引用 ``from ...rules import VERDICT_*``
# 继续可用，避免同一套口径在两个文件里各写一份而漂移。

#: 切口类型值域（附录 A.2.1，4 值）——真源在 ``checkers/operation.py``
#: （手术要素是该字段的判定方），从那里转发导入。

#: 感染与原发疾病的关系值域（附录 A.2.2 原文，**4 值**）——真源在
#: ``checkers/diagnosis.py``（诊断要素是该字段的判定方），此处转发。

#: 药物敏感试验结果值域（附录 A.2.2，3 值）——真源在
#: ``checkers/culture.py``（培养要素是该字段的判定方），从那里转发导入。
#: （``SUSCEPTIBILITY_RESULT_VALUES`` / ``CULTURE_CORE_FIELDS`` 见本文件顶部
#: ``from .culture import ...``。）

#: 体温取值域（℃，越界即判冲突）与采样窗（送检日期 ±N 日）、采样时点缺口名
#: 的**真源**在 ``checkers/temperature.py``（体温要素是该字段的判定方），
#: 从那里转发导入，既有引用 ``from ...rules import TEMPERATURE_*`` 继续可用。


# ---------------------------------------------------------------------------
# 共享前置判定（主键 / 跨科室归属 / 来源未取到）
#
# 这三条守卫与具体要素无关，已移到 ``checkers/guards.py`` 由五个要素共用：
# 同一件事只有一个判定口径，不会出现「诊断要素把来源未取到判成缺失、体温要素
# 判成不可判」这种同一批次里结论互相打架的情况。本模块以私有别名导入，
# 既有调用点不用改。
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 培养要素（WS/T 312—2023 附录 A.2.2）
#
# 判定实现在 ``checkers/culture.py``（培养要素自成模块：药敏值域、药敏空值语义、
# 时间序矛盾都在那边），此处只做转发，既有引用
# ``from ...rules import check_culture_core`` 不用改。
# ---------------------------------------------------------------------------


def check_culture_core(
    record: CaseRecord,
    *,
    source_views: Sequence[str],
    rule: RuleSpec = RULE_R2_CULTURE_CORE,
) -> Verdict:
    """培养要素检查器（转发到 ``checkers/culture.py``）。

    判定算子（顺序即优先级）：

    1. 主键不可派生（附录 A.1）→ ``undetermined``
    2. 送检日期晚于回报时间 / 同药多结果 / 药敏结果越界 → ``conflict``
    3. 病原体培养标本名称 / 送检日期 / 病原体名称 缺任一 → ``missing``
    4. 药敏整段为空 → ``undetermined``（**药敏未回报 ≠ 药敏阴性**）
    5. 药敏行不完整（有药无结果）→ ``undetermined``（列缺 result 的药名）
    6. 风险因素取到但为空数组（分不清「无」与「未记录」）→ ``undetermined``
    7. 其余 → ``complete``
    """

    return check_culture(record, source_views=source_views, rule=rule)


# ---------------------------------------------------------------------------
# 诊断要素（WS/T 312—2023 附录 A.2.1 / A.2.2）
#
# 判定实现在 ``checkers/diagnosis.py``（诊断要素自成模块：值域、拆分口径、
# 时间序允许窗声明都在那边），此处只做转发，既有引用
# ``from ...rules import check_diagnosis`` 不用改。
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 手术要素（WS/T 312—2023 附录 A.2.1「切口类型」）
#
# 判定实现在 ``checkers/operation.py``（手术要素自成模块：4 值域、要素适用性
# 声明、时间序允许窗声明都在那边），此处只做转发，既有引用
# ``from ...rules import check_operation`` 不用改。
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 抗菌药物要素（WS/T 312—2023 §6.3.5）
#
# 判定实现在 ``checkers/antibiotic.py``（抗菌药物要素自成模块：状态位词表、
# 空列表语义声明、用药时间允许窗声明都在那边），此处只做转发，既有引用
# ``from ...rules import check_antibiotic`` 不用改。
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 体温要素（WS/T 312—2023 附录 A.2.2 风险因素来源 + A.3.5 多来源比对）
#
# 判定实现在 ``checkers/temperature.py``（体温要素自成模块：值域、采样窗声明、
# 采样时点缺口口径都在那边），此处只做转发，既有引用
# ``from ...rules import check_temperature`` 不用改。
#
# 判定算子：
#
# 1. 主键不可派生（附录 A.1）→ ``undetermined``
# 2. 要素分散跨科室（附录 A.3.5）→ ``undetermined``
# 3. 来源未取到 / 体温单为空 → ``undetermined``（分不清「没测」与「没取到」）
# 4. 取值越界 / 同时刻多来源取值不一致 → ``conflict``
# 5. 体温时刻无法解析 → ``undetermined``（采样窗核不全，不猜）
# 6. 送检日期采样窗内无体温记录 → ``undetermined`` 并报**采样时点缺口**
#    （体温单本身在，缺的是时点，不判要素缺失）
# 7. 其余 → ``complete``（记录最近的采样时点）
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 检查器注册（注册表见 ``checkers/registry.py``）
# ---------------------------------------------------------------------------


# 五个要素检查器各自在 ``checkers/`` 下的同名模块里注册（诊断 diagnosis.py /
# 培养 culture.py / 手术 operation.py / 抗菌药物 antibiotic.py / 体温
# temperature.py），避免重复注册报错；此处不再重复注册体温要素。


def get_checker(element: str) -> ElementChecker:
    """按要素名取已注册的检查器。"""

    return REGISTRY.get(element)


def judge(record: CaseRecord, element: str) -> Verdict:
    """对一条病例记录判一个要素（判定链与评测脚本的统一入口）。"""

    return get_checker(element).run(record)
