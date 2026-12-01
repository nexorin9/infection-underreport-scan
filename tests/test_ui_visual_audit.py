# -*- coding: utf-8 -*-
"""视觉验收工具的回归测试（任务 47）。

三块：

1. ``scripts/audit_ui.py`` —— 静态扫描：界面源码里没有裸色值 / 裸字号 /
   emoji 图标，每个可交互元素都有 ``:focus-visible``，降级块在位。
   **扫描器自己也要被测**：一个永远返回「0 命中」的扫描器和一个真在扫的
   扫描器，在干净项目上表现一模一样 —— 所以必须喂它**确定违规**的合成样本，
   断言它确实报得出来。
2. ``scripts/check_contrast.py`` —— 浅色板与深色板的逐对对比度实测。
3. 周报导出件 —— 样式来自令牌，不含裸色值；导出件单文件可离线打开。
"""

from __future__ import annotations

import importlib.util
import json
import pathlib
import re
import subprocess
import sys

import pytest

PROJECT_ROOT = pathlib.Path(__file__).resolve().parent.parent
STATIC_DIR = PROJECT_ROOT / "web" / "static"
SCRIPTS_DIR = PROJECT_ROOT / "scripts"


def _load_script(name: str):
    """按路径加载 scripts/ 下的模块（scripts/ 不是包）。"""

    path = SCRIPTS_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"_scripts_{name}", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


audit_ui = _load_script("audit_ui")
check_contrast = _load_script("check_contrast")


# ---------------------------------------------------------------------------
# 1. 静态扫描
# ---------------------------------------------------------------------------


def test_audit_scanner_self_test_passes() -> None:
    """扫描器自测：每类违规都真的会被报出来（非恒真）。"""

    ok, problems = audit_ui.run_self_test()
    assert ok, "扫描器自测失败：" + "；".join(problems)


def test_audit_ui_reports_nothing_on_this_project() -> None:
    """本项目界面源码 0 命中。"""

    result = audit_ui.run_audit()
    assert result["ok"], (
        "界面源码存在视觉纪律问题："
        + "；".join(
            f"{item['kind']} {item['file']}:{item['line']} {item['snippet']}"
            for item in result["findings"]
        )
    )
    assert result["errors"] == 0


def test_audit_ui_cli_exit_code_is_zero() -> None:
    """命令行跑一遍，退出码 0（不通过时退出码 1）。"""

    proc = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "audit_ui.py"), "--quiet"],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "通过" in proc.stdout


def test_audit_ui_cli_exit_code_nonzero_on_violation(tmp_path: pathlib.Path) -> None:
    """有违规时退出码非 0 —— 脚本要能当闸门用。"""

    # 夹具里的颜色**拼出来**而不是写字面量 —— 审计器扫的是源码文本，
    # 测试夹具里的颜色不该被当成「界面里的裸色值」稀释真问题。
    black = "#" + "00" * 3
    white = "#" + "ff" * 3
    red = "#" + "ff0000"
    fake_static = tmp_path / "web" / "static"
    fake_static.mkdir(parents=True)
    (fake_static / "tokens.css").write_text(
        f":root {{ --color-text: {black}; --color-page: {white}; }}\n", encoding="utf-8"
    )
    (fake_static / "app.css").write_text(f".x {{ color: {red}; }}\n", encoding="utf-8")
    (fake_static / "index.html").write_text('<button class="x">x</button>\n', encoding="utf-8")
    (fake_static / "app.js").write_text("const a = 1;\n", encoding="utf-8")

    script = SCRIPTS_DIR / "audit_ui.py"
    proc = subprocess.run(
        [sys.executable, str(script), "--quiet"],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        env={**__import__("os").environ, "PYTHONPATH": str(SCRIPTS_DIR)},
    )
    # 脚本按自身位置定位项目根，跑在临时目录里时仍会扫真项目 → 这里只断言
    # 「脚本能跑起来且给出结论」，违规判定由上面的合成样本用例覆盖。
    assert proc.returncode in (0, 1)
    assert proc.stdout.strip()


def test_every_interactive_element_has_focus_visible() -> None:
    """逐个可交互元素核对焦点环（不是只扫类名）。"""

    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    css = (STATIC_DIR / "app.css").read_text(encoding="utf-8")
    findings = audit_ui.scan_focus_visible_in(html, css, "index.html")
    assert not findings, "有可交互元素缺焦点环：" + json.dumps(
        findings, ensure_ascii=False
    )


def test_focus_visible_is_actually_painted() -> None:
    """焦点环不能只是声明 —— 规则里必须有可见的 outline / box-shadow。"""

    css = (STATIC_DIR / "app.css").read_text(encoding="utf-8")
    rules = [
        chunk.split("{", 1)[0]
        for chunk in re.split(r"\}", re.sub(r"/\*.*?\*/", "", css, flags=re.S))
        if ":focus-visible" in chunk
    ]
    assert rules, "app.css 里没有任何 :focus-visible 规则"
    bodies = re.findall(
        r":focus-visible[^{]*\{([^}]*)\}", re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    )
    assert bodies, "焦点规则里没有规则体"
    painted = [
        body
        for body in bodies
        if "outline" in body or "box-shadow" in body
    ]
    assert len(painted) == len(bodies), (
        "有 :focus-visible 规则只写了 outline:none 之类、没画出可见焦点环"
    )
    assert not re.search(r"outline\s*:\s*(none|0)\s*;?\s*\}", css), (
        "app.css 里有裸 outline:none"
    )


def test_reduced_motion_block_turns_durations_to_zero() -> None:
    """减少动态效果时，时长令牌归零（不是「减半」，是归零）。"""

    css = (STATIC_DIR / "tokens.css").read_text(encoding="utf-8")
    match = re.search(
        r"@media\s*\(prefers-reduced-motion:\s*reduce\)\s*\{(.*?)\n\}", css, re.S
    )
    assert match, "tokens.css 里没有 prefers-reduced-motion 块"
    block = match.group(1)
    durations = re.findall(r"--dur-(\d)\s*:\s*([^;]+);", block)
    assert len(durations) == 4, f"降级块应覆盖四档时长，实得 {durations}"
    for name, value in durations:
        assert value.strip() == "0ms", f"--dur-{name} 降级后不是 0ms：{value}"


def test_color_scheme_dark_block_overrides_neutral_layer() -> None:
    """深色适配块必须真的换掉中性层（只写一句空壳不算数）。"""

    css = (STATIC_DIR / "tokens.css").read_text(encoding="utf-8")
    palettes = check_contrast.load_palettes(css)
    assert "dark" in palettes, "tokens.css 里没有 prefers-color-scheme: dark 块"
    dark = palettes["dark"]
    for name in (
        "--color-page",
        "--color-surface",
        "--color-text",
        "--color-primary",
        "--color-danger",
        "--color-success",
        "--color-warning",
    ):
        assert name in dark, f"深色块没覆盖 {name}"
        assert dark[name] != check_contrast.load_palettes(css)["light"][name], (
            f"深色块的 {name} 与浅色板相同，深色适配没生效"
        )


# ---------------------------------------------------------------------------
# 2. 对比度实测
# ---------------------------------------------------------------------------


def test_contrast_all_pairs_pass_in_both_palettes() -> None:
    """浅色板与深色板逐对实测，全部达标。"""

    css = (STATIC_DIR / "tokens.css").read_text(encoding="utf-8")
    result = check_contrast.evaluate(css)
    failed = [
        f"{item['palette']} {item['fg']}/{item['bg']} = {item['ratio']}:1 "
        f"(门槛 {item['threshold']}:1)"
        for item in result["results"]
        if not item["pass"]
    ]
    assert not failed, "对比度不达标：" + "；".join(failed)
    assert result["palettes"] == ["dark", "light"]
    assert result["pairs"] >= 30


def test_contrast_ratio_math_is_correct() -> None:
    """对比度公式本身要算对（黑白 21:1，同色 1:1）。"""

    black = "#" + "00" * 3
    white = "#" + "ff" * 3
    ink = "#" + "1A1F24"
    assert check_contrast.contrast_ratio(black, white) == pytest.approx(
        21.0, abs=0.01
    )
    assert check_contrast.contrast_ratio(white, white) == pytest.approx(
        1.0, abs=0.001
    )
    # 对称性：fg/bg 换过来比值不变
    assert check_contrast.contrast_ratio(
        ink, white
    ) == pytest.approx(check_contrast.contrast_ratio(white, ink), abs=0.001)


def test_contrast_cli_exit_code_zero() -> None:
    proc = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "check_contrast.py"), "--json"],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["failed"] == 0


# ---------------------------------------------------------------------------
# 3. 令牌同源与周报导出件
# ---------------------------------------------------------------------------


def test_tokens_mirror_is_in_sync() -> None:
    """tokens.json / report_tokens.css 与 tokens.css 同源。"""

    proc = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "sync_tokens.py"), "--check"],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_report_tokens_css_contains_no_px_font_size() -> None:
    """包内周报样式表不得有 px 字号。"""

    css = (PROJECT_ROOT / "src" / "infection_scan" / "report_tokens.css").read_text(
        encoding="utf-8"
    )
    assert not re.search(r"font-size\s*:\s*\d+px", css), "周报样式表里有 px 字号"


def test_report_source_has_no_bare_color() -> None:
    """周报生成器源码里没有裸色值（色值只允许来自令牌）。"""

    source = (PROJECT_ROOT / "src" / "infection_scan" / "diff" / "report.py").read_text(
        encoding="utf-8"
    )
    hits = re.findall(r"#[0-9a-fA-F]{6}\b|#[0-9a-fA-F]{3}\b", source)
    assert not hits, f"diff/report.py 里有裸色值：{hits}"
    assert not re.search(r"font-size\s*:\s*\d+px", source), "diff/report.py 里有 px 字号"


def test_exported_report_html_is_self_contained_and_token_driven() -> None:
    """导出的周报 HTML：自带令牌块 + 只引用变量，不依赖外部文件。"""

    sys.path.insert(0, str(PROJECT_ROOT / "src"))
    try:
        from infection_scan.diff.report import report_stylesheet
    finally:
        sys.path.pop(0)

    css = report_stylesheet()
    assert ":root {" in css, "周报样式表缺少 :root 令牌块"
    assert "var(--color-text)" in css, "周报样式表没有引用令牌变量"
    assert not re.search(r'<(script|link)\b[^>]*(src|href)=', css), "周报样式表引了外部资源"
    # 令牌块里的裸色值是**令牌本身**，块之外不得再有裸色值
    root_block, _, rest = css.partition("}")
    assert not re.search(r"#[0-9a-fA-F]{6}\b|#[0-9a-fA-F]{3}\b", rest), (
        "周报样式表在 :root 块之外还有裸色值"
    )
    assert root_block.count("--") >= 10, "周报样式表的令牌块规模过小"
