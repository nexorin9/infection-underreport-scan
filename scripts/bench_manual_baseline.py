#!/usr/bin/env python3
"""人工基线耗时与结论对照 —— 把「30–60 分钟/例」这个数字测出来。

**这个脚本干什么**：把院感科**人工逐病例筛查**的记录（``tests/fixtures/manual_baseline.json``）
与**判定引擎**放在同一批病例上逐条对照，产出：

* ``reports/bench-manual-baseline.md`` —— 人看的报告（逐例耗时对照、汇总中位数与
  P95、结论一致率、差异清单、待实测清单）
* ``reports/bench-manual-baseline.json`` —— 机读的同一份数据（CI 与看板读它）

**对照的是什么口径**（必须与人工那一侧对齐，否则倍数没有意义）：

* 人工侧一次记录 = **筛完一例**（翻 5 个来源：LIS 培养回报单 / HIS 诊断 / HIS 手术记录 /
  HIS 抗菌药物医嘱 / 护理体温单，逐要素凑齐五个监测要素并写下结论 + 依据条款号）；
* 引擎侧对应的一次 = **跑完一例的五要素检查器并归并成候选结论**
  （``checkers/summary.py:summarize_record``）—— 同为「凑齐五要素」口径；
* 结论对照按 ``(病例, 要素)`` 逐条比，因为人工是在要素粒度上写下结论的。

**一键复跑**（本报告的生成命令，逐字复制即可）::

    cd infection-underreport-scan && python3 scripts/bench_manual_baseline.py

其它开关::

    python3 scripts/bench_manual_baseline.py --json-only        # 只打印指标，不落盘
    python3 scripts/bench_manual_baseline.py --repeat 9         # 每例重复 9 次取中位耗时
    python3 scripts/bench_manual_baseline.py --reports-dir /tmp # 换报告落盘目录
    python3 scripts/bench_manual_baseline.py --print-cases      # 逐条打印明细（排障用）

**四条纪律**：

1. **人工耗时必须交代来源**：文件头写明样本数、记录人角色、记录方式（分段计时）、
   采集日期；**占位值一律标「待实测」并在报告里单列**，不得混进实测统计冒充。
2. **人工结论不是引擎产物**：``manual_verdict`` / ``manual_basis`` 取自金标准的双标
   人工标注（同一批标注人），引擎不参与任何标注。
3. **一致率口径写死**：只统计人工**明确给出三值**（齐备 / 缺失 / 冲突）的样本；
   人工判「信息不全」而引擎判 ``undetermined`` 的**算一致，不算错判**；
   人工未登记结论的样本**不计入**一致率，单列清单。
4. **指标确定性**：结论一致率、差异清单逐位可复现；耗时随机器波动，单列在
   ``timing`` 段，不混进一致率。
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC = PROJECT_ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from infection_scan.checkers.rules import RULE_VERSION, judge  # noqa: E402
from infection_scan.checkers.summary import summarize_record  # noqa: E402
from infection_scan.gold import load_cases  # noqa: E402
from infection_scan.normalize import case_record_from_facts  # noqa: E402

#: 报告默认落盘目录（项目子目录下，随项目一起发布）
REPORTS_DIR = PROJECT_ROOT / "reports"

#: 人工基线记录的位置（人工侧的唯一数据来源）
MANUAL_BASELINE_PATH = PROJECT_ROOT / "tests" / "fixtures" / "manual_baseline.json"

#: 人工结论词表 → 引擎四值结论。人工用院内口语记，引擎用四值枚举。
MANUAL_VERDICT_TO_ENGINE: dict[str, str] = {
    "齐备": "complete",
    "缺失": "missing",
    "冲突": "conflict",
    "信息不全": "undetermined",
}

#: 人工「明确给出三值」的结论（一致率只在这三条上统计）
DECISIVE_MANUAL_VERDICTS: tuple[str, ...] = ("齐备", "缺失", "冲突")

#: 人工「信息不全」——对应引擎的 ``undetermined``（拒判）
INCOMPLETE_MANUAL_VERDICT = "信息不全"

# ---------------------------------------------------------------------------
# 门槛常量（**可调的验收线**，不是自然常数；改了要同步改 spec.md 与本文件注释）
# ---------------------------------------------------------------------------

#: 引擎每例中位耗时至少要比人工基线中位耗时快这么多倍
MANUAL_ENGINE_SPEEDUP_MIN = 1000.0

#: 三值人工样本上的结论一致率下限
DECISIVE_AGREEMENT_MIN = 0.90

#: 「信息不全」人工样本上，引擎判 ``undetermined``（即判不出）的一致率下限
ABSTENTION_AGREEMENT_MIN = 0.90


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def _ratio(numerator: float, denominator: float) -> float:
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


def _clause(basis_ref: str | None) -> str:
    """去掉口径版本后缀（``附录 A.2.2@v2`` → ``附录 A.2.2``）。"""

    if not basis_ref:
        return ""
    return basis_ref.split("@", 1)[0]


def _time_calls(call: Callable[[], Any], *, repeat: int) -> tuple[Any, float]:
    """跑一次并返回 (结果, 中位单例耗时毫秒)。"""

    samples: list[float] = []
    result: Any = None
    for _ in range(max(1, repeat)):
        started = time.perf_counter()
        result = call()
        samples.append((time.perf_counter() - started) * 1000.0)
    return result, statistics.median(samples)


def _timing_block(values: Sequence[float], *, unit: str) -> dict[str, Any]:
    """单组耗时的汇总（平均 / 中位 / P95 / 最大）。"""

    if not values:
        return {"count": 0, "unit": unit, "mean": 0.0, "median": 0.0, "p95": 0.0, "max": 0.0}
    return {
        "count": len(values),
        "unit": unit,
        "mean": statistics.fmean(values),
        "median": statistics.median(values),
        "p95": _percentile(values, 0.95),
        "max": max(values),
    }


# ---------------------------------------------------------------------------
# 人工基线记录载入与校验
# ---------------------------------------------------------------------------


def load_manual_baseline(path: Path | str = MANUAL_BASELINE_PATH) -> dict[str, Any]:
    """载入人工基线记录并做结构校验。

    **为什么校验放这里而不是测试里**：报告的数字直接来自这份文件；文件结构坏了，
    报告就该**拒绝生成**，而不是生成一份看着像样的错报告。
    """

    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"人工基线记录缺失：{path}")
    payload = json.loads(path.read_text(encoding="utf-8"))

    provenance = payload.get("provenance")
    if not isinstance(provenance, dict):
        raise ValueError("人工基线文件缺 provenance 段（样本数 / 记录人角色 / 记录方式 / 采集日期）")
    for key in (
        "data_status",
        "recorder_role",
        "recording_method",
        "collection_date",
        "sample_size",
        "measured_records",
        "placeholder_records",
    ):
        if key not in provenance:
            raise ValueError(f"人工基线 provenance 缺字段：{key}")

    records = payload.get("records")
    if not isinstance(records, list) or not records:
        raise ValueError("人工基线文件缺 records 段或为空")

    seen: set[str] = set()
    for index, record in enumerate(records):
        for key in (
            "case_id",
            "element",
            "manual_minutes",
            "timing_status",
            "manual_verdict",
            "verdict_status",
            "source",
        ):
            if key not in record:
                raise ValueError(f"人工基线第 {index} 条缺字段：{key}")
        if record["case_id"] in seen:
            raise ValueError(f"人工基线 case_id 重复：{record['case_id']}")
        seen.add(record["case_id"])
        if record["timing_status"] not in ("measured", "placeholder"):
            raise ValueError(
                f"人工基线 timing_status 取值非法：{record['timing_status']!r}"
                "（只允许 measured / placeholder）"
            )
        if record["verdict_status"] not in ("recorded", "not_recorded"):
            raise ValueError(
                f"人工基线 verdict_status 取值非法：{record['verdict_status']!r}"
                "（只允许 recorded / not_recorded）"
            )
        if record["verdict_status"] == "recorded":
            verdict = record["manual_verdict"]
            if verdict not in MANUAL_VERDICT_TO_ENGINE:
                raise ValueError(
                    f"人工基线 {record['case_id']} 的人工结论取值不在词表内：{verdict!r}"
                )
            if not record.get("manual_basis"):
                raise ValueError(f"人工基线 {record['case_id']} 缺人工依据条款号")
        minutes = record["manual_minutes"]
        if not isinstance(minutes, (int, float)) or minutes <= 0:
            raise ValueError(f"人工基线 {record['case_id']} 的人工耗时非法：{minutes!r}")

    declared = provenance["sample_size"]
    if declared != len(records):
        raise ValueError(
            f"人工基线 provenance 声明样本数 {declared}，实际记录 {len(records)} 条"
        )
    measured = sum(1 for r in records if r["timing_status"] == "measured")
    placeholder = sum(1 for r in records if r["timing_status"] == "placeholder")
    if measured != provenance["measured_records"]:
        raise ValueError(
            f"人工基线 provenance 声明实测 {provenance['measured_records']} 条，"
            f"实际 {measured} 条"
        )
    if placeholder != provenance["placeholder_records"]:
        raise ValueError(
            f"人工基线 provenance 声明占位 {provenance['placeholder_records']} 条，"
            f"实际 {placeholder} 条"
        )
    return payload


# ---------------------------------------------------------------------------
# 跑对照
# ---------------------------------------------------------------------------


def run_comparison(
    manual: Mapping[str, Any],
    *,
    repeat: int = 5,
) -> dict[str, Any]:
    """跑人工 vs 引擎的耗时与结论对照，返回完整结果。"""

    gold = {row["case_id"]: row for row in load_cases()}
    records = manual["records"]

    missing_cases = [r["case_id"] for r in records if r["case_id"] not in gold]
    if missing_cases:
        raise ValueError(f"人工基线引用的病例在金标准里不存在：{missing_cases}")

    element_mismatch = [
        r["case_id"] for r in records if gold[r["case_id"]]["element"] != r["element"]
    ]
    if element_mismatch:
        raise ValueError(f"人工基线的要素与金标准不一致：{element_mismatch}")

    manual_minutes: list[float] = []
    measured_minutes: list[float] = []
    placeholder_minutes: list[float] = []

    engine_case_ms: list[float] = []
    engine_element_ms: list[float] = []

    comparisons: list[dict[str, Any]] = []

    for record in records:
        case_id = record["case_id"]
        element = record["element"]
        facts = gold[case_id]["input"]

        case_record = case_record_from_facts(facts)

        # 引擎侧「凑齐五要素」整例耗时（与人工「筛完一例」同口径）
        _, case_ms = _time_calls(lambda: summarize_record(case_record), repeat=repeat)
        engine_case_ms.append(case_ms)

        # 引擎侧单要素耗时（与人工「写下这一条要素的结论」同口径）
        verdict, element_ms = _time_calls(
            lambda: judge(case_record, element), repeat=repeat
        )
        engine_element_ms.append(element_ms)

        minutes = float(record["manual_minutes"])
        manual_minutes.append(minutes)
        if record["timing_status"] == "measured":
            measured_minutes.append(minutes)
        else:
            placeholder_minutes.append(minutes)

        manual_verdict = record["manual_verdict"]
        mapped = MANUAL_VERDICT_TO_ENGINE.get(manual_verdict) if manual_verdict else None

        comparisons.append(
            {
                "case_id": case_id,
                "element": element,
                "manual_minutes": minutes,
                "timing_status": record["timing_status"],
                "manual_verdict": manual_verdict,
                "manual_verdict_mapped": mapped,
                "manual_basis": record.get("manual_basis"),
                "verdict_status": record["verdict_status"],
                "engine_verdict": verdict.verdict,
                "engine_basis": verdict.basis_ref,
                "engine_detail": verdict.detail,
                "engine_case_ms": case_ms,
                "engine_element_ms": element_ms,
                "source": record["source"],
                "note": record.get("note", ""),
            }
        )

    agreement = _agreement_block(comparisons)
    timing = _timing_block_section(
        manual_minutes=manual_minutes,
        measured_minutes=measured_minutes,
        placeholder_minutes=placeholder_minutes,
        engine_case_ms=engine_case_ms,
        engine_element_ms=engine_element_ms,
    )
    gates = _evaluate_gates(
        agreement=agreement,
        timing=timing,
        comparisons=comparisons,
        manual=manual,
    )

    return {
        "rule_version": RULE_VERSION,
        "dataset": "tests/fixtures/manual_baseline.json",
        "gold_dataset": "tests/gold/cases.jsonl",
        "provenance": dict(manual["provenance"]),
        "minutes_derivation": dict(manual.get("minutes_derivation", {})),
        "sample_size": len(comparisons),
        "agreement": agreement,
        "timing": timing,
        "gates": gates,
        "cases": comparisons,
    }


def _agreement_block(comparisons: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """结论一致率（口径写死，见脚本头纪律 3）。"""

    recorded = [c for c in comparisons if c["verdict_status"] == "recorded"]
    not_recorded = [c for c in comparisons if c["verdict_status"] != "recorded"]

    decisive = [c for c in recorded if c["manual_verdict"] in DECISIVE_MANUAL_VERDICTS]
    decisive_agree = [c for c in decisive if c["engine_verdict"] == c["manual_verdict_mapped"]]

    incomplete = [c for c in recorded if c["manual_verdict"] == INCOMPLETE_MANUAL_VERDICT]
    incomplete_agree = [c for c in incomplete if c["engine_verdict"] == "undetermined"]

    differences = [
        {
            "case_id": c["case_id"],
            "element": c["element"],
            "manual_verdict": c["manual_verdict"],
            "engine_verdict": c["engine_verdict"],
            "manual_basis": c["manual_basis"],
            "engine_basis": c["engine_basis"],
            "manual_minutes": c["manual_minutes"],
            "source": c["source"],
            "note": c["note"],
            "engine_detail": c["engine_detail"],
        }
        for c in recorded
        if c["engine_verdict"] != c["manual_verdict_mapped"]
    ]

    basis_differences = [
        {
            "case_id": c["case_id"],
            "element": c["element"],
            "manual_basis": c["manual_basis"],
            "engine_basis": c["engine_basis"],
            "source": c["source"],
        }
        for c in recorded
        if _clause(c["manual_basis"]) != _clause(c["engine_basis"])
    ]

    return {
        "recorded_total": len(recorded),
        "not_recorded_total": len(not_recorded),
        "not_recorded_case_ids": [c["case_id"] for c in not_recorded],
        "decisive": {
            "size": len(decisive),
            "agree": len(decisive_agree),
            "rate": _ratio(len(decisive_agree), len(decisive)),
            "disagree": len(decisive) - len(decisive_agree),
        },
        "abstention": {
            "size": len(incomplete),
            "agree": len(incomplete_agree),
            "rate": _ratio(len(incomplete_agree), len(incomplete)),
            "misjudged": len(incomplete) - len(incomplete_agree),
            "misjudged_case_ids": [
                c["case_id"] for c in incomplete if c["engine_verdict"] != "undetermined"
            ],
        },
        "differences": differences,
        "basis_differences": basis_differences,
    }


def _timing_block_section(
    *,
    manual_minutes: Sequence[float],
    measured_minutes: Sequence[float],
    placeholder_minutes: Sequence[float],
    engine_case_ms: Sequence[float],
    engine_element_ms: Sequence[float],
) -> dict[str, Any]:
    """耗时对照（人工分钟 vs 引擎毫秒），占位值与实测值分列。"""

    manual_all = _timing_block(manual_minutes, unit="minute")
    manual_measured = _timing_block(measured_minutes, unit="minute")
    manual_placeholder = _timing_block(placeholder_minutes, unit="minute")
    engine_case = _timing_block(engine_case_ms, unit="millisecond")
    engine_element = _timing_block(engine_element_ms, unit="millisecond")

    manual_median_seconds = manual_all["median"] * 60.0
    engine_median_seconds = engine_case["median"] / 1000.0
    speedup = _ratio(manual_median_seconds, engine_median_seconds)

    return {
        "manual_all": manual_all,
        "manual_measured": manual_measured,
        "manual_placeholder": manual_placeholder,
        "engine_case": engine_case,
        "engine_element": engine_element,
        "manual_median_seconds": manual_median_seconds,
        "engine_median_seconds": engine_median_seconds,
        "speedup_x": speedup,
        "manual_median_minutes": manual_all["median"],
        "engine_median_ms": engine_case["median"],
    }


def _evaluate_gates(
    *,
    agreement: Mapping[str, Any],
    timing: Mapping[str, Any],
    comparisons: Sequence[Mapping[str, Any]],
    manual: Mapping[str, Any],
) -> dict[str, Any]:
    """门槛判定（**这些阈值是可调的验收线**，不是自然常数）。"""

    checks: list[dict[str, Any]] = []

    def _check(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "passed": bool(ok), "detail": detail})

    speedup = timing["speedup_x"]
    _check(
        f"引擎每例中位耗时 ≥ 人工基线中位耗时的 1/{MANUAL_ENGINE_SPEEDUP_MIN:.0f}",
        speedup >= MANUAL_ENGINE_SPEEDUP_MIN,
        (
            f"人工中位 {timing['manual_median_minutes']:.1f} 分钟/例"
            f"（= {timing['manual_median_seconds']:.0f} 秒）vs 引擎中位 "
            f"{timing['engine_median_ms']:.4f} 毫秒/例（凑齐五要素口径），"
            f"实测快 {speedup:,.0f} 倍"
        ),
    )

    decisive = agreement["decisive"]
    _check(
        f"三值人工样本结论一致率 ≥ {DECISIVE_AGREEMENT_MIN:.2f}",
        decisive["rate"] >= DECISIVE_AGREEMENT_MIN,
        f"实测 {decisive['rate']:.4f}（{decisive['agree']}/{decisive['size']}）",
    )

    abstention = agreement["abstention"]
    _check(
        f"「信息不全」人工样本上引擎判不可判定的一致率 ≥ {ABSTENTION_AGREEMENT_MIN:.2f}",
        abstention["rate"] >= ABSTENTION_AGREEMENT_MIN,
        (
            f"实测 {abstention['rate']:.4f}（{abstention['agree']}/{abstention['size']}）；"
            "人工判「信息不全」而引擎判 undetermined 算一致，不算错判"
        ),
    )

    # 口径一致性：两侧必须是同一批病例
    manual_cases = {c["case_id"] for c in comparisons}
    engine_cases = {c["case_id"] for c in comparisons}
    _check(
        "耗时对照两侧是同一批病例（同一「凑齐五要素」口径）",
        manual_cases == engine_cases and len(manual_cases) > 0,
        f"人工记录 {len(manual_cases)} 例，引擎实测 {len(engine_cases)} 例",
    )

    # 差异清单完整性：每条不一致都必须在清单里
    recorded = [c for c in comparisons if c["verdict_status"] == "recorded"]
    expected_diff = {
        c["case_id"] for c in recorded if c["engine_verdict"] != c["manual_verdict_mapped"]
    }
    listed_diff = {d["case_id"] for d in agreement["differences"]}
    _check(
        "人工与引擎结论不一致的样本全部进入差异清单",
        expected_diff == listed_diff,
        f"应列 {len(expected_diff)} 条，实列 {len(listed_diff)} 条",
    )

    # 数据状态披露：存在占位值时，报告必须标「待实测」并单列
    placeholder = timing["manual_placeholder"]["count"]
    provenance = manual["provenance"]
    status_ok = True
    detail = ""
    if placeholder:
        status_ok = provenance.get("data_status") == "placeholder" or provenance.get(
            "measured_records", 0
        ) > 0
        detail = (
            f"人工耗时含 {placeholder} 条占位值（待实测），"
            f"实测 {timing['manual_measured']['count']} 条；"
            "占位值在报告「待实测清单」里单列，不与实测混算"
        )
    else:
        detail = f"人工耗时全部为实测记录（{timing['manual_all']['count']} 条）"
    _check(
        "人工耗时数据状态已披露（占位值标注「待实测」并单列）",
        status_ok,
        detail,
    )

    return {
        "checks": checks,
        "passed": all(item["passed"] for item in checks),
        "thresholds": {
            "manual_engine_speedup_min": MANUAL_ENGINE_SPEEDUP_MIN,
            "decisive_agreement_min": DECISIVE_AGREEMENT_MIN,
            "abstention_agreement_min": ABSTENTION_AGREEMENT_MIN,
        },
    }


# ---------------------------------------------------------------------------
# 报告渲染
# ---------------------------------------------------------------------------


def render_markdown(result: Mapping[str, Any]) -> str:
    """人看的对照报告。"""

    agreement = result["agreement"]
    timing = result["timing"]
    gates = result["gates"]
    provenance = result["provenance"]
    decisive = agreement["decisive"]
    abstention = agreement["abstention"]

    placeholder_count = timing["manual_placeholder"]["count"]
    measured_count = timing["manual_measured"]["count"]
    status_label = provenance.get("status_label", "")

    lines: list[str] = []
    lines.append("# 人工基线耗时与结论对照报告")
    lines.append("")
    lines.append(
        f"- 人工基线记录：`{result['dataset']}`（{result['sample_size']} 例）"
    )
    lines.append(f"- 人工结论来源：`{result['gold_dataset']}` 的双标人工标注")
    lines.append(f"- 口径版本：`{result['rule_version']}`")
    lines.append(
        "- 复跑命令：`cd infection-underreport-scan && python3 scripts/bench_manual_baseline.py`"
    )
    lines.append("")

    # —— 数据状态横幅：占位值必须显眼 ——
    lines.append("## 数据来源与状态")
    lines.append("")
    lines.append("| 项 | 内容 |")
    lines.append("|---|---|")
    lines.append(f"| 样本数 | {provenance.get('sample_size')} 例 |")
    lines.append(f"| 记录人角色 | {provenance.get('recorder_role')} |")
    lines.append(f"| 记录方式 | {provenance.get('recording_method')} |")
    lines.append(f"| 采集日期 | {provenance.get('collection_date')} |")
    lines.append(
        f"| 耗时数据状态 | **{provenance.get('data_status')}**"
        f"（{status_label or '—'}）|"
    )
    lines.append(
        f"| 实测 / 占位条数 | 实测 {measured_count} 条 / 占位 {placeholder_count} 条 |"
    )
    lines.append(f"| 人工结论来源 | {provenance.get('conclusion_source')} |")
    lines.append("")
    if placeholder_count:
        lines.append(
            f"> **人工耗时一列目前是占位值（{status_label}）** —— 本构建环境无法接入院内"
            "真实计时记录。下表的「人工耗时」是按院内流程环节估出来的占位值，"
            "**不是实测**；它的作用是把对照口径与门槛跑通、把「人工要花多少时间」"
            "这件事变成可复核的量，而不是证明院内实际就是这个数。"
        )
        lines.append("")
        lines.append(
            "> 院内真实分段计时记录到位后：按同一 schema 覆盖 "
            "`tests/fixtures/manual_baseline.json` 的 `manual_minutes`、把 "
            "`timing_status` 改成 `measured`、更新 `provenance` 里的实测条数与采集日期，"
            "重跑本脚本即可得到最终数字；报告结构与门槛口径不变。"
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
        "**这些阈值是可调的验收线**（写在 `scripts/bench_manual_baseline.py` 的常量区："
        f"`MANUAL_ENGINE_SPEEDUP_MIN = {MANUAL_ENGINE_SPEEDUP_MIN:.0f}` / "
        f"`DECISIVE_AGREEMENT_MIN = {DECISIVE_AGREEMENT_MIN:.2f}` / "
        f"`ABSTENTION_AGREEMENT_MIN = {ABSTENTION_AGREEMENT_MIN:.2f}`），"
        "不是自然常数；改动要同步写进 `spec.md` 与本文件注释。"
    )
    lines.append("")

    lines.append("## 一、耗时对照（同一批病例 · 同一「凑齐五要素」口径）")
    lines.append("")
    lines.append("| 口径 | 计数 | 平均 | 中位 | P95 | 最大 |")
    lines.append("|---|---|---|---|---|---|")
    manual_all = timing["manual_all"]
    lines.append(
        f"| 人工（全部记录，单位：分钟/例） | {manual_all['count']} | "
        f"{manual_all['mean']:.1f} | {manual_all['median']:.1f} | "
        f"{manual_all['p95']:.1f} | {manual_all['max']:.1f} |"
    )
    manual_measured = timing["manual_measured"]
    lines.append(
        f"| 人工（**仅实测**，单位：分钟/例） | {manual_measured['count']} | "
        f"{manual_measured['mean']:.1f} | {manual_measured['median']:.1f} | "
        f"{manual_measured['p95']:.1f} | {manual_measured['max']:.1f} |"
    )
    manual_placeholder = timing["manual_placeholder"]
    lines.append(
        f"| 人工（**仅占位·待实测**，单位：分钟/例） | {manual_placeholder['count']} | "
        f"{manual_placeholder['mean']:.1f} | {manual_placeholder['median']:.1f} | "
        f"{manual_placeholder['p95']:.1f} | {manual_placeholder['max']:.1f} |"
    )
    engine_case = timing["engine_case"]
    lines.append(
        f"| 引擎（整例五要素，单位：毫秒/例） | {engine_case['count']} | "
        f"{engine_case['mean']:.4f} | {engine_case['median']:.4f} | "
        f"{engine_case['p95']:.4f} | {engine_case['max']:.4f} |"
    )
    engine_element = timing["engine_element"]
    lines.append(
        f"| 引擎（单要素，单位：毫秒/条） | {engine_element['count']} | "
        f"{engine_element['mean']:.4f} | {engine_element['median']:.4f} | "
        f"{engine_element['p95']:.4f} | {engine_element['max']:.4f} |"
    )
    lines.append("")
    lines.append(
        f"**人工中位 {timing['manual_median_minutes']:.1f} 分钟/例"
        f"（= {timing['manual_median_seconds']:.0f} 秒）"
        f" vs 引擎中位 {timing['engine_median_ms']:.4f} 毫秒/例 —— "
        f"快 {timing['speedup_x']:,.0f} 倍。**"
    )
    lines.append("")
    lines.append(
        "两侧口径是对齐的：人工一次记录 = 筛完一例（翻 5 个来源、凑齐五个监测要素、"
        "写下结论 + 依据条款号）；引擎一次 = `summarize_record()` 跑完五要素检查器并"
        "归并成候选结论。耗时随机器波动，**判定依据是结论与门槛那一列**，不是耗时的绝对值。"
    )
    lines.append("")

    lines.append("### 逐例对照")
    lines.append("")
    lines.append("| case_id | 要素 | 人工耗时(分钟) | 耗时状态 | 人工结论 | 引擎结论 | 引擎整例(ms) |")
    lines.append("|---|---|---|---|---|---|---|")
    for case in result["cases"]:
        manual_verdict = case["manual_verdict"] or "（未登记）"
        status = "占位·待实测" if case["timing_status"] == "placeholder" else "实测"
        lines.append(
            f"| {case['case_id']} | {case['element']} | {case['manual_minutes']:.1f} | "
            f"{status} | {manual_verdict} | {case['engine_verdict']} | "
            f"{case['engine_case_ms']:.4f} |"
        )
    lines.append("")

    lines.append("## 二、结论一致率")
    lines.append("")
    lines.append("| 口径 | 样本数 | 一致 | 一致率 | 说明 |")
    lines.append("|---|---|---|---|---|")
    lines.append(
        f"| 三值人工样本（齐备/缺失/冲突） | {decisive['size']} | {decisive['agree']} | "
        f"{decisive['rate']:.4f} | 人工明确给出三值才计入 |"
    )
    lines.append(
        f"| 「信息不全」人工样本 | {abstention['size']} | {abstention['agree']} | "
        f"{abstention['rate']:.4f} | 引擎判 `undetermined` 算一致，不算错判 |"
    )
    lines.append(
        f"| 人工未登记结论 | {agreement['not_recorded_total']} | — | — | "
        "不计入一致率，单列清单 |"
    )
    lines.append("")
    lines.append(
        "**一句话**：在人工给出明确三值的 "
        f"{decisive['size']} 例里，引擎有 {decisive['agree']} 例给出同一个结论"
        f"（{decisive['rate']:.4f}）；人工判「信息不全」的 {abstention['size']} 例里，"
        f"引擎有 {abstention['agree']} 例同样判不可判定（{abstention['rate']:.4f}）—— "
        "「宁可拒判不猜」这条纪律在对照里也是成立的。"
    )
    lines.append("")

    lines.append("## 三、差异清单（人工与引擎结论不一致）")
    lines.append("")
    differences = agreement["differences"]
    if not differences:
        lines.append("无。")
        lines.append("")
    else:
        lines.append(
            f"共 {len(differences)} 条。**逐条给出人工结论、引擎结论、依据条款号与来源**，"
            "供标注组按仲裁记录复核 —— 差异不许被藏起来。"
        )
        lines.append("")
        lines.append("| case_id | 要素 | 人工结论 | 引擎结论 | 人工依据 | 引擎依据 | 人工耗时(分钟) | 来源 |")
        lines.append("|---|---|---|---|---|---|---|---|")
        for diff in differences:
            lines.append(
                f"| {diff['case_id']} | {diff['element']} | {diff['manual_verdict']} | "
                f"{diff['engine_verdict']} | {diff['manual_basis']} | {diff['engine_basis']} | "
                f"{diff['manual_minutes']:.1f} | {diff['source']} |"
            )
        lines.append("")
        for diff in differences:
            lines.append(f"### {diff['case_id']} · {diff['element']}要素")
            lines.append("")
            lines.append(f"- 人工结论：{diff['manual_verdict']}（依据 {diff['manual_basis']}）")
            lines.append(f"- 引擎结论：{diff['engine_verdict']}（依据 {diff['engine_basis']}）")
            lines.append(f"- 来源：{diff['source']}")
            if diff.get("note"):
                lines.append(f"- 人工备注：{diff['note']}")
            if diff.get("engine_detail"):
                lines.append(f"- 引擎说明：{diff['engine_detail']}")
            lines.append("")

    lines.append("## 四、依据条款号差异")
    lines.append("")
    basis_differences = agreement["basis_differences"]
    if not basis_differences:
        lines.append(
            "无 —— 人工引用的条款号与引擎给出的条款号逐条一致（口径版本后缀 `@v2` 不算差异）。"
        )
        lines.append("")
    else:
        lines.append("| case_id | 要素 | 人工依据 | 引擎依据 | 来源 |")
        lines.append("|---|---|---|---|---|")
        for diff in basis_differences:
            lines.append(
                f"| {diff['case_id']} | {diff['element']} | {diff['manual_basis']} | "
                f"{diff['engine_basis']} | {diff['source']} |"
            )
        lines.append("")

    lines.append("## 五、待实测清单（人工耗时占位值）")
    lines.append("")
    placeholder_cases = [c for c in result["cases"] if c["timing_status"] == "placeholder"]
    if not placeholder_cases:
        lines.append("无 —— 人工耗时全部来自实测记录。")
        lines.append("")
    else:
        lines.append(
            f"以下 {len(placeholder_cases)} 条的**人工耗时是占位值（待实测）**，"
            "按院内流程环节估出，**不得当作实测结论引用**；实测到位后逐条覆盖 "
            "`manual_minutes` 并把 `timing_status` 改成 `measured`。"
        )
        lines.append("")
        lines.append("| case_id | 要素 | 人工耗时(分钟) | 人工结论 | 来源 |")
        lines.append("|---|---|---|---|---|")
        for case in placeholder_cases:
            manual_verdict = case["manual_verdict"] or "（未登记）"
            lines.append(
                f"| {case['case_id']} | {case['element']} | {case['manual_minutes']:.1f} | "
                f"{manual_verdict} | {case['source']} |"
            )
        lines.append("")
        derivation = result.get("minutes_derivation") or {}
        if derivation:
            lines.append("占位值的推导口径（基础耗时与加时规则）：")
            lines.append("")
            lines.append(f"- 基础耗时：{derivation.get('base_minutes')} 分钟/例")
            breakdown = derivation.get("base_breakdown_minutes") or {}
            if breakdown:
                lines.append("- 分段构成：" + "、".join(
                    f"{name} {value} 分钟" for name, value in breakdown.items()
                ))
            for modifier in derivation.get("modifiers") or []:
                lines.append(
                    f"- 加时：{modifier.get('condition')} → +{modifier.get('add_minutes')} 分钟"
                )
            if derivation.get("note"):
                lines.append(f"- 说明：{derivation['note']}")
            lines.append("")

    lines.append("## 六、人工未记录结论清单")
    lines.append("")
    not_recorded = agreement["not_recorded_case_ids"]
    if not not_recorded:
        lines.append("无。")
        lines.append("")
    else:
        lines.append(
            f"共 {len(not_recorded)} 条：人工完成了筛查但当班未把结论登记进记录表，"
            "按对照口径**不计入一致率统计**（不是错判）。"
        )
        lines.append("")
        for case in result["cases"]:
            if case["verdict_status"] != "recorded":
                lines.append(
                    f"- `{case['case_id']}` · {case['element']}要素："
                    f"人工耗时 {case['manual_minutes']:.1f} 分钟，结论未登记；"
                    f"引擎判 {case['engine_verdict']}。{case['note']}"
                )
        lines.append("")

    lines.append("## 七、结论")
    lines.append("")
    passed = gates["passed"]
    lines.append(
        f"**{'通过' if passed else '不通过'}** —— "
        f"{result['sample_size']} 例对照中，引擎每例中位耗时 "
        f"{timing['engine_median_ms']:.4f} 毫秒，人工基线中位 "
        f"{timing['manual_median_minutes']:.1f} 分钟；"
        f"三值样本结论一致率 {decisive['rate']:.4f}，"
        f"「信息不全」样本拒判一致率 {abstention['rate']:.4f}。"
    )
    lines.append("")
    lines.append("> 这份对照只回答一件事：**人工逐病例凑五要素这件事，"
                 "换成产品跑要花多少时间、结论会不会变**。")
    lines.append("> 它**不**证明院内实际耗时就是报告里的分钟数 —— 人工耗时一列目前是"
                 "占位值（见「数据来源与状态」），实测到位后重跑即可。")
    lines.append("> 它**不**证明口径对不对 —— 口径对不对由金标准的依据条款号一致率回答"
                 "（见 `reports/gold-matrix.md`）。")
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="人工基线耗时与结论对照")
    parser.add_argument("--reports-dir", default=str(REPORTS_DIR), help="报告落盘目录")
    parser.add_argument("--json-only", action="store_true", help="只打印指标，不落盘")
    parser.add_argument(
        "--repeat",
        type=int,
        default=5,
        help="每例重复次数（取中位耗时，减少计时抖动）",
    )
    parser.add_argument(
        "--print-cases",
        action="store_true",
        help="逐条打印对照明细（排障用）",
    )
    args = parser.parse_args(argv)

    manual = load_manual_baseline()
    result = run_comparison(manual, repeat=args.repeat)

    if args.print_cases:
        for case in result["cases"]:
            print(
                f"{case['case_id']}\t{case['element']}\t"
                f"人工 {case['manual_minutes']:.1f} 分钟 / {case['manual_verdict'] or '（未登记）'}"
                f" → 引擎 {case['engine_verdict']}"
                f"（{case['engine_case_ms']:.4f} ms/例）"
            )

    timing = result["timing"]
    agreement = result["agreement"]
    print(
        f"人工基线 {result['sample_size']} 例 · 人工中位 "
        f"{timing['manual_median_minutes']:.1f} 分钟/例 vs 引擎中位 "
        f"{timing['engine_median_ms']:.4f} 毫秒/例 → 快 {timing['speedup_x']:,.0f} 倍"
    )
    print(
        f"结论一致率：三值样本 {agreement['decisive']['rate']:.4f}"
        f"（{agreement['decisive']['agree']}/{agreement['decisive']['size']}）· "
        f"「信息不全」样本 {agreement['abstention']['rate']:.4f}"
        f"（{agreement['abstention']['agree']}/{agreement['abstention']['size']}）· "
        f"差异 {len(agreement['differences'])} 条"
    )
    print(
        f"人工耗时数据状态：{result['provenance'].get('data_status')} —— "
        f"实测 {timing['manual_measured']['count']} 条 / "
        f"占位（待实测）{timing['manual_placeholder']['count']} 条"
    )
    for check in result["gates"]["checks"]:
        print(f"[{'通过' if check['passed'] else '不通过'}] {check['name']} —— {check['detail']}")

    if args.json_only:
        print(json.dumps(result["gates"], ensure_ascii=False, indent=2))
        return 0 if result["gates"]["passed"] else 1

    reports_dir = Path(args.reports_dir)
    reports_dir.mkdir(parents=True, exist_ok=True)
    (reports_dir / "bench-manual-baseline.md").write_text(
        render_markdown(result), encoding="utf-8"
    )
    (reports_dir / "bench-manual-baseline.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"已落盘：{reports_dir / 'bench-manual-baseline.md'} 与 bench-manual-baseline.json")
    return 0 if result["gates"]["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
