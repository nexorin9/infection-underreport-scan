"""培养要素检查器（WS/T 312—2023 附录 A.2.2「医院感染情况」里的病原学四项）。

**这个要素管什么**：附录 A.2.2 里与病原学有关的四项是**病原体培养标本名称、
送检日期、病原体名称、药物敏感试验结果**。院感科做漏报筛查时，这四项必须能在
同一张监测表上对得上——回报单上写着「铜绿假单胞菌」，但送检日期空着、或药敏整段
没回报，这张监测表就交不出去；反过来，回报单上**没有**药敏，也不能当成「药敏阴性」
往上报。

**判定算子（按优先级，先到先得）**：

============================  ==========================================  ==========
条件                          结论                                        依据
============================  ==========================================  ==========
主键不可派生                  ``undetermined``（挂起，不猜、不合并）        附录 A.1
送检日期晚于回报时间          ``conflict``（时间序矛盾）                   附录 A.2.2
同一药物多个不同结果          ``conflict``（列各来源取值）                 附录 A.2.2 / A.3.5
药敏 ``result`` 越出三值域    ``conflict``（列实际取值 + 允许值域）        附录 A.2.2
标本名称 / 送检日期 / 病原体名称  ``missing``（列缺哪几项）                附录 A.2.2
药敏整段为空                  ``undetermined``（**未回报 ≠ 阴性**）        附录 A.2.2
药敏行不完整（有药无结果）    ``undetermined``（列缺哪几个药名）           附录 A.2.2
风险因素取到但为空数组        ``undetermined``（分不清「无」与「未记录」）  附录 A.2.2
其余                          ``complete``                                  附录 A.2.2
============================  ==========================================  ==========

**三处刻意的不猜**：

1. **药敏整段为空判 ``undetermined``，不是 ``missing``**：回报单上没有药敏这一段，
   既可能是**没做**药敏，也可能是**做了没回报**——两种情况在监测表上的填法完全
   不同（前者填「未做」，后者要补回报）。分不清就不能替检验科填，直接判不可判定
   交人工。把它判成「缺失」等于替检验科认领了「没做药敏」这个事实。
   **口径 v1 曾把它判成 missing，v2 起改判 undetermined**——升版记录见
   ``checkers/verdict.py`` 的 ``RULE_VERSION_HISTORY``。
2. **同一药物出现两个不同结果 → 冲突，不替院感科选边**：多来源登记（检验科回报单
   ↔ 手工登记本）会出现同一药物两个结果，这时要说清「以哪张表为准」，不能默默取
   一个（依据附录 A.3.5「医院感染信息的来源」）。
3. **风险因素取到但值为空数组 → 不可判定**：院内视图不区分「无风险因素」与「未记录
   风险因素」，两种情况都表现为空数组，按「无」采信就是替临床下了结论。

**与源产品的对应关系**：源产品对工具入参的声明式校验（``tools.py`` 的
``Tool.validate_arguments``）有一条纪律是**缺必填入参直接报错，不静默按空值通过**；
本轮培养要素把这条纪律落到业务语义上——「药敏这一段没回报」不允许静默落到任何
有业务含义的结论值（既不落齐备、也不落缺失），一律落到 ``undetermined``（拒判）。

**模块边界**：本模块只依赖 ``registry`` / ``rule_spec`` / ``guards`` / ``verdict``，
不 import ``checkers.rules``（避免与规则表互相 import 成环）。``checkers/rules.py``
保留 ``check_culture_core`` 这个名字做转发，既有引用不用改。
"""

from __future__ import annotations

import time
from typing import Any, Sequence

from ..normalize import CaseRecord
from .guards import primary_key_guard, text_value, verdict_from_rule
from .registry import REGISTRY, ElementChecker, InputField
from .rule_spec import (
    ELEMENT_CULTURE,
    RULE_R2_CULTURE_CORE,
    RULE_R2_CULTURE_RISK_FACTORS,
    RULE_R2_CULTURE_SUSCEPTIBILITY,
    RULE_R2_CULTURE_TIME_ORDER,
    RULE_R3_INPATIENT_UNIT,
    RuleSpec,
)
from .verdict import (
    VERDICT_COMPLETE,
    VERDICT_CONFLICT,
    VERDICT_MISSING,
    VERDICT_UNDETERMINED,
    Verdict,
)

# ---------------------------------------------------------------------------
# 值域与字段口径
# ---------------------------------------------------------------------------

#: 药物敏感试验结果值域（附录 A.2.2「药物敏感试验结果」，3 值）
#:
#: 院内回报单上写的就是「敏感 / 中介 / 耐药」三个词；出现第四种写法
#: （如「S」「R」「Intermediate」）说明回报单口径与监测表口径没对齐，
#: 此时不能替检验科翻译，直接判冲突让人核。
SUSCEPTIBILITY_RESULT_VALUES: tuple[str, ...] = ("敏感", "中介", "耐药")

#: 培养要素的三个必填字段（附录 A.2.2；第四项「药物敏感试验结果」单独判，
#: 因为它的空值语义有特殊口径——见模块 docstring 第 1 条）
CULTURE_CORE_FIELDS: tuple[tuple[str, str], ...] = (
    ("specimen_type", "病原体培养标本名称"),
    ("culture_send_date", "送检日期"),
    ("pathogen_name", "病原体名称"),
)

#: 药敏缺结果时挂的缺失要素名（与金标准 ``expected_missing_elements`` 对齐）
SUSCEPTIBILITY_MISSING_LABEL = "药物敏感试验结果"

#: 附录 A.2.2 的依据条款号（结论里逐条带出来）
CULTURE_BASIS_REF = "WS/T 312—2023 附录 A.2.2"


def _is_blank(value: Any) -> bool:
    """取值是否「等于没填」：``None`` 或纯空白字符串。

    ``0`` 与 ``False`` 不算空——住院次数 0 由主键守卫单独处理，不在这里混。
    """

    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    return False


def _susceptibility_rows(record: CaseRecord) -> list[tuple[str, str]]:
    """药敏行归一化成 ``(药名, 结果)`` 对。

    **整行全空视为没这行**：回报单上「药物名称」「敏感结果」两格都空的行是排版
    残留（检验科回报单常见），不是「做了药敏但结果空」——两者对监测表的意义
    不同，前者当没这行处理，后者走「药敏行不完整」那条算子。
    """

    rows: list[tuple[str, str]] = []
    for row in record.susceptibility or []:
        drug = text_value(row.get("drug"))
        result = text_value(row.get("result"))
        if not drug and not result:
            continue
        rows.append((drug, result))
    return rows


# ---------------------------------------------------------------------------
# 判定
# ---------------------------------------------------------------------------


def check_culture(
    record: CaseRecord,
    *,
    source_views: Sequence[str],
    rule: RuleSpec = RULE_R2_CULTURE_CORE,
) -> Verdict:
    """培养要素检查器（附录 A.2.2 病原学四项 + 风险因素空值语义）。

    判定算子的顺序与理由见模块 docstring 的表格。要点：

    * **冲突优先于缺失**：时间序矛盾、同药多结果、结果越界都是「两处打架」，
      必须先定以哪边为准；缺字段可以在人工核对时顺手补上。
    * **证据不足一律 ``undetermined``**：药敏未回报、药敏行不完整、风险因素
      空数组，都不猜。
    """

    started = time.perf_counter()
    views = tuple(source_views)

    guard = primary_key_guard(
        record,
        RULE_R3_INPATIENT_UNIT,
        views,
        started,
        element=ELEMENT_CULTURE,
    )
    if guard is not None:
        return guard

    rows = _susceptibility_rows(record)

    # —— 冲突 ①：送检日期晚于回报时间（时间序矛盾）——
    send_date = record.culture_send_date
    report_time = record.culture_report_time
    if send_date and report_time and send_date > report_time.date():
        return verdict_from_rule(
            record,
            RULE_R2_CULTURE_TIME_ORDER,
            views,
            VERDICT_CONFLICT,
            detail=(
                "送检日期晚于回报时间：时间序矛盾，需人工核对是送检日期录错、"
                "还是回报时间录错。"
            ),
            conflict=[
                f"送检日期 {send_date.isoformat()} 晚于回报时间 {report_time.isoformat()}"
            ],
            started=started,
        )

    # —— 冲突 ②/③：同一药物多个不同结果 / 药敏结果越出三值域 ——
    by_drug: dict[str, set[str]] = {}
    for drug, result in rows:
        by_drug.setdefault(drug, set()).add(result)
    problematic: dict[str, set[str]] = {}
    out_of_domain = False
    for drug, result in rows:
        if not result:
            continue
        if len(by_drug.get(drug, ())) > 1:
            problematic.setdefault(drug, set()).add(result)
        if result not in SUSCEPTIBILITY_RESULT_VALUES:
            out_of_domain = True
            problematic.setdefault(drug, set()).add(result)
    if problematic:
        conflict_items: list[str] = []
        for drug in sorted(problematic):
            for result in sorted(problematic[drug]):
                conflict_items.append(f"药敏 {drug}: {result}")
        if out_of_domain:
            conflict_items.append(
                "附录 A.2.2 允许值域: " + " / ".join(SUSCEPTIBILITY_RESULT_VALUES)
            )
        return verdict_from_rule(
            record,
            RULE_R2_CULTURE_SUSCEPTIBILITY,
            views,
            VERDICT_CONFLICT,
            detail=(
                "药敏取值不一致或越界（附录 A.2.2 / A.3.5）：需人工核对以哪张表为准，"
                "本产品不替院感科选边。"
            ),
            conflict=conflict_items,
            started=started,
        )

    # —— 缺失：标本名称 / 送检日期 / 病原体名称 缺任一 ——
    absent = [
        label
        for attr, label in CULTURE_CORE_FIELDS
        if _is_blank(getattr(record, attr, None))
    ]
    if absent:
        return verdict_from_rule(
            record,
            rule,
            views,
            VERDICT_MISSING,
            detail="缺少必需要素：" + "、".join(absent),
            missing=absent,
            started=started,
        )

    # —— 不可判定 ①：药敏整段为空（未回报 ≠ 阴性）——
    if not rows:
        return verdict_from_rule(
            record,
            RULE_R2_CULTURE_SUSCEPTIBILITY,
            views,
            VERDICT_UNDETERMINED,
            detail=(
                "药敏整段为空：药敏未回报，不等于药敏阴性，无法判定药敏结果是否齐备。"
                "回报单上既没有药名也没有结果时分不清「未做药敏」与「做了未回报」，"
                "本产品不替检验科填，判不可判定交人工。"
            ),
            started=started,
        )

    # —— 不可判定 ②：药敏行不完整（有药无结果 / 有结果无药名）——
    incomplete: list[str] = []
    for drug, result in rows:
        if not result:
            incomplete.append(f"{drug or '(未填药名)'}（缺敏感结果）")
        elif not drug:
            incomplete.append(f"{result}（缺药名）")
    if incomplete:
        return verdict_from_rule(
            record,
            RULE_R2_CULTURE_SUSCEPTIBILITY,
            views,
            VERDICT_UNDETERMINED,
            detail=(
                "药敏部分缺失：以下药物缺敏感结果或缺药名——"
                + "、".join(incomplete)
                + "。有药名说明检验科做了药敏、只是结果没回；未回报不等于阴性，"
                "判不可判定并退回检验科补回报。"
            ),
            missing=[SUSCEPTIBILITY_MISSING_LABEL],
            started=started,
        )

    # —— 不可判定 ③：风险因素取到但为空数组（分不清「无」与「未记录」）——
    if record.risk_factors is not None and not record.risk_factors:
        return verdict_from_rule(
            record,
            RULE_R2_CULTURE_RISK_FACTORS,
            views,
            VERDICT_UNDETERMINED,
            detail=(
                "医院感染风险因素取到但为空：该视图不区分「无风险因素」与「未记录」，"
                "要素不可判读（不按「无风险因素」采信）"
            ),
            started=started,
        )

    return verdict_from_rule(
        record,
        rule,
        views,
        VERDICT_COMPLETE,
        detail=(
            "培养要素齐备：病原体培养标本名称 / 送检日期 / 病原体名称 / "
            "药物敏感试验结果"
        ),
        started=started,
    )


# ---------------------------------------------------------------------------
# 检查器注册
# ---------------------------------------------------------------------------


class CultureChecker(ElementChecker):
    """培养要素检查器（附录 A.2.2 病原学四项）。"""

    element = ELEMENT_CULTURE
    name = "culture-element"
    description = (
        "判病原学四项（标本名称 / 送检日期 / 病原体名称 / 药物敏感试验结果）是否齐备；"
        "药敏未回报判不可判定，不按阴性采信"
    )
    basis_ref = CULTURE_BASIS_REF
    source_views = ("LIS_培养视图",)
    inputs = {
        "specimen_no": InputField(
            name="specimen_no",
            type="string",
            description="标本号（标本主键，同一标本的多行药敏归到同一条）",
        ),
        "specimen_type": InputField(
            name="specimen_type",
            type="string",
            description="病原体培养标本名称",
            required=True,
        ),
        "pathogen_name": InputField(
            name="pathogen_name",
            type="string",
            description="病原体名称（同名不同属不合并）",
            required=True,
        ),
        "susceptibility": InputField(
            name="susceptibility",
            type="array",
            description=(
                "药物敏感试验结果 [{drug, result}]；每行的 result ∈ "
                "敏感 / 中介 / 耐药，整段为空判不可判定（未回报 ≠ 阴性）"
            ),
            required=True,
        ),
        "culture_send_date": InputField(
            name="culture_send_date",
            type="date",
            description="送检日期（必填；与回报时间做时间序核对）",
            required=True,
        ),
        "culture_report_time": InputField(
            name="culture_report_time",
            type="datetime",
            description="回报时间（送检日期晚于回报时间即判冲突）",
        ),
    }

    def check(self, record: CaseRecord, source_views: Sequence[str] | None = None) -> Verdict:
        return check_culture(record, source_views=tuple(source_views or self.source_views))


REGISTRY.register(CultureChecker())


def get_checker() -> CultureChecker:
    """取已注册的培养要素检查器。"""

    return REGISTRY.get(ELEMENT_CULTURE)  # type: ignore[return-value]
