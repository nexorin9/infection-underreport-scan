#!/usr/bin/env python3
"""产出件 PII 扫描：台账导出 / 步骤账 / 周报 / CSV / 日志 / 报告。

**这个脚本干什么**：把要交出去的产出件扫一遍，按**两种口径**找可识别明细：

* **字段名口径** —— 键名 / 表头出现「姓名 / 床号 / 身份证 / 门诊号」等；
* **值形态口径** —— 值长得像 18 位身份证号或 11 位手机号。

顺带复核**病例主键形态**：产出件里的 ``case_key`` 必须是 HMAC 派生的
``<16 位十六进制>#<住院次数>``；像 case_key 但不是这个形态的（手写占位串、
长度不对的）一并报出来。

**命中即失败**：退出码非零，并打印「文件名 + 行号 + 规则 + 掩码片段」。
**片段是掩码的** —— 报告本身也是一份产出件，报告里带出身份证号等于又泄漏一次。

扫描器**只报告、不改产出件**：静默改值比静默丢字段更危险（改过的数据没人
知道被改过）。修复是人的动作。

用法::

    python3 scripts/scan_pii.py                     # 扫默认产出件目录
    python3 scripts/scan_pii.py --targets out reports
    python3 scripts/scan_pii.py --json              # 机读输出
    python3 scripts/scan_pii.py --quiet             # 只给退出码（CI 用）

退出码：``0`` 干净；``1`` 有命中；``2`` 黑名单 / 参数错误。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC = PROJECT_ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from infection_scan.audit import (  # noqa: E402
    AUDIT_ERROR_CODES,
    load_denylist,
    scan_targets,
    summarize_findings,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="产出件 PII 扫描（字段名 + 值形态两种口径）")
    parser.add_argument(
        "--targets",
        nargs="+",
        default=None,
        help="要扫的目录或文件（默认取黑名单里的 artifact_targets）",
    )
    parser.add_argument(
        "--denylist",
        default=None,
        help="PII 黑名单路径（默认随包那份；也可用 $INFECTION_SCAN_PII_DENYLIST）",
    )
    parser.add_argument("--json", dest="as_json", action="store_true", help="机读输出")
    parser.add_argument("--quiet", action="store_true", help="只给退出码，不打印明细")
    args = parser.parse_args(argv)

    try:
        denylist = load_denylist(args.denylist)
    except (OSError, ValueError) as exc:
        print(f"PII 黑名单读不出：{exc}", file=sys.stderr)
        return 2

    targets = list(args.targets) if args.targets else list(denylist.artifact_targets)
    findings = scan_targets(targets, denylist, root=PROJECT_ROOT)
    summary = summarize_findings(findings)

    if args.as_json:
        print(
            json.dumps(
                {
                    "denylist": denylist.source_path,
                    "targets": targets,
                    "summary": summary,
                    "findings": [finding.as_dict() for finding in findings],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 1 if findings else 0

    if not args.quiet:
        print(f"扫描目标：{'、'.join(targets)}")
        print(f"黑名单：{denylist.source_path}（schema {denylist.schema_version}）")
        if findings:
            print(f"命中 {len(findings)} 条：")
            for finding in findings:
                print(f"  {finding.message}")
            print("—— 规则说明 ——")
            for code, description in AUDIT_ERROR_CODES.items():
                print(f"  {code}: {description}")
        else:
            print("0 命中：产出件未发现可识别明细，病例主键均为脱敏形态。")

    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
