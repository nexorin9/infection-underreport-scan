"""漏报率（WS/T 312—2023 §6.2.2）与发病(例次)率（附录 A.4.1）复算。

**这一层回答的问题是「院感科自己报得怎么样」**：判定链判的是「这条病例的监测
最小数据量齐不齐」，差异比对（``diff/reconcile.py``）判的是「这一批里哪些还没
报」；而周报上那个百分比，必须能**按公式复算出来** —— 不是另外算的数。

**两个公式（标准原文）**：

* §6.2.2 漏报率 =（指定时间段内实际发生医院感染病例数 − 同期报告的医院感染
  病例数）/ 同期实际发生医院感染病例总数 × 100%
* 附录 A.4.1 医院感染发病(例次)率 =（指定时间段内医院感染新发病例(例次)数）/
  同期住院患者总数 × 100%

**分子分母都只取已确认记录**（本模块的核心纪律）：

院内的「实际发生医院感染病例」= **医师已确认**的感染病例（状态 ``confirmed``
或 ``reported``）。候选草稿（``draft``）、退回补录（``returned``）、医师驳回
（``rejected``）、撤回（``withdrawn``）**一律不进分母** —— 未经医师确认的候选
进分母，漏报率立刻虚高：一个还没人看过的新候选会被算成「漏报」。

**分母为 0 不返回 0**：本期一条已确认病例都没有时，漏报率**不适用**（分母为零
的百分比没有意义），本模块返回 ``status='undetermined_rate'`` + 明确文案，
**不返回 0 冒充有效值** —— 0% 与「不适用」在周报上是两件完全不同的事。

**一次复算只用一个口径版本**：口径升版后，新旧两版的结论不能混着算 ——
跨版本混算 → **拒绝**并报 ``MIXED_RULE_VERSION``（不静默挑一个版本用）。

**发病例次率的分母不来自候选表**：分母是「同期住院患者总数」，只能从**住院
视图按监测月份统计**（``ingest/census.py``）。从候选表反推是错的 —— 候选表里
只有感染病例，把它当分母等于把分母缩成感染面，算出来的率恒等于 100%。
「同期住院患者总数」按入院日期还是出院日期落月，标准没规定，属院内细则
（口径条目 R27，**经验推断 · 待院方确认**）。

**与源产品的对应关系**：源产品（``agents.py``）在最终答案落地前跑一组
``final_answer_checks`` 校验，**不通过就抛错** —— 不合格的数字绝不静默通过。
本轮把这条纪律落到复算上：口径版本混着算 → 拒绝；分母为零 → 显式「不适用」
而不是 0；已上报缺回执 → 拒绝（``reported`` 的凭据是回执号，见任务 id 13）。
**有意改写一处**：源产品是「不合格就抛错、整批崩掉」，本轮对**单条记录**的
问题（缺回执、状态越界）也走「拒绝并说明」，但对**整批口径不一致**才中止
复算 —— 院感科宁可看到「这批数据不能算」这句话，也不要一个算错的百分比。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Protocol, Sequence

from ..checkers.rule_spec import (
    CENSUS_BASIS_ADMISSION,
    CENSUS_BASIS_DISCHARGE,
    CENSUS_BASIS_VALUES,
    DEFAULT_CENSUS_BASIS,
    RULE_R25_UNDERREPORT_RATE,
    RULE_R26_INCIDENCE_RATE,
    RULE_R27_INPATIENT_CENSUS,
)
from ..checkers.verdict import RULE_VERSION
from ..confirm.state_machine import (
    CONFIRMED_STATUSES,
    LIFECYCLE_STATUSES,
    REPORTED_STATUSES,
    STATUS_CONFIRMED,
    STATUS_DRAFT,
    STATUS_PENDING,
    STATUS_REJECTED,
    STATUS_REPORTED,
    STATUS_RETURNED,
    STATUS_WITHDRAWN,
)

__all__ = [
    "CENSUS_BASIS_ADMISSION",
    "CENSUS_BASIS_DISCHARGE",
    "CENSUS_BASIS_VALUES",
    "CONFIRMED_STATUSES",
    "DEFAULT_CENSUS_BASIS",
    "LIFECYCLE_STATUSES",
    "METRIC_INCIDENCE_RATE",
    "METRIC_UNDERREPORT_RATE",
    "METRICS_ERROR_CODES",
    "REPORTED_STATUSES",
    "STATUS_CONFIRMED",
    "STATUS_DRAFT",
    "STATUS_PENDING",
    "STATUS_REJECTED",
    "STATUS_REPORTED",
    "STATUS_RETURNED",
    "STATUS_WITHDRAWN",
    "STATUS_UNDETERMINED_RATE",
    "STATUS_VALUE_OK",
    "ConfirmedCase",
    "InpatientCensus",
    "MappingInpatientCensus",
    "MetricSelection",
    "MetricsBundle",
    "MetricsError",
    "RateResult",
    "case_from_row",
    "compute_incidence_rate",
    "compute_metrics",
    "compute_underreport_rate",
    "select_confirmed",
]


# ---------------------------------------------------------------------------
# 生命周期状态（与确认门状态机同一套词表 —— 真源在 confirm.state_machine）
# ---------------------------------------------------------------------------
#
#: 七态词表由 :mod:`infection_scan.confirm.state_machine` 定义，本模块**转发**
#: 而不是另抄一份：确认门与指标层说的是同一件事，抄两份迟早会漂。
#:
#: ``draft`` 候选草稿（要素未齐，医师还没看过）／``confirmed`` 院内事实
#: （医师已确认）／``reported`` 已上报（以回执号为凭）／``rejected`` 医师驳回
#: ／``returned`` 退回补录／``pending`` 写回失败待重投（**上报意向**的状态，
#: 不是候选的状态）／``withdrawn`` 撤回（保留原记录）。
#:
#: **计入「已确认」的状态**：分子分母都只取 ``confirmed`` 与 ``reported``。
#: ``pending`` **不计入**：它是**上报意向**的状态（写回失败待重投），候选本身
#: 在写入失败那一刻的状态仍是 ``confirmed`` —— 已确认但尚未上报，正是漏报率
#: 分子要抓的那一类。

#: 指标标识
METRIC_UNDERREPORT_RATE = "underreport_rate"
METRIC_INCIDENCE_RATE = "incidence_rate"

#: 复算结果状态：值有效 / 不适用（分母为 0）
STATUS_VALUE_OK = "ok"
STATUS_UNDETERMINED_RATE = "undetermined_rate"

#: 监测月份格式（``YYYY-MM``）
_PERIOD_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")

#: 稳定错误码 → 一句话说明
METRICS_ERROR_CODES: dict[str, str] = {
    "MIXED_RULE_VERSION": "一次复算只用一个口径版本；跨版本混算已拒绝，不出数",
    "METRICS_RULE_VERSION_MISSING": "口径版本为空，不能复算",
    "METRICS_PERIOD_INVALID": "监测月份格式非法（应为 YYYY-MM）",
    "METRICS_RECORD_INVALID": "记录缺病例主键或例次数非法",
    "METRICS_STATUS_UNKNOWN": "记录状态取值不在生命周期词表内",
    "METRICS_RECEIPT_MISSING": "状态为已上报但没有回执号（已上报以回执号为凭）",
    "METRICS_INPATIENT_TOTAL_MISSING": "同期住院患者总数取不到（住院视图未取到）",
    "METRICS_INPATIENT_TOTAL_INVALID": "同期住院患者总数非法（负数或非整数）",
    "METRICS_CENSUS_BASIS_UNKNOWN": "住院患者总数的计数基准取值不在允许值域内",
}


class MetricsError(ValueError):
    """复算错误（带稳定错误码 ``code``）。"""

    def __init__(self, message: str, code: str = "METRICS_RECORD_INVALID") -> None:
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------
# 输入结构
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ConfirmedCase:
    """一条进入复算的监测记录（候选台账里的一行）。

    * ``case_key`` —— 病例主键（HMAC 派生，不含姓名 / 床号 / 身份证）；
    * ``period`` —— 监测月份（``YYYY-MM``）；
    * ``rule_version`` —— 这条结论是按哪版口径判的；
    * ``status`` —— 生命周期状态（见 :data:`LIFECYCLE_STATUSES`）；
    * ``episode_count`` —— **例次数**（一次住院里的多次感染 = 多例次，默认 1）；
    * ``receipt`` —— 回执号（状态为 ``reported`` 时**必填**）。
    """

    case_key: str
    period: str
    rule_version: str
    status: str
    episode_count: int = 1
    receipt: str = ""
    #: 科室编码 / 名称（周报的「科室感染谱」按这两个字段归并；缺省为空）
    dept_code: str = ""
    dept_name: str = ""
    #: 病原体名称（周报的科室感染谱按病原体分布归并；缺省为空）
    pathogen_names: tuple[str, ...] = ()

    def validate(self) -> None:
        """记录自检：主键、状态、例次数、回执都要站得住。"""

        if not str(self.case_key or "").strip():
            raise MetricsError(
                "复算记录缺病例主键（case_key 为空）", "METRICS_RECORD_INVALID"
            )
        if self.status not in LIFECYCLE_STATUSES:
            raise MetricsError(
                f"记录状态取值非法：{self.status!r} 不在 {LIFECYCLE_STATUSES} 内",
                "METRICS_STATUS_UNKNOWN",
            )
        if int(self.episode_count or 0) < 1:
            raise MetricsError(
                f"例次数非法：{self.episode_count!r}（至少 1）",
                "METRICS_RECORD_INVALID",
            )
        if self.status in REPORTED_STATUSES and not str(self.receipt or "").strip():
            raise MetricsError(
                f"记录 {self.case_key} 状态为已上报但没有回执号"
                "（已上报以回执号为凭）",
                "METRICS_RECEIPT_MISSING",
            )

    @property
    def is_confirmed(self) -> bool:
        """这条记录是否计入「已确认」（分子分母都只取这些）。"""

        return self.status in CONFIRMED_STATUSES

    @property
    def is_reported(self) -> bool:
        """这条记录是否计入「已报告」（分子里要减掉的那部分）。"""

        return self.status in REPORTED_STATUSES


def case_from_row(row: Mapping[str, Any]) -> ConfirmedCase:
    """从台账行 / JSON 对象构造一条 :class:`ConfirmedCase`。

    缺字段按「空」处理（不猜）：``episode_count`` 缺省 1，``receipt`` 缺省空串。
    ``pathogen_names`` 认列表或分号分隔的字符串两种形态（台账导出两种都常见）。
    """

    raw_pathogens = row.get("pathogen_names", ())
    if isinstance(raw_pathogens, str):
        pathogens = tuple(
            item.strip() for item in raw_pathogens.split(";") if item.strip()
        )
    elif isinstance(raw_pathogens, (list, tuple)):
        pathogens = tuple(str(item).strip() for item in raw_pathogens if str(item).strip())
    else:
        pathogens = ()

    return ConfirmedCase(
        case_key=str(row.get("case_key", "") or ""),
        period=str(row.get("period", "") or ""),
        rule_version=str(row.get("rule_version", "") or ""),
        status=str(row.get("status", "") or ""),
        episode_count=int(row.get("episode_count", 1) or 1),
        receipt=str(row.get("receipt", "") or ""),
        dept_code=str(row.get("dept_code", "") or ""),
        dept_name=str(row.get("dept_name", "") or ""),
        pathogen_names=pathogens,
    )


# ---------------------------------------------------------------------------
# 住院患者总数（分母来源）
# ---------------------------------------------------------------------------


class InpatientCensus(Protocol):
    """同期住院患者总数的读取协议。

    实现方可以是住院视图读出来的统计（``ingest/census.py``），也可以是测试
    或人工填报的映射。**本模块不从候选表反推分母** —— 候选表里只有感染病例，
    拿它当分母等于把分母缩成感染面。
    """

    def count_for(self, period: str) -> int:
        """该监测月份的同期住院患者总数；取不到 → 抛 ``MetricsError``。"""
        ...

    def periods(self) -> Sequence[str]:
        """统计到的监测月份（升序）。"""
        ...


class MappingInpatientCensus:
    """由 ``{监测月份: 住院患者数}`` 映射构成的住院患者统计。"""

    def __init__(self, counts: Mapping[str, int]) -> None:
        self._counts = {str(key): int(value) for key, value in counts.items()}

    def count_for(self, period: str) -> int:
        key = str(period or "").strip()
        if key not in self._counts:
            raise MetricsError(
                f"监测月份 {key} 的同期住院患者总数未取到",
                "METRICS_INPATIENT_TOTAL_MISSING",
            )
        return self._counts[key]

    def periods(self) -> Sequence[str]:
        return tuple(sorted(self._counts))


# ---------------------------------------------------------------------------
# 复算结果
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RateResult:
    """一个比率的复算结果。

    * ``basis_ref`` —— 依据条款号（漏报率 §6.2.2 / 发病例次率 附录 A.4.1）；
    * ``rule_version`` —— 本次复算所用的口径版本；
    * ``period`` —— 统计区间（监测月份）；
    * ``value`` —— 比率值（百分数）；**分母为 0 时为 ``None``**（不适用）；
    * ``status`` —— ``ok`` / ``undetermined_rate``；
    * ``note`` —— 复算说明（分子分母各是多少、为什么不适用的文案）。
    """

    metric: str
    metric_label: str
    basis_ref: str
    rule_id: str
    rule_version: str
    period: str
    numerator: float
    denominator: float
    value: float | None
    status: str = STATUS_VALUE_OK
    note: str = ""
    counts: Mapping[str, int] = field(default_factory=dict)

    @property
    def is_applicable(self) -> bool:
        """这个比率本 期是否适用（分母非 0）。"""

        return self.status == STATUS_VALUE_OK and self.value is not None

    def display(self) -> str:
        """人读一行（周报 / 终端直接用）。"""

        if not self.is_applicable:
            return f"{self.metric_label}：不适用（{self.note}）"
        return (
            f"{self.metric_label}：{self.value:.2f}%"
            f"（{self.basis_ref} / {self.rule_version} / {self.period}）"
        )

    def as_row(self) -> dict[str, str]:
        """展开成可落盘的标量行（CSV / JSON 通用）。"""

        return {
            "metric": self.metric,
            "metric_label": self.metric_label,
            "basis_ref": self.basis_ref,
            "rule_id": self.rule_id,
            "rule_version": self.rule_version,
            "period": self.period,
            "numerator": f"{self.numerator:g}",
            "denominator": f"{self.denominator:g}",
            "value": "" if self.value is None else f"{self.value:.4f}",
            "status": self.status,
            "note": self.note,
            "counts": ";".join(f"{k}={v}" for k, v in sorted(self.counts.items())),
        }


@dataclass(frozen=True)
class MetricSelection:
    """复算时挑出来的记录（分口径版本校验后的结果）。"""

    period: str
    rule_version: str
    confirmed: tuple[ConfirmedCase, ...] = ()
    excluded: Mapping[str, int] = field(default_factory=dict)
    excluded_other_period: int = 0

    @property
    def confirmed_case_keys(self) -> frozenset[str]:
        """已确认的**病例**主键集合（同一病例多标本 / 多条记录只计一次）。"""

        return frozenset(case.case_key for case in self.confirmed)

    @property
    def reported_case_keys(self) -> frozenset[str]:
        """已报告的病例主键集合。"""

        return frozenset(case.case_key for case in self.confirmed if case.is_reported)

    @property
    def confirmed_case_count(self) -> int:
        """已确认感染病例数（去重后）。"""

        return len(self.confirmed_case_keys)

    @property
    def reported_case_count(self) -> int:
        """已报告病例数（去重后）。"""

        return len(self.reported_case_keys)

    @property
    def confirmed_episode_count(self) -> int:
        """已确认例次数（同一病例多次感染各计一次例次）。"""

        return sum(int(case.episode_count) for case in self.confirmed)


@dataclass(frozen=True)
class MetricsBundle:
    """一次复算的两个比率（漏报率 + 发病例次率）。"""

    period: str
    rule_version: str
    underreport_rate: RateResult
    incidence_rate: RateResult
    selection: MetricSelection

    def as_rows(self) -> list[dict[str, str]]:
        return [self.underreport_rate.as_row(), self.incidence_rate.as_row()]


# ---------------------------------------------------------------------------
# 口径版本与记录挑选
# ---------------------------------------------------------------------------


def _validate_period(period: str) -> str:
    text = str(period or "").strip()
    if not _PERIOD_RE.match(text):
        raise MetricsError(
            f"监测月份格式非法：{period!r}（应为 YYYY-MM）", "METRICS_PERIOD_INVALID"
        )
    return text


def select_confirmed(
    records: Iterable[ConfirmedCase],
    *,
    period: str,
    rule_version: str = RULE_VERSION,
) -> MetricSelection:
    """挑出参与复算的记录，并**校验口径版本只有一版**。

    * 监测月份不匹配的记录 → **排除**（本次统计的是指定月份，不是全院）；
    * 口径版本与本次复算不一致 → **拒绝**（报 ``MIXED_RULE_VERSION``）：
      分子分母来自两版口径的数字没有意义（口径升版会改变「哪些要素算齐备」，
      也就改变「哪些病例算已确认」）。
    """

    period_text = _validate_period(period)
    version_text = str(rule_version or "").strip()
    if not version_text:
        raise MetricsError(
            "口径版本为空，不能复算", "METRICS_RULE_VERSION_MISSING"
        )

    confirmed: list[ConfirmedCase] = []
    excluded: dict[str, int] = {}
    other_period = 0

    for record in records:
        record.validate()
        if record.rule_version != version_text:
            raise MetricsError(
                "一次复算只用一个口径版本：本次按 "
                f"{version_text} 复算，但记录里有按 {record.rule_version!r} 判的结论"
                "（跨版本混算已拒绝，不出数）",
                "MIXED_RULE_VERSION",
            )
        if record.period != period_text:
            other_period += 1
            continue
        if record.is_confirmed:
            confirmed.append(record)
        else:
            excluded[record.status] = excluded.get(record.status, 0) + 1

    return MetricSelection(
        period=period_text,
        rule_version=version_text,
        confirmed=tuple(confirmed),
        excluded=dict(excluded),
        excluded_other_period=other_period,
    )


# ---------------------------------------------------------------------------
# 漏报率（§6.2.2）
# ---------------------------------------------------------------------------


def _underreport_from_selection(selection: MetricSelection) -> RateResult:
    """由挑好的记录算漏报率（口径版本与监测月份已在挑选时校验过）。"""

    total = selection.confirmed_case_count
    reported = selection.reported_case_count
    unreported = total - reported
    excluded = sum(selection.excluded.values())

    counts = {
        "已确认感染病例数": total,
        "已报告数": reported,
        "未报告数": unreported,
        "未确认候选数": excluded,
    }

    if total == 0:
        return RateResult(
            metric=METRIC_UNDERREPORT_RATE,
            metric_label="漏报率",
            basis_ref=RULE_R25_UNDERREPORT_RATE.basis_ref,
            rule_id=RULE_R25_UNDERREPORT_RATE.rule_id,
            rule_version=selection.rule_version,
            period=selection.period,
            numerator=0.0,
            denominator=0.0,
            value=None,
            status=STATUS_UNDETERMINED_RATE,
            note="本期无已确认病例，漏报率不适用",
            counts=counts,
        )

    value = unreported / total * 100.0
    return RateResult(
        metric=METRIC_UNDERREPORT_RATE,
        metric_label="漏报率",
        basis_ref=RULE_R25_UNDERREPORT_RATE.basis_ref,
        rule_id=RULE_R25_UNDERREPORT_RATE.rule_id,
        rule_version=selection.rule_version,
        period=selection.period,
        numerator=float(unreported),
        denominator=float(total),
        value=value,
        status=STATUS_VALUE_OK,
        note=(
            f"（已确认感染病例数 {total} − 已报告数 {reported}）"
            f" / 已确认感染病例总数 {total} × 100"
            f"；未确认候选 {excluded} 条不进分母"
        ),
        counts=counts,
    )


def compute_underreport_rate(
    records: Iterable[ConfirmedCase],
    *,
    period: str,
    rule_version: str = RULE_VERSION,
) -> RateResult:
    """复算漏报率（WS/T 312—2023 §6.2.2）。

    公式：``(已确认感染病例数 − 已报告数) / 已确认感染病例总数 × 100``。

    * 分子分母**都只取已确认记录**（``confirmed`` / ``reported``）；
    * 同一病例的多条记录（多标本、确认后又上报）**只计一例**；
    * 分母为 0 → ``status='undetermined_rate'`` + 「本期无已确认病例，漏报率不适用」，
      **不返回 0**。
    """

    selection = select_confirmed(records, period=period, rule_version=rule_version)
    return _underreport_from_selection(selection)


# ---------------------------------------------------------------------------
# 发病(例次)率（附录 A.4.1）
# ---------------------------------------------------------------------------


def _resolve_inpatient_total(
    inpatient_total: int | None,
    census: InpatientCensus | None,
    period: str,
) -> int:
    """取同期住院患者总数（只能来自住院视图统计，不从候选表反推）。"""

    if inpatient_total is None:
        if census is None:
            raise MetricsError(
                "同期住院患者总数未取到：请提供住院视图统计（inpatient_total 或 census）",
                "METRICS_INPATIENT_TOTAL_MISSING",
            )
        try:
            inpatient_total = census.count_for(period)
        except MetricsError:
            raise
        except Exception as exc:  # noqa: BLE001 - 住院视图侧的失败统一转成稳定错误码
            raise MetricsError(
                f"同期住院患者总数未取到（{type(exc).__name__}: {exc}）",
                "METRICS_INPATIENT_TOTAL_MISSING",
            ) from exc
    if not isinstance(inpatient_total, int) or isinstance(inpatient_total, bool):
        raise MetricsError(
            f"同期住院患者总数非法：{inpatient_total!r}（应为非负整数）",
            "METRICS_INPATIENT_TOTAL_INVALID",
        )
    if inpatient_total < 0:
        raise MetricsError(
            f"同期住院患者总数非法：{inpatient_total}（不应为负）",
            "METRICS_INPATIENT_TOTAL_INVALID",
        )
    return inpatient_total


def _incidence_from_selection(
    selection: MetricSelection,
    inpatient_total: int,
) -> RateResult:
    """由挑好的记录与住院患者总数算发病(例次)率。"""

    episodes = selection.confirmed_episode_count
    counts = {
        "已确认例次数": episodes,
        "已确认感染病例数": selection.confirmed_case_count,
        "同期住院患者总数": inpatient_total,
        "未确认候选数": sum(selection.excluded.values()),
    }

    if inpatient_total == 0:
        return RateResult(
            metric=METRIC_INCIDENCE_RATE,
            metric_label="医院感染发病(例次)率",
            basis_ref=RULE_R26_INCIDENCE_RATE.basis_ref,
            rule_id=RULE_R26_INCIDENCE_RATE.rule_id,
            rule_version=selection.rule_version,
            period=selection.period,
            numerator=float(episodes),
            denominator=0.0,
            value=None,
            status=STATUS_UNDETERMINED_RATE,
            note="同期住院患者总数为 0，发病(例次)率不适用",
            counts=counts,
        )

    value = episodes / inpatient_total * 100.0
    return RateResult(
        metric=METRIC_INCIDENCE_RATE,
        metric_label="医院感染发病(例次)率",
        basis_ref=RULE_R26_INCIDENCE_RATE.basis_ref,
        rule_id=RULE_R26_INCIDENCE_RATE.rule_id,
        rule_version=selection.rule_version,
        period=selection.period,
        numerator=float(episodes),
        denominator=float(inpatient_total),
        value=value,
        status=STATUS_VALUE_OK,
        note=(
            f"已确认例次数 {episodes} / 同期住院患者总数 {inpatient_total} × 100"
            "；分母取自住院视图按监测月份统计，不从候选表反推"
        ),
        counts=counts,
    )


def compute_incidence_rate(
    records: Iterable[ConfirmedCase],
    *,
    period: str,
    rule_version: str = RULE_VERSION,
    inpatient_total: int | None = None,
    census: InpatientCensus | None = None,
) -> RateResult:
    """复算医院感染发病(例次)率（WS/T 312—2023 附录 A.4.1）。

    公式：``已确认例次数 / 同期住院患者总数 × 100``。

    * 分母**只能来自住院视图按监测月份统计**（``inpatient_total`` 或
      ``census``），**不从候选表反推**；
    * 分母取不到 → 报错（``METRICS_INPATIENT_TOTAL_MISSING``）：住院视图没取到
      是取数问题，不是「率为 0」；
    * 分母为 0 → ``status='undetermined_rate'`` + 明确文案，**不返回 0**。
    """

    selection = select_confirmed(records, period=period, rule_version=rule_version)
    total = _resolve_inpatient_total(inpatient_total, census, selection.period)
    return _incidence_from_selection(selection, total)


# ---------------------------------------------------------------------------
# 两个比率一起算
# ---------------------------------------------------------------------------


def _incidence_missing(selection: MetricSelection) -> RateResult:
    """住院患者总数**取不到**时的发病(例次)率（显式「不适用」，不是 0）。

    与「分母为 0」区分开：0 是「这个月没住院患者」（罕见但确定），
    取不到是「住院视图没覆盖这个月」（取数问题）。两种都不出数，但原因不同。
    """

    episodes = selection.confirmed_episode_count
    counts = {
        "已确认例次数": episodes,
        "已确认感染病例数": selection.confirmed_case_count,
        "同期住院患者总数": None,
        "未确认候选数": sum(selection.excluded.values()),
    }
    return RateResult(
        metric=METRIC_INCIDENCE_RATE,
        metric_label="医院感染发病(例次)率",
        basis_ref=RULE_R26_INCIDENCE_RATE.basis_ref,
        rule_id=RULE_R26_INCIDENCE_RATE.rule_id,
        rule_version=selection.rule_version,
        period=selection.period,
        numerator=float(episodes),
        denominator=0.0,
        value=None,
        status=STATUS_UNDETERMINED_RATE,
        note="同期住院患者总数未取到，发病(例次)率不适用",
        counts=counts,
    )


def compute_metrics(
    records: Iterable[ConfirmedCase],
    *,
    period: str,
    rule_version: str = RULE_VERSION,
    inpatient_total: int | None = None,
    census: InpatientCensus | None = None,
    strict_census: bool = True,
) -> MetricsBundle:
    """一次复算两个比率（漏报率 + 发病例次率）。

    两个比率**共用同一次记录挑选与口径版本校验** —— 周报上这两个数必须出自
    同一批已确认记录、同一版口径，否则两个数对不上。

    ``strict_census``：

    * ``True``（默认）—— 住院患者总数取不到 → **报错**
      （``METRICS_INPATIENT_TOTAL_MISSING``）：取数问题不是「率为 0」；
    * ``False`` —— 取不到 → 发病(例次)率判**不适用**（显式文案），漏报率
      **照算**。周报层用它：住院视图没覆盖某一月时，周报仍要出稿（R9 必备
      的漏报率算得出来），那一栏写「不适用」而不是让整份周报崩掉。
    """

    selection = select_confirmed(
        tuple(records), period=period, rule_version=rule_version
    )
    if strict_census:
        total = _resolve_inpatient_total(inpatient_total, census, selection.period)
        incidence = _incidence_from_selection(selection, total)
    else:
        try:
            total = _resolve_inpatient_total(inpatient_total, census, selection.period)
        except MetricsError as exc:
            if exc.code != "METRICS_INPATIENT_TOTAL_MISSING":
                raise
            total = None
        incidence = (
            _incidence_from_selection(selection, total)
            if total is not None
            else _incidence_missing(selection)
        )
    return MetricsBundle(
        period=selection.period,
        rule_version=selection.rule_version,
        underreport_rate=_underreport_from_selection(selection),
        incidence_rate=incidence,
        selection=selection,
    )


def validate_census_basis(basis: str) -> str:
    """校验住院患者总数的计数基准（入院日期 / 出院日期落月）。"""

    text = str(basis or "").strip()
    if text not in CENSUS_BASIS_VALUES:
        raise MetricsError(
            f"住院患者总数的计数基准非法：{basis!r} 不在 {CENSUS_BASIS_VALUES} 内",
            "METRICS_CENSUS_BASIS_UNKNOWN",
        )
    return text
