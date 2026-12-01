#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从 web/static/tokens.css 生成同源镜像 web/static/tokens.json。

为什么要有这个脚本：`tokens.css` 是界面的唯一真源，但 Python 侧（周报导出、
CSV 台账导出、图表着色）也需要同一套色值。手抄一份 JSON 必然漂移 —— 改了
CSS 忘了改 JSON，导出件和界面就对不上。因此这里做**单向生成**：CSS → JSON。

用法：
    python scripts/sync_tokens.py                # 生成 tokens.json
    python scripts/sync_tokens.py --mirror       # 同时同步 design-system/default/ 下的副本
    python scripts/sync_tokens.py --check        # 只校验是否与 CSS 一致，不写文件

生成的 JSON 结构：
    {
      "meta": {...},          # 来源、基线约束、CSS 的 sha256
      "flat": {"--color-page": "#F7F8F8", ...},   # CSS 变量名 → 解析后的值
      "groups": {"color": {...}, "space": {...}, ...}  # 按前缀分组
    }

Python 侧取色示例：
    import json, pathlib
    TOKENS = json.loads(pathlib.Path("web/static/tokens.json").read_text("utf-8"))
    DANGER = TOKENS["flat"]["--color-danger"]

**另外**生成 `src/infection_scan/report_tokens.css` —— 周报导出件的样式表。
它把「周报要用的那几十个令牌」连同 `:root{}` 声明一起打成一个包内文件，
`diff/report.py` 直接把它内联进导出的 HTML。这样导出的周报是**单文件、
可离线打开**的，同时它的配色**只可能**来自 tokens.css ——
换主色只需要改 tokens.css 再重跑本脚本，不会出现「界面换了色、
导出的周报还是老颜色」。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TOKENS_CSS = PROJECT_ROOT / "web" / "static" / "tokens.css"
TOKENS_JSON = PROJECT_ROOT / "web" / "static" / "tokens.json"
DESIGN_SYSTEM_DIR = PROJECT_ROOT / "design-system" / "default"
REPORT_TOKENS_CSS = PROJECT_ROOT / "src" / "infection_scan" / "report_tokens.css"

# 令牌名 → JSON 分组。顺序即文档展示顺序。
GROUP_BY_PREFIX = [
    ("--color-verdict-", "verdict"),
    ("--color-", "color"),
    ("--font-sans", "font"),
    ("--font-mono", "font"),
    ("--font-numeric", "font"),
    ("--font-weight-", "font-weight"),
    ("--text-", "text"),
    ("--leading-", "leading"),
    ("--space-", "space"),
    ("--radius-", "radius"),
    ("--shadow-", "shadow"),
    ("--dur-", "duration"),
    ("--ease-", "easing"),
    ("--focus-", "focus"),
    ("--layout-", "layout"),
    ("--control-height-", "control"),
    ("--icon-size-", "icon"),
    ("--table-", "table"),
    ("--z-", "z-index"),
]

_COMMENT_RE = re.compile(r"/\*.*?\*/", re.S)
_DECL_RE = re.compile(r"(--[a-z0-9-]+)\s*:\s*([^;{}]+);")
_VAR_REF_RE = re.compile(r"var\(\s*(--[a-z0-9-]+)\s*\)")


def parse_tokens(css_text: str) -> dict[str, str]:
    """解析 tokens.css 的 :root 声明，返回 {变量名: 原始值}。

    只取第一个 ``@media`` 之前的内容 —— ``prefers-reduced-motion`` 块里的
    ``--dur-*`` 是降级值（0ms），不是设计基准值，不应进镜像。
    """
    base = css_text.split("@media", 1)[0]
    base = _COMMENT_RE.sub("", base)
    decls: dict[str, str] = {}
    for name, value in _DECL_RE.findall(base):
        decls[name] = " ".join(value.split())
    return decls


def resolve(name: str, decls: dict[str, str], _depth: int = 0) -> str:
    """把 ``var(--x)`` 引用解析成字面值，便于 Python 侧直接用。"""
    if _depth > 8:
        raise ValueError(f"令牌引用层数过深，可能成环：{name}")
    value = decls.get(name)
    if value is None:
        raise KeyError(f"令牌未定义：{name}")
    for ref in _VAR_REF_RE.findall(value):
        value = value.replace(f"var({ref})", resolve(ref, decls, _depth + 1))
    return value


def group_of(name: str) -> str:
    for prefix, group in GROUP_BY_PREFIX:
        if name.startswith(prefix):
            return group
    return "other"


# ---------------------------------------------------------------------------
# 周报导出件的样式表（包内文件，diff/report.py 内联进导出的 HTML）
# ---------------------------------------------------------------------------

#: 周报导出件用到的令牌 —— 只挑用得上的，不整包搬。
REPORT_TOKEN_NAMES = [
    "--font-sans",
    "--font-mono",
    "--font-numeric",
    "--color-text",
    "--color-text-secondary",
    "--color-page",
    "--color-surface",
    "--color-surface-muted",
    "--color-border",
    "--color-border-strong",
    "--color-primary",
    "--color-primary-soft",
    "--text-2xl",
    "--text-lg",
    "--text-base",
    "--text-sm",
    "--text-xs",
    "--space-2",
    "--space-3",
    "--space-4",
    "--space-8",
    "--leading-normal",
]

#: 周报正文样式：**只引用变量**，不写死任何色值 / 字号。
#: 字号一律 rem（基数 14），间距走 8px 栅格，数值列 tabular-nums。
REPORT_STYLESHEET = """
body {
  font-family: var(--font-sans);
  font-size: var(--text-base);
  line-height: var(--leading-normal);
  color: var(--color-text);
  background: var(--color-page);
  margin: var(--space-8);
}
h1 { font-size: var(--text-2xl); margin: 0 0 var(--space-4); }
h2 { font-size: var(--text-lg); margin-top: var(--space-8); }
table {
  border-collapse: collapse;
  width: 100%;
  margin: var(--space-3) 0 var(--space-4);
  font-size: var(--text-sm);
}
th, td {
  border: 1px solid var(--color-border);
  padding: var(--space-2) var(--space-3);
  text-align: left;
  vertical-align: top;
}
th { background: var(--color-surface-muted); font-size: var(--text-xs); }
td.num, th.num { text-align: right; font-variant-numeric: var(--font-numeric); }
code { font-family: var(--font-mono); font-size: var(--text-xs); }
.note { color: var(--color-text-secondary); font-size: var(--text-sm); }
.basis { color: var(--color-primary); font-size: var(--text-xs); }
""".strip()


def build_report_tokens_css(flat: dict[str, str]) -> str:
    """打出周报导出件用的样式表（``:root{}`` 令牌块 + 只引用变量的正文样式）。"""

    missing = [name for name in REPORT_TOKEN_NAMES if name not in flat]
    if missing:
        raise KeyError(f"周报样式表要的令牌在 tokens.css 里没有：{missing}")
    root_lines = "\n".join(
        f"  {name}: {flat[name]};" for name in REPORT_TOKEN_NAMES
    )
    return (
        "/* 由 scripts/sync_tokens.py 从 web/static/tokens.css 生成 —— "
        "改样式请改 tokens.css 后重跑本脚本，不要手改本文件。\n"
        "   用途：diff/report.py 把本文件内联进导出的周报 HTML，"
        "让导出件与界面共用同一套令牌。\n"
        "   只在「周报导出件」里生效，不参与界面渲染。 */\n"
        ":root {\n"
        f"{root_lines}\n"
        "}\n"
        f"{REPORT_STYLESHEET}\n"
    )


def build_payload(css_text: str) -> dict:
    decls = parse_tokens(css_text)
    flat = {name: resolve(name, decls) for name in decls}
    groups: dict[str, dict[str, str]] = {}
    for name, value in flat.items():
        groups.setdefault(group_of(name), {})[name] = value
    return {
        "meta": {
            "name": "医院感染监测漏报筛查系统",
            "source": "web/static/tokens.css",
            "baseline": "uis/UI_BASELINE.md",
            "generator": "scripts/sync_tokens.py",
            "css_sha256": hashlib.sha256(css_text.encode("utf-8")).hexdigest(),
            "note": "由 tokens.css 单向生成；改色值请改 CSS 后重跑本脚本",
        },
        "flat": flat,
        "groups": {g: groups[g] for g in sorted(groups)},
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="tokens.css → tokens.json 同源生成")
    parser.add_argument("--mirror", action="store_true",
                        help="同时同步 design-system/default/ 下的副本")
    parser.add_argument("--check", action="store_true",
                        help="只校验现有 tokens.json 是否与 CSS 一致（不一致退出码 1）")
    args = parser.parse_args(argv)

    if not TOKENS_CSS.is_file():
        print(f"找不到令牌文件：{TOKENS_CSS}", file=sys.stderr)
        return 2

    css_text = TOKENS_CSS.read_text(encoding="utf-8")
    payload = build_payload(css_text)
    body = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    report_css = build_report_tokens_css(payload["flat"])

    if args.check:
        if not TOKENS_JSON.is_file():
            print(f"缺少 {TOKENS_JSON}", file=sys.stderr)
            return 1
        current = TOKENS_JSON.read_text(encoding="utf-8")
        if current != body:
            print("tokens.json 与 tokens.css 不一致，请重跑 scripts/sync_tokens.py", file=sys.stderr)
            return 1
        if not REPORT_TOKENS_CSS.is_file():
            print(f"缺少 {REPORT_TOKENS_CSS}", file=sys.stderr)
            return 1
        if REPORT_TOKENS_CSS.read_text(encoding="utf-8") != report_css:
            print(
                "report_tokens.css 与 tokens.css 不一致，请重跑 scripts/sync_tokens.py",
                file=sys.stderr,
            )
            return 1
        print(f"一致：{len(payload['flat'])} 个令牌")
        return 0

    TOKENS_JSON.write_text(body, encoding="utf-8")
    print(f"已生成 {TOKENS_JSON.relative_to(PROJECT_ROOT)}（{len(payload['flat'])} 个令牌）")

    REPORT_TOKENS_CSS.parent.mkdir(parents=True, exist_ok=True)
    REPORT_TOKENS_CSS.write_text(report_css, encoding="utf-8")
    print(
        f"已生成 {REPORT_TOKENS_CSS.relative_to(PROJECT_ROOT)}"
        f"（{len(REPORT_TOKEN_NAMES)} 个令牌 + 周报正文样式）"
    )

    if args.mirror:
        DESIGN_SYSTEM_DIR.mkdir(parents=True, exist_ok=True)
        for src, dst in (
            (TOKENS_CSS, DESIGN_SYSTEM_DIR / "tokens.css"),
            (TOKENS_JSON, DESIGN_SYSTEM_DIR / "tokens.json"),
        ):
            shutil.copyfile(src, dst)
            print(f"已同步 {dst.relative_to(PROJECT_ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
