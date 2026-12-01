#!/usr/bin/env python3
"""生成「口径变更影响分析」的可复现样例（报告 + 输入夹具）。

跑一次本脚本会得到：

* ``tests/fixtures/impact/new_table_v3.json`` —— v3 口径规则表规格（升版后的表）；
* ``tests/fixtures/impact/candidates_sample.jsonl`` —— 历史候选导出（含病例事实，
  供按新口径重算）；
* ``reports/rule-impact-example.md`` + ``reports/rule-impact-example.csv`` ——
  影响分析报告（由 ``python -m infection_scan.cli impact`` 产出）。

**升版示例改了哪三处口径**（都是院内细则，不改标准原文）：

1. **改** ``R14-CULTURE-SUS-EXPR``：药敏「为假」时的结论落点
   ``undetermined → missing``（院感科确认「药敏未回报 = 要素缺失」）；
2. **加** ``R23-HOUSE-SUSP-REPORT-DEADLINE``：药敏回报时限（新增细则）；
3. **删** ``R21-HOUSE-READMIT-SCOPE``：再入院是否纳入筛查范围（细则撤下）；
4. **改** ``R12-SUMMARY-PRIORITY`` 的**归并顺序**：
   ``冲突 > 缺失 > … → 缺失 > 冲突 > …`` —— 这一条会让**候选结论真的变**。

脚本零外网依赖，同一份代码跑两次产物逐字节一致。
"""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from infection_scan.checkers.impact import dependencies_of  # noqa: E402
from infection_scan.checkers.rule_spec import (  # noqa: E402
    RULE_R12_SUMMARY_PRIORITY,
    RULE_R13_CULTURE_CORE_EXPR,
    RULE_R14_CULTURE_SUSCEPTIBILITY_EXPR,
    RULE_R21_HOUSE_READMIT_SCOPE,
    RULES,
)
from infection_scan.checkers.rule_table import RULE_TABLE, RuleTable  # noqa: E402
from infection_scan.checkers.summary import summarize_record  # noqa: E402
from infection_scan.ingest.normalize import RawCaseContext, records_from_facts  # noqa: E402

FIXTURE_DIR = ROOT / "tests" / "fixtures" / "impact"
REPORT_DIR = ROOT / "reports"

#: v3 归并顺序（示例）：缺失优先于冲突。
V3_PRIORITY = "missing>conflict>undetermined>complete"


def build_v3_table() -> RuleTable:
    """按示例升版方案造一张 v3 口径表。"""

    changed = replace(
        RULE_R14_CULTURE_SUSCEPTIBILITY_EXPR,
        false_verdict="missing",
        title="药物敏感试验结果：为假时按院内细则判要素缺失（v3 调整）",
    )
    added = replace(
        RULE_R13_CULTURE_CORE_EXPR,
        rule_id="R23-HOUSE-SUSP-REPORT-DEADLINE",
        element="培养",
        title="【v3 新增】药敏回报时限（院内细则）",
        operator="药敏回报时限：送检后 N 日内回报，逾期判不可判定",
        expression="present(culture_send_date)",
        true_verdict="complete",
        false_verdict="undetermined",
    )
    rules = []
    for rule in RULES:
        if rule.rule_id == RULE_R21_HOUSE_READMIT_SCOPE.rule_id:
            continue  # 失效
        if rule.rule_id == RULE_R12_SUMMARY_PRIORITY.rule_id:
            rule = replace(rule, priority=V3_PRIORITY)
        if rule.rule_id == RULE_R14_CULTURE_SUSCEPTIBILITY_EXPR.rule_id:
            rule = changed
        rules.append(replace(rule, rule_version="v3"))
    rules.append(replace(added, rule_version="v3"))
    return RuleTable(version="v3", rules=tuple(rules))


#: 三条历史候选的病例事实（脱敏：住院号是不可逆占位串，无姓名 / 床号 / 身份证）。
CASES: list[dict] = [
    {
        "case_key": "",
        "period": "2026-02",
        "note": "体温同一时刻两处取值打架 + 诊断缺项 → 归并顺序一改结论就变",
        "facts": {
            "inpatient_no": "<INPATIENT_NO_A>",
            "inpatient_times": 1,
            "dept_code": "0301",
            "dept_name": "呼吸内科",
            "specimen_no": "<SPECIMEN_NO_0001>",
            "specimen_type": "痰液",
            "pathogen_name": "铜绿假单胞菌",
            "susceptibility": [{"drug": "头孢曲松", "result": "耐药"}],
            "culture_send_date": "2026-01-20",
            "culture_report_time": "2026-01-23T09:00:00",
            "diagnosis": [],
            "operation": [],
            "antibiotic_order": [],
            "temperature": [
                {"time": "2026-01-20 08:00", "value": 38.4},
                {"time": "2026-01-20 08:00", "value": 37.8},
            ],
            "source_views": ["LIS_培养视图", "HIS_诊断视图", "护理_体温视图"],
        },
    },
    {
        "case_key": "",
        "period": "2026-02",
        "note": "要素齐备的历史候选 → 依赖 R14，表达式细则改了但候选级结论不变",
        "facts": {
            "inpatient_no": "<INPATIENT_NO_B>",
            "inpatient_times": 1,
            "dept_code": "0301",
            "dept_name": "呼吸内科",
            "specimen_no": "<SPECIMEN_NO_0002>",
            "specimen_type": "痰液",
            "pathogen_name": "肺炎链球菌",
            "susceptibility": [{"drug": "青霉素", "result": "敏感"}],
            "culture_send_date": "2026-01-21",
            "culture_report_time": "2026-01-24T10:30:00",
            "diagnosis": [{"name": "肺炎", "code": "J18.9", "time": "2026-01-20"}],
            "operation": [],
            "antibiotic_order": [],
            "temperature": [{"time": "2026-01-21 08:00", "value": 38.6}],
            "source_views": ["LIS_培养视图", "HIS_诊断视图", "护理_体温视图"],
        },
    },
    {
        "case_key": "",
        "period": "2026-01",
        "note": "早期版本跑出的历史候选，依赖集合里没有本次改动的那几条口径 → 不受影响",
        "facts": {
            "inpatient_no": "<INPATIENT_NO_C>",
            "inpatient_times": 2,
            "dept_code": "0402",
            "dept_name": "骨科",
            "specimen_no": "<SPECIMEN_NO_0003>",
            "specimen_type": "伤口分泌物",
            "pathogen_name": "金黄色葡萄球菌",
            "susceptibility": [{"drug": "万古霉素", "result": "敏感"}],
            "culture_send_date": "2026-01-10",
            "culture_report_time": "2026-01-13T08:00:00",
            "diagnosis": [{"name": "骨折", "code": "S72.0", "time": "2026-01-08"}],
            "operation": [],
            "antibiotic_order": [],
            "temperature": [{"time": "2026-01-10 08:00", "value": 37.2}],
            "source_views": ["LIS_培养视图", "HIS_诊断视图"],
        },
    },
]


def build_records(secret: str) -> list:
    """按病例事实造出统一结构记录（走摄取层归一，主键 HMAC 派生）。"""

    records = []
    for case in CASES:
        facts = case["facts"]
        context = RawCaseContext(
            diagnosis=facts.get("diagnosis"),
            operation=facts.get("operation"),
            antibiotic_order=facts.get("antibiotic_order"),
            temperature=facts.get("temperature"),
            risk_factors=facts.get("risk_factors"),
            infection_relation=facts.get("infection_relation"),
            source_views=tuple(facts.get("source_views") or ()),
        )
        result = records_from_facts(
            [facts],
            case_key_secret=secret,
            contexts={(facts["inpatient_no"], int(facts["inpatient_times"])): context},
            keep_unbound=True,
        )
        if not result.records:
            raise SystemExit(f"病例事实没归一成记录：{facts['specimen_no']}")
        records.append(result.records[0])
    return records


def main() -> int:
    from infection_scan.config import Config

    config = Config.from_env()
    secret = config.case_key_secret

    FIXTURE_DIR.mkdir(parents=True, exist_ok=True)
    REPORT_DIR.mkdir(parents=True, exist_ok=True)

    # 1) 新口径表规格
    v3 = build_v3_table()
    new_table_path = FIXTURE_DIR / "new_table_v3.json"
    new_table_path.write_text(
        json.dumps(v3.as_spec(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    # 2) 历史候选导出（旧结论按**现行 v2 口径**实跑得出，不是手写）
    records = build_records(secret)
    lines: list[str] = []
    for case, record in zip(CASES, records):
        summary = summarize_record(record)
        rule_ids = dependencies_of(
            summary,
            extra_rule_ids=("R14-CULTURE-SUS-EXPR",),
        )
        if case["period"] == "2026-01":
            # 早期版本的历史候选：依赖集合里只有诊断口径，不含本次改动的几条
            rule_ids = ("R1-DIAGNOSIS",)
        payload = {
            "case_key": record.case_key,
            "period": case["period"],
            "rule_version": "v1" if case["period"] == "2026-01" else "v2",
            "verdict": summary.verdict.verdict,
            "basis_ref": summary.verdict.basis_ref,
            "rule_ids": list(rule_ids),
            "missing_elements": list(summary.missing_elements),
            "conflict_detail": list(summary.conflict_items),
            "facts": case["facts"],
        }
        lines.append(json.dumps(payload, ensure_ascii=False))
    candidates_path = FIXTURE_DIR / "candidates_sample.jsonl"
    candidates_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # 3) 跑影响分析（走 CLI，报告与命令同源）
    report_path = REPORT_DIR / "rule-impact-example.md"
    csv_path = REPORT_DIR / "rule-impact-example.csv"
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "infection_scan.cli",
            "impact",
            "--candidates",
            str(candidates_path),
            "--new-table",
            str(new_table_path),
            "--out",
            str(report_path),
            "--csv-out",
            str(csv_path),
            "--recompute",
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
    )
    sys.stdout.write(completed.stdout)
    sys.stderr.write(completed.stderr)
    if completed.returncode != 0:
        return completed.returncode

    # 报告前面补一段「这是什么 + 怎么复现」（正文仍是 CLI 原样产出）
    preamble = (
        "> **本报告是样例**：v3 口径表与三条历史候选都是本脚本造的示例输入，\n"
        "> 用来演示「升版后哪些历史候选结论会变」长什么样。\n"
        "> 复现命令：`python scripts/gen_rule_impact_example.py`\n"
        "> （等价命令：`python -m infection_scan.cli impact --candidates "
        "tests/fixtures/impact/candidates_sample.jsonl --new-table "
        "tests/fixtures/impact/new_table_v3.json --recompute`）\n"
        "> 候选主键为 HMAC 派生值，不含姓名 / 床号 / 身份证 / 原始住院号。\n\n"
    )
    report_text = report_path.read_text(encoding="utf-8")
    if not report_text.startswith("> **本报告是样例**"):
        report_path.write_text(preamble + report_text, encoding="utf-8")

    print(f"新口径表规格：{new_table_path}")
    print(f"历史候选导出：{candidates_path}")
    print(f"影响分析报告：{report_path}")
    print(f"受影响清单：{csv_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
