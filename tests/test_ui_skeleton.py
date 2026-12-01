"""视觉骨架回归：结构、七态、响应式列折叠与「不接业务接口」纪律。

对应 `uis/UI_BASELINE.md` 第一、二、三条（令牌先行 / 一屏一个主角 / 七态齐备）
与任务 3 的验收要求：骨架必须给出可核对的结构，而不是一张截图。

这些断言全部是**静态检查**，不依赖浏览器；真实渲染由
`scripts/capture_skeleton_screenshots.py` 采集到 `docs/screenshots/`。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
STATIC = PROJECT_ROOT / "web" / "static"
INDEX_HTML = STATIC / "index.html"
APP_CSS = STATIC / "app.css"
APP_JS = STATIC / "app.js"


@pytest.fixture(scope="module")
def html() -> str:
    assert INDEX_HTML.is_file(), f"缺少骨架页：{INDEX_HTML}"
    return INDEX_HTML.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def css() -> str:
    assert APP_CSS.is_file(), f"缺少骨架样式：{APP_CSS}"
    return APP_CSS.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def js() -> str:
    assert APP_JS.is_file(), f"缺少骨架脚本：{APP_JS}"
    return APP_JS.read_text(encoding="utf-8")


# --------------------------------------------------------------------------
# 1. 结构：三栏骨架 + 页头筛选与读数位
# --------------------------------------------------------------------------


def test_skeleton_has_three_column_workbench(css: str, html: str) -> None:
    """三栏：候选表格（主角）/ 判定链进度带 / 要素级证据卡。"""
    assert "grid-template-areas" in css
    assert re.search(r'"table\s+chain\s+evidence"', css), "三栏区域名不符"
    for area in ("table", "chain", "evidence"):
        assert f"grid-area: {area};" in css, f"缺少 {area} 的区域绑定"
        assert f'class="panel panel--{area}' in html, f"缺 {area} 栏容器"


def test_header_has_filters_and_rate_readout(html: str) -> None:
    """页头含科室 / 监测月份筛选与「本周漏报率」读数位。"""
    assert 'id="f-dept"' in html, "缺科室筛选"
    assert 'id="f-period"' in html, "缺监测月份筛选"
    assert "本周漏报率" in html, "缺漏报率读数位"
    assert "§6.2.2" in html, "读数位未标注口径条款"


def test_candidate_table_is_the_protagonist(html: str, css: str) -> None:
    """候选表格是真 DOM：粘性表头 + 行悬停 + 数值右对齐等宽数字。"""
    assert "<table class=\"table\">" in html, "缺真实表格结构"
    assert "<thead>" in html and "<tbody" in html
    assert re.search(r"thead th\s*\{[^}]*position:\s*sticky", css), "表头未粘性固定"
    assert "tr:hover" in css, "缺行悬停态"
    assert "font-variant-numeric: var(--font-numeric)" in css, "数值列未用 tabular-nums"
    assert "text-align: right" in css, "数值列未右对齐"


def test_verdict_and_status_use_colour_icon_and_text(js: str) -> None:
    """状态不得只靠颜色承载：每个徽标都要有图标 + 文字。

    **任务 15 之后**：徽标不再写死在 HTML 里（表体由 ``app.js`` 按接口
    返回渲染），徽标词表落在脚本的映射表里 —— 断言对象随之改成映射表：
    四值结论与六种状态各配一个 Lucide 图标名 + 一句中文标签。
    """
    for key in ("complete", "missing", "conflict", "undetermined"):
        match = re.search(
            rf'{key}:\s*\{{[^}}]*icon:\s*"(i-[a-z0-9-]+)"[^}}]*label:\s*"([^"]+)"', js
        )
        assert match, f"结论 {key} 缺图标或中文标签"
        assert re.search(r"[一-鿿]", match.group(2)), f"结论 {key} 的标签不是中文"
    for key in ("draft", "confirmed", "reported", "returned", "rejected", "withdrawn"):
        match = re.search(
            rf'{key}:\s*\{{[^}}]*icon:\s*"(i-[a-z0-9-]+)"[^}}]*label:\s*"([^"]+)"', js
        )
        assert match, f"状态 {key} 缺图标或中文标签"


# --------------------------------------------------------------------------
# 2. 七态齐备
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "marker,label",
    [
        (":hover", "悬停"),
        (":active", "按下"),
        (":focus-visible", "焦点可见"),
        (":disabled", "禁用"),
        ('[aria-busy="true"]', "加载"),
        ("is-empty", "空"),
        ("is-error", "错"),
    ],
)
def test_seven_states_present(css: str, html: str, marker: str, label: str) -> None:
    assert marker in css or marker in html, f"缺{label}态（{marker}）"


def test_focus_visible_covers_every_interactive_element(css: str) -> None:
    """可交互元素都要有焦点可见样式，且不得出现 outline: none 了事。"""
    assert not re.search(r"outline\s*:\s*none", css), "出现 outline: none"
    focused = set(re.findall(r"([.:\w\[\]=\"'-]+):focus-visible", css))
    for required in (".btn", ".input", ".topnav__item"):
        assert any(f.startswith(required) for f in focused), f"{required} 缺焦点态"


def test_disabled_elements_explain_why(html: str) -> None:
    """禁用态要说明为什么不可点（aria-disabled + title）。"""
    disabled = re.findall(r"<button[^>]*aria-disabled=\"true\"[^>]*>", html)
    assert disabled, "缺禁用态按钮"
    for tag in disabled:
        assert "title=" in tag, "禁用按钮未说明原因"


# --------------------------------------------------------------------------
# 3. 响应式四档与列折叠
# --------------------------------------------------------------------------


@pytest.mark.parametrize("width", ["1200", "1024", "768", "390"])
def test_responsive_breakpoints_exist(css: str, width: str) -> None:
    assert f"@media (max-width: {width}px)" in css, f"缺 {width} 档断点"


def test_hidden_columns_hide_cells_not_only_headers(html: str, js: str) -> None:
    """折叠列时表头与单元格必须一起隐藏，否则表体与表头错位。

    **任务 15 之后**：表体由 ``app.js`` 按接口返回渲染（不再有静态占位行），
    因此断言对象改成「表头列数 = 每行渲染的单元格数」，并且每列都要在
    脚本里真的建出对应单元格。
    """
    columns = re.findall(r'<th scope="col" class="(col-[a-z]+)"', html)
    assert len(columns) >= 8, "列定义过少"

    build_row = js.split("function buildRow(")[1].split("\n  function ")[0]
    build_action = js.split("function buildActionCell(")[1].split("\n  function ")[0]
    cells = len(re.findall(r"row\.appendChild\(", build_row))
    assert cells == len(columns), f"每行渲染 {cells} 个单元格，表头 {len(columns)} 列"

    for column in columns:
        assert f'"{column} ' in build_row or f'"{column} ' in build_action, (
            f"列 {column} 在脚本里没有对应单元格（折叠后会错位）"
        )


# --------------------------------------------------------------------------
# 4. 纪律：不接业务接口、不用 emoji、不出裸值
# --------------------------------------------------------------------------


def test_skeleton_calls_only_registered_endpoints(js: str) -> None:
    """只调登记过的只读端点；不发裸 XHR；事件流连接位仍在。

    **任务 15 之后**：主屏接了真实候选列表（``/api/candidates``）与筛选取值面
    （``/api/meta``），顶部告警区仍只调 ``/api/alerts``。纪律从「不许调业务
    接口」变成「只许调这几个登记过的端点」。

    **任务 46 之后**：台账视图与周报视图各接自己的只读端点
    （``/api/ledger``、``/api/report``），一并登记进白名单；白名单之外的
    端点仍然一律红掉。
    """

    assert "XMLHttpRequest" not in js, "不得直接发 XHR"
    assert "EventSource" in js, "缺事件流连接位"

    endpoints = set(re.findall(r'fetch\("(/api/[a-z-]+)', js))
    allowed = {
        "/api/candidates",
        "/api/alerts",
        "/api/meta",
        "/api/ledger",
        "/api/report",
    }
    assert endpoints <= allowed, f"调了未登记的接口：{sorted(endpoints - allowed)}"
    for forbidden in ("/api/health", "/api/scan", "/api/upload"):
        assert forbidden not in js, f"不得调未登记的接口 {forbidden}"


def test_skeleton_uses_local_icons_only(html: str) -> None:
    """图标只用本地 Lucide 精灵，不得引用外部 CDN。"""
    assert "http://" not in html.replace("http://www.w3.org/2000/svg", "")
    for cdn in ("cdn.jsdelivr.net", "unpkg.com", "cdnjs", "fonts.googleapis.com"):
        assert cdn not in html, f"引用了外部资源 {cdn}"
    symbols = re.findall(r'<symbol id="i-([a-z0-9-]+)"', html)
    assert len(symbols) >= 20, f"图标精灵条目过少：{len(symbols)}"


def test_skeleton_references_both_token_and_component_stylesheets(html: str) -> None:
    assert 'href="./tokens.css"' in html, "未引用令牌文件"
    assert 'href="./app.css"' in html, "未引用组件样式"
    assert 'src="./app.js"' in html, "未引用骨架脚本"
