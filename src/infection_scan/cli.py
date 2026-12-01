"""命令行入口：运维与排障通道。

入口形态是**常驻服务 + 实时界面**（``python -m infection_scan.server``）；
CLI 只承担运维用途，本轮已实现 ``scan``（把检验科投递的病原学回报跑成带依据的
判定行）、``expr``（口径表达式体检与试算）、``rules``（口径规则表与待确认提示）、
``impact``（口径升版影响分析）、``replay``（按病例键回放判定链步骤与依据）、
``report``（周报）、``cluster``（科室 × 病原体聚集信号）、
``doctor``（部署自检：配置与连通性一项项体检，只做只读探测）、
``audit``（产出件安全审计：扫描台账导出 / 步骤账 / 周报里的可识别明细）；
``export`` 子命令在对应任务接入。

``scan`` 支持四种投递形态：

* ``--sample <文件>`` —— 单份文件（xlsx / csv / .xls）
* ``--inbox <目录>`` —— 整个投递目录（检验科每天丢文件进来的地方，
  目录由 ``$infection_scan_inbox`` 指定）
* ``--api`` —— 院内集成平台 REST 接口（``$lis_base_url`` / ``$lis_token``）
* ``--hl7-dir <目录>`` —— 前置机落盘的 HL7 v2 ORU^R01 报文目录
"""

from __future__ import annotations

import argparse
import csv
import sys
from pathlib import Path
from typing import Sequence

from .checkers.rules import Verdict, check_culture_core
from .config import Config
from .diff.report import DEFAULT_WINDOW_MONTHS
from .ingest.api_adapter import ApiAdapter
from .ingest.failures import CarrierKind, FailureRegistry
from .ingest.file_adapter import FileAdapter
from .normalize import IngestIssue, read_culture_report_xlsx

DEFAULT_VERDICT_OUT = "out/verdicts.csv"
DEFAULT_PENDING_OUT = "out/pending_ingest.csv"


def _write_csv(path: Path, rows: list[dict[str, str]], fieldnames: Sequence[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # utf-8-sig：检验科与院感科用 Excel 直接双击打开不乱码
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(fieldnames))
        writer.writeheader()
        writer.writerows(rows)


def cmd_scan(args: argparse.Namespace) -> int:
    """把真实形态的病原学回报跑成带依据条款号的判定行。"""

    config = Config.from_env()
    secret = config.case_key_secret

    registry = FailureRegistry()
    if args.inbox:
        ingest = FileAdapter(config, inbox_dir=args.inbox).read()
        records = ingest.records
        issues: list[IngestIssue] = ingest.issues
        source_label = f"投递目录 {ingest.inbox}"
        source_views = list(ingest.source_views())
        header_desc = "；".join(
            f"{state.source} → {state.header_basis}"
            for state in ingest.file_states
            if state.header_basis
        )
        rejected = ingest.rejected_batch
        registry.collect_file(ingest)
    elif args.api:
        api = ApiAdapter(config, snapshot_dir=args.api_snapshot_dir).read()
        records = api.records
        issues = api.issues
        source_label = f"集成平台 REST（{api.source}）"
        source_views = list(api.source_views())
        header_desc = (
            f"已取页：{'、'.join(str(p) for p in api.pages_fetched) or '无'}；"
            f"待补取页：{'、'.join(str(p) for p in api.missing_pages) or '无'}；"
            f"幂等去重：{api.duplicate_messages} 条"
        )
        rejected = api.rejected_batch
        registry.collect_api(api)
    elif args.hl7_dir:
        hl7 = ApiAdapter(config).read_hl7_dir(args.hl7_dir)
        records = hl7.records
        issues = hl7.issues
        source_label = f"HL7 落盘目录 {args.hl7_dir}"
        source_views = list(hl7.source_views())
        header_desc = f"报文条数：{len(records)} 条可入库"
        rejected = hl7.rejected_batch
        registry.collect_api(hl7)
    else:
        single = read_culture_report_xlsx(args.sample, case_key_secret=secret)
        records = single.records
        issues = single.issues
        source_label = single.source
        source_views = [f"文件投递:{single.source}"]
        header_desc = f"表头行：第 {single.header_row} 行"
        rejected = single.rejected_batch
        registry.extend(
            single.issues,
            carrier_kind=CarrierKind.FILE,
            carrier=single.source,
            rejected_batch=rejected,
        )

    verdicts: list[Verdict] = []
    for record in records:
        verdicts.append(check_culture_core(record, source_views=source_views))

    out_path = Path(args.out)
    _write_csv(
        out_path,
        [v.as_row() for v in verdicts],
        [
            "case_key",
            "element",
            "verdict",
            "basis_ref",
            "source_views",
            "duration_ms",
            "detail",
            "expected_missing_elements",
            "conflict_detail",
            "rule_id",
            "rule_version",
        ],
    )

    pending_out = Path(args.pending_out) if args.pending_out else out_path.with_name("pending_ingest.csv")
    pending_rows = registry.rows()
    if pending_rows:
        registry.write_csv(pending_out)

    by_verdict: dict[str, int] = {}
    for verdict in verdicts:
        by_verdict[verdict.verdict] = by_verdict.get(verdict.verdict, 0) + 1

    print(f"来源：{source_label}")
    print(f"取数判定：{header_desc}")
    print(f"本批可用：{'否（整批拒收）' if rejected else '是'}")
    print(f"可用病例事实：{len(records)} 条；判定行：{len(verdicts)} 条 → {out_path}")
    if pending_rows:
        print(f"待人工处理：{len(pending_rows)} 条 → {pending_out}")
    for name in ("complete", "missing", "conflict", "undetermined"):
        if name in by_verdict:
            print(f"  {name}: {by_verdict[name]}")
    for issue in issues:
        location = f"第 {issue.row} 行" if issue.row else "文件级"
        print(f"  ! {issue.error_code} {location} {issue.column or ''} {issue.detail}")

    if rejected:
        print("整批拒收：列不齐或文件不可读，本批不进入判定链。", file=sys.stderr)
        return 2
    if not verdicts:
        print("没有任何可判定的病例事实。", file=sys.stderr)
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="infection-scan",
        description="医院感染监测漏报筛查系统 · 运维通道",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    scan = subparsers.add_parser("scan", help="把病原学回报文件跑成带依据的判定行")
    source = scan.add_mutually_exclusive_group(required=True)
    source.add_argument("--sample", help="检验科投递的病原学回报文件（xlsx / csv / .xls）")
    source.add_argument(
        "--inbox",
        help="投递目录（默认取环境变量 INFECTION_SCAN_INBOX）：扫描目录内全部投递文件",
    )
    source.add_argument(
        "--api",
        action="store_true",
        help="院内集成平台 REST 接口（凭据取环境变量 LIS_BASE_URL / LIS_TOKEN）",
    )
    source.add_argument(
        "--hl7-dir",
        help="前置机落盘的 HL7 v2 ORU^R01 报文目录（默认取环境变量 INFECTION_SCAN_HL7_INBOX）",
    )
    scan.add_argument(
        "--api-snapshot-dir",
        default=None,
        help="集成平台原始报文快照目录（留空不落快照；仅用于复现）",
    )
    scan.add_argument("--out", default=DEFAULT_VERDICT_OUT, help=f"判定行输出路径（默认 {DEFAULT_VERDICT_OUT}）")
    scan.add_argument(
        "--pending-out",
        default=None,
        help=f"待人工处理清单输出路径（默认与 --out 同目录的 {DEFAULT_PENDING_OUT}）",
    )
    scan.set_defaults(func=cmd_scan)

    expr = subparsers.add_parser(
        "expr",
        help="体检并试算一条院内口径表达式（受限求值沙箱）",
    )
    expr.add_argument("--expr", help="口径表达式（如 present(susceptibility) and size(susceptibility) > 0）")
    expr.add_argument(
        "--context",
        default=None,
        help="上下文 JSON 对象（字符串，或 @文件路径）",
    )
    expr.add_argument(
        "--context-file",
        default=None,
        help="上下文 JSON 文件路径",
    )
    expr.add_argument(
        "--case-file",
        default=None,
        help="病例事实 JSONL 文件（配合 --case-id 取一条作上下文）",
    )
    expr.add_argument("--case-id", default=None, help="病例事实的编号（如 CORPUS-0001）")
    expr.add_argument(
        "--check-only",
        action="store_true",
        help="只做静态体检，不求值",
    )
    expr.add_argument(
        "--list-functions",
        action="store_true",
        help="列出口径表达式可调用的函数",
    )
    expr.add_argument(
        "--list-samples",
        action="store_true",
        help="列出示例口径表达式",
    )
    expr.set_defaults(func=cmd_expr)

    rules = subparsers.add_parser(
        "rules",
        help="查看现行院内口径规则表（含待院感科确认的条目）",
    )
    rules.add_argument(
        "--as-of",
        default="",
        help="按哪一天判定生效期（默认今天，格式 YYYY-MM-DD）",
    )
    rules.add_argument(
        "--pending-only",
        action="store_true",
        help="只看待院感科确认的条目",
    )
    rules.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="以机读 JSON 输出（界面「口径表」页用这份）",
    )
    rules.set_defaults(func=cmd_rules)

    impact = subparsers.add_parser(
        "impact",
        help="口径升版影响分析：哪些历史候选结论会变",
    )
    impact.add_argument(
        "--candidates",
        required=True,
        help="历史候选 JSONL 文件（每行一条候选，含 case_key / verdict / rule_ids）",
    )
    impact.add_argument(
        "--new-table",
        required=True,
        help="新口径规则表规格 JSON（version + rules[]）",
    )
    impact.add_argument(
        "--out",
        default="reports/rule-impact.md",
        help="影响分析报告输出路径（默认 reports/rule-impact.md）",
    )
    impact.add_argument(
        "--csv-out",
        default=None,
        help="受影响候选清单 CSV 输出路径（默认与 --out 同目录的 rule-impact.csv）",
    )
    impact.add_argument(
        "--recompute",
        action="store_true",
        help="按新口径重算受影响候选（候选行需带 facts 字段）",
    )
    impact.set_defaults(func=cmd_impact)

    replay = subparsers.add_parser(
        "replay",
        help="按病例键回放判定链：当时怎么判的、依据哪一条款",
    )
    replay.add_argument(
        "--case-key",
        required=True,
        help="病例键（脱敏形态 <16 位十六进制>#<住院次数>）",
    )
    replay.add_argument(
        "--rule-version",
        default=None,
        help="只回放该口径版本下的步骤（默认取最新一次落账的版本）",
    )
    replay.add_argument(
        "--ledger",
        default=None,
        help="步骤账 JSONL 路径（默认取 $INFECTION_SCAN_STEPS_LEDGER）",
    )
    replay.add_argument(
        "--rerun-facts",
        default=None,
        help="按病例事实 JSONL 重投一次（新结论追加进步骤账；不落候选、不上报）",
    )
    replay.add_argument(
        "--json",
        action="store_true",
        help="输出机器可读的 JSON（默认人读逐行）",
    )
    replay.set_defaults(func=cmd_replay)

    report = subparsers.add_parser(
        "report",
        help="出周报：漏报率 + 科室感染谱 + 逐例回放入口（按监测月份分区查询）",
    )
    report.add_argument(
        "--records",
        required=True,
        help="候选台账 JSONL（每行一条监测记录：case_key / period / rule_version / status …）",
    )
    report.add_argument("--period", required=True, help="本期监测月份（YYYY-MM）")
    report.add_argument(
        "--rule-version",
        default=None,
        help="口径版本（默认取当前口径版本；跨版本混算会被拒）",
    )
    report.add_argument(
        "--census",
        default=None,
        help="同期住院患者总数 JSON（{\"2026-02\": 18}）—— 发病(例次)率的分母",
    )
    report.add_argument(
        "--census-from-view",
        action="store_true",
        help="从只读住院视图统计分母（分母绝不从候选表反推）",
    )
    report.add_argument(
        "--window-months",
        type=int,
        default=DEFAULT_WINDOW_MONTHS,
        help=f"分区查询窗口月数（默认 {DEFAULT_WINDOW_MONTHS}，一次覆盖连续 12 个月）",
    )
    report.add_argument(
        "--window-start",
        default=None,
        help="分区窗口起点监测月份（默认与 --period 相同）",
    )
    report.add_argument(
        "--out",
        default=None,
        help="周报 Markdown 落盘路径（默认 out/weekly-report-<period>.md）",
    )
    report.add_argument(
        "--csv-out",
        default=None,
        help="逐例清单 CSV 落盘路径（默认与周报同目录的 weekly-report-cases.csv）",
    )
    report.add_argument(
        "--html-out",
        default=None,
        help="周报 HTML 落盘路径（默认与周报同目录的 weekly-report.html）",
    )
    report.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="以机读 JSON 输出周报内容（默认人读摘要）",
    )
    report.set_defaults(func=cmd_report)

    cluster = subparsers.add_parser(
        "cluster",
        help="出聚集信号：科室 × 病原体滑动窗（只计数出信号，非暴发结论、不外发）",
    )
    cluster.add_argument(
        "--records",
        required=True,
        help=(
            "候选台账 JSONL（每行一条监测记录，需带观测日期："
            "observed_on / culture_send_date / infection_date / report_date）"
        ),
    )
    cluster.add_argument("--period", required=True, help="本期监测月份（YYYY-MM）")
    cluster.add_argument(
        "--rule-version",
        default=None,
        help="口径版本（默认取当前口径版本；跨版本混算会被拒）",
    )
    cluster.add_argument(
        "--window-days",
        type=int,
        default=None,
        help="滑动窗长度（天）；缺省取口径规则表里的值（待院感科确认）",
    )
    cluster.add_argument(
        "--threshold",
        type=int,
        default=None,
        help="窗口内例次数阈值；缺省取口径规则表里的值（待院感科确认）",
    )
    cluster.add_argument(
        "--exclusive",
        action="store_true",
        help="阈值按「严格大于」判定（默认「大于等于」）",
    )
    cluster.add_argument(
        "--out",
        default=None,
        help="聚集信号 Markdown 落盘路径（默认 reports/cluster-signals-<period>.md）",
    )
    cluster.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="以机读 JSON 输出聚集信号（默认人读摘要）",
    )
    cluster.set_defaults(func=cmd_cluster)

    doctor = subparsers.add_parser(
        "doctor",
        help="部署自检：配置与连通性一项项体检（只做只读探测，不外发写请求）",
    )
    doctor.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="以机读 JSON 输出体检结果（巡检脚本用）",
    )
    doctor.add_argument(
        "--strict",
        action="store_true",
        help="告警项也算失败（退出码非零）；默认只有失败项才非零",
    )
    doctor.set_defaults(func=cmd_doctor)

    audit = subparsers.add_parser(
        "audit",
        help="产出件安全审计：扫描台账导出 / 步骤账 / 周报里的可识别明细（命中即非零退出码）",
    )
    audit.add_argument(
        "--targets",
        nargs="+",
        default=None,
        help="要扫的目录或文件（默认取黑名单登记的产出件目录）",
    )
    audit.add_argument(
        "--denylist",
        default=None,
        help="PII 黑名单路径（默认随包那份；也可用 $INFECTION_SCAN_PII_DENYLIST）",
    )
    audit.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="以机读 JSON 输出命中明细（CI 与看板用）",
    )
    audit.set_defaults(func=cmd_audit)
    return parser


def _load_context(args: argparse.Namespace) -> dict:
    """按 ``--context`` / ``--context-file`` / ``--case-file`` 取上下文。"""

    import json

    if args.context_file:
        return json.loads(Path(args.context_file).read_text(encoding="utf-8"))
    if args.context:
        raw = args.context
        if raw.startswith("@"):
            return json.loads(Path(raw[1:]).read_text(encoding="utf-8"))
        return json.loads(raw)
    if args.case_file:
        with Path(args.case_file).open(encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                row = json.loads(line)
                if args.case_id and row.get("corpus_case_id") != args.case_id:
                    continue
                context = row.get("input", row)
                if args.case_id:
                    return context
                # 未指定编号时取第一条，并在输出里说明取的是哪条
                print(f"（未指定 --case-id，取第一条：{row.get('corpus_case_id')}）")
                return context
        raise SystemExit(f"病例事实文件里没有找到 {args.case_id!r}")
    return {}


def cmd_expr(args: argparse.Namespace) -> int:
    """``expr`` 子命令：体检 + 试算一条口径表达式。

    **被拒时退出码 2**：口径表达式被拒不是「跑完了」，是一条都没判出来。
    绝不能因为「表达式求值失败」就回一个 0 或者一个 ``False``。
    """

    from .checkers.sandbox import (
        EXPRESSION_SAMPLES,
        STANDARD_FUNCTIONS,
        ExpressionSandbox,
    )

    if args.list_functions:
        print("口径表达式可调用的函数：")
        for entry in STANDARD_FUNCTIONS.describe():
            print(
                f"  {entry['name']}({entry['min_args']}–{entry['max_args']} 个参数)："
                f"{entry['description']}"
            )
        return 0

    if args.list_samples:
        print("示例口径表达式：")
        for sample in EXPRESSION_SAMPLES:
            print(f"  [{sample.key}] {sample.element} · {sample.basis_ref}")
            print(f"    {sample.expression}")
            print(f"    {sample.description}")
        return 0

    if not args.expr:
        print("需要 --expr（或用 --list-functions / --list-samples 看可用口径与函数）。", file=sys.stderr)
        return 2

    sandbox = ExpressionSandbox()
    context = _load_context(args)
    issues = sandbox.validate(args.expr, known_names=context.keys())
    print("口径表达式体检")
    print(f"  表达式：{args.expr}")
    if issues:
        print(f"  体检：未通过（{len(issues)} 项问题）")
        for issue in issues:
            print(f"  ! {issue.code} {issue.reason}")
        print("口径表达式被拒：不进入判定链，也不产出「否」的结论。", file=sys.stderr)
        return 2
    print("  体检：通过（0 项问题）")

    if args.check_only:
        return 0

    outcome = sandbox.try_evaluate(args.expr, context)
    if not outcome.ok:
        print(f"  求值：被拒（{outcome.error_code}）")
        print(f"  原因：{outcome.reason}")
        print("口径表达式被拒：不进入判定链，也不产出「否」的结论。", file=sys.stderr)
        return 2
    print(f"  求值：{outcome.value}")
    print(
        f"  步数：{outcome.steps_used}  操作数：{outcome.operands_used}  "
        f"耗时：{outcome.duration_ms:.2f}ms"
    )
    return 0



def cmd_rules(args: argparse.Namespace) -> int:
    """``rules`` 子命令：查看现行口径规则表。

    院感科想知道「现在用的是哪套口径、哪几条还没定」，信息科想知道「口径升版
    后幂等键会怎么变」，都看这一屏。**待院方确认的条目单独标出来** —— 它们
    不参与正式判定，系统不会在细则未定时替院方认领事实。
    """

    import json

    from .checkers.rule_table import RULE_TABLE

    table = RULE_TABLE
    as_of = args.as_of
    pending = table.pending_rules(as_of)
    active = table.active_rules(as_of)

    if args.as_json:
        spec = table.as_spec()
        spec["pending_rule_ids"] = [rule.rule_id for rule in pending]
        spec["active_rule_ids"] = [rule.rule_id for rule in active]
        print(json.dumps(spec, ensure_ascii=False, indent=2))
        return 0

    print(f"院内口径规则表（口径版本 {table.version}）")
    print(f"  生效条目：{len(active)} 条｜待院感科确认：{len(pending)} 条")
    print()

    if args.pending_only:
        rows = list(pending)
    else:
        rows = list(active)

    for rule in rows:
        state = "现行" if rule.confirmed else "待院感科确认"
        window = rule.effective_from or "（不限）"
        if rule.effective_to:
            window += f" ~ {rule.effective_to}"
        print(f"  [{state}] {rule.rule_id}（{rule.element}）")
        print(f"    {rule.title}")
        print(f"    依据：{rule.basis_ref}@{rule.rule_version}｜生效：{window}")
        if rule.expression:
            print(f"    口径表达式：{rule.expression}")
            print(
                f"    结论映射：成立 → {rule.true_verdict}｜不成立 → {rule.false_verdict}"
            )
        else:
            print("    口径表达式：（无，判定算子在要素检查器代码里）")
        print()

    if pending:
        print("待院感科确认的口径（不参与正式判定，只在界面提示）：")
        for rule in pending:
            print(f"  - {rule.rule_id}：{rule.operator}")
        print("  填写指引见 docs/rules.md。")
    return 0


def cmd_impact(args: argparse.Namespace) -> int:
    """``impact`` 子命令：口径升版影响分析（**预演模式**，不落库）。

    院感科改了一条院内口径细则后要问的是「**上一批历史候选里哪几条会变**」——
    不是「把全院重跑一遍然后自己看」。本命令读一份历史候选导出与一份新口径规则
    表规格，给出规则差集与受影响的候选清单（逐条带旧结论 / 新结论 / 变化原因）。

    **默认只算不落库**：台账（任务 id 39 的 SQLite 存储层）落地前，这里只出报告；
    落库须经库接口显式开关并记录操作人（见 ``checkers/impact.py``）。
    """

    import json

    from .checkers.impact import (
        HistoricalCandidate,
        ImpactError,
        analyze_impact,
        rule_table_from_spec,
    )
    from .checkers.rule_table import RULE_TABLE

    new_table_path = Path(args.new_table)
    candidates_path = Path(args.candidates)
    if not new_table_path.is_file():
        print(f"新口径规则表规格文件不存在：{new_table_path}", file=sys.stderr)
        return 2
    if not candidates_path.is_file():
        print(f"历史候选文件不存在：{candidates_path}", file=sys.stderr)
        return 2

    try:
        new_table = rule_table_from_spec(
            json.loads(new_table_path.read_text(encoding="utf-8"))
        )
    except (ImpactError, json.JSONDecodeError) as exc:
        print(f"新口径规则表规格读不出来：{exc}", file=sys.stderr)
        return 2

    config = Config.from_env()
    candidates: list[HistoricalCandidate] = []
    records_by_case: dict[str, object] = {}
    with candidates_path.open(encoding="utf-8") as handle:
        for line_no, line in enumerate(handle, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as exc:
                print(f"第 {line_no} 行不是合法 JSON：{exc}", file=sys.stderr)
                return 2
            rule_ids = row.get("rule_ids") or []
            if isinstance(rule_ids, str):
                rule_ids = [item for item in rule_ids.split(";") if item]
            candidates.append(
                HistoricalCandidate(
                    case_key=str(row.get("case_key") or ""),
                    period=str(row.get("period") or ""),
                    rule_version=str(row.get("rule_version") or ""),
                    verdict=str(row.get("verdict") or ""),
                    basis_ref=str(row.get("basis_ref") or ""),
                    rule_ids=tuple(str(item) for item in rule_ids),
                    missing_elements=tuple(
                        str(item)
                        for item in (
                            row.get("missing_elements")
                            if isinstance(row.get("missing_elements"), list)
                            else []
                        )
                    ),
                )
            )
            facts = row.get("facts")
            if isinstance(facts, dict) and facts:
                from .ingest.normalize import RawCaseContext, records_from_facts

                inpatient_no = str(facts.get("inpatient_no") or "").strip()
                try:
                    inpatient_times = int(facts.get("inpatient_times") or 1)
                except (TypeError, ValueError):
                    inpatient_times = 1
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
                    case_key_secret=config.case_key_secret,
                    contexts={(inpatient_no, inpatient_times): context},
                    keep_unbound=True,
                )
                if result.records:
                    records_by_case[str(row.get("case_key") or "")] = result.records[0]

    recompute = None
    if args.recompute:
        from .checkers.impact import recompute_from_record

        def recompute(candidate, table):  # noqa: ANN001 - 局部回调
            record = records_by_case.get(candidate.case_key)
            if record is None:
                raise ImpactError(
                    f"候选 {candidate.case_key} 缺少病例事实（facts 字段），无法按新口径重算",
                    "IMPACT_RECORD_MISSING",
                )
            return recompute_from_record(
                HistoricalCandidate(
                    case_key=candidate.case_key,
                    period=candidate.period,
                    rule_version=candidate.rule_version,
                    verdict=candidate.verdict,
                    basis_ref=candidate.basis_ref,
                    rule_ids=candidate.rule_ids,
                    record=record,  # type: ignore[arg-type]
                ),
                table,
            )

    try:
        report = analyze_impact(
            old_table=RULE_TABLE,
            new_table=new_table,
            candidates=candidates,
            recompute=recompute,
        )
    except ImpactError as exc:
        print(f"影响分析未完成（{exc.code}）：{exc}", file=sys.stderr)
        return 2

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(report.as_markdown(), encoding="utf-8")

    csv_out = (
        Path(args.csv_out)
        if args.csv_out
        else out_path.with_name("rule-impact.csv")
    )
    rows = report.as_rows()
    fieldnames = [
        "case_key",
        "period",
        "old_rule_version",
        "old_verdict",
        "new_verdict",
        "recomputed",
        "verdict_changed",
        "changed_rule_ids",
        "old_basis_ref",
        "new_basis_ref",
        "missing_elements",
        "conflict_detail",
        "source_views",
        "reason",
    ]
    if rows:
        _write_csv(csv_out, rows, fieldnames)

    print(f"口径变更影响分析（{report.diff.from_version} → {report.diff.to_version}）")
    print(f"  规则差集：{report.diff.describe()}")
    print(
        f"  历史候选：{report.total_candidates} 条；受影响 {len(report.impacted)} 条；"
        f"不受影响 {report.unaffected_count} 条"
    )
    print(
        f"  结论已变：{report.changed_verdict_count()} 条；"
        f"待重算：{report.pending_rerun_count()} 条"
    )
    print("  模式：预演（只算不落库）")
    print(f"  报告：{out_path}")
    if rows:
        print(f"  受影响清单：{csv_out}")
    return 0


def cmd_replay(args: argparse.Namespace) -> int:
    """``replay`` 子命令：按病例键回放判定链的步骤序列。

    院感科在候选列表里点开一条历史候选，要能看清它**当时**怎么判的：每一步
    判成什么、依据哪一条款、读了哪几张表、这一步花了多久。

    **回放是只读的**：不写台账、不改候选状态、不触发上报——「点开看看」不能
    变成「又上报了一遍」。真要重跑一遍，用 ``--rerun-facts`` 显式要求：新结论
    **追加**进步骤账（旧口径版本的旧结论原样留着，可并排比），但**不落候选、
    不登记上报意向**（那是确认门那一侧的事）。
    """

    import json

    from .chain.replay import ChainReplayer, ReplayError
    from .chain.steps import StepLedger, StepLedgerError

    config = Config.from_env()
    ledger_path = Path(args.ledger or config.infection_scan_steps_ledger)

    if not ledger_path.is_file():
        print(
            f"步骤账文件不存在：{ledger_path}；先跑判定链让步骤账落盘，"
            f"或用 --ledger 指定其它步骤账路径",
            file=sys.stderr,
        )
        return 2

    try:
        ledger = StepLedger.load_jsonl(ledger_path)
    except StepLedgerError as exc:
        print(f"步骤账读不出来：{exc}", file=sys.stderr)
        return 2

    replayer = ChainReplayer(ledger)

    try:
        if args.rerun_facts:
            trace = _rerun_from_facts(
                replayer,
                ledger,
                facts_path=Path(args.rerun_facts),
                case_key=args.case_key,
                rule_version=args.rule_version,
            )
        else:
            trace = replayer.replay(args.case_key, rule_version=args.rule_version)
    except ReplayError as exc:
        print(f"[{exc.code}] {exc}", file=sys.stderr)
        return 2

    if trace.written:
        # 重投产出的是**新一批**步骤账：必须落回步骤账文件，否则这一批只活在
        # 进程内存里——下一次回放读文件时看不到它，「只增不改」在文件层就断了。
        # append_jsonl 只写 seq 大于文件里已落盘最大 seq 的行，旧行不会被重写。
        ledger.append_jsonl(ledger_path)

    if args.json:
        print(json.dumps(trace.to_json(), ensure_ascii=False, indent=2))
        return 0

    mode = "重投（已追加新一批步骤账）" if trace.written else "回放（只读）"
    print(
        f"病例 {trace.case_key} · 口径 {trace.rule_version} · "
        f"{len(trace.steps)} 步 · 合计 {trace.total_duration_ms:.1f}ms · {mode}"
    )
    for line in trace.lines():
        print(f"  {line}")
    if not trace.steps:
        print("  （该口径版本下没有留痕）")
    return 0


def _rerun_from_facts(
    replayer: ChainReplayer,
    ledger: StepLedger,
    *,
    facts_path: Path,
    case_key: str,
    rule_version: str | None,
) -> object:
    """按病例事实 JSONL 重投一次（返回 :class:`ReplayTrace`）。

    事实文件的每行形如 ``{"corpus_case_id": ..., "input": {...}}``（与
    ``tests/samples/语料_病例事实.jsonl`` 同形）；``input`` 里没有直接给
    ``case_key`` 的，用配置的 HMAC 密钥派生后与目标病例键比对。
    """

    import json

    from .chain.replay import ReplayError
    from .ingest.normalize import records_from_facts

    if not facts_path.is_file():
        raise ReplayError(f"病例事实文件不存在：{facts_path}", "REPLAY_RECORD_MISSING")

    config = Config.from_env()
    facts_rows: list[dict] = []
    with facts_path.open(encoding="utf-8") as handle:
        for line_no, raw in enumerate(handle, start=1):
            line = raw.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ReplayError(
                    f"病例事实文件第 {line_no} 行不是合法 JSON：{exc}",
                    "REPLAY_RECORD_MISSING",
                ) from exc
            facts = row.get("input", row)
            if isinstance(facts, dict):
                facts_rows.append(facts)

    if not facts_rows:
        raise ReplayError(
            f"病例事实文件里没有可用记录：{facts_path}", "REPLAY_RECORD_MISSING"
        )

    normalized = records_from_facts(facts_rows, case_key_secret=config.case_key_secret)
    for record in normalized.records:
        if record.case_key == case_key:
            return replayer.rerun(record, rule_version=rule_version)

    raise ReplayError(
        f"病例事实文件里没有病例 {case_key} 对应的记录"
        f"（读出 {len(normalized.records)} 条）",
        "REPLAY_RECORD_MISSING",
    )


def parse_arguments(argv: Sequence[str] | None = None) -> argparse.Namespace:
    return build_parser().parse_args(argv)


def cmd_report(args: argparse.Namespace) -> int:
    """``report`` 子命令：出周报（终端可读 + 可选 CSV / HTML 落盘）。

    **周报上的两个数必须能按公式复算出来** —— 本命令只调用复算层
    （``diff/metrics.py``），**不另算一套**。跨口径版本混算会被复算层拒绝
    （``MIXED_RULE_VERSION``），本命令**不兜底、不挑一版**：宁可不出稿，
    也不要一个算错的百分比。

    **必备字段缺任一 → 不出稿**（R9 · WS/T 312—2023 §5.6）。
    """

    import json

    from .checkers.verdict import RULE_VERSION
    from .diff.metrics import MetricsError
    from .diff.report import (
        ReportError,
        build_weekly_report,
        load_records,
    )

    try:
        records = load_records(Path(args.records))
        census = None
        if args.census_from_view:
            from .ingest.census import read_census

            census = read_census(Config.from_env())
        elif args.census:
            payload = json.loads(Path(args.census).read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                raise ReportError(
                    "住院患者数文件应是一个对象：{监测月份: 人数}",
                    "REPORT_LEDGER_INVALID",
                )
            from .diff.metrics import MappingInpatientCensus

            census = MappingInpatientCensus(
                {str(key): int(value) for key, value in payload.items()}
            )

        report = build_weekly_report(
            records,
            period=args.period,
            rule_version=args.rule_version or RULE_VERSION,
            census=census,
            window_months=int(args.window_months),
            window_start=args.window_start,
        )
    except (ReportError, MetricsError) as exc:
        print(f"[{exc.code}] {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - 运维入口：任何失败都带上下文返回
        print(f"[REPORT_INPUT_INVALID] {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    if args.as_json:
        print(json.dumps(report.as_json(), ensure_ascii=False, indent=2))
    else:
        _print_report_summary(report)

    out_path = (
        Path(args.out) if args.out else Path("out") / f"weekly-report-{report.period}.md"
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(report.as_markdown(), encoding="utf-8")
    csv_out = (
        Path(args.csv_out)
        if args.csv_out
        else out_path.with_name("weekly-report-cases.csv")
    )
    report.write_csv(csv_out)
    html_out = (
        Path(args.html_out) if args.html_out else out_path.with_name("weekly-report.html")
    )
    report.write_html(html_out)

    if not args.as_json:
        print()
        print(f"周报：{out_path}")
        print(f"逐例清单：{csv_out}")
        print(f"周报 HTML：{html_out}")
    return 0


def _print_report_summary(report) -> None:  # noqa: ANN001 - 打印用，类型在下方注解
    """终端可读的周报摘要（信息科 / 院感科直接看的形态）。"""

    print(f"医院感染监测周报（{report.period}）")
    print(
        f"  监测区间 {report.period_start} ~ {report.period_end}"
        f"｜口径版本 {report.rule_version}"
    )
    print(
        f"  分区窗口 {report.window_start} ~ {report.window_end}"
        f"（{report.window_months} 个月）"
    )
    print()
    for result in (report.underreport_rate, report.incidence_rate):
        if result is None:
            continue
        print(f"  {result.display()}")
        print(f"    {result.note}")
    print()
    print(
        f"  已确认感染病例数 {report.confirmed_case_count}"
        f"｜已确认例次数 {report.confirmed_episode_count}"
        f"｜已上报病例数 {report.reported_case_count}"
        f"｜已上报例次数 {report.reported_episode_count}"
    )
    print(
        f"  未确认候选 {report.unconfirmed_count} 条（不进分母）"
        f"｜科室感染谱 {len(report.dept_spectrum)} 个科室"
        f"｜逐例回放入口 {len(report.case_rows)} 条"
    )
    if report.dept_spectrum:
        print()
        print("  科室感染谱（按已确认例次排序）：")
        for row in report.dept_spectrum[:10]:
            pathogens = "、".join(
                f"{name} {count}" for name, count in sorted(row.pathogen_counts.items())
            ) or "—"
            print(
                f"    {row.label}：{row.confirmed_episode_count} 例次"
                f"（已上报 {row.reported_case_count} 例）｜{pathogens}"
            )
    if report.case_rows:
        print()
        print("  逐例回放入口（前 3 条）：")
        for row in report.case_rows[:3]:
            print(f"    {row.case_key} → {row.replay_command}")
    print()
    print(f"  {report.window_months} 个月分区（按 (年, 月) 排序）：")
    for partition in report.partitions:
        rate = (
            f"{partition.underreport_rate.value:.2f}%"
            if partition.underreport_rate is not None
            and partition.underreport_rate.is_applicable
            else "不适用"
        )
        print(
            f"    {partition.period}：记录 {partition.record_count} 条"
            f"｜已确认例次 {partition.confirmed_episode_count}"
            f"｜漏报率 {rate}"
            + (f"｜{partition.note}" if partition.note else "")
        )
    print()
    print(f"  出稿耗时 {report.duration_ms:.1f}ms")


def cmd_cluster(args: argparse.Namespace) -> int:
    """``cluster`` 子命令：出科室 × 病原体聚集信号。

    **只做计数与信号**：本命令**不下感染暴发结论**（依据 WS/T 312—2023 §2，
    暴发控制指向 WS/T 524，正文不在资产层），也**不外发** —— 暴发判定与处置
    按院内暴发处置流程走。

    **只统计已确认记录**：未经医师确认的候选不进聚集计数。
    """

    import json

    from .checkers.verdict import RULE_VERSION
    from .diff.cluster import (
        ClusterError,
        ClusterPolicy,
        detect_clusters,
        load_observations,
        render_cluster_markdown,
    )

    base_policy = ClusterPolicy.from_rule()
    policy = ClusterPolicy(
        window_days=(
            int(args.window_days)
            if args.window_days is not None
            else base_policy.window_days
        ),
        threshold=(
            int(args.threshold)
            if args.threshold is not None
            else base_policy.threshold
        ),
        threshold_inclusive=not bool(args.exclusive),
        basis_ref=base_policy.basis_ref,
        rule_id=base_policy.rule_id,
        rule_version=base_policy.rule_version,
        confirmed=base_policy.confirmed,
    )

    try:
        observations = load_observations(args.records)
        result = detect_clusters(
            observations,
            period=args.period,
            rule_version=args.rule_version or RULE_VERSION,
            policy=policy,
        )
    except ClusterError as exc:
        print(f"[{exc.code}] {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - 运维入口：任何失败都带上下文返回
        print(f"[CLUSTER_INPUT_INVALID] {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    if args.as_json:
        print(json.dumps(result.as_json(), ensure_ascii=False, indent=2))
    else:
        print(f"科室 × 病原体聚集信号（{result.period}）")
        print(
            f"  滑动窗 {policy.window_days} 天｜阈值 {policy.threshold_text}"
            f"｜口径版本 {result.rule_version}"
        )
        print(
            f"  本期观测 {result.observed_case_count} 例，"
            f"已确认 {result.confirmed_case_count} 例参与聚集计数"
        )
        if result.excluded_status_counts:
            excluded = "、".join(
                f"{status} {count} 条"
                for status, count in sorted(result.excluded_status_counts.items())
            )
            print(f"  未确认候选不计入：{excluded}")
        print()
        if result.signals:
            for signal in result.signals:
                print(f"  · {signal.display()}")
        else:
            print("  本期未发现达到阈值的聚集信号。")
        print()
        print("  聚集信号，非暴发结论；不外发，暴发处置按院内流程走。")

    out_path = (
        Path(args.out)
        if args.out
        else Path("out") / f"cluster-signals-{result.period}.md"
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(render_cluster_markdown(result), encoding="utf-8")

    if not args.as_json:
        print(f"聚集信号：{out_path}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_arguments(argv)
    return int(args.func(args))


def cmd_doctor(args: argparse.Namespace) -> int:
    """``doctor`` 子命令：部署自检。

    信息科接口岗排障的第一条命令：**配置齐不齐、连得通不通、视图还对不对**。
    每项给三态（``ok`` / ``warn`` / ``fail``）+ 稳定错误码 + 一句可操作建议；
    有失败项则退出码非零，巡检脚本据此判读。

    **体检只做只读探测**：数据库只取列元数据、接口只发 ``GET``、本地文件只查
    权限位；出站写回客户端的调用计数在体检前后取差值，必须为 0。
    """

    import json

    from .config import ConfigError
    from .doctor import run_doctor
    from .error_codes import hint_for
    from .logging import build_logger

    try:
        config = Config.from_env()
    except ConfigError as exc:
        print(f"[{exc.code}] {exc}", file=sys.stderr)
        if exc.hint:
            print(f"建议：{exc.hint}", file=sys.stderr)
        return 2

    logger = build_logger(config)
    report = run_doctor(config, logger=logger)

    if args.as_json:
        print(json.dumps(report.as_json(), ensure_ascii=False, indent=2))
    else:
        print(report.render())
        if logger.file_broken:
            print(
                f"注意：结构化日志写不进 {config.infection_scan_log}（目录不可写或无权限）",
                file=sys.stderr,
            )

    code = report.exit_code(strict=bool(args.strict))
    if code and report.failed:
        for check in report.failed:
            print(
                f"  ! {check.title}：{check.code} {check.detail} → {check.hint or hint_for(check.code)}",
                file=sys.stderr,
            )
    return code


def cmd_audit(args: argparse.Namespace) -> int:
    """``audit`` 子命令：产出件安全审计。

    **交出去之前先扫一遍**：台账导出、步骤账、周报、逐例清单、待人工处理清单、
    运行日志 —— 这些件要交给科里、交给院感监测系统、交给信息科排障。里面
    **不得含姓名 / 床号 / 身份证等可识别明细**，病例主键必须是 HMAC 派生的
    脱敏形态。

    **命中即失败**：退出码非零，并打印「文件名 + 行号 + 规则 + 掩码片段」。
    片段是掩码的 —— 报告本身也是一份产出件，报告里带出身份证号等于又泄漏一次。

    **只报告、不改产出件**：静默改值比静默丢字段更危险（改过的数据没人知道
    被改过）。修复是人的动作。
    """

    import json

    from .audit import load_denylist, scan_targets, summarize_findings
    from .error_codes import hint_for

    try:
        denylist = load_denylist(args.denylist)
    except (OSError, ValueError) as exc:
        print(f"PII 黑名单读不出：{exc}", file=sys.stderr)
        return 2

    targets = list(args.targets) if args.targets else list(denylist.artifact_targets)
    findings = scan_targets(targets, denylist, root=Path.cwd())

    if args.as_json:
        print(
            json.dumps(
                {
                    "denylist": denylist.source_path,
                    "targets": targets,
                    "summary": summarize_findings(findings),
                    "findings": [finding.as_dict() for finding in findings],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 1 if findings else 0

    print(f"扫描目标：{'、'.join(targets)}")
    if findings:
        print(f"命中 {len(findings)} 条：")
        for finding in findings:
            print(f"  {finding.message}")
            print(f"    → {hint_for(finding.code)}")
    else:
        print("0 命中：产出件未发现可识别明细，病例主键均为脱敏形态。")
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
