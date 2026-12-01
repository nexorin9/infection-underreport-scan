"""主屏（候选表格）回归：接真实数据 + 四态 + 状态列 + 分页 + 纪律。

对应任务 id 15 的验收要求：

1. **过滤条件与后端参数一一对应** —— 界面发的查询参数名，必须与
   ``GET /api/candidates`` 的路由签名**逐字相同**（这条直接对着 FastAPI
   的路由签名断言，不是对着文档抄一遍）；
2. **候选表格是主屏唯一主角** —— 表头列数与每行单元格数一致（不错位）；
3. **四态** —— 加载（骨架屏）/ 空（给下一步动作与投递目录）/ 错（稳定错误码
   + 院方可执行的动作）/ 禁用（状态不允许的动作，禁用要说清为什么）；
4. **结论四值与状态** —— 色 + 图标 + 文字三重表达，颜色不单独承载信息；
5. **分页** —— 候选超过一页时能翻页（每页 50 条）；
6. **纪律** —— 不出裸色值 / 不用 emoji / 图标只用本地 Lucide 精灵。

这些断言是**静态检查 + 接口对拍**，不依赖浏览器；真实渲染由
``scripts/capture_main_screen.py`` 采集到 ``docs/screenshots/``。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from infection_scan import error_codes
from infection_scan.events import EventHub
from infection_scan.server import InfectionScanService, create_app
from infection_scan.store import open_store

PROJECT_ROOT = Path(__file__).resolve().parents[1]
STATIC = PROJECT_ROOT / "web" / "static"
INDEX_HTML = STATIC / "index.html"
APP_CSS = STATIC / "app.css"
APP_JS = STATIC / "app.js"


@pytest.fixture(scope="module")
def html() -> str:
    assert INDEX_HTML.is_file(), f"缺少主屏页：{INDEX_HTML}"
    return INDEX_HTML.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def css() -> str:
    assert APP_CSS.is_file(), f"缺少主屏样式：{APP_CSS}"
    return APP_CSS.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def js() -> str:
    assert APP_JS.is_file(), f"缺少主屏脚本：{APP_JS}"
    return APP_JS.read_text(encoding="utf-8")


@pytest.fixture()
def service(tmp_path) -> InfectionScanService:
    store = open_store(tmp_path / "main-screen.sqlite3")
    return InfectionScanService(store, hub=EventHub(buffer_size=64))


@pytest.fixture()
def client(service: InfectionScanService) -> TestClient:
    app = create_app(service=service)
    with TestClient(app) as test_client:
        yield test_client


# --------------------------------------------------------------------------
# 1. 过滤条件与后端参数一一对应
# --------------------------------------------------------------------------


def test_frontend_query_params_match_backend_route_params(tmp_path) -> None:
    """界面的筛选参数名必须与后端路由签名逐字相同。

    这条对着 **FastAPI 路由签名**断言：后端改了参数名而界面没跟上，
    这里立刻红 —— 不会等到院感科发现「筛不出候选」。
    """

    from infection_scan.server import create_app as _create_app

    app = _create_app(
        service=InfectionScanService(open_store(tmp_path / "params.sqlite3"))
    )
    route = next(
        r for r in app.routes if getattr(r, "path", "") == "/api/candidates"
    )
    backend_params = {field.name for field in route.dependant.query_params}
    assert backend_params == {"period", "dept", "status", "limit", "offset"}

    frontend_params = set(re.findall(r'params\.set\("([^"]+)"', APP_JS.read_text(encoding="utf-8")))
    assert frontend_params == backend_params, (
        f"界面参数 {sorted(frontend_params)} 与后端 {sorted(backend_params)} 不一致"
    )


def test_frontend_calls_only_registered_endpoints(js: str) -> None:
    """只调登记过的接口；不发裸 XHR。

    **登记清单随功能增长**：候选列表 / 告警 / 取值面之外，台账视图与周报
    视图各自调自己的只读端点（``/api/ledger``、``/api/report``）。端点
    清单是「白名单」，新增只读端点必须先登记到这里 —— 登记之外的一律
    当成「未登记的接口」红掉。
    """

    assert "XMLHttpRequest" not in js, "不得直接发 XHR"
    endpoints = set(re.findall(r'fetch\("(/api/[a-z-]+)', js))
    allowed = {
        "/api/candidates",
        "/api/alerts",
        "/api/meta",
        "/api/ledger",
        "/api/report",
    }
    assert endpoints <= allowed, f"调了未登记的接口：{sorted(endpoints - allowed)}"
    assert "/api/candidates" in endpoints, "主屏没有拉候选列表"
    assert "/api/meta" in endpoints, "筛选取值面没接 /api/meta"
    assert "/api/ledger" in endpoints, "台账视图没拉台账"
    assert "/api/report" in endpoints, "周报视图没拉周报"


def test_candidates_request_carries_paging_params(js: str) -> None:
    """分页参数必须真的发出去（offset / limit），不是只在前端算。"""

    assert 'params.set("limit"' in js
    assert 'params.set("offset"' in js
    assert "gotoPage" in js, "缺翻页逻辑"


# --------------------------------------------------------------------------
# 2. 表格结构：主角位 + 列不错位
# --------------------------------------------------------------------------


def test_table_columns_match_rendered_cells(html: str, js: str) -> None:
    """**候选表**表头列数 = 每行渲染的单元格数（不错位）。

    **只看候选表**：台账视图与周报视图各有自己的表（列不同、渲染函数
    不同），把三张表的表头混在一起数就失去意义了 —— 这里按 ``<table
    class="table">`` 取出候选表再数。
    """

    candidate_table = html.split('<table class="table">')[1].split("</table>")[0]
    columns = re.findall(r'<th scope="col"', candidate_table)
    assert len(columns) == 8, f"候选表表头列数应为 8，实际 {len(columns)}"

    build_row = js.split("function buildRow(")[1].split("\n  function ")[0]
    cells = len(re.findall(r"row\.appendChild\(", build_row))
    assert cells == len(columns), f"每行渲染 {cells} 个单元格，表头 {len(columns)} 列"


def test_required_columns_are_present(html: str) -> None:
    """任务要求的列一个都不能少：病例键 / 科室 / 结论 / 依据 / 状态 / 操作。"""

    for header in ("病例键", "科室", "判定结论", "依据条款号", "状态", "操作"):
        assert header in html, f"缺「{header}」列"


def test_numeric_columns_are_right_aligned(css: str) -> None:
    """数值列右对齐 + 等宽数字。"""

    assert "text-align: right" in css
    assert "font-variant-numeric: var(--font-numeric)" in css
    assert "position: sticky" in css, "表头未粘性固定"
    assert "tr:hover" in css, "缺行悬停态"
    assert 'tr[aria-selected="true"]' in css, "缺行选中态"


# --------------------------------------------------------------------------
# 3. 四态
# --------------------------------------------------------------------------


def test_four_states_have_real_slots(html: str, js: str) -> None:
    """加载 / 空 / 错三态各有真实插槽，脚本往里填内容。"""

    assert 'data-state="loading"' in html and "skeleton" in html, "缺骨架屏"
    assert 'id="empty-title"' in html and 'id="empty-inbox"' in html, "空态缺插槽"
    assert 'id="error-code-value"' in html and 'id="error-hint"' in html, "错态缺插槽"
    assert "setViewState(\"loading\")" in js
    assert "setViewState(\"empty\")" in js
    assert "setViewState(\"error\")" in js
    assert "setViewState(\"ready\")" in js


def test_empty_state_points_to_the_inbox(html: str, js: str) -> None:
    """空态给「下一步动作」与投递目录（检验科要知道把文件放进哪）。"""

    assert "投递目录" in js, "空态没告诉检验科投递目录"
    assert "inbox_dir" in js, "空态没读 /api/meta 的 inbox_dir"
    assert 'id="btn-reset-filter"' in html, "空态没给「清空筛选」的下一步动作"


def test_error_state_shows_stable_code_and_action(html: str, js: str) -> None:
    """错态给稳定错误码 + 院方可执行的动作（建议文案来自注册表）。"""

    assert "error_code" in js, "错态没显示错误码"
    assert "payload.hint" in js, "错态没显示修复建议"
    assert 'id="error-code-value"' in html
    assert 'id="error-hint"' in html


def test_meta_hints_match_the_shared_registry(client: TestClient) -> None:
    """界面拿到的建议文案 = 错误码注册表 = docs/error-codes.md 的真源。"""

    body = client.get("/api/meta").json()
    hints = body["error_hints"]
    assert hints, "没下发错误码建议"
    for code, hint in hints.items():
        assert hint == error_codes.hint_for(code), (
            f"{code} 的建议文案与注册表不一致：界面 {hint!r} vs 注册表 "
            f"{error_codes.hint_for(code)!r}"
        )
    assert "SERVER_UNREACHABLE" in hints, "缺「连不上常驻服务」的界面建议"


def test_meta_returns_filter_facets(client: TestClient) -> None:
    """筛选取值面：科室 / 月份 / 状态 / 口径版本 / 每页条数。"""

    body = client.get("/api/meta").json()
    assert body["ok"] is True
    for key in ("depts", "periods", "statuses", "inbox_dir", "rule_version", "page_size"):
        assert key in body, f"/api/meta 缺 {key}"
    values = {item["value"] for item in body["statuses"]}
    assert {"draft", "confirmed", "reported"} <= values
    assert body["page_size"] == 50


# --------------------------------------------------------------------------
# 4. 结论四值与状态：色 + 图标 + 文字
# --------------------------------------------------------------------------


def test_four_verdicts_have_icon_and_chinese_label(js: str) -> None:
    """四值结论各配一个图标与一句中文（颜色不单独承载信息）。"""

    for verdict in ("complete", "missing", "conflict", "undetermined"):
        match = re.search(rf'{verdict}:\s*\{{[^}}]*icon:\s*"(i-[a-z0-9-]+)"[^}}]*label:\s*"([^"]+)"', js)
        assert match, f"结论 {verdict} 缺图标或中文标签"
        assert re.search(r"[一-鿿]", match.group(2)), f"结论 {verdict} 的标签不是中文"


def test_statuses_have_icon_and_chinese_label(js: str) -> None:
    """状态徽标各配一个图标与一句中文。"""

    for status in ("draft", "confirmed", "reported", "returned", "rejected", "withdrawn"):
        match = re.search(rf'{status}:\s*\{{[^}}]*icon:\s*"(i-[a-z0-9-]+)"[^}}]*label:\s*"([^"]+)"', js)
        assert match, f"状态 {status} 缺图标或中文标签"


def test_badge_classes_exist_in_css(css: str) -> None:
    """脚本用到的每个徽标 class 都要在样式里定义（否则退化成无样式文字）。"""

    for cls in (
        "verdict--complete",
        "verdict--missing",
        "verdict--conflict",
        "verdict--undetermined",
        "status--draft",
        "status--confirmed",
        "status--reported",
        "status--returned",
        "status--rejected",
        "status--withdrawn",
        "status--pending",
    ):
        assert f".{cls}" in css, f"样式缺 .{cls}"


# --------------------------------------------------------------------------
# 5. 状态列与禁用态
# --------------------------------------------------------------------------


def test_action_is_enabled_only_when_state_allows(js: str) -> None:
    """写回动作按状态启用 / 禁用，禁用时给出原因。"""

    assert "function actionFor(" in js
    assert "尚未经院感医师确认，不能写回上报" in js, "草稿态禁用理由缺失"
    assert "已上报并拿到回执号，无需重投" in js, "已上报态禁用理由缺失"
    assert "部署环境还没配写回接口" in js, "写回接口未配置时的禁用理由缺失"
    assert 'candidate.status' in js and 'candidate.write_back_status' in js
    assert js.count("enabled:") >= 4, "四种状态分支没有各自的启用/禁用判定"


def test_disabled_buttons_explain_why_in_html(html: str) -> None:
    """禁用按钮要带原因（aria-disabled + title）。"""

    disabled = re.findall(r"<button[^>]*aria-disabled=\"true\"[^>]*>", html)
    assert disabled, "缺禁用态按钮"
    for tag in disabled:
        assert "title=" in tag, "禁用按钮未说明原因"


def test_no_automatic_advance_in_frontend(js: str) -> None:
    """界面不得自动推进状态：写回请求只由显式点击触发。"""

    assert "setInterval" not in js, "不得有定时轮询（系统不自动推进）"
    post_calls = re.findall(r'window\.fetch\(url, \{\s*method: "POST"', js)
    assert len(post_calls) == 1, "写回请求应只有一处（runAction）"
    run_action = js.split("function runAction(")[1].split("\n  function ")[0]
    assert 'method: "POST"' in run_action, "写回请求不在 runAction 里"
    assert "runAction(" in js.split("function runAction(")[0], "runAction 没人调用"
    assert 'addEventListener("click"' in run_action or "runAction(action.key" in js


# --------------------------------------------------------------------------
# 6. 纪律：令牌、无 emoji、本地图标
# --------------------------------------------------------------------------


def test_no_bare_colour_values_in_frontend(js: str, html: str) -> None:
    """界面代码里不出现裸色值（色值一律走 tokens.css 的令牌）。

    精灵图标的 ``href="#i-…"`` 不是色值（``#`` 后第一位不是十六进制数字），
    因此这里可以一票否决，不用开白名单。
    """

    pattern = re.compile(r"#[0-9a-fA-F]{3,8}\b")
    for name, text in (("app.js", js), ("index.html", html)):
        hits = pattern.findall(text)
        assert not hits, f"{name} 出现裸色值：{hits[:5]}"


def test_no_emoji_as_icon(js: str, html: str) -> None:
    """emoji 不得作图标。

    **匹配式只用转义写法**：源码里直接写 emoji 字面量，自己就先违规了
    （界面代码不得出现 emoji 字面量 —— 体检脚本扫的是源码文本）。
    """

    emoji = re.compile(
        "["
        "\U0001F300-\U0001FAFF"
        "\u2600-\u27BF"
        "\u2B00-\u2BFF"
        "\uFE0F"
        "]"
    )
    assert not emoji.search(js), "app.js 出现 emoji"
    assert not emoji.search(html), "index.html 出现 emoji"


def test_icons_come_from_local_sprite(js: str, html: str) -> None:
    """图标只用本地 Lucide 精灵。"""

    assert 'use.setAttribute("href", "#"' in js, "图标没走本地精灵"
    assert re.search(r'"i-[a-z0-9-]+"', js), "脚本里没有本地图标名"
    for cdn in ("cdn.jsdelivr.net", "unpkg.com", "cdnjs", "fonts.googleapis.com"):
        assert cdn not in html, f"引用了外部资源 {cdn}"
        assert cdn not in js, f"引用了外部资源 {cdn}"


def test_focus_visible_covers_new_controls(css: str) -> None:
    """新增控件也要有焦点可见样式。"""

    assert ".toast__close:focus-visible" in css, "轻提示关闭按钮缺焦点态"
    assert ".btn:focus-visible" in css, "按钮缺焦点态"
    assert not re.search(r"outline\s*:\s*none", css), "出现 outline: none"
