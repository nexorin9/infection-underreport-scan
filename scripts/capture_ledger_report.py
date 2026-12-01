#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""采集「上报台账 + 监测周报」两个视图的真实渲染截图（任务 46 用）。

这是**开发期工具**，不是产品功能：它

1. 用确定性语料（``tests/samples/语料_病例事实.jsonl``，只有病例事实、没有
   判定标签）跑**真实判定链**，把候选落进演示用状态库；
2. 用**真确认门**把其中几条推进到「已确认」，再走**真写回路径**
   （回执台账、幂等键、退避重试全部复用真实代码）推进到「已上报」——
   只有网络那一跳换成本地替身，其余全是真逻辑；
3. 起**真的常驻服务**（``python -m infection_scan.server``），浏览器打开
   ``http://127.0.0.1:<port>/``，页面自己拉 ``/api/ledger`` 与 ``/api/report``；
4. 用本机 Chromium 截四档视口，逐档断言**没有页面级横向滚动**，
   落到 ``docs/screenshots/``。

与 ``scripts/capture_main_screen.py`` 的区别：那支只覆盖**候选表格**这一个面
（文件名 ``main-*``），本支覆盖台账与周报（文件名 ``ledger-*`` / ``report-*``）。

用法::

    python scripts/capture_ledger_report.py           # 采集全部
    python scripts/capture_ledger_report.py --keep-db # 保留演示状态库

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

#: 演示用病例条数（够看清台账的多状态与周报的指标卡）。
DEMO_CASES = 18

#: (文件名, 视口宽, 视口高, 视图)
SCENES = [
    ("ledger-01-ledger-1440.png", 1440, 900, "ledger"),
    ("ledger-02-ledger-1024.png", 1024, 900, "ledger"),
    ("ledger-03-ledger-768.png", 768, 1024, "ledger"),
    ("ledger-04-ledger-390.png", 390, 844, "ledger"),
    ("ledger-05-report-1440.png", 1440, 900, "report"),
    ("ledger-06-report-768.png", 768, 1024, "report"),
    ("ledger-07-report-390.png", 390, 844, "report"),
]


def _free_port() -> int:
    """找一个空闲端口（避免与正在跑的服务撞端口）。"""

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _seed_demo_db(db_path: pathlib.Path) -> dict[str, int]:
    """跑真实判定链 + 真确认门 + 真写回路径，造一份演示用台账。"""

    sys.path.insert(0, str(SRC))
    from infection_scan.normalize import case_record_from_facts
    from infection_scan.server import InfectionScanService
    from infection_scan.store import open_store

    facts = [
        json.loads(line)
        for line in FACTS.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    clean = [item for item in facts if not item.get("noise_types")][:DEMO_CASES]

    store = open_store(db_path)

    def _local_reporter(record) -> str:
        """本地替身：只替掉网络那一跳，返回一个回执号。

        **不是 mock 业务逻辑** —— 幂等键、回执台账、状态迁移、退避重试
        走的都是真实代码路径；换掉的只是「发到院感监测系统」这一次外发。
        """

        return f"RCPT-DEMO-{str(getattr(record, 'case_key', ''))[-4:]}"

    service = InfectionScanService(
        store,
        reporter=_local_reporter,
        inbox_dir="inbox",
    )

    confirmed = 0
    reported = 0
    for index, item in enumerate(clean):
        record = case_record_from_facts(item["input"])
        # **演示数据统一落在两个监测月份** —— 语料事实的送检日期跨了好几个月，
        # 落进各自的月份会让周报那一格几乎是空的，看不出指标卡与感染谱长什么样。
        period = "2026-01" if index % 4 == 0 else "2026-02"
        service.run_chain_for(record, period=period)
        key = record.case_key
        if index % 3 == 2:
            # 留一条草稿在台账之外（草稿不是监测事实，不进台账）
            continue
        # 真确认门推进：草稿 → 已确认（有审计留痕）
        try:
            service.apply_action(key, "confirm", operator="院感监测员-演示")
            confirmed += 1
        except Exception:  # noqa: BLE001 - 演示数据造不出来就跳过这一条
            continue
        if index % 4 == 0 or index % 6 == 3:
            # 真写回路径：已确认 → 已上报（回执号入回执台账）。
            #
            # **两个月份都要有「已上报」**：漏报率 = (已确认 − 已报告) / 已确认
            # （WS/T 312—2023 §6.2.2）。只在一个月报，另一种月份的漏报率就是
            # 100%，截图上看着像算错了 —— 其实只是演示数据分布不匀。
            try:
                service.submit_report(key, operator="院感监测员-演示")
                reported += 1
            except Exception as exc:  # noqa: BLE001 - 演示数据造不出来就跳过这一条
                print(f"  上报跳过 {key}：{exc}")

    return {"candidates": len(clean), "confirmed": confirmed, "reported": reported}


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
    parser = argparse.ArgumentParser(description="采集上报台账与监测周报的真实渲染截图")
    parser.add_argument("--keep-db", action="store_true", help="保留演示状态库（默认落临时目录）")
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
    workdir = pathlib.Path(tempfile.mkdtemp(prefix="infection-ledger-report-"))
    db_path = workdir / "demo.sqlite3"

    stats = _seed_demo_db(db_path)
    print(f"演示台账：{stats}")

    port = _free_port()
    env = dict(os.environ)
    env["INFECTION_SCAN_DB"] = str(db_path)
    env["INFECTION_SCAN_PORT"] = str(port)
    env["INFECTION_SCAN_INBOX"] = "inbox"
    env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")

    server_log = open(workdir / "server.log", "w", encoding="utf-8")
    server = subprocess.Popen(
        [sys.executable, "-m", "infection_scan.server"],
        cwd=str(PROJECT_ROOT),
        env=env,
        stdout=server_log,
        stderr=subprocess.STDOUT,
    )

    failures: list[str] = []
    try:
        if not _wait_ready(port):
            print("服务没起来", file=sys.stderr)
            if server.poll() is None:
                server.kill()
            print(
                (workdir / "server.log").read_text(encoding="utf-8", errors="replace")[-2000:],
                file=sys.stderr,
            )
            return 1

        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            for name, width, height, view in SCENES:
                page = browser.new_page(
                    viewport={"width": width, "height": height},
                    device_scale_factor=2,
                )
                # **不能用 networkidle**：页面常驻一条 SSE 连接（/api/stream），
                # 网络永远不会「空闲」，等 networkidle 会一直等到超时。
                page.goto(f"http://127.0.0.1:{port}/", wait_until="load")
                page.wait_for_timeout(600)

                # 切到目标视图（走界面自己的入口，不改 URL 参数）
                page.click(f'[data-view-target="{view}"]')
                try:
                    if view == "ledger":
                        page.wait_for_selector("#ledger-body tr.table__row", timeout=15000)
                    else:
                        page.wait_for_selector("#report-spectrum-body tr", timeout=15000)
                except Exception:  # noqa: BLE001 - 空态 / 错态没有数据行
                    pass
                page.wait_for_timeout(600)

                target = OUT_DIR / name
                page.screenshot(path=str(target))

                metrics = page.evaluate(
                    "() => ({"
                    "  scrollWidth: document.documentElement.scrollWidth,"
                    "  innerWidth: window.innerWidth,"
                    "  view: document.body.getAttribute('data-view'),"
                    "  ledgerRows: document.querySelectorAll('#ledger-body tr.table__row').length,"
                    "  ledgerHeaders: document.querySelectorAll('.table--ledger thead th').length,"
                    "  visibleLedgerHeaders: Array.from("
                    "    document.querySelectorAll('.table--ledger thead th')"
                    "  ).filter(function (th) { return th.offsetParent !== null; }).length,"
                    "  reportRows: document.querySelectorAll('#report-cases-body tr').length,"
                    "  underreport: (document.getElementById('metric-underreport-rate')||{}).textContent,"
                    "  episodes: (document.getElementById('metric-confirmed-episodes')||{}).textContent,"
                    "  wraps: Array.from("
                    "    document.querySelectorAll('[data-view-panel]:not([hidden]) .table-wrap')"
                    "  ).map(function (el) {"
                    "    return {sw: el.scrollWidth, cw: el.clientWidth};"
                    "  })"
                    "})"
                )
                print(
                    f"{name}: 视口 {width}×{height} · 视图 {metrics['view']} · "
                    f"台账行 {metrics['ledgerRows']} · 台账可见列 {metrics['visibleLedgerHeaders']}"
                    f"/{metrics['ledgerHeaders']} · 周报逐例行 {metrics['reportRows']} · "
                    f"漏报率 {metrics['underreport']} · 已确认例次 {metrics['episodes']} · "
                    f"scrollWidth {metrics['scrollWidth']} (innerWidth {metrics['innerWidth']})"
                )
                if metrics["scrollWidth"] > metrics["innerWidth"]:
                    failures.append(f"{name} 出现页面级横向滚动")
                    print(f"  !! {name} 出现页面级横向滚动", file=sys.stderr)
                # 页面不横向滚动**不等于**表格不横向滚动：表格在容器里照样能
                # 横向滑，右侧那一列（状态）就被裁掉了 —— 那正是院感科最要看
                # 的一列。所以容器级也断言。
                for wrap in metrics["wraps"]:
                    if wrap["sw"] > wrap["cw"]:
                        failures.append(
                            f"{name} 表格容器内横向滚动（{wrap['sw']} > {wrap['cw']}）"
                        )
                        print(
                            f"  !! {name} 表格容器内横向滚动：{wrap['sw']} > {wrap['cw']}",
                            file=sys.stderr,
                        )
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
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
