"""待重投告警：写回失败没报出去的候选，必须出现在界面顶部告警区。

**这一层在钉什么**

写回失败如果只停在一个异常里，院感科根本不知道「有一条候选没报出去」。
界面顶部告警区就是给这件事的固定位置 —— 打开工作台第一眼就能看到
「写回失败待重投 N 条」，点开就知道**哪一条、什么错、该做什么**。

本文件钉死四件事：

1. **有 pending 候选时告警接口返回非空告警项**（不是空列表糊弄过去）；
2. **告警文案必含错误码与建议动作** —— 界面照抄就能读，不用再翻日志；
3. **颜色不单独承载信息** —— 告警项同时带**色**（severity）、
   **图标**（本地 Lucide 精灵）与**文字**（错误码 + 建议动作），
   色弱用户与黑白截图读到的是同一句话；
4. **已上报成功的候选不进告警区** —— 报出去了就不该再响。
"""

from __future__ import annotations

import datetime as dt
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fixtures.chain_support import make_record
from fixtures.report_samples import sample_case
from fixtures.stub_report_server import DEFAULT_TOKEN, StubReportServer
from infection_scan.outbound.client import ReportClient, ReportClientError, ReportErrorCode, make_reporter
from infection_scan.outbound.retry import OutboundErrorCode, RetryPolicy
from infection_scan.server import InfectionScanService, create_app
from infection_scan.store import open_store

CASE_KEY = "04e0a31d4d408a55#1"

STATIC_DIR = Path(__file__).resolve().parents[1] / "web" / "static"


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


def _confirmed_service(tmp_path, reporter) -> InfectionScanService:
    """跑一条真判定链并确认它（走产品主路径，不手工塞行）。"""

    store = open_store(tmp_path / "alert.sqlite3")
    service = InfectionScanService(
        store,
        reporter=reporter,
        retry_policy=RetryPolicy(max_attempts=2, base_delay_s=0.0, jitter=False),
        sleep_fn=lambda _seconds: None,
    )
    record = make_record(
        case_key=CASE_KEY,
        dept_code="0301",
        dept_name="呼吸内科",
        culture_send_date=dt.date(2026, 2, 1),
        culture_report_time=dt.datetime(2026, 2, 3, 9, 0),
    )
    service.run_chain_for(record)
    service.apply_action(CASE_KEY, "confirm", operator="院感监测员-甲")
    return service


@pytest.fixture()
def client(tmp_path) -> TestClient:
    def _reporter(_candidate) -> str:
        raise ReportClientError(
            "上报请求超时",
            ReportErrorCode.REPORT_TIMEOUT,
            detail="timeout",
            retryable=True,
        )

    service = _confirmed_service(tmp_path, _reporter)
    app = create_app(service=service)
    with TestClient(app) as test_client:
        yield test_client


# ---------------------------------------------------------------------------
# 1. 告警接口
# ---------------------------------------------------------------------------


def test_alerts_are_empty_when_nothing_is_pending(client: TestClient) -> None:
    """没有待重投的上报 → 空列表 + 一句说明（界面据此收起告警区）。"""

    response = client.get("/api/alerts")
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["items"] == []
    assert body["total"] == 0
    assert body["warnings"], "空告警区要给一句说明，别让界面以为是服务坏了"


def test_alerts_are_non_empty_after_a_failed_writeback(client: TestClient) -> None:
    """写回失败 → 告警接口返回**非空**告警项（不是空列表糊弄过去）。"""

    failed = client.post(
        f"/api/candidates/{CASE_KEY.replace('#', '%23')}/report",
        json={"operator": "院感监测员-甲"},
    )
    assert failed.status_code == 502, "写回失败要显式报错，不能假装成功"

    response = client.get("/api/alerts")
    assert response.status_code == 200
    body = response.json()
    assert body["total"] >= 1, "有待重投的候选却没有告警项"
    assert body["items"], "告警项不能是空列表"

    item = body["items"][0]
    assert item["case_key"] == CASE_KEY
    assert item["dept_name"] == "呼吸内科"
    assert item["attempts"] >= 1


def test_alert_text_contains_error_code_and_suggested_action(client: TestClient) -> None:
    """告警文案**必含错误码与建议动作** —— 界面照抄就能读。"""

    client.post(
        f"/api/candidates/{CASE_KEY.replace('#', '%23')}/report",
        json={"operator": "院感监测员-甲"},
    )
    item = client.get("/api/alerts").json()["items"][0]

    assert item["error_code"], "告警项必须带错误码"
    assert item["error_code"] in item["message"], "错误码要出现在文案里"
    assert item["action"], "告警项必须带建议动作"
    assert len(item["action"]) >= 10, "建议动作要说清怎么做，不是「请处理」"
    assert any(
        word in item["action"] for word in ("重投", "核对", "厂商", "配置")
    ), f"建议动作没说是谁该做什么：{item['action']}"


def test_alert_carries_peer_error_code_verbatim(client: TestClient) -> None:
    """对端业务错误码原样带进告警（院方拿原码找厂商追查）。"""

    service = client.app.state.service  # type: ignore[attr-defined]

    def _reporter(_candidate) -> str:
        raise ReportClientError(
            "上报被拒（HTTP 400）：对端业务错误码 E1001",
            ReportErrorCode.REPORT_PEER_ERROR,
            detail="HTTP 400 / 对端错误码 E1001",
            retryable=False,
            peer_error_code="E1001",
        )

    service.reporter = _reporter
    with pytest.raises(Exception):
        service.submit_report(CASE_KEY, operator="院感监测员-甲")

    item = service.pending_alerts()["items"][0]
    assert item["peer_error_code"] == "E1001"
    assert "E1001" in item["message"]


# ---------------------------------------------------------------------------
# 2. 三重表达：色 + 图标 + 文字
# ---------------------------------------------------------------------------


def test_alert_uses_color_icon_and_text(client: TestClient) -> None:
    """告警项同时带**色 + 图标 + 文字** —— 颜色不单独承载信息。"""

    client.post(
        f"/api/candidates/{CASE_KEY.replace('#', '%23')}/report",
        json={"operator": "院感监测员-甲"},
    )
    item = client.get("/api/alerts").json()["items"][0]

    assert item["severity"] in ("danger", "warning"), "告警要有严重度（颜色）"
    assert item["icon"].startswith("i-"), "告警要有图标（本地 Lucide 精灵）"
    assert item["message"], "告警要有文字"
    assert item["error_code"], "文字里要带错误码"


def test_ui_alert_area_has_icon_and_text_and_no_emoji() -> None:
    """界面告警区：图标用本地精灵、文字有内容、**不许拿 emoji 当图标**。"""

    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    assert 'id="alert-region"' in html, "缺顶部告警区"
    assert 'id="alert-list"' in html, "缺告警列表"
    assert 'id="pending-chip"' in html, "顶栏缺待重投计数入口"

    region = html.split('id="alert-region"', 1)[1].split("</section>", 1)[0]
    assert "<use href=" in region, "告警区要有图标（本地精灵）"
    assert re.search(r"<h2[^>]*>", region), "告警区要有标题"

    symbols = set(re.findall(r'<symbol id="(i-[a-z0-9-]+)"', html))
    used = set(re.findall(r'<use href="#(i-[a-z0-9-]+)"', html))
    assert used <= symbols, f"引用了精灵里没有的图标：{used - symbols}"
    assert not re.search(r"[\U0001F300-\U0001FAFF]", html), "界面里出现了 emoji"


def test_ui_pending_chip_has_color_state_and_focus_style() -> None:
    """顶栏待重投入口：状态色走令牌、焦点可见（不能只靠颜色说话）。"""

    css = (STATIC_DIR / "app.css").read_text(encoding="utf-8")
    assert ".pending-chip[data-alert-state=\"alert\"]" in css, "待重投状态要有配色"
    assert "--color-danger" in css, "配色必须走令牌"
    assert ".pending-chip:focus-visible" in css, "顶栏入口要有焦点可见样式"
    assert ".alert-item__code" in css, "错误码要有专门的样式（等宽 + 危险色）"


def test_ui_script_renders_alert_items_with_error_code() -> None:
    """脚本渲染告警项时带上错误码（能按错误码筛、能复制给厂商）。"""

    js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    assert '"/api/alerts"' in js, "脚本要拉告警接口"
    assert "data-error-code" in js, "渲染时要带上错误码"
    assert "alert-item__message" in js
    assert "alert-item__action" in js


# ---------------------------------------------------------------------------
# 3. 候选状态与告警的联动
# ---------------------------------------------------------------------------


def test_pending_candidate_is_flagged_in_candidate_list(client: TestClient) -> None:
    """待重投的候选在候选列表里要能看出来（状态列写回状态）。"""

    client.post(
        f"/api/candidates/{CASE_KEY.replace('#', '%23')}/report",
        json={"operator": "院感监测员-甲"},
    )
    items = client.get("/api/candidates").json()["items"]
    target = [item for item in items if item["case_key"] == CASE_KEY]
    assert target, "候选列表里没有这条候选"
    assert target[0]["write_back_status"] == "pending", "待重投的候选要标出来"
    assert target[0]["status"] == "confirmed", "候选本身仍是已确认（写回失败不等于作废）"


def test_reported_candidate_is_not_alerted(tmp_path) -> None:
    """上报成功的候选**不进告警区**（报出去了就不该再响）。"""

    with StubReportServer() as stub:
        client_obj = ReportClient(base_url=stub.base_url, token=DEFAULT_TOKEN)
        reporter = make_reporter(client_obj, lambda _candidate: sample_case())
        service = _confirmed_service(tmp_path, reporter)
        app = create_app(service=service)
        with TestClient(app) as client:
            client.post(
                f"/api/candidates/{CASE_KEY.replace('#', '%23')}/report",
                json={"operator": "院感监测员-甲"},
            )
            body = client.get("/api/alerts").json()
            assert body["total"] == 0, "已上报成功的候选不该出现在告警区"
            items = client.get("/api/candidates").json()["items"]
            target = [item for item in items if item["case_key"] == CASE_KEY][0]
            assert target["write_back_status"] == ""
            assert target["receipt"].startswith("RCPT-"), "已上报要有回执号为凭"


def test_alert_error_code_is_the_stable_one(tmp_path) -> None:
    """告警里用的是**本地稳定错误码**（不是随口的描述）。"""

    service = _confirmed_service(
        tmp_path,
        lambda _candidate: (_ for _ in ()).throw(
            ReportClientError(
                "上报请求超时",
                ReportErrorCode.REPORT_TIMEOUT,
                detail="timeout",
                retryable=True,
            )
        ),
    )
    with pytest.raises(Exception):
        service.submit_report(CASE_KEY, operator="院感监测员-甲")

    item = service.pending_alerts()["items"][0]
    assert item["error_code"] == OutboundErrorCode.OUTBOUND_RETRY_EXHAUSTED
    assert item["attempts"] == 2, "告警要写清试了几次"
