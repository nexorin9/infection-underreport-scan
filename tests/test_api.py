"""常驻服务接口：确认门（REST）+ 判定链逐步推送（SSE）。

**这一层在钉什么**：源产品把「跑多步」做成生成器
（``agents.py:540-611`` ``_run_stream()``），每完成一步就 ``yield`` 一次，
界面逐条画步骤；再叠一层步骤回调注册表（``agents.py:416-434`` /
``:620-623``）让观察者按步跟进。

本轮把它搬进院内形态：**判定链每判完一个要素 → 事件总线 → SSE 逐条推给
界面**。这一文件逐条钉死四件事：

1. **四个确认动作的合法与非法路径** —— 非法状态迁移必须被拒（409），
   缺操作人 / 缺理由 / 缺「需补要素」必须被拒（400），**系统不自动推进**；
2. **过滤与分页** —— 列表接口按月份 / 科室 / 状态筛，分页参数对得上；
3. **SSE 事件顺序与字段** —— 每条事件带 ``case_key`` / ``element`` /
   ``verdict`` / ``basis_ref`` / ``duration_ms``，顺序 = 判定链执行顺序；
4. **SSE 断线重连补齐** —— 客户端带 ``Last-Event-ID`` 回来，漏掉的事件
   补得回来；补不齐时显式说缺了多少条（不装作「没发生」）。

「未经确认不得上报」这条纪律由 ``tests/test_api_no_autopush.py`` 单独钉。
"""

from __future__ import annotations

import datetime as dt
import json
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from infection_scan.events import EventHub
from infection_scan.server import InfectionScanService, ServiceError, create_app
from infection_scan.store import open_store

from fixtures.chain_support import make_record


def _enc(case_key: str) -> str:
    """病例主键里的 ``#`` 是 URL 片段分隔符，进路径前要百分号编码。"""

    return quote(case_key, safe="")

CASE_KEY = "04e0a31d4d408a55#1"
CASE_KEY_B = "9ae5a776899a8ffa#1"
CASE_KEY_C = "1a2b3c4d5e6f7081#2"


def _seed_candidate(
    service: InfectionScanService,
    *,
    case_key: str = CASE_KEY,
    dept_code: str = "0301",
    dept_name: str = "呼吸内科",
    send_date: dt.date = dt.date(2026, 2, 1),
    register: bool = True,
) -> str:
    """跑一条真判定链并把候选落进台账（走的是产品主路径，不手工塞行）。"""

    record = make_record(
        case_key=case_key,
        dept_code=dept_code,
        dept_name=dept_name,
        culture_send_date=send_date,
        culture_report_time=dt.datetime.combine(send_date, dt.time(9, 0)) + dt.timedelta(days=2),
    )
    if register:
        service.run_chain_for(record)
    return case_key


@pytest.fixture()
def hub() -> EventHub:
    return EventHub(buffer_size=64)


@pytest.fixture()
def service(tmp_path, hub: EventHub) -> InfectionScanService:
    store = open_store(tmp_path / "api.sqlite3")
    return InfectionScanService(store, hub=hub)


@pytest.fixture()
def client(service: InfectionScanService) -> TestClient:
    app = create_app(service=service)
    with TestClient(app) as test_client:
        yield test_client


# ---------------------------------------------------------------------------
# 1. 列表：过滤 + 分页
# ---------------------------------------------------------------------------


def test_list_candidates_empty_is_partial_not_error(client: TestClient) -> None:
    """台账里没有候选 → 200 + 空列表 + 一条说明（不是 500）。"""

    response = client.get("/api/candidates")
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["items"] == []
    assert body["total"] == 0
    assert body["warnings"], "空台账要给一句说明，别让界面以为是服务坏了"


def test_list_candidates_filters_by_period_dept_status(
    client: TestClient, service: InfectionScanService
) -> None:
    """按月份 / 科室 / 状态过滤，三条过滤各命中一条。"""

    _seed_candidate(service, case_key=CASE_KEY, dept_code="0301", dept_name="呼吸内科")
    _seed_candidate(
        service,
        case_key=CASE_KEY_B,
        dept_code="0402",
        dept_name="重症医学科",
        send_date=dt.date(2026, 3, 5),
    )

    by_period = client.get("/api/candidates", params={"period": "2026-02"}).json()
    assert [row["case_key"] for row in by_period["items"]] == [CASE_KEY]
    assert by_period["total"] == 1

    by_dept = client.get("/api/candidates", params={"dept": "0402"}).json()
    assert [row["case_key"] for row in by_dept["items"]] == [CASE_KEY_B]

    by_status = client.get("/api/candidates", params={"status": "draft"}).json()
    assert by_status["total"] == 2, "登记后的候选都应落在草稿态"

    # 三条过滤可叠加
    both = client.get(
        "/api/candidates", params={"period": "2026-02", "dept": "0402"}
    ).json()
    assert both["items"] == []


def test_list_candidates_pagination(client: TestClient, service: InfectionScanService) -> None:
    """分页：limit / offset 生效，total 给的是**过滤后的总数**。"""

    for index, key in enumerate((CASE_KEY, CASE_KEY_B, CASE_KEY_C)):
        _seed_candidate(
            service,
            case_key=key,
            dept_code=f"03{index:02d}",
            send_date=dt.date(2026, 2, 1 + index),
        )

    first = client.get("/api/candidates", params={"limit": 2, "offset": 0}).json()
    assert len(first["items"]) == 2
    assert first["total"] == 3
    assert first["limit"] == 2 and first["offset"] == 0

    second = client.get("/api/candidates", params={"limit": 2, "offset": 2}).json()
    assert len(second["items"]) == 1
    assert second["total"] == 3

    keys = {row["case_key"] for row in first["items"]} | {
        row["case_key"] for row in second["items"]
    }
    assert keys == {CASE_KEY, CASE_KEY_B, CASE_KEY_C}


# ---------------------------------------------------------------------------
# 2. 详情：要素级结论 + 步骤序列
# ---------------------------------------------------------------------------


def test_candidate_detail_has_elements_and_steps(
    client: TestClient, service: InfectionScanService
) -> None:
    """详情接口带要素级结论、步骤序列与可点动作。"""

    _seed_candidate(service)
    response = client.get(f"/api/candidates/{_enc(CASE_KEY)}")
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["candidate"]["case_key"] == CASE_KEY
    assert body["candidate"]["status"] == "draft"

    elements = body["elements"]
    assert elements, "详情要带要素级结论"
    assert {row["element"] for row in elements} == {"诊断", "培养", "手术", "抗菌药物", "体温"}
    for row in elements:
        assert row["verdict"], "每个要素都要有结论"
        assert row["basis_ref"], "每个要素都要带依据条款号"
        assert row["duration_ms"] >= 0

    assert body["steps"], "详情要带步骤序列"
    assert "confirm" in body["legal_actions"], "草稿态应可确认"


def test_candidate_detail_unknown_key_is_404(client: TestClient) -> None:
    """查不到这条候选 → 404 + 稳定错误码（不是 500）。"""

    response = client.get("/api/candidates/" + _enc("ffffffffffffffff#9"))
    assert response.status_code == 404
    body = response.json()
    assert body["ok"] is False
    assert body["error_code"] == "CANDIDATE_NOT_FOUND"
    assert body["hint"]


def test_candidate_detail_without_steps_is_partial(
    client: TestClient, service: InfectionScanService
) -> None:
    """候选在、步骤账空 → 200 + 空步骤 + 说明（局部空集，不是整体 500）。"""

    service.store.save_candidate(
        {
            "case_key": CASE_KEY,
            "period": "2026-02",
            "dept_code": "0301",
            "dept_name": "呼吸内科",
            "verdict": "missing",
            "basis_ref": "WS/T 312—2023 附录 A.2.2@v2",
            "status": "draft",
        }
    )
    response = client.get(f"/api/candidates/{_enc(CASE_KEY)}")
    assert response.status_code == 200
    body = response.json()
    assert body["steps"] == []
    assert body["elements"] == []
    assert body["warnings"], "缺步骤要说明，别让界面显示成「查不到」"


# ---------------------------------------------------------------------------
# 3. 四个确认动作
# ---------------------------------------------------------------------------


def test_confirm_action_moves_candidate_and_publishes_event(
    client: TestClient, service: InfectionScanService, hub: EventHub
) -> None:
    """确认：草稿 → 已确认，并推一条候选变更事件。"""

    _seed_candidate(service)
    response = client.post(
        f"/api/candidates/{_enc(CASE_KEY)}/confirm",
        json={"operator": "院感监测员-甲", "reason": "五要素齐备，确认为感染病例"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["from_status"] == "draft"
    assert body["to_status"] == "confirmed"

    row = service.store.get_candidate(CASE_KEY)
    assert row["status"] == "confirmed"
    assert row["confirmed_by"] == "院感监测员-甲"
    assert row["confirmed_at"], "确认时刻要落库"

    changes = [e for e in hub.snapshot() if e.type == "candidate_changed"]
    assert changes, "确认后要推候选变更事件"
    assert changes[-1].case_key == CASE_KEY
    assert changes[-1].data["status"] == "confirmed"
    assert changes[-1].data["action"] == "confirm"
    assert changes[-1].data["operator"] == "院感监测员-甲"


def test_reject_requires_reason(client: TestClient, service: InfectionScanService) -> None:
    """驳回必填理由：缺理由 → 400 + 稳定错误码，候选状态不变。"""

    _seed_candidate(service)
    response = client.post(f"/api/candidates/{_enc(CASE_KEY)}/reject", json={"operator": "院感监测员-甲"})
    assert response.status_code == 400
    assert response.json()["error_code"] == "CONFIRM_REASON_REQUIRED"
    assert service.store.get_candidate(CASE_KEY)["status"] == "draft"

    ok = client.post(
        f"/api/candidates/{_enc(CASE_KEY)}/reject",
        json={"operator": "院感监测员-甲", "reason": "复核后判定非医院感染"},
    )
    assert ok.status_code == 200
    assert ok.json()["to_status"] == "rejected"
    assert service.store.get_candidate(CASE_KEY)["rejected_reason"] == "复核后判定非医院感染"


def test_return_requires_missing_elements(
    client: TestClient, service: InfectionScanService
) -> None:
    """退回补录必填「需补哪些要素」：缺了就 400，状态不变。"""

    _seed_candidate(service)
    missing_reason = client.post(
        f"/api/candidates/{_enc(CASE_KEY)}/return",
        json={"operator": "院感监测员-甲", "reason": "要素不齐，退回补录"},
    )
    assert missing_reason.status_code == 400
    assert missing_reason.json()["error_code"] == "CONFIRM_MISSING_ELEMENTS_REQUIRED"
    assert service.store.get_candidate(CASE_KEY)["status"] == "draft"

    ok = client.post(
        f"/api/candidates/{_enc(CASE_KEY)}/return",
        json={
            "operator": "院感监测员-甲",
            "reason": "缺体温采样时点与切口类型",
            "missing_elements": ["体温", "手术"],
        },
    )
    assert ok.status_code == 200
    assert ok.json()["to_status"] == "returned"
    row = service.store.get_candidate(CASE_KEY)
    assert set(row["returned_elements"]) == {"体温", "手术"}


def test_withdraw_keeps_record_with_reason(
    client: TestClient, service: InfectionScanService
) -> None:
    """撤回：状态改掉但**行不删**，理由必填。"""

    _seed_candidate(service)
    no_reason = client.post(
        f"/api/candidates/{_enc(CASE_KEY)}/withdraw", json={"operator": "院感监测员-甲"}
    )
    assert no_reason.status_code == 400
    assert no_reason.json()["error_code"] == "CONFIRM_REASON_REQUIRED"

    ok = client.post(
        f"/api/candidates/{_enc(CASE_KEY)}/withdraw",
        json={"operator": "院感监测员-甲", "reason": "标本信息有误，重新回报"},
    )
    assert ok.status_code == 200
    assert ok.json()["to_status"] == "withdrawn"
    row = service.store.get_candidate(CASE_KEY)
    assert row is not None, "撤回不删行：院感科要能回答「当初为什么撤」"
    assert row["status"] == "withdrawn"
    assert row["withdrawn_reason"] == "标本信息有误，重新回报"


def test_illegal_transition_is_409(client: TestClient, service: InfectionScanService) -> None:
    """非法状态迁移 → 409 + 稳定错误码，**不静默改数据**。"""

    _seed_candidate(service)
    first = client.post(
        f"/api/candidates/{_enc(CASE_KEY)}/confirm", json={"operator": "院感监测员-甲"}
    )
    assert first.status_code == 200

    again = client.post(
        f"/api/candidates/{_enc(CASE_KEY)}/confirm", json={"operator": "院感监测员-甲"}
    )
    assert again.status_code == 409
    assert again.json()["error_code"] == "CONFIRM_TRANSITION_ILLEGAL"
    assert again.json()["hint"]
    assert service.store.get_candidate(CASE_KEY)["status"] == "confirmed"


def test_missing_operator_is_rejected(client: TestClient, service: InfectionScanService) -> None:
    """缺操作人 → 400：确认门只认院感医师的显式动作，系统不自动推进。"""

    _seed_candidate(service)
    response = client.post(f"/api/candidates/{_enc(CASE_KEY)}/confirm", json={})
    assert response.status_code == 400
    assert response.json()["error_code"] == "CONFIRM_OPERATOR_REQUIRED"
    assert service.store.get_candidate(CASE_KEY)["status"] == "draft"


def test_unknown_action_is_rejected(service: InfectionScanService) -> None:
    """未知动作名 → 稳定错误码（服务层守住，不靠路由枚举）。"""

    with pytest.raises(ServiceError) as excinfo:
        service.apply_action(CASE_KEY, "sign_off", operator="院感监测员-甲")
    assert excinfo.value.code == "CONFIRM_ACTION_UNKNOWN"
    assert excinfo.value.status == 400


def test_confirm_action_writes_audit_log(
    client: TestClient, service: InfectionScanService
) -> None:
    """确认动作要落审计（谁 · 什么时候 · 从什么状态到什么状态）。"""

    _seed_candidate(service)
    client.post(
        f"/api/candidates/{_enc(CASE_KEY)}/confirm", json={"operator": "院感监测员-甲"}
    )
    audits = service.store.audit_for(CASE_KEY)
    assert audits, "确认动作必须留审计"
    row = audits[-1]
    assert row["action"] == "confirm"
    assert row["actor"] == "院感监测员-甲"
    assert row["from_status"] == "draft"
    assert row["to_status"] == "confirmed"


# ---------------------------------------------------------------------------
# 4. SSE：事件顺序、字段、重连补齐
# ---------------------------------------------------------------------------


def _read_sse(client: TestClient, url: str, *, headers: dict[str, str] | None = None) -> list[dict]:
    """读一段 SSE 流，返回解析后的帧列表（``{id, event, data}``）。

    始终带上 ``idle_timeout_s`` —— 测试客户端会把整段响应读完才返回，
    没有这个出口的话流不会结束。
    """

    separator = "&" if "?" in url else "?"
    url = f"{url}{separator}idle_timeout_s=1"
    frames: list[dict] = []
    with client.stream("GET", url, headers=headers or {}) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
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
                    # 事件载荷与附加载荷摊平到一帧里：界面拿到的就是这些字段
                    merged = dict(frame["data"])
                    merged.update(frame["data"].get("data") or {})
                    merged["event"] = frame["event"]
                    merged["id"] = frame["id"]
                    frames.append(merged)
    return frames


def test_stream_pushes_step_events_in_chain_order(
    client: TestClient, service: InfectionScanService
) -> None:
    """判定链每判完一步推一条事件，顺序 = 执行顺序，五个字段齐备。"""

    _seed_candidate(service)
    frames = _read_sse(client, "/api/stream?limit=5")
    assert len(frames) == 5

    assert [frame["event"] for frame in frames] == ["step_done"] * 5
    assert [frame["element"] for frame in frames] == [
        "诊断",
        "培养",
        "手术",
        "抗菌药物",
        "体温",
    ]
    assert [frame["id"] for frame in frames] == sorted(frame["id"] for frame in frames), "事件序号必须递增"

    for frame in frames:
        assert frame["case_key"] == CASE_KEY
        assert frame["element"], "事件必须带要素名"
        assert frame["verdict"] in {"complete", "missing", "conflict", "undetermined"}
        assert frame["basis_ref"], "事件必须带依据条款号"
        assert frame["duration_ms"] >= 0
        assert frame["source_views"], "事件必须带来源清单"


def test_stream_pushes_candidate_changed_event(
    client: TestClient, service: InfectionScanService
) -> None:
    """候选登记后推一条候选变更事件（界面据此刷新表格）。"""

    _seed_candidate(service)
    frames = _read_sse(client, "/api/stream?limit=20")
    kinds = [frame["event"] for frame in frames]
    assert "candidate_changed" in kinds
    changed = next(f for f in frames if f["event"] == "candidate_changed")
    assert changed["case_key"] == CASE_KEY
    assert changed["status"] == "draft"


def test_stream_reconnect_backfills_missed_events(
    client: TestClient, service: InfectionScanService
) -> None:
    """断线重连：带 Last-Event-ID 回来，漏掉的事件补得回来。"""

    _seed_candidate(service)
    # 先取前两条的序号，模拟「客户端收到第 1、2 条后断线」
    first = _read_sse(client, "/api/stream?limit=2")
    assert len(first) == 2
    marker = first[-1]["id"]

    frames = _read_sse(
        client, "/api/stream?limit=3", headers={"Last-Event-ID": str(marker)}
    )
    assert len(frames) == 3
    assert frames[0]["id"] == marker + 1, "重连要从断点之后接着推"
    assert [f["element"] for f in frames] == ["手术", "抗菌药物", "体温"]


def test_stream_reports_gap_when_buffer_rolled(tmp_path) -> None:
    """缓冲区已滚动导致补不齐 → 先推一条缺口说明（缺多少条写清楚）。"""

    store = open_store(tmp_path / "gap.sqlite3")
    hub = EventHub(buffer_size=3)
    service = InfectionScanService(store, hub=hub)
    client = TestClient(create_app(service=service))

    for index in range(5):
        hub.publish("step_done", case_key=CASE_KEY, element=f"要素{index}")
    # 缓冲区只留最近 3 条：第 1、2 条已被挤掉

    frames = _read_sse(client, "/api/stream?limit=4", headers={"Last-Event-ID": "1"})
    assert frames, "重连至少要有一条帧"
    gap = frames[0]
    assert gap["event"] == "stream_gap"
    assert gap["dropped"] == 1, "客户端见过第 1 条，缺的是第 2 条"
    assert gap["note"]
    # 还能补上的事件照样送到
    assert [f["id"] for f in frames[1:]] == [3, 4, 5]


# ---------------------------------------------------------------------------
# 5. 静态页与健康探针
# ---------------------------------------------------------------------------


def test_static_page_is_mounted(client: TestClient) -> None:
    """常驻服务要把实时界面挂出来（浏览器打开就能用）。"""

    response = client.get("/")
    assert response.status_code == 200
    assert "<!DOCTYPE html" in response.text
    assert "医院感染监测漏报筛查系统" in response.text


def test_health_endpoint(client: TestClient) -> None:
    """健康探针：不含业务明细，只报事件总线状态。"""

    response = client.get("/api/health")
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["event_types"] == [
        "step_done",
        "candidate_changed",
        "ingest_failed",
        "outbound_result",
    ]
    assert "items" not in body
