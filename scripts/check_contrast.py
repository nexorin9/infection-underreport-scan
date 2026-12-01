#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""配色对比度实测（任务 47 用）。

这是**开发期工具**，不是产品功能。它回答一个问题：

    浅色和深色两套色板里，文字压在背景上到底看不看得清？

**不靠眼睛，靠公式。** WCAG 2.x 的相对亮度与对比度：

    L = 0.2126·R + 0.7152·G + 0.0722·B        （R/G/B 先做线性化）
    ratio = (L_light + 0.05) / (L_dark + 0.05)

文字 ≥ 4.5:1（WCAG 1.4.3 AA），大号文字与非文本控件 ≥ 3:1（WCAG 1.4.11）。

深色那一套是 ``tokens.css`` 里 ``@media (prefers-color-scheme: dark)``
块的覆盖值 —— 脚本把两套分别解析，逐对实测，**任何一对不达标就退出码 1**。

用法::

    python scripts/check_contrast.py             # 打印实测表
    python scripts/check_contrast.py --json      # 机读输出
    python scripts/check_contrast.py --out docs/CONTRAST.md

退出码：0 = 全部达标；1 = 有不达标；2 = 环境问题。
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys
from typing import Any

PROJECT_ROOT = pathlib.Path(__file__).resolve().parent.parent
TOKENS_CSS = PROJECT_ROOT / "web" / "static" / "tokens.css"

_COMMENT_RE = re.compile(r"/\*.*?\*/", re.S)
_DECL_RE = re.compile(r"(--[a-z0-9-]+)\s*:\s*([^;{}]+);")
_VAR_REF_RE = re.compile(r"var\(\s*(--[a-z0-9-]+)\s*\)")

#: 文字压在背景上的配对 —— 与 ``tests/test_tokens_consistency.py`` 的浅色
#: 口径**逐条对齐**，深色板用同一批配对实测。
TEXT_PAIRS: list[tuple[str, str, str]] = [
    ("--color-text", "--color-surface", "正文 / 卡片底"),
    ("--color-text", "--color-page", "正文 / 页面底"),
    ("--color-text-secondary", "--color-surface", "辅助说明 / 卡片底"),
    ("--color-text-secondary", "--color-page", "辅助说明 / 页面底"),
    ("--color-on-primary", "--color-primary", "主按钮文字 / 主色实底"),
    ("--color-on-danger", "--color-danger", "危险按钮文字 / 危险实底"),
    ("--color-on-warning", "--color-warning", "警告按钮文字 / 警告实底"),
    ("--color-on-success", "--color-success", "成功按钮文字 / 成功实底"),
    ("--color-info", "--color-info-soft", "信息文字 / 信息浅底"),
    ("--color-danger", "--color-danger-soft", "危险文字 / 危险浅底"),
    ("--color-warning", "--color-warning-soft", "警告文字 / 警告浅底"),
    ("--color-success", "--color-success-soft", "成功文字 / 成功浅底"),
    ("--color-primary", "--color-primary-soft", "主色文字 / 主色浅底"),
    ("--color-text", "--color-surface-muted", "正文 / 次级面板底"),
    ("--color-text-secondary", "--color-surface-muted", "辅助说明 / 次级面板底"),
]

#: 非文本对比（WCAG 1.4.11）：焦点环、控件描边对相邻底色。
NON_TEXT_PAIRS: list[tuple[str, str, str]] = [
    ("--color-ring", "--color-page", "焦点环 / 页面底"),
    ("--color-ring", "--color-surface", "焦点环 / 卡片底"),
    ("--color-border-strong", "--color-surface", "控件描边 / 卡片底"),
    ("--color-border-strong", "--color-page", "控件描边 / 页面底"),
]

TEXT_THRESHOLD = 4.5
NON_TEXT_THRESHOLD = 3.0


def _resolve(name: str, decls: dict[str, str], _depth: int = 0) -> str:
    if _depth > 8:
        raise ValueError(f"令牌引用层数过深，可能成环：{name}")
    value = decls.get(name)
    if value is None:
        raise KeyError(f"令牌未定义：{name}")
    for ref in _VAR_REF_RE.findall(value):
        value = value.replace(f"var({ref})", _resolve(ref, decls, _depth + 1))
    return value


def _parse(block: str) -> dict[str, str]:
    block = _COMMENT_RE.sub("", block)
    decls: dict[str, str] = {}
    for name, value in _DECL_RE.findall(block):
        decls[name] = " ".join(value.split())
    return decls


def load_palettes(css_text: str) -> dict[str, dict[str, str]]:
    """取出浅色板（``:root``）与深色板（``prefers-color-scheme: dark``）。"""

    # 浅色：第一个 :root 块
    root_match = re.search(r":root\s*\{", css_text)
    if not root_match:
        raise ValueError("tokens.css 里找不到 :root 块")
    depth = 0
    end = len(css_text)
    for index in range(root_match.end() - 1, len(css_text)):
        char = css_text[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                end = index
                break
    light = _parse(css_text[root_match.end() : end])

    # 深色：prefers-color-scheme: dark 块里的 :root
    dark: dict[str, str] = {}
    dark_match = re.search(r"@media\s*\(prefers-color-scheme:\s*dark\)\s*\{", css_text)
    if dark_match:
        depth = 0
        end = len(css_text)
        for index in range(dark_match.end() - 1, len(css_text)):
            char = css_text[index]
            if char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    end = index
                    break
        block = css_text[dark_match.end() : end]
        root_in_dark = re.search(r":root\s*\{", block)
        if root_in_dark:
            depth = 0
            end2 = len(block)
            for index in range(root_in_dark.end() - 1, len(block)):
                char = block[index]
                if char == "{":
                    depth += 1
                elif char == "}":
                    depth -= 1
                    if depth == 0:
                        end2 = index
                        break
            dark = _parse(block[root_in_dark.end() : end2])
    return {"light": light, "dark": dark}


def _hex_to_rgb(value: str) -> tuple[int, int, int]:
    value = value.strip()
    if value.startswith("#"):
        value = value[1:]
    if len(value) == 3:
        value = "".join(ch * 2 for ch in value)
    if len(value) == 8:
        value = value[:6]
    if len(value) != 6:
        raise ValueError(f"不是十六进制色值：{value}")
    return (int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16))


def _channel_luminance(channel: int) -> float:
    srgb = channel / 255.0
    if srgb <= 0.03928:
        return srgb / 12.92
    return ((srgb + 0.055) / 1.055) ** 2.4


def relative_luminance(value: str) -> float:
    r, g, b = _hex_to_rgb(value)
    return (
        0.2126 * _channel_luminance(r)
        + 0.7152 * _channel_luminance(g)
        + 0.0722 * _channel_luminance(b)
    )


def contrast_ratio(fg: str, bg: str) -> float:
    l1 = relative_luminance(fg)
    l2 = relative_luminance(bg)
    if l1 < l2:
        l1, l2 = l2, l1
    return (l1 + 0.05) / (l2 + 0.05)


def evaluate(css_text: str) -> dict[str, Any]:
    """逐套色板逐对实测，返回机读结论。"""

    palettes = load_palettes(css_text)
    results: list[dict[str, Any]] = []

    for palette_name, decls in palettes.items():
        resolved = {name: _resolve(name, decls) for name in decls}
        if palette_name == "dark":
            # 深色板只覆盖了部分令牌，其余从浅色板继承（CSS 的实际行为）。
            for name, value in palettes["light"].items():
                resolved.setdefault(name, _resolve(name, palettes["light"]))
            # 继承来的 var() 引用要在**深色覆盖之后**再解一次
            merged = dict(palettes["light"])
            merged.update(decls)
            resolved = {name: _resolve(name, merged) for name in merged}

        for fg, bg, label in TEXT_PAIRS:
            ratio = contrast_ratio(resolved[fg], resolved[bg])
            results.append(
                {
                    "palette": palette_name,
                    "kind": "text",
                    "fg": fg,
                    "bg": bg,
                    "label": label,
                    "ratio": round(ratio, 4),
                    "threshold": TEXT_THRESHOLD,
                    "pass": ratio >= TEXT_THRESHOLD,
                    "fg_hex": resolved[fg],
                    "bg_hex": resolved[bg],
                }
            )
        for fg, bg, label in NON_TEXT_PAIRS:
            ratio = contrast_ratio(resolved[fg], resolved[bg])
            results.append(
                {
                    "palette": palette_name,
                    "kind": "non-text",
                    "fg": fg,
                    "bg": bg,
                    "label": label,
                    "ratio": round(ratio, 4),
                    "threshold": NON_TEXT_THRESHOLD,
                    "pass": ratio >= NON_TEXT_THRESHOLD,
                    "fg_hex": resolved[fg],
                    "bg_hex": resolved[bg],
                }
            )

    failed = [item for item in results if not item["pass"]]
    return {
        "palettes": sorted(palettes),
        "pairs": len(results),
        "failed": len(failed),
        "ok": not failed,
        "results": results,
    }


def render_report(result: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append("# 配色对比度实测")
    lines.append("")
    lines.append(
        "由 `scripts/check_contrast.py` 生成（开发期工具，非产品功能）。"
        "浅色板取 `tokens.css` 的 `:root`，深色板取 "
        "`@media (prefers-color-scheme: dark)` 的覆盖值 —— "
        "深色板只覆盖部分令牌，其余按 CSS 实际行为从浅色板继承。"
    )
    lines.append("")
    lines.append(
        f"- 实测配对数：**{result['pairs']}**（{result['palettes']} 套色板）"
    )
    lines.append(
        f"- 不达标：**{result['failed']}** 处"
        f"（{'全部达标' if result['ok'] else '见下表'}）"
    )
    lines.append("")
    for palette in result["palettes"]:
        rows = [item for item in result["results"] if item["palette"] == palette]
        lines.append(f"## {palette} 色板")
        lines.append("")
        lines.append("| 用途 | 前景 | 背景 | 对比度 | 门槛 | 结论 |")
        lines.append("|------|------|------|--------|------|------|")
        for item in rows:
            mark = "PASS" if item["pass"] else "FAIL"
            lines.append(
                f"| {item['label']} | `{item['fg']}` {item['fg_hex']} | "
                f"`{item['bg']}` {item['bg_hex']} | {item['ratio']:.2f}:1 | "
                f"{item['threshold']}:1 | {mark} |"
            )
        lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="配色对比度实测")
    parser.add_argument("--out", help="把报告写到这个文件（markdown）")
    parser.add_argument("--json", action="store_true", help="输出机读 JSON")
    args = parser.parse_args(argv)

    if not TOKENS_CSS.is_file():
        print(f"找不到令牌文件：{TOKENS_CSS}", file=sys.stderr)
        return 2

    result = evaluate(TOKENS_CSS.read_text(encoding="utf-8"))

    if args.out:
        out_path = pathlib.Path(args.out)
        if not out_path.is_absolute():
            out_path = PROJECT_ROOT / out_path
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(render_report(result), encoding="utf-8")
        print(f"报告已落：{out_path.relative_to(PROJECT_ROOT)}")

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(render_report(result))

    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
