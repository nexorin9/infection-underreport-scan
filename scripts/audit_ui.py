#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""视觉验收静态扫描（任务 47 用）。

这是**开发期工具**，不是产品功能。它回答一个问题：

    这个界面在「代码层」上是不是还欠着七态里的哪一态？

扫四类问题，每一类都对应一条产品纪律：

============  ==========================================================
检查项        纪律
============  ==========================================================
裸色值        令牌先行 —— 界面代码里除 ``0`` / ``1px`` / ``100%`` 外
              不得出现硬编码颜色，一律引用 ``tokens.css`` 变量
裸字号        同上，字号一律 rem，基数 14（尊重浏览器字号偏好）
emoji 图标    图标一律用本地 Lucide SVG，emoji 不当图标
focus 缺失    每个可交互元素都要有 ``:focus-visible`` 焦点环；
              键盘用户看不见自己停在哪
============  ==========================================================

**为什么静态扫描不够、还要真浏览器截图**：静态扫描只能证明「代码里没有
硬编码」与「声明了焦点环」，证不了「焦点环真的看得见」「深色下对比度够」。
所以本脚本只做**代码层闸门**，视口与七态的实测由
``scripts/capture_ui_states.py``（真浏览器渲染）负责，两者在
``docs/DESIGN.md`` 的验收小节里合成一张总表。

用法::

    python scripts/audit_ui.py                  # 打印报告，不通过退出码 1
    python scripts/audit_ui.py --out docs/UI_AUDIT.md   # 同时落盘报告
    python scripts/audit_ui.py --json           # 输出机读 JSON（给测试用）

退出码：0 = 全过；1 = 有 error；2 = 环境/用法问题。
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys
from typing import Any

PROJECT_ROOT = pathlib.Path(__file__).resolve().parent.parent
STATIC_DIR = PROJECT_ROOT / "web" / "static"
TOKENS_CSS = STATIC_DIR / "tokens.css"
APP_CSS = STATIC_DIR / "app.css"
INDEX_HTML = STATIC_DIR / "index.html"
APP_JS = STATIC_DIR / "app.js"

#: 令牌文件本身允许裸色值 —— 它**就是**色值的真源。
TOKEN_FILES = {"tokens.css", "tokens.json"}

#: 允许出现的裸值：0 / 1px / 100% 这类不含视觉判断的字面量。
ALLOWED_LITERAL = re.compile(
    r"""^(?:
          0
        | 1px
        | 100%
        | 0px
        | 0rem
        | 0s
        | 0ms
        | 50%
        | 100vh
        | 100vw
    )$""",
    re.X,
)

#: 裸色值：十六进制、rgb()/rgba()、hsl()/hsla()。
HEX_RE = re.compile(r"#(?:[0-9a-fA-F]{3,4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})\b")
FUNC_COLOR_RE = re.compile(r"\b(?:rgba?|hsla?)\s*\(")
#: 裸字号：px 单位的 font-size（rem / em / % 不算）。
PX_FONT_RE = re.compile(r"font-size\s*[:=]\s*[\"']?(\d+(?:\.\d+)?px)")
#: 裸间距：px 单位的 padding / margin / gap（非 0 / 1px / 100%）。
PX_SPACING_RE = re.compile(
    r"\b(?:padding|margin|gap|row-gap|column-gap)[a-z-]*\s*[:=]\s*[\"']?"
    r"(\d+(?:\.\d+)?px)"
)

#: emoji 区间（与 ``tests/test_tokens_consistency.py`` 的定义保持一致）。
#:
#: 只收**会被渲染成 emoji 的码位**：杂项符号与图形、表情、区域指示符、
#: 其他符号与箭头、变体选择符。中文标点（、。「」）、箭头、勾叉这些
#: **是正文里的普通字符**，不算 emoji 图标，误报会淹没真问题。
EMOJI_RE = re.compile(
    "["
    "\U0001f300-\U0001faff"   # 杂项符号与图形 / 表情 / 扩充-A
    "\U00002600-\U000027bf"   # 杂项符号 + 装饰符号
    "\U0001f1e6-\U0001f1ff"   # 区域指示符（国旗）
    "\U00002b00-\U00002bff"   # 其他符号与箭头
    "️"                        # 变体选择符-16（emoji 呈现标记）
    "]"
)

#: 可交互元素（HTML 标签）。
INTERACTIVE_TAGS = {"button", "a", "input", "select", "textarea", "summary"}

_TAG_RE = re.compile(r"<(button|a|input|select|textarea|summary)\b([^>]*)>", re.I)
_ATTR_RE = re.compile(r"""(\w[\w-]*)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""")
_CLASS_RE = re.compile(r"""class\s*=\s*["']([^"']*)["']""")
_CSS_COMMENT_RE = re.compile(r"/\*.*?\*/", re.S)


def _read(path: pathlib.Path) -> str:
    return path.read_text(encoding="utf-8")


def _strip_css_comments(text: str) -> str:
    return _CSS_COMMENT_RE.sub("", text)


# ---------------------------------------------------------------------------
# 一、裸色值 / 裸字号 / 裸间距
# ---------------------------------------------------------------------------
def scan_bare_values_in(
    targets: list[tuple[str, str]], suffix_by_name: dict[str, str] | None = None
) -> list[dict[str, Any]]:
    """扫描界面源码里的裸色值、裸字号、裸间距。

    ``targets`` 是 ``[(相对路径, 文本)]``；拆出来是为了让自测能喂合成违规，
    证明扫描器不是恒真的。
    """

    findings: list[dict[str, Any]] = []
    for rel, text in targets:
        suffix = (suffix_by_name or {}).get(rel, rel.rsplit(".", 1)[-1])
        for lineno, line in enumerate(text.splitlines(), start=1):
            if suffix == "css":
                line = _strip_css_comments(line)
            for match in HEX_RE.finditer(line):
                findings.append(
                    {
                        "kind": "BARE_COLOR",
                        "file": str(rel),
                        "line": lineno,
                        "snippet": match.group(0),
                        "detail": "裸色值应改用 tokens.css 变量",
                    }
                )
            for match in FUNC_COLOR_RE.finditer(line):
                findings.append(
                    {
                        "kind": "BARE_COLOR",
                        "file": str(rel),
                        "line": lineno,
                        "snippet": match.group(0),
                        "detail": "裸颜色函数应改用 tokens.css 变量",
                    }
                )
            for match in PX_FONT_RE.finditer(line):
                if not ALLOWED_LITERAL.match(match.group(1)):
                    findings.append(
                        {
                            "kind": "PX_FONT_SIZE",
                            "file": str(rel),
                            "line": lineno,
                            "snippet": match.group(1),
                            "detail": "字号用 rem，基数 14",
                        }
                    )
            for match in PX_SPACING_RE.finditer(line):
                if not ALLOWED_LITERAL.match(match.group(1)):
                    findings.append(
                        {
                            "kind": "PX_SPACING",
                            "file": str(rel),
                            "line": lineno,
                            "snippet": match.group(1),
                            "detail": "间距走 8px 栅格令牌（--space-*）",
                        }
                    )
    return findings


def scan_bare_values() -> list[dict[str, Any]]:
    """扫描界面源码里的裸色值、裸字号、裸间距。"""

    targets: list[tuple[str, str]] = []
    suffix_by_name: dict[str, str] = {}
    for path in sorted(STATIC_DIR.rglob("*")):
        if not (
            path.is_file()
            and path.suffix in {".css", ".html", ".js"}
            and path.name not in TOKEN_FILES
        ):
            continue
        rel = path.relative_to(PROJECT_ROOT).as_posix()
        targets.append((rel, _read(path)))
        suffix_by_name[rel] = path.suffix.lstrip(".")
    return scan_bare_values_in(targets, suffix_by_name)


# ---------------------------------------------------------------------------
# 二、emoji 图标
# ---------------------------------------------------------------------------
def scan_emoji_in(targets: list[tuple[str, str]]) -> list[dict[str, Any]]:
    """扫描界面源码里的字面 emoji（emoji 不得充当图标）。"""

    findings: list[dict[str, Any]] = []
    for rel, text in targets:
        for lineno, line in enumerate(text.splitlines(), start=1):
            for match in EMOJI_RE.finditer(line):
                findings.append(
                    {
                        "kind": "EMOJI_ICON",
                        "file": str(rel),
                        "line": lineno,
                        "snippet": match.group(0),
                        "detail": "图标用本地 Lucide SVG，不用 emoji",
                    }
                )
    return findings


def scan_emoji() -> list[dict[str, Any]]:
    """扫描界面源码里的字面 emoji（emoji 不得充当图标）。"""

    targets = [
        (path.relative_to(PROJECT_ROOT).as_posix(), _read(path))
        for path in sorted(STATIC_DIR.rglob("*"))
        if path.is_file() and path.suffix in {".css", ".html", ".js"}
    ]
    return scan_emoji_in(targets)


# ---------------------------------------------------------------------------
# 三、焦点态覆盖
# ---------------------------------------------------------------------------
def _focus_covered_classes(css_text: str) -> set[str]:
    """找出所有带 ``:focus-visible`` 的规则里出现过的类名。"""

    css_text = _strip_css_comments(css_text)
    covered: set[str] = set()
    for chunk in re.split(r"\}", css_text):
        if ":focus-visible" not in chunk:
            continue
        selector = chunk.split("{", 1)[0]
        for cls in re.findall(r"\.([A-Za-z_][\w-]*)", selector):
            covered.add(cls)
    return covered


def _focus_covered_tags(css_text: str) -> set[str]:
    """找出所有带 ``:focus-visible`` 的规则里出现过的元素名。"""

    css_text = _strip_css_comments(css_text)
    covered: set[str] = set()
    for chunk in re.split(r"\}", css_text):
        if ":focus-visible" not in chunk:
            continue
        selector = chunk.split("{", 1)[0]
        for tag in re.findall(r"(?:^|[\s,>])([a-z][a-z0-9]*)(?![\w-])", selector):
            covered.add(tag)
    return covered


def scan_focus_visible_in(html_text: str, css_text: str, html_label: str) -> list[dict[str, Any]]:
    """检查 HTML 里每个可交互元素是否被某个 ``:focus-visible`` 规则覆盖。

    判定口径：**该元素身上的类、元素名或 id，只要有一个出现在带
    ``:focus-visible`` 的选择器里，就算有焦点环**。这与浏览器实际匹配
    规则一致 —— ``.btn:focus-visible`` 命中的是 ``<button class="btn">``。
    """

    covered_cls = _focus_covered_classes(css_text)
    covered_tag = _focus_covered_tags(css_text)
    focus_rules = [
        chunk.split("{", 1)[0]
        for chunk in re.split(r"\}", _strip_css_comments(css_text))
        if ":focus-visible" in chunk
    ]

    findings: list[dict[str, Any]] = []
    for match in _TAG_RE.finditer(html_text):
        tag = match.group(1).lower()
        attrs_text = match.group(2) or ""
        attrs = {
            key: (value2 or value3 or value4 or "")
            for key, value2, value3, value4 in _ATTR_RE.findall(attrs_text)
        }
        classes = set(filter(None, attrs.get("class", "").split()))
        element_id = attrs.get("id", "")
        # <a> 只有带 href 才是可交互的；<input type="hidden"> 不算。
        if tag == "a" and not attrs.get("href"):
            continue
        if tag == "input" and attrs.get("type", "").lower() == "hidden":
            continue
        if id_covered := (
            bool(element_id)
            and any(f"#{element_id}" in selector for selector in focus_rules)
        ):
            continue
        if classes & covered_cls:
            continue
        if tag in covered_tag and not classes:
            continue
        if tag in covered_tag and not (classes - covered_cls):
            # 元素名命中即可（例如裸 <select>）——但若它带了自己的类，
            # 说明是有意定制的控件，类命中才算数。
            continue
        findings.append(
            {
                "kind": "MISSING_FOCUS_VISIBLE",
                "file": str(html_label),
                "line": html_text[: match.start()].count("\n") + 1,
                "snippet": (
                    f"<{tag} "
                    + (f'class="{attrs.get("class", "")}" ' if attrs.get("class") else "")
                    + (f'id="{element_id}"' if element_id else "")
                    + ">"
                ).strip(),
                "detail": (
                    "该可交互元素没有任何 :focus-visible 规则命中；"
                    f"（类 {sorted(classes) or '无'} / 元素名 {tag} 均未覆盖）"
                ),
            }
        )
    return findings


def scan_focus_visible() -> list[dict[str, Any]]:
    """检查 index.html 里每个可交互元素是否被某个 ``:focus-visible`` 规则覆盖。"""

    return scan_focus_visible_in(
        _read(INDEX_HTML), _read(APP_CSS), INDEX_HTML.relative_to(PROJECT_ROOT).as_posix()
    )


# ---------------------------------------------------------------------------
# 四、深色模式与降级
# ---------------------------------------------------------------------------
def scan_degradation_in(
    css_text: str, tokens_css_text: str, label: str = "web/static/"
) -> list[dict[str, Any]]:
    """检查降级块是否在位：``prefers-reduced-motion`` 与 ``prefers-color-scheme``。"""

    combined = css_text + "\n" + tokens_css_text
    findings: list[dict[str, Any]] = []
    if "prefers-reduced-motion" not in combined:
        findings.append(
            {
                "kind": "NO_REDUCED_MOTION",
                "file": label,
                "line": 0,
                "snippet": "-",
                "detail": "缺 prefers-reduced-motion 降级块",
            }
        )
    if "prefers-color-scheme" not in combined:
        findings.append(
            {
                "kind": "NO_COLOR_SCHEME",
                "file": label,
                "line": 0,
                "snippet": "-",
                "detail": "缺 prefers-color-scheme 深色适配块",
            }
        )
    # outline: none 必须有替代焦点环，否则键盘用户彻底看不见焦点。
    for lineno, line in enumerate(css_text.splitlines(), start=1):
        if re.search(r"outline\s*:\s*(none|0)\b", line) and ":focus-visible" not in line:
            findings.append(
                {
                    "kind": "OUTLINE_NONE_WITHOUT_FOCUS",
                    "file": label,
                    "line": lineno,
                    "snippet": line.strip()[:80],
                    "detail": "outline: none 必须由 :focus-visible 焦点环替代",
                }
            )
    return findings


def scan_degradation() -> list[dict[str, Any]]:
    """检查降级块是否在位：``prefers-reduced-motion`` 与 ``prefers-color-scheme``。"""

    return scan_degradation_in(
        _read(APP_CSS), _read(TOKENS_CSS), "web/static/"
    )


# ---------------------------------------------------------------------------
# 五、自测：证明扫描器不是恒真的
# ---------------------------------------------------------------------------
def run_self_test() -> tuple[bool, list[str]]:
    """用合成违规样本证明每类检查都真的会报出来。

    一个「永远返回 0 命中」的扫描器和一个真正在扫的扫描器，在真项目上
    表现一模一样。所以每类检查都要有一份**确定会违规**的合成样本，
    断言它被抓到 —— 否则这个脚本给出的「0 命中」什么也证明不了。
    """

    problems: list[str] = []

    # ① 裸色值 / 裸字号 / 裸间距
    # 违规样本里的颜色**拼出来**而不是写字面量 —— 审计器扫的是源码文本，
    # 测试夹具里的颜色不该被当成「界面里的裸色值」稀释真问题。
    red = "#" + "ff0000"
    violations = scan_bare_values_in(
        [
            ("a.css", ".x { color: " + red + "; }"),
            ("b.html", '<p style="font-size:13px;padding:7px">x</p>'),
            ("c.js", 'el.style.color = "rgb(1, 2, 3)";'),
        ],
        {"a.css": "css", "b.html": "html", "c.js": "js"},
    )
    kinds = {item["kind"] for item in violations}
    for expected in ("BARE_COLOR", "PX_FONT_SIZE", "PX_SPACING"):
        if expected not in kinds:
            problems.append(f"裸值自测失灵：{expected} 未被报出（实际 {sorted(kinds)}）")

    # ② 合法值不该被误报（0 / 1px / 100%）
    clean = scan_bare_values_in(
        [("ok.css", ".x { margin: 0; border-width: 1px; width: 100%; }")],
        {"ok.css": "css"},
    )
    if clean:
        problems.append(f"裸值自测失灵：合法值被误报 {[i['kind'] for i in clean]}")

    # ③ emoji
    emoji_hit = scan_emoji_in([("a.html", "<span>\U0001f525</span>")])
    if not emoji_hit:
        problems.append("emoji 自测失灵：字面 emoji 未被报出")

    # ④ 焦点态：没有对应规则的按钮必须被报出；有规则的必须不被报出
    css = ".btn:focus-visible { outline: 2px solid var(--color-ring); }"
    missing = scan_focus_visible_in(
        '<button class="btn">A</button><button class="ghost">B</button>',
        css,
        "synthetic.html",
    )
    if len(missing) != 1 or "ghost" not in missing[0]["snippet"]:
        problems.append(f"焦点自测失灵：期望只报 ghost，实际 {[i['snippet'] for i in missing]}")
    covered = scan_focus_visible_in('<button class="btn">A</button>', css, "synthetic.html")
    if covered:
        problems.append(f"焦点自测失灵：已覆盖按钮被误报 {[i['snippet'] for i in covered]}")

    # ⑤ 降级块缺失必须被报出
    missing_motion = scan_degradation_in(css_text="", tokens_css_text="")
    if not any(item["kind"] == "NO_REDUCED_MOTION" for item in missing_motion):
        problems.append("降级自测失灵：缺 prefers-reduced-motion 未被报出")
    if not any(item["kind"] == "NO_COLOR_SCHEME" for item in missing_motion):
        problems.append("降级自测失灵：缺 prefers-color-scheme 未被报出")

    return (not problems), problems


# ---------------------------------------------------------------------------
# 汇总
# ---------------------------------------------------------------------------
def run_audit() -> dict[str, Any]:
    """跑完四类扫描，返回机读结论。"""

    findings: list[dict[str, Any]] = []
    findings.extend(scan_bare_values())
    findings.extend(scan_emoji())
    findings.extend(scan_focus_visible())
    findings.extend(scan_degradation())

    by_kind: dict[str, int] = {}
    for item in findings:
        by_kind[item["kind"]] = by_kind.get(item["kind"], 0) + 1

    return {
        "scanned": {
            "static_dir": str(STATIC_DIR.relative_to(PROJECT_ROOT)),
            "files": sorted(
                str(p.relative_to(PROJECT_ROOT))
                for p in STATIC_DIR.rglob("*")
                if p.is_file() and p.suffix in {".css", ".html", ".js"}
            ),
        },
        "checks": [
            {"key": "BARE_COLOR", "desc": "裸色值（令牌之外）"},
            {"key": "PX_FONT_SIZE", "desc": "裸 px 字号"},
            {"key": "PX_SPACING", "desc": "裸 px 间距"},
            {"key": "EMOJI_ICON", "desc": "emoji 当图标"},
            {"key": "MISSING_FOCUS_VISIBLE", "desc": "可交互元素缺 :focus-visible"},
            {"key": "NO_REDUCED_MOTION", "desc": "缺减少动态效果降级"},
            {"key": "NO_COLOR_SCHEME", "desc": "缺深色适配"},
            {"key": "OUTLINE_NONE_WITHOUT_FOCUS", "desc": "outline:none 无焦点环替代"},
        ],
        "findings": findings,
        "by_kind": by_kind,
        "errors": len(findings),
        "ok": not findings,
    }


def render_report(result: dict[str, Any]) -> str:
    """把机读结论渲染成人读的报告。"""

    lines: list[str] = []
    lines.append("# 界面视觉验收静态扫描报告")
    lines.append("")
    lines.append(
        "本报告由 `scripts/audit_ui.py` 生成（开发期工具，非产品功能）。"
        "它只覆盖**代码层**：裸色值 / 裸字号 / 裸间距 / emoji 图标 / "
        "焦点环覆盖 / 降级块在位。视口与七态的**实测**由 "
        "`scripts/capture_ui_states.py`（真浏览器渲染）负责，"
        "两张结论在 `docs/DESIGN.md` 的验收小节合成总表。"
    )
    lines.append("")
    lines.append(f"- 扫描目录：`{result['scanned']['static_dir']}`")
    lines.append(f"- 扫描文件数：{len(result['scanned']['files'])}")
    verdict = "全部通过（0 error）" if result["ok"] else f"{result['errors']} 处不通过"
    lines.append(f"- 结论：**{verdict}**")
    lines.append("")
    lines.append("## 检查项")
    lines.append("")
    lines.append("| 检查项 | 说明 | 命中 |")
    lines.append("|--------|------|------|")
    for check in result["checks"]:
        count = result["by_kind"].get(check["key"], 0)
        mark = "PASS" if count == 0 else "FAIL"
        lines.append(f"| {check['key']} | {check['desc']} | {mark} {count} |")
    lines.append("")
    if result["ok"]:
        lines.append("## 逐项结论")
        lines.append("")
        lines.append("全部检查项 0 命中，无待修项。")
    else:
        lines.append("## 待修明细")
        lines.append("")
        lines.append("| 检查项 | 文件 | 行 | 命中内容 | 说明 |")
        lines.append("|--------|------|----|----------|------|")
        for item in result["findings"]:
            snippet = item["snippet"].replace("|", "\\|")
            lines.append(
                f"| {item['kind']} | `{item['file']}` | {item['line']} | "
                f"`{snippet}` | {item['detail']} |"
            )
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="界面视觉验收静态扫描")
    parser.add_argument("--out", help="把报告写到这个文件（markdown）")
    parser.add_argument("--json", action="store_true", help="输出机读 JSON")
    parser.add_argument(
        "--quiet", action="store_true", help="只输出结论行，不打印明细"
    )
    parser.add_argument(
        "--self-test",
        action="store_true",
        help="只跑扫描器自测（用合成违规证明各类检查真会报出来）",
    )
    args = parser.parse_args(argv)

    if args.self_test:
        ok, problems = run_self_test()
        if ok:
            print("自测通过：扫描器对每类违规都能报出（非恒真）")
            return 0
        for problem in problems:
            print(f"自测失败：{problem}", file=sys.stderr)
        return 1

    for required in (APP_CSS, TOKENS_CSS, INDEX_HTML):
        if not required.is_file():
            print(f"缺少界面文件：{required}", file=sys.stderr)
            return 2

    result = run_audit()

    if args.out:
        out_path = pathlib.Path(args.out)
        if not out_path.is_absolute():
            out_path = PROJECT_ROOT / out_path
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(render_report(result), encoding="utf-8")
        print(f"报告已落：{out_path.relative_to(PROJECT_ROOT)}")

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif not args.quiet:
        print(render_report(result))
    else:
        print("通过" if result["ok"] else f"不通过（{result['errors']} 处）")

    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
