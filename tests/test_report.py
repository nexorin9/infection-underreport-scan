"""周报产出 + 按监测月份分区查询（连续 12 个月）测试。

院感科每周交出去的是一份周报，这一层守六条硬纪律：

1. **R9 必备字段缺任一 → 不出稿**（WS/T 312—2023 §5.6：漏报率 + 已确认
   例次数）—— 缺漏报率的周报会被当成「本期没有漏报」，那比不出稿更坏；
2. **分母为 0 → 写「不适用」而不是 0** —— 0% 与「本期没有已确认病例」
   在周报上是两件完全不同的事；
3. **周报上的数必须能按公式复算出来** —— 本模块只调用复算层，不另算一套；
4. **未确认候选不进分母** —— 未经医师确认的候选进分母，漏报率立刻虚高；
5. **分区查询覆盖连续 12 个月且按 (年, 月) 排序** —— 跨年不错序，
   字符串月份排序会把 ``2026-9`` 排到 ``2026-10`` 前面，趋势就读反了；
6. **各月按各自当时的口径版本复算，不混算** —— 口径升版后跨年窗口前后
   两个月的版本本就不同，混着算出来的数没有意义。

另含：逐例回放入口、科室感染谱、CLI 端到端、≥200 例规模验收、产出件脱敏。
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from infection_scan.checkers.rule_spec import RULE_R9_WEEKLY_REPORT_FIELDS  # noqa: E402
from infection_scan.checkers.verdict import RULE_VERSION  # noqa: E402
from infection_scan.cli import main as cli_main  # noqa: E402
from infection_scan.diff.metrics import (  # noqa: E402
    MappingInpatientCensus,
    MetricsError,
    STATUS_CONFIRMED,
    STATUS_DRAFT,
    STATUS_REPORTED,
    STATUS_UNDETERMINED_RATE,
    ConfirmedCase,
    compute_underreport_rate,
)
from infection_scan.diff.report import (  # noqa: E402
    DEFAULT_WINDOW_MONTHS,
    REPORT_REQUIRED_FIELDS,
    DeptSpectrumRow,
    PeriodPartitionIndex,
    ReportError,
    WeeklyReport,
    build_weekly_report,
    canonical_period,
    load_records,
    period_sort_key,
    shift_period,
)

LEDGER_12M = PROJECT_ROOT / "tests" / "fixtures" / "台账样例_12个月.jsonl"
CENSUS_12M = PROJECT_ROOT / "tests" / "fixtures" / "住院患者数样例_12个月.json"

PERIOD = "2026-02"
WINDOW_START = "2025-12"
RULE_V1 = "v1"
RULE_V2 = "v2"


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


def _case(
    case_key: str,
    *,
    period: str = PERIOD,
    rule_version: str = RULE_V2,
    status: str = STATUS_CONFIRMED,
    episode_count: int = 1,
    receipt: str = "",
    dept_code: str = "0301",
    dept_name: str = "呼吸内科",
    pathogens: tuple[str, ...] = (),
) -> ConfirmedCase:
    return ConfirmedCase(
        case_key=case_key,
        period=period,
        rule_version=rule_version,
        status=status,
        episode_count=episode_count,
        receipt=receipt,
        dept_code=dept_code,
        dept_name=dept_name,
        pathogen_names=pathogens,
    )


def _census(counts: dict[str, int]) -> MappingInpatientCensus:
    return MappingInpatientCensus(counts)


@pytest.fixture()
def ledger_12m() -> list[ConfirmedCase]:
    """12 个月台账（跨年，2025-12 ~ 2026-11；每月 3 条）。"""

    return load_records(LEDGER_12M)


@pytest.fixture()
def census_12m() -> MappingInpatientCensus:
    return _census(json.loads(CENSUS_12M.read_text(encoding="utf-8")))


@pytest.fixture()
def report_2026_02(ledger_12m, census_12m) -> WeeklyReport:
    return build_weekly_report(
        ledger_12m,
        period=PERIOD,
        rule_version=RULE_V2,
        census=census_12m,
        window_start=WINDOW_START,
    )


# ---------------------------------------------------------------------------
# 1. 周报字段齐全性（R9 闸门）
# ---------------------------------------------------------------------------


def test_report_has_all_mandated_fields(report_2026_02: WeeklyReport) -> None:
    """周报必含：监测区间、漏报率、发病例次率、已确认例次数、已上报例次数、
    科室感染谱、逐例回放入口、所用口径版本。"""

    report = report_2026_02
    assert report.period == PERIOD
    assert report.period_start == "2026-02-01"
    assert report.period_end == "2026-02-28"
    assert report.underreport_rate is not None
    assert report.incidence_rate is not None
    assert report.confirmed_episode_count is not None
    assert report.reported_episode_count is not None
    assert report.confirmed_case_count is not None
    assert report.reported_case_count is not None
    assert report.dept_spectrum
    assert report.case_rows
    assert report.rule_version == RULE_V2
    # 必备字段名就是 R9 点名的两项
    assert REPORT_REQUIRED_FIELDS == ("underreport_rate", "confirmed_episode_count")
    assert report.missing_required_fields() == ()
    assert report.is_complete


def test_missing_underreport_rate_blocks_report() -> None:
    """缺漏报率 → 周报生成失败并报明确原因，**不出半份稿**。"""

    incomplete = WeeklyReport(period=PERIOD, confirmed_episode_count=1)
    assert incomplete.missing_required_fields() == ("underreport_rate",)
    with pytest.raises(ReportError) as excinfo:
        incomplete.validate_required_fields()
    assert excinfo.value.code == "REPORT_FIELD_MISSING"
    assert "漏报率" in str(excinfo.value)
    assert RULE_R9_WEEKLY_REPORT_FIELDS.basis_ref in str(excinfo.value)


def test_missing_confirmed_episode_count_blocks_report() -> None:
    """缺已确认例次数 → 同样不出稿（漏报率在位也不行）。"""

    rate = compute_underreport_rate(
        [_case("a#1")], period=PERIOD, rule_version=RULE_V2
    )
    incomplete = WeeklyReport(period=PERIOD, underreport_rate=rate)
    assert incomplete.missing_required_fields() == ("confirmed_episode_count",)
    with pytest.raises(ReportError) as excinfo:
        incomplete.validate_required_fields()
    assert excinfo.value.code == "REPORT_FIELD_MISSING"
    assert "已确认例次数" in str(excinfo.value)


def test_build_without_records_blocks_report() -> None:
    """既没有台账也没有复算结果 → 漏报率算不出来 → 不出稿。"""

    with pytest.raises(ReportError) as excinfo:
        build_weekly_report(None, period=PERIOD)
    assert excinfo.value.code == "REPORT_FIELD_MISSING"


# ---------------------------------------------------------------------------
# 2. 周报上的数按公式复算（不另算一套）
# ---------------------------------------------------------------------------


def test_rates_match_formula(ledger_12m, census_12m) -> None:
    """2026-02：已确认 2 例（3 例次）、已上报 1 例 → 漏报率 50.00%；
    同期住院患者总数 14 → 发病(例次)率 2/14 = 14.29%。"""

    report = build_weekly_report(
        ledger_12m, period=PERIOD, rule_version=RULE_V2, census=census_12m
    )
    assert report.confirmed_case_count == 2
    assert report.confirmed_episode_count == 2
    assert report.reported_case_count == 1
    assert report.underreport_rate.value == pytest.approx(50.0)
    assert report.incidence_rate.value == pytest.approx(2 / 14 * 100)
    # 口径值显式标注
    assert report.underreport_rate.basis_ref == "WS/T 312—2023 §6.2.2"
    assert report.incidence_rate.basis_ref == "WS/T 312—2023 附录 A.4.1"
    assert report.underreport_rate.rule_version == RULE_V2
    assert report.underreport_rate.period == PERIOD


def test_unconfirmed_candidates_not_in_denominator() -> None:
    """未确认候选不进分母（草稿 1 条，分母仍是 2）。"""

    records = [
        _case("a#1", status=STATUS_CONFIRMED),
        _case("b#1", status=STATUS_REPORTED, receipt="R-1"),
        _case("c#1", status=STATUS_DRAFT),
    ]
    report = build_weekly_report(
        records, period=PERIOD, rule_version=RULE_V2, inpatient_total=10
    )
    assert report.confirmed_case_count == 2
    assert report.unconfirmed_count == 1
    assert report.underreport_rate.value == pytest.approx(50.0)


def test_zero_denominator_gives_not_applicable_not_zero() -> None:
    """分母为 0 → 周报写「不适用」，**不写 0**。"""

    report = build_weekly_report(
        [], period=PERIOD, rule_version=RULE_V2, inpatient_total=0
    )
    assert report.underreport_rate.status == STATUS_UNDETERMINED_RATE
    assert report.underreport_rate.value is None
    assert "不适用" in report.underreport_rate.display()
    assert "不适用" in report.as_markdown()
    # 出稿仍然成功（R9 要的是「报出来」，不是「不报」）
    assert report.is_complete
    assert report.confirmed_episode_count == 0


def test_incidence_rate_not_applicable_when_census_missing() -> None:
    """住院视图未覆盖该月 → 发病(例次)率写「不适用」，漏报率照算。"""

    records = [_case("a#1")]
    report = build_weekly_report(
        records, period=PERIOD, rule_version=RULE_V2, census=_census({"2026-01": 30})
    )
    assert report.incidence_rate.status == STATUS_UNDETERMINED_RATE
    assert report.underreport_rate.value == pytest.approx(100.0)


# ---------------------------------------------------------------------------
# 3. 12 个月分区查询（顺序 · 条数 · 跨年）
# ---------------------------------------------------------------------------


def test_twelve_month_partition_order_and_counts(
    ledger_12m, census_12m, report_2026_02: WeeklyReport
) -> None:
    """一次拉取覆盖连续 12 个月；分区顺序按 (年, 月)；条数正确。"""

    partitions = report_2026_02.partitions
    assert len(partitions) == DEFAULT_WINDOW_MONTHS == 12
    assert [p.period for p in partitions] == [
        "2025-12",
        "2026-01",
        "2026-02",
        "2026-03",
        "2026-04",
        "2026-05",
        "2026-06",
        "2026-07",
        "2026-08",
        "2026-09",
        "2026-10",
        "2026-11",
    ]
    # 每个分区都有 3 条记录（1 已上报 + 1 已确认 + 1 草稿）
    assert all(p.record_count == 3 for p in partitions)
    # 已确认例次数 = 已上报例次 + 已确认例次
    assert all(p.confirmed_case_count == 2 for p in partitions)
    assert all(p.reported_case_count == 1 for p in partitions)
    # 空月份也占一格（能看出「这个月没有记录」）
    empty = build_weekly_report(
        [], period=PERIOD, rule_version=RULE_V2, inpatient_total=0, window_start=WINDOW_START
    )
    assert len(empty.partitions) == 12
    assert all(p.status == "empty" for p in empty.partitions)


def test_cross_year_boundary(ledger_12m, census_12m) -> None:
    """跨年边界：2025-12 起 12 个月窗口，最后一个月是 2026-11。"""

    report = build_weekly_report(
        ledger_12m,
        period=PERIOD,
        rule_version=RULE_V2,
        census=census_12m,
        window_start=WINDOW_START,
    )
    assert report.window_start == "2025-12"
    assert report.window_end == "2026-11"
    assert report.window_months == 12
    # 跨年前后的顺序不能反
    periods = [p.period for p in report.partitions]
    assert periods.index("2025-12") < periods.index("2026-01")
    assert periods.index("2026-10") < periods.index("2026-11")


def test_partition_sort_is_by_year_month_not_string() -> None:
    """排序按 (年, 月)：不补零的月份不能排错位。"""

    records = [
        _case("a#1", period="2026-9"),
        _case("b#1", period="2026-10"),
        _case("c#1", period="2026-02"),
    ]
    index = PeriodPartitionIndex(records)
    assert index.periods == ("2026-02", "2026-09", "2026-10")
    assert period_sort_key("2026-9") == (2026, 9)
    assert period_sort_key("2026-10") == (2026, 10)
    # 字符串排序会把 "2026-9" 排到 "2026-10" 前面 —— 正是这里要防的
    assert sorted(["2026-10", "2026-9"]) == ["2026-10", "2026-9"]


def test_shift_period_crosses_year() -> None:
    assert shift_period("2025-12", 1) == "2026-01"
    assert shift_period("2026-01", -1) == "2025-12"
    assert shift_period("2025-12", 12) == "2026-12"
    assert canonical_period("2026-9") == "2026-09"


# ---------------------------------------------------------------------------
# 4. 口径版本：各月各算各的，不混算
# ---------------------------------------------------------------------------


def test_partition_uses_its_own_rule_version(ledger_12m, census_12m) -> None:
    """口径升版后，跨年窗口里每个月按各自当时的版本复算。"""

    report = build_weekly_report(
        ledger_12m,
        period=PERIOD,
        rule_version=RULE_V2,
        census=census_12m,
        window_start=WINDOW_START,
    )
    first = report.partitions[0]
    assert first.period == "2025-12"
    assert first.rule_version == RULE_V1
    assert first.underreport_rate is not None
    assert first.underreport_rate.rule_version == RULE_V1
    second = report.partitions[1]
    assert second.period == "2026-01"
    assert second.rule_version == RULE_V2


def test_partition_with_mixed_rule_versions_is_not_recomputed() -> None:
    """同一分区内版本混用 → 该分区标「不复算」，**不挑一版用**。

    混版本发生在**别的月份**（本期 2026-02 干净）：本期照常出稿，
    混版本的那个月单独标出来。
    """

    records = [
        _case("a#1", period=PERIOD, rule_version=RULE_V2),
        _case("b#1", period="2026-03", rule_version=RULE_V2),
        _case("c#1", period="2026-03", rule_version=RULE_V1),
    ]
    report = build_weekly_report(
        records, period=PERIOD, rule_version=RULE_V2, inpatient_total=10
    )
    mixed = [p for p in report.partitions if p.period == "2026-03"]
    assert len(mixed) == 1
    assert mixed[0].status == "mixed_rule_version"
    assert mixed[0].underreport_rate is None
    assert "口径版本" in mixed[0].note
    # 本期不受影响，照常出稿
    assert report.underreport_rate.value == pytest.approx(100.0)


def test_main_period_mixed_versions_rejected() -> None:
    """本期记录口径版本混用 → 复算层拒绝（``MIXED_RULE_VERSION``），不出数。"""

    records = [
        _case("a#1", period=PERIOD, rule_version=RULE_V2),
        _case("b#1", period=PERIOD, rule_version=RULE_V1),
    ]
    with pytest.raises(MetricsError) as excinfo:
        build_weekly_report(records, period=PERIOD, rule_version=RULE_V2, inpatient_total=10)
    assert excinfo.value.code == "MIXED_RULE_VERSION"


# ---------------------------------------------------------------------------
# 5. 逐例回放入口 + 科室感染谱
# ---------------------------------------------------------------------------


def test_each_case_carries_replay_entry(report_2026_02: WeeklyReport) -> None:
    """每个已确认例次带 case_key 与可复制的回放命令。"""

    rows = report_2026_02.case_rows
    assert len(rows) == 2
    for row in rows:
        assert row.case_key
        assert row.replay_command == (
            f"python -m infection_scan.cli replay --case-key {row.case_key}"
        )
    # 草稿候选不进逐例清单
    assert all(row.status in (STATUS_CONFIRMED, STATUS_REPORTED) for row in rows)


def test_dept_spectrum_groups_by_department(report_2026_02: WeeklyReport) -> None:
    """科室感染谱按科室归并，例次多的排前面。"""

    spectrum = report_2026_02.dept_spectrum
    assert spectrum
    assert isinstance(spectrum[0], DeptSpectrumRow)
    total_episodes = sum(row.confirmed_episode_count for row in spectrum)
    assert total_episodes == report_2026_02.confirmed_episode_count
    counts = [row.confirmed_episode_count for row in spectrum]
    assert counts == sorted(counts, reverse=True)


def test_dept_spectrum_counts_pathogens() -> None:
    """科室感染谱带病原体分布（同科室同病原体合计例次）。"""

    records = [
        _case("a#1", pathogens=("铜绿假单胞菌",)),
        _case("b#1", pathogens=("铜绿假单胞菌", "金黄色葡萄球菌")),
    ]
    report = build_weekly_report(
        records, period=PERIOD, rule_version=RULE_V2, inpatient_total=10
    )
    row = report.dept_spectrum[0]
    assert row.dept_code == "0301"
    assert row.dept_name == "呼吸内科"
    assert row.pathogen_counts["铜绿假单胞菌"] == 2
    assert row.pathogen_counts["金黄色葡萄球菌"] == 1


# ---------------------------------------------------------------------------
# 6. 渲染与落盘
# ---------------------------------------------------------------------------


def test_markdown_and_html_render(report_2026_02: WeeklyReport, tmp_path: Path) -> None:
    """Markdown / HTML / CSV 三种产物都能落盘且内容对得上。"""

    report = report_2026_02
    markdown = report.as_markdown()
    assert "医院感染监测周报" in markdown
    assert "漏报率" in markdown
    assert RULE_R9_WEEKLY_REPORT_FIELDS.basis_ref in markdown
    assert report.case_rows[0].case_key in markdown

    html = report.as_html()
    assert html.startswith("<!DOCTYPE html>")
    assert report.case_rows[0].case_key in html

    md_path = report.write_markdown(tmp_path / "weekly.md")
    csv_path = report.write_csv(tmp_path / "cases.csv")
    html_path = report.write_html(tmp_path / "weekly.html")
    assert md_path.is_file() and csv_path.is_file() and html_path.is_file()
    csv_text = csv_path.read_text(encoding="utf-8-sig")
    assert "case_key" in csv_text
    assert report.case_rows[0].case_key in csv_text


def test_report_artifacts_have_no_pii(report_2026_02: WeeklyReport, tmp_path: Path) -> None:
    """产出件不含姓名 / 床号 / 身份证 / 原始住院号。"""

    payload = json.dumps(report_2026_02.as_json(), ensure_ascii=False)
    for banned in ("姓名", "床号", "身份证", "inpatient_no", "patient_name", "bed_no"):
        assert banned not in payload
    md = report_2026_02.as_markdown()
    for banned in ("姓名", "床号", "身份证"):
        assert banned not in md


# ---------------------------------------------------------------------------
# 7. 输入错误路径
# ---------------------------------------------------------------------------


def test_ledger_invalid_reports_error(tmp_path: Path) -> None:
    """台账行不是合法 JSON → 报明确错误，不静默跳过。"""

    bad = tmp_path / "bad.jsonl"
    bad.write_text("{不是 JSON}\n", encoding="utf-8")
    with pytest.raises(ReportError) as excinfo:
        load_records(bad)
    assert excinfo.value.code == "REPORT_LEDGER_INVALID"
    assert "第 1 行" in str(excinfo.value)


def test_ledger_missing_file_reports_error(tmp_path: Path) -> None:
    with pytest.raises(ReportError) as excinfo:
        load_records(tmp_path / "不存在.jsonl")
    assert excinfo.value.code == "REPORT_LEDGER_INVALID"


def test_invalid_period_reports_error() -> None:
    with pytest.raises(ReportError) as excinfo:
        build_weekly_report([], period="2026-13", rule_version=RULE_V2)
    assert excinfo.value.code == "REPORT_PERIOD_INVALID"

    with pytest.raises(ReportError) as excinfo:
        build_weekly_report([], period="202602", rule_version=RULE_V2)
    assert excinfo.value.code == "REPORT_PERIOD_INVALID"


def test_invalid_window_reports_error() -> None:
    with pytest.raises(ReportError) as excinfo:
        build_weekly_report([], period=PERIOD, rule_version=RULE_V2, window_months=0)
    assert excinfo.value.code == "REPORT_WINDOW_INVALID"


# ---------------------------------------------------------------------------
# 8. CLI 端到端
# ---------------------------------------------------------------------------


def test_cli_report_end_to_end(tmp_path: Path, capsys) -> None:
    """``report`` 子命令：终端可读 + Markdown / CSV / HTML 三份产物落盘。"""

    out_md = tmp_path / "weekly-report.md"
    code = cli_main(
        [
            "report",
            "--records",
            str(LEDGER_12M),
            "--period",
            PERIOD,
            "--rule-version",
            RULE_V2,
            "--census",
            str(CENSUS_12M),
            "--window-start",
            WINDOW_START,
            "--out",
            str(out_md),
        ]
    )
    assert code == 0
    stdout = capsys.readouterr().out
    assert "医院感染监测周报" in stdout
    assert "漏报率" in stdout
    assert "分区窗口" in stdout

    assert out_md.is_file()
    csv_out = out_md.with_name("weekly-report-cases.csv")
    html_out = out_md.with_name("weekly-report.html")
    assert csv_out.is_file()
    assert html_out.is_file()
    assert "漏报率" in out_md.read_text(encoding="utf-8")


def test_cli_report_json_output(tmp_path: Path, capsys) -> None:
    """``--json`` 出机读结果。"""

    code = cli_main(
        [
            "report",
            "--records",
            str(LEDGER_12M),
            "--period",
            PERIOD,
            "--rule-version",
            RULE_V2,
            "--census",
            str(CENSUS_12M),
            "--out",
            str(tmp_path / "r.md"),
            "--json",
        ]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["period"] == PERIOD
    assert payload["underreport_rate"]["value"].startswith("50.")
    assert payload["required_fields"] == list(REPORT_REQUIRED_FIELDS)


def test_cli_report_failure_exits_with_code_2(tmp_path: Path, capsys) -> None:
    """台账读不出来 → 退出码 2 + 稳定错误码。"""

    code = cli_main(
        [
            "report",
            "--records",
            str(tmp_path / "缺.jsonl"),
            "--period",
            PERIOD,
            "--out",
            str(tmp_path / "r.md"),
        ]
    )
    assert code == 2
    assert "REPORT_LEDGER_INVALID" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# 9. 规模验收：一批次 ≥200 例已确认记录
# ---------------------------------------------------------------------------


def test_report_at_scale_200_confirmed_cases() -> None:
    """≥200 例已确认记录下出周报：断言耗时与报告行数。"""

    records: list[ConfirmedCase] = []
    # 本期 200 例已确认记录
    for index in range(200):
        records.append(
            _case(
                f"{index:04x}c0ffee#1",
                period="2026-01",
                rule_version=RULE_V2,
                status=STATUS_REPORTED if index % 2 == 0 else STATUS_CONFIRMED,
                receipt="R" if index % 2 == 0 else "",
                dept_code=f"{(index % 5) + 1:04d}",
                dept_name=f"科室{index % 5}",
                pathogens=("铜绿假单胞菌",) if index % 3 else ("金黄色葡萄球菌",),
            )
        )
    # 其余 11 个月各 2 条（分区窗口要盖满 12 个月）
    for offset in range(1, 12):
        period = shift_period("2026-01", offset)
        for index in range(2):
            records.append(
                _case(
                    f"{offset:04x}{index:04x}a11ce#1",
                    period=period,
                    rule_version=RULE_V2,
                    status=STATUS_CONFIRMED,
                    dept_code="0301",
                    dept_name="呼吸内科",
                )
            )

    census = _census({shift_period("2026-01", i): 20 + i for i in range(12)})

    started = time.perf_counter()
    report = build_weekly_report(
        records,
        period="2026-01",
        rule_version=RULE_V2,
        census=census,
        window_start="2026-01",
    )
    elapsed_ms = (time.perf_counter() - started) * 1000.0

    assert report.confirmed_case_count == 200
    assert report.confirmed_episode_count == 200
    assert report.reported_case_count == 100
    assert len(report.case_rows) == 200
    assert len(report.dept_spectrum) == 5
    assert len(report.partitions) == 12
    # 报告行数：指标 2 + 逐例 200 + 科室 5 + 分区 12
    assert len(report.as_rows()) == 2 + 200 + 5 + 12
    # 耗时：200 例出稿应在秒级（周报是每周一次的动作，不是实时链路）
    assert elapsed_ms < 5000.0, f"出稿耗时 {elapsed_ms:.0f}ms，超出预期"


def test_report_is_deterministic() -> None:
    """同一份台账两次出稿，数值逐位相等。"""

    records = load_records(LEDGER_12M)
    census = _census(json.loads(CENSUS_12M.read_text(encoding="utf-8")))
    first = build_weekly_report(
        records, period=PERIOD, rule_version=RULE_V2, census=census, window_start=WINDOW_START
    )
    second = build_weekly_report(
        records, period=PERIOD, rule_version=RULE_V2, census=census, window_start=WINDOW_START
    )
    assert first.as_json()["underreport_rate"] == second.as_json()["underreport_rate"]
    assert first.as_json()["incidence_rate"] == second.as_json()["incidence_rate"]
    assert [row.case_key for row in first.case_rows] == [
        row.case_key for row in second.case_rows
    ]
