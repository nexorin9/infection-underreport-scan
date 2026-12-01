"""设计令牌回归：真源唯一、镜像不漂移、无裸色值、图标不染色、对比度达标。

对应 `uis/UI_BASELINE.md` 第一条（令牌先行）与第九节（验收清单）：

* `web/static/tokens.css` 是唯一真源；`web/static/tokens.json` 必须与之一致
  （由 `scripts/sync_tokens.py` 单向生成，本测试防漂移）；
* 令牌文件之外不得出现裸色值；
* 语义四色、字号阶梯、间距栅格、圆角、阴影、动效四档、焦点环、中文字体栈
  必须在位（缺一项即视为设计系统未落地）；
* 本地 vendor 的 Lucide SVG 不得含色值字面量、必须 `stroke="currentColor"`；
* 正文与按钮文字对比度必须 ≥ 4.5:1（WCAG 1.4.3）。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
TOKENS_CSS = PROJECT_ROOT / "web" / "static" / "tokens.css"
TOKENS_JSON = PROJECT_ROOT / "web" / "static" / "tokens.json"
LUCIDE_DIR = PROJECT_ROOT / "web" / "static" / "vendor" / "lucide"

HEX_RE = re.compile(r"#[0-9a-fA-F]{6}\b|#[0-9a-fA-F]{3}\b")
EMOJI_RE = re.compile(
    "[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF\U00002B00-\U00002BFF]"
)
COMMENT_RE = re.compile(r"/\*.*?\*/", re.S)
DECL_RE = re.compile(r"(--[a-z0-9-]+)\s*:\s*([^;{}]+);")
VAR_REF_RE = re.compile(r"var\(\s*(--[a-z0-9-]+)\s*\)")

# 令牌文件之外允许出现裸色值的目录/文件（运行时产物、依赖、参考件）
BARE_VALUE_EXEMPT = {
    ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache", ".git",
    "out", "design-system", "docs", "tests", "scripts",
}


@pytest.fixture(scope="module")
def css_text() -> str:
    assert TOKENS_CSS.is_file(), f"缺少令牌文件：{TOKENS_CSS}"
    return TOKENS_CSS.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def tokens() -> dict:
    assert TOKENS_JSON.is_file(), f"缺少令牌镜像：{TOKENS_JSON}"
    return json.loads(TOKENS_JSON.read_text(encoding="utf-8"))


def _resolve(name: str, decls: dict[str, str], depth: int = 0) -> str:
    if depth > 8:
        raise AssertionError(f"令牌引用层数过深，可能成环：{name}")
    value = decls[name]
    for ref in VAR_REF_RE.findall(value):
        value = value.replace(f"var({ref})", _resolve(ref, decls, depth + 1))
    return value


def _css_declarations(css_text: str) -> dict[str, str]:
    base = COMMENT_RE.sub("", css_text.split("@media", 1)[0])
    return {name: " ".join(value.split()) for name, value in DECL_RE.findall(base)}


def _relative_luminance(hex_color: str) -> float:
    raw = hex_color.lstrip("#")
    if len(raw) == 3:
        raw = "".join(ch * 2 for ch in raw)
    channels = [int(raw[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    linear = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def contrast_ratio(fg: str, bg: str) -> float:
    l1, l2 = _relative_luminance(fg), _relative_luminance(bg)
    if l2 > l1:
        l1, l2 = l2, l1
    return (l1 + 0.05) / (l2 + 0.05)


# --------------------------------------------------------------------------
# 1. 真源与镜像一致
# --------------------------------------------------------------------------


def test_tokens_json_mirrors_css(tokens: dict, css_text: str) -> None:
    """tokens.json 必须与 tokens.css 逐条相等（含 var() 解析后的最终值）。"""
    decls = _css_declarations(css_text)
    expected = {name: _resolve(name, decls) for name in decls}
    assert tokens["flat"] == expected, (
        "tokens.json 与 tokens.css 不一致，请重跑 python3 scripts/sync_tokens.py"
    )
    assert tokens["meta"]["css_sha256"], "镜像缺少来源指纹，无法核对漂移"


def test_sync_script_check_mode_passes() -> None:
    """生成脚本自带的 --check 必须返回 0（防漂移的第二道闸）。"""
    import subprocess
    import sys

    proc = subprocess.run(
        [sys.executable, str(PROJECT_ROOT / "scripts" / "sync_tokens.py"), "--check"],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, f"sync_tokens.py --check 失败：{proc.stdout}{proc.stderr}"


def test_design_system_mirror_in_sync() -> None:
    """design-system/default/ 下的副本不得与真源漂移。"""
    for name in ("tokens.css", "tokens.json"):
        mirror = PROJECT_ROOT / "design-system" / "default" / name
        if not mirror.is_file():
            continue
        source = TOKENS_CSS if name.endswith(".css") else TOKENS_JSON
        assert mirror.read_text(encoding="utf-8") == source.read_text(encoding="utf-8"), (
            f"design-system/default/{name} 与真源不一致，重跑 scripts/sync_tokens.py --mirror"
        )


# --------------------------------------------------------------------------
# 2. 必须存在的令牌组（基线第二至第六节）
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "token",
    [
        "--color-page", "--color-surface", "--color-border", "--color-border-strong",
        "--color-text", "--color-text-secondary", "--color-text-placeholder",
        "--color-primary", "--color-primary-hover", "--color-on-primary",
        "--color-danger", "--color-warning", "--color-success", "--color-info",
        "--color-ring",
        "--text-2xs", "--text-xs", "--text-sm", "--text-base",
        "--text-lg", "--text-xl", "--text-2xl", "--text-3xl",
        "--space-1", "--space-2", "--space-3", "--space-4",
        "--space-5", "--space-6", "--space-8", "--space-10",
        "--radius-sm", "--radius-md", "--radius-lg", "--radius-pill",
        "--shadow-card", "--shadow-raised", "--shadow-overlay",
        "--dur-1", "--dur-2", "--dur-3", "--dur-4",
        "--focus-width", "--focus-offset",
        "--font-numeric", "--layout-sidebar-width", "--table-header-height",
        "--table-row-height",
    ],
)
def test_required_token_exists(tokens: dict, token: str) -> None:
    assert token in tokens["flat"], f"缺少令牌 {token}"


def test_font_stack_is_chinese_system_stack(tokens: dict) -> None:
    font_sans = tokens["flat"]["--font-sans"]
    for family in ("PingFang SC", "Microsoft YaHei", "system-ui"):
        assert family in font_sans, f"中文字体栈缺少 {family}"
    assert "http" not in font_sans, "字体栈不得引用联网字体"


def test_numeric_token_is_tabular_nums(tokens: dict) -> None:
    assert tokens["flat"]["--font-numeric"] == "tabular-nums"


def test_motion_durations_are_four_levels(tokens: dict) -> None:
    durations = [tokens["flat"][f"--dur-{i}"] for i in (1, 2, 3, 4)]
    assert durations == ["120ms", "180ms", "240ms", "320ms"]


def test_verdict_colors_cover_four_values(tokens: dict) -> None:
    for verdict in ("complete", "missing", "conflict", "undetermined"):
        assert f"--color-verdict-{verdict}" in tokens["flat"], f"缺少判定结论色 {verdict}"


def test_reduced_motion_block_present(css_text: str) -> None:
    assert "prefers-reduced-motion" in css_text, "缺少动效降级块"
    assert "--dur-4: 0ms" in css_text, "降级块未把动效时长归零"


# --------------------------------------------------------------------------
# 3. 界面代码里没有裸色值 / 没有 emoji 当图标
# --------------------------------------------------------------------------


def _interface_sources() -> list[Path]:
    web_dir = PROJECT_ROOT / "web"
    if not web_dir.is_dir():
        return []
    return [
        p for p in web_dir.rglob("*")
        if p.is_file() and p.suffix.lower() in {".css", ".html", ".js", ".svg"}
        and "tokens" not in p.name and "design-system" not in p.as_posix()
    ]


def test_no_bare_hex_outside_token_files() -> None:
    """令牌文件之外不得出现裸色值（基线第一条）。"""
    offenders: list[str] = []
    for path in _interface_sources():
        text = path.read_text(encoding="utf-8", errors="ignore")
        count = len(HEX_RE.findall(text))
        if count:
            offenders.append(f"{path.relative_to(PROJECT_ROOT)}:{count}")
    assert not offenders, "界面代码出现裸色值：" + "；".join(offenders)


def test_no_emoji_in_interface_files() -> None:
    """emoji 不得充当图标（基线第五节）。"""
    offenders: list[str] = []
    for path in _interface_sources():
        text = path.read_text(encoding="utf-8", errors="ignore")
        if EMOJI_RE.search(text):
            offenders.append(path.relative_to(PROJECT_ROOT).as_posix())
    assert not offenders, "界面文件出现 emoji：" + "；".join(offenders)


# --------------------------------------------------------------------------
# 4. 本地 vendor 的 Lucide 图标
# --------------------------------------------------------------------------


def test_lucide_icons_vendored_locally() -> None:
    assert LUCIDE_DIR.is_dir(), "缺少本地 Lucide 图标目录"
    svgs = sorted(LUCIDE_DIR.glob("*.svg"))
    assert len(svgs) >= 30, f"vendor 图标数量偏少：{len(svgs)}"
    for svg in svgs:
        text = svg.read_text(encoding="utf-8")
        assert 'stroke="currentColor"' in text, f"{svg.name} 未使用 currentColor"
        assert 'fill="none"' in text, f"{svg.name} 未设置 fill=none"
        assert not HEX_RE.search(text), f"{svg.name} 含色值字面量"
        assert "rgb(" not in text, f"{svg.name} 含 rgb() 色值"


def test_lucide_manifest_matches_files() -> None:
    manifest = json.loads((LUCIDE_DIR / "manifest.json").read_text(encoding="utf-8"))
    on_disk = {p.stem for p in LUCIDE_DIR.glob("*.svg")}
    assert set(manifest["icons"]) == on_disk, "manifest 与实际图标文件不一致"
    assert manifest["stroke"] == "currentColor"


# --------------------------------------------------------------------------
# 5. 对比度（WCAG 1.4.3 / 1.4.11）
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "fg,bg",
    [
        ("--color-text", "--color-surface"),
        ("--color-text", "--color-page"),
        ("--color-text-secondary", "--color-surface"),
        ("--color-on-primary", "--color-primary"),
        ("--color-on-danger", "--color-danger"),
        ("--color-on-warning", "--color-warning"),
        ("--color-on-success", "--color-success"),
        ("--color-info", "--color-info-soft"),
        ("--color-danger", "--color-danger-soft"),
        ("--color-warning", "--color-warning-soft"),
        ("--color-success", "--color-success-soft"),
    ],
)
def test_text_contrast_meets_wcag(tokens: dict, fg: str, bg: str) -> None:
    ratio = contrast_ratio(tokens["flat"][fg], tokens["flat"][bg])
    assert ratio >= 4.5, f"{fg} / {bg} 对比度 {ratio:.2f} < 4.5:1"


def test_focus_ring_contrast_meets_non_text_rule(tokens: dict) -> None:
    """焦点环与相邻色需 ≥ 3:1（WCAG 1.4.11）。"""
    ratio = contrast_ratio(tokens["flat"]["--color-ring"], tokens["flat"]["--color-page"])
    assert ratio >= 3.0, f"焦点环对比度 {ratio:.2f} < 3:1"
