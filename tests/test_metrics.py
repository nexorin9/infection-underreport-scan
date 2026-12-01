"""漏报率（§6.2.2）与发病(例次)率（附录 A.4.1）复算测试。

周报上那两个百分比必须**按公式复算出来**，而不是另外算的数。这一层守五条
硬纪律：

1. **分子分母都只取已确认记录** —— 未确认候选（draft / returned / rejected /
   withdrawn / pending）一律不进分母；
2. **分母为 0 → 「不适用」** —— 返回 ``undetermined_rate`` + 明确文案，
   **不返回 0 冒充有效值**；
3. **一次复算只用一个口径版本** —— 跨版本混算被拒（``MIXED_RULE_VERSION``），
   不出数；
4. **发病例次率的分母只来自住院视图** —— 绝不从候选表反推；
5. **口径值显式标注** —— 每个比率都带依据条款号（§6.2.2 / 附录 A.4.1）、
   所用口径版本与统计区间。

另含：手算对拍、边界（0 例 / 全已报告 / 全未上报）、记录级错误路径、
产出件脱敏、确定性。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

from eval_metrics import main as _eval_metrics_main  # noqa: E402

from infection_scan.diff.metrics import (  # noqa: E402
    CONFIRMED_STATUSES,
    LIFECYCLE_STATUSES,
    METRIC_INCIDENCE_RATE,
    METRIC_UNDERREPORT_RATE,
    REPORTED_STATUSES,
    STATUS_CONFIRMED,
    STATUS_DRAFT,
    STATUS_PENDING,
    STATUS_REJECTED,
    STATUS_REPORTED,
    STATUS_RETURNED,
    STATUS_UNDETERMINED_RATE,
    STATUS_VALUE_OK,
    STATUS_WITHDRAWN,
    ConfirmedCase,
    MappingInpatientCensus,
    MetricsError,
    case_from_row,
    compute_incidence_rate,
    compute_metrics,
    compute_underreport_rate,
    select_confirmed,
)

PERIOD = "2026-02"
RULE_V2 = "v2"
RULE_V3 = "v3"

UNDERREPORT_BASIS = "WS/T 312—2023 §6.2.2"
INCIDENCE_BASIS = "WS/T 312—2023 附录 A.4.1"


def _case(
    index: int,
    *,
    status: str = STATUS_CONFIRMED,
    period: str = PERIOD,
    rule_version: str = RULE_V2,
    episode_count: int = 1,
    receipt: str = "",
) -> ConfirmedCase:
    """造一条复算记录（病例主键为脱敏占位，不含姓名 / 床号 / 身份证）。"""

    return ConfirmedCase(
        case_key=f"aaaa1111bbbb222{index % 10}#{index}",
        period=period,
        rule_version=rule_version,
        status=status,
        episode_count=episode_count,
        receipt=receipt or ("RCPT-0001" if status == STATUS_REPORTED else ""),
    )


def _mixed_set() -> list[ConfirmedCase]:
    """10 例已确认（其中 4 例已上报）+ 若干未确认候选。"""

    records = [_case(i, status=STATUS_CONFIRMED) for i in range(6)]
    records += [
        _case(100 + i, status=STATUS_REPORTED, receipt=f"RCPT-{i}") for i in range(4)
    ]
    records += [
        _case(200 + i, status=STATUS_DRAFT) for i in range(5)
    ]
    records += [
        _case(300 + i, status=STATUS_RETURNED) for i in range(2)
    ]
    records += [_case(400, status=STATUS_REJECTED)]
    records += [_case(500, status=STATUS_WITHDRAWN)]
    records += [_case(600, status=STATUS_PENDING)]
    return records


class Test漏报率公式对拍:
    """§6.2.2：(已确认感染病例数 − 已报告数) / 已确认感染病例总数 × 100。"""

    def test_按公式手算对拍(self):
        result = compute_underreport_rate(_mixed_set(), period=PERIOD, rule_version=RULE_V2)
        # 已确认 10 例、已报告 4 例 → (10 − 4) / 10 × 100 = 60.0
        assert result.value == pytest.approx(60.0)
        assert result.numerator == 6.0
        assert result.denominator == 10.0
        assert result.status == STATUS_VALUE_OK
        assert result.is_applicable is True

    def test_全部已上报时漏报率为零而不是不适用(self):
        records = [
            _case(i, status=STATUS_REPORTED, receipt=f"RCPT-{i}") for i in range(5)
        ]
        result = compute_underreport_rate(records, period=PERIOD, rule_version=RULE_V2)
        assert result.value == pytest.approx(0.0)
        assert result.status == STATUS_VALUE_OK
        assert result.denominator == 5.0

    def test_全部未上报时漏报率为一百(self):
        records = [_case(i, status=STATUS_CONFIRMED) for i in range(4)]
        result = compute_underreport_rate(records, period=PERIOD, rule_version=RULE_V2)
        assert result.value == pytest.approx(100.0)
        assert result.numerator == 4.0

    def test_同一病例多条记录只计一例(self):
        """多标本 / 确认后又上报：都是**同一例**，病例数不重复。"""

        records = [
            ConfirmedCase(
                case_key="aaaa1111bbbb2222#1",
                period=PERIOD,
                rule_version=RULE_V2,
                status=STATUS_CONFIRMED,
            ),
            ConfirmedCase(
                case_key="aaaa1111bbbb2222#1",
                period=PERIOD,
                rule_version=RULE_V2,
                status=STATUS_REPORTED,
                receipt="RCPT-9",
            ),
        ]
        result = compute_underreport_rate(records, period=PERIOD, rule_version=RULE_V2)
        assert result.denominator == 1.0
        assert result.numerator == 0.0
        assert result.value == pytest.approx(0.0)


class Test未确认候选不进分母:
    """未经医师确认的候选进分母，漏报率立刻虚高。"""

    def test_各类未确认状态都不进分母(self):
        result = compute_underreport_rate(_mixed_set(), period=PERIOD, rule_version=RULE_V2)
        assert result.denominator == 10.0
        assert result.counts["已确认感染病例数"] == 10
        assert result.counts["未确认候选数"] == 10

    def test_计入已确认的状态只有confirmed与reported(self):
        assert CONFIRMED_STATUSES == (STATUS_CONFIRMED, STATUS_REPORTED)
        assert REPORTED_STATUSES == (STATUS_REPORTED,)
        for status in (
            STATUS_DRAFT,
            STATUS_RETURNED,
            STATUS_REJECTED,
            STATUS_WITHDRAWN,
            STATUS_PENDING,
        ):
            assert status not in CONFIRMED_STATUSES
            assert status in LIFECYCLE_STATUSES

    def test_候选全是草稿时漏报率不适用而不是零(self):
        records = [_case(i, status=STATUS_DRAFT) for i in range(7)]
        result = compute_underreport_rate(records, period=PERIOD, rule_version=RULE_V2)
        assert result.value is None
        assert result.status == STATUS_UNDETERMINED_RATE
        assert "本期无已确认病例" in result.note

    def test_挑选结果里未确认记录被单列(self):
        selection = select_confirmed(_mixed_set(), period=PERIOD, rule_version=RULE_V2)
        assert selection.confirmed_case_count == 10
        assert selection.reported_case_count == 4
        assert selection.excluded["draft"] == 5
        assert selection.excluded["returned"] == 2


class Test分母为零不适用:
    """分母为 0 的百分比没有意义 —— 返回「不适用」，不返回 0。"""

    def test_零例时状态与文案(self):
        result = compute_underreport_rate([], period=PERIOD, rule_version=RULE_V2)
        assert result.status == STATUS_UNDETERMINED_RATE
        assert result.value is None
        assert result.is_applicable is False
        assert result.note == "本期无已确认病例，漏报率不适用"
        assert "不适用" in result.display()

    def test_有效值与不适用在周报上分得开(self):
        ok = compute_underreport_rate(
            [_case(1, status=STATUS_CONFIRMED)], period=PERIOD, rule_version=RULE_V2
        )
        na = compute_underreport_rate([], period=PERIOD, rule_version=RULE_V2)
        assert ok.value == pytest.approx(100.0)
        assert na.value is None
        assert ok.display() != na.display()


class Test口径版本一致性:
    """一次复算只用一个口径版本；跨版本混算 → 拒绝并报 MIXED_RULE_VERSION。"""

    def test_跨版本混算被拒(self):
        records = [
            _case(1, status=STATUS_CONFIRMED, rule_version=RULE_V2),
            _case(2, status=STATUS_CONFIRMED, rule_version=RULE_V3),
        ]
        with pytest.raises(MetricsError) as excinfo:
            compute_underreport_rate(records, period=PERIOD, rule_version=RULE_V2)
        assert excinfo.value.code == "MIXED_RULE_VERSION"
        assert "口径版本" in str(excinfo.value)

    def test_发病例次率同样拒绝跨版本(self):
        records = [
            _case(1, status=STATUS_CONFIRMED, rule_version=RULE_V2),
            _case(2, status=STATUS_CONFIRMED, rule_version=RULE_V3),
        ]
        with pytest.raises(MetricsError) as excinfo:
            compute_incidence_rate(
                records, period=PERIOD, rule_version=RULE_V2, inpatient_total=100
            )
        assert excinfo.value.code == "MIXED_RULE_VERSION"

    def test_口径版本为空被拒(self):
        with pytest.raises(MetricsError) as excinfo:
            compute_underreport_rate([_case(1)], period=PERIOD, rule_version="")
        assert excinfo.value.code == "METRICS_RULE_VERSION_MISSING"

    def test_错误码表覆盖全部错误码(self):
        from infection_scan.diff.metrics import METRICS_ERROR_CODES

        assert "MIXED_RULE_VERSION" in METRICS_ERROR_CODES


class Test口径值显式标注:
    """周报上的每个数都要写清依据条款号、口径版本与统计区间。"""

    def test_漏报率带条款号与口径版本(self):
        result = compute_underreport_rate(_mixed_set(), period=PERIOD, rule_version=RULE_V2)
        assert result.basis_ref == UNDERREPORT_BASIS
        assert result.rule_id == "R25-UNDERREPORT-RATE"
        assert result.rule_version == RULE_V2
        assert result.period == PERIOD
        assert result.metric == METRIC_UNDERREPORT_RATE

    def test_发病例次率带条款号与口径版本(self):
        result = compute_incidence_rate(
            _mixed_set(), period=PERIOD, rule_version=RULE_V2, inpatient_total=300
        )
        assert result.basis_ref == INCIDENCE_BASIS
        assert result.rule_id == "R26-INCIDENCE-RATE"
        assert result.rule_version == RULE_V2
        assert result.period == PERIOD
        assert result.metric == METRIC_INCIDENCE_RATE

    def test_人读一行含条款号版本与区间(self):
        result = compute_underreport_rate(_mixed_set(), period=PERIOD, rule_version=RULE_V2)
        line = result.display()
        assert "漏报率" in line
        assert "60.00%" in line
        assert "§6.2.2" in line
        assert RULE_V2 in line
        assert PERIOD in line


class Test发病例次率:
    """附录 A.4.1：已确认例次数 / 同期住院患者总数 × 100。"""

    def test_按公式手算对拍(self):
        records = [_case(i, status=STATUS_CONFIRMED) for i in range(6)]
        result = compute_incidence_rate(
            records, period=PERIOD, rule_version=RULE_V2, inpatient_total=300
        )
        # 6 例次 / 300 名住院患者 × 100 = 2.0
        assert result.value == pytest.approx(2.0)
        assert result.numerator == 6.0
        assert result.denominator == 300.0

    def test_例次数按多次感染累加(self):
        records = [
            _case(1, status=STATUS_CONFIRMED, episode_count=3),
            _case(2, status=STATUS_CONFIRMED, episode_count=1),
        ]
        result = compute_incidence_rate(
            records, period=PERIOD, rule_version=RULE_V2, inpatient_total=400
        )
        assert result.numerator == 4.0
        assert result.value == pytest.approx(1.0)

    def test_分母不从候选表反推(self):
        """不给住院患者总数就报错 —— 绝不用候选条数凑分母。"""

        records = [_case(i, status=STATUS_CONFIRMED) for i in range(6)]
        with pytest.raises(MetricsError) as excinfo:
            compute_incidence_rate(records, period=PERIOD, rule_version=RULE_V2)
        assert excinfo.value.code == "METRICS_INPATIENT_TOTAL_MISSING"

    def test_住院患者总数取不到时报错而不是零(self):
        census = MappingInpatientCensus({"2026-01": 100})
        with pytest.raises(MetricsError) as excinfo:
            compute_incidence_rate(
                [_case(1)],
                period=PERIOD,
                rule_version=RULE_V2,
                census=census,
            )
        assert excinfo.value.code == "METRICS_INPATIENT_TOTAL_MISSING"

    def test_住院患者总数为负被拒(self):
        with pytest.raises(MetricsError) as excinfo:
            compute_incidence_rate(
                [_case(1)], period=PERIOD, rule_version=RULE_V2, inpatient_total=-5
            )
        assert excinfo.value.code == "METRICS_INPATIENT_TOTAL_INVALID"

    def test_住院患者总数为零时为不适用(self):
        result = compute_incidence_rate(
            [_case(1)], period=PERIOD, rule_version=RULE_V2, inpatient_total=0
        )
        assert result.value is None
        assert result.status == STATUS_UNDETERMINED_RATE
        assert "不适用" in result.note

    def test_住院统计由映射提供时口径一致(self):
        census = MappingInpatientCensus({PERIOD: 200})
        result = compute_incidence_rate(
            [_case(1), _case(2)], period=PERIOD, rule_version=RULE_V2, census=census
        )
        assert result.denominator == 200.0
        assert result.value == pytest.approx(1.0)


class Test两个比率一起算:
    """周报上这两个数必须出自同一批记录、同一版口径。"""

    def test_一次复算两个比率(self):
        bundle = compute_metrics(
            _mixed_set(),
            period=PERIOD,
            rule_version=RULE_V2,
            inpatient_total=200,
        )
        assert bundle.period == PERIOD
        assert bundle.rule_version == RULE_V2
        assert bundle.underreport_rate.value == pytest.approx(60.0)
        assert bundle.incidence_rate.value == pytest.approx(5.0)
        assert bundle.selection.confirmed_case_count == 10

    def test_两个比率的计数口径一致(self):
        bundle = compute_metrics(
            _mixed_set(), period=PERIOD, rule_version=RULE_V2, inpatient_total=200
        )
        assert (
            bundle.underreport_rate.counts["已确认感染病例数"]
            == bundle.incidence_rate.counts["已确认感染病例数"]
        )
        assert (
            bundle.underreport_rate.counts["未确认候选数"]
            == bundle.incidence_rate.counts["未确认候选数"]
        )

    def test_落盘行带全部口径字段(self):
        bundle = compute_metrics(
            _mixed_set(), period=PERIOD, rule_version=RULE_V2, inpatient_total=200
        )
        rows = bundle.as_rows()
        assert len(rows) == 2
        for row in rows:
            assert row["period"] == PERIOD
            assert row["rule_version"] == RULE_V2
            assert row["basis_ref"]
            assert row["status"] == STATUS_VALUE_OK


class Test记录级错误路径:
    """单条记录坏了 → 拒绝并说明，不静默改数据。"""

    def test_缺病例主键被拒(self):
        record = ConfirmedCase(
            case_key="",
            period=PERIOD,
            rule_version=RULE_V2,
            status=STATUS_CONFIRMED,
        )
        with pytest.raises(MetricsError) as excinfo:
            compute_underreport_rate([record], period=PERIOD, rule_version=RULE_V2)
        assert excinfo.value.code == "METRICS_RECORD_INVALID"

    def test_状态越界被拒(self):
        record = ConfirmedCase(
            case_key="aaaa1111bbbb2222#1",
            period=PERIOD,
            rule_version=RULE_V2,
            status="已上报",
        )
        with pytest.raises(MetricsError) as excinfo:
            compute_underreport_rate([record], period=PERIOD, rule_version=RULE_V2)
        assert excinfo.value.code == "METRICS_STATUS_UNKNOWN"

    def test_已上报缺回执被拒(self):
        """已上报以回执号为凭 —— 没有回执号就不算已上报，更不能悄悄算成没报。"""

        record = ConfirmedCase(
            case_key="aaaa1111bbbb2222#1",
            period=PERIOD,
            rule_version=RULE_V2,
            status=STATUS_REPORTED,
            receipt="",
        )
        with pytest.raises(MetricsError) as excinfo:
            compute_underreport_rate([record], period=PERIOD, rule_version=RULE_V2)
        assert excinfo.value.code == "METRICS_RECEIPT_MISSING"

    def test_例次数非法被拒(self):
        record = ConfirmedCase(
            case_key="aaaa1111bbbb2222#1",
            period=PERIOD,
            rule_version=RULE_V2,
            status=STATUS_CONFIRMED,
            episode_count=0,
        )
        with pytest.raises(MetricsError) as excinfo:
            compute_underreport_rate([record], period=PERIOD, rule_version=RULE_V2)
        assert excinfo.value.code == "METRICS_RECORD_INVALID"

    def test_监测月份格式非法被拒(self):
        with pytest.raises(MetricsError) as excinfo:
            compute_underreport_rate([_case(1)], period="2026年2月", rule_version=RULE_V2)
        assert excinfo.value.code == "METRICS_PERIOD_INVALID"

    def test_台账行构造记录(self):
        record = case_from_row(
            {
                "case_key": "aaaa1111bbbb2222#1",
                "period": PERIOD,
                "rule_version": RULE_V2,
                "status": STATUS_CONFIRMED,
            }
        )
        assert record.episode_count == 1
        assert record.receipt == ""


class Test统计区间:
    """统计的是指定监测月份，不是全院。"""

    def test_其他月份的记录被排除(self):
        records = [
            _case(1, status=STATUS_CONFIRMED, period=PERIOD),
            _case(2, status=STATUS_CONFIRMED, period="2026-03"),
        ]
        selection = select_confirmed(records, period=PERIOD, rule_version=RULE_V2)
        assert selection.confirmed_case_count == 1
        assert selection.excluded_other_period == 1

    def test_跨年月份不混算(self):
        records = [
            _case(1, status=STATUS_CONFIRMED, period="2025-12"),
            _case(2, status=STATUS_CONFIRMED, period="2026-01"),
        ]
        december = compute_underreport_rate(
            records, period="2025-12", rule_version=RULE_V2
        )
        january = compute_underreport_rate(
            records, period="2026-01", rule_version=RULE_V2
        )
        assert december.denominator == 1.0
        assert january.denominator == 1.0


class Test产出件与确定性:
    def test_产出件不含可识别明细(self):
        bundle = compute_metrics(
            _mixed_set(), period=PERIOD, rule_version=RULE_V2, inpatient_total=200
        )
        blob = repr(bundle.as_rows()) + bundle.underreport_rate.display()
        for field in ("姓名", "床号", "身份证", "inpatient_no"):
            assert field not in blob

    def test_两次复算逐位相等(self):
        first = compute_metrics(
            _mixed_set(), period=PERIOD, rule_version=RULE_V2, inpatient_total=200
        )
        second = compute_metrics(
            _mixed_set(), period=PERIOD, rule_version=RULE_V2, inpatient_total=200
        )
        assert first.underreport_rate.as_row() == second.underreport_rate.as_row()
        assert first.incidence_rate.as_row() == second.incidence_rate.as_row()


FIXTURES = Path(__file__).resolve().parent / "fixtures"


class Test运维入口脚本:
    """``scripts/eval_metrics.py`` 是复算链路的运维入口（可复现验证）。"""

    def test_台账样例复算出两个比率(self, tmp_path, capsys):
        out = tmp_path / "metrics.json"
        code = _eval_metrics_main(
            [
                "--records",
                str(FIXTURES / "台账样例_候选状态.jsonl"),
                "--period",
                "2026-02",
                "--census",
                str(FIXTURES / "住院患者数样例.json"),
                "--out",
                str(out),
            ]
        )
        assert code == 0
        payload = json.loads(out.read_text(encoding="utf-8"))
        assert payload["period"] == "2026-02"
        assert payload["rule_version"] == "v2"
        assert payload["underreport_rate"]["basis_ref"] == UNDERREPORT_BASIS
        assert payload["underreport_rate"]["value"] == "50.0000"
        assert payload["incidence_rate"]["value"] == "28.5714"
        assert payload["counts"]["未确认候选数"] == 6
        assert "漏报率" in capsys.readouterr().out

    def test_缺分母来源时退出码为二(self, tmp_path):
        code = _eval_metrics_main(
            [
                "--records",
                str(FIXTURES / "台账样例_候选状态.jsonl"),
                "--period",
                "2026-02",
            ]
        )
        assert code == 2

    def test_台账行坏了时报错不静默跳过(self, tmp_path):
        bad = tmp_path / "bad.jsonl"
        bad.write_text('{"case_key": "a#1", "period": "2026-02"}\n不是 JSON\n', encoding="utf-8")
        code = _eval_metrics_main(
            [
                "--records",
                str(bad),
                "--period",
                "2026-02",
                "--census",
                str(FIXTURES / "住院患者数样例.json"),
            ]
        )
        assert code == 2

    def test_跨版本台账被拒不出一数(self, tmp_path):
        mixed = tmp_path / "mixed.jsonl"
        mixed.write_text(
            json.dumps(
                {
                    "case_key": "a#1",
                    "period": "2026-02",
                    "rule_version": "v2",
                    "status": "confirmed",
                },
                ensure_ascii=False,
            )
            + "\n"
            + json.dumps(
                {
                    "case_key": "b#1",
                    "period": "2026-02",
                    "rule_version": "v3",
                    "status": "confirmed",
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        code = _eval_metrics_main(
            [
                "--records",
                str(mixed),
                "--period",
                "2026-02",
                "--census",
                str(FIXTURES / "住院患者数样例.json"),
            ]
        )
        assert code == 2
