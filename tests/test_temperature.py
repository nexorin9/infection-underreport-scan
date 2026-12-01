"""体温要素检查器的判定算子用例（WS/T 312—2023 附录 A.2.2 + 附录 A.3.5）。

**本文件钉的是体温要素的判定算子**，跨要素的一致性（结论四值语义、依据条款号
格式、要素名不串味）由 ``tests/test_checkers.py`` 的体温分组钉。

**本组最关键的一条否定式断言**：**缺 38.5℃ 采样时点报的是「时点缺口」，不是
「体温要素缺失」**。体温单本身在，缺的是「送检那天附近有没有一次采样」；判成
``missing`` 会让「有体温但缺关键采样」被当成缺件推进补录队列——那是口径 v1 的
错法（金标准 GOLD-0083 就是这条口径升版的用例），v2 起必须改过来。
"""

from __future__ import annotations

import datetime as dt

import pytest

from infection_scan.checkers.temperature import (
    TEMPERATURE_MAX,
    TEMPERATURE_MIN,
    TEMPERATURE_SAMPLING_MISSING_LABEL,
    TEMPERATURE_SAMPLING_POLICY,
    TEMPERATURE_SAMPLING_WINDOW_DAYS,
    TemperatureSamplingPolicy,
    check_temperature,
)
from infection_scan.checkers.verdict import (
    VERDICT_COMPLETE,
    VERDICT_CONFLICT,
    VERDICT_MISSING,
    VERDICT_UNDETERMINED,
)

VIEWS = ("护理_体温视图",)

#: 送检日期（本组默认基准）
SEND_DATE = dt.date(2026, 2, 1)


def _record(**overrides):
    """一条最小病例记录（体温组按需覆盖字段）。"""

    from infection_scan.normalize import CaseRecord

    base = {
        "case_key": "04e0a31d4d408a55#1",
        "inpatient_times": 1,
        "dept_code": "0301",
        "dept_name": "呼吸内科",
        "specimen_no": "<SPECIMEN_NO_0001>",
        "specimen_type": "痰液",
        "pathogen_name": "铜绿假单胞菌",
        "susceptibility": [{"drug": "头孢曲松", "result": "敏感"}],
        "culture_send_date": SEND_DATE,
        "culture_report_time": dt.datetime(2026, 2, 3, 9, 0),
        "diagnosis": [{"name": "肺部感染", "code": "J15.9", "time": "2026-01-31"}],
        "temperature": [{"time": "2026-02-01T15:00:00", "value": 38.2}],
    }
    base.update(overrides)
    return CaseRecord(**base)


# ---------------------------------------------------------------------------
# 齐备
# ---------------------------------------------------------------------------


class Test齐备:
    """体温单可取 + 采样窗内有记录 → 齐备。"""

    def test_采样窗内有体温记录判齐备(self) -> None:
        verdict = check_temperature(_record(), source_views=VIEWS)
        assert verdict.verdict == VERDICT_COMPLETE
        assert verdict.element == "体温"
        assert "附录 A.2.2" in verdict.basis_ref
        assert verdict.source_views == VIEWS
        assert verdict.duration_ms >= 0

    def test_采样窗边界当日报齐备(self) -> None:
        """送检日期当日 ±1 日内的记录都算窗内（绝对时间窗，不是位置口径）。"""

        for moment in ("2026-01-31T08:00:00", "2026-02-02T08:00:00"):
            verdict = check_temperature(
                _record(temperature=[{"time": moment, "value": 38.2}]),
                source_views=VIEWS,
            )
            assert verdict.verdict == VERDICT_COMPLETE, moment

    def test_窗内多条体温取最近一条并记录采样时间(self) -> None:
        """窗内多条时取**离送检日期最近**的一条，并在结论里记下采样时点。"""

        verdict = check_temperature(
            _record(
                temperature=[
                    {"time": "2026-01-31T08:00:00", "value": 37.0},
                    {"time": "2026-02-01T20:00:00", "value": 39.1},
                    {"time": "2026-02-01T06:00:00", "value": 36.8},
                ]
            ),
            source_views=VIEWS,
        )
        assert verdict.verdict == VERDICT_COMPLETE
        assert "2026-02-01T20:00:00" in verdict.detail
        assert "39.1" in verdict.detail
        # 最近的采样时点只取一条（不把三条都当成采样时点）
        assert "2026-01-31T08:00:00" not in verdict.detail

    def test_只有时刻没有体温值仍算采样时点并说明(self) -> None:
        """护理单只记了时刻没记数值：时点在，但不假装测到了数值。"""

        verdict = check_temperature(
            _record(temperature=[{"time": "2026-02-01T15:00:00", "value": ""}]),
            source_views=VIEWS,
        )
        assert verdict.verdict == VERDICT_COMPLETE
        assert "未记体温值" in verdict.detail

    def test_送检日期缺失时采样窗不触发(self) -> None:
        """基准取不到就不拿猜出来的窗报缺口；「送检日期缺失」由培养要素判。"""

        verdict = check_temperature(_record(culture_send_date=None), source_views=VIEWS)
        assert verdict.verdict == VERDICT_COMPLETE
        assert "送检日期缺失" in verdict.detail
        assert "培养要素" in verdict.detail
        assert not verdict.expected_missing_elements


# ---------------------------------------------------------------------------
# 采样时点缺口（本组的核心否定式断言）
# ---------------------------------------------------------------------------


class Test采样时点缺口:
    """缺采样时点 → 报时点缺口（``undetermined``），**不判要素缺失**。"""

    def test_窗内无记录报采样时点缺口而非要素缺失(self) -> None:
        verdict = check_temperature(
            _record(temperature=[{"time": "2026-02-05T09:00:00", "value": 37.1}]),
            source_views=VIEWS,
        )
        assert verdict.verdict == VERDICT_UNDETERMINED
        assert verdict.verdict != VERDICT_MISSING
        assert verdict.expected_missing_elements == (TEMPERATURE_SAMPLING_MISSING_LABEL,)
        assert "采样时点" in verdict.detail
        assert "体温单本身在" in verdict.detail

    def test_缺口名与金标准逐字一致(self) -> None:
        """缺口名必须与标注口径逐字一致（界面证据卡按它展示）。"""

        assert TEMPERATURE_SAMPLING_MISSING_LABEL == "38.5℃ 采样时点"

    def test_窗外两天的记录不算窗内(self) -> None:
        """送检日期 ±2 日的记录落在窗外 → 报缺口（绝对时间窗口径）。"""

        verdict = check_temperature(
            _record(temperature=[{"time": "2026-02-03T09:00:00", "value": 37.1}]),
            source_views=VIEWS,
        )
        assert verdict.verdict == VERDICT_UNDETERMINED
        assert verdict.expected_missing_elements == (TEMPERATURE_SAMPLING_MISSING_LABEL,)

    def test_采样窗半宽可配(self) -> None:
        """院内把采样窗改宽 → 同一处代码按声明改判，不改判定逻辑。"""

        policy = TemperatureSamplingPolicy(
            policy_id="R2-TEMPERATURE-SAMPLING",
            window_days=3,
            note="本轮测试用：采样窗放宽到 ±3 日",
        )
        verdict = check_temperature(
            _record(temperature=[{"time": "2026-02-03T09:00:00", "value": 37.1}]),
            source_views=VIEWS,
            sampling_policy=policy,
        )
        assert verdict.verdict == VERDICT_COMPLETE

    def test_口径未声明采样窗时不触发缺口算子(self) -> None:
        """采样窗未声明 → 不拿猜出来的窗报缺口，结论写明未声明。"""

        verdict = check_temperature(
            _record(temperature=[{"time": "2026-02-05T09:00:00", "value": 37.1}]),
            source_views=VIEWS,
            sampling_policy=None,
        )
        assert verdict.verdict == VERDICT_COMPLETE
        assert "尚未声明采样窗" in verdict.detail
        assert not verdict.expected_missing_elements

    def test_非法采样窗声明直接报错(self) -> None:
        with pytest.raises(ValueError):
            TemperatureSamplingPolicy(policy_id="X", window_days=-1)
        with pytest.raises(ValueError):
            TemperatureSamplingPolicy(policy_id="X", basis_field="culture_report_time")
        with pytest.raises(ValueError):
            TemperatureSamplingPolicy(policy_id="X", verdict_when_gap=VERDICT_COMPLETE)

    def test_默认采样窗是送检日期正负一日(self) -> None:
        assert TEMPERATURE_SAMPLING_WINDOW_DAYS == 1
        assert TEMPERATURE_SAMPLING_POLICY.window_days == 1
        assert TEMPERATURE_SAMPLING_POLICY.basis_field == "culture_send_date"


# ---------------------------------------------------------------------------
# 冲突
# ---------------------------------------------------------------------------


class Test冲突:
    """取值越界 / 同一时刻两处打架 → 冲突。"""

    def test_取值高于上限判冲突并列允许值域(self) -> None:
        verdict = check_temperature(
            _record(temperature=[{"time": "2026-02-01T15:00:00", "value": 45.6}]),
            source_views=VIEWS,
        )
        assert verdict.verdict == VERDICT_CONFLICT
        assert any("45.6" in item for item in verdict.conflict_detail)
        assert any("允许值域" in item for item in verdict.conflict_detail)
        assert "附录 A.2.2" in verdict.basis_ref

    def test_取值低于下限判冲突(self) -> None:
        verdict = check_temperature(
            _record(temperature=[{"time": "2026-02-01T15:00:00", "value": 28.0}]),
            source_views=VIEWS,
        )
        assert verdict.verdict == VERDICT_CONFLICT
        assert any("28.0" in item for item in verdict.conflict_detail)

    def test_取值非数值判冲突(self) -> None:
        verdict = check_temperature(
            _record(temperature=[{"time": "2026-02-01T15:00:00", "value": "发热"}]),
            source_views=VIEWS,
        )
        assert verdict.verdict == VERDICT_CONFLICT
        assert any("不是数值" in item for item in verdict.conflict_detail)

    def test_不替护理科归一越界取值(self) -> None:
        """45.6℃ 不许被悄悄截成 45.0℃——结论里保留原始取值。"""

        verdict = check_temperature(
            _record(temperature=[{"time": "2026-02-01T15:00:00", "value": 45.6}]),
            source_views=VIEWS,
        )
        actual = [item for item in verdict.conflict_detail if "实际取值" in item]
        assert actual == ["体温实际取值: 45.6"]

    def test_同一时刻两来源取值不一致判冲突(self) -> None:
        """护理体温单与设备采集各记一条 → 差集非空即冲突（附录 A.3.5）。"""

        verdict = check_temperature(
            _record(
                temperature=[
                    {"time": "2026-02-01T15:00:00", "value": 38.9},
                    {"time": "2026-02-01T15:00:00", "value": 41.4},
                ]
            ),
            source_views=VIEWS,
        )
        assert verdict.verdict == VERDICT_CONFLICT
        assert "附录 A.3.5" in verdict.basis_ref
        assert "体温 2026-02-01T15:00:00: 38.9" in verdict.conflict_detail
        assert "体温 2026-02-01T15:00:00: 41.4" in verdict.conflict_detail

    def test_同一时刻写法差异不算冲突(self) -> None:
        """38.9 与 38.90 是同一个取值，按数值比不按文本比。"""

        verdict = check_temperature(
            _record(
                temperature=[
                    {"time": "2026-02-01T15:00:00", "value": 38.9},
                    {"time": "2026-02-01T15:00:00", "value": 38.90},
                ]
            ),
            source_views=VIEWS,
        )
        assert verdict.verdict == VERDICT_COMPLETE

    def test_不同时刻取值不同不算冲突(self) -> None:
        """体温本来就会波动，不同时刻取值不同属正常。"""

        verdict = check_temperature(
            _record(
                temperature=[
                    {"time": "2026-02-01T06:00:00", "value": 36.8},
                    {"time": "2026-02-01T20:00:00", "value": 39.1},
                ]
            ),
            source_views=VIEWS,
        )
        assert verdict.verdict == VERDICT_COMPLETE


# ---------------------------------------------------------------------------
# 不可判定
# ---------------------------------------------------------------------------


class Test不可判定:
    """证据不足一律拒判，不猜。"""

    def test_体温单为空判不可判定而非缺失(self) -> None:
        verdict = check_temperature(_record(temperature=[]), source_views=VIEWS)
        assert verdict.verdict == VERDICT_UNDETERMINED
        assert verdict.verdict != VERDICT_MISSING
        assert verdict.verdict != VERDICT_COMPLETE
        assert "没测" in verdict.detail

    def test_来源未取到判不可判定而非缺失(self) -> None:
        """来源未取到（``None``）≠ 取到了但为空（``[]``）。"""

        verdict = check_temperature(_record(temperature=None), source_views=VIEWS)
        assert verdict.verdict == VERDICT_UNDETERMINED
        assert verdict.verdict != VERDICT_MISSING
        assert "未取到" in verdict.detail

    def test_要素分散跨科室判不可判定(self) -> None:
        """转科场景：体温单按所在科室分片，别科的记录不能算本次住院的采样时点。"""

        verdict = check_temperature(
            _record(
                temperature=[{"time": "2026-02-01T15:00:00", "value": 38.2, "dept": "0902"}]
            ),
            source_views=VIEWS,
        )
        assert verdict.verdict == VERDICT_UNDETERMINED
        assert "跨科室" in verdict.detail

    def test_主键不可派生判不可判定(self) -> None:
        verdict = check_temperature(_record(inpatient_times=0), source_views=VIEWS)
        assert verdict.verdict == VERDICT_UNDETERMINED
        assert "附录 A.1" in verdict.basis_ref

    def test_测量时间无法解析判不可判定(self) -> None:
        """时刻坏掉的记录不能被悄悄丢掉——否则「核不了」会被误报成「缺时点」。"""

        verdict = check_temperature(
            _record(temperature=[{"time": "昨天下午", "value": 38.2}]),
            source_views=VIEWS,
        )
        assert verdict.verdict == VERDICT_UNDETERMINED
        assert not verdict.expected_missing_elements
        assert "无法解析" in verdict.detail


# ---------------------------------------------------------------------------
# 契约与注册表
# ---------------------------------------------------------------------------


class Test结论契约:
    """每条结论三字段齐备、要素名不串味、产出件无 PII。"""

    def test_三字段齐备(self) -> None:
        for record in (
            _record(),
            _record(temperature=[]),
            _record(temperature=[{"time": "2026-02-05T09:00:00", "value": 37.1}]),
            _record(temperature=[{"time": "2026-02-01T15:00:00", "value": 45.6}]),
        ):
            verdict = check_temperature(record, source_views=VIEWS)
            assert verdict.basis_ref
            assert verdict.source_views
            assert verdict.duration_ms >= 0
            assert verdict.element == "体温"

    def test_产出件不含可识别明细(self) -> None:
        verdict = check_temperature(_record(), source_views=VIEWS)
        row = verdict.as_row()
        blob = " ".join(row.values())
        for field in ("姓名", "床号", "身份证", "住院号"):
            assert field not in blob

    def test_经注册表跑的结论与直接调用一致(self) -> None:
        from infection_scan.checkers.rules import judge

        record = _record(temperature=[{"time": "2026-02-05T09:00:00", "value": 37.1}])
        direct = check_temperature(record, source_views=VIEWS)
        registered = judge(record, "体温")
        assert registered.verdict == direct.verdict
        assert registered.basis_ref == direct.basis_ref
        assert registered.element == "体温"

    def test_注册表枚举出体温要素检查器(self) -> None:
        from infection_scan.checkers.registry import REGISTRY

        checker = REGISTRY.get("体温")
        assert checker.name == "temperature-element"
        assert checker.source_views == VIEWS
        assert "temperature" in checker.inputs


# ---------------------------------------------------------------------------
# 端到端：文件投递路
# ---------------------------------------------------------------------------


class Test文件投递路:
    """护理部投递的体温单导出要能进到结论里（三路取数口径一致）。"""

    def test_文件投递路的体温记录进到结论(self, tmp_path) -> None:
        from fixtures import conformance_sample as cs

        from infection_scan.config import Config
        from infection_scan.ingest.file_adapter import FileAdapter

        inbox = cs.build_file_delivery(tmp_path / "inbox")
        result = FileAdapter(
            Config(case_key_secret="temperature-e2e-secret"), inbox_dir=inbox
        ).read()

        with_samples = [record for record in result.records if record.temperature]
        assert with_samples, "文件投递路必须读出体温记录"
        for record in with_samples:
            for entry in record.temperature or []:
                assert entry.get("time"), "体温导出必须带测量时间"
                assert entry.get("value") is not None, "体温导出必须带体温值"

        verdicts = [
            check_temperature(record, source_views=result.source_views())
            for record in with_samples
        ]
        assert verdicts
        for verdict in verdicts:
            assert verdict.verdict in (
                VERDICT_COMPLETE,
                VERDICT_UNDETERMINED,
                VERDICT_CONFLICT,
            )
            assert verdict.basis_ref
            assert verdict.source_views

    def test_文件投递路缺体温导出时该要素不可判定(self, tmp_path) -> None:
        """体温单没投递 → 该来源标「未取到」→ 不可判定（不判缺失）。"""

        from fixtures import conformance_sample as cs

        from infection_scan.config import Config
        from infection_scan.ingest.file_adapter import FileAdapter

        inbox = cs.build_file_delivery(tmp_path / "inbox")
        for path in inbox.glob("*体温*"):
            path.unlink()

        result = FileAdapter(
            Config(case_key_secret="temperature-e2e-secret"), inbox_dir=inbox
        ).read()
        assert result.records, "培养回报仍在，读得出病例"

        for record in result.records:
            verdict = check_temperature(record, source_views=result.source_views())
            assert verdict.verdict == VERDICT_UNDETERMINED
            assert verdict.verdict != VERDICT_MISSING
            assert "未取到" in verdict.detail


# ---------------------------------------------------------------------------
# 判得对：金标准体温用例逐条核对
# ---------------------------------------------------------------------------


class Test金标准体温用例:
    """金标准里 10 条体温用例（人工标注 + 第三人仲裁）逐条核对。"""

    @staticmethod
    def _temperature_cases():
        from infection_scan.gold import load_cases

        return [row for row in load_cases() if row["element"] == "体温"]

    def test_金标准体温用例全判对(self) -> None:
        from infection_scan.checkers.rules import judge
        from infection_scan.normalize import case_record_from_facts

        cases = self._temperature_cases()
        assert len(cases) >= 10, f"金标准体温用例只有 {len(cases)} 条"
        wrong = []
        for row in cases:
            record = case_record_from_facts(row["input"])
            verdict = judge(record, "体温")
            if verdict.verdict != row["expected_verdict"]:
                wrong.append((row["case_id"], row["expected_verdict"], verdict.verdict))
            for name in row.get("expected_missing_elements", []):
                assert name in verdict.expected_missing_elements, row["case_id"]
        assert not wrong, f"体温要素误判：{wrong}"

    def test_金标准体温用例的依据条款号一致(self) -> None:
        from infection_scan.checkers.rules import judge
        from infection_scan.normalize import case_record_from_facts

        for row in self._temperature_cases():
            record = case_record_from_facts(row["input"])
            verdict = judge(record, "体温")
            expected_clause = row["expected_basis"].split("@", 1)[0]
            assert verdict.basis_ref.split("@", 1)[0] == expected_clause, row["case_id"]

    def test_金标准里的采样时点缺口用例确为时点缺口(self) -> None:
        """金标准 NEG-TEMP-SAMPLING 四条：报的是时点缺口，不是要素缺失。"""

        from infection_scan.checkers.rules import judge
        from infection_scan.normalize import case_record_from_facts

        gaps = [
            row
            for row in self._temperature_cases()
            if row.get("negative_category") == "NEG-TEMP-SAMPLING"
        ]
        assert len(gaps) >= 3
        for row in gaps:
            record = case_record_from_facts(row["input"])
            verdict = judge(record, "体温")
            assert verdict.verdict == VERDICT_UNDETERMINED, row["case_id"]
            assert verdict.verdict != VERDICT_MISSING, row["case_id"]
            assert verdict.expected_missing_elements == (TEMPERATURE_SAMPLING_MISSING_LABEL,)
