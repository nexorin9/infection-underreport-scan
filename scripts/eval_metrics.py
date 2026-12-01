#!/usr/bin/env python3
"""复算漏报率（§6.2.2）与发病(例次)率（附录 A.4.1）。

周报上那两个百分比必须能**按公式复算出来**。本脚本是这条链路的运维入口：
把院感科导出的候选台账（含确认状态）交给它，它按当前口径版本复算两个比率，
并在报告里写清依据条款号、口径版本与统计区间。

输入（两路，都只读）：

* ``--records``：候选台账 JSONL，每行至少含 ``case_key`` / ``period`` /
  ``rule_version`` / ``status``；可选 ``episode_count``（例次数，默认 1）与
  ``receipt``（回执号，状态为 ``reported`` 时必填）。
  **只有状态为 ``confirmed`` / ``reported`` 的记录进分子分母**，其余（草稿、
  退回补录、驳回、撤回）一律不进分母。
* ``--census``：同期住院患者总数 JSON（``{"2026-02": 18}``），或
  ``--census-from-view``：直接从**只读住院视图**按监测月份统计（分母绝不
  从候选表反推）。

用法::

    python scripts/eval_metrics.py --records 台账.jsonl --period 2026-02 \\
        --census 住院患者数.json --out reports/metrics.json
    python scripts/eval_metrics.py --records 台账.jsonl --period 2026-02 \\
        --census-from-view

退出码：``0`` 正常；``2`` 输入或复算失败（错误信息带稳定错误码）。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from infection_scan.checkers.verdict import RULE_VERSION  # noqa: E402
from infection_scan.diff.metrics import (  # noqa: E402
    ConfirmedCase,
    MetricsError,
    case_from_row,
    compute_metrics,
)


def _load_records(path: Path) -> list[ConfirmedCase]:
    """读候选台账 JSONL（每行一个对象）。"""

    records: list[ConfirmedCase] = []
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        text = line.strip()
        if not text:
            continue
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise MetricsError(
                f"台账文件第 {lineno} 行不是合法 JSON：{exc}", "METRICS_RECORD_INVALID"
            ) from exc
        if not isinstance(payload, dict):
            raise MetricsError(
                f"台账文件第 {lineno} 行不是对象", "METRICS_RECORD_INVALID"
            )
        records.append(case_from_row(payload))
    return records


def _load_census(path: Path) -> dict[str, int]:
    """读住院患者数 JSON（``{"2026-02": 18}``）。"""

    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise MetricsError(
            "住院患者数文件应是一个对象：{监测月份: 人数}", "METRICS_INPATIENT_TOTAL_INVALID"
        )
    return {str(key): int(value) for key, value in payload.items()}


def _census_from_view() -> dict[str, int]:
    """从只读住院视图按监测月份统计同期住院患者总数。"""

    from infection_scan.config import Config
    from infection_scan.ingest.census import read_census

    census = read_census(Config.from_env())
    return dict(census.counts)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="复算漏报率与发病(例次)率")
    parser.add_argument("--records", required=True, help="候选台账 JSONL 路径")
    parser.add_argument("--period", required=True, help="监测月份（YYYY-MM）")
    parser.add_argument("--rule-version", default=RULE_VERSION, help="口径版本")
    parser.add_argument("--census", help="住院患者数 JSON 路径")
    parser.add_argument(
        "--census-from-view", action="store_true", help="从只读住院视图统计分母"
    )
    parser.add_argument("--out", default="", help="复算结果 JSON 落盘路径")
    args = parser.parse_args(argv)

    try:
        records = _load_records(Path(args.records))
        if args.census_from_view:
            census_counts = _census_from_view()
        elif args.census:
            census_counts = _load_census(Path(args.census))
        else:
            raise MetricsError(
                "请给出住院患者数来源：--census <json> 或 --census-from-view",
                "METRICS_INPATIENT_TOTAL_MISSING",
            )

        bundle = compute_metrics(
            records,
            period=args.period,
            rule_version=args.rule_version,
            inpatient_total=census_counts.get(args.period),
        )
    except MetricsError as exc:
        print(f"[{exc.code}] {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - 运维入口：任何失败都带上下文返回
        print(f"[METRICS_INPUT_INVALID] {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    print(f"监测月份 {bundle.period}｜口径版本 {bundle.rule_version}")
    for result in (bundle.underreport_rate, bundle.incidence_rate):
        print(f"  {result.display()}")
        print(f"    {result.note}")
    selection = bundle.selection
    print(
        f"  记录：本期 {len(selection.confirmed)} 条已确认，"
        f"未确认 {sum(selection.excluded.values())} 条（不进分母），"
        f"其他月份 {selection.excluded_other_period} 条（不计入本期）"
    )

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(
                {
                    "period": bundle.period,
                    "rule_version": bundle.rule_version,
                    "underreport_rate": bundle.underreport_rate.as_row(),
                    "incidence_rate": bundle.incidence_rate.as_row(),
                    "counts": {
                        "已确认记录数": len(selection.confirmed),
                        "未确认候选数": sum(selection.excluded.values()),
                        "其他月份记录数": selection.excluded_other_period,
                    },
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        print(f"  复算结果已落盘：{out_path}")
    return 0


if __name__ == "__main__":  # pragma: no cover - 脚本入口
    raise SystemExit(main())
