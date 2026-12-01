"""口径变更影响分析（``checkers/impact.py``）的判定断言。

覆盖：

* 规则差集 —— 新增 / 修改 / 失效三类各 ≥1 例；**版本号变化本身不算口径变化**；
* 受影响定位 —— 依赖落在差异集内的候选受影响，不在的**不受影响且不被重算**；
* 逐条旧结论 / 新结论 / 变化原因（哪条规则、哪个字段、期望依据条款号）；
* 预演模式 —— 只算不落库，台账条数不变；落库须显式开关并记录操作人；
* 重算失败 —— 显式报错，**不静默说「没变」**；
* 脱敏 —— 报告与落库行里没有姓名 / 床号 / 身份证 / 原始住院号。
"""

from __future__ import annotations

import datetime as dt
import json
from dataclasses import replace
from pathlib import Path

import pytest

from infection_scan.checkers.impact import (
    CHANGE_ADDED,
    CHANGE_MODIFIED,
    CHANGE_REMOVED,
    COMPARED_FIELDS,
    IMPACT_ERROR_CODES,
    HistoricalCandidate,
    ImpactError,
    InMemoryImpactSink,
    analyze_impact,
    dependencies_of,
    diff_rule_tables,
    recompute_from_record,
    rule_table_from_spec,
)
from infection_scan.checkers.rule_spec import (
    ELEMENT_CANDIDATE,
    RULE_R12_SUMMARY_PRIORITY,
    RULE_R14_CULTURE_SUSCEPTIBILITY_EXPR,
    RULE_R13_CULTURE_CORE_EXPR,
    RULE_R21_HOUSE_READMIT_SCOPE,
    RULES,
)
from infection_scan.checkers.rule_table import RULE_TABLE, RuleTable
from infection_scan.checkers.verdict import (
    VERDICT_COMPLETE,
    VERDICT_CONFLICT,
    VERDICT_MISSING,
    VERDICT_UNDETERMINED,
    build_verdict,
)
from infection_scan.normalize import CaseRecord

# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------

#: 升版示例里被改掉的那条口径：药敏「为假」时的结论落点 missing → undetermined。
CHANGED_RULE_ID = RULE_R14_CULTURE_SUSCEPTIBILITY_EXPR.rule_id

#: 升版示例里新增的那条口径。
ADDED_RULE_ID = "R23-HOUSE-SUSP-REPORT-DEADLINE"

#: 升版示例里失效的那条口径。
REMOVED_RULE_ID = RULE_R21_HOUSE_READMIT_SCOPE.rule_id


def _table(version: str, rules) -> RuleTable:
    """按版本号建一张表（各条目 ``rule_version`` 同步）。"""

    return RuleTable(
        version=version,
        rules=tuple(replace(rule, rule_version=version) for rule in rules),
    )


def _new_table() -> RuleTable:
    """v3 口径表：改一条 + 加一条 + 删一条。"""

    changed = replace(
        RULE_R14_CULTURE_SUSCEPTIBILITY_EXPR,
        false_verdict=VERDICT_MISSING,
        title="药物敏感试验结果：为假时按院内细则判要素缺失",
    )
    added = replace(
        RULE_R13_CULTURE_CORE_EXPR,
        rule_id=ADDED_RULE_ID,
        element="培养",
        title="【v3 新增】药敏回报时限（院内细则）",
        operator="待填：药敏回报时限（送检后 N 日内）",
        expression="present(culture_send_date)",
        true_verdict=VERDICT_COMPLETE,
        false_verdict=VERDICT_UNDETERMINED,
    )
    rules = [
        rule
        for rule in RULES
        if rule.rule_id not in (CHANGED_RULE_ID, REMOVED_RULE_ID)
    ]
    rules.append(changed)
    rules.append(added)
    return _table("v3", rules)


def _record(case_key: str = "aaaa1111bbbb2222#1") -> CaseRecord:
    """一条脱敏病例事实（无姓名 / 床号 / 身份证）。"""

    return CaseRecord(
        case_key=case_key,
        inpatient_times=1,
        dept_code="0301",
        dept_name="呼吸内科",
        specimen_no="SPECIMEN_NO_0001",
        specimen_type="痰液",
        pathogen_name="铜绿假单胞菌",
        susceptibility=[{"drug": "头孢曲松", "result": "耐药"}],
        culture_send_date=dt.date(2026, 1, 20),
        culture_report_time=dt.datetime(2026, 1, 23, 9, 0),
        diagnosis=[{"name": "肺炎", "code": "J18.9", "time": "2026-01-19"}],
        operation=[],
        antibiotic_order=[],
        temperature=[{"time": "2026-01-20 08:00", "value": 38.2}],
        source_views=("LIS_培养视图", "HIS_诊断视图", "护理_体温视图"),
    )


def _conflict_and_missing_record(case_key: str = "cccc3333dddd4444#1") -> CaseRecord:
    """一条同时含「来源冲突」与「要素缺失」的病例事实。

    * 体温：同一时刻两条取值（38.4℃ / 37.8℃）→ 附录 A.3.5 判 **冲突**；
    * 诊断：取到了但为空 → **要素缺失**。

    两条同时存在时，归并顺序（冲突 > 缺失 vs 缺失 > 冲突）决定候选结论落在哪
    一个 —— 归并口径一改，这条候选的结论就真的变。
    """

    return CaseRecord(
        case_key=case_key,
        inpatient_times=1,
        dept_code="0301",
        dept_name="呼吸内科",
        specimen_no="SPECIMEN_NO_0002",
        specimen_type="痰液",
        pathogen_name="铜绿假单胞菌",
        susceptibility=[{"drug": "头孢曲松", "result": "耐药"}],
        culture_send_date=dt.date(2026, 1, 20),
        culture_report_time=dt.datetime(2026, 1, 23, 9, 0),
        diagnosis=[],
        operation=[],
        antibiotic_order=[],
        temperature=[
            {"time": "2026-01-20 08:00", "value": 38.4},
            {"time": "2026-01-20 08:00", "value": 37.8},
        ],
        source_views=("LIS_培养视图", "HIS_诊断视图", "护理_体温视图"),
    )


def _candidate(
    *,
    case_key: str = "aaaa1111bbbb2222#1",
    verdict: str = VERDICT_COMPLETE,
    rule_ids: tuple[str, ...] = (CHANGED_RULE_ID, RULE_R12_SUMMARY_PRIORITY.rule_id),
    record: CaseRecord | None = None,
    period: str = "2026-02",
    rule_version: str = "v2",
) -> HistoricalCandidate:
    """一条历史候选。"""

    return HistoricalCandidate(
        case_key=case_key,
        period=period,
        rule_version=rule_version,
        verdict=verdict,
        basis_ref="WS/T 312—2023 附录 A.2@v2",
        rule_ids=rule_ids,
        element=ELEMENT_CANDIDATE,
        source_views=("LIS_培养视图", "HIS_诊断视图"),
        record=record,
    )


# ---------------------------------------------------------------------------
# 规则差集
# ---------------------------------------------------------------------------


class Test规则差集:
    def test_新增规则进新增集(self):
        diff = diff_rule_tables(RULE_TABLE, _new_table())
        assert ADDED_RULE_ID in [change.rule_id for change in diff.added]
        change = diff.change_of(ADDED_RULE_ID)
        assert change is not None
        assert change.change_type == CHANGE_ADDED
        assert "药敏回报时限" in change.describe()

    def test_修改规则进修改集且列出差异字段(self):
        diff = diff_rule_tables(RULE_TABLE, _new_table())
        assert CHANGED_RULE_ID in [change.rule_id for change in diff.modified]
        change = diff.change_of(CHANGED_RULE_ID)
        assert change.change_type == CHANGE_MODIFIED
        assert "false_verdict" in change.changed_fields
        assert change.old_snapshot["false_verdict"] == VERDICT_UNDETERMINED
        assert change.new_snapshot["false_verdict"] == VERDICT_MISSING

    def test_失效规则进失效集(self):
        diff = diff_rule_tables(RULE_TABLE, _new_table())
        assert REMOVED_RULE_ID in [change.rule_id for change in diff.removed]
        change = diff.change_of(REMOVED_RULE_ID)
        assert change.change_type == CHANGE_REMOVED
        assert "失效" in change.describe()

    def test_三类差异各至少一条(self):
        diff = diff_rule_tables(RULE_TABLE, _new_table())
        assert len(diff.added) >= 1
        assert len(diff.modified) >= 1
        assert len(diff.removed) >= 1
        assert set(diff.changed_rule_ids) == {
            ADDED_RULE_ID,
            CHANGED_RULE_ID,
            REMOVED_RULE_ID,
        }

    def test_版本号变化本身不算口径变化(self):
        """升版时每条规则的 ``rule_version`` 都变 —— 那不是口径变化。"""

        bumped = _table("v3", RULES)
        diff = diff_rule_tables(RULE_TABLE, bumped)
        assert diff.is_empty is True
        assert diff.changed_rule_ids == ()
        assert "rule_version" not in COMPARED_FIELDS

    def test_同版本差集报错(self):
        with pytest.raises(ImpactError) as excinfo:
            diff_rule_tables(RULE_TABLE, _table("v2", RULES))
        assert excinfo.value.code == "IMPACT_DIFF_VERSION_SAME"
        assert excinfo.value.code in IMPACT_ERROR_CODES

    def test_差集摘要含版本与数量(self):
        diff = diff_rule_tables(RULE_TABLE, _new_table())
        text = diff.describe()
        assert "v2" in text and "v3" in text
        assert "新增 1 条" in text


# ---------------------------------------------------------------------------
# 受影响定位
# ---------------------------------------------------------------------------


class Test受影响定位:
    def test_依赖命中差异规则的候选受影响(self):
        report = analyze_impact(
            old_table=RULE_TABLE,
            new_table=_new_table(),
            candidates=[_candidate()],
        )
        assert len(report.impacted) == 1
        assert CHANGED_RULE_ID in report.impacted[0].changed_rule_ids

    def test_依赖未变规则的候选不受影响(self):
        report = analyze_impact(
            old_table=RULE_TABLE,
            new_table=_new_table(),
            candidates=[
                _candidate(rule_ids=("R1-DIAGNOSIS", "R2-CULTURE-CORE")),
            ],
        )
        assert report.impacted == ()
        assert report.unaffected_count == 1
        assert report.total_candidates == 1

    def test_不受影响的候选不被重算(self):
        """不得全量重算后假装「都没变」。"""

        calls: list[str] = []

        def _recompute(candidate, table):
            calls.append(candidate.case_key)
            return build_verdict(
                case_key=candidate.case_key,
                element=ELEMENT_CANDIDATE,
                verdict=VERDICT_COMPLETE,
                basis_ref="WS/T 312—2023 附录 A.2@v3",
                source_views=("LIS_培养视图",),
                duration_ms=1.0,
            )

        report = analyze_impact(
            old_table=RULE_TABLE,
            new_table=_new_table(),
            candidates=[
                _candidate(case_key="hit#1"),
                _candidate(case_key="miss#1", rule_ids=("R1-DIAGNOSIS",)),
                _candidate(case_key="miss#2", rule_ids=("R2-CULTURE-CORE",)),
            ],
            recompute=_recompute,
        )
        assert len(report.impacted) == 1
        assert report.unaffected_count == 2
        assert calls == ["hit#1"]

    def test_归并口径改动影响全部候选(self):
        """R12 归并口径进了每条候选的依赖集 → 改它 = 全部候选受影响。"""

        new_table = _table(
            "v3",
            [replace(rule, rule_version="v3") for rule in RULES],
        )
        changed_table = RuleTable(
            version="v3",
            rules=tuple(
                replace(rule, rule_version="v3", operator=f"{rule.operator}（v3 调整）")
                if rule.rule_id == RULE_R12_SUMMARY_PRIORITY.rule_id
                else replace(rule, rule_version="v3")
                for rule in RULES
            ),
        )
        assert new_table.version == changed_table.version
        report = analyze_impact(
            old_table=RULE_TABLE,
            new_table=changed_table,
            candidates=[
                _candidate(case_key="a#1", rule_ids=(RULE_R12_SUMMARY_PRIORITY.rule_id,)),
                _candidate(case_key="b#1", rule_ids=(RULE_R12_SUMMARY_PRIORITY.rule_id,)),
            ],
        )
        assert len(report.impacted) == 2
        assert report.unaffected_count == 0

    def test_其它口径版本的历史候选单列统计(self):
        report = analyze_impact(
            old_table=RULE_TABLE,
            new_table=_new_table(),
            candidates=[_candidate(rule_version="v1")],
        )
        assert report.stale_version_count == 1
        assert len(report.impacted) == 1

    def test_归并口径改顺序会让候选结论真的变(self):
        """口径表里改归并顺序 → 同一条候选的结论从 conflict 变 missing。"""

        record = _conflict_and_missing_record()
        new_table = RuleTable(
            version="v3",
            rules=tuple(
                replace(
                    rule,
                    rule_version="v3",
                    priority="missing>conflict>undetermined>complete",
                )
                if rule.rule_id == RULE_R12_SUMMARY_PRIORITY.rule_id
                else replace(rule, rule_version="v3")
                for rule in RULES
            ),
        )
        report = analyze_impact(
            old_table=RULE_TABLE,
            new_table=new_table,
            candidates=[
                _candidate(
                    verdict=VERDICT_CONFLICT,
                    rule_ids=(RULE_R12_SUMMARY_PRIORITY.rule_id,),
                    record=record,
                )
            ],
            recompute=recompute_from_record,
        )
        item = report.impacted[0]
        assert item.old_verdict == VERDICT_CONFLICT
        assert item.new_verdict == VERDICT_MISSING
        assert item.verdict_changed is True
        assert "priority" in report.diff.change_of(
            RULE_R12_SUMMARY_PRIORITY.rule_id
        ).changed_fields
        assert "结论已变" in item.reason


# ---------------------------------------------------------------------------
# 逐条结论与变化原因
# ---------------------------------------------------------------------------


class Test逐条结论与变化原因:
    def test_给出旧结论新结论与依据(self):
        report = analyze_impact(
            old_table=RULE_TABLE,
            new_table=_new_table(),
            candidates=[_candidate(verdict=VERDICT_COMPLETE, record=_record())],
            recompute=recompute_from_record,
        )
        item = report.impacted[0]
        assert item.old_verdict == VERDICT_COMPLETE
        assert item.recomputed is True
        assert item.new_verdict in (VERDICT_COMPLETE, VERDICT_MISSING, VERDICT_UNDETERMINED)
        assert item.new_basis_ref
        assert item.old_basis_ref == "WS/T 312—2023 附录 A.2@v2"

    def test_变化原因点名规则字段与依据条款号(self):
        report = analyze_impact(
            old_table=RULE_TABLE,
            new_table=_new_table(),
            candidates=[_candidate(record=_record())],
            recompute=recompute_from_record,
        )
        reason = report.impacted[0].reason
        assert CHANGED_RULE_ID in reason
        assert "false_verdict" in reason
        assert "undetermined" in reason and "missing" in reason
        assert "WS/T 312" in reason

    def test_结论变与未变分别标出(self):
        record = _record()
        computed = recompute_from_record(
            _candidate(record=record), RULE_TABLE
        ).verdict
        other = VERDICT_COMPLETE if computed != VERDICT_COMPLETE else VERDICT_MISSING

        changed = analyze_impact(
            old_table=RULE_TABLE,
            new_table=_new_table(),
            candidates=[_candidate(verdict=other, record=record)],
            recompute=recompute_from_record,
        )
        assert changed.impacted[0].verdict_changed is True
        assert "结论已变" in changed.impacted[0].reason

        same = analyze_impact(
            old_table=RULE_TABLE,
            new_table=_new_table(),
            candidates=[_candidate(verdict=computed, record=record)],
            recompute=recompute_from_record,
        )
        assert same.impacted[0].verdict_changed is False
        assert "结论未变" in same.impacted[0].reason

    def test_未重算时新结论留空并标待重跑(self):
        report = analyze_impact(
            old_table=RULE_TABLE,
            new_table=_new_table(),
            candidates=[_candidate()],
        )
        item = report.impacted[0]
        assert item.recomputed is False
        assert item.new_verdict == ""
        assert item.verdict_changed is False
        assert "待重算" in item.reason
        assert report.pending_rerun_count() == 1

    def test_重算失败显式报错不静默(self):
        def _boom(candidate, table):
            raise RuntimeError("视图字段改名")

        with pytest.raises(ImpactError) as excinfo:
            analyze_impact(
                old_table=RULE_TABLE,
                new_table=_new_table(),
                candidates=[_candidate(record=_record())],
                recompute=_boom,
            )
        assert excinfo.value.code == "IMPACT_RECOMPUTE_FAILED"
        assert "视图字段改名" in str(excinfo.value)

    def test_缺病例事实报错(self):
        with pytest.raises(ImpactError) as excinfo:
            recompute_from_record(_candidate(), RULE_TABLE)
        assert excinfo.value.code == "IMPACT_RECORD_MISSING"

    def test_依赖集可从候选汇总抽出(self):
        from infection_scan.checkers.summary import summarize_record

        summary = summarize_record(_record())
        deps = dependencies_of(summary)
        assert RULE_R12_SUMMARY_PRIORITY.rule_id in deps
        assert all(dep for dep in deps)

    def test_依赖集可补表达式口径条目(self):
        from infection_scan.checkers.summary import summarize_record

        summary = summarize_record(_record())
        deps = dependencies_of(summary, extra_rule_ids=(ADDED_RULE_ID,))
        assert deps[-1] == ADDED_RULE_ID


# ---------------------------------------------------------------------------
# 预演与落库
# ---------------------------------------------------------------------------


class Test预演与落库:
    def test_预演模式不落库(self):
        sink = InMemoryImpactSink()
        report = analyze_impact(
            old_table=RULE_TABLE,
            new_table=_new_table(),
            candidates=[_candidate(record=_record())],
            recompute=recompute_from_record,
            sink=sink,
        )
        assert report.dry_run is True
        assert report.persisted_count == 0
        assert sink.calls == []
        assert sink.row_count() == 0

    def test_预演模式台账条数不变(self):
        sink = InMemoryImpactSink()
        before = sink.row_count()
        analyze_impact(
            old_table=RULE_TABLE,
            new_table=_new_table(),
            candidates=[_candidate(record=_record())],
            recompute=recompute_from_record,
            sink=sink,
        )
        assert sink.row_count() == before

    def test_落库必须显式开关(self):
        sink = InMemoryImpactSink()
        report = analyze_impact(
            old_table=RULE_TABLE,
            new_table=_new_table(),
            candidates=[_candidate(record=_record())],
            recompute=recompute_from_record,
            sink=sink,
            persist=True,
            operator="院感组长",
        )
        assert report.dry_run is False
        assert report.persisted_count == 1
        assert sink.row_count() == 1
        assert sink.rows[0]["operator"] == "院感组长"

    def test_落库缺操作人被拒(self):
        sink = InMemoryImpactSink()
        with pytest.raises(ImpactError) as excinfo:
            analyze_impact(
                old_table=RULE_TABLE,
                new_table=_new_table(),
                candidates=[_candidate(record=_record())],
                recompute=recompute_from_record,
                sink=sink,
                persist=True,
            )
        assert excinfo.value.code == "IMPACT_COMMIT_OPERATOR_REQUIRED"
        assert sink.row_count() == 0

    def test_落库缺台账落点被拒(self):
        with pytest.raises(ImpactError) as excinfo:
            analyze_impact(
                old_table=RULE_TABLE,
                new_table=_new_table(),
                candidates=[_candidate(record=_record())],
                recompute=recompute_from_record,
                persist=True,
                operator="院感组长",
            )
        assert excinfo.value.code == "IMPACT_SINK_MISSING"


# ---------------------------------------------------------------------------
# 规则表规格装载
# ---------------------------------------------------------------------------


class Test规则表规格装载:
    def test_正常装载(self):
        spec = {
            "version": "v3",
            "rules": [
                {
                    "rule_id": "R30-HOUSE-TEST",
                    "element": "培养",
                    "operator": "存在性",
                    "basis_ref": "WS/T 312—2023 附录 A.2.2",
                    "title": "测试条目",
                    "confirmed": True,
                    "expression": "present(culture_send_date)",
                    "true_verdict": "complete",
                    "false_verdict": "undetermined",
                }
            ],
        }
        table = rule_table_from_spec(spec)
        assert table.version == "v3"
        assert table.rules[0].rule_id == "R30-HOUSE-TEST"
        assert table.rules[0].rule_version == "v3"

    def test_缺版本被拒(self):
        with pytest.raises(ImpactError) as excinfo:
            rule_table_from_spec({"rules": []})
        assert excinfo.value.code == "IMPACT_SPEC_INVALID"

    def test_缺必填字段被拒(self):
        with pytest.raises(ImpactError) as excinfo:
            rule_table_from_spec(
                {"version": "v3", "rules": [{"rule_id": "R30-HOUSE-TEST"}]}
            )
        assert excinfo.value.code == "IMPACT_SPEC_INVALID"
        assert "element" in str(excinfo.value)

    def test_表本身不合法时报规格错误(self):
        with pytest.raises(ImpactError) as excinfo:
            rule_table_from_spec(
                {
                    "version": "v3",
                    "rules": [
                        {
                            "rule_id": "R30-HOUSE-TEST",
                            "element": "培养",
                            "operator": "存在性",
                            "basis_ref": "WS/T 312—2023 附录 A.2.2",
                            "title": "测试条目",
                            "true_verdict": "不是结论值",
                        }
                    ],
                }
            )
        assert excinfo.value.code == "IMPACT_SPEC_INVALID"


# ---------------------------------------------------------------------------
# 脱敏与报告
# ---------------------------------------------------------------------------


class Test脱敏与报告:
    def test_报告与落库行不含可识别明细(self):
        sink = InMemoryImpactSink()
        report = analyze_impact(
            old_table=RULE_TABLE,
            new_table=_new_table(),
            candidates=[_candidate(record=_record())],
            recompute=recompute_from_record,
            sink=sink,
            persist=True,
            operator="院感组长",
        )
        blobs = [report.as_markdown(), json.dumps(report.as_rows(), ensure_ascii=False)]
        blobs.extend(json.dumps(row, ensure_ascii=False) for row in sink.rows)
        for blob in blobs:
            assert "姓名" not in blob
            assert "床号" not in blob
            assert "身份证" not in blob
            assert "ZY0001" not in blob

    def test_markdown报告含差集与受影响清单(self):
        report = analyze_impact(
            old_table=RULE_TABLE,
            new_table=_new_table(),
            candidates=[_candidate(record=_record())],
            recompute=recompute_from_record,
        )
        text = report.as_markdown()
        assert "口径变更影响分析" in text
        assert "规则差集" in text
        assert "受影响候选" in text
        assert CHANGED_RULE_ID in text
        assert "预演" in text

    def test_无受影响候选时报告明说(self):
        report = analyze_impact(
            old_table=RULE_TABLE,
            new_table=_new_table(),
            candidates=[_candidate(rule_ids=("R1-DIAGNOSIS",))],
        )
        assert "没有候选落在规则差集内" in report.as_markdown()


# ---------------------------------------------------------------------------
# CLI 通道
# ---------------------------------------------------------------------------


class Test命令行通道:
    def test_impact子命令跑通(self, tmp_path: Path):
        from infection_scan.cli import main

        new_table_path = tmp_path / "new_table.json"
        new_table_path.write_text(
            json.dumps(_new_table().as_spec(), ensure_ascii=False),
            encoding="utf-8",
        )
        candidates_path = tmp_path / "candidates.jsonl"
        candidates_path.write_text(
            json.dumps(
                {
                    "case_key": "aaaa1111bbbb2222#1",
                    "period": "2026-02",
                    "rule_version": "v2",
                    "verdict": "complete",
                    "basis_ref": "WS/T 312—2023 附录 A.2@v2",
                    "rule_ids": [CHANGED_RULE_ID, RULE_R12_SUMMARY_PRIORITY.rule_id],
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        out_path = tmp_path / "rule-impact.md"
        exit_code = main(
            [
                "impact",
                "--candidates",
                str(candidates_path),
                "--new-table",
                str(new_table_path),
                "--out",
                str(out_path),
            ]
        )
        assert exit_code == 0
        assert out_path.is_file()
        text = out_path.read_text(encoding="utf-8")
        assert CHANGED_RULE_ID in text
        csv_path = out_path.with_name("rule-impact.csv")
        assert csv_path.is_file()
        assert "aaaa1111bbbb2222#1" in csv_path.read_text(encoding="utf-8")

    def test_impact子命令文件缺失返回非零(self, tmp_path: Path):
        from infection_scan.cli import main

        exit_code = main(
            [
                "impact",
                "--candidates",
                str(tmp_path / "缺.jsonl"),
                "--new-table",
                str(tmp_path / "也缺.json"),
            ]
        )
        assert exit_code == 2


# ---------------------------------------------------------------------------
# 示例夹具（reports/rule-impact-example.md 的输入）
# ---------------------------------------------------------------------------


class Test示例夹具:
    """示例报告的输入夹具必须与报告一致（防止样例与代码漂移）。"""

    FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "impact"

    def test_新口径表夹具能装载且差集三类齐全(self):
        spec = json.loads(
            (self.FIXTURE_DIR / "new_table_v3.json").read_text(encoding="utf-8")
        )
        table = rule_table_from_spec(spec)
        assert table.version == "v3"
        diff = diff_rule_tables(RULE_TABLE, table)
        assert len(diff.added) >= 1
        assert len(diff.modified) >= 1
        assert len(diff.removed) >= 1

    def test_历史候选夹具可算出受影响与不变两条(self):
        rows = [
            json.loads(line)
            for line in (self.FIXTURE_DIR / "candidates_sample.jsonl")
            .read_text(encoding="utf-8")
            .splitlines()
            if line.strip()
        ]
        assert len(rows) == 3
        spec = json.loads(
            (self.FIXTURE_DIR / "new_table_v3.json").read_text(encoding="utf-8")
        )
        table = rule_table_from_spec(spec)
        candidates = [
            HistoricalCandidate(
                case_key=row["case_key"],
                period=row["period"],
                rule_version=row["rule_version"],
                verdict=row["verdict"],
                basis_ref=row["basis_ref"],
                rule_ids=tuple(row["rule_ids"]),
            )
            for row in rows
        ]
        report = analyze_impact(
            old_table=RULE_TABLE,
            new_table=table,
            candidates=candidates,
        )
        assert report.total_candidates == 3
        assert len(report.impacted) == 2
        assert report.unaffected_count == 1
        assert report.dry_run is True

    def test_示例报告已落盘且含差集与候选清单(self):
        report_path = (
            Path(__file__).resolve().parents[1] / "reports" / "rule-impact-example.md"
        )
        text = report_path.read_text(encoding="utf-8")
        assert "口径变更影响分析" in text
        assert "规则差集" in text
        assert "受影响候选" in text
        assert "预演" in text
