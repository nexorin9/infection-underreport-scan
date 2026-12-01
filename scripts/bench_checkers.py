#!/usr/bin/env python3
"""检查器引擎 vs 朴素逐字段基线 —— 同输入、同标签的可复现对拍。

**这个脚本干什么**：在**同一份金标准**（``tests/gold/cases.jsonl``）上分别跑

* **引擎**（``checkers/registry.py`` 注册表 + ``checkers/sandbox.py`` 受限求值 +
  ``checkers/conflict.py`` 同要素多来源集合差 + 四值结论与拒判），以及
* **基线**（``tests/baseline/naive_field_rules.py``：直白 if/else 逐字段判，
  不做多来源比对、不会拒判）

两边吃**同一份输入事实**、对**同一份人工标注**，逐条比对：

* 三值一致率（决定性结论：齐备 / 缺失 / 冲突）与四值一致率
* precision / recall / 拒判率（口径与 ``scripts/eval_gold.py`` 完全一致）
* 平均与 P95 单例耗时
* **冲突子集**（人工标注为「同要素多来源取值不一致」）：引擎必须判出冲突，
  基线只能二选一或漏判 —— 这是本轮核心能力的可测差异
* **应判不出子集**：引擎必须比基线更爱拒判（宁可拒判不猜）

**一键复跑**（本报告的生成命令，逐字复制即可）::

    cd infection-underreport-scan && python3 scripts/bench_checkers.py

其它开关::

    python3 scripts/bench_checkers.py --json-only        # 只打印指标，不落盘
    python3 scripts/bench_checkers.py --repeat 5         # 每例重复 5 次取中位耗时
    python3 scripts/bench_checkers.py --reports-dir /tmp # 换报告落盘目录

**产物**：

* ``reports/bench-checkers.md`` —— 人看的报告（对拍表 + 两个专项 + 结论）
* ``reports/bench-checkers.json`` —— 机读的同一份数据（CI 与看板读它）

**四条纪律**：

1. **只读金标准**：本脚本只读 ``tests/gold/cases.jsonl``；规模集只做鲁棒性与
   性能，**不参与本脚本的任何指标**。
2. **基线独立**：基线实现放在 ``tests/baseline/``，**不 import 任何
   ``infection_scan.*``** —— 对照臂不得复用被测实现（由
   ``tests/test_bench_checkers.py`` 机器断言）。
3. **指标确定性**：同一份金标准连续跑两次，**指标部分逐位一致**；耗时随机器
   波动，故单列在 ``timing`` 段，不混进指标。
4. **不为好看改口径**：基线在某个子集上赢引擎，就照实写进报告 —— 那说明本轮
   核心能力在那条路径上没有价值，得回去改引擎，而不是把基线写弱。
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import statistics
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC = PROJECT_ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from infection_scan.checkers.registry import ELEMENTS, VERDICT_VALUES  # noqa: E402
from infection_scan.checkers.rules import RULE_VERSION, judge  # noqa: E402
from infection_scan.gold import load_cases  # noqa: E402
from infection_scan.normalize import case_record_from_facts  # noqa: E402

#: 报告默认落盘目录（项目子目录下，随项目一起发布）
REPORTS_DIR = PROJECT_ROOT / "reports"

#: 朴素基线的实现位置（只读引用；不得在此目录写产品代码）
BASELINE_PATH = PROJECT_ROOT / "tests" / "baseline" / "naive_field_rules.py"

#: 三项门槛（与 ``scripts/eval_gold.py``、spec.md「金标准与证伪门槛」同源）
THRESHOLD_PRECISION = 0.90
THRESHOLD_RECALL = 0.85
THRESHOLD_ABSTENTION = 0.10

#: 「应判不出」子集上，允许引擎给出的**误判率**上限（其余交人工）
#:
#: 引擎在本子集上仍应拒判绝大多数：一条不可判读的记录被判成「齐备」会被直接
#: 推进上报，这是最危险的错法。基线结构性从不停在这条线上（它不会拒判），
#: 它的同一数字是**对照证据**而不是达标项 —— 见 ``docs/BENCHMARK.md`` §4。
UNDECIDABLE_FALSE_DECISIVE_LIMIT = 0.20

#: 决定性结论（排除拒判）：三值一致率在这三个值上统计
DECISIVE_VALUES: tuple[str, ...] = ("complete", "missing", "conflict")

#: 「同要素多来源取值不一致」的负样本分类码（冲突专项子集）
MULTI_SOURCE_CONFLICT_CATEGORY = "NEG-SOURCE-CONFLICT"


# ---------------------------------------------------------------------------
# 基线加载（按路径加载，保证「对照臂」不与产品包耦合）
# ---------------------------------------------------------------------------


def load_baseline() -> Any:
    """按文件路径加载朴素基线模块。

    **为什么按路径加载而不是 import**：基线必须与产品代码**物理隔离**，
    任何 ``import infection_scan.*`` 都会让「对照」退化成「自己跟自己比」。
    按路径加载还能让本脚本在未安装（``pip install -e .``）时直接跑。
    """

    if not BASELINE_PATH.exists():
        raise FileNotFoundError(f"朴素基线实现缺失：{BASELINE_PATH}")
    spec = importlib.util.spec_from_file_location("naive_field_rules", BASELINE_PATH)
    if spec is None or spec.loader is None:  # pragma: no cover - 防御性分支
        raise ImportError(f"无法加载朴素基线：{BASELINE_PATH}")
    module = importlib.util.module_from_spec(spec)
    # dataclass 装饰器会回查 sys.modules[cls.__module__]，必须先登记再执行
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def _ratio(numerator: int, denominator: int) -> float:
    if denominator == 0:
        return 0.0
    return numerator / denominator


def _percentile(values: Sequence[float], quantile: float) -> float:
    """最近秩法求分位数（样本量小时比线性插值更稳，也更好解释）。"""

    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(1, min(len(ordered), math.ceil(quantile * len(ordered))))
    return ordered[rank - 1]


def _median_latency(samples: Sequence[float]) -> float:
    """多次重复取中位耗时（中位数比均值更抗抖动）。"""

    if not samples:
        return 0.0
    return statistics.median(samples)


# ---------------------------------------------------------------------------
# 单系统指标
# ---------------------------------------------------------------------------


def _system_metrics(
    predictions: Sequence[Mapping[str, Any]],
    *,
    expected_key: str = "expected_verdict",
    actual_key: str = "actual_verdict",
) -> dict[str, Any]:
    """算一套系统的 precision / recall / 拒判率与逐值 recall。

    口径与 ``scripts/eval_gold.py`` 完全一致（precision = 判对 / 总数；
    recall = 判对 / 总数；拒判率 = 判 ``undetermined`` 的占比），
    另补两个**基线用得上**的口径：

    * ``false_complete_count`` —— 把「其实不齐备 / 不可判读」的记录判成「齐备」
      的条数（最危险的错法：会被直接推进上报）；
    * ``decisive_*`` —— 只在给出决定性结论的样本上统计（拒判不算对也不算错）。
    """

    total = len(predictions)
    correct = sum(1 for p in predictions if p[expected_key] == p[actual_key])
    abstained = sum(1 for p in predictions if p[actual_key] == "undetermined")
    decisive = [p for p in predictions if p[actual_key] != "undetermined"]
    decisive_correct = sum(1 for p in decisive if p[expected_key] == p[actual_key])
    expected_decisive = [p for p in predictions if p[expected_key] != "undetermined"]
    expected_decisive_hit = sum(
        1 for p in expected_decisive if p[expected_key] == p[actual_key]
    )
    false_complete = sum(
        1 for p in predictions if p[actual_key] == "complete" and p[expected_key] != "complete"
    )

    per_value: dict[str, dict[str, Any]] = {}
    for value in VERDICT_VALUES:
        support = [p for p in predictions if p[expected_key] == value]
        hit = sum(1 for p in support if p[actual_key] == value)
        per_value[value] = {
            "support": len(support),
            "hit": hit,
            "recall": _ratio(hit, len(support)),
        }

    actual_distribution: dict[str, int] = {value: 0 for value in VERDICT_VALUES}
    for prediction in predictions:
        value = prediction[actual_key]
        actual_distribution[value] = actual_distribution.get(value, 0) + 1

    return {
        "total": total,
        "correct": correct,
        "precision": _ratio(correct, total),
        "recall": _ratio(correct, total),
        "abstention_rate": _ratio(abstained, total),
        "decisive_total": len(decisive),
        "decisive_precision": _ratio(decisive_correct, len(decisive)),
        "expected_decisive_total": len(expected_decisive),
        "decisive_recall": _ratio(expected_decisive_hit, len(expected_decisive)),
        "false_complete_count": false_complete,
        "actual_distribution": actual_distribution,
        "per_value": per_value,
    }


def _conflict_recall(
    predictions: Sequence[Mapping[str, Any]],
    *,
    actual_key: str = "actual_verdict",
) -> dict[str, Any]:
    """冲突召回：在「人工标注为冲突」的样本上，有多少条被判成 ``conflict``。"""

    support = [p for p in predictions if p["expected_verdict"] == "conflict"]
    hit = sum(1 for p in support if p[actual_key] == "conflict")
    missed = [
        {
            "case_id": p["case_id"],
            "element": p["element"],
            "actual_verdict": p[actual_key],
            "negative_category": p.get("negative_category", ""),
        }
        for p in support
        if p[actual_key] != "conflict"
    ]
    return {
        "support": len(support),
        "hit": hit,
        "recall": _ratio(hit, len(support)),
        "missed": missed,
    }


# ---------------------------------------------------------------------------
# 跑对拍
# ---------------------------------------------------------------------------


def _time_calls(
    call: Callable[[], Any],
    *,
    repeat: int,
) -> tuple[Any, float]:
    """跑一次判定并返回 (结果, 中位单例耗时毫秒)。"""

    samples: list[float] = []
    result: Any = None
    for _ in range(max(1, repeat)):
        started = time.perf_counter()
        result = call()
        samples.append((time.perf_counter() - started) * 1000.0)
    return result, _median_latency(samples)


def run_benchmark(
    rows: Iterable[Mapping[str, Any]],
    *,
    repeat: int = 3,
) -> dict[str, Any]:
    """在金标准上跑引擎与基线，返回完整对拍结果。"""

    baseline = load_baseline()
    naive_check = baseline.naive_check

    engine_predictions: list[dict[str, Any]] = []
    baseline_predictions: list[dict[str, Any]] = []
    engine_latencies: list[float] = []
    baseline_latencies: list[float] = []

    for row in rows:
        facts = row["input"]
        element = row["element"]

        engine_verdict, engine_ms = _time_calls(
            lambda: judge(case_record_from_facts(facts), element),
            repeat=repeat,
        )
        naive_verdict, naive_ms = _time_calls(
            lambda: naive_check(facts, element),
            repeat=repeat,
        )

        engine_latencies.append(engine_ms)
        baseline_latencies.append(naive_ms)

        engine_predictions.append(
            {
                "case_id": row["case_id"],
                "element": element,
                "expected_verdict": row["expected_verdict"],
                "actual_verdict": engine_verdict.verdict,
                "expected_basis": row["expected_basis"],
                "actual_basis": engine_verdict.basis_ref,
                "negative_category": row.get("negative_category", ""),
                "engine_detail": engine_verdict.detail,
                "naive_detail": naive_verdict.detail,
                "baseline_verdict": naive_verdict.verdict,
            }
        )
        baseline_predictions.append(
            {
                "case_id": row["case_id"],
                "element": element,
                "expected_verdict": row["expected_verdict"],
                "actual_verdict": naive_verdict.verdict,
                "expected_basis": row["expected_basis"],
                "actual_basis": "（基线不查依据条款号）",
                "negative_category": row.get("negative_category", ""),
                "engine_detail": "",
                "naive_detail": naive_verdict.detail,
            }
        )

    agreement = _agreement(engine_predictions, baseline_predictions)

    engine_metrics = _system_metrics(engine_predictions)
    baseline_metrics = _system_metrics(baseline_predictions)

    conflict_subset = {
        "all_conflict": _subset_metrics(
            engine_predictions, baseline_predictions, lambda p: p["expected_verdict"] == "conflict"
        ),
        "multi_source_conflict": _subset_metrics(
            engine_predictions,
            baseline_predictions,
            lambda p: p.get("negative_category") == MULTI_SOURCE_CONFLICT_CATEGORY,
        ),
    }
    undecidable_subset = _subset_metrics(
        engine_predictions,
        baseline_predictions,
        lambda p: p["expected_verdict"] == "undetermined",
    )

    engine_conflict = _conflict_recall(engine_predictions)
    baseline_conflict = _conflict_recall(baseline_predictions)

    engine_undecidable = _system_metrics(
        [p for p in engine_predictions if p["expected_verdict"] == "undetermined"]
    )
    baseline_undecidable = _system_metrics(
        [p for p in baseline_predictions if p["expected_verdict"] == "undetermined"]
    )

    gates = _evaluate_gates(
        engine_metrics=engine_metrics,
        baseline_metrics=baseline_metrics,
        engine_conflict=engine_conflict,
        baseline_conflict=baseline_conflict,
        engine_undecidable=engine_undecidable,
        baseline_undecidable=baseline_undecidable,
        conflict_subset=conflict_subset,
    )

    return {
        "rule_version": RULE_VERSION,
        "dataset": "tests/gold/cases.jsonl",
        "baseline": {
            "implementation": "tests/baseline/naive_field_rules.py",
            "verdict_values": list(baseline.NAIVE_VERDICT_VALUES),
            "can_abstain": False,
        },
        "engine": engine_metrics,
        "baseline_metrics": baseline_metrics,
        "agreement": agreement,
        "conflict_subset": conflict_subset,
        "undecidable_subset": {
            "subset": undecidable_subset,
            "engine": engine_undecidable,
            "baseline": baseline_undecidable,
        },
        "conflict_recall": {
            "engine": engine_conflict,
            "baseline": baseline_conflict,
        },
        "timing": {
            "repeat": repeat,
            "engine": _timing_block(engine_latencies),
            "baseline": _timing_block(baseline_latencies),
        },
        "gates": gates,
        "cases": engine_predictions,
    }


def _subset_metrics(
    engine_predictions: Sequence[Mapping[str, Any]],
    baseline_predictions: Sequence[Mapping[str, Any]],
    predicate: Callable[[Mapping[str, Any]], bool],
) -> dict[str, Any]:
    """在某个子集上分别算两套系统的指标。"""

    engine_subset = [p for p in engine_predictions if predicate(p)]
    baseline_subset = [p for p in baseline_predictions if predicate(p)]
    return {
        "size": len(engine_subset),
        "engine": _system_metrics(engine_subset),
        "baseline": _system_metrics(baseline_subset),
    }


def _agreement(
    engine_predictions: Sequence[Mapping[str, Any]],
    baseline_predictions: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """引擎与基线的结论一致情况。"""

    total = len(engine_predictions)
    same_four = sum(
        1 for e, b in zip(engine_predictions, baseline_predictions) if e["actual_verdict"] == b["actual_verdict"]
    )
    decisive_pairs = [
        (e, b)
        for e, b in zip(engine_predictions, baseline_predictions)
        if e["actual_verdict"] != "undetermined" and b["actual_verdict"] != "undetermined"
    ]
    same_decisive = sum(1 for e, b in decisive_pairs if e["actual_verdict"] == b["actual_verdict"])

    matrix: dict[str, Counter[str]] = {}
    for engine_row, baseline_row in zip(engine_predictions, baseline_predictions):
        engine_value = engine_row["actual_verdict"]
        baseline_value = baseline_row["actual_verdict"]
        matrix.setdefault(engine_value, Counter())[baseline_value] += 1

    return {
        "total": total,
        "four_value_agreement_rate": _ratio(same_four, total),
        "decisive_pairs": len(decisive_pairs),
        "decisive_agreement_rate": _ratio(same_decisive, len(decisive_pairs)),
        "matrix": {
            engine_value: dict(counter) for engine_value, counter in sorted(matrix.items())
        },
    }


def _timing_block(latencies: Sequence[float]) -> dict[str, Any]:
    """单例耗时统计（平均 / 中位 / P95 / 最大，单位毫秒）。"""

    if not latencies:
        return {"count": 0, "mean_ms": 0.0, "median_ms": 0.0, "p95_ms": 0.0, "max_ms": 0.0}
    return {
        "count": len(latencies),
        "mean_ms": statistics.fmean(latencies),
        "median_ms": statistics.median(latencies),
        "p95_ms": _percentile(latencies, 0.95),
        "max_ms": max(latencies),
    }


def _evaluate_gates(
    *,
    engine_metrics: Mapping[str, Any],
    baseline_metrics: Mapping[str, Any],
    engine_conflict: Mapping[str, Any],
    baseline_conflict: Mapping[str, Any],
    engine_undecidable: Mapping[str, Any],
    baseline_undecidable: Mapping[str, Any],
    conflict_subset: Mapping[str, Any],
) -> dict[str, Any]:
    """门槛判定。

    **两条线**：

    1. **引擎自身达标**（spec.md 写死的三项门槛）：precision ≥ 0.90、
       recall ≥ 0.85、拒判率 ≥ 0.10。
    2. **核心能力可测**（本任务的关键断言）：在**冲突子集**与**应判不出子集**
       上，引擎必须**严格优于**朴素基线。若基线并不更差，说明本轮核心能力
       （注册表 + 沙箱 + 冲突检测 + 拒判）在这条路径上没有价值 —— 此时**不是**
       放宽阈值了事，而是要回去改引擎。
    """

    checks: list[dict[str, Any]] = []

    def _check(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "passed": bool(ok), "detail": detail})

    _check(
        "引擎 precision ≥ 0.90",
        engine_metrics["precision"] >= THRESHOLD_PRECISION,
        f"实测 {engine_metrics['precision']:.4f}",
    )
    _check(
        "引擎 recall ≥ 0.85",
        engine_metrics["recall"] >= THRESHOLD_RECALL,
        f"实测 {engine_metrics['recall']:.4f}",
    )
    _check(
        "引擎拒判率 ≥ 0.10",
        engine_metrics["abstention_rate"] >= THRESHOLD_ABSTENTION,
        f"实测 {engine_metrics['abstention_rate']:.4f}",
    )

    # —— 冲突专项：引擎的冲突召回必须高于基线 ——
    multi_source = conflict_subset["multi_source_conflict"]
    _check(
        "冲突专项（多来源取值不一致）：引擎冲突召回严格高于基线",
        engine_conflict["recall"] > baseline_conflict["recall"]
        and multi_source["engine"]["correct"] > multi_source["baseline"]["correct"],
        (
            f"引擎冲突召回 {engine_conflict['recall']:.4f}（{engine_conflict['hit']}/"
            f"{engine_conflict['support']}）vs 基线 {baseline_conflict['recall']:.4f}"
            f"（{baseline_conflict['hit']}/{baseline_conflict['support']}）；"
            f"多来源子集判对 引擎 {multi_source['engine']['correct']}/"
            f"{multi_source['size']} vs 基线 {multi_source['baseline']['correct']}/"
            f"{multi_source['size']}"
        ),
    )

    # —— 拒判专项：引擎必须比基线更爱拒判，且自身误判率受控 ——
    engine_false_decisive = engine_undecidable["total"] - engine_undecidable["correct"]
    baseline_false_decisive = baseline_undecidable["total"] - baseline_undecidable["correct"]
    engine_false_rate = _ratio(engine_false_decisive, engine_undecidable["total"])
    _check(
        "拒判专项（应判不出）：引擎拒判率严格高于基线",
        engine_undecidable["abstention_rate"] > baseline_undecidable["abstention_rate"],
        (
            f"引擎 {engine_undecidable['abstention_rate']:.4f} vs 基线 "
            f"{baseline_undecidable['abstention_rate']:.4f}"
        ),
    )
    _check(
        "拒判专项（应判不出）：引擎误判率 ≤ 0.20",
        engine_false_rate <= UNDECIDABLE_FALSE_DECISIVE_LIMIT,
        (
            f"引擎误判 {engine_false_decisive}/{engine_undecidable['total']} = "
            f"{engine_false_rate:.4f}；基线误判 {baseline_false_decisive}/"
            f"{baseline_undecidable['total']} = "
            f"{_ratio(baseline_false_decisive, baseline_undecidable['total']):.4f}"
            "（基线不会拒判，这是对照证据而非达标项）"
        ),
    )

    # —— 核心能力可测性总闸 ——
    core_capability_valuable = (
        engine_conflict["recall"] > baseline_conflict["recall"]
        and engine_undecidable["abstention_rate"] > baseline_undecidable["abstention_rate"]
    )
    _check(
        "核心能力可测：冲突子集与应判不出子集上引擎均严格优于基线",
        core_capability_valuable,
        (
            "若此条不通过，说明本轮核心能力在朴素做法面前没有价值，"
            "须回去改引擎后再过（不得靠放宽阈值过）"
        ),
    )

    return {
        "checks": checks,
        "passed": all(item["passed"] for item in checks),
        "thresholds": {
            "precision": THRESHOLD_PRECISION,
            "recall": THRESHOLD_RECALL,
            "abstention_rate": THRESHOLD_ABSTENTION,
            "undecidable_false_decisive_rate": UNDECIDABLE_FALSE_DECISIVE_LIMIT,
        },
    }


# ---------------------------------------------------------------------------
# 报告渲染
# ---------------------------------------------------------------------------


def _fmt(value: float) -> str:
    return f"{value:.4f}"


def render_markdown(result: Mapping[str, Any]) -> str:
    """人看的对拍报告。"""

    engine = result["engine"]
    baseline = result["baseline_metrics"]
    agreement = result["agreement"]
    timing = result["timing"]
    gates = result["gates"]
    conflict_all = result["conflict_subset"]["all_conflict"]
    conflict_multi = result["conflict_subset"]["multi_source_conflict"]
    undecidable = result["undecidable_subset"]

    lines: list[str] = []
    lines.append("# 检查器引擎 vs 朴素逐字段基线 · 对拍报告")
    lines.append("")
    lines.append(
        f"- 数据集：`{result['dataset']}`（{engine['total']} 例，人工标注 + 第三人仲裁）"
    )
    lines.append(f"- 口径版本：`{result['rule_version']}`")
    lines.append(f"- 基线实现：`{result['baseline']['implementation']}`（独立实现，不 import 产品代码）")
    lines.append(
        f"- 基线能给出的结论：{'、'.join(result['baseline']['verdict_values'])} —— "
        "**不会拒判**（这是它与引擎的结构性差别）"
    )
    lines.append(
        "- 复跑命令：`cd infection-underreport-scan && python3 scripts/bench_checkers.py`"
    )
    lines.append("")
    lines.append("## 门槛结论")
    lines.append("")
    lines.append("| 检查项 | 结论 | 说明 |")
    lines.append("|---|---|---|")
    for check in gates["checks"]:
        lines.append(
            f"| {check['name']} | {'通过' if check['passed'] else '**不通过**'} | "
            f"{check['detail']} |"
        )
    lines.append("")
    lines.append(
        f"**总判定 {engine['total']} 例 —— 引擎判对 {engine['correct']} 例，"
        f"朴素基线判对 {baseline['correct']} 例。**"
    )
    lines.append("")
    lines.append("## 一、总账对拍")
    lines.append("")
    lines.append("| 指标 | 引擎 | 朴素基线 | 差值 |")
    lines.append("|---|---|---|---|")
    for label, key in (
        ("precision", "precision"),
        ("recall", "recall"),
        ("拒判率", "abstention_rate"),
        ("决定性结论精确率", "decisive_precision"),
        ("决定性结论召回率", "decisive_recall"),
    ):
        engine_value = engine[key]
        baseline_value = baseline[key]
        lines.append(
            f"| {label} | {_fmt(engine_value)} | {_fmt(baseline_value)} | "
            f"{engine_value - baseline_value:+.4f} |"
        )
    lines.append(
        f"| 判对条数 | {engine['correct']} | {baseline['correct']} | "
        f"{engine['correct'] - baseline['correct']:+d} |"
    )
    lines.append(
        f"| 误判成「齐备」条数 | {engine['false_complete_count']} | "
        f"{baseline['false_complete_count']} | "
        f"{engine['false_complete_count'] - baseline['false_complete_count']:+d} |"
    )
    lines.append("")
    lines.append(
        "「误判成齐备」是最危险的一类错法：把不可判读的记录说成齐备，"
        "会被直接推进上报。引擎靠拒判把这类错压住。"
    )
    lines.append("")
    lines.append("## 二、一致率")
    lines.append("")
    lines.append("| 一致口径 | 实测 | 含义 |")
    lines.append("|---|---|---|")
    lines.append(
        f"| 四值一致率 | {_fmt(agreement['four_value_agreement_rate'])} | "
        "引擎与基线结论完全相同（齐备 / 缺失 / 冲突 / 不可判定）的比例 |"
    )
    lines.append(
        f"| 三值一致率（决定性结论） | {_fmt(agreement['decisive_agreement_rate'])} | "
        f"两边都给出决定性结论的 {agreement['decisive_pairs']} 例里结论相同的比例 |"
    )
    lines.append("")
    lines.append("### 引擎结论 × 基线结论 交叉表")
    lines.append("")
    header = "| 引擎 \\ 基线 | " + " | ".join(VERDICT_VALUES) + " |"
    lines.append(header)
    lines.append("|---" * (len(VERDICT_VALUES) + 1) + "|")
    for engine_value in VERDICT_VALUES:
        counter = agreement["matrix"].get(engine_value, {})
        cells = " | ".join(str(counter.get(value, 0)) for value in VERDICT_VALUES)
        lines.append(f"| **{engine_value}** | {cells} |")
    lines.append("")
    lines.append("## 三、冲突专项（同要素多来源取值不一致）")
    lines.append("")
    lines.append("| 子集 | 规模 | 引擎判对 | 引擎冲突召回 | 基线判对 | 基线冲突召回 |")
    lines.append("|---|---|---|---|---|---|")
    for label, block in (
        ("全部冲突样本", conflict_all),
        ("多来源取值不一致（核心子集）", conflict_multi),
    ):
        engine_block = block["engine"]
        baseline_block = block["baseline"]
        engine_conflict_recall = engine_block["per_value"]["conflict"]["recall"]
        baseline_conflict_recall = baseline_block["per_value"]["conflict"]["recall"]
        lines.append(
            f"| {label} | {block['size']} | {engine_block['correct']} | "
            f"{_fmt(engine_conflict_recall)} | {baseline_block['correct']} | "
            f"{_fmt(baseline_conflict_recall)} |"
        )
    lines.append("")
    lines.append(
        "基线只取第一条来源记录，不做集合差 —— 同一药品两个药敏结果、同一时刻两条"
        "体温取值，它都看不见，只能二选一或漏判。引擎按附录 A.3.5 做「并集 − 交集」，"
        "差集非空即 `conflict`，并列出差集内容交人工核对。"
    )
    lines.append("")
    lines.append("## 四、拒判专项（应判不出）")
    lines.append("")
    engine_undecidable = undecidable["engine"]
    baseline_undecidable = undecidable["baseline"]
    lines.append("| 指标 | 引擎 | 朴素基线 |")
    lines.append("|---|---|---|")
    lines.append(
        f"| 子集规模 | {engine_undecidable['total']} | {baseline_undecidable['total']} |"
    )
    lines.append(
        f"| 拒判率（判不可判定） | {_fmt(engine_undecidable['abstention_rate'])} | "
        f"{_fmt(baseline_undecidable['abstention_rate'])} |"
    )
    lines.append(
        f"| 误判条数（该判不出却给了确定结论） | "
        f"{engine_undecidable['total'] - engine_undecidable['correct']} | "
        f"{baseline_undecidable['total'] - baseline_undecidable['correct']} |"
    )
    lines.append(
        f"| 其中误判成「齐备」 | {engine_undecidable['false_complete_count']} | "
        f"{baseline_undecidable['false_complete_count']} |"
    )
    lines.append("")
    lines.append("两套系统在本子集上**实际给出的结论分布**：")
    lines.append("")
    lines.append("| 系统 | 齐备 | 缺失 | 冲突 | 不可判定 |")
    lines.append("|---|---|---|---|---|")
    for label, block in (("引擎", engine_undecidable), ("朴素基线", baseline_undecidable)):
        distribution = block["actual_distribution"]
        lines.append(
            f"| {label} | {distribution.get('complete', 0)} | {distribution.get('missing', 0)} | "
            f"{distribution.get('conflict', 0)} | {distribution.get('undetermined', 0)} |"
        )
    lines.append("")
    lines.append(
        f"引擎在本子集上的误判率上限为 "
        f"{UNDECIDABLE_FALSE_DECISIVE_LIMIT:.2f}（门槛）；基线**从不停在这条线上**，"
        "它对每条不可判读的记录都挑一个有业务含义的结论 —— 这正是「宁可拒判不猜」"
        "这条纪律的实际代价差。"
    )
    lines.append("")
    lines.append("## 五、耗时（单例判定，含取数以外的全部判定开销）")
    lines.append("")
    lines.append("| 系统 | 平均 | 中位 | P95 | 最大 | 样本 |")
    lines.append("|---|---|---|---|---|---|")
    for label, key in (("引擎", "engine"), ("朴素基线", "baseline")):
        block = timing[key]
        lines.append(
            f"| {label} | {block['mean_ms']:.3f} ms | {block['median_ms']:.3f} ms | "
            f"{block['p95_ms']:.3f} ms | {block['max_ms']:.3f} ms | {block['count']} |"
        )
    lines.append("")
    ratio = timing["engine"]["mean_ms"] / timing["baseline"]["mean_ms"] if timing["baseline"]["mean_ms"] else 0.0
    lines.append(
        f"引擎每例多花约 {ratio:.1f} 倍时间，换来的是上面两个专项的差异。"
        "耗时随机器波动，**指标部分才是判定依据**（同一份金标准连续跑两次逐位一致）。"
    )
    lines.append("")
    lines.append("## 六、结论")
    lines.append("")
    passed = gates["passed"]
    lines.append(
        f"**{'通过' if passed else '不通过'}** —— 引擎在三项门槛内，"
        f"且在冲突子集与应判不出子集上{'严格优于' if passed else '未严格优于'}朴素基线。"
    )
    lines.append("")
    lines.append("> 这份对拍只回答一件事：**本轮的核心能力（注册表 + 受限求值 + "
                 "同要素多来源集合差 + 四值拒判）相对朴素做法有没有价值**。")
    lines.append("> 它不证明口径对不对 —— 口径对不对由金标准的依据条款号一致率回答"
                 "（见 `reports/gold-matrix.md`）。")
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="检查器引擎 vs 朴素逐字段基线：同金标准对拍"
    )
    parser.add_argument("--reports-dir", default=str(REPORTS_DIR), help="报告落盘目录")
    parser.add_argument("--json-only", action="store_true", help="只打印指标，不落盘")
    parser.add_argument(
        "--repeat",
        type=int,
        default=3,
        help="每例重复次数（取中位耗时，减少计时抖动）",
    )
    parser.add_argument(
        "--print-cases",
        action="store_true",
        help="逐条打印对拍明细（排障用）",
    )
    args = parser.parse_args(argv)

    rows = load_cases()
    if not rows:
        print("金标准为空，无法对拍。", file=sys.stderr)
        return 2

    result = run_benchmark(rows, repeat=args.repeat)

    if args.print_cases:
        for case in result["cases"]:
            print(
                f"{case['case_id']}\t{case['element']}\t"
                f"期望 {case['expected_verdict']} → 引擎 {case['actual_verdict']} / "
                f"基线 {case['baseline_verdict']}"
            )

    engine = result["engine"]
    baseline = result["baseline_metrics"]
    print(
        f"金标准 {engine['total']} 例 · 引擎判对 {engine['correct']} · "
        f"基线判对 {baseline['correct']} · "
        f"引擎 precision {engine['precision']:.4f} / recall {engine['recall']:.4f} / "
        f"拒判率 {engine['abstention_rate']:.4f}"
    )
    print(
        f"一致率：四值 {result['agreement']['four_value_agreement_rate']:.4f} · "
        f"三值（决定性）{result['agreement']['decisive_agreement_rate']:.4f}"
    )
    for check in result["gates"]["checks"]:
        print(f"[{'通过' if check['passed'] else '不通过'}] {check['name']} —— {check['detail']}")

    if args.json_only:
        print(json.dumps(result["gates"], ensure_ascii=False, indent=2))
        return 0 if result["gates"]["passed"] else 1

    reports_dir = Path(args.reports_dir)
    reports_dir.mkdir(parents=True, exist_ok=True)
    (reports_dir / "bench-checkers.md").write_text(render_markdown(result), encoding="utf-8")
    (reports_dir / "bench-checkers.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"已落盘：{reports_dir / 'bench-checkers.md'} 与 bench-checkers.json")
    return 0 if result["gates"]["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
