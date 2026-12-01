"""要素级证据卡 + 四个确认动作（任务 id 45）。

这一层是「人工确认门」在界面上的落点，验收分三段：

1. **静态**：证据卡内容齐不齐（结论四值 / 缺哪个要素 / 缺在哪张表 / 冲突差集 /
   依据条款号 / 每步来源视图 / 每步耗时）、四个动作的必填项、安全边界文案、
   焦点可达、纪律（不裸色值 / 不用 emoji / 不轮询）。
2. **接口对拍**：``GET /api/candidates/{case_key}`` 真的给出要素级证据与
   ``legal_actions``；四个动作的接口按状态机走 —— 合法迁移推进、非法迁移
   409 + 稳定错误码、**未经确认不得写回**（出站请求数保持 0）。
3. **真实渲染**（Playwright + Chromium + 真 uvicorn 服务）：
   **四个动作的可用性矩阵**按候选当前状态正确启禁；**确认后状态刷新**；
   **写回失败时告警条出现**（错误码 + 建议动作 + 「重试写回」按钮）。

真实渲染是这一层唯一有说服力的证据：可用性矩阵、状态刷新、告警条都只靠
静态断言证明不了「点了之后界面上真的变了」。
"""

from __future__ import annotations

import json
import re
import socket
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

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

#: 四个动作（与确认门状态机的候选动作一一对应）
ACTIONS = ("confirm", "reject", "return_for_completion", "withdraw")

#: 各状态下**允许**的动作（迁移表 CANDIDATE_TRANSITIONS 的镜像）。
#: 这张表就是「可用性矩阵」的判据 —— 界面与服务端必须一致。
LEGAL_MATRIX = {
    "draft": ("confirm", "reject", "return_for_completion", "withdraw"),
    "confirmed": ("withdraw",),
    "reported": ("withdraw",),
    "returned": (),
    "rejected": (),
    "withdrawn": (),
}

CASE_KEY = "9ae5a776899a8ffa#1"

#: 病例主键里有 ``#``（住院次数分隔符）—— **URL 里必须转义**，
#: 否则浏览器把它当片段分隔符，路径被截断成 ``/api/candidates/<hash>``，
#: 落到 GET 路由上（POST 就成了 405）。
CASE_PATH = quote(CASE_KEY, safe="")


# --------------------------------------------------------------------------
# 夹具
# --------------------------------------------------------------------------


@pytest.fixture(scope="module")
def html() -> str:
    assert INDEX_HTML.is_file(), f"缺少主屏页：{INDEX_HTML}"
    return INDEX_HTML.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def js() -> str:
    assert APP_JS.is_file(), f"缺少主屏脚本：{APP_JS}"
    return APP_JS.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def css() -> str:
    assert APP_CSS.is_file(), f"缺少主屏样式：{APP_CSS}"
    return APP_CSS.read_text(encoding="utf-8")


@pytest.fixture()
def service(tmp_path) -> InfectionScanService:
    store = open_store(tmp_path / "confirm-ui.sqlite3")
    return InfectionScanService(store, hub=EventHub(buffer_size=64))


@pytest.fixture()
def client(service: InfectionScanService) -> TestClient:
    app = create_app(service=service)
    with TestClient(app) as test_client:
        yield test_client


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture(scope="module")
def server_factory(tmp_path_factory):
    """起真的常驻服务（真 REST + 真 SSE），供浏览器用例使用。"""

    import uvicorn

    started: list[SimpleNamespace] = []

    def _start() -> SimpleNamespace:
        root = tmp_path_factory.mktemp("confirm-ui")
        store = open_store(root / "confirm-ui.sqlite3")
        hub = EventHub(buffer_size=64)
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
    """真浏览器（Chromium）。"""

    pytest.importorskip(
        "playwright.sync_api",
        reason="缺 playwright：pip install playwright && playwright install chromium",
    )
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        instance = playwright.chromium.launch()
        yield instance
        instance.close()


def _seed_candidate(service: InfectionScanService, case_key: str = CASE_KEY) -> None:
    """往台账里放一条候选（草稿态）+ 一步判定明细。

    **走真实代码路径**：判定链跑一遍 → 步骤账落账 → 候选登记，
    不是手写数据库行 —— 这样证据卡拿到的字段与生产一致。
    """

    from infection_scan.checkers.summary import summarize_record
    from infection_scan.normalize import CaseRecord
    from infection_scan.chain.runner import run_chain

    record = CaseRecord(
        case_key=case_key,
        inpatient_times=1,
        dept_code="0301",
        dept_name="呼吸内科",
        specimen_no="<SPECIMEN_NO_0001>",
        specimen_type="痰液",
        pathogen_name="铜绿假单胞菌",
        susceptibility=({"drug": "头孢曲松", "result": "敏感"},),
        culture_send_date=None,
        culture_report_time=None,
        diagnosis=(),
        operation=(),
        antibiotic_order=(),
        temperature=(),
    )
    result = run_chain(record)
    service._persist_steps(record, result, period="2026-01")
    service._register_candidate(record, result, period="2026-01")
    assert result.summary is not None


# --------------------------------------------------------------------------
# 1. 静态：证据卡内容 / 四动作 / 安全边界 / 纪律
# --------------------------------------------------------------------------


def test_evidence_card_has_all_content_slots(html: str) -> None:
    """证据卡的内容槽位一个都不能少。"""

    for marker in (
        'id="evidence-body"',
        'id="evidence-verdict"',
        'id="evidence-status"',
        'id="evidence-case-key"',
        'id="evidence-basis"',
        'id="evidence-gaps"',
        'id="evidence-elements"',
        'id="evidence-history"',
        'id="evidence-alert"',
        'id="evidence-alert-code"',
        'id="evidence-alert-action"',
        'id="btn-evidence-retry"',
        'id="evidence-mismatch"',
    ):
        assert marker in html, f"证据卡缺 {marker}"


def test_four_action_buttons_exist_with_data_action(html: str) -> None:
    """四个动作按钮齐备，且带 data-action 供脚本定位。"""

    found = re.findall(r'data-action="([a-z_]+)"', html)
    assert set(found) == set(ACTIONS), f"动作按钮不齐：{found}"


def test_action_requirements_are_declared(js: str) -> None:
    """**确认需填确认人 / 退回需填需补要素 / 撤回需填理由**（界面先挡一道）。"""

    block = js.split("var EVIDENCE_ACTIONS = {")[1].split("\n  };")[0]
    for action in ACTIONS:
        assert f"{action}:" in block, f"缺动作 {action} 的界面约定"
    confirm = block.split("confirm: {")[1].split("},")[0]
    assert "requireReason: false" in confirm
    assert "requireElements: false" in confirm
    ret = block.split("return_for_completion: {")[1].split("},")[0]
    assert "requireElements: true" in ret, "退回补录没要求需补要素"
    assert "requireReason: true" in ret, "退回补录没要求理由"
    wd = block.split("withdraw: {")[1].split("},")[0]
    assert "requireReason: true" in wd, "撤回没要求理由"


def test_form_has_operator_reason_and_elements_fields(html: str) -> None:
    """表单三个字段齐备：确认人 / 理由 / 需补要素。"""

    for marker in (
        'id="evidence-operator"',
        'id="evidence-reason"',
        'id="evidence-elements-field"',
        'id="evidence-elements-list"',
        'id="evidence-form-error"',
    ):
        assert marker in html, f"表单缺 {marker}"


def test_safety_boundary_notice_is_visible_text(html: str) -> None:
    """安全边界提示固定展示（只读文案，不给诊断或治疗建议）。"""

    assert "感染与否属临床判断" in html
    assert "系统只判要素齐备性" in html
    assert "最终由医师确认" in html


def test_no_diagnosis_or_treatment_advice(html: str, js: str) -> None:
    """证据卡不给诊断 / 治疗建议（合规红线）。"""

    for word in ("建议用药", "治疗方案", "推荐用药", "诊断为"):
        assert word not in html and word not in js, f"出现诊疗建议：{word}"


def test_no_automatic_advance(js: str) -> None:
    """**系统不自动推进**：状态只能由医师的显式点击推进。"""

    assert "setInterval" not in js, "不得有定时轮询"
    assert "setTimeout(" not in js.split("function showToast(")[0], "不得有定时推进"


def test_rejects_only_relevant_endpoints(js: str) -> None:
    """界面只调登记过的接口（不发明新端点）。

    **登记清单随功能增长**：台账视图与周报视图各接自己的只读端点
    （``/api/ledger``、``/api/report``），一并登记；白名单之外的一律红掉。
    """

    endpoints = set(re.findall(r'fetch\("(/api/[a-z-]+)', js))
    allowed = {
        "/api/candidates",
        "/api/alerts",
        "/api/meta",
        "/api/stream",
        "/api/ledger",
        "/api/report",
    }
    assert endpoints <= allowed, f"调了未登记的接口：{sorted(endpoints - allowed)}"


def test_no_bare_colour_values_in_frontend(js: str, html: str) -> None:
    """界面代码里不出现裸色值（色值一律走 tokens.css 的令牌）。"""

    pattern = re.compile(r"#[0-9a-fA-F]{3,8}\b")
    for name, text in (("app.js", js), ("index.html", html)):
        hits = pattern.findall(text)
        assert not hits, f"{name} 出现裸色值：{hits[:5]}"


def test_no_emoji_as_icon(js: str, html: str) -> None:
    """emoji 不得作图标。"""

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


def test_focus_visible_covers_evidence_controls(css: str) -> None:
    """证据卡内可点元素都要有焦点可见样式。"""

    assert ".btn:focus-visible" in css, "按钮缺焦点态"
    assert ".evidence-form__checkbox:focus-visible" in css, "勾选框缺焦点态"
    assert ".evidence-alert .btn:focus-visible" in css, "告警条按钮缺焦点态"
    assert not re.search(r"outline\s*:\s*none", css), "出现 outline: none"


def test_esc_closes_evidence_card(js: str) -> None:
    """Esc 收起证据卡（键盘可达）。"""

    assert 'event.key !== "Escape"' in js, "没处理 Esc"
    assert "closeEvidenceCard" in js, "Esc 没收起卡片"


def test_readback_after_action_and_stream_cross_check(js: str, html: str) -> None:
    """动作后**立即回读**并与事件流**交叉核对**，不一致要说出来。"""

    assert "verifyEvidenceStatus" in js, "没有回读核对"
    assert "状态不一致，请刷新" in html or "状态不一致，请刷新" in js, "缺不一致提示文案"
    assert "streamStatus" in js, "没有拿事件流的状态做交叉核对"


def test_disabled_reason_is_explained(js: str) -> None:
    """禁用态要说清为什么不可点。"""

    assert "function actionDisabledReason(" in js
    for phrase in ("已驳回（终态）", "已撤回（终态）", "未选中候选"):
        assert phrase in js, f"缺禁用理由：{phrase}"


# --------------------------------------------------------------------------
# 2. 接口对拍：要素级证据 + legal_actions + 状态机
# --------------------------------------------------------------------------


def test_candidate_detail_carries_element_evidence(service, client) -> None:
    """候选详情给出要素级证据：结论 / 依据 / 来源视图 / 耗时 / 缺口三元组。"""

    _seed_candidate(service)
    body = client.get(f"/api/candidates/{CASE_PATH}").json()
    assert body["ok"] is True
    candidate = body["candidate"]
    assert candidate["case_key"] == CASE_KEY
    assert candidate["verdict"] in {"complete", "missing", "conflict", "undetermined"}
    assert candidate["basis_ref"], "候选级结论必须带依据条款号"
    assert body["elements"], "要素级结论一个都没有"
    for item in body["elements"]:
        assert item["element"], "要素名缺失"
        assert item["verdict"] in {"complete", "missing", "conflict", "undetermined"}
        assert item["basis_ref"], f"{item['element']} 缺依据条款号"
        assert "source_views" in item, f"{item['element']} 缺来源视图清单"
        assert item["duration_ms"] >= 0, f"{item['element']} 缺本步耗时"
        assert "triples" in item, f"{item['element']} 缺缺口三元组"
    assert body["legal_actions"], "没给合法动作（界面无从判可用性）"


def test_legal_actions_match_state_machine(service, client) -> None:
    """``legal_actions`` 与状态机迁移表逐条一致（界面与服务端不各判一套）。"""

    from infection_scan.confirm.state_machine import legal_actions

    _seed_candidate(service)
    body = client.get(f"/api/candidates/{CASE_PATH}").json()
    assert tuple(body["legal_actions"]) == legal_actions("draft")


def test_missing_elements_carry_field_and_source(service, client) -> None:
    """缺口三元组带「缺哪个字段 / 缺在哪张表 / 依据哪一条款」。"""

    _seed_candidate(service)
    body = client.get(f"/api/candidates/{CASE_PATH}").json()
    triples = [t for item in body["elements"] for t in item["triples"]]
    assert triples, "一条缺口三元组都没有"
    for triple in triples:
        assert triple["kind"] in {"missing", "conflict"}
        assert triple["element"], "三元组缺要素名"
        assert triple["field"], "三元组缺字段名"
        assert triple["source_view"], "三元组缺来源表"
        assert triple["basis_ref"], "三元组缺依据条款号"


def test_confirm_advances_state_and_records_history(service, client) -> None:
    """确认：草稿 → 已确认，且确认留痕写进账。"""

    _seed_candidate(service)
    response = client.post(
        f"/api/candidates/{CASE_PATH}/confirm", json={"operator": "院感-张三"}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["from_status"] == "draft"
    assert body["to_status"] == "confirmed"
    assert body["operator"] == "院感-张三"
    assert body["history"], "确认没留痕"
    detail = client.get(f"/api/candidates/{CASE_PATH}").json()
    assert detail["candidate"]["status"] == "confirmed"
    assert detail["candidate"]["confirmed_by"] == "院感-张三"
    assert "confirm" not in detail["legal_actions"], "已确认后不该还能确认"


def test_reject_requires_reason(service, client) -> None:
    """驳回必填理由（少写就 400 + 稳定错误码）。"""

    _seed_candidate(service)
    response = client.post(f"/api/candidates/{CASE_PATH}/reject", json={"operator": "院感-张三"})
    assert response.status_code == 400
    body = response.json()
    assert body["error_code"] == "CONFIRM_REASON_REQUIRED"
    assert body["hint"], "错误响应要带院方可执行的动作"


def test_return_requires_missing_elements_and_reason(service, client) -> None:
    """退回补录必填「需补哪些要素」与理由。"""

    _seed_candidate(service)
    response = client.post(
        f"/api/candidates/{CASE_PATH}/return",
        json={"operator": "院感-张三", "reason": "缺送检日期"},
    )
    assert response.status_code == 400
    assert response.json()["error_code"] == "CONFIRM_MISSING_ELEMENTS_REQUIRED"

    ok = client.post(
        f"/api/candidates/{CASE_PATH}/return",
        json={
            "operator": "院感-张三",
            "reason": "缺送检日期",
            "missing_elements": ["送检日期"],
        },
    )
    assert ok.status_code == 200
    assert ok.json()["to_status"] == "returned"
    detail = client.get(f"/api/candidates/{CASE_PATH}").json()
    assert detail["candidate"]["status"] == "returned"
    assert not set(detail["legal_actions"]) & set(ACTIONS), (
        "退回补录后不该还能做这四个动作"
    )


def test_withdraw_requires_reason(service, client) -> None:
    """撤回必填理由。"""

    _seed_candidate(service)
    response = client.post(
        f"/api/candidates/{CASE_PATH}/withdraw", json={"operator": "院感-张三"}
    )
    assert response.status_code == 400
    assert response.json()["error_code"] == "CONFIRM_REASON_REQUIRED"


def test_illegal_transition_is_rejected(service, client) -> None:
    """非法状态迁移 → 409 + 稳定错误码（不「就地处决」）。"""

    _seed_candidate(service)
    client.post(f"/api/candidates/{CASE_PATH}/confirm", json={"operator": "院感-张三"})
    response = client.post(
        f"/api/candidates/{CASE_PATH}/confirm", json={"operator": "院感-张三"}
    )
    assert response.status_code == 409
    assert response.json()["error_code"] == "CONFIRM_TRANSITION_ILLEGAL"


def test_unconfirmed_candidate_is_never_written_back(service, client) -> None:
    """未经确认不得写回（出站请求数保持 0）。"""

    _seed_candidate(service)
    response = client.post(f"/api/candidates/{CASE_PATH}/report", json={"operator": "院感-张三"})
    assert response.status_code == 403
    assert response.json()["error_code"] == "CONFIRM_GATE_NOT_CONFIRMED"
    assert service.outbound_calls == 0, "未确认就发出了写回请求"


def test_missing_operator_is_rejected(service, client) -> None:
    """确认必须带操作人（系统不自动推进）。"""

    _seed_candidate(service)
    response = client.post(f"/api/candidates/{CASE_PATH}/confirm", json={"operator": "  "})
    assert response.status_code == 400
    assert response.json()["error_code"] == "CONFIRM_OPERATOR_REQUIRED"


# --------------------------------------------------------------------------
# 3. 真实渲染：可用性矩阵 / 确认后状态刷新 / 写回失败告警条
# --------------------------------------------------------------------------


def _open_page(browser, server) -> object:
    """打开真页面并等事件流连上。"""

    page = browser.new_page(viewport={"width": 1440, "height": 900})
    page.goto(server.base_url + "/", wait_until="domcontentloaded")
    page.wait_for_function(
        "window.infectionScan && window.infectionScan.state.stream.status === 'live'",
        timeout=15000,
    )
    return page


def _action_states(page) -> dict[str, str]:
    """读回四个动作按钮当前的启禁状态。"""

    return page.evaluate(
        """() => {
            const out = {};
            document.querySelectorAll('#evidence-actions button[data-action]').forEach((b) => {
              out[b.getAttribute('data-action')] =
                b.getAttribute('aria-disabled') === 'true' ? 'disabled' : 'enabled';
            });
            return out;
        }"""
    )


def _select_first_candidate(page) -> str:
    """点开第一条候选，返回它的病例键。"""

    page.wait_for_selector("#candidate-body tr.table__row[data-case-key]", timeout=15000)
    key = page.locator("#candidate-body tr.table__row[data-case-key]").first.get_attribute(
        "data-case-key"
    )
    page.locator("#candidate-body tr.table__row[data-case-key]").first.click()
    return str(key)


def test_action_availability_matrix_in_browser(browser, server_factory) -> None:
    """**四个动作的可用性矩阵**按候选当前状态正确启禁。

    草稿态四个全可点；确认后只剩「撤回」；驳回 / 退回补录 / 撤回之后
    四个全禁（终态）。
    """

    server = server_factory()
    _seed_candidate(server.service, CASE_KEY)
    page = _open_page(browser, server)

    _select_first_candidate(page)
    page.wait_for_function(
        "window.infectionScan.evidence.status() === 'draft'", timeout=15000
    )
    states = _action_states(page)
    assert states == {
        "confirm": "enabled",
        "reject": "enabled",
        "return_for_completion": "enabled",
        "withdraw": "enabled",
    }, f"草稿态矩阵不对：{states}"

    # 确认 → 只剩撤回可点（先点按钮打开表单，再填确认人）
    page.click("#btn-evidence-confirm")
    page.fill("#evidence-operator", "院感-张三")
    page.click("#btn-evidence-submit")
    page.wait_for_function(
        "window.infectionScan.evidence.status() === 'confirmed'", timeout=15000
    )
    states = _action_states(page)
    assert states == {
        "confirm": "disabled",
        "reject": "disabled",
        "return_for_completion": "disabled",
        "withdraw": "enabled",
    }, f"已确认态矩阵不对：{states}"

    # 撤回 → 终态，四个全禁
    page.click("#btn-evidence-withdraw")
    page.fill("#evidence-reason", "误判，回报有误")
    page.click("#btn-evidence-submit")
    page.wait_for_function(
        "window.infectionScan.evidence.status() === 'withdrawn'", timeout=15000
    )
    states = _action_states(page)
    assert set(states.values()) == {"disabled"}, f"终态矩阵不对：{states}"
    page.close()


def test_confirm_refreshes_status_in_browser(browser, server_factory) -> None:
    """**确认后状态刷新**：状态徽标与留痕都跟着变，不是只发个请求。"""

    server = server_factory()
    _seed_candidate(server.service, CASE_KEY)
    page = _open_page(browser, server)
    _select_first_candidate(page)
    page.wait_for_function(
        "window.infectionScan.evidence.status() === 'draft'", timeout=15000
    )

    assert page.locator("#evidence-status .status").count() == 1
    assert "草稿" in page.locator("#evidence-status").text_content()

    page.click("#btn-evidence-confirm")
    page.fill("#evidence-operator", "院感-李四")
    page.click("#btn-evidence-submit")

    page.wait_for_function(
        "window.infectionScan.evidence.status() === 'confirmed'", timeout=15000
    )
    assert "已确认" in page.locator("#evidence-status").text_content()
    assert "确认" in page.locator("#evidence-history").text_content()
    assert "院感-李四" in page.locator("#evidence-history").text_content()
    # 表单收起（不该留半截表单挡着证据）
    assert page.locator("#evidence-form").is_hidden()
    page.close()


def test_write_back_failure_shows_alert_bar(browser, server_factory) -> None:
    """**写回失败时告警条出现**：错误码 + 建议动作 + 「重试写回」按钮。"""

    server = server_factory()
    _seed_candidate(server.service, CASE_KEY)

    # 造一次「已确认但写回没成功」：直接登记一条待重投回执行。
    service = server.service
    client = TestClient(create_app(service=service))
    client.post(f"/api/candidates/{CASE_PATH}/confirm", json={"operator": "院感-张三"})
    service.store.ensure_report(
        idempotency_key=f"{CASE_KEY}|2026-01|v2",
        case_key=CASE_KEY,
        period="2026-01",
        rule_version="v2",
        status="pending",
    )
    service.store.update_report(
        f"{CASE_KEY}|2026-01|v2",
        status="failed",
        error_code="OUTBOUND_RETRY_EXHAUSTED",
        detail="对端 503",
        attempts=3,
        peer_error_code="E503",
    )

    page = _open_page(browser, server)
    _select_first_candidate(page)
    page.wait_for_function(
        "window.infectionScan.evidence.status() === 'confirmed'", timeout=15000
    )
    page.wait_for_selector("#evidence-alert:not([hidden])", timeout=15000)

    code = page.locator("#evidence-alert-code").text_content() or ""
    action = page.locator("#evidence-alert-action").text_content() or ""
    assert "OUTBOUND_RETRY_EXHAUSTED" in code, f"告警条没有错误码：{code}"
    assert action.strip() != "", "告警条没给建议动作"
    assert page.locator("#btn-evidence-retry").is_visible(), "没有「重试写回」按钮"
    page.close()
