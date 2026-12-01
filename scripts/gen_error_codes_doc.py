#!/usr/bin/env python3
"""从稳定错误码注册表生成 ``docs/error-codes.md``。

**为什么要生成而不是手写**：错误码表要同时给三处用 —— 信息科排障手册、
界面告警文案（``error_codes.hint_for()``）、以及本文件。三处各写一份必然
漂移。因此本文件是**生成件**：真源在 ``src/infection_scan/error_codes.py``，
改动真源后重跑本脚本即可。

用法::

    python scripts/gen_error_codes_doc.py            # 写 docs/error-codes.md
    python scripts/gen_error_codes_doc.py --check     # 只校验是否已是最新（CI 用）
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from infection_scan.error_codes import (  # noqa: E402
    LAYER_JUDGMENT,
    LAYER_OPS,
    code_groups,
    registry,
)

DEFAULT_OUT = ROOT / "docs" / "error-codes.md"


def _cell(text: str) -> str:
    """表格单元格转义（竖线与换行）。"""

    return str(text).replace("|", "\\|").replace("\n", " ")


def render() -> str:
    """渲染整份错误码表。"""

    specs = registry()
    groups = code_groups()
    lines: list[str] = []

    lines.append("# 稳定错误码表")
    lines.append("")
    lines.append(
        "> 面向信息科与院感科：**出什么事了（错误码）· 在哪（载体）· "
        "院方当场能做的一步（处理动作）**。错误码是院内沟通用语，"
        "不随实现改名。"
    )
    lines.append("")
    lines.append(
        "本文件由 `scripts/gen_error_codes_doc.py` 从 "
        "`src/infection_scan/error_codes.py` 生成 —— 界面告警文案取的是同一份"
        "注册表（`error_codes.hint_for()`），因此**文档与界面不会各写一套**。"
    )
    lines.append("")
    lines.append("## 分层说明")
    lines.append("")
    lines.append("| 分层 | 管什么 | 出问题时找谁 |")
    lines.append("|---|---|---|")
    lines.append(
        f"| **{LAYER_OPS}** | 部署、配置、连通性、数据质量 | 信息科（改配置 / 改视图 / 改导出） |"
    )
    lines.append(
        f"| **{LAYER_JUDGMENT}** | 口径与判定（为什么这条候选判成那样） | 院感科（定口径）+ 产品维护方（修实现） |"
    )
    lines.append("")
    lines.append(
        "「判不出」也是码：证据不足时给 `*_UNDETERMINED` 一族的码，"
        "**绝不静默当成齐备**。"
    )
    lines.append("")

    # -- 运维与取数 ---------------------------------------------------------
    lines.append(f"## 一、{LAYER_OPS}错误码")
    lines.append("")
    lines.append(
        "逐条列出。**处理动作一列是院方当场能做的一步**，不是「请联系管理员」。"
    )
    lines.append("")
    lines.append("| 错误码 | 含义 | 触发条件 | 院方可执行的处理动作 |")
    lines.append("|---|---|---|---|")
    ops = sorted(
        (spec for spec in specs.values() if spec.layer == LAYER_OPS),
        key=lambda spec: spec.code,
    )
    for spec in ops:
        lines.append(
            f"| `{spec.code}` | {_cell(spec.meaning)} | {_cell(spec.trigger)} "
            f"| {_cell(spec.action)} |"
        )
    lines.append("")

    # -- 口径与判定 ---------------------------------------------------------
    lines.append(f"## 二、{LAYER_JUDGMENT}错误码")
    lines.append("")
    lines.append(
        "这一层**不是部署问题**，是「为什么这条候选没被判成齐备」。"
        "同一组共用一条触发条件与一条处理动作，逐码只给含义。"
    )
    lines.append("")
    for group in groups:
        lines.append(f"### {group.title}")
        lines.append("")
        lines.append(f"- **触发条件**：{group.trigger}")
        lines.append(f"- **处理动作**：{group.action}")
        lines.append("")
        lines.append("| 错误码 | 含义 |")
        lines.append("|---|---|")
        for code in group.codes:
            meaning = specs[code].meaning if code in specs else ""
            lines.append(f"| `{code}` | {_cell(meaning)} |")
        lines.append("")

    # -- 维护约定 -----------------------------------------------------------
    lines.append("## 三、维护约定")
    lines.append("")
    lines.append("| 约定 | 说明 |")
    lines.append("|---|---|")
    lines.append(
        "| 码不复用 | 一个码只表示一件事；含义变了就**加新码**，"
        "不要改老码的含义（老码可能被院方记在本子上） |"
    )
    lines.append(
        "| 动作要可执行 | 每条都要给院方当场能做的一步；写不出动作的码，"
        "多半说明这条失败还没想清楚 |"
    )
    lines.append(
        "| 判不出也给码 | 证据不足、来源不可区分、口径未声明 —— "
        "一律给码，不静默落成「齐备」 |"
    )
    lines.append(
        "| 加码的流程 | 在对应模块加错误码 → 在 `error_codes.py` 的 "
        "`_OPS_CURATED` 补「含义 / 触发条件」（处理动作优先复用该模块的 "
        "`HINTS`）→ 重跑 `python scripts/gen_error_codes_doc.py` |"
    )
    lines.append(
        "| 口径与判定层 | 各模块自己的 `*_ERROR_CODES` 字典写「含义」；"
        "`error_codes.py` 的 `_JUDGMENT_GROUPS` 写分组级的触发条件与处理动作 |"
    )
    lines.append("")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成稳定错误码表")
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="输出路径")
    parser.add_argument(
        "--check",
        action="store_true",
        help="只校验文档是否已是最新（不一致则退出码 1）",
    )
    args = parser.parse_args(argv)

    out = Path(args.out)
    content = render()

    if args.check:
        if not out.is_file():
            print(f"错误码表不存在：{out}", file=sys.stderr)
            return 1
        if out.read_text(encoding="utf-8") != content:
            print(
                f"错误码表与注册表不同步：{out}；"
                "请重跑 python scripts/gen_error_codes_doc.py",
                file=sys.stderr,
            )
            return 1
        print(f"错误码表已是最新：{out}")
        return 0

    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(content, encoding="utf-8")
    print(f"错误码表已生成：{out}（{len(content)} 字符）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
