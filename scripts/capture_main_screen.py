#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""采集「实时界面主屏」的真实渲染截图（任务 15 用）。

这是**开发期工具**，不是产品功能：它

1. 用确定性语料（``tests/samples/语料_病例事实.jsonl``，只有病例事实、没有
   判定标签）跑**真实判定链**，把候选落进演示用状态库；
2. 用**真确认门**把其中几条推进到「已确认 / 退回补录」（有审计留痕）；
3. 起**真的常驻服务**（``python -m infection_scan.server``），浏览器打开
   ``http://127.0.0.1:<port>/``，页面自己拉 ``/api/candidates`` 取数；
4. 用本机 Chromium 截四档视口 + 空态 + 错态，落到 ``docs/screenshots/``。

与收尾任务 16 的 ``scripts/capture_screenshots.py`` 的区别：本脚本只覆盖
**主屏候选表格**这一个面（文件名 ``main-*``），任务 16 采完整交付集。

用法::

    python scripts/capture_main_screen.py            # 采集全部
    python scripts/capture_main_screen.py --keep-db  # 保留演示状态库（默认落临时目录）

依赖：playwright（开发期依赖，见 requirements-dev.txt）
    python -m playwright install chromium
未安装 playwright 时脚本给出明确提示并以退出码 2 结束，不静默跳过。
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

PROJECT_ROOT = pathlib.Path(__file__).resolve().parent.parent
SRC = PROJECT_ROOT / "src"
FACTS = PROJECT_ROOT / "tests" / "samples" / "语料_病例事实.jsonl"
OUT_DIR = PROJECT_ROOT / "docs" / "screenshots"

#: 演示用病例条数（一屏放得下，够看出四值结论与多种状态）。
DEMO_CASES = 18

#: (文件名, 视口宽, 视口高, 场景)
#:
#: **错态排最后**：错态那一幕要真的把服务停掉，服务停了后面的场景就没法截了。
SCENES = [
    ("main-01-candidates-1440.png", 1440, 900, "list"),
    ("main-02-empty-1440.png", 1440, 900, "empty"),
    ("main-03-candidates-1024.png", 1024, 900, "list"),
    ("main-04-candidates-768.png", 768, 1024, "list"),
    ("main-05-candidates-390.png", 390, 844, "list"),
    ("main-06-error-1440.png", 1440, 900, "error"),
]


def _free_port() -> int:
    """找一个空闲端口（避免与正在跑的服务撞端口）。"""

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _seed_demo_db(db_path: pathlib.Path) -> dict[str, int]:
    """跑真实判定链 + 真确认门，造一份演示用候选台账。"""

    sys.path.insert(0, str(SRC))
    from infection_scan.normalize import case_record_from_facts
    from infection_scan.server import InfectionScanService
    from infection_scan.store import open_store

    facts = [json.loads(line) for line in FACTS.read_text(encoding="utf-8").splitlines() if line.strip()]
    clean = [item for item in facts if not item.get("noise_types")][:DEMO_CASES]

    store = open_store(db_path)
    service = InfectionScanService(store, inbox_dir="inbox")

    confirmed = 0
    returned = 0
    for index, item in enumerate(clean):
        record = case_record_from_facts(item["input"])
        service.run_chain_for(record)
        key = record.case_key
        if index % 4 == 1:
            # 真确认门推进：草稿 → 已确认（有审计留痕）
            try:
                service.apply_action(key, "confirm", operator="院感监测员-演示")
                confirmed += 1
            except Exception:  # noqa: BLE001 - 演示数据造不出来就跳过这一条
                pass
        elif index % 7 == 3:
            # 真确认门推进：草稿 → 退回补录（写明缺哪些要素）
            try:
                service.apply_action(
                    key,
                    "return_for_completion",
                    operator="院感监测员-演示",
                    reason="缺体温采样时点，退回责任科室补录",
                    missing_elements=["体温 38.5℃ 采样时点"],
                )
                returned += 1
            except Exception as exc:  # noqa: BLE001 - 演示数据造不出来就跳过这一条
                print(f"  退回补录跳过 {key}：{exc}")

    return {"candidates": len(clean), "confirmed": confirmed, "returned": returned}


def _wait_ready(port: int, timeout_s: float = 30.0) -> bool:
    """等服务起来（探 ``/api/health``）。"""

    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=2) as resp:
                if resp.status == 200:
                    return True
        except (urllib.error.URLError, OSError):
            time.sleep(0.3)
    return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="采集实时界面主屏的真实渲染截图")
    parser.add_argument("--keep-db", action="store_true", help="保留演示状态库（默认落临时目录）")
    parser.add_argument("--scene", action="append", help="只采集某一场景（list / empty / error）")
    args = parser.parse_args(argv)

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
    workdir = pathlib.Path(tempfile.mkdtemp(prefix="infection-main-screen-"))
    db_path = workdir / "demo.sqlite3"

    stats = _seed_demo_db(db_path)
    print(f"演示台账：{stats}")

    port = _free_port()
    env = dict(os.environ)
    env["INFECTION_SCAN_DB"] = str(db_path)
    env["INFECTION_SCAN_PORT"] = str(port)
    env["INFECTION_SCAN_INBOX"] = "inbox"
    env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")

    # 服务日志落文件（不用 PIPE：管道写满会把服务进程卡死）
    server_log = open(workdir / "server.log", "w", encoding="utf-8")
    server = subprocess.Popen(
        [sys.executable, "-m", "infection_scan.server"],
        cwd=str(PROJECT_ROOT),
        env=env,
        stdout=server_log,
        stderr=subprocess.STDOUT,
    )

    try:
        if not _wait_ready(port):
            print("服务没起来", file=sys.stderr)
            if server.poll() is None:
                server.kill()
            print((workdir / "server.log").read_text(encoding="utf-8", errors="replace")[-2000:], file=sys.stderr)
            return 1

        scenes = [s for s in SCENES if not args.scene or s[3] in args.scene]
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            for name, width, height, scene in scenes:
                page = browser.new_page(
                    viewport={"width": width, "height": height},
                    device_scale_factor=2,
                )
                # **不能用 networkidle**：页面常驻一条 SSE 连接（/api/stream），
                # 网络永远不会「空闲」，等 networkidle 会一直等到超时。
                page.goto(f"http://127.0.0.1:{port}/", wait_until="load")
                try:
                    page.wait_for_selector("#candidate-body tr.table__row", timeout=15000)
                except Exception:  # noqa: BLE001 - 空态 / 错态没有数据行
                    pass
                page.wait_for_timeout(500)

                if scene == "empty":
                    # 筛一个台账里没有的状态 → 走真实的空态分支
                    # （下拉里的取值都来自台账，筛不存在的月份不算数）
                    page.select_option("#f-status", "rejected")
                    page.wait_for_timeout(800)
                elif scene == "error":
                    # **页面先加载，再停服务，再重新取数** —— 停服务前就刷新页面
                    # 会连页面本身都打不开（ERR_CONNECTION_REFUSED），截不到
                    # 界面自己的错态。这里停服务后调页面里的取数入口，走的
                    # 是真实���「服务不可达」分支。
                    server.terminate()
                    try:
                        server.wait(timeout=8)
                    except subprocess.TimeoutExpired:
                        server.kill()
                    page.evaluate("() => window.infectionScan.loadCandidates()")
                    page.wait_for_selector('body[data-view-state="error"]', timeout=15000)
                    page.wait_for_timeout(400)

                target = OUT_DIR / name
                page.screenshot(path=str(target))

                metrics = page.evaluate(
                    "() => ({"
                    "  scrollWidth: document.documentElement.scrollWidth,"
                    "  innerWidth: window.innerWidth,"
                    "  viewState: document.body.getAttribute('data-view-state'),"
                    "  rows: document.querySelectorAll('#candidate-body tr.table__row').length,"
                    "  errorCode: (document.getElementById('error-code-value')||{}).textContent"
                    "})"
                )
                print(
                    f"{name}: 视口 {width}×{height} · 状态 {metrics['viewState']} · "
                    f"行数 {metrics['rows']} · scrollWidth {metrics['scrollWidth']} "
                    f"(innerWidth {metrics['innerWidth']})"
                )
                if metrics["scrollWidth"] > metrics["innerWidth"]:
                    print(f"  !! {name} 出现页面级横向滚动", file=sys.stderr)
                page.close()
            browser.close()
    finally:
        if server.poll() is None:
            server.terminate()
            try:
                server.wait(timeout=8)
            except subprocess.TimeoutExpired:
                server.kill()
        server_log.close()

    if args.keep_db:
        print(f"演示状态库：{db_path}")
    print(f"截图已落：{OUT_DIR}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
