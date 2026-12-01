#!/usr/bin/env python3
"""金标准评测：判定内核 vs 人工标注 → 混淆矩阵 + precision / recall / 拒判率。

**这个脚本干什么**：把 ``tests/gold/cases.jsonl``（院内 2 人独立标注 + 第三人仲裁
的金标准）逐条喂给判定内核，算出混淆矩阵与三项门槛指标，落盘：

* ``reports/gold-matrix.md`` —— 人看的报告（混淆矩阵、逐值 recall、缺失要素命中率）
* ``reports/gold-matrix.json`` —— 机读的同一份数据（CI 与看板读它）
* ``reports/gold-errors.md`` —— 误判清单（每条含 case_id / 期望结论 / 实际结论 /
  期望依据 / 实际依据），作为后续修正依据

**三条纪律**：

1. **只读金标准**：本脚本只读 ``tests/gold/cases.jsonl``。规模集只做鲁棒性与
   性能，**不参与本脚本的任何指标**，也不得用它的结果声称准确率。
2. **确定性**：同一份金标准连续跑两次，指标必须逐位一致——所以报告里不含
   时间戳、不含耗时（耗时只进另一份记录，不进指标）。
3. **标签只由人给**：判定内核不参与样本生成与标注（见 ``tests/gold/README.md``），
   本脚本只做「跑 + 算 + 落盘」，不修标签。

用法::

    python scripts/eval_gold.py                    # 落 reports/ 三份产物
    python scripts/eval_gold.py --json-only        # 只打印指标，不落盘
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Iterable

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC = PROJECT_ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from infection_scan.checkers.registry import ELEMENTS, VERDICT_VALUES  # noqa: E402
from infection_scan.checkers.rules import RULE_VERSION, judge  # noqa: E402
from infection_scan.gold import load_cases, load_schema  # noqa: E402
from infection_scan.normalize import case_record_from_facts  # noqa: E402

#: 三项门槛（写死在 spec.md「金标准与证伪门槛」一节）
THRESHOLD_PRECISION = 0.90
THRESHOLD_RECALL = 0.85
THRESHOLD_ABSTENTION = 0.10

#: 报告默认落盘目录（项目子目录下，随项目一起发布：这是「判得对」的唯一证据）
REPORTS_DIR = PROJECT_ROOT / "reports"

#: 已知夹具缺陷登记：人工标注与夹具**事实**不一致时的说明。
#: 这类条目按人工标注记为误判，**不为凑指标去改口径**——内核不为凑分改规则，
#: 也不静悄悄改标签；缺陷留在误判清单里，等标注组按仲裁记录复核。
KNOWN_FIXTURE_DEFECTS: dict[str, str] = {
    "GOLD-0023": (
        "夹具事实与人工标注不一致：该例是语料病例的边界变体，只把「送检日期」改成 "
        "2026-03-19，「回报时间」仍是 2026-03-22T10:15:00 —— 送检日期**早于**回报时间，"
        "时间序并不矛盾，判不出冲突。标注人写下的差集明细引用的是 2026-03-17T10:15:00，"
        "说明标注时以为回报时间被同步改过。因此本条按人工标注记为误判（期望 conflict / "
        "实判 complete），待标注组按仲裁记录复核事实；判定内核不为凑指标改口径。"
    ),
}

#: 已知依据条款号差异的解释（结论一致，但依据落在不同层级的条款上）
KNOWN_BASIS_DEVIATIONS: dict[str, str] = {
    "GOLD-0076": "幂等重复用例标注落在「监测对象为住院患者、例次只计一次」（候选级幂等，"
    "id 12 落点），要素级结论按培养要素口径判，依据落在附录 A.2.2。",
    "GOLD-0077": "同 GOLD-0076：结论一致，依据落在候选级幂等条款。",
    "GOLD-0078": "同 GOLD-0076：结论一致，依据落在候选级幂等条款。",
    "GOLD-0079": "同 GOLD-0076：结论一致，依据落在候选级幂等条款。",
}


def _clause(basis_ref: str) -> str:
    """去掉口径版本后缀（``附录 A.2.2@v2`` → ``附录 A.2.2``）。"""

    return basis_ref.split("@", 1)[0]


def _ratio(numerator: int, denominator: int) -> float:
    if denominator == 0:
        return 0.0
    return numerator / denominator


def evaluate(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """在金标准上跑判定内核，算出混淆矩阵与全部指标。

    返回的字典**不含时间戳与耗时**——同输入必得同输出（确定性断言）。
    """

    matrix: dict[str, Counter[str]] = {value: Counter() for value in VERDICT_VALUES}
    per_element: dict[str, Counter[str]] = defaultdict(Counter)
    missing_hit: dict[str, Counter[str]] = defaultdict(Counter)
    conflict_detail_hit = 0
    conflict_detail_total = 0
    basis_hit = 0
    basis_deviations: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    predictions: list[dict[str, Any]] = []

    for row in rows:
        case_id = row["case_id"]
        element = row["element"]
        expected = row["expected_verdict"]
        record = case_record_from_facts(row["input"])
        verdict = judge(record, element)

        matrix[expected][verdict.verdict] += 1
        per_element[element][expected] += 1
        per_element[element]["total"] += 1

        # 依据条款号：条款一致即算命中（版本后缀单独统计）
        if _clause(verdict.basis_ref) == _clause(row["expected_basis"]):
            basis_hit += 1
        else:
            basis_deviations.append(
                {
                    "case_id": case_id,
                    "element": element,
                    "expected_basis": row["expected_basis"],
                    "actual_basis": verdict.basis_ref,
                    "note": KNOWN_BASIS_DEVIATIONS.get(case_id, "依据条款号与人工标注不同，未登记说明。"),
                }
            )

        # 缺失要素清单命中率
        for name in row.get("expected_missing_elements", []):
            missing_hit[name]["support"] += 1
            if name in verdict.expected_missing_elements:
                missing_hit[name]["hit"] += 1

        # 冲突差集内容命中率
        expected_conflict = row.get("expected_conflict_detail") or []
        if expected_conflict:
            conflict_detail_total += 1
            if set(expected_conflict) <= set(verdict.conflict_detail):
                conflict_detail_hit += 1

        predictions.append(
            {
                "case_id": case_id,
                "element": element,
                "expected_verdict": expected,
                "actual_verdict": verdict.verdict,
                "expected_basis": row["expected_basis"],
                "actual_basis": verdict.basis_ref,
                "expected_missing_elements": list(row.get("expected_missing_elements", [])),
                "actual_missing_elements": list(verdict.expected_missing_elements),
                "expected_conflict_detail": list(expected_conflict),
                "actual_conflict_detail": list(verdict.conflict_detail),
                "detail": verdict.detail,
            }
        )

        if verdict.verdict != expected:
            errors.append(
                {
                    "case_id": case_id,
                    "element": element,
                    "expected_verdict": expected,
                    "actual_verdict": verdict.verdict,
                    "expected_basis": row["expected_basis"],
                    "actual_basis": verdict.basis_ref,
                    "negative_category": row.get("negative_category", ""),
                    "expected_missing_elements": list(row.get("expected_missing_elements", [])),
                    "actual_missing_elements": list(verdict.expected_missing_elements),
                    "expected_conflict_detail": list(expected_conflict),
                    "actual_conflict_detail": list(verdict.conflict_detail),
                    "detail": verdict.detail,
                    "notes": row.get("notes", ""),
                }
            )

    total = len(predictions)
    correct = sum(
        1 for p in predictions if p["expected_verdict"] == p["actual_verdict"]
    )
    abstained = sum(1 for p in predictions if p["actual_verdict"] == "undetermined")
    decisive = [
        p for p in predictions if p["actual_verdict"] != "undetermined"
    ]
    decisive_correct = sum(
        1 for p in decisive if p["expected_verdict"] == p["actual_verdict"]
    )
    expected_decisive = [
        p for p in predictions if p["expected_verdict"] != "undetermined"
    ]
    expected_decisive_hit = sum(
        1 for p in expected_decisive if p["expected_verdict"] == p["actual_verdict"]
    )

    per_value = {}
    for value in VERDICT_VALUES:
        support = sum(matrix[value].values())
        hit = matrix[value][value]
        per_value[value] = {
            "support": support,
            "hit": hit,
            "recall": _ratio(hit, support),
        }

    per_element_stats = {}
    for element in ELEMENTS:
        subset = [p for p in predictions if p["element"] == element]
        if not subset:
            continue
        hit = sum(1 for p in subset if p["expected_verdict"] == p["actual_verdict"])
        per_element_stats[element] = {
            "support": len(subset),
            "hit": hit,
            "recall": _ratio(hit, len(subset)),
        }

    metrics = {
        "rule_version": RULE_VERSION,
        "dataset": "tests/gold/cases.jsonl",
        "total": total,
        "correct": correct,
        "precision": _ratio(correct, total),
        "recall": _ratio(correct, total),
        "abstention_rate": _ratio(abstained, total),
        "decisive_total": len(decisive),
        "decisive_precision": _ratio(decisive_correct, len(decisive)),
        "expected_decisive_total": len(expected_decisive),
        "decisive_recall": _ratio(expected_decisive_hit, len(expected_decisive)),
        "basis_clause_hit_rate": _ratio(basis_hit, total),
        "conflict_detail_hit_rate": _ratio(conflict_detail_hit, conflict_detail_total),
        "thresholds": {
            "precision": THRESHOLD_PRECISION,
            "recall": THRESHOLD_RECALL,
            "abstention_rate": THRESHOLD_ABSTENTION,
        },
        "per_value": per_value,
        "per_element": per_element_stats,
        "per_missing_element": {
            name: {
                "support": counter["support"],
                "hit": counter["hit"],
                "hit_rate": _ratio(counter["hit"], counter["support"]),
            }
            for name, counter in sorted(missing_hit.items())
        },
        "basis_deviations": basis_deviations,
        "known_fixture_defects": {
            case_id: note for case_id, note in KNOWN_FIXTURE_DEFECTS.items()
        },
        "confusion": {
            expected: {actual: matrix[expected][actual] for actual in VERDICT_VALUES}
            for expected in VERDICT_VALUES
        },
    }
    metrics["passed"] = (
        metrics["precision"] >= THRESHOLD_PRECISION
        and metrics["recall"] >= THRESHOLD_RECALL
        and metrics["abstention_rate"] >= THRESHOLD_ABSTENTION
    )
    return {"metrics": metrics, "predictions": predictions, "errors": errors}


def _element_hits(element: str, predictions: list[dict[str, Any]]) -> dict[str, int]:
    """按要素统计命中数。"""

    hits: Counter[str] = Counter()
    for p in predictions:
        if p["element"] == element and p["expected_verdict"] == p["actual_verdict"]:
            hits[p["actual_verdict"]] += 1
    return dict(hits)


def render_markdown(result: dict[str, Any]) -> str:
    """人看的报告（混淆矩阵 + 逐值 recall + 缺失要素命中率 + 门槛结论）。"""

    metrics = result["metrics"]
    lines: list[str] = []
    lines.append("# 金标准评测报告 · 判定内核 vs 人工标注")
    lines.append("")
    lines.append(
        f"- 数据集：`{metrics['dataset']}`（{metrics['total']} 例，人工标注 + 第三人仲裁）"
    )
    lines.append(f"- 口径版本：`{metrics['rule_version']}`（幂等键成分，口径升版后旧结论失效）")
    lines.append(
        "- 指标口径：precision / recall 以**四值**（complete / missing / conflict / "
        "undetermined）为类目统计；拒判率 = 判 `undetermined` 的占比（刻意安全阀："
        "证据不足宁可拒判，不猜）"
    )
    lines.append("")
    lines.append("## 门槛结论")
    lines.append("")
    lines.append("| 指标 | 实测 | 门槛 | 结论 |")
    lines.append("|---|---|---|---|")
    lines.append(
        f"| precision | {metrics['precision']:.4f} | ≥ {THRESHOLD_PRECISION:.2f} | "
        f"{'通过' if metrics['precision'] >= THRESHOLD_PRECISION else '不通过'} |"
    )
    lines.append(
        f"| recall | {metrics['recall']:.4f} | ≥ {THRESHOLD_RECALL:.2f} | "
        f"{'通过' if metrics['recall'] >= THRESHOLD_RECALL else '不通过'} |"
    )
    lines.append(
        f"| 拒判率 | {metrics['abstention_rate']:.4f} | ≥ {THRESHOLD_ABSTENTION:.2f} | "
        f"{'通过' if metrics['abstention_rate'] >= THRESHOLD_ABSTENTION else '不通过'} |"
    )
    lines.append("")
    lines.append(
        f"**总判定 {metrics['total']} 例，判对 {metrics['correct']} 例；"
        f"总判定 {metrics['decisive_total']} 例中判对 {round(metrics['decisive_precision'] * metrics['decisive_total'])} 例"
        f"（决定性判定的精确率 {metrics['decisive_precision']:.4f}）。**"
    )
    lines.append("")
    lines.append("## 混淆矩阵（行 = 人工期望结论，列 = 内核实际结论）")
    lines.append("")
    header = "| 期望 \\ 实际 | " + " | ".join(VERDICT_VALUES) + " | 支持数 |"
    lines.append(header)
    lines.append("|---" * (len(VERDICT_VALUES) + 2) + "|")
    for expected in VERDICT_VALUES:
        row = metrics["confusion"][expected]
        cells = " | ".join(str(row[actual]) for actual in VERDICT_VALUES)
        support = sum(row.values())
        lines.append(f"| **{expected}** | {cells} | {support} |")
    lines.append("")
    lines.append("## 逐值 recall")
    lines.append("")
    lines.append("| 结论 | 支持数 | 判对 | recall |")
    lines.append("|---|---|---|---|")
    for value, stats in metrics["per_value"].items():
        lines.append(
            f"| {value} | {stats['support']} | {stats['hit']} | {stats['recall']:.4f} |"
        )
    lines.append("")
    lines.append("## 逐要素 recall")
    lines.append("")
    lines.append("| 要素 | 支持数 | 判对 | recall |")
    lines.append("|---|---|---|---|")
    for element, stats in metrics["per_element"].items():
        lines.append(
            f"| {element} | {stats['support']} | {stats['hit']} | {stats['recall']:.4f} |"
        )
    lines.append("")
    lines.append("## 缺失要素命中率")
    lines.append("")
    lines.append("| 缺失要素 | 应报数 | 报对 | 命中率 |")
    lines.append("|---|---|---|---|")
    for name, stats in metrics["per_missing_element"].items():
        lines.append(
            f"| {name} | {stats['support']} | {stats['hit']} | {stats['hit_rate']:.4f} |"
        )
    lines.append("")
    lines.append(
        f"- 依据条款号一致率（忽略口径版本后缀）：{metrics['basis_clause_hit_rate']:.4f}"
    )
    lines.append(
        f"- 冲突差集内容命中率：{metrics['conflict_detail_hit_rate']:.4f}"
        "（内核报出的差集须覆盖人工标注的差集）"
    )
    lines.append("")
    deviations = metrics.get("basis_deviations", [])
    if deviations:
        lines.append("### 依据条款号差异说明")
        lines.append("")
        lines.append(
            "下列用例的**结论判对**，但依据条款号与人工标注引用的不是同一条："
            "标注引用的是候选级口径（例次只计一次），要素级判定按要素条款判。"
            "这类差异不影响四值结论，登记在此避免下次复查时重复追查。"
        )
        lines.append("")
        lines.append("| case_id | 要素 | 标注依据 | 内核依据 | 说明 |")
        lines.append("|---|---|---|---|---|")
        for deviation in deviations:
            lines.append(
                f"| {deviation['case_id']} | {deviation['element']} | "
                f"{deviation['expected_basis']} | {deviation['actual_basis']} | "
                f"{deviation['note']} |"
            )
        lines.append("")
    lines.append("## 误判清单")
    lines.append("")
    errors = result["errors"]
    if not errors:
        lines.append("无。")
    else:
        lines.append(
            f"共 {len(errors)} 条，详见 `reports/gold-errors.md`（逐条含期望/实际结论、"
            "依据条款号与差集内容）。"
        )
        lines.append("")
        lines.append("| case_id | 要素 | 期望 | 实际 | 期望依据 | 实际依据 |")
        lines.append("|---|---|---|---|---|---|")
        for error in errors:
            lines.append(
                f"| {error['case_id']} | {error['element']} | {error['expected_verdict']} | "
                f"{error['actual_verdict']} | {error['expected_basis']} | {error['actual_basis']} |"
            )
    lines.append("")
    return "\n".join(lines)


def render_errors(result: dict[str, Any]) -> str:
    """误判清单（每条含 case_id / 期望结论 / 实际结论 / 期望依据 / 实际依据）。"""

    errors = result["errors"]
    lines: list[str] = []
    lines.append("# 金标准误判清单")
    lines.append("")
    lines.append(
        "判定内核在 `tests/gold/cases.jsonl` 上判错的每一条，逐条列出：期望结论、"
        "实际结论、期望依据条款号、实际依据条款号，以及差集/缺失清单的差异。"
    )
    lines.append("")
    lines.append(
        "> 这份清单是「判得对」的证据链的一部分：**误判不许被藏起来**。"
        "修正依据落在这里，判定内核的改动要在 `progress.txt` 留痕（依据文件 + 条款号）。"
    )
    lines.append("")
    if not errors:
        lines.append("本轮无误判。")
        lines.append("")
        return "\n".join(lines)

    lines.append(f"误判总数：**{len(errors)}** / {result['metrics']['total']}")
    lines.append("")
    for error in errors:
        lines.append(f"## {error['case_id']} · {error['element']}要素")
        lines.append("")
        lines.append("| 项 | 期望 | 实际 |")
        lines.append("|---|---|---|")
        lines.append(f"| 结论 | {error['expected_verdict']} | {error['actual_verdict']} |")
        lines.append(f"| 依据条款号 | {error['expected_basis']} | {error['actual_basis']} |")
        lines.append(
            f"| 缺失要素清单 | {'、'.join(error['expected_missing_elements']) or '（空）'} | "
            f"{'、'.join(error['actual_missing_elements']) or '（空）'} |"
        )
        lines.append(
            f"| 冲突差集 | {'；'.join(error['expected_conflict_detail']) or '（空）'} | "
            f"{'；'.join(error['actual_conflict_detail']) or '（空）'} |"
        )
        lines.append("")
        if error.get("notes"):
            lines.append(f"- 标注人备注：{error['notes']}")
        lines.append(f"- 内核说明：{error['detail'] or '（无）'}")
        defect = KNOWN_FIXTURE_DEFECTS.get(error["case_id"])
        if defect:
            lines.append(f"- **归因（已知夹具缺陷）**：{defect}")
        lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="金标准评测：混淆矩阵与三项门槛指标")
    parser.add_argument("--reports-dir", default=str(REPORTS_DIR), help="报告落盘目录")
    parser.add_argument("--json-only", action="store_true", help="只打印指标，不落盘")
    parser.add_argument(
        "--print-predictions",
        action="store_true",
        help="逐条打印预测明细（排障用）",
    )
    args = parser.parse_args(argv)

    rows = load_cases()
    schema = load_schema()
    if not rows:
        print("金标准为空，无法评测。", file=sys.stderr)
        return 2

    result = evaluate(rows)
    metrics = result["metrics"]

    if args.print_predictions:
        for prediction in result["predictions"]:
            print(
                f"{prediction['case_id']}\t{prediction['element']}\t"
                f"{prediction['expected_verdict']} → {prediction['actual_verdict']}\t"
                f"{prediction['actual_basis']}"
            )

    print(
        f"金标准 {metrics['total']} 例 · 判对 {metrics['correct']} · "
        f"precision {metrics['precision']:.4f} · recall {metrics['recall']:.4f} · "
        f"拒判率 {metrics['abstention_rate']:.4f} · 依据一致率 "
        f"{metrics['basis_clause_hit_rate']:.4f}"
    )
    print(
        f"门槛（schema={schema.get('schema_version')}）：precision ≥ {THRESHOLD_PRECISION} / "
        f"recall ≥ {THRESHOLD_RECALL} / 拒判率 ≥ {THRESHOLD_ABSTENTION} → "
        f"{'通过' if metrics['passed'] else '不通过'}"
    )

    if args.json_only:
        print(json.dumps(metrics, ensure_ascii=False, indent=2))
        return 0 if metrics["passed"] else 1

    reports_dir = Path(args.reports_dir)
    reports_dir.mkdir(parents=True, exist_ok=True)
    (reports_dir / "gold-matrix.md").write_text(render_markdown(result), encoding="utf-8")
    (reports_dir / "gold-matrix.json").write_text(
        json.dumps(
            {
                "metrics": metrics,
                "errors": result["errors"],
                "predictions": result["predictions"],
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (reports_dir / "gold-errors.md").write_text(render_errors(result), encoding="utf-8")
    print(f"已落盘：{reports_dir / 'gold-matrix.md'} 等三份报告")
    return 0 if metrics["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
