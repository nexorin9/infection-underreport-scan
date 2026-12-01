#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""采集「要素级证据卡 + 四操作」的真实渲染截图（任务 45 用）。

这是**开发期工具**，不是产品功能。它走的是真链路：

    真语料 → 真判定链 → 真台账 → 真 REST → 真浏览器渲染 → PNG

与 ``scripts/capture_chain_band.py`` 的区别：那个脚本截的是**判定链进度带**
（判定链必须在服务运行期间跑，事件才会真的从事件总线推到页面上）；这个脚本
截的是**要素级证据卡** —— 证据来自台账里的步骤账与候选行，所以要先跑判定链
把证据落账，再让界面把这条候选的证据渲染出来。

三张截图对应任务书的三条验收：

* ``evidence-01-card-1440.png``   —— 证据卡：结论四值 / 缺口与冲突 / 五要素明细 /
  确认留痕；四个动作按钮按状态启禁
* ``evidence-02-form-1440.png``   —— 「退回补录」表单打开：确认人 / 理由 /
  需补要素（勾选清单来自证据卡里的缺口明细）
* ``evidence-03-alert-1440.png``  —— 写回失败告警条：错误码 + 建议动作 +
  「重试写回」按钮

用法::

    python scripts/capture_evidence_card.py

依赖：playwright（开发期依赖，见 requirements-dev.txt）
    python -m playwright install chromium
未安装 playwright 时脚本给出明确提示并以退出码 2 结束，不静默跳过。
"""

from __future__ import annotations

import argparse
import json
import pathlib
import socket
import sys
import tempfile
import threading
import time
from types import SimpleNamespace

PROJECT_ROOT = pathlib.Path(__file__).resolve().parent.parent
SRC = PROJECT_ROOT / "src"
FACTS = PROJECT_ROOT / "tests" / "samples" / "语料_病例事实.jsonl"
OUT_DIR = PROJECT_ROOT / "docs" / "screenshots"

#: 跑多少条判定链（多跑几条是为了挑到一条**真的**带缺口或冲突的，不摆拍）。
CHAIN_RUNS = 24


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _load_facts(limit: int) -> list[dict]:
    facts = [
        json.loads(line)
        for line in FACTS.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    return facts[:limit]


def _start_server() -> SimpleNamespace:
    """起一个真服务（真 REST + 真 SSE）。"""

    import uvicorn

    sys.path.insert(0, str(SRC))
    from infection_scan.events import EventHub
    from infection_scan.server import InfectionScanService, create_app
    from infection_scan.store import open_store

    workdir = pathlib.Path(tempfile.mkdtemp(prefix="infection-evidence-card-"))
    store = open_store(workdir / "demo.sqlite3")
    hub = EventHub(buffer_size=256)
    service = InfectionScanService(store, hub=hub, inbox_dir="inbox")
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
    else:  # pragma: no cover - 起不来是环境问题
        raise RuntimeError("常驻服务没起来")
    return SimpleNamespace(
        port=port,
        base_url=f"http://127.0.0.1:{port}",
        hub=hub,
        service=service,
        server=server,
        thread=thread,
        workdir=workdir,
    )


def _run_real_chains(service, facts: list[dict]) -> list[str]:
    """跑真判定链，把要素级证据落进步骤账与候选台账。"""

    from infection_scan.normalize import case_record_from_facts

    keys: list[str] = []
    for item in facts:
        record = case_record_from_facts(item["input"])
        service.run_chain_for(record)
        keys.append(str(record.case_key))
    return keys


def _pick_gap_case(service) -> str:
    """挑一条**真的带缺口或冲突**的候选（截图不摆拍）。

    证据卡的价值在「缺哪个要素 / 跟哪条口径冲突」—— 截一条全齐备的等于
    没截到东西。找不到就退回第一条。
    """

    fallback = ""
    for row in service.store.list_candidates(limit=200):
        key = str(row.get("case_key") or "")
        if not key:
            continue
        if not fallback:
            fallback = key
        if str(row.get("verdict") or "") in ("missing", "conflict"):
            return key
    return fallback


def _wait_stream_live(page, timeout_s: float = 15.0) -> None:
    page.wait_for_function(
        "window.infectionScan && window.infectionScan.state.stream.status === 'live'",
        timeout=int(timeout_s * 1000),
    )


def _open_first_candidate(page, case_key: str = "") -> str:
    """点开指定候选（不给就点第一条），证据卡随之展开，返回病例键。"""

    page.wait_for_selector("#candidate-body tr.table__row[data-case-key]", timeout=15000)
    if case_key:
        row = page.locator(f'#candidate-body tr.table__row[data-case-key="{case_key}"]').first
    else:
        row = page.locator("#candidate-body tr.table__row[data-case-key]").first
    key = str(row.get_attribute("data-case-key"))
    row.click()
    page.wait_for_function(
        "window.infectionScan.evidence.status() !== ''", timeout=15000
    )
    page.wait_for_timeout(300)
    return key


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="采集要素级证据卡的真实渲染截图")
    parser.parse_args(argv)

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print(
            "缺少 playwright：pip install playwright && python -m playwright install chromium",
            file=sys.stderr,
        )
        return 2

    if not FACTS.is_file():
        print(f"找不到语料：{FACTS}", file=sys.stderr)
        return 2

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    facts = _load_facts(CHAIN_RUNS)
    if not facts:
        print("语料是空的", file=sys.stderr)
        return 2

    servers: list[SimpleNamespace] = []
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()

            live = _start_server()
            servers.append(live)
            # 视口开得够高：证据卡比一屏长，截图**不能拼接** ——
            # 拼接会把吸顶的顶栏拍到卡片中间，看着像渲染错位。
            page = browser.new_page(
                viewport={"width": 1440, "height": 1900}, device_scale_factor=2
            )
            page.goto(live.base_url + "/", wait_until="load")
            _wait_stream_live(page)

            # 真判定链 → 真台账 → 界面上真的能点开证据
            _run_real_chains(live.service, facts)
            gap_case = _pick_gap_case(live.service)
            print(f"截哪条候选：{gap_case}")
            page.reload(wait_until="load")
            _wait_stream_live(page)
            key = _open_first_candidate(page, gap_case)

            # -- 场景一：证据卡内容 -----------------------------------------
            page.locator(".panel--evidence").screenshot(
                path=str(OUT_DIR / "evidence-01-card-1440.png")
            )

            # -- 场景二：退回补录表单（需补要素勾选清单来自缺口明细）--------
            page.click("#btn-evidence-return")
            page.wait_for_timeout(250)
            page.locator(".panel--evidence").screenshot(
                path=str(OUT_DIR / "evidence-02-form-1440.png")
            )
            page.click("#btn-evidence-cancel")
            page.wait_for_timeout(150)

            # -- 场景三：写回失败告警条 -------------------------------------
            # 造一次「已确认但写回没成功」：确认 → 登记待重投回执行。
            from fastapi.testclient import TestClient

            from infection_scan.server import create_app

            client = TestClient(create_app(service=live.service))
            client.post(f"/api/candidates/{key.replace('#', '%23')}/confirm",
                        json={"operator": "院感-张三"})
            row = live.service.store.get_candidate(key) or {}
            idem = str(row.get("idempotency_key") or "")
            if idem:
                live.service.store.ensure_report(
                    idempotency_key=idem,
                    case_key=key,
                    period=str(row.get("period") or ""),
                    rule_version=str(row.get("rule_version") or ""),
                    status="pending",
                )
                live.service.store.update_report(
                    idem,
                    status="failed",
                    error_code="OUTBOUND_RETRY_EXHAUSTED",
                    detail="对端 503 Service Unavailable",
                    attempts=3,
                    peer_error_code="E503",
                )
            page.reload(wait_until="load")
            _wait_stream_live(page)
            _open_first_candidate(page, gap_case)
            page.wait_for_selector("#evidence-alert:not([hidden])", timeout=15000)
            page.wait_for_timeout(250)
            page.locator(".panel--evidence").screenshot(
                path=str(OUT_DIR / "evidence-03-alert-1440.png")
            )
            page.close()
            browser.close()
    finally:
        for handle in servers:
            handle.server.should_exit = True
            handle.thread.join(timeout=5)

    for name in (
        "evidence-01-card-1440.png",
        "evidence-02-form-1440.png",
        "evidence-03-alert-1440.png",
    ):
        path = OUT_DIR / name
        print(f"{path}：{'已生成' if path.is_file() else '缺失'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
