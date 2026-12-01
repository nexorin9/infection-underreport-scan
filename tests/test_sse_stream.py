"""判定链进度带 + SSE 逐步点亮（任务 id 44）。

三层验收，从「静态」一路验到「真浏览器里的真渲染」：

1. **静态**：五要素顺序固定（诊断 → 培养 → 手术 → 抗菌药物 → 体温）；
   SSE **按事件名订阅**（服务端每帧都带 ``event:``，``onmessage`` 收不到）；
   要素名不在词表内 → 整条丢弃（不按位置猜）；不出现定时轮询。
2. **接口对拍**：``/api/stream`` 推的 ``step_done`` 帧字段齐全
   （case_key / element / verdict / basis_ref / duration_ms / source_views）；
   缓冲区滚动时补一条 ``stream_gap`` 控制事件。
3. **真实渲染**（Playwright + Chromium + 真 uvicorn 服务 + 真 SSE）：
   五个方块**按序**点亮；结论冲突用警告语义色 + 图标 + 文字三重表达；
   **丢事件后标「状态未知，请点回放」而不是假状态**；来源视图清单可展开。

真实渲染是这一层唯一有说服力的证据：判定链是「边判边亮」的产品形态，
静态断言证明不了「点亮顺序对不对」「缺口标得对不对」。
"""

from __future__ import annotations

import json
import re
import socket
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from infection_scan.events import EventHub
from infection_scan.server import InfectionScanService, create_app
from infection_scan.store import open_store

PROJECT_ROOT = Path(__file__).resolve().parents[1]
STATIC = PROJECT_ROOT / "web" / "static"
INDEX_HTML = STATIC / "index.html"
APP_JS = STATIC / "app.js"
APP_CSS = STATIC / "app.css"
TOKENS_CSS = STATIC / "tokens.css"

#: 五要素顺序（与后端判定链执行顺序一致）
ELEMENTS = ["诊断", "培养", "手术", "抗菌药物", "体温"]

CASE_KEY = "9ae5a776899a8ffa#1"
BASIS_REF = "WS/T 312—2023 附录 A.2.2@v2"


# --------------------------------------------------------------------------
# 夹具
# --------------------------------------------------------------------------


@pytest.fixture(scope="module")
def html() -> str:
    return INDEX_HTML.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def js() -> str:
    return APP_JS.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def css() -> str:
    return APP_CSS.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def tokens() -> dict[str, str]:
    """tokens.css 的令牌表（浏览器里算出来的颜色要与它逐字一致）。"""

    text = TOKENS_CSS.read_text(encoding="utf-8")
    found = dict(re.findall(r"(--[a-z0-9-]+)\s*:\s*([^;]+);", text))
    return {key: value.strip() for key, value in found.items()}


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture(scope="module")
def server_factory(tmp_path_factory):
    """起真的常驻服务（真 SSE），按缓冲条数可调。

    ``buffer_size=2`` 用来造「缓冲区滚动 → 补不齐 → stream_gap」的场面。
    """

    import uvicorn

    started: list[SimpleNamespace] = []

    def _start(buffer_size: int = 64) -> SimpleNamespace:
        root = tmp_path_factory.mktemp(f"sse-{buffer_size}")
        store = open_store(root / "sse.sqlite3")
        hub = EventHub(buffer_size=buffer_size)
        service = InfectionScanService(store, hub=hub)
        app = create_app(service=service)
        port = _free_port()
        config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                    break
            except OSError:
                time.sleep(0.05)
        else:  # pragma: no cover - 起不来就是环境问题
            raise RuntimeError("常驻服务没起来")
        handle = SimpleNamespace(
            base_url=f"http://127.0.0.1:{port}",
            hub=hub,
            service=service,
            server=server,
            thread=thread,
        )
        started.append(handle)
        return handle

    yield _start

    for handle in started:
        handle.server.should_exit = True
        handle.thread.join(timeout=5)


@pytest.fixture(scope="module")
def browser():
    """真浏览器（Chromium）。每个用例自己起服务，避免用例之间互相污染事件缓冲。"""

    pytest.importorskip(
        "playwright.sync_api",
        reason="缺 playwright：pip install playwright && playwright install chromium",
    )
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        instance = playwright.chromium.launch()
        yield instance
        instance.close()


def _open_page(browser, server) -> object:
    """打开真页面并等事件流连上。"""

    page = browser.new_page(viewport={"width": 1440, "height": 900})
    page.goto(server.base_url + "/", wait_until="domcontentloaded")
    page.wait_for_function(
        "window.infectionScan && window.infectionScan.state.stream.status === 'live'",
        timeout=15000,
    )
    return page


def _publish_step(
    hub: EventHub,
    element: str,
    *,
    step_number: int,
    verdict: str = "complete",
    duration_ms: float = 1.25,
    status: str = "completed",
    error_code: str = "",
    source_views: tuple[str, ...] = ("LIS_培养视图", "HIS_诊断视图"),
    case_key: str = CASE_KEY,
) -> None:
    hub.publish(
        "step_done",
        case_key=case_key,
        element=element,
        verdict=verdict,
        basis_ref=BASIS_REF,
        duration_ms=duration_ms,
        data={
            "step_number": step_number,
            "status": status,
            "source_views": list(source_views),
            "rule_version": "v2",
            "error_code": error_code,
        },
    )


def _chain_snapshot(page) -> list[dict[str, str]]:
    """读回五个方块当前显示的内容。"""

    return page.evaluate(
        """() => Array.from(document.querySelectorAll('.chain__step')).map((row) => ({
            element: row.getAttribute('data-element'),
            state: row.getAttribute('data-state'),
            verdict: row.getAttribute('data-verdict') || '',
            text: row.querySelector('.chain__verdict').textContent,
            ms: row.querySelector('.chain__ms').textContent,
            basis: row.querySelector('.chain__basis').textContent,
            icon: (row.querySelector('.chain__flag use') || {}).getAttribute
                     ? row.querySelector('.chain__flag use').getAttribute('href')
                     : ''
        }))"""
    )


# --------------------------------------------------------------------------
# 1. 静态：顺序、订阅方式、纪律
# --------------------------------------------------------------------------


def test_five_elements_in_fixed_order_in_markup(html: str) -> None:
    """五要素顺序固定，且页面上带 data-element 供事件定位。"""

    found = re.findall(r'data-element="([^"]+)"', html)
    assert found == ELEMENTS, f"页面上的要素顺序应为 {ELEMENTS}，实际 {found}"
    assert html.count('class="chain__step"') == 5, "方块数应为 5"


def test_script_declares_same_order(js: str) -> None:
    """脚本里的顺序与页面一致（事件按 element 定位，顺序不能各写一套）。"""

    match = re.search(r"var CHAIN_ELEMENTS = \[([^\]]+)\]", js)
    assert match, "脚本没声明五要素顺序"
    declared = re.findall(r'"([^"]+)"', match.group(1))
    assert declared == ELEMENTS, f"脚本顺序 {declared} 与页面不一致"


def test_named_events_are_subscribed_by_name(js: str) -> None:
    """**必须按事件名订阅**：服务端每帧都带 ``event:``，onmessage 收不到。"""

    for event_type in ("step_done", "stream_gap", "candidate_changed"):
        assert f'addEventListener("{event_type}"' in js, f"没按名订阅 {event_type}"
    assert "new EventSource(\"/api/stream\"" in js, "没接 /api/stream"


def test_unknown_element_is_dropped_not_guessed(js: str) -> None:
    """要素名不在五要素词表内 → 整条丢弃（不按位置猜、不按到达顺序硬套）。"""

    guard = js.split("function applyStepDone(")[1].split("function ")[0]
    assert 'CHAIN_ELEMENTS.indexOf(element) === -1' in guard, "缺「未知要素整条丢弃」的守卫"
    assert "return;" in guard


def test_frontend_does_not_poll(js: str) -> None:
    """系统不自动推进：界面不得用定时轮询代替事件流。"""

    assert "setInterval" not in js, "不得有定时轮询"
    assert "EventSource" in js, "判定链靠 SSE 推，不靠轮询"


def test_conflict_has_icon_and_chinese_label(js: str) -> None:
    """结论四值在进度带上各配图标与中文（颜色不单独承载信息）。"""

    for verdict in ("complete", "missing", "conflict", "undetermined"):
        match = re.search(
            rf'{verdict}:\s*\{{[^}}]*icon:\s*"(i-[a-z0-9-]+)"[^}}]*label:\s*"([^"]+)"', js
        )
        assert match, f"结论 {verdict} 缺图标或中文标签"
        assert re.search(r"[一-鿿]", match.group(2)), f"结论 {verdict} 标签不是中文"


def test_chain_states_are_declared(js: str) -> None:
    """方块五态齐备（未开始 / 正在判定 / 已判定 / 已降级 / 状态未知）。"""

    for state in ("idle", "running", "done", "degraded", "unknown"):
        assert f"{state}:" in js, f"缺方块状态 {state}"
    assert "状态未知，请点回放" in js, "缺「状态未知，请点回放」文案"


def test_css_has_states_and_focus(css: str) -> None:
    """每个方块状态都有样式；展开按钮有焦点环。"""

    for state in ("idle", "running", "done", "degraded", "unknown"):
        assert f'.chain__step[data-state="{state}"]' in css, f"缺状态 {state} 的样式"
    assert ".chain__toggle:focus-visible" in css, "展开按钮缺焦点态"
    assert not re.search(r"outline\s*:\s*none", css), "出现 outline: none"


def test_conflict_uses_warning_semantic_colour(css: str, tokens: dict[str, str]) -> None:
    """**结论冲突用警告语义色**（本轮任务书要求），且色值走令牌。"""

    rule = css.split('.chain__step[data-state="done"][data-verdict="conflict"]')[1]
    assert "var(--color-warning)" in rule.split("}")[0], "conflict 方块没用警告语义色"
    assert tokens.get("--color-warning"), "令牌表缺 --color-warning"
    # 界面上不许出现裸色值
    pattern = re.compile(r"#[0-9a-fA-F]{3,8}\b")
    for name, text in (("app.js", APP_JS.read_text(encoding="utf-8")),
                       ("index.html", INDEX_HTML.read_text(encoding="utf-8"))):
        assert not pattern.findall(text), f"{name} 出现裸色值"


def test_motion_discipline(css: str) -> None:
    """动效纪律：方块点亮 180ms（--dur-2），面板 240ms（--dur-3）。"""

    assert "chain-light-up var(--dur-2)" in css, "方块点亮没用 180ms 档"
    assert "@keyframes chain-light-up" in css
    reduced = css.split("@media (prefers-reduced-motion: reduce)")[-1]
    assert ".chain__step," in reduced, "减少动态效果时方块动效没归零"


# --------------------------------------------------------------------------
# 2. 接口对拍：step_done 帧字段齐全 + stream_gap 控制事件
# --------------------------------------------------------------------------


def _read_sse(client: TestClient, url: str, headers: dict[str, str] | None = None) -> list[dict]:
    frames: list[dict] = []
    with client.stream("GET", url, headers=headers or {}) as response:
        buffer = ""
        for chunk in response.iter_text():
            buffer += chunk
            while "\n\n" in buffer:
                raw, buffer = buffer.split("\n\n", 1)
                frame: dict = {"id": None, "event": None, "data": None}
                for line in raw.splitlines():
                    if line.startswith("id: "):
                        frame["id"] = int(line[4:])
                    elif line.startswith("event: "):
                        frame["event"] = line[7:]
                    elif line.startswith("data: "):
                        frame["data"] = json.loads(line[6:])
                if frame["event"]:
                    merged = dict(frame["data"])
                    merged.update(frame["data"].get("data") or {})
                    merged["event"] = frame["event"]
                    merged["id"] = frame["id"]
                    frames.append(merged)
    return frames


def test_step_done_frame_carries_all_fields(tmp_path) -> None:
    """step_done 帧必须带齐界面直接渲染要用的字段。"""

    store = open_store(tmp_path / "frames.sqlite3")
    hub = EventHub(buffer_size=32)
    service = InfectionScanService(store, hub=hub)
    client = TestClient(create_app(service=service))

    for index, element in enumerate(ELEMENTS, start=1):
        _publish_step(hub, element, step_number=index)

    frames = _read_sse(client, "/api/stream?limit=5")
    assert len(frames) == 5
    assert [f["event"] for f in frames] == ["step_done"] * 5
    assert [f["element"] for f in frames] == ELEMENTS
    for frame in frames:
        assert frame["case_key"] == CASE_KEY
        assert frame["verdict"] in {"complete", "missing", "conflict", "undetermined"}
        assert frame["basis_ref"], "帧里必须有依据条款号"
        assert frame["duration_ms"] >= 0
        assert frame["source_views"], "帧里必须有来源视图清单"
        assert frame["step_number"] >= 1
        assert frame["status"] == "completed"


def test_gap_event_is_emitted_when_buffer_rolled(tmp_path) -> None:
    """缓冲区滚动 → 先推一条 stream_gap 说明缺了多少条（界面据此标状态未知）。"""

    store = open_store(tmp_path / "gap.sqlite3")
    hub = EventHub(buffer_size=2)
    service = InfectionScanService(store, hub=hub)
    client = TestClient(create_app(service=service))

    for index, element in enumerate(ELEMENTS, start=1):
        _publish_step(hub, element, step_number=index)

    frames = _read_sse(client, "/api/stream?limit=3")
    assert frames[0]["event"] == "stream_gap", "补不齐时必须先说明缺口"
    assert frames[0]["dropped"] == 3, "缺了 3 条（诊断 / 培养 / 手术）要写清楚"
    assert frames[0]["note"]
    # 还能补上的事件照样送到
    assert [f["element"] for f in frames[1:]] == ["抗菌药物", "体温"]


# --------------------------------------------------------------------------
# 3. 真实渲染：五格按序点亮 / 冲突三重表达 / 缺口标状态未知
# --------------------------------------------------------------------------


def test_five_blocks_light_up_in_order(browser, server_factory) -> None:
    """五个方块**按序**点亮：判完一个亮一个，下一个进入「正在判定」。"""

    server = server_factory(buffer_size=64)
    page = _open_page(browser, server)
    for index, element in enumerate(ELEMENTS):
        _publish_step(server.hub, element, step_number=index + 1, duration_ms=1.25)
        page.wait_for_selector(
            f'.chain__step[data-element="{element}"][data-state="done"]', timeout=15000
        )
        snapshot = _chain_snapshot(page)
        # 已判的按序 done，后面的还没判
        for position, row in enumerate(snapshot):
            if position <= index:
                assert row["state"] == "done", f"{row['element']} 应已点亮，实际 {row['state']}"
            elif position == index + 1:
                assert row["state"] == "running", (
                    f"{row['element']} 应为进行中，实际 {row['state']}"
                )
            else:
                assert row["state"] == "idle", f"{row['element']} 还不该动"

    final = _chain_snapshot(page)
    assert [row["element"] for row in final] == ELEMENTS
    assert all(row["state"] == "done" for row in final)
    assert all(row["ms"].endswith(" ms") for row in final), "每格要显示本步耗时"
    assert all(row["basis"] == "附录 A.2.2" for row in final), "每格要显示依据条款号"
    assert all(row["icon"].startswith("#i-") for row in final), "状态图标要换掉"
    page.close()


def test_conflict_step_shows_warning_icon_and_text(browser, server_factory) -> None:
    """结论冲突：**警告语义色 + 图标 + 文字**三重表达，不靠颜色单独承载信息。"""

    server = server_factory(buffer_size=64)
    page = _open_page(browser, server)
    _publish_step(
        server.hub,
        "培养",
        step_number=2,
        verdict="conflict",
        duration_ms=3.5,
    )
    page.wait_for_selector('.chain__step[data-element="培养"][data-state="done"]', timeout=15000)

    row = page.locator('.chain__step[data-element="培养"]')
    assert row.get_attribute("data-verdict") == "conflict"
    assert row.locator(".chain__verdict").text_content() == "来源冲突"
    assert row.locator(".chain__flag use").get_attribute("href") == "#i-triangle-alert"

    # 颜色：算出来的必须等于令牌里的警告色
    warning = _hex_to_rgb(TOKENS_CSS.read_text(encoding="utf-8"), "--color-warning")
    actual = row.locator(".chain__verdict").evaluate("el => getComputedStyle(el).color")
    assert actual == warning, f"冲突方块的颜色应为警告色 {warning}，实际 {actual}"

    # 三重表达：颜色之外还有图标与文字（颜色不能是唯一信息通道）
    assert row.locator(".chain__verdict").text_content() != ""
    assert row.locator(".chain__flag use").get_attribute("href") != ""
    page.close()


def _hex_to_rgb(tokens_text: str, name: str) -> str:
    """把 tokens.css 里的十六进制令牌换算成浏览器给出的 rgb() 形式。"""

    match = re.search(rf"{name}\s*:\s*(#[0-9a-fA-F]{{6}});", tokens_text)
    assert match, f"令牌 {name} 不是六位十六进制"
    value = match.group(1)[1:]
    red, green, blue = (int(value[i : i + 2], 16) for i in (0, 2, 4))
    return f"rgb({red}, {green}, {blue})"


def test_source_views_can_be_expanded(browser, server_factory) -> None:
    """每格可展开来源视图清单（这一格读了哪几张表）。"""

    server = server_factory(buffer_size=64)
    page = _open_page(browser, server)
    _publish_step(
        server.hub,
        "诊断",
        step_number=1,
        source_views=("HIS_诊断视图", "HIS_手术视图"),
    )
    page.wait_for_selector('.chain__step[data-element="诊断"][data-state="done"]', timeout=15000)

    row = page.locator('.chain__step[data-element="诊断"]')
    detail = row.locator(".chain__detail")
    assert detail.get_attribute("hidden") is not None, "展开区默认收起"

    row.locator(".chain__toggle").click()
    assert detail.get_attribute("hidden") is None, "点开没展开"
    assert row.locator(".chain__toggle").get_attribute("aria-expanded") == "true"
    texts = row.locator(".chain__sources li").all_text_contents()
    assert texts == ["HIS_诊断视图", "HIS_手术视图"], f"来源视图清单不对：{texts}"

    row.locator(".chain__toggle").click()
    assert detail.get_attribute("hidden") is not None, "再点一次应收起"
    page.close()


def test_degraded_step_shows_stable_error_code_and_action(browser, server_factory) -> None:
    """某步降级：方块标降级，并显示稳定错误码与院方可执行的动作。"""

    server = server_factory(buffer_size=64)
    page = _open_page(browser, server)
    # 等错误码建议文案取回来（界面告警文案与 docs/error-codes.md 同源）
    page.wait_for_function(
        "window.infectionScan.state.meta.error_hints"
        " && window.infectionScan.state.meta.error_hints.CHAIN_STEP_TIMEOUT",
        timeout=15000,
    )
    _publish_step(
        server.hub,
        "手术",
        step_number=3,
        verdict="undetermined",
        status="degraded",
        error_code="CHAIN_STEP_TIMEOUT",
        duration_ms=5000.0,
    )
    page.wait_for_selector('.chain__step[data-element="手术"][data-state="degraded"]', timeout=15000)

    row = page.locator('.chain__step[data-element="手术"]')
    assert "CHAIN_STEP_TIMEOUT" in row.locator(".chain__verdict").text_content()
    row.locator(".chain__toggle").click()
    note = row.locator(".chain__detail-note")
    assert "CHAIN_STEP_TIMEOUT" in note.text_content()
    assert note.text_content().strip() != "CHAIN_STEP_TIMEOUT", "要给出院方可执行的动作，不只给码"
    page.close()


def test_lost_events_mark_unknown_instead_of_fake_state(browser, server_factory) -> None:
    """**丢事件后标「状态未知，请点回放」，不显示假状态。**

    场面：缓冲区只留 2 条，页面连上时前 3 条（诊断 / 培养 / 手术）已被挤掉 ——
    服务端先推一条 ``stream_gap``，界面把拿不到结论的三格标成「状态未知」，
    **不能**显示成「未开始」（= 还没判）或「已判定」（= 假状态）。
    """

    server = server_factory(buffer_size=2)
    for index, element in enumerate(ELEMENTS, start=1):
        _publish_step(server.hub, element, step_number=index)

    page = _open_page(browser, server)
    page.wait_for_selector('.chain__step[data-element="体温"][data-state="done"]', timeout=15000)
    snapshot = _chain_snapshot(page)
    gap_note = page.locator("#chain-note-gap")
    gap_note_text = gap_note.text_content() or ""
    gap_note_visible = gap_note.is_visible()
    page.close()

    by_element = {row["element"]: row for row in snapshot}
    for element in ("诊断", "培养", "手术"):
        row = by_element[element]
        assert row["state"] == "unknown", (
            f"{element} 的事件丢了，应标「状态未知」，实际 {row['state']}"
        )
        assert row["text"] == "状态未知，请点回放", f"{element} 的文案不对：{row['text']}"
        assert row["text"] != "未开始", "不能把丢掉的步骤显示成「未开始」"
        assert row["text"] != "已判定", "不能把丢掉的步骤显示成「已判定」"
    for element in ("抗菌药物", "体温"):
        assert by_element[element]["state"] == "done", f"{element} 收到了事件，应点亮"

    # 缺口要在界面上说清楚（不是静默）
    assert gap_note_visible, "缺口说明没显示"
    assert "补不回来" in gap_note_text, f"缺口说明文案不对：{gap_note_text}"
