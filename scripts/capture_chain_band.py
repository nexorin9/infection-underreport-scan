#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""采集「判定链进度带」的真实渲染截图（任务 44 用）。

这是**开发期工具**，不是产品功能。它走的是真链路：

    真语料 → 真判定链 → 真事件总线 → 真 SSE → 真浏览器渲染 → PNG

与 ``scripts/capture_main_screen.py`` 的区别：那个脚本截的是**主屏候选表格**
（数据在服务启动前就灌好了），这个脚本截的是**判定链进度带**——它必须让
判定链**在服务运行期间**跑，事件才会真的从事件总线推到页面上。

三张截图对应任务书的三条验收：

* ``chain-01-progress-1440.png`` —— 五格按序点亮（每格带本步耗时与依据条款号）
* ``chain-02-detail-1440.png``   —— 展开某一步的来源视图清单
* ``chain-03-unknown-1440.png``  —— 事件丢了时标「状态未知，请点回放」（不显示假状态）

用法::

    python scripts/capture_chain_band.py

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

#: 要跑几条判定链（跑多条是为了找到一条**真的**带来源冲突的，让截图不摆拍）。
CHAIN_RUNS = 12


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
    clean = [item for item in facts if not item.get("noise_types")]
    return clean[:limit]


def _start_server(buffer_size: int) -> SimpleNamespace:
    """起一个真服务（真 SSE），事件总线缓冲条数可调。"""

    import uvicorn

    sys.path.insert(0, str(SRC))
    from infection_scan.events import EventHub
    from infection_scan.server import InfectionScanService, create_app
    from infection_scan.store import open_store

    workdir = pathlib.Path(tempfile.mkdtemp(prefix="infection-chain-band-"))
    store = open_store(workdir / "demo.sqlite3")
    hub = EventHub(buffer_size=buffer_size)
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


def _run_real_chains(service, facts: list[dict]) -> dict:
    """跑真判定链（每判完一个要素就往事件总线推一条 step_done）。"""

    from infection_scan.normalize import case_record_from_facts

    summary = {"runs": 0, "conflict_case": "", "degraded": 0}
    for item in facts:
        record = case_record_from_facts(item["input"])
        result = service.run_chain_for(record)
        summary["runs"] += 1
        steps = result.get("steps") or []
        if any(str(step.get("status")) == "degraded" for step in steps):
            summary["degraded"] += 1
        if not summary["conflict_case"] and any(
            str(step.get("verdict")) == "conflict" for step in steps
        ):
            summary["conflict_case"] = str(record.case_key)
    return summary


def _wait_stream_live(page, timeout_s: float = 15.0) -> None:
    page.wait_for_function(
        "window.infectionScan && window.infectionScan.state.stream.status === 'live'",
        timeout=int(timeout_s * 1000),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="采集判定链进度带的真实渲染截图")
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
        print("语料里没有干净病例", file=sys.stderr)
        return 2

    servers: list[SimpleNamespace] = []
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()

            # -- 场景一：判定链跑起来，五格按序点亮 --------------------------
            live = _start_server(buffer_size=256)
            servers.append(live)
            page = browser.new_page(viewport={"width": 1440, "height": 900}, device_scale_factor=2)
            page.goto(live.base_url + "/", wait_until="load")
            _wait_stream_live(page)
            summary = _run_real_chains(live.service, facts)
            print(f"真判定链：{summary}")
            page.wait_for_selector(
                '.chain__step[data-element="体温"][data-state="done"]', timeout=15000
            )
            page.wait_for_timeout(400)
            page.screenshot(path=str(OUT_DIR / "chain-01-progress-1440.png"))

            # -- 场景二：展开某一步的来源视图清单 --------------------------
            panel = page.locator(".panel--chain")
            first_toggle = page.locator(".chain__step .chain__toggle").first
            first_toggle.click()
            page.wait_for_timeout(250)
            panel.screenshot(path=str(OUT_DIR / "chain-02-detail-1440.png"))
            page.close()

            # -- 场景三：事件丢了 → 标「状态未知，请点回放」 -----------------
            small = _start_server(buffer_size=2)
            servers.append(small)
            # 先把五条判定链跑掉（缓冲只留最后 2 条），页面连上时前 3 条补不回来
            _run_real_chains(small.service, facts[:5])
            page = browser.new_page(viewport={"width": 1440, "height": 900}, device_scale_factor=2)
            page.goto(small.base_url + "/", wait_until="load")
            _wait_stream_live(page)
            page.wait_for_selector(
                '.chain__step[data-element="体温"][data-state="done"]', timeout=15000
            )
            page.wait_for_timeout(400)
            page.locator(".panel--chain").screenshot(
                path=str(OUT_DIR / "chain-03-unknown-1440.png")
            )
            page.close()
            browser.close()
    finally:
        for handle in servers:
            handle.server.should_exit = True
            handle.thread.join(timeout=5)

    for name in ("chain-01-progress-1440.png", "chain-02-detail-1440.png", "chain-03-unknown-1440.png"):
        path = OUT_DIR / name
        print(f"{path}：{'已生成' if path.is_file() else '缺失'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
