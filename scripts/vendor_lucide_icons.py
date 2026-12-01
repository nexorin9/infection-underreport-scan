#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把界面用到的 Lucide 图标固化为独立 SVG 文件，落到 web/static/vendor/lucide/。

来源：lucide-react 发行包内的图标节点数据（上游 https://github.com/lucide-icons/lucide ，
许可 ISC）。固化的 SVG 采用 Lucide 官方独立 SVG 模板：``stroke="currentColor"``、
``fill="none"``，**不含任何色值字面量** —— 图标颜色一律由界面令牌
（``--color-*``）决定，这样换主题时图标跟着换。

为什么不用 CDN：院内网通常出不去，页面引不到外部 CDN 就是一片空白图标；
为什么不用 emoji：emoji 当图标是「像 demo」的最强信号（基线第五节）。

用法：
    python3 scripts/vendor_lucide_icons.py --lucide-dir <lucide-react>/dist/esm/icons

产物已随仓提交；重跑本脚本只为扩图标集。
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = PROJECT_ROOT / "web" / "static" / "vendor" / "lucide"

# 界面用到的图标集：文件名 -> (用途分类, 用途说明)
ICON_SET: dict[str, tuple[str, str]] = {
    # 判定结论四值
    "circle-check": ("结论", "要素齐备（complete）"),
    "circle-alert": ("结论", "要素缺失（missing）"),
    "triangle-alert": ("结论", "来源冲突（conflict）"),
    "circle-help": ("结论", "不可判定（undetermined）"),
    "circle-dashed": ("结论", "尚未判定 / 未开始"),
    # 五要素
    "stethoscope": ("要素", "诊断要素"),
    "flask-conical": ("要素", "培养要素"),
    "scissors": ("要素", "手术要素"),
    "pill": ("要素", "抗菌药物要素"),
    "thermometer": ("要素", "体温要素"),
    # 候选状态
    "file-clock": ("状态", "候选草稿（draft）"),
    "badge-check": ("状态", "已确认（confirmed）"),
    "send": ("状态", "已上报（reported）"),
    "hourglass": ("状态", "写回失败待重投（pending）"),
    "x": ("状态", "已驳回（rejected）"),
    "undo-2": ("状态", "已撤回（withdrawn）"),
    "rotate-ccw": ("状态", "退回补录（returned）"),
    # 操作
    "check": ("操作", "确认"),
    "refresh-cw": ("操作", "重跑判定链"),
    "filter": ("操作", "筛选"),
    "search": ("操作", "搜索病例键"),
    "chevron-down": ("操作", "展开"),
    "chevron-right": ("操作", "折叠"),
    "download": ("操作", "导出台账 / 周报"),
    "loader-circle": ("操作", "加载中"),
    "loader": ("操作", "加载中（旧名别名）"),
    # 取数来源与依据
    "database": ("取数", "LIS / HIS 只读视图取数"),
    "folder-open": ("取数", "检验科文件投递取数"),
    "plug": ("取数", "集成平台正式接口取数"),
    "file-text": ("取数", "病原学回报文件"),
    "book-open": ("依据", "院内口径条款依据"),
    "external-link": ("依据", "打开条款原文"),
    "shield-check": ("依据", "合规与脱敏自检"),
    "history": ("依据", "判定链回放"),
    "file-check-2": ("依据", "上报字段规范"),
    "list-checks": ("视图", "候选清单"),
    "rows-3": ("视图", "表格视图"),
    "circle-x": ("视图", "空态 / 无结果"),
    "info": ("视图", "说明"),
    "clock": ("视图", "耗时"),
    "calendar-days": ("视图", "监测月份"),
    "building-2": ("视图", "科室"),
    "user-round": ("视图", "确认人"),
}

_ATTR_RE = re.compile(r"([A-Za-z][A-Za-z0-9_-]*)\s*:\s*(\"[^\"]*\"|'[^']*'|-?\d+(?:\.\d+)?)")
_ELEMENT_RE = re.compile(r"\[\s*\"([a-z0-9]+)\"\s*,\s*\{(.*?)\}\s*\]", re.S)
_ARRAY_RE = re.compile(r"createLucideIcon\(\s*\"[A-Za-z0-9]+\"\s*,\s*\[(.*)\]\s*\)", re.S)

SVG_TEMPLATE = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" width="24" height="24" '
    'fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" '
    'stroke-linejoin="round" aria-hidden="true" focusable="false">{body}</svg>\n'
)


def parse_icon(source: str) -> str:
    """从 lucide-react 的图标模块源码里取出 SVG 主体。"""
    match = _ARRAY_RE.search(source)
    if not match:
        raise ValueError("未找到 createLucideIcon(...) 调用，图标文件格式不符")
    body: list[str] = []
    for tag, raw_attrs in _ELEMENT_RE.findall(match.group(1)):
        attrs: list[str] = []
        for name, value in _ATTR_RE.findall(raw_attrs):
            if name == "key":
                continue
            value = value.strip("\"'")
            attrs.append(f'{name}="{value}"')
        body.append(f"<{tag} {' '.join(attrs)}/>")
    if not body:
        raise ValueError("图标节点为空")
    return SVG_TEMPLATE.format(body="".join(body))


def build_notice() -> str:
    lines = [
        "# 图标来源与许可",
        "",
        "- 图标库：Lucide（上游 https://github.com/lucide-icons/lucide），许可 **ISC**。",
        "- 固化方式：`scripts/vendor_lucide_icons.py` 从 lucide-react 发行包的图标节点数据",
        "  抽出路径，统一输出为独立 SVG（`viewBox=\"0 0 24 24\"`、`fill=\"none\"`、",
        "  `stroke=\"currentColor\"`）。",
        "- **SVG 内不含任何色值字面量**：图标颜色一律继承 `--color-*` 令牌，",
        "  换主题时图标跟随变色；页面样式统一用 `stroke: currentColor` 控制。",
        "- 图标尺寸随字号走（14 / 16 / 20），由 `--icon-size-*` 令牌控制。",
        "- emoji 不得作图标（基线第五节）。",
        "",
        "## 本次固化的图标",
        "",
        "| 文件 | 分类 | 用途 |",
        "|------|------|------|",
    ]
    for name, (group, usage) in sorted(ICON_SET.items(), key=lambda kv: (kv[1][0], kv[0])):
        lines.append(f"| `{name}.svg` | {group} | {usage} |")
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="固化 Lucide 图标为本地 SVG")
    parser.add_argument("--lucide-dir", required=True,
                        help="lucide-react 的 dist/esm/icons 目录")
    parser.add_argument("--out", default=str(OUT_DIR), help="输出目录")
    args = parser.parse_args(argv)

    src_dir = Path(args.lucide_dir)
    if not src_dir.is_dir():
        print(f"找不到图标源目录：{src_dir}", file=sys.stderr)
        return 2

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    written: list[str] = []
    for name in sorted(ICON_SET):
        src = src_dir / f"{name}.js"
        if not src.is_file():
            print(f"跳过（源包无此图标）：{name}", file=sys.stderr)
            continue
        try:
            svg = parse_icon(src.read_text(encoding="utf-8"))
        except ValueError as exc:
            print(f"解析失败 {name}：{exc}", file=sys.stderr)
            return 1
        (out_dir / f"{name}.svg").write_text(svg, encoding="utf-8")
        written.append(name)

    (out_dir / "NOTICE.md").write_text(build_notice(), encoding="utf-8")

    manifest = out_dir / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "library": "lucide",
                "license": "ISC",
                "viewBox": "0 0 24 24",
                "stroke": "currentColor",
                "icons": sorted(written),
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    print(f"已固化 {len(written)} 个图标到 {out_dir.relative_to(PROJECT_ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
