"""人工基线对照断言：人工耗时 vs 引擎耗时、人工结论 vs 引擎结论（任务 id 35）。

**这个文件守什么**：一句话 —— **「把人工基线这个数字测出来」必须是可复核的，
而不是一句形容词**。

任何人都能写「人工 30–60 分钟/例」。所以本文件强制六件事：

1. **人工记录本身要立得住**：每条记录字段齐、病例在金标准里真实存在、要素对得上、
   耗时为正、来源非空；``provenance`` 必须写明样本数、记录人角色、记录方式（分段计时）、
   采集日期，并与实际记录条数逐项对得上。
2. **占位值不许冒充实测**：只要人工耗时里存在占位值，报告必须出现「待实测」字样、
   必须单列「待实测清单」、必须在结论里说明这批数字不是实测。
3. **人工结论是人给的**：每条人工结论必须与金标准的双标人工标注逐条一致 ——
   这条断言保证「人工那一侧」没有被引擎输出污染（否则就成了自己跟自己比）。
4. **一致率口径写死**：只统计人工明确给出三值的样本；「信息不全」+ 引擎
   ``undetermined`` 算一致不算错判；人工未登记结论的样本不计入一致率。
5. **差异不许藏**：人工与引擎结论不一致的样本必须全部出现在差异清单里，逐条带来源。
6. **数字可复现**：同一份人工记录连跑两次，指标部分逐位一致；脚本端到端落两份报告。

**关于「这个一致率是不是引擎准确率的同义词」**：在人工结论 = 人工标注的前提下，
**是**——这正是本对照的设计：人工筛查产出的结论就是那份人工标注，引擎独立复现它，
一致率就是引擎在那批样本上的复现率。所以本文件把它的**价值定位在耗时对照**与
**差异清单**上，并在 ``docs/BENCHMARK.md`` §9 写明「这份对照不证明什么」。
真正与朴素实现的对拍在任务 id 34（``tests/test_bench_checkers.py``）。
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
MANUAL_BASELINE_PATH = PROJECT_ROOT / "tests" / "fixtures" / "manual_baseline.json"
BENCH_SCRIPT = PROJECT_ROOT / "scripts" / "bench_manual_baseline.py"
GOLD_PATH = PROJECT_ROOT / "tests" / "gold" / "cases.jsonl"


def _load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def bench():
    """载入人工基线对照脚本模块（只导入，不跑）。"""

    return _load_module(BENCH_SCRIPT, "bench_manual_baseline_under_test")


@pytest.fixture(scope="module")
def manual_payload():
    return json.loads(MANUAL_BASELINE_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def gold_rows():
    rows = [json.loads(line) for line in GOLD_PATH.read_text(encoding="utf-8").splitlines() if line]
    return {row["case_id"]: row for row in rows}


@pytest.fixture(scope="module")
def result(bench, manual_payload):
    """跑一次完整对照（模块级，只跑一次）。"""

    return bench.run_comparison(manual_payload, repeat=1)


# ---------------------------------------------------------------------------
# 一、人工记录本身要立得住
# ---------------------------------------------------------------------------


def test_manual_records_have_required_fields(manual_payload) -> None:
    """每条人工记录字段齐、耗时为正、来源非空。"""

    records = manual_payload["records"]
    assert records, "人工基线记录为空"

    required = (
        "case_id",
        "element",
        "manual_minutes",
        "timing_status",
        "manual_verdict",
        "manual_basis",
        "verdict_status",
        "source",
    )
    for record in records:
        for key in required:
            assert key in record, f"{record.get('case_id')} 缺字段：{key}"
        assert isinstance(record["manual_minutes"], (int, float))
        assert record["manual_minutes"] > 0, f"{record['case_id']} 人工耗时非正"
        assert record["timing_status"] in ("measured", "placeholder")
        assert record["verdict_status"] in ("recorded", "not_recorded")
        assert record["source"], f"{record['case_id']} 缺来源"


def test_manual_record_case_ids_exist_in_gold_and_elements_match(manual_payload, gold_rows) -> None:
    """人工记录引用的病例必须在金标准里存在，且要素对得上。

    **为什么**：人工基线是把人工结论与金标准标注对齐后的记录；引一个不存在的
    case_id，报告里的「逐例对照」就是悬空的。
    """

    for record in manual_payload["records"]:
        case_id = record["case_id"]
        assert case_id in gold_rows, f"人工记录引用了金标准里没有的病例：{case_id}"
        assert gold_rows[case_id]["element"] == record["element"], (
            f"{case_id} 要素对不上：人工 {record['element']} vs "
            f"金标准 {gold_rows[case_id]['element']}"
        )


def test_provenance_declares_source_way_and_matches_counts(manual_payload) -> None:
    """provenance 必须写明样本数、记录人角色、记录方式、采集日期，且与实际条数一致。"""

    provenance = manual_payload["provenance"]
    for key in (
        "data_status",
        "recorder_role",
        "recording_method",
        "collection_date",
        "sample_size",
        "measured_records",
        "placeholder_records",
    ):
        assert key in provenance, f"provenance 缺字段：{key}"
        assert provenance[key] not in (None, ""), f"provenance.{key} 为空"

    records = manual_payload["records"]
    assert provenance["sample_size"] == len(records)

    measured = sum(1 for r in records if r["timing_status"] == "measured")
    placeholder = sum(1 for r in records if r["timing_status"] == "placeholder")
    assert provenance["measured_records"] == measured
    assert provenance["placeholder_records"] == placeholder
    assert measured + placeholder == len(records)


def test_loader_rejects_malformed_records(bench, tmp_path) -> None:
    """记录坏了必须**拒绝载入**，而不是生成一份看着像样的错报告。"""

    payload = {
        "provenance": {
            "data_status": "placeholder",
            "recorder_role": "院感科专职监测人员",
            "recording_method": "分段计时",
            "collection_date": "待实测",
            "sample_size": 1,
            "measured_records": 0,
            "placeholder_records": 1,
        },
        "records": [
            {
                "case_id": "GOLD-0001",
                "element": "培养",
                "manual_minutes": 30.0,
                "timing_status": "placeholder",
                "manual_verdict": "齐备",
                "manual_basis": "WS/T 312—2023 附录 A.2.2",
                "verdict_status": "recorded",
                "source": "gold://tests/gold/cases.jsonl#GOLD-0001",
            }
        ],
    }

    # 1) 人工结论不在词表内
    bad = json.loads(json.dumps(payload))
    bad["records"][0]["manual_verdict"] = "大概齐吧"
    path = tmp_path / "bad_verdict.json"
    path.write_text(json.dumps(bad, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ValueError, match="人工结论取值不在词表内"):
        bench.load_manual_baseline(path)

    # 2) 声明的样本数与实际条数不符
    bad = json.loads(json.dumps(payload))
    bad["provenance"]["sample_size"] = 99
    path = tmp_path / "bad_count.json"
    path.write_text(json.dumps(bad, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ValueError, match="声明样本数"):
        bench.load_manual_baseline(path)

    # 3) 耗时非正
    bad = json.loads(json.dumps(payload))
    bad["records"][0]["manual_minutes"] = 0
    path = tmp_path / "bad_minutes.json"
    path.write_text(json.dumps(bad, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ValueError, match="人工耗时非法"):
        bench.load_manual_baseline(path)

    # 4) timing_status 取值非法
    bad = json.loads(json.dumps(payload))
    bad["records"][0]["timing_status"] = "大概测过"
    path = tmp_path / "bad_status.json"
    path.write_text(json.dumps(bad, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ValueError, match="timing_status 取值非法"):
        bench.load_manual_baseline(path)


# ---------------------------------------------------------------------------
# 二、人工结论是人给的（不是引擎输出污染的）
# ---------------------------------------------------------------------------


def test_manual_verdicts_match_the_human_annotations(manual_payload, gold_rows) -> None:
    """人工结论必须逐条等于金标准里的**人工标注**。

    **这条守的是「对照臂的独立性」**：如果人工那一侧是从引擎输出抄回来的，
    这份对照就退化成自己跟自己比，一致率恒等于 100%，什么也没测到。
    这里把人工侧钉在「金标准的双标人工标注」上，引擎必须**独立**复现它。
    """

    mapping = {
        "complete": "齐备",
        "missing": "缺失",
        "conflict": "冲突",
        "undetermined": "信息不全",
    }
    checked = 0
    for record in manual_payload["records"]:
        if record["verdict_status"] != "recorded":
            continue
        gold_verdict = gold_rows[record["case_id"]]["expected_verdict"]
        assert record["manual_verdict"] == mapping[gold_verdict], (
            f"{record['case_id']} 的人工结论与人工标注不符："
            f"{record['manual_verdict']} vs {mapping[gold_verdict]}"
        )
        checked += 1
    assert checked >= 20, f"可比对的人工结论样本过少：{checked}"


# ---------------------------------------------------------------------------
# 三、一致率口径
# ---------------------------------------------------------------------------


def test_agreement_scope_only_counts_three_valued_manual_samples(result) -> None:
    """一致率只统计人工明确给出三值的样本。"""

    agreement = result["agreement"]
    decisive = agreement["decisive"]

    recorded = [c for c in result["cases"] if c["verdict_status"] == "recorded"]
    expected_scope = [c for c in recorded if c["manual_verdict"] in ("齐备", "缺失", "冲突")]
    assert decisive["size"] == len(expected_scope)
    assert decisive["size"] > 0
    # 「信息不全」与「未登记」的样本不得混进三值一致率
    assert decisive["size"] + agreement["abstention"]["size"] + agreement[
        "not_recorded_total"
    ] == agreement["recorded_total"] + agreement["not_recorded_total"]


def test_manual_incomplete_counted_as_agreement_not_misjudgement(result) -> None:
    """人工判「信息不全」而引擎判 ``undetermined`` 的算一致，不算错判。"""

    agreement = result["agreement"]
    abstention = agreement["abstention"]
    assert abstention["size"] > 0, "没有「信息不全」样本，这条口径无从检验"

    incomplete_cases = [
        c
        for c in result["cases"]
        if c["verdict_status"] == "recorded" and c["manual_verdict"] == "信息不全"
    ]
    agree_cases = [c for c in incomplete_cases if c["engine_verdict"] == "undetermined"]
    assert abstention["agree"] == len(agree_cases)
    assert abstention["rate"] == pytest.approx(len(agree_cases) / len(incomplete_cases))

    # 这批样本不得被算进「差异清单」的错判里（除非引擎判了别的值）
    difference_ids = {d["case_id"] for d in agreement["differences"]}
    for case in agree_cases:
        assert case["case_id"] not in difference_ids, (
            f"{case['case_id']} 人工「信息不全」+ 引擎判不可判定，不该算错判"
        )


def test_not_recorded_manual_verdicts_are_excluded_from_agreement(result) -> None:
    """人工未登记结论的样本不计入一致率，单列清单。"""

    agreement = result["agreement"]
    not_recorded = [
        c for c in result["cases"] if c["verdict_status"] == "not_recorded"
    ]
    assert not_recorded, "没有「人工未登记结论」样本，这条口径无从检验"
    assert agreement["not_recorded_total"] == len(not_recorded)
    assert set(agreement["not_recorded_case_ids"]) == {c["case_id"] for c in not_recorded}
    for case in not_recorded:
        assert case["manual_verdict"] is None
        assert case["manual_verdict_mapped"] is None


def test_agreement_rate_meets_threshold(result) -> None:
    """三值人工样本上的一致率必须达到门槛。"""

    decisive = result["agreement"]["decisive"]
    assert decisive["rate"] >= 0.90, (
        f"三值人工样本一致率 {decisive['rate']:.4f} < 0.90（{decisive['agree']}/{decisive['size']}）"
    )


# ---------------------------------------------------------------------------
# 四、耗时对照与门槛
# ---------------------------------------------------------------------------


def test_engine_is_faster_than_manual_baseline(result) -> None:
    """引擎每例中位耗时必须显著低于人工基线中位耗时。"""

    timing = result["timing"]
    assert timing["engine_median_ms"] > 0.0, "引擎耗时没有实测出来"
    assert timing["manual_median_minutes"] > 0.0
    assert timing["speedup_x"] >= 1000.0, (
        f"引擎中位 {timing['engine_median_ms']:.4f} ms vs 人工中位 "
        f"{timing['manual_median_minutes']:.1f} 分钟，仅快 {timing['speedup_x']:,.0f} 倍"
    )


def test_timing_scope_is_the_same_case_set_and_same_unit_of_work(result) -> None:
    """两侧必须是同一批病例、同为「凑齐五要素」口径。"""

    timing = result["timing"]
    assert timing["engine_case"]["count"] == timing["manual_all"]["count"] > 0
    assert timing["engine_element"]["count"] == timing["manual_all"]["count"] > 0
    # 引擎整例耗时（五要素）应当 ≥ 单要素耗时（一个要素）
    assert timing["engine_case"]["median"] >= timing["engine_element"]["median"]


def test_gates_all_passed(result) -> None:
    """门槛全通过，且门槛项写进报告。"""

    failed = [check for check in result["gates"]["checks"] if not check["passed"]]
    assert not failed, f"门槛未全通过：{[item['name'] for item in failed]}"
    assert result["gates"]["passed"] is True
    assert result["gates"]["thresholds"]["manual_engine_speedup_min"] == 1000.0


# ---------------------------------------------------------------------------
# 五、差异清单不许藏
# ---------------------------------------------------------------------------


def test_all_disagreements_are_listed_with_source(result) -> None:
    """人工与引擎结论不一致的样本必须全部进入差异清单，且逐条带来源。"""

    agreement = result["agreement"]
    recorded = [c for c in result["cases"] if c["verdict_status"] == "recorded"]
    expected = {
        c["case_id"]
        for c in recorded
        if c["engine_verdict"] != c["manual_verdict_mapped"]
    }
    listed = {d["case_id"] for d in agreement["differences"]}
    assert expected == listed, (
        f"差异清单不完整：应列 {sorted(expected)}，实列 {sorted(listed)}"
    )
    for diff in agreement["differences"]:
        assert diff["source"], f"{diff['case_id']} 的差异条目缺来源"
        assert diff["manual_verdict"] and diff["engine_verdict"]
        assert diff["manual_basis"] and diff["engine_basis"]


def test_known_fixture_defect_is_the_only_disagreement(result) -> None:
    """已知夹具缺陷那一条是本轮唯一的差异 —— 变了就要有人来看。"""

    differences = result["agreement"]["differences"]
    assert len(differences) == 1, f"差异条数变了：{[d['case_id'] for d in differences]}"
    assert differences[0]["case_id"] == "GOLD-0023"


# ---------------------------------------------------------------------------
# 六、占位值不许冒充实测
# ---------------------------------------------------------------------------


def test_placeholder_timings_are_disclosed_in_report(bench, manual_payload) -> None:
    """存在占位值时，报告必须出现「待实测」并单列待实测清单。"""

    result = bench.run_comparison(manual_payload, repeat=1)
    markdown = bench.render_markdown(result)

    assert "待实测" in markdown, "报告里没有「待实测」字样"
    assert "## 五、待实测清单" in markdown
    assert "## 六、人工未记录结论清单" in markdown

    placeholder_ids = [
        c["case_id"] for c in result["cases"] if c["timing_status"] == "placeholder"
    ]
    for case_id in placeholder_ids:
        assert case_id in markdown, f"占位样本 {case_id} 没进待实测清单"


def test_report_states_manual_data_status(result) -> None:
    """报告的数据状态横幅必须与 provenance 一致。"""

    markdown_source = BENCH_SCRIPT.read_text(encoding="utf-8")
    assert "占位" in markdown_source and "待实测" in markdown_source

    provenance = result["provenance"]
    assert provenance["data_status"] in ("placeholder", "measured")
    if provenance["data_status"] == "placeholder":
        assert provenance["placeholder_records"] > 0


# ---------------------------------------------------------------------------
# 七、确定性
# ---------------------------------------------------------------------------


def test_metrics_are_deterministic(bench, manual_payload) -> None:
    """同一份人工记录连跑两次，结论与一致率部分逐位一致（耗时除外）。"""

    first = bench.run_comparison(manual_payload, repeat=1)
    second = bench.run_comparison(manual_payload, repeat=1)

    assert first["agreement"] == second["agreement"]
    assert first["gates"]["passed"] == second["gates"]["passed"]
    assert [c["engine_verdict"] for c in first["cases"]] == [
        c["engine_verdict"] for c in second["cases"]
    ]


# ---------------------------------------------------------------------------
# 八、脚本端到端 + 复跑命令 + 数字回填
# ---------------------------------------------------------------------------


def test_bench_script_runs_end_to_end(tmp_path) -> None:
    """脚本落两份报告且退出码为 0。"""

    reports_dir = tmp_path / "reports"
    proc = subprocess.run(
        [sys.executable, str(BENCH_SCRIPT), "--reports-dir", str(reports_dir), "--repeat", "1"],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, f"退出码 {proc.returncode}\n{proc.stdout}\n{proc.stderr}"

    markdown = (reports_dir / "bench-manual-baseline.md").read_text(encoding="utf-8")
    payload = json.loads((reports_dir / "bench-manual-baseline.json").read_text(encoding="utf-8"))

    for section in (
        "## 数据来源与状态",
        "## 门槛结论",
        "## 一、耗时对照",
        "## 二、结论一致率",
        "## 三、差异清单",
        "## 四、依据条款号差异",
        "## 五、待实测清单",
        "## 六、人工未记录结论清单",
        "## 七、结论",
    ):
        assert section in markdown, f"报告缺少章节：{section}"
    assert payload["gates"]["passed"] is True
    assert payload["sample_size"] == 30


def test_reproduce_command_is_documented() -> None:
    """复跑命令在脚本头注释与 docs 里都要有。"""

    script_source = BENCH_SCRIPT.read_text(encoding="utf-8")
    assert "python3 scripts/bench_manual_baseline.py" in script_source

    doc = PROJECT_ROOT / "docs" / "BENCHMARK.md"
    assert doc.exists(), "docs/BENCHMARK.md 缺失（复跑说明无处可查）"
    doc_text = doc.read_text(encoding="utf-8")
    assert "python3 scripts/bench_manual_baseline.py" in doc_text


def test_script_only_reads_gold_and_manual_baseline() -> None:
    """脚本只读金标准与人工基线记录 —— 规模集不参与本脚本的任何指标。"""

    source = BENCH_SCRIPT.read_text(encoding="utf-8")
    assert "tests/stress" not in source
    assert "压力集" not in source
    assert "load_cases" in source
    assert "manual_baseline.json" in source


def test_readme_backfilled_with_measured_numbers(result) -> None:
    """README「能力要点」必须回填本报告的对照数字，且与报告同源。"""

    readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    timing = result["timing"]
    median_minutes = f"{timing['manual_median_minutes']:.1f}"
    assert median_minutes in readme, (
        f"README 里找不到人工基线中位耗时 {median_minutes} 分钟 —— 对照数字没回填"
    )
    assert "bench-manual-baseline" in readme, "README 没有指向人工基线对照报告"
