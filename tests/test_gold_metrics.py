"""金标准评测门槛断言：混淆矩阵 + precision / recall / 拒判率 + 确定性。

**这个测试守什么**：三条写死的门槛（``spec.md``「金标准与证伪门槛」一节）——
precision ≥ 0.90、recall ≥ 0.85、拒判率 ≥ 0.10。门槛不达标 → 本轮不通过，
误判归因写进 ``progress.txt``。

**还守三条纪律**：

* 指标**只**来自 ``tests/gold/cases.jsonl``；压力集不得混进指标（见
  ``tests/test_dataset_isolation.py``）
* **确定性**：同一份金标准连跑两次，指标逐位一致
* 每条结论必带依据条款号、来源视图清单与耗时——没有依据的结论不许存在
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
EVAL_SCRIPT = PROJECT_ROOT / "scripts" / "eval_gold.py"
REPORTS_DIR = PROJECT_ROOT / "reports"

sys.path.insert(0, str(PROJECT_ROOT / "src"))


def _load_eval_module():
    """把 ``scripts/eval_gold.py`` 当模块载入（脚本不是包，不能直接 import）。"""

    spec = importlib.util.spec_from_file_location("eval_gold_under_test", EVAL_SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def evaluation():
    """在金标准上跑一次判定内核（模块级，避免重复计算）。"""

    module = _load_eval_module()
    from infection_scan.gold import load_cases

    return module, module.evaluate(load_cases())


# ---------------------------------------------------------------------------
# 三项门槛
# ---------------------------------------------------------------------------


def test_precision_meets_threshold(evaluation):
    """precision ≥ 0.90：判出去的结论不能十有八九错。"""

    module, result = evaluation
    metrics = result["metrics"]
    assert metrics["precision"] >= module.THRESHOLD_PRECISION, (
        f"precision {metrics['precision']:.4f} < {module.THRESHOLD_PRECISION}；"
        f"误判 {len(result['errors'])} 条，详见 reports/gold-errors.md"
    )


def test_recall_meets_threshold(evaluation):
    """recall ≥ 0.85：该查出来的漏报不能漏掉一大半。"""

    module, result = evaluation
    metrics = result["metrics"]
    assert metrics["recall"] >= module.THRESHOLD_RECALL, (
        f"recall {metrics['recall']:.4f} < {module.THRESHOLD_RECALL}；"
        f"误判 {len(result['errors'])} 条，详见 reports/gold-errors.md"
    )


def test_abstention_rate_meets_threshold(evaluation):
    """拒判率 ≥ 0.10：刻意保留的安全阀——证据不足宁可拒判，不猜。"""

    module, result = evaluation
    metrics = result["metrics"]
    assert metrics["abstention_rate"] >= module.THRESHOLD_ABSTENTION, (
        f"拒判率 {metrics['abstention_rate']:.4f} < {module.THRESHOLD_ABSTENTION}："
        "判定内核在证据不足时仍给出了确定性结论"
    )


def test_evaluation_passes_overall_gate(evaluation):
    """三项门槛同时达标才算通过（脚本退出码亦以此为准）。"""

    module, result = evaluation
    assert result["metrics"]["passed"] is True


# ---------------------------------------------------------------------------
# 混淆矩阵与分组统计
# ---------------------------------------------------------------------------


def test_confusion_matrix_covers_every_case(evaluation):
    """混淆矩阵逐行支撑数之和 = 金标准条数（漏一条就是评测口径有问题）。"""

    _module, result = evaluation
    metrics = result["metrics"]
    total = sum(sum(row.values()) for row in metrics["confusion"].values())
    assert total == metrics["total"]
    assert metrics["total"] >= 90, "金标准规模门槛为 ≥90 例"


def test_confusion_diagonal_equals_correct_count(evaluation):
    """对角线之和 = 判对条数；precision / recall 由它推出，不得各算各的。"""

    _module, result = evaluation
    metrics = result["metrics"]
    diagonal = sum(metrics["confusion"][value][value] for value in metrics["confusion"])
    assert diagonal == metrics["correct"]
    assert metrics["precision"] == pytest.approx(diagonal / metrics["total"])
    assert metrics["recall"] == pytest.approx(diagonal / metrics["total"])


def test_per_value_recall_reported_for_all_four_values(evaluation):
    """四个结论值逐个报 recall 与支持数（缺一个值就等于没交代清楚）。"""

    _module, result = evaluation
    per_value = result["metrics"]["per_value"]
    assert set(per_value) == {"complete", "missing", "conflict", "undetermined"}
    for value, stats in per_value.items():
        assert stats["support"] > 0, f"{value} 无支持数，评测没覆盖到该结论"
        assert 0.0 <= stats["recall"] <= 1.0


def test_per_element_recall_reported_for_all_five_elements(evaluation):
    """五要素逐个报 recall（漏掉一个要素 = 该要素整条路径没被考到）。"""

    _module, result = evaluation
    per_element = result["metrics"]["per_element"]
    assert set(per_element) == {"诊断", "培养", "手术", "抗菌药物", "体温"}
    for element, stats in per_element.items():
        assert stats["support"] > 0, f"{element} 要素无支持数"
        assert stats["hit"] <= stats["support"]


def test_missing_element_hit_rate_reported(evaluation):
    """按缺失要素类别报命中率：说得出「缺哪个要素」，而不只是「不完整」。"""

    _module, result = evaluation
    per_missing = result["metrics"]["per_missing_element"]
    assert per_missing, "没有任何缺失要素类别的命中率统计"
    for name, stats in per_missing.items():
        assert stats["support"] > 0
        assert stats["hit_rate"] >= 0.9, f"缺失要素 {name} 的命中率过低：{stats}"


def test_conflict_detail_covers_annotated_difference(evaluation):
    """冲突差集内容：内核报出的差集必须覆盖人工标注的差集（差集才是可核对的证据）。"""

    _module, result = evaluation
    metrics = result["metrics"]
    assert metrics["conflict_detail_hit_rate"] >= 0.9, (
        f"冲突差集命中率 {metrics['conflict_detail_hit_rate']:.4f} 过低"
    )


# ---------------------------------------------------------------------------
# 确定性
# ---------------------------------------------------------------------------


def test_metrics_are_deterministic(evaluation):
    """同一份金标准连跑两次，指标逐位一致（判定必须可复现）。"""

    module, _result = evaluation
    from infection_scan.gold import load_cases

    first = module.evaluate(load_cases())["metrics"]
    second = module.evaluate(load_cases())["metrics"]
    assert first == second


def test_script_rerun_produces_identical_metrics(evaluation):
    """脚本连跑两次落盘，JSON 里的指标部分逐字节相同（报告不含时间戳与耗时）。"""

    module, _result = evaluation
    outputs = []
    for index in range(2):
        proc = subprocess.run(
            [sys.executable, str(EVAL_SCRIPT), "--json-only"],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, proc.stderr
        payload = proc.stdout.strip().split("\n")
        metrics = json.loads("\n".join(payload[payload.index("{") :]))
        outputs.append(json.dumps(metrics, ensure_ascii=False, sort_keys=True))
    assert outputs[0] == outputs[1]


# ---------------------------------------------------------------------------
# 报告产物
# ---------------------------------------------------------------------------


def test_reports_are_written(evaluation):
    """三份报告落盘：人看的 md、机读的 json、误判清单。"""

    _module, _result = evaluation
    proc = subprocess.run(
        [sys.executable, str(EVAL_SCRIPT)],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    for name in ("gold-matrix.md", "gold-matrix.json", "gold-errors.md"):
        path = REPORTS_DIR / name
        assert path.exists(), f"报告未落盘：{path}"
        assert path.stat().st_size > 0


def test_matrix_json_carries_metrics_and_errors(evaluation):
    """机读报告里指标齐全，误判逐条列出（case_id / 期望 / 实际 / 依据）。"""

    _module, result = evaluation
    subprocess.run(
        [sys.executable, str(EVAL_SCRIPT)],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads((REPORTS_DIR / "gold-matrix.json").read_text(encoding="utf-8"))
    metrics = payload["metrics"]
    for key in ("precision", "recall", "abstention_rate", "confusion", "per_value"):
        assert key in metrics
    assert len(payload["errors"]) == len(result["errors"])
    for error in payload["errors"]:
        for key in ("case_id", "expected_verdict", "actual_verdict", "expected_basis", "actual_basis"):
            assert key in error, f"误判条目缺字段 {key}：{error}"


def test_errors_report_names_every_misjudged_case(evaluation):
    """误判清单逐条点名，不允许「有误判但报告里没写」。"""

    _module, result = evaluation
    text = (REPORTS_DIR / "gold-errors.md").read_text(encoding="utf-8")
    for error in result["errors"]:
        assert error["case_id"] in text, f"误判 {error['case_id']} 没进误判清单"


# ---------------------------------------------------------------------------
# 数据集隔离与结论完整性
# ---------------------------------------------------------------------------


def test_metrics_only_come_from_gold_set(evaluation):
    """指标只来自金标准：压力集不得混进评测。"""

    _module, result = evaluation
    metrics = result["metrics"]
    assert metrics["dataset"] == "tests/gold/cases.jsonl"
    case_ids = [p["case_id"] for p in result["predictions"]]
    assert all(cid.startswith("GOLD-") for cid in case_ids), "评测里出现了非金标准用例"
    assert len(case_ids) == len(set(case_ids))


def test_every_verdict_carries_evidence(evaluation):
    """每条结论必带依据条款号、来源视图清单与耗时（没依据的结论不许进台账）。"""

    _module, result = evaluation
    from infection_scan.checkers.rules import judge
    from infection_scan.gold import load_cases
    from infection_scan.normalize import case_record_from_facts

    rows = load_cases()
    for row in rows:
        record = case_record_from_facts(row["input"])
        verdict = judge(record, row["element"])
        assert verdict.basis_ref.startswith("WS/T 312—2023 "), verdict.basis_ref
        assert "@" in verdict.basis_ref, "依据条款号必须带口径版本"
        assert verdict.source_views, "结论必须说明读了哪几张表"
        assert verdict.duration_ms >= 0.0
        assert verdict.rule_id, "结论必须挂到规则表里的具体规则"


def test_registry_has_five_element_checkers():
    """注册表里五个要素检查器齐备（注册期校验通过才进得来）。"""

    from infection_scan.checkers.registry import ELEMENTS, REGISTRY

    assert set(REGISTRY.elements()) == set(ELEMENTS)
    assert len(REGISTRY) == 5
    for element in ELEMENTS:
        checker = REGISTRY.get(element)
        assert checker.inputs, f"{element} 检查器没声明入参 schema"
        assert checker.source_views, f"{element} 检查器没声明来源视图"
