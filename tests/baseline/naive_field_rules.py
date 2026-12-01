"""朴素逐字段规则基线（benchmark 对照臂）。

**这个文件是什么**：一份「信息科同学用 if/else 写两天」的对照实现 —— 拿同一份
病例事实，按字段逐个判「有没有填」「值在不在枚举里」，得出一个结论。**它不**
做本轮产品的三件事：

1. **不做同要素多来源比对**（附录 A.3.5）：同一药品出现两个药敏结果、同一时刻
   两条体温取值，它只取第一条 / 只看第一条，不发现差集 —— 落到「二选一」。
2. **不拒判**：证据不足（药敏整段未回报、风险因素空数组、视图没取到、住院次数
   非法、体温单为空）它一律挑一个**有业务含义**的结论（齐备或缺失），不落
   ``undetermined``。这是它最要命的差别：把「没取到 / 未回报」当成「齐备」，
   等于替检验科与临床认领了一个事实。
3. **不做口径声明 / 采样窗 / 要素适用性**：手术要素在它看来「没有手术记录 =
   不适用 = 齐备」，体温采样窗（送检日期 ±1 日内有没有采样）它不查。

**为什么要有它**：只报引擎自己的 precision / recall，说服力有限 —— 任何判定器
都能在自己的夹具上刷高分。真正能证明「核心能力有价值」的是**同输入、同标签**
下与朴素做法逐条对拍：引擎在**冲突子集**与**应判不出子集**上必须严格优于基线，
否则本轮核心能力（注册表 + 沙箱 + 冲突检测 + 拒判）就没有价值，得回去改引擎。

**独立性纪律**（由 ``tests/test_bench_checkers.py`` 机器断言）：

* 本模块**只依赖标准库**，不 import 任何 ``infection_scan.*`` —— 基线不得复用
  被测实现，否则「对照」就是自己跟自己比；
* 值域常量在本文件内**独立写死**（朴素脚本本来就会把枚举硬编码在脚本里）；
  ``tests/test_bench_checkers.py`` 另有一条断言把这些常量与产品侧常量逐条比对，
  防止「基线枚举写错」被误读成「引擎更强」；
* 本模块**不读金标准、不写标签** —— 它只看输入事实。

**输入与输出**：输入是金标准行里的 ``input`` 事实字典（与判定内核共享同一份
输入）；输出是 :class:`NaiveVerdict`（结论值 + 一句人话说明）。结论值只有
``complete`` / ``missing`` / ``conflict`` 三种 —— **没有** ``undetermined``。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

#: 结论取值域（**只有三个** —— 基线不会拒判）
VERDICT_COMPLETE = "complete"
VERDICT_MISSING = "missing"
VERDICT_CONFLICT = "conflict"

#: 基线能给出的全部结论（与产品的四值不同：没有 undetermined）
NAIVE_VERDICT_VALUES: tuple[str, ...] = (VERDICT_COMPLETE, VERDICT_MISSING, VERDICT_CONFLICT)

#: 要素名（与金标准 ``element`` 字段一致）
ELEMENT_DIAGNOSIS = "诊断"
ELEMENT_CULTURE = "培养"
ELEMENT_OPERATION = "手术"
ELEMENT_ANTIBIOTIC = "抗菌药物"
ELEMENT_TEMPERATURE = "体温"

#: WS/T 312—2023 附录 A.2.1 切口类型 4 值（本文件内独立写死）
INCISION_TYPE_VALUES: tuple[str, ...] = (
    "清洁切口",
    "清洁－污染切口",
    "污染切口",
    "感染切口",
)

#: WS/T 312—2023 附录 A.2.2 药物敏感试验结果 3 值（本文件内独立写死）
SUSCEPTIBILITY_RESULT_VALUES: tuple[str, ...] = ("敏感", "中介", "耐药")

#: WS/T 312—2023 附录 A.2.2 感染与原发疾病的关系 4 值（本文件内独立写死）
INFECTION_RELATION_VALUES: tuple[str, ...] = (
    "无影响",
    "加重病情",
    "直接死亡",
    "间接死亡",
)

#: 体温取值域（℃）—— 附录 A.2.2 相关；越界即冲突
TEMPERATURE_MIN = 30.0
TEMPERATURE_MAX = 45.0


@dataclass(frozen=True)
class NaiveVerdict:
    """基线给出的一条结论。

    刻意**不带** ``basis_ref`` / ``source_views`` / ``duration_ms``：朴素脚本
    不查依据条款号、不记来源清单、不测单步耗时 —— 这三样正是本轮引擎的产物，
    差在哪儿由 benchmark 报告逐条列出来。
    """

    verdict: str
    detail: str = ""

    def as_row(self) -> dict[str, str]:
        """展开成可落盘的标量行。"""

        return {"verdict": self.verdict, "detail": self.detail}


def _text(value: Any) -> str:
    """取值转成去空白的文本；``None`` → 空串。"""

    if value is None:
        return ""
    return str(value).strip()


def _rows(value: Any) -> list[dict[str, Any]]:
    """把事实里的列表字段规整成「字典条目列表」；不是列表 → 空列表。"""

    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


# ---------------------------------------------------------------------------
# 逐要素判定（直白 if/else，不做多来源比对、不拒判）
# ---------------------------------------------------------------------------


def _check_culture(facts: Mapping[str, Any]) -> NaiveVerdict:
    """培养要素：标本名称 / 送检日期 / 病原体名称三项逐个判有没有填。

    **基线不做的事**：药敏整段为空照样判齐备（引擎判不可判定）；同一药品两个
    药敏结果只当第一条（引擎判冲突并列差集）；风险因素空数组看不见。
    """

    absent: list[str] = []
    if not _text(facts.get("specimen_type")):
        absent.append("病原体培养标本名称")
    if not _text(facts.get("culture_send_date")):
        absent.append("送检日期")
    if not _text(facts.get("pathogen_name")):
        absent.append("病原体名称")
    if absent:
        return NaiveVerdict(VERDICT_MISSING, "缺少必需要素：" + "、".join(absent))

    send_date = _text(facts.get("culture_send_date"))
    report_time = _text(facts.get("culture_report_time"))
    if report_time and send_date > report_time[:10]:
        return NaiveVerdict(VERDICT_CONFLICT, "送检日期晚于回报时间")

    for row in _rows(facts.get("susceptibility")):
        result = _text(row.get("result"))
        if result and result not in SUSCEPTIBILITY_RESULT_VALUES:
            return NaiveVerdict(VERDICT_CONFLICT, "药敏结果取值不在三值域内：" + result)

    return NaiveVerdict(VERDICT_COMPLETE, "病原学三项已填")


def _check_diagnosis(facts: Mapping[str, Any]) -> NaiveVerdict:
    """诊断要素：疾病诊断列表有没有 + 感染关系取值在不在 4 值域内。

    **基线不做的事**：感染诊断与疾病诊断取交集再比差集（引擎判冲突）；诊断时间
    与送检日期的时间序核对（引擎按口径声明判冲突或不可判定）。
    """

    if not _rows(facts.get("diagnosis")):
        return NaiveVerdict(VERDICT_MISSING, "没有疾病诊断记录")

    relation = _text(facts.get("infection_relation"))
    if relation and relation not in INFECTION_RELATION_VALUES:
        return NaiveVerdict(VERDICT_CONFLICT, "感染与原发疾病的关系取值不在 4 值域内：" + relation)

    return NaiveVerdict(VERDICT_COMPLETE, "疾病诊断已填")


def _check_operation(facts: Mapping[str, Any]) -> NaiveVerdict:
    """手术要素：切口类型有没有填、值在不在 4 值域内。

    **基线不做的事**：不区分「无手术记录」与「手术信息没取到」—— 空列表一律
    当「本次住院没做手术，要素不适用 → 齐备」（引擎在口径未声明前判不可判定）；
    不做手术时间与感染日期的允许窗核对。
    """

    entries = _rows(facts.get("operation"))
    if not entries:
        return NaiveVerdict(VERDICT_COMPLETE, "本次住院没有手术记录，手术要素不适用")

    for entry in entries:
        value = _text(entry.get("incision_type"))
        if value and value not in INCISION_TYPE_VALUES:
            return NaiveVerdict(VERDICT_CONFLICT, "切口类型取值不在 4 值域内：" + value)

    for entry in entries:
        if not _text(entry.get("incision_type")):
            return NaiveVerdict(VERDICT_MISSING, "缺少切口类型")

    return NaiveVerdict(VERDICT_COMPLETE, "切口类型已填")


def _check_antibiotic(facts: Mapping[str, Any]) -> NaiveVerdict:
    """抗菌药物要素：医嘱有没有取到 + 停嘱时间有没有早于开嘱时间。

    **基线不做的事**：不看状态位（因此分不清「已停」与「未开具」，引擎判不可
    判定）；不做状态位与起止时间互相印证（引擎判冲突）。
    """

    orders = _rows(facts.get("antibiotic_order"))
    if not orders:
        return NaiveVerdict(VERDICT_COMPLETE, "本次住院没有抗菌药物医嘱")

    for order in orders:
        start = _text(order.get("start"))
        stop = _text(order.get("stop"))
        if start and stop and stop < start:
            return NaiveVerdict(
                VERDICT_CONFLICT,
                "停嘱时间早于开嘱时间：" + (_text(order.get("name")) or "(未填药名)"),
            )

    return NaiveVerdict(VERDICT_COMPLETE, "抗菌药物医嘱已取到")


def _check_temperature(facts: Mapping[str, Any]) -> NaiveVerdict:
    """体温要素：有没有体温记录 + 每条取值在不在 [30, 45] ℃ 内。

    **基线不做的事**：不查 38.5℃ 采样时点（送检日期 ±1 日窗内有没有采样），
    也不做同一时刻多来源取值的比对（引擎判冲突）。体温单为空时它判「齐备」。
    """

    rows = _rows(facts.get("temperature"))
    if not rows:
        return NaiveVerdict(VERDICT_COMPLETE, "没有体温记录，体温要素不适用")

    for row in rows:
        raw = row.get("value")
        if raw is None or not _text(raw):
            continue
        try:
            value = float(_text(raw))
        except ValueError:
            return NaiveVerdict(VERDICT_CONFLICT, "体温取值不是数值：" + _text(raw))
        if value < TEMPERATURE_MIN or value > TEMPERATURE_MAX:
            return NaiveVerdict(
                VERDICT_CONFLICT,
                "体温取值不在允许值域内：" + _text(raw),
            )

    return NaiveVerdict(VERDICT_COMPLETE, "体温记录已取到")


#: 要素 → 判定函数
_ELEMENT_CHECKS = {
    ELEMENT_DIAGNOSIS: _check_diagnosis,
    ELEMENT_CULTURE: _check_culture,
    ELEMENT_OPERATION: _check_operation,
    ELEMENT_ANTIBIOTIC: _check_antibiotic,
    ELEMENT_TEMPERATURE: _check_temperature,
}


def naive_check(facts: Mapping[str, Any], element: str) -> NaiveVerdict:
    """对一份病例事实判一个要素（与判定内核共享同一份输入）。

    参数
    ----
    facts:
        金标准行里的 ``input`` 事实字典（只含事实与数据质量噪声，不含标签）。
    element:
        要素名（诊断 / 培养 / 手术 / 抗菌药物 / 体温）。

    未知要素 → 判「缺失」而不是抛异常：朴素脚本遇到没见过的字段就是「没填」。
    """

    checker = _ELEMENT_CHECKS.get(element)
    if checker is None:
        return NaiveVerdict(VERDICT_MISSING, "未知要素：" + str(element))
    return checker(facts)


def naive_check_all(facts: Mapping[str, Any], elements: Sequence[str]) -> dict[str, NaiveVerdict]:
    """一次判多个要素（批处理用）。"""

    return {element: naive_check(facts, element) for element in elements}
