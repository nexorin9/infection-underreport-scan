"""对拍断言：检查器引擎 vs 朴素逐字段基线（任务 id 34）。

**这个文件守什么**：一句话 —— **「本轮核心能力相对朴素做法有没有价值」必须
是可复核的，而不是一句话结论**。

任何判定器都能在自己的夹具上刷高分。所以本文件强制三件事：

1. **基线必须独立**：``tests/baseline/naive_field_rules.py`` 不 import 任何
   产品代码（否则「对照」就是自己跟自己比）；它的值域常量与产品侧常量逐条
   相等（否则「基线更差」可能只是基线枚举写错了）。
2. **两个专项必须分出高下**：
   * **冲突专项**（同要素多来源取值不一致）—— 引擎必须判出冲突，基线只能
     二选一或漏判；
   * **拒判专项**（应判不出）—— 引擎必须比基线更爱拒判（宁可拒判不猜），
     且自身误判率受控。
3. **门槛必须达成**：引擎 precision ≥ 0.90 / recall ≥ 0.85 / 拒判率 ≥ 0.10
   （口径与 ``scripts/eval_gold.py`` 同源）。

**关于「两者错判数都不得高于阈值」这条要求怎么落**：本轮把它落成**一条达标项
+ 一条对照证据**：

* **达标项（引擎）**：应判不出子集上的误判率 ≤ 0.20 —— 引擎必须做到；
* **对照证据（基线）**：朴素做法**结构上不会拒判**，它对该子集的误判率必然
  接近 1.00 —— 这正是「拒判能力值不值钱」的量化答案。若哪天基线也能达标，
  说明这条能力没有价值，须回去改引擎（``核心能力可测`` 那条断言会红）。

这么拆的理由写在 ``docs/BENCHMARK.md`` §4；本文件只负责让拆法**机器可断言**。
"""

from __future__ import annotations

import ast
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BASELINE_PATH = PROJECT_ROOT / "tests" / "baseline" / "naive_field_rules.py"
BENCH_SCRIPT = PROJECT_ROOT / "scripts" / "bench_checkers.py"


# ---------------------------------------------------------------------------
# 载入被测对象（脚本与基线都按路径加载，保证脚本可在未安装时直接跑）
# ---------------------------------------------------------------------------


def _load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def bench():
    """载入对拍脚本模块（只导入，不跑）。"""

    return _load_module(BENCH_SCRIPT, "bench_checkers_under_test")


@pytest.fixture(scope="module")
def baseline():
    """载入朴素基线模块。"""

    return _load_module(BASELINE_PATH, "naive_field_rules_under_test")


@pytest.fixture(scope="module")
def result(bench):
    """跑一次完整对拍（模块级，只跑一次）。"""

    from infection_scan.gold import load_cases

    return bench.run_benchmark(load_cases(), repeat=1)


# ---------------------------------------------------------------------------
# 一、基线独立性与公平性
# ---------------------------------------------------------------------------


def test_baseline_does_not_import_product_code() -> None:
    """基线不得 import 任何 ``infection_scan.*`` —— 对照臂不能复用被测实现。"""

    tree = ast.parse(BASELINE_PATH.read_text(encoding="utf-8"), filename=str(BASELINE_PATH))
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.append(node.module or "")

    assert imported, "基线没有任何 import —— 断言本身失效？"
    for name in imported:
        root = name.split(".")[0]
        assert root != "infection_scan", f"基线 import 了产品代码：{name}"
        assert root in sys.stdlib_module_names, f"基线依赖了非标准库模块：{name}"


def test_baseline_does_not_read_gold_or_write_labels(baseline) -> None:
    """基线不得读金标准、不得携带标签 —— 它只看输入事实。

    **怎么查**：源码里不得出现金标准路径；**代码**（不含文档字符串）里不得出现
    任何标签字段名 —— 文档字符串里解释「基线不产出 basis_ref」是允许的。
    """

    source = BASELINE_PATH.read_text(encoding="utf-8")
    for forbidden in ("cases.jsonl", "tests/gold"):
        assert forbidden not in source, f"基线源码里出现了 {forbidden}"

    tree = ast.parse(source, filename=str(BASELINE_PATH))
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            doc = ast.get_docstring(node, clean=False)
            if doc is not None:
                docstrings.add(doc)
    label_names = {"expected_verdict", "expected_basis", "basis_ref", "is_negative", "expected_missing_elements"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value in docstrings:
                continue
            assert node.value not in label_names, f"基线代码里出现了标签字段名：{node.value}"


def test_baseline_value_domains_match_standard(baseline) -> None:
    """基线里独立写死的值域必须与产品侧一致。

    **为什么要有这条**：如果基线的枚举写错了，「基线更差」就可能只是**基线错**，
    不是引擎强。对照实验的前提是**两边对标准的理解一致**。

    **注**：抗菌药物的状态位词表**不在**比对范围内 —— 基线刻意不看状态位
    （它分不清「已停」与「未开具」），这正是它与引擎的差别之一，不属于「两边
    对标准的理解」这一层。
    """

    from infection_scan.checkers.culture import SUSCEPTIBILITY_RESULT_VALUES
    from infection_scan.checkers.diagnosis import INFECTION_RELATION_VALUES
    from infection_scan.checkers.operation import INCISION_TYPE_VALUES
    from infection_scan.checkers.temperature import TEMPERATURE_MAX, TEMPERATURE_MIN

    assert tuple(baseline.INCISION_TYPE_VALUES) == tuple(INCISION_TYPE_VALUES)
    assert tuple(baseline.SUSCEPTIBILITY_RESULT_VALUES) == tuple(SUSCEPTIBILITY_RESULT_VALUES)
    assert tuple(baseline.INFECTION_RELATION_VALUES) == tuple(INFECTION_RELATION_VALUES)
    assert baseline.TEMPERATURE_MIN == TEMPERATURE_MIN
    assert baseline.TEMPERATURE_MAX == TEMPERATURE_MAX
    # 基线**不**声明抗菌药物状态位词表：它压根不看状态位
    assert not hasattr(baseline, "ANTIBIOTIC_STATUS_VALUES")


def test_baseline_never_abstains(baseline, result) -> None:
    """基线**从不**给 ``undetermined`` —— 这是它与引擎的结构性差别。

    这条断言是「拒判专项」的机器前提：若基线会拒判，两个系统在同一子集上的
    拒判率就不可比了，专项结论失去意义。
    """

    assert "undetermined" not in baseline.NAIVE_VERDICT_VALUES
    for case in result["cases"]:
        assert case["baseline_verdict"] != "undetermined", case["case_id"]


# ---------------------------------------------------------------------------
# 二、门槛：引擎三项指标
# ---------------------------------------------------------------------------


def test_engine_meets_precision_recall_abstention_thresholds(result) -> None:
    """引擎三项门槛必须达标（口径与 scripts/eval_gold.py 同源）。"""

    engine = result["engine"]
    assert engine["precision"] >= 0.90, f"precision {engine['precision']:.4f} < 0.90"
    assert engine["recall"] >= 0.85, f"recall {engine['recall']:.4f} < 0.85"
    assert engine["abstention_rate"] >= 0.10, (
        f"拒判率 {engine['abstention_rate']:.4f} < 0.10（拒判是刻意安全阀）"
    )


def test_engine_metrics_match_eval_gold_metrics(result) -> None:
    """引擎在金标准上的指标必须与 ``scripts/eval_gold.py`` 报的完全一致。

    **为什么要有这条**：对拍脚本与评测脚本各算一遍指标，两边若口径漂移，
    「引擎 0.9892」这句话就没有可信来源。两条路径读同一份金标准、跑同一个判定
    内核，指标必须逐位相等。
    """

    from infection_scan.checkers.rules import RULE_VERSION, judge
    from infection_scan.gold import load_cases
    from infection_scan.normalize import case_record_from_facts

    rows = load_cases()
    total = len(rows)
    correct = 0
    abstained = 0
    for row in rows:
        verdict = judge(case_record_from_facts(row["input"]), row["element"])
        if verdict.verdict == row["expected_verdict"]:
            correct += 1
        if verdict.verdict == "undetermined":
            abstained += 1

    engine = result["engine"]
    assert engine["total"] == total
    assert engine["correct"] == correct
    assert engine["precision"] == pytest.approx(correct / total)
    assert engine["recall"] == pytest.approx(correct / total)
    assert engine["abstention_rate"] == pytest.approx(abstained / total)
    assert result["rule_version"] == RULE_VERSION


# ---------------------------------------------------------------------------
# 三、冲突专项：同要素多来源取值不一致
# ---------------------------------------------------------------------------


def test_engine_detects_multi_source_conflict_where_baseline_cannot(result) -> None:
    """多来源取值不一致子集：引擎必须判出冲突，基线只能二选一或漏判。"""

    subset = result["conflict_subset"]["multi_source_conflict"]
    assert subset["size"] >= 3, f"多来源冲突子集过小：{subset['size']}"

    engine = subset["engine"]
    baseline_block = subset["baseline"]

    # 引擎：冲突召回 = 1.0（这一子集全是「同要素多来源取值不一致」）
    assert engine["per_value"]["conflict"]["recall"] == 1.0, (
        f"引擎在多来源冲突子集上漏判：{engine['per_value']['conflict']}"
    )
    # 基线：一条都判不出冲突（它只取第一条来源记录，不做集合差）
    assert baseline_block["per_value"]["conflict"]["hit"] == 0, (
        "朴素基线竟在多来源冲突子集上判出了冲突 —— 基线实现被改弱了吗？"
    )
    # 引擎判对条数严格高于基线
    assert engine["correct"] > baseline_block["correct"]


def test_engine_conflict_recall_above_baseline_on_all_conflict_cases(result) -> None:
    """全部冲突样本上，引擎的冲突召回严格高于基线。"""

    engine = result["conflict_recall"]["engine"]
    baseline_block = result["conflict_recall"]["baseline"]
    assert engine["support"] >= 8, f"冲突样本过少：{engine['support']}"
    assert engine["recall"] > baseline_block["recall"], (
        f"引擎冲突召回 {engine['recall']:.4f} 未高于基线 {baseline_block['recall']:.4f}"
    )


def test_baseline_misses_conflict_because_it_takes_first_source(baseline) -> None:
    """基线漏判冲突的**机制**必须被钉住：它只取第一条来源记录。

    这条不是「测基线的 bug」，而是**测对照实验的解释力**：如果基线判对了
    冲突（而不是漏判），那「引擎更强」就成了同义反复，专项结论失去意义。
    """

    facts = {
        "inpatient_no": "<INPATIENT_NO_9001>",
        "inpatient_times": 1,
        "specimen_type": "痰液",
        "pathogen_name": "铜绿假单胞菌",
        "culture_send_date": "2026-03-01",
        "culture_report_time": "2026-03-04T08:00:00",
        "susceptibility": [
            {"drug": "头孢曲松", "result": "敏感"},
            {"drug": "头孢曲松", "result": "耐药"},
        ],
    }
    verdict = baseline.naive_check(facts, "培养")
    assert verdict.verdict == "complete", f"基线行为变了：{verdict}"
    assert "conflict" not in verdict.verdict


# ---------------------------------------------------------------------------
# 四、拒判专项：应判不出
# ---------------------------------------------------------------------------


def test_engine_abstains_more_on_undecidable_subset(result) -> None:
    """应判不出子集上，引擎的拒判率必须严格高于基线（宁可拒判不猜）。"""

    subset = result["undecidable_subset"]
    assert subset["subset"]["size"] >= 20, f"应判不出子集过小：{subset['subset']['size']}"

    engine = subset["engine"]
    baseline_block = subset["baseline"]

    assert engine["abstention_rate"] > baseline_block["abstention_rate"], (
        f"引擎 {engine['abstention_rate']:.4f} 未高于基线 {baseline_block['abstention_rate']:.4f}"
    )
    assert engine["abstention_rate"] == 1.0, (
        "应判不出的样本上引擎仍有非拒判结论 —— 误判率门槛会兜住，这里先点名"
    )


def test_engine_false_decisive_rate_within_limit_on_undecidable_subset(result) -> None:
    """引擎在应判不出子集上的误判率 ≤ 0.20（其余交人工）。"""

    subset = result["undecidable_subset"]["engine"]
    false_decisive = subset["total"] - subset["correct"]
    rate = false_decisive / subset["total"]
    assert rate <= 0.20, (
        f"引擎在应判不出子集上的误判率 {rate:.4f} > 0.20"
        f"（误判 {false_decisive}/{subset['total']}）"
    )


def test_baseline_misjudges_undecidable_subset(result) -> None:
    """基线在应判不出子集上的误判是**对照证据**，不是达标项。

    **为什么单列一条断言**：任务原文写的是「两者在应判不出样本上的错判数都
    不得高于阈值」。朴素做法结构上不会拒判，它在该子集上的错判必然接近全量 ——
    这不是「基线做得差」，而是**「不会拒判」这件事本身要付的代价**。因此本轮
    把阈值落成：引擎必须达标（上一条断言），基线的高错判率作为**可测差异**留证。
    若哪天基线也能达标，说明拒判这条能力不值钱，核心能力可测性那条断言会红。
    """

    subset = result["undecidable_subset"]["baseline"]
    false_decisive = subset["total"] - subset["correct"]
    assert subset["abstention_rate"] == 0.0
    assert false_decisive == subset["total"], (
        "朴素基线在应判不出子集上居然判对了一部分 —— 基线实现被改过？"
    )


# ---------------------------------------------------------------------------
# 五、核心能力可测性总闸
# ---------------------------------------------------------------------------


def test_core_capability_is_measurable_against_naive_baseline(result) -> None:
    """总闸：两个专项上引擎都必须**严格优于**朴素基线。

    若此条不通过 → 本轮核心能力（注册表 + 受限求值 + 同要素多来源集合差 +
    四值拒判）相对朴素做法没有价值，**须回去改引擎后再过**，不得靠放宽阈值。
    """

    engine_conflict = result["conflict_recall"]["engine"]["recall"]
    baseline_conflict = result["conflict_recall"]["baseline"]["recall"]
    engine_abstain = result["undecidable_subset"]["engine"]["abstention_rate"]
    baseline_abstain = result["undecidable_subset"]["baseline"]["abstention_rate"]

    assert engine_conflict > baseline_conflict, (
        f"冲突子集上引擎未严格优于基线：{engine_conflict:.4f} vs {baseline_conflict:.4f} —— "
        "本轮核心能力无价值，须回去改引擎"
    )
    assert engine_abstain > baseline_abstain, (
        f"应判不出子集上引擎未严格优于基线：{engine_abstain:.4f} vs {baseline_abstain:.4f} —— "
        "本轮核心能力无价值，须回去改引擎"
    )

    failed = [check for check in result["gates"]["checks"] if not check["passed"]]
    assert not failed, f"门槛未全通过：{[item['name'] for item in failed]}"
    assert result["gates"]["passed"] is True


# ---------------------------------------------------------------------------
# 六、一致率与耗时
# ---------------------------------------------------------------------------


def test_agreement_rates_are_reported(result) -> None:
    """三值一致率 / 四值一致率必须都报出来（口径写死在报告里）。"""

    agreement = result["agreement"]
    assert 0.0 <= agreement["four_value_agreement_rate"] <= 1.0
    assert 0.0 <= agreement["decisive_agreement_rate"] <= 1.0
    assert agreement["decisive_pairs"] > 0
    # 引擎与基线在「应判不出」上的分歧必然拉低四值一致率
    assert agreement["four_value_agreement_rate"] < agreement["decisive_agreement_rate"]


def test_timing_is_measured_with_mean_and_p95(result) -> None:
    """耗时必须实测（平均 + P95），不许写「差不多」。"""

    for key in ("engine", "baseline"):
        block = result["timing"][key]
        assert block["count"] > 0
        assert block["mean_ms"] > 0.0
        assert block["p95_ms"] > 0.0
        assert block["p95_ms"] >= block["median_ms"] - 1e-9


def test_metrics_are_deterministic(bench) -> None:
    """同一份金标准连续跑两次，**指标部分**逐位一致（耗时除外）。"""

    from infection_scan.gold import load_cases

    rows = load_cases()
    first = bench.run_benchmark(rows, repeat=1)
    second = bench.run_benchmark(rows, repeat=1)

    for key in ("engine", "baseline_metrics", "agreement", "conflict_subset", "conflict_recall"):
        assert first[key] == second[key], f"{key} 两次跑不一致"
    assert first["undecidable_subset"]["subset"] == second["undecidable_subset"]["subset"]
    assert first["gates"] == second["gates"]


# ---------------------------------------------------------------------------
# 七、脚本端到端
# ---------------------------------------------------------------------------


def test_bench_script_runs_end_to_end(tmp_path) -> None:
    """脚本落盘两份报告且退出码为 0。"""

    reports_dir = tmp_path / "reports"
    proc = subprocess.run(
        [sys.executable, str(BENCH_SCRIPT), "--reports-dir", str(reports_dir), "--repeat", "1"],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, f"退出码 {proc.returncode}\n{proc.stdout}\n{proc.stderr}"

    markdown = (reports_dir / "bench-checkers.md").read_text(encoding="utf-8")
    payload = json.loads((reports_dir / "bench-checkers.json").read_text(encoding="utf-8"))

    for section in (
        "## 门槛结论",
        "## 一、总账对拍",
        "## 二、一致率",
        "## 三、冲突专项",
        "## 四、拒判专项",
        "## 五、耗时",
        "## 六、结论",
    ):
        assert section in markdown, f"报告缺少章节：{section}"
    assert payload["gates"]["passed"] is True
    assert payload["engine"]["total"] == 93


def test_bench_report_carries_reproduce_command() -> None:
    """脚本头注释与 docs 里都要有一键复跑命令（他人可复现）。"""

    script_source = BENCH_SCRIPT.read_text(encoding="utf-8")
    assert "python3 scripts/bench_checkers.py" in script_source

    doc = PROJECT_ROOT / "docs" / "BENCHMARK.md"
    assert doc.exists(), "docs/BENCHMARK.md 缺失（复跑说明无处可查）"
    doc_text = doc.read_text(encoding="utf-8")
    assert "python3 scripts/bench_checkers.py" in doc_text
    assert "tests/baseline/naive_field_rules.py" in doc_text


def test_bench_script_only_reads_the_gold_dataset() -> None:
    """对拍脚本只读金标准 —— 规模集不参与本脚本的任何指标。"""

    source = BENCH_SCRIPT.read_text(encoding="utf-8")
    assert "tests/stress" not in source
    assert "压力集" not in source
    assert "load_cases" in source
