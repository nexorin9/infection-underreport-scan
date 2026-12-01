"""**未经确认不得上报**：确认门是唯一的外发闸门。

**这一层在验什么**：常驻服务常驻在院内网里，界面上的候选一直在变。院感科最怕
的一件事是「系统自己把候选推给院感监测系统」—— 那等于把「是不是感染」这个
临床判断替医师做了。

所以本模块有一条硬纪律，用**三条互相独立的办法**把它钉死：

1. **运行期计数** —— 注入一个会记账的出站替身，跑完整流程（跑判定链 → 拉
   候选列表 → 试写回），断言**出站调用次数为 0**；
2. **事件面** —— 断言事件流里**没有** ``outbound_result`` 事件（界面不该
   显示「上报成功」这种从没发生过的事）；
3. **静态扫描** —— AST 扫 ``server.py``，断言它**没有**任何 HTTP / socket
   能力：出站只能由注入的出站客户端发起（任务 id 14 落地），服务层自己
   没有「偷偷发出去」的能力。

还额外钉了**反向对照**：候选**确认之后**再去写回，出站替身**确实被调用**、
回执号**确实拿到**、``outbound_result`` 事件**确实发出** —— 证明上一条
纪律不是「因为压根没接线所以当然为 0」，而是闸门真的在拦。
"""

from __future__ import annotations

import ast
import datetime as dt
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from infection_scan.events import EventHub
from infection_scan.server import InfectionScanService, create_app
from infection_scan.store import open_store

from fixtures.chain_support import make_record

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SERVER_MODULE = PROJECT_ROOT / "src" / "infection_scan" / "server.py"

CASE_KEY = "04e0a31d4d408a55#1"

#: 服务层**不得**具备的出站能力（import 层面）。
FORBIDDEN_MODULES = {
    "urllib",
    "urllib.request",
    "urllib.error",
    "http",
    "http.client",
    "httpx",
    "requests",
    "aiohttp",
    "socket",
    "smtplib",
}

#: 服务层**不得**调用的出站函数名（调用层面）。
#:
#: 只列**网络原语** —— ``post`` / ``put`` 这类词太泛（路由装饰器、字典方法
#: 都叫这个），列进来只会误报；真正的出站能力由上面的 import 扫描把住。
FORBIDDEN_CALLS = {
    "urlopen",
    "urlretrieve",
    "sendall",
    "sendto",
    "connect",
    "socket",
}


def _enc(case_key: str) -> str:
    """病例主键里的 ``#`` 是 URL 片段分隔符，进路径前要百分号编码。"""

    return quote(case_key, safe="")


class CountingReporter:
    """出站写回替身：**只记账**，不发任何请求。"""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def __call__(self, record) -> str:  # noqa: ANN001
        self.calls.append(str(getattr(record, "case_key", "")))
        return "RCPT-2026-0001"


@pytest.fixture()
def reporter() -> CountingReporter:
    return CountingReporter()


@pytest.fixture()
def hub() -> EventHub:
    return EventHub(buffer_size=64)


@pytest.fixture()
def service(tmp_path, hub: EventHub, reporter: CountingReporter) -> InfectionScanService:
    store = open_store(tmp_path / "no_autopush.sqlite3")
    return InfectionScanService(store, hub=hub, reporter=reporter)


@pytest.fixture()
def client(service: InfectionScanService) -> TestClient:
    with TestClient(create_app(service=service)) as test_client:
        yield test_client


def _seed_candidate(service: InfectionScanService) -> str:
    record = make_record(
        case_key=CASE_KEY,
        dept_code="0301",
        dept_name="呼吸内科",
        culture_send_date=dt.date(2026, 2, 1),
        culture_report_time=dt.datetime(2026, 2, 3, 9, 0),
    )
    service.run_chain_for(record)
    return CASE_KEY


def test_chain_run_does_not_push_outbound(
    client: TestClient, service: InfectionScanService, reporter: CountingReporter, hub: EventHub
) -> None:
    """跑判定链、登记候选 → 出站调用 0 次，事件流里没有上报类事件。"""

    _seed_candidate(service)

    assert reporter.calls == [], "判定链不该触发任何写回"
    assert service.outbound_calls == 0
    kinds = {event.type for event in hub.snapshot()}
    assert "outbound_result" not in kinds
    assert "step_done" in kinds and "candidate_changed" in kinds


def test_reading_candidates_does_not_push_outbound(
    client: TestClient, service: InfectionScanService, reporter: CountingReporter, hub: EventHub
) -> None:
    """看列表 / 看详情 → 出站调用 0 次。"""

    _seed_candidate(service)
    hub_before = len(hub.snapshot())

    assert client.get("/api/candidates").status_code == 200
    assert client.get(f"/api/candidates/{_enc(CASE_KEY)}").status_code == 200

    assert reporter.calls == []
    assert service.outbound_calls == 0
    assert len(hub.snapshot()) == hub_before, "读操作不产生任何事件"


def test_report_on_unconfirmed_candidate_is_403_and_zero_calls(
    client: TestClient, service: InfectionScanService, reporter: CountingReporter, hub: EventHub
) -> None:
    """未经确认就写回 → 403 + 明确文案，**出站请求数保持 0**。"""

    _seed_candidate(service)

    response = client.post(
        f"/api/candidates/{_enc(CASE_KEY)}/report", json={"operator": "院感监测员-甲"}
    )
    assert response.status_code == 403
    body = response.json()
    assert body["ok"] is False
    assert body["error_code"] == "CONFIRM_GATE_NOT_CONFIRMED"
    assert "确认" in body["message"], "403 要说清楚为什么被拦"
    assert body["hint"]

    assert reporter.calls == [], "未确认就写回：出站替身一次都不能被调用"
    assert service.outbound_calls == 0
    kinds = {event.type for event in hub.snapshot()}
    assert "outbound_result" not in kinds, "没外发过就不该有上报结果事件"

    # 候选状态也没被偷偷改掉
    assert service.store.get_candidate(CASE_KEY)["status"] == "draft"


def test_report_after_confirm_does_call_outbound(
    client: TestClient, service: InfectionScanService, reporter: CountingReporter, hub: EventHub
) -> None:
    """反向对照：确认之后再写回 → 出站**确实**被调用、回执拿到、事件发出。

    这一条是为了证明上面那几条不是「因为压根没接线所以当然为 0」。
    """

    _seed_candidate(service)
    confirmed = client.post(
        f"/api/candidates/{_enc(CASE_KEY)}/confirm", json={"operator": "院感监测员-甲"}
    )
    assert confirmed.status_code == 200

    response = client.post(
        f"/api/candidates/{_enc(CASE_KEY)}/report", json={"operator": "院感监测员-甲"}
    )
    assert response.status_code == 200
    assert response.json()["receipt"] == "RCPT-2026-0001"
    assert reporter.calls == [CASE_KEY], "确认之后写回，出站替身应被调用一次"
    assert service.outbound_calls == 1

    results = [event for event in hub.snapshot() if event.type == "outbound_result"]
    assert results, "写回结果要发事件"
    assert results[-1].data["ok"] is True
    assert results[-1].data["receipt"] == "RCPT-2026-0001"

    # 写回成功后候选转已上报（以回执号为凭）
    assert service.store.get_candidate(CASE_KEY)["status"] == "reported"
    assert service.store.get_candidate(CASE_KEY)["receipt"] == "RCPT-2026-0001"


def test_server_module_has_no_outbound_capability() -> None:
    """静态扫描：服务层自己没有 HTTP / socket 能力。

    出站只能由**注入**的出站客户端发起（任务 id 14 落地）；服务层若自带
    HTTP 能力，就多了一条「绕过确认门偷偷发出去」的路。
    """

    source = SERVER_MODULE.read_text(encoding="utf-8")
    tree = ast.parse(source)

    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported.add(node.module)
            for alias in node.names:
                imported.add(f"{node.module or ''}.{alias.name}".strip("."))

    forbidden_hits = sorted(
        name
        for name in imported
        if name in FORBIDDEN_MODULES or name.split(".")[0] in FORBIDDEN_MODULES
    )
    assert not forbidden_hits, f"服务层不应 import 出站能力：{forbidden_hits}"

    called: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name):
                called.add(func.id)
            elif isinstance(func, ast.Attribute):
                called.add(func.attr)
    forbidden_calls = sorted(called & FORBIDDEN_CALLS)
    assert not forbidden_calls, f"服务层不应调用出站函数：{forbidden_calls}"

    # 服务层源码里不该出现写死的地址
    assert "http://" not in source and "https://" not in source, "服务层不该写死地址"

    # 出站写回模块也不该被服务层直接依赖
    assert "infection_scan.outbound" not in source, "服务层不直接依赖出站模块"
