"""周报产出 + 按监测月份分区查询（连续 12 个月）。

**这一层回答的问题是「这个月的监测做得怎么样」**：判定链（``chain/``）判的是
「这条病例的监测最小数据量齐不齐」，差异比对（``diff/reconcile.py``）判的是
「这一批里哪些还没报」，复算（``diff/metrics.py``）算出漏报率与发病(例次)率 ——
但**院感科每周要交出去的是一份周报**：漏报率、已确认例次数、科室感染谱，
以及「这一例当时是怎么判的」的回放入口。这份周报必须**按公式复算得出来**
（数值来自 :mod:`infection_scan.diff.metrics`，本模块不另算一套），并且
**缺一项必备字段就不出稿**。

**R9 · 周报必备字段（WS/T 312—2023 §5.6）**：标准 §5.6 要求「医院应使用
漏报率指标来评估医院感染发病率监测的质量」，因此周报**必须**带漏报率与
已确认例次数。缺任一项 → **周报生成失败**并报明确原因（``REPORT_FIELD_MISSING``），
**不出半份周报** —— 缺漏报率的周报会被当成「本期没有漏报」，那比不出稿更坏。

**分母为 0 不写 0**：本期一条已确认病例都没有时，漏报率**不适用**
（``undetermined_rate`` + 明确文案），周报照出，但那一栏写「不适用」而不是
0.00% —— 0% 与「本期没有已确认病例」在周报上是两件完全不同的事。

**分区查询：一次拉取覆盖连续 12 个月**：台账按监测月份分区，查询按
**连续 12 个月**的窗口取（跨年也取满 12 个月：``2025-12`` → ``2026-11``）。
排序**按 (年, 月)**，**不按字符串月份** —— 字符串排序在月份不补零
（``2026-9``）或跨年时会把顺序弄错，而周报的月份顺序错了，漏报率的趋势就
读反了。

**各月按各自当时的口径版本复算**：口径升版后，跨年窗口里前后两个月的记录
可能带不同口径版本。本模块**不把两版混着算**（混算 → 拒绝，见
``metrics.MIXED_RULE_VERSION``）：每个分区用**该分区记录自己的口径版本**
复算；同一分区内版本不一致 → 该分区标「口径版本混用，本月不复算」并写明
原因，**不猜、不静默挑一版用**。

**逐例回放入口**：周报里每个已确认例次带 ``case_key`` 与一条可复制的回放
命令，院感科点开一条候选就能看清「它当时怎么判的、依据哪一条款」。
**不暴露姓名 / 床号 / 身份证** —— ``case_key`` 是 HMAC 派生的。

**与源产品的对应关系**：源产品（``smolagents``）的 ``AgentMemory`` 提供
``get_succinct_steps()``（结构化步骤导出）、``get_full_steps()`` 与
``replay()``（只读回放），``ActionStep.dict()`` 里每步都带 ``timing``。
源产品**没有**「周报」「指标复算」「按月份分区」这三件事（它的 ``final_answer``
是给模型看的自然语言答案）。本轮把源侧「步骤结构化导出 + 只读回放」改写成
**周报里的逐例回放入口**（周报不塞步骤全文，只给入口与键）；把源侧
``final_answer_checks`` 的「不合格就抛错」落成 R9 的「缺必备字段就不出稿」。
"""

from __future__ import annotations

import csv
import datetime as dt
import html
import io
import json
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from ..checkers.rule_spec import RULE_R9_WEEKLY_REPORT_FIELDS
from ..checkers.verdict import RULE_VERSION
from .cluster import CLUSTER_SIGNAL_LABEL, ClusterSignal
from .metrics import (
    CONFIRMED_STATUSES,
    REPORTED_STATUSES,
    STATUS_CONFIRMED,
    STATUS_REPORTED,
    STATUS_UNDETERMINED_RATE,
    ConfirmedCase,
    InpatientCensus,
    MetricsBundle,
    MetricsError,
    RateResult,
    case_from_row,
    compute_incidence_rate,
    compute_metrics,
    compute_underreport_rate,
)

__all__ = [
    "DEFAULT_WINDOW_MONTHS",
    "REPORT_ERROR_CODES",
    "REPORT_REQUIRED_FIELDS",
    "DeptSpectrumRow",
    "PeriodPartition",
    "PeriodPartitionIndex",
    "ReportCaseRow",
    "ReportError",
    "WeeklyReport",
    "build_weekly_report",
    "canonical_period",
    "load_records",
    "period_sort_key",
    "render_html",
    "render_markdown",
    "report_stylesheet",
    "shift_period",
]

#: 周报导出件的样式表（包内文件，由 scripts/sync_tokens.py 从 tokens.css 生成）。
REPORT_TOKENS_CSS = Path(__file__).resolve().parents[1] / "report_tokens.css"


def report_stylesheet() -> str:
    """周报导出件的内联样式表。

    取包内 ``report_tokens.css``（``scripts/sync_tokens.py`` 从
    ``web/static/tokens.css`` 生成）。**找不到就报错，不退回硬编码色值** ——
    退回硬编码等于让导出件悄悄跟界面脱钩，那比导出失败更难发现。
    """

    if not REPORT_TOKENS_CSS.is_file():
        raise ReportError(
            f"找不到周报样式表 {REPORT_TOKENS_CSS}；"
            "请在源码树里跑 `python scripts/sync_tokens.py` 重新生成",
            "REPORT_STYLESHEET_MISSING",
        )
    return REPORT_TOKENS_CSS.read_text(encoding="utf-8")


#: 分区查询默认窗口月数（一次拉取覆盖连续 12 个月）。
DEFAULT_WINDOW_MONTHS = 12

#: 周报必备字段（R9 · WS/T 312—2023 §5.6）：缺任一 → 不出稿。
REPORT_REQUIRED_FIELDS: tuple[str, ...] = ("underreport_rate", "confirmed_episode_count")

#: 稳定错误码 → 一句话说明
REPORT_ERROR_CODES: dict[str, str] = {
    "REPORT_FIELD_MISSING": "周报必备字段缺失（R9：漏报率 + 已确认例次数），不出稿",
    "REPORT_PERIOD_INVALID": "监测月份格式非法（应为 YYYY-MM）",
    "REPORT_WINDOW_INVALID": "分区查询窗口非法（窗口月数须为正整数）",
    "REPORT_LEDGER_INVALID": "候选台账行非法（不是合法 JSON 对象或缺病例主键）",
    "REPORT_CENSUS_MISSING": "住院视图未覆盖该监测月份，同期住院患者总数取不到",
    "REPORT_MIXED_RULE_VERSION": "同一分区内的记录口径版本不一致，本月不复算",
    "REPORT_STYLESHEET_MISSING": (
        "包内周报样式表缺失（src/infection_scan/report_tokens.css）；"
        "在源码树里跑 `python scripts/sync_tokens.py` 重新生成"
    ),
}

#: 监测月份格式（``YYYY-MM``；解析时容忍不补零的 ``YYYY-M``）
_PERIOD_RE = re.compile(r"^(\d{4})-(\d{1,2})$")

#: 回放入口的命令模板（逐例回放走任务 id 11 的回放链路）。
REPLAY_COMMAND_TEMPLATE = "python -m infection_scan.cli replay --case-key {case_key}"

#: 逐例清单 CSV 的列（**导出件与落盘件共用这一份**）。
CASE_CSV_FIELDS: tuple[str, ...] = (
    "case_key",
    "period",
    "dept_code",
    "dept_name",
    "status",
    "episode_count",
    "receipt",
    "pathogen_names",
    "replay_command",
)


class ReportError(ValueError):
    """周报生成错误（带稳定错误码 ``code``）。"""

    def __init__(self, message: str, code: str = "REPORT_FIELD_MISSING") -> None:
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------
# 监测月份的解析与排序
# ---------------------------------------------------------------------------


def parse_period(period: str) -> tuple[int, int]:
    """把监测月份解析成 ``(年, 月)``。

    解析不出来 → 抛 :class:`ReportError`（``REPORT_PERIOD_INVALID``）：
    月份解析错了，后面「按 (年, 月) 排序」会静默把月份排到错误位置。
    """

    text = str(period or "").strip()
    match = _PERIOD_RE.match(text)
    if not match:
        raise ReportError(
            f"监测月份格式非法：{period!r}（应为 YYYY-MM）", "REPORT_PERIOD_INVALID"
        )
    year = int(match.group(1))
    month = int(match.group(2))
    if not 1 <= month <= 12:
        raise ReportError(
            f"监测月份的月份部分非法：{period!r}（应为 01–12）", "REPORT_PERIOD_INVALID"
        )
    return year, month


def canonical_period(period: str) -> str:
    """把监测月份归一成零补零的 ``YYYY-MM``（``2026-9`` → ``2026-09``）。"""

    year, month = parse_period(period)
    return f"{year:04d}-{month:02d}"


def period_sort_key(period: str) -> tuple[int, int]:
    """排序键 = ``(年, 月)``。

    **不按字符串月份排序**：字符串排序在月份不补零（``2026-9`` 排在
    ``2026-10`` 前面）或跨年时会把顺序弄错，而周报月份顺序错了，趋势就读反了。
    """

    return parse_period(period)


def shift_period(period: str, months: int) -> str:
    """把监测月份推前 / 后推 ``months`` 个月（跨年自动进位）。"""

    year, month = parse_period(period)
    index = year * 12 + (month - 1) + int(months)
    return f"{index // 12:04d}-{index % 12 + 1:02d}"


def _month_span(start_period: str, months: int) -> list[str]:
    """生成连续 ``months`` 个监测月份（起点含、终点含）。"""

    count = int(months)
    if count < 1:
        raise ReportError(
            f"分区查询窗口非法：{months!r}（窗口月数须为正整数）", "REPORT_WINDOW_INVALID"
        )
    return [shift_period(start_period, offset) for offset in range(count)]


# ---------------------------------------------------------------------------
# 分区索引：按监测月份分区存储与查询
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PeriodPartition:
    """一个监测月份分区（台账的一段）。"""

    period: str
    year: int
    month: int
    record_count: int = 0
    confirmed_case_count: int = 0
    confirmed_episode_count: int = 0
    reported_case_count: int = 0
    #: 该分区记录的口径版本（一个分区一个版本；混用时为空）
    rule_version: str = ""
    #: 分区状态：``ok`` / ``empty`` / ``mixed_rule_version``
    status: str = "ok"
    note: str = ""
    #: 该分区复算出的漏报率（未复算时为空）
    underreport_rate: RateResult | None = None
    #: 该分区复算出的发病(例次)率（住院视图未覆盖该月时为空）
    incidence_rate: RateResult | None = None

    def as_row(self) -> dict[str, str]:
        """展开成可落盘的标量行（CSV / JSON 通用）。"""

        def _rate(result: RateResult | None) -> str:
            if result is None:
                return ""
            if not result.is_applicable:
                return f"不适用（{result.note}）"
            return f"{result.value:.2f}%"

        return {
            "period": self.period,
            "year": f"{self.year:04d}",
            "month": f"{self.month:02d}",
            "record_count": str(self.record_count),
            "confirmed_case_count": str(self.confirmed_case_count),
            "confirmed_episode_count": str(self.confirmed_episode_count),
            "reported_case_count": str(self.reported_case_count),
            "rule_version": self.rule_version,
            "status": self.status,
            "underreport_rate": _rate(self.underreport_rate),
            "incidence_rate": _rate(self.incidence_rate),
            "note": self.note,
        }


class PeriodPartitionIndex:
    """按监测月份分区的台账索引。

    **为什么要分区**：周报要一次覆盖连续 12 个月，且每个月的口径版本可能
    不同（口径升版后旧记录仍留在台账里）。把所有记录拍平成一张表再过滤，
    既慢又容易把两个月的记录混在一起算。

    **排序按 (年, 月)**：见 :func:`period_sort_key`。
    """

    def __init__(self, records: Iterable[ConfirmedCase] = ()) -> None:
        self._by_key: dict[tuple[int, int], list[ConfirmedCase]] = {}
        self._original: dict[tuple[int, int], str] = {}
        for record in records:
            year, month = parse_period(record.period)
            key = (year, month)
            self._by_key.setdefault(key, []).append(record)
            self._original.setdefault(key, canonical_period(record.period))

    # -- 基本查询 ---------------------------------------------------------

    @property
    def periods(self) -> tuple[str, ...]:
        """已有记录的监测月份（按 (年, 月) 升序）。"""

        return tuple(
            self._original[key]
            for key in sorted(self._by_key)
        )

    def records_for(self, period: str) -> tuple[ConfirmedCase, ...]:
        """某个监测月份的全部记录（未补零的月份写法同样命中）。"""

        year, month = parse_period(period)
        return tuple(self._by_key.get((year, month), ()))

    def partitions(self) -> tuple[PeriodPartition, ...]:
        """全部分区（按 (年, 月) 升序）。"""

        return tuple(
            self._partition_for(key) for key in sorted(self._by_key)
        )

    def window(self, start_period: str, months: int = DEFAULT_WINDOW_MONTHS) -> tuple[PeriodPartition, ...]:
        """取连续 ``months`` 个月窗口（起点含），**空月份也占一格**。

        空月份占格是刻意的：周报上要能看出「这个月没有已确认病例」，
        少一格会让人以为漏了。
        """

        span = _month_span(start_period, months)
        out: list[PeriodPartition] = []
        for period in span:
            year, month = parse_period(period)
            key = (year, month)
            if key in self._by_key:
                out.append(self._partition_for(key))
            else:
                out.append(
                    PeriodPartition(
                        period=period,
                        year=year,
                        month=month,
                        status="empty",
                        note="本月台账无记录",
                    )
                )
        return tuple(out)

    def records_in_window(
        self, start_period: str, months: int = DEFAULT_WINDOW_MONTHS
    ) -> tuple[ConfirmedCase, ...]:
        """窗口内的全部记录（按 (年, 月) 升序，同月按病例主键升序）。"""

        span = _month_span(start_period, months)
        collected: list[ConfirmedCase] = []
        for period in span:
            records = self.records_for(period)
            collected.extend(sorted(records, key=lambda item: item.case_key))
        return tuple(collected)

    # -- 分区构造 ---------------------------------------------------------

    def _partition_for(self, key: tuple[int, int]) -> PeriodPartition:
        year, month = key
        records = self._by_key[key]
        confirmed = [record for record in records if record.status in CONFIRMED_STATUSES]
        reported = [record for record in records if record.status in REPORTED_STATUSES]
        versions = sorted({record.rule_version for record in records if record.rule_version})
        status = "ok"
        note = ""
        version = versions[0] if len(versions) == 1 else ""
        if len(versions) > 1:
            status = "mixed_rule_version"
            note = (
                "本月记录口径版本不一致（"
                + "、".join(versions)
                + "），本月不复算"
            )
        return PeriodPartition(
            period=self._original[key],
            year=year,
            month=month,
            record_count=len(records),
            confirmed_case_count=len({record.case_key for record in confirmed}),
            confirmed_episode_count=sum(int(record.episode_count) for record in confirmed),
            reported_case_count=len({record.case_key for record in reported}),
            rule_version=version,
            status=status,
            note=note,
        )


# ---------------------------------------------------------------------------
# 周报的数据结构
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DeptSpectrumRow:
    """科室感染谱的一行（一个科室一行）。"""

    dept_code: str
    dept_name: str
    confirmed_case_count: int = 0
    confirmed_episode_count: int = 0
    reported_case_count: int = 0
    #: ``{病原体名称: 例次数}``（同科室同病原体的例次合计）
    pathogen_counts: Mapping[str, int] = field(default_factory=dict)

    @property
    def label(self) -> str:
        """科室显示名（有名字用名字，没有就用编码）。"""

        return self.dept_name or self.dept_code or "（科室未登记）"

    def as_row(self) -> dict[str, str]:
        return {
            "dept_code": self.dept_code,
            "dept_name": self.dept_name,
            "confirmed_case_count": str(self.confirmed_case_count),
            "confirmed_episode_count": str(self.confirmed_episode_count),
            "reported_case_count": str(self.reported_case_count),
            "pathogen_counts": ";".join(
                f"{name}={count}" for name, count in sorted(self.pathogen_counts.items())
            ),
        }


@dataclass(frozen=True)
class ReportCaseRow:
    """周报里的逐例行（**带回放入口**，不含姓名 / 床号 / 身份证）。"""

    case_key: str
    period: str
    dept_code: str = ""
    dept_name: str = ""
    status: str = ""
    episode_count: int = 1
    receipt: str = ""
    pathogen_names: tuple[str, ...] = ()
    #: 可复制的回放命令（跳到任务 id 11 的回放序列）
    replay_command: str = ""

    def as_row(self) -> dict[str, str]:
        return {
            "case_key": self.case_key,
            "period": self.period,
            "dept_code": self.dept_code,
            "dept_name": self.dept_name,
            "status": self.status,
            "episode_count": str(self.episode_count),
            "receipt": self.receipt,
            "pathogen_names": ";".join(self.pathogen_names),
            "replay_command": self.replay_command,
        }


@dataclass(frozen=True)
class WeeklyReport:
    """一份周报。

    **必备字段（R9 · WS/T 312—2023 §5.6）**：``underreport_rate``（漏报率）与
    ``confirmed_episode_count``（已确认例次数）。缺任一项 →
    :meth:`validate_required_fields` 抛 ``REPORT_FIELD_MISSING``，**不出稿**。
    """

    period: str
    rule_version: str = RULE_VERSION
    period_start: str = ""
    period_end: str = ""
    window_start: str = ""
    window_end: str = ""
    window_months: int = DEFAULT_WINDOW_MONTHS
    underreport_rate: RateResult | None = None
    incidence_rate: RateResult | None = None
    confirmed_case_count: int | None = None
    confirmed_episode_count: int | None = None
    reported_case_count: int | None = None
    reported_episode_count: int | None = None
    unconfirmed_count: int = 0
    dept_spectrum: tuple[DeptSpectrumRow, ...] = ()
    #: 科室 × 病原体聚集信号（``diff/cluster.py``）。**信号不是暴发结论，也不外发** ——
    #: 暴发判定与处置按院内暴发处置流程走（依据 WS/T 312—2023 §2 指向的 WS/T 524）。
    cluster_signals: tuple[ClusterSignal, ...] = ()
    case_rows: tuple[ReportCaseRow, ...] = ()
    partitions: tuple[PeriodPartition, ...] = ()
    census_basis: str = ""
    census_source: str = ""
    #: 生成耗时（毫秒；周报出稿要让人知道等了多久）
    duration_ms: float = 0.0

    # -- R9 必备字段校验 --------------------------------------------------

    def missing_required_fields(self) -> tuple[str, ...]:
        """返回缺失的必备字段名（空 = 齐备）。"""

        missing: list[str] = []
        for name in REPORT_REQUIRED_FIELDS:
            value = getattr(self, name, None)
            if value is None:
                missing.append(name)
        return tuple(missing)

    def validate_required_fields(self) -> None:
        """必备字段缺任一 → 抛 :class:`ReportError`（``REPORT_FIELD_MISSING``）。

        **不出半份周报**：缺漏报率的周报会被当成「本期没有漏报」，
        那比不出稿更坏。
        """

        missing = self.missing_required_fields()
        if not missing:
            return
        labels = {
            "underreport_rate": "漏报率",
            "confirmed_episode_count": "已确认例次数",
        }
        detail = "、".join(labels.get(name, name) for name in missing)
        raise ReportError(
            f"周报必备字段缺失：{detail}"
            f"（依据 {RULE_R9_WEEKLY_REPORT_FIELDS.basis_ref}："
            f"{RULE_R9_WEEKLY_REPORT_FIELDS.title}）；本稿不出",
            "REPORT_FIELD_MISSING",
        )

    @property
    def is_complete(self) -> bool:
        """必备字段是否齐备。"""

        return not self.missing_required_fields()

    # -- 导出 -------------------------------------------------------------

    def as_rows(self) -> list[dict[str, str]]:
        """周报的标量行（比率两行 + 逐例行 + 科室行 + 分区行）。"""

        rows: list[dict[str, str]] = []
        for result in (self.underreport_rate, self.incidence_rate):
            if result is not None:
                rows.append({"section": "指标", **result.as_row()})
        for row in self.case_rows:
            rows.append({"section": "逐例", **row.as_row()})
        for row in self.dept_spectrum:
            rows.append({"section": "科室感染谱", **row.as_row()})
        for partition in self.partitions:
            rows.append({"section": "月份分区", **partition.as_row()})
        return rows

    def as_json(self) -> dict[str, Any]:
        """机读 JSON（界面「周报」页与归档用这份）。"""

        def _rate(result: RateResult | None) -> dict[str, Any] | None:
            return None if result is None else result.as_row()

        return {
            "period": self.period,
            "period_start": self.period_start,
            "period_end": self.period_end,
            "window_start": self.window_start,
            "window_end": self.window_end,
            "window_months": self.window_months,
            "rule_version": self.rule_version,
            "underreport_rate": _rate(self.underreport_rate),
            "incidence_rate": _rate(self.incidence_rate),
            "confirmed_case_count": self.confirmed_case_count,
            "confirmed_episode_count": self.confirmed_episode_count,
            "reported_case_count": self.reported_case_count,
            "reported_episode_count": self.reported_episode_count,
            "unconfirmed_count": self.unconfirmed_count,
            "dept_spectrum": [row.as_row() for row in self.dept_spectrum],
            "cluster_signals": [signal.as_row() for signal in self.cluster_signals],
            "case_rows": [row.as_row() for row in self.case_rows],
            "partitions": [partition.as_row() for partition in self.partitions],
            "census_basis": self.census_basis,
            "census_source": self.census_source,
            "duration_ms": round(self.duration_ms, 3),
            "required_fields": list(REPORT_REQUIRED_FIELDS),
            "basis_refs": {
                "underreport_rate": RULE_R9_WEEKLY_REPORT_FIELDS.basis_ref,
                "incidence_rate": self.incidence_rate.basis_ref if self.incidence_rate else "",
            },
        }

    def as_markdown(self) -> str:
        """人读周报（Markdown）。"""

        return render_markdown(self)

    def as_html(self) -> str:
        """周报 HTML（可直接给科室分发）。"""

        return render_html(self)

    def write_markdown(self, path: str | Path) -> Path:
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(self.as_markdown(), encoding="utf-8")
        return out

    def write_csv(self, path: str | Path) -> Path:
        """逐例清单 CSV（Excel 直接双击打开不乱码）。"""

        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(self.as_case_csv(), encoding="utf-8", newline="")
        return out

    def as_case_csv(self) -> str:
        """逐例清单 CSV 的**文本形态**（导出接口与落盘用的是同一份字节）。

        **为什么要有内存形态**：导出接口（``GET /api/report/export.csv``）
        交出去的是一段响应体，落盘（``write_csv``）交出去的是一个文件 ——
        两条路必须交出**同一份内容**，否则院感科会把「下载的那份」和
        「归档的那份」对不上。两种形态共用本方法，因此不会漂移。

        **带 UTF-8 BOM**：Excel 双击打开 CSV 不乱码靠的就是它；不带 BOM
        的中文 CSV 在 Excel 里是乱码，院感科会以为导出坏了。
        """

        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=list(CASE_CSV_FIELDS))
        writer.writeheader()
        for row in self.case_rows:
            writer.writerow(row.as_row())
        return "﻿" + buffer.getvalue()

    def write_html(self, path: str | Path) -> Path:
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(self.as_html(), encoding="utf-8")
        return out


# ---------------------------------------------------------------------------
# 周报生成
# ---------------------------------------------------------------------------


def _period_bounds(period: str) -> tuple[str, str]:
    """监测区间的首末日（``2026-02`` → ``2026-02-01`` / ``2026-02-28``）。"""

    year, month = parse_period(period)
    first = dt.date(year, month, 1)
    last = dt.date(year + (month == 12), (month % 12) + 1, 1) - dt.timedelta(days=1)
    return first.isoformat(), last.isoformat()


def _census_total(census: InpatientCensus | None, period: str) -> int | None:
    """取某月的同期住院患者总数；取不到 → ``None``（不当成 0）。"""

    if census is None:
        return None
    try:
        return int(census.count_for(period))
    except MetricsError:
        return None
    except Exception:  # noqa: BLE001 - 住院视图侧失败一律按「取不到」处理
        return None


def _scoped(records: Sequence[ConfirmedCase], period: str) -> list[ConfirmedCase]:
    """把记录归到某个监测月份的口径下（月份归一成零补零）。

    **为什么归一**：复算层按**字符串**比月份（``record.period != period``），
    台账里若写成不补零的 ``2026-2``，那条记录会被当成「别的月份」而**静默
    掉出分母** —— 漏报率因此算错且看不出来。归一只是把月份标签补齐成
    ``YYYY-MM``，不改记录里的任何事实（病例主键、状态、例次数、回执都不动）。
    """

    canonical = canonical_period(period)
    return [replace(record, period=canonical) for record in records]


def _dept_spectrum(records: Sequence[ConfirmedCase]) -> tuple[DeptSpectrumRow, ...]:
    """科室感染谱：按科室归并已确认记录，统计例次与病原体分布。"""

    buckets: dict[str, dict[str, Any]] = {}
    for record in records:
        if record.status not in CONFIRMED_STATUSES:
            continue
        code = record.dept_code or ""
        bucket = buckets.setdefault(
            code,
            {
                "dept_name": record.dept_name or "",
                "cases": set(),
                "episodes": 0,
                "reported": set(),
                "pathogens": {},
            },
        )
        bucket["cases"].add(record.case_key)
        bucket["episodes"] += int(record.episode_count)
        if record.status in REPORTED_STATUSES:
            bucket["reported"].add(record.case_key)
        for pathogen in record.pathogen_names:
            bucket["pathogens"][pathogen] = bucket["pathogens"].get(pathogen, 0) + int(
                record.episode_count
            )

    rows = [
        DeptSpectrumRow(
            dept_code=code,
            dept_name=str(bucket["dept_name"]),
            confirmed_case_count=len(bucket["cases"]),
            confirmed_episode_count=int(bucket["episodes"]),
            reported_case_count=len(bucket["reported"]),
            pathogen_counts=dict(bucket["pathogens"]),
        )
        for code, bucket in buckets.items()
    ]
    # 排序：例次多的在前，同数按科室编码 —— 周报上先看负担重的科室。
    rows.sort(key=lambda row: (-row.confirmed_episode_count, row.dept_code))
    return tuple(rows)


def _case_rows(
    records: Sequence[ConfirmedCase], *, period: str
) -> tuple[ReportCaseRow, ...]:
    """逐例行（每个已确认病例一条，带回放入口）。"""

    seen: set[str] = set()
    rows: list[ReportCaseRow] = []
    for record in sorted(records, key=lambda item: (item.case_key,)):
        if record.status not in CONFIRMED_STATUSES:
            continue
        if record.case_key in seen:
            continue
        seen.add(record.case_key)
        rows.append(
            ReportCaseRow(
                case_key=record.case_key,
                period=period,
                dept_code=record.dept_code,
                dept_name=record.dept_name,
                status=record.status,
                episode_count=int(record.episode_count),
                receipt=record.receipt,
                pathogen_names=tuple(record.pathogen_names),
                replay_command=REPLAY_COMMAND_TEMPLATE.format(case_key=record.case_key),
            )
        )
    return tuple(rows)


def _partition_sections(
    index: PeriodPartitionIndex,
    *,
    start_period: str,
    months: int,
    census: InpatientCensus | None,
) -> tuple[PeriodPartition, ...]:
    """给每个分区补上复算出来的两个比率。

    * 分区为空 → 标 ``empty``，比率留空（周报上写「本月台账无记录」）；
    * 分区内口径版本混用 → 标 ``mixed_rule_version``，**不复算**；
    * 住院视图未覆盖该月 → 发病(例次)率留空（漏报率仍可算 —— 它的分母
      只取已确认记录，不依赖住院视图）。
    """

    out: list[PeriodPartition] = []
    for partition in index.window(start_period, months):
        records = index.records_for(partition.period)
        if not records:
            out.append(partition)
            continue
        if partition.status == "mixed_rule_version":
            out.append(partition)
            continue
        version = partition.rule_version or RULE_VERSION
        scoped = _scoped(records, partition.period)
        try:
            underreport = compute_underreport_rate(
                scoped, period=partition.period, rule_version=version
            )
        except MetricsError as exc:
            out.append(
                PeriodPartition(
                    **{
                        **partition.__dict__,
                        "status": "error",
                        "note": f"本月未复算（{exc.code}：{exc}）",
                    }
                )
            )
            continue
        total = _census_total(census, partition.period)
        incidence: RateResult | None = None
        if total is not None:
            try:
                incidence = compute_incidence_rate(
                    scoped,
                    period=partition.period,
                    rule_version=version,
                    inpatient_total=total,
                )
            except MetricsError as exc:
                partition = PeriodPartition(
                    **{**partition.__dict__, "note": f"{partition.note}；{exc.code}".strip("；")}
                )
        out.append(
            PeriodPartition(
                **{
                    **partition.__dict__,
                    "underreport_rate": underreport,
                    "incidence_rate": incidence,
                }
            )
        )
    return tuple(out)


def build_weekly_report(
    records: Iterable[ConfirmedCase] | None = None,
    *,
    period: str,
    rule_version: str = RULE_VERSION,
    inpatient_total: int | None = None,
    census: InpatientCensus | None = None,
    metrics: MetricsBundle | None = None,
    window_months: int = DEFAULT_WINDOW_MONTHS,
    window_start: str | None = None,
    cluster_signals: Sequence[ClusterSignal] | None = None,
) -> WeeklyReport:
    """出一份周报。

    * ``records`` —— 候选台账里的监测记录（**已确认 + 未确认都在**；复算层
      自己挑已确认的，未确认的不进分母）；
    * ``period`` —— 本期监测月份（``YYYY-MM``）；
    * ``metrics`` —— 已算好的复算结果（不给就现算；两个都不给 → 报
      ``REPORT_FIELD_MISSING``，因为漏报率算不出来）；
    * ``window_months`` / ``window_start`` —— 分区查询窗口（默认从本期起
      连续 12 个月）。

    **口径版本混算 → 拒绝**：跨版本混算由复算层拦下（``MIXED_RULE_VERSION``），
    本模块**不兜底、不挑一版**。
    """

    started = dt.datetime.now()
    period_text = canonical_period(period)
    start_period = canonical_period(window_start) if window_start else period_text
    span = _month_span(start_period, window_months)

    all_records = list(records) if records is not None else []
    index = PeriodPartitionIndex(all_records)
    period_records = index.records_for(period_text)

    if metrics is None:
        if records is None:
            raise ReportError(
                "周报必备字段缺失：漏报率"
                f"（依据 {RULE_R9_WEEKLY_REPORT_FIELDS.basis_ref}："
                f"{RULE_R9_WEEKLY_REPORT_FIELDS.title}）；本稿不出",
                "REPORT_FIELD_MISSING",
            )
        # **复算只看本期**：别的月份的记录不进这次复算 —— 12 个月窗口跨口径
        # 升版时前后两个月的口径版本本就不同，那是**每个月各自的口径**，
        # 不该把两个月的记录拿一版口径混着算（混算 → 拒绝，见
        # ``metrics.MIXED_RULE_VERSION``）。各月按各自版本复算见
        # :func:`_partition_sections`。
        bundle = compute_metrics(
            _scoped(period_records, period_text),
            period=period_text,
            rule_version=rule_version,
            inpatient_total=inpatient_total,
            census=census,
            # 住院视图没覆盖本月 → 发病(例次)率判「不适用」，**漏报率照算**：
            # R9 必备的是漏报率，它算得出来就不该让整份周报崩掉。
            strict_census=False,
        )
    else:
        bundle = metrics

    confirmed = [record for record in period_records if record.status in CONFIRMED_STATUSES]
    reported = [record for record in period_records if record.status in REPORTED_STATUSES]

    start_day, end_day = _period_bounds(period_text)
    report = WeeklyReport(
        period=period_text,
        rule_version=bundle.rule_version,
        period_start=start_day,
        period_end=end_day,
        window_start=span[0],
        window_end=span[-1],
        window_months=len(span),
        underreport_rate=bundle.underreport_rate,
        incidence_rate=bundle.incidence_rate,
        confirmed_case_count=bundle.selection.confirmed_case_count,
        confirmed_episode_count=bundle.selection.confirmed_episode_count,
        reported_case_count=bundle.selection.reported_case_count,
        reported_episode_count=sum(int(record.episode_count) for record in reported),
        unconfirmed_count=sum(bundle.selection.excluded.values()),
        dept_spectrum=_dept_spectrum(period_records),
        cluster_signals=tuple(cluster_signals or ()),
        case_rows=_case_rows(period_records, period=period_text),
        partitions=_partition_sections(
            index, start_period=start_period, months=len(span), census=census
        ),
        census_basis=getattr(census, "basis", "") or "",
        census_source=getattr(census, "source_view", "") or "",
        duration_ms=(dt.datetime.now() - started).total_seconds() * 1000.0,
    )

    # R9 闸门：必备字段缺任一 → **不出稿**。
    report.validate_required_fields()
    return report


# ---------------------------------------------------------------------------
# 渲染
# ---------------------------------------------------------------------------


def _rate_text(result: RateResult | None) -> str:
    """比率的人读文本（不适用时写明「不适用」，**不写 0**）。"""

    if result is None:
        return "未复算"
    if not result.is_applicable:
        return f"不适用（{result.note}）"
    return f"{result.value:.2f}%"


def render_markdown(report: WeeklyReport) -> str:
    """人读周报（Markdown）。"""

    lines: list[str] = []
    lines.append(f"# 医院感染监测周报（{report.period}）")
    lines.append("")
    lines.append(
        f"> 监测区间 {report.period_start} ~ {report.period_end}"
        f"｜口径版本 {report.rule_version}"
        f"｜分区窗口 {report.window_start} ~ {report.window_end}"
        f"（{report.window_months} 个月）"
    )
    lines.append("")
    lines.append(
        f"必备字段依据：{RULE_R9_WEEKLY_REPORT_FIELDS.basis_ref}"
        f"——{RULE_R9_WEEKLY_REPORT_FIELDS.title}"
    )
    lines.append("")

    lines.append("## 一、监测质量指标")
    lines.append("")
    lines.append("| 指标 | 数值 | 依据 | 口径版本 | 统计区间 | 说明 |")
    lines.append("|------|------|------|----------|----------|------|")
    for result in (report.underreport_rate, report.incidence_rate):
        if result is None:
            continue
        lines.append(
            f"| {result.metric_label} | {_rate_text(result)} | {result.basis_ref} "
            f"| {result.rule_version} | {result.period} | {result.note} |"
        )
    lines.append("")

    lines.append("## 二、病例计数")
    lines.append("")
    lines.append("| 项目 | 数值 |")
    lines.append("|------|------|")
    lines.append(f"| 已确认感染病例数 | {report.confirmed_case_count} |")
    lines.append(f"| 已确认例次数 | {report.confirmed_episode_count} |")
    lines.append(f"| 已上报病例数 | {report.reported_case_count} |")
    lines.append(f"| 已上报例次数 | {report.reported_episode_count} |")
    lines.append(f"| 未确认候选数（不进分母） | {report.unconfirmed_count} |")
    lines.append("")

    lines.append("## 三、科室感染谱")
    lines.append("")
    if report.dept_spectrum:
        lines.append("| 科室 | 编码 | 已确认病例数 | 已确认例次数 | 已上报病例数 | 病原体分布 |")
        lines.append("|------|------|--------------|--------------|--------------|------------|")
        for row in report.dept_spectrum:
            pathogens = "、".join(
                f"{name} {count}" for name, count in sorted(row.pathogen_counts.items())
            ) or "—"
            lines.append(
                f"| {row.label} | {row.dept_code or '—'} | {row.confirmed_case_count} "
                f"| {row.confirmed_episode_count} | {row.reported_case_count} | {pathogens} |"
            )
    else:
        lines.append("本期无已确认病例，科室感染谱为空。")
    lines.append("")

    if report.cluster_signals:
        lines.append("### 聚集信号（信号，不是暴发结论）")
        lines.append("")
        lines.append(f"> **{CLUSTER_SIGNAL_LABEL}**。不外发：信号只进界面与周报，")
        lines.append("> 暴发判定与处置按院内暴发处置流程走。")
        lines.append("")
        lines.append(
            "| 科室 | 编码 | 病原体 | 命中区间 | 窗口内例次数 | 命中区间例次数 | 涉及病例数 | 阈值 |"
        )
        lines.append("|------|------|--------|----------|--------------|----------------|------------|------|")
        for signal in report.cluster_signals:
            dept = signal.dept_name or "—"
            lines.append(
                f"| {dept} | {signal.dept_code or '—'} | {signal.pathogen_name} "
                f"| {signal.start_date} ~ {signal.end_date} | {signal.window_count} "
                f"| {signal.episode_count} | {signal.case_count} | {signal.threshold_text} |"
            )
        lines.append("")

    lines.append("## 四、逐例回放入口")
    lines.append("")
    if report.case_rows:
        lines.append("| 病例键 | 科室 | 状态 | 例次数 | 病原体 | 回放入口 |")
        lines.append("|------|------|------|--------|--------|----------|")
        for row in report.case_rows:
            lines.append(
                f"| {row.case_key} | {row.dept_name or row.dept_code or '—'} | {row.status} "
                f"| {row.episode_count} | {'、'.join(row.pathogen_names) or '—'} "
                f"| `{row.replay_command}` |"
            )
    else:
        lines.append("本期无已确认例次，无逐例回放入口。")
    lines.append("")

    lines.append(f"## 五、{report.window_months} 个月分区览览")
    lines.append("")
    lines.append("| 监测月份 | 记录数 | 已确认病例数 | 已确认例次数 | 漏报率 | 发病(例次)率 | 口径版本 | 说明 |")
    lines.append("|----------|--------|--------------|--------------|--------|--------------|----------|------|")
    for partition in report.partitions:
        lines.append(
            f"| {partition.period} | {partition.record_count} "
            f"| {partition.confirmed_case_count} | {partition.confirmed_episode_count} "
            f"| {_rate_text(partition.underreport_rate)} "
            f"| {_rate_text(partition.incidence_rate) if partition.incidence_rate else '不适用（住院视图未覆盖该月）'} "
            f"| {partition.rule_version or '—'} | {partition.note or '—'} |"
        )
    lines.append("")
    lines.append(
        f"出稿耗时 {report.duration_ms:.1f}ms"
        + (f"｜分母来源：{report.census_source}" if report.census_source else "")
    )
    lines.append("")
    return "\n".join(lines)


def render_html(report: WeeklyReport) -> str:
    """周报 HTML（单文件，无外部依赖，科室可直接打开）。

    样式表来自包内 ``report_tokens.css`` —— 那个文件由
    ``scripts/sync_tokens.py`` 从 ``web/static/tokens.css`` 生成，
    导出件因此与界面**共用同一套令牌**：换主色只改 tokens.css 一处，
    不会出现「界面换了色、导出的周报还是老颜色」。
    """

    def esc(value: Any) -> str:
        return html.escape(str(value))

    parts: list[str] = []
    parts.append("<!DOCTYPE html>")
    parts.append('<html lang="zh-CN">')
    parts.append("<head>")
    parts.append('<meta charset="utf-8">')
    parts.append(f"<title>医院感染监测周报 {esc(report.period)}</title>")
    parts.append("<style>")
    parts.append(report_stylesheet())
    parts.append("</style>")
    parts.append("</head>")
    parts.append("<body>")
    parts.append(f"<h1>医院感染监测周报（{esc(report.period)}）</h1>")
    parts.append(
        f"<p class=\"note\">监测区间 {esc(report.period_start)} ~ {esc(report.period_end)}"
        f"｜口径版本 {esc(report.rule_version)}"
        f"｜分区窗口 {esc(report.window_start)} ~ {esc(report.window_end)}"
        f"（{esc(report.window_months)} 个月）"
        f"｜必备字段依据 {esc(RULE_R9_WEEKLY_REPORT_FIELDS.basis_ref)}</p>"
    )

    parts.append("<h2>一、监测质量指标</h2>")
    parts.append("<table><tr><th>指标</th><th class=\"num\">数值</th><th>依据</th><th>统计区间</th><th>说明</th></tr>")
    for result in (report.underreport_rate, report.incidence_rate):
        if result is None:
            continue
        parts.append(
            f"<tr><td>{esc(result.metric_label)}</td><td class=\"num\">{esc(_rate_text(result))}</td>"
            f"<td class=\"basis\">{esc(result.basis_ref)}</td><td>{esc(result.period)}</td>"
            f"<td>{esc(result.note)}</td></tr>"
        )
    parts.append("</table>")

    parts.append("<h2>二、病例计数</h2>")
    parts.append("<table><tr><th>项目</th><th class=\"num\">数值</th></tr>")
    parts.append(f"<tr><td>已确认感染病例数</td><td class=\"num\">{esc(report.confirmed_case_count)}</td></tr>")
    parts.append(f"<tr><td>已确认例次数</td><td class=\"num\">{esc(report.confirmed_episode_count)}</td></tr>")
    parts.append(f"<tr><td>已上报病例数</td><td class=\"num\">{esc(report.reported_case_count)}</td></tr>")
    parts.append(f"<tr><td>已上报例次数</td><td class=\"num\">{esc(report.reported_episode_count)}</td></tr>")
    parts.append(f"<tr><td>未确认候选数（不进分母）</td><td class=\"num\">{esc(report.unconfirmed_count)}</td></tr>")
    parts.append("</table>")

    parts.append("<h2>三、科室感染谱</h2>")
    parts.append(
        "<table><tr><th>科室</th><th>编码</th><th class=\"num\">已确认病例数</th>"
        "<th class=\"num\">已确认例次数</th><th class=\"num\">已上报病例数</th><th>病原体分布</th></tr>"
    )
    for row in report.dept_spectrum:
        pathogens = "、".join(
            f"{name} {count}" for name, count in sorted(row.pathogen_counts.items())
        ) or "—"
        parts.append(
            f"<tr><td>{esc(row.label)}</td><td>{esc(row.dept_code or '—')}</td>"
            f"<td class=\"num\">{esc(row.confirmed_case_count)}</td>"
            f"<td class=\"num\">{esc(row.confirmed_episode_count)}</td>"
            f"<td class=\"num\">{esc(row.reported_case_count)}</td>"
            f"<td>{esc(pathogens)}</td></tr>"
        )
    parts.append("</table>")

    if report.cluster_signals:
        parts.append("<h3>聚集信号（信号，不是暴发结论）</h3>")
        parts.append(
            f"<p class=\"note\"><strong>{esc(CLUSTER_SIGNAL_LABEL)}</strong>。"
            "不外发：信号只进界面与周报，暴发判定与处置按院内暴发处置流程走。</p>"
        )
        parts.append(
            "<table><tr><th>科室</th><th>编码</th><th>病原体</th><th>命中区间</th>"
            "<th class=\"num\">窗口内例次数</th><th class=\"num\">命中区间例次数</th>"
            "<th class=\"num\">涉及病例数</th><th>阈值</th></tr>"
        )
        for signal in report.cluster_signals:
            parts.append(
                f"<tr><td>{esc(signal.dept_name or '—')}</td>"
                f"<td>{esc(signal.dept_code or '—')}</td>"
                f"<td>{esc(signal.pathogen_name)}</td>"
                f"<td>{esc(signal.start_date)} ~ {esc(signal.end_date)}</td>"
                f"<td class=\"num\">{esc(signal.window_count)}</td>"
                f"<td class=\"num\">{esc(signal.episode_count)}</td>"
                f"<td class=\"num\">{esc(signal.case_count)}</td>"
                f"<td>{esc(signal.threshold_text)}</td></tr>"
            )
        parts.append("</table>")

    parts.append("<h2>四、逐例回放入口</h2>")
    parts.append(
        "<table><tr><th>病例键</th><th>科室</th><th>状态</th><th class=\"num\">例次数</th>"
        "<th>病原体</th><th>回放入口</th></tr>"
    )
    for row in report.case_rows:
        parts.append(
            f"<tr><td>{esc(row.case_key)}</td><td>{esc(row.dept_name or row.dept_code or '—')}</td>"
            f"<td>{esc(row.status)}</td><td class=\"num\">{esc(row.episode_count)}</td>"
            f"<td>{esc('、'.join(row.pathogen_names) or '—')}</td>"
            f"<td><code>{esc(row.replay_command)}</code></td></tr>"
        )
    parts.append("</table>")

    parts.append(f"<h2>五、{esc(report.window_months)} 个月分区览览</h2>")
    parts.append(
        "<table><tr><th>监测月份</th><th class=\"num\">记录数</th><th class=\"num\">已确认病例数</th>"
        "<th class=\"num\">已确认例次数</th><th>漏报率</th><th>发病(例次)率</th>"
        "<th>口径版本</th><th>说明</th></tr>"
    )
    for partition in report.partitions:
        incidence_text = (
            _rate_text(partition.incidence_rate)
            if partition.incidence_rate
            else "不适用（住院视图未覆盖该月）"
        )
        parts.append(
            f"<tr><td>{esc(partition.period)}</td><td class=\"num\">{esc(partition.record_count)}</td>"
            f"<td class=\"num\">{esc(partition.confirmed_case_count)}</td>"
            f"<td class=\"num\">{esc(partition.confirmed_episode_count)}</td>"
            f"<td>{esc(_rate_text(partition.underreport_rate))}</td>"
            f"<td>{esc(incidence_text)}</td>"
            f"<td>{esc(partition.rule_version or '—')}</td>"
            f"<td>{esc(partition.note or '—')}</td></tr>"
        )
    parts.append("</table>")
    parts.append(f"<p class=\"note\">出稿耗时 {report.duration_ms:.1f}ms</p>")
    parts.append("</body>")
    parts.append("</html>")
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# 台账读取
# ---------------------------------------------------------------------------


def load_records(path: str | Path) -> list[ConfirmedCase]:
    """读候选台账 JSONL（每行一条监测记录）。

    台账行非法 → 抛 :class:`ReportError`（``REPORT_LEDGER_INVALID``），
    **不静默跳过**：台账行读不出来时周报的数就是错的，出稿前必须说清。
    """

    source = Path(path)
    if not source.is_file():
        raise ReportError(
            f"候选台账文件不存在：{source}", "REPORT_LEDGER_INVALID"
        )
    records: list[ConfirmedCase] = []
    for lineno, line in enumerate(source.read_text(encoding="utf-8").splitlines(), start=1):
        text = line.strip()
        if not text:
            continue
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ReportError(
                f"候选台账第 {lineno} 行不是合法 JSON：{exc}", "REPORT_LEDGER_INVALID"
            ) from exc
        if not isinstance(payload, dict):
            raise ReportError(
                f"候选台账第 {lineno} 行不是对象", "REPORT_LEDGER_INVALID"
            )
        record = case_from_row(payload)
        if not record.case_key:
            raise ReportError(
                f"候选台账第 {lineno} 行缺病例主键（case_key 为空）",
                "REPORT_LEDGER_INVALID",
            )
        records.append(record)
    return records
