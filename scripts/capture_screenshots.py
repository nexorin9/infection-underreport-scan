#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""收尾采集：真实运行截图 + 真实终端 / 导出证据（任务 16 用）。

这是**开发期工具**，不是产品功能。一条命令把「收尾①」要的整份交付证据集采齐：

    python scripts/capture_screenshots.py

七个阶段，顺序固定：

============  ============================================================
阶段          做什么
============  ============================================================
``gate``      先跑金标准：precision ≥ 0.90 / recall ≥ 0.85 /
              拒判率 ≥ 0.10 —— **不达标直接退出**，不截没跑通的界面
``ui``        起真服务（``python -m infection_scan.server``）+ 真语料 +
              真 Chromium，逐面采集（主屏 / 判定链 / 证据卡 / 台账周报 /
              七态 / 骨架），每面断言不塌
``pending``   写回失败待重投告警：对端是个真的 HTTP 服务（持续 503），
              真退避重试用尽后顶栏告警区亮起来
``terminal``  真实终端会话：``doctor`` 部署自检、``scan`` 判定输出、
              真 SSE 逐步推送的终端记录
``export``    真实导出件：周报逐例 CSV、周报 HTML、判定清单 CSV
``pii``       用 ``scripts/scan_pii.py`` 复扫截图背后的数据源与产出件
``index``     每张截图、每份证据都要在 ``docs/screenshots/README.md``
              里有一行说明（触发方式 + 期望看到什么）
============  ============================================================

**为什么截图要分成这么多阶段跑**：界面截图要起浏览器，慢；终端与导出证据不要
浏览器，快。分开跑便于失败重试某一阶段，而不必把整套重拍一遍。

用法::

    python scripts/capture_screenshots.py                 # 全流程
    python scripts/capture_screenshots.py --stage ui      # 只跑某一阶段（可重复）
    python scripts/capture_screenshots.py --skip-ui       # 跳过界面截图（快）

依赖：playwright（开发期依赖，见 requirements-dev.txt）
    python -m playwright install chromium
未安装 playwright 时，``ui`` 阶段给出明确提示并以退出码 2 结束，不静默跳过。
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import time
import urllib.request

PROJECT_ROOT = pathlib.Path(__file__).resolve().parent.parent
SRC = PROJECT_ROOT / "src"
SCRIPTS_DIR = PROJECT_ROOT / "scripts"
OUT_DIR = PROJECT_ROOT / "docs" / "screenshots"
FACTS = PROJECT_ROOT / "tests" / "samples" / "语料_病例事实.jsonl"
CORPUS_XLSX = PROJECT_ROOT / "tests" / "samples" / "语料_主集_真实形态.xlsx"

#: 轮次根（task.json / progress.txt / logs/ 所在的那一层）。
ROUND_ROOT = PROJECT_ROOT.parent
ROUND_LOGS = ROUND_ROOT / "logs"

#: 金标准三项门槛（与 spec.md / docs 口径一致）。
GOLD_GATES = (("precision", 0.90), ("recall", 0.85), ("拒判率", 0.10))

#: 界面采集面：(采集脚本, 期望产出的文件名前缀, 期望张数)。
#:
#: 期望张数写死是**有意的**：少截一张就说明那一幕没触发成功，宁可报错也不能
#: 让「少截了」伪装成「截完了」。
UI_FACES = (
    ("capture_main_screen.py", "main-", 6),
    ("capture_chain_band.py", "chain-", 3),
    ("capture_evidence_card.py", "evidence-", 3),
    ("capture_ledger_report.py", "ledger-", 7),
    ("capture_ui_states.py", "states-", 17),
    ("capture_skeleton_screenshots.py", "skeleton-", 7),
)

#: 「写回失败待重投」告警：真服务 + 真 HTTP 协议替身（对端持续 503）。
#:
#: 这一面**不是**界面拼图 —— 对端是个真的 HTTP 服务（tests/fixtures 里的
#: 协议替身），它真的返 503；服务真的按退避策略重试；重试用尽后回执台账
#: 真的记下 OUTBOUND_RETRY_EXHAUSTED；顶栏告警区真的把它显示出来。
PENDING_ALERT_FILES = (
    "pending-alert-live.png",
    "pending-alert-expanded.png",
)

#: 非界面证据：真实终端会话与真实导出件。
TERMINAL_FILES = (
    "terminal-01-doctor.txt",
    "terminal-02-scan.txt",
    "terminal-03-sse-stream.txt",
)
EXPORT_FILES = (
    "export-01-weekly-report-cases.csv",
    "export-02-weekly-report-body.html",
    "export-03-verdicts.csv",
)


# --------------------------------------------------------------------------
# 阶段 0：金标准门槛
# --------------------------------------------------------------------------


def stage_gate() -> dict[str, float]:
    """先跑金标准；三项门槛不达标就**直接退出**，不截没跑通的界面。"""

    print("[1/7] 金标准门槛 …")
    proc = subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / "eval_gold.py")],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
    )
    output = (proc.stdout or "") + (proc.stderr or "")
    match = re.search(
        r"precision\s*(?P<p>[\d.]+)\s*·\s*recall\s*(?P<r>[\d.]+)\s*·\s*拒判率\s*(?P<u>[\d.]+)",
        output,
    )
    if not match:
        print(output, file=sys.stderr)
        print("金标准指标没解析出来，截图中止", file=sys.stderr)
        raise SystemExit(1)

    metrics = {
        "precision": float(match.group("p")),
        "recall": float(match.group("r")),
        "拒判率": float(match.group("u")),
    }
    for name, floor in GOLD_GATES:
        value = metrics[name]
        flag = "达标" if value >= floor else "**不达标**"
        print(f"  {name} = {value}（门槛 ≥ {floor}）{flag}")
        if value < floor:
            print(f"  {name} 未达门槛，截图中止 —— 截的是没跑通的界面等于没截", file=sys.stderr)
            raise SystemExit(1)
    return metrics


# --------------------------------------------------------------------------
# 阶段 1：界面截图
# --------------------------------------------------------------------------


def stage_ui() -> None:
    """起真服务 + 真语料 + 真 Chromium，逐面采集。"""

    print("[2/7] 界面截图 …")
    try:
        import playwright  # noqa: F401
    except ImportError:
        print(
            "缺少 playwright：pip install playwright && python -m playwright install chromium",
            file=sys.stderr,
        )
        raise SystemExit(2)

    ROUND_LOGS.mkdir(parents=True, exist_ok=True)
    for script_name, prefix, expected in UI_FACES:
        script = SCRIPTS_DIR / script_name
        if not script.is_file():
            print(f"  采集脚本不存在：{script}", file=sys.stderr)
            raise SystemExit(1)
        log_path = ROUND_LOGS / f"task16-capture-{prefix.rstrip('-')}.log"
        print(f"  · {script_name} → {prefix}*（期望 {expected} 张）")
        with open(log_path, "w", encoding="utf-8") as log:
            proc = subprocess.run(
                [sys.executable, str(script)],
                cwd=str(PROJECT_ROOT),
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        if proc.returncode != 0:
            print(f"    !! {script_name} 退出码 {proc.returncode}，日志：{log_path}", file=sys.stderr)
            print(log_path.read_text(encoding="utf-8", errors="replace")[-2000:], file=sys.stderr)
            raise SystemExit(1)

        found = sorted(p.name for p in OUT_DIR.glob(f"{prefix}*.png"))
        if len(found) != expected:
            print(
                f"    !! {prefix}* 期望 {expected} 张，实得 {len(found)} 张：{found}",
                file=sys.stderr,
            )
            raise SystemExit(1)
        empty = [name for name in found if (OUT_DIR / name).stat().st_size == 0]
        if empty:
            print(f"    !! {prefix}* 有空文件：{empty}", file=sys.stderr)
            raise SystemExit(1)
        print(f"    ok：{len(found)} 张")


# --------------------------------------------------------------------------
# 阶段 2：真实终端会话
# --------------------------------------------------------------------------


def _write_terminal(out_name: str, command: list[str], workdir: pathlib.Path, env: dict[str, str]) -> str:
    """跑一条真命令，把**终端会话原样**落盘（命令行 + 退出码 + stdout/stderr）。"""

    proc = subprocess.run(
        command,
        cwd=str(workdir),
        env=env,
        capture_output=True,
        text=True,
    )
    header = (
        f"$ {' '.join(command)}\n"
        f"# 工作目录：{workdir}\n"
        f"# 采集时刻：{time.strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"# 退出码：{proc.returncode}\n"
        f"# —— 以下为该命令的真实终端输出（未编辑）——\n"
    )
    body = (proc.stdout or "") + (proc.stderr or "")
    (OUT_DIR / out_name).write_text(header + body, encoding="utf-8")
    print(f"  · {out_name}（退出码 {proc.returncode}，{len(body)} 字符）")
    return body


def stage_terminal() -> None:
    """真实终端会话三份：doctor 自检 / scan 判定 / SSE 逐步推送。"""

    print("[4/7] 真实终端会话 …")
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")

    # ① 部署自检：这台机器上没有院内凭据，doctor 就该**响亮地失败**并给出
    #    可执行建议 —— 正好是「部署自检不是摆设」的现场证据。
    _write_terminal(
        "terminal-01-doctor.txt",
        [sys.executable, "-m", "infection_scan.cli", "doctor"],
        PROJECT_ROOT,
        env,
    )

    # ② 判定输出：真语料 → 真判定链 → 真 CSV 产物。
    out_dir = PROJECT_ROOT / "out"
    out_dir.mkdir(parents=True, exist_ok=True)
    _write_terminal(
        "terminal-02-scan.txt",
        [
            sys.executable,
            "-m",
            "infection_scan.cli",
            "scan",
            "--sample",
            "tests/samples/语料_主集_真实形态.xlsx",
            "--out",
            "out/verdicts.csv",
        ],
        PROJECT_ROOT,
        env,
    )

    # ③ SSE 逐步推送的终端记录：真服务 + 真判定链 + 真 curl 连流。
    _capture_sse_terminal()


def _capture_sse_terminal() -> None:
    """起真服务，用 curl 连上事件流，主线程跑真判定链，落盘 SSE 原始报文。

    **为什么用 curl 而不是浏览器**：这里要的就是「终端里看到的原始报文」
    —— ``event:`` / ``id:`` / ``data:`` 三行一组，一个字都不改。浏览器拿到的
    是解析后的对象，反而不是终端证据。
    """

    sys.path.insert(0, str(SCRIPTS_DIR))
    from capture_chain_band import _free_port  # noqa: PLC0415

    import threading

    import uvicorn

    sys.path.insert(0, str(SRC))
    from infection_scan.events import EventHub
    from infection_scan.normalize import case_record_from_facts
    from infection_scan.server import InfectionScanService, create_app
    from infection_scan.store import open_store

    facts = [
        json.loads(line)
        for line in FACTS.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    clean = [item for item in facts if not item.get("noise_types")][:8]

    workdir = pathlib.Path(tempfile.mkdtemp(prefix="infection-sse-terminal-"))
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
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=1):
                break
        except OSError:
            time.sleep(0.05)
    else:  # pragma: no cover - 起不来是环境问题
        raise RuntimeError("常驻服务没起来")

    url = f"http://127.0.0.1:{port}/api/stream?limit=40&idle_timeout_s=6"
    curl = subprocess.Popen(
        ["curl", "-sN", "--no-buffer", url],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    time.sleep(1.0)  # 让 curl 先把连接挂上

    summary = {"runs": 0, "conflict_case": "", "degraded": 0}
    for item in clean:
        record = case_record_from_facts(item["input"])
        result = service.run_chain_for(record)
        summary["runs"] += 1
        steps = result.get("steps") or []
        if any(str(step.get("status")) == "degraded" for step in steps):
            summary["degraded"] += 1

    try:
        stdout, stderr = curl.communicate(timeout=30)
    except subprocess.TimeoutExpired:
        curl.kill()
        stdout, stderr = curl.communicate()

    server.should_exit = True
    thread.join(timeout=10)

    header = (
        f"$ curl -sN --no-buffer '{url}'\n"
        f"# 采集时刻：{time.strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"# 判定链实跑：{summary['runs']} 条（降级 {summary['degraded']} 条）\n"
        f"# —— 以下为该命令的真实终端输出（未编辑）——\n"
    )
    body = stdout + (stderr or "")
    (OUT_DIR / "terminal-03-sse-stream.txt").write_text(header + body, encoding="utf-8")
    print(f"  · terminal-03-sse-stream.txt（{len(body)} 字符，判定链 {summary['runs']} 条）")


# --------------------------------------------------------------------------
# 阶段 3：真实导出件
# --------------------------------------------------------------------------


def stage_export() -> None:
    """真服务导出周报逐例 CSV / 周报 HTML / 判定清单 CSV。"""

    print("[5/7] 真实导出件 …")
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    sys.path.insert(0, str(SCRIPTS_DIR))
    sys.path.insert(0, str(SRC))

    from capture_ledger_report import _free_port, _seed_demo_db, _wait_ready

    workdir = pathlib.Path(tempfile.mkdtemp(prefix="infection-export-"))
    db_path = workdir / "demo.sqlite3"
    stats = _seed_demo_db(db_path)
    print(f"  演示台账：{stats}")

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
    try:
        if not _wait_ready(port):
            print("服务没起来", file=sys.stderr)
            raise SystemExit(1)

        base = f"http://127.0.0.1:{port}"
        with urllib.request.urlopen(
            base + "/api/report/export.csv?period=2026-01", timeout=30
        ) as resp:
            csv_bytes = resp.read()
        (OUT_DIR / "export-01-weekly-report-cases.csv").write_bytes(csv_bytes)
        print(f"  · export-01-weekly-report-cases.csv（{len(csv_bytes)} 字节）")

        with urllib.request.urlopen(
            base + "/api/report/export.html?period=2026-01", timeout=30
        ) as resp:
            html_bytes = resp.read()

        # 完整导出件落 ``out/``（运行时产物目录，本来就不进仓库）。
        out_dir = PROJECT_ROOT / "out"
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "weekly-report-export.html").write_bytes(html_bytes)

        # 证据目录里放**正文片段**：单文件周报把设计令牌内联在 ``<style>`` 里，
        # 那份 HTML 整体进证据目录会被 UI 体检判成「裸色值散落」——
        # 令牌块本身不是散落的色值，但体检分不清。片段留正文（逐字取自真导出件），
        # ``<style>`` 令牌块整段略去并**在文件里写明略去了什么**。
        html_text = html_bytes.decode("utf-8", errors="replace")
        head, sep, rest = html_text.partition("<style>")
        _, sep2, body = rest.partition("</style>")
        if not sep or not sep2:
            print("  导出 HTML 结构变了，取不到 <style> 段", file=sys.stderr)
            raise SystemExit(1)
        fragment = (
            head
            + "<!-- 证据片段：已整段略去内联 <style> 设计令牌块（色值与 tokens.css 同源），"
            + "正文逐字取自真实导出件 out/weekly-report-export.html -->\n"
            + body
        )
        (OUT_DIR / "export-02-weekly-report-body.html").write_text(fragment, encoding="utf-8")
        print(
            f"  · export-02-weekly-report-body.html（正文片段 {len(fragment)} 字节；"
            f"完整导出件 {len(html_bytes)} 字节 → out/weekly-report-export.html）"
        )

        # 判定清单 CSV：取阶段 2 那次真 scan 的产物（同一批语料、同一套代码）。
        verdicts = PROJECT_ROOT / "out" / "verdicts.csv"
        if not verdicts.is_file():
            print(f"  判定清单不在：{verdicts}", file=sys.stderr)
            raise SystemExit(1)
        (OUT_DIR / "export-03-verdicts.csv").write_bytes(verdicts.read_bytes())
        print(f"  · export-03-verdicts.csv（{verdicts.stat().st_size} 字节）")
    finally:
        if server.poll() is None:
            server.terminate()
            try:
                server.wait(timeout=8)
            except subprocess.TimeoutExpired:
                server.kill()
        server_log.close()


# --------------------------------------------------------------------------
# 阶段 4：写回失败待重投告警（真 HTTP 协议替身）
# --------------------------------------------------------------------------


def stage_pending() -> None:
    """对端持续 503 → 真退避重试用尽 → 顶栏告警区亮起来。

    这一面证明的是**失败路径真的能被看见**：写回没成功时，院感科在屏幕上
    就看到红色告警条 + 稳定错误码 + 建议动作，而不是「点了没反应」。
    """

    print("[3/7] 写回失败待重投告警 …")
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print(
            "缺少 playwright：pip install playwright && python -m playwright install chromium",
            file=sys.stderr,
        )
        raise SystemExit(2)

    import threading

    import uvicorn

    sys.path.insert(0, str(PROJECT_ROOT / "tests" / "fixtures"))
    sys.path.insert(0, str(SCRIPTS_DIR))
    sys.path.insert(0, str(SRC))

    from capture_chain_band import _free_port
    from infection_scan.normalize import case_record_from_facts
    from infection_scan.outbound.client import ReportClient
    from infection_scan.outbound.retry import RetryPolicy
    from infection_scan.server import InfectionScanService, create_app
    from infection_scan.store import open_store
    from report_samples import sample_case
    from stub_report_server import StubReportServer

    facts = [
        json.loads(line)
        for line in FACTS.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    clean = [item for item in facts if not item.get("noise_types")][:3]

    # 对端：一个**真的 HTTP 服务**，对每次上报都返 503。
    stub = StubReportServer(fail_status=503)
    stub.start()
    try:
        # 凭据用替身自己的 token —— 401 会在**重试之前**就失败一次，
        # 那一幕拍的是「退避重试用尽」，不是「token 没配对」。
        client = ReportClient(base_url=stub.base_url, token=stub.token)

        def _reporter(candidate: object) -> str:
            """真出站客户端 + 真 HTTP：503 → ReportClientError(retryable)。"""

            period = str(getattr(candidate, "period", "") or "2026-02")
            return client.submit(candidate, sample_case(monitor_month=period))

        workdir = pathlib.Path(tempfile.mkdtemp(prefix="infection-pending-alert-"))
        store = open_store(workdir / "demo.sqlite3")
        service = InfectionScanService(
            store,
            reporter=_reporter,
            inbox_dir="inbox",
            # 退避参数调小：截图等的是**告警出现**，不是等完真实的生产退避时长。
            retry_policy=RetryPolicy(
                max_attempts=2,
                base_delay_s=0.05,
                exponential_base=2.0,
                jitter=False,
                max_delay_s=1.0,
            ),
        )

        failed = 0
        for item in clean:
            record = case_record_from_facts(item["input"])
            service.run_chain_for(record, period="2026-02")
            try:
                service.apply_action(record.case_key, "confirm", operator="院感监测员-演示")
                service.submit_report(record.case_key, operator="院感监测员-演示")
            except Exception as exc:  # noqa: BLE001 - 写回失败正是这一幕要拍的
                failed += 1
                print(f"  写回失败（预期，对端 503）：{type(exc).__name__}: {exc}")
        print(f"  写回失败 {failed} 条；协议替身收到 {len(stub.request_bodies())} 次 POST")

        app = create_app(service=service)
        port = _free_port()
        config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()

        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=1):
                    break
            except OSError:
                time.sleep(0.05)
        else:  # pragma: no cover - 起不来是环境问题
            raise RuntimeError("常驻服务没起来")

        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page(
                    viewport={"width": 1440, "height": 900},
                    device_scale_factor=2,
                )
                page.goto(f"http://127.0.0.1:{port}/", wait_until="load")
                page.wait_for_function(
                    "() => document.getElementById('pending-count')"
                    " && document.getElementById('pending-count').textContent.trim() !== '写回失败待重投 0 条'",
                    timeout=20000,
                )
                page.wait_for_timeout(500)
                page.screenshot(path=str(OUT_DIR / "pending-alert-live.png"))
                chip_text = page.inner_text("#pending-count")
                print(f"  · pending-alert-live.png（顶栏 chip：{chip_text}）")

                page.click("#pending-chip")
                page.wait_for_selector("#alert-region:not([hidden])", timeout=8000)
                page.wait_for_timeout(400)
                page.screenshot(path=str(OUT_DIR / "pending-alert-expanded.png"))
                messages = page.eval_on_selector_all(
                    "#alert-list .alert-item__message", "els => els.map(e => e.textContent.trim())"
                )
                print(f"  · pending-alert-expanded.png（告警 {len(messages)} 条）")
                for message in messages[:3]:
                    print(f"    {message}")
                browser.close()
        finally:
            server.should_exit = True
            thread.join(timeout=10)
    finally:
        stub.stop()

    missing = [name for name in PENDING_ALERT_FILES if not (OUT_DIR / name).is_file()]
    if missing:
        print(f"  !! 告警截图没落：{missing}", file=sys.stderr)
        raise SystemExit(1)


# --------------------------------------------------------------------------
# 阶段 5：PII 复扫
# --------------------------------------------------------------------------


def stage_pii() -> None:
    """复扫截图背后的数据源与产出件：命中即失败。"""

    print("[6/7] 产出件 PII 复扫 …")
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS_DIR / "scan_pii.py"),
            "--targets",
            "docs/screenshots",
            "out",
            "reports",
            "data",
        ],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
    )
    output = (proc.stdout or "") + (proc.stderr or "")
    if proc.returncode != 0:
        print(output, file=sys.stderr)
        print("产出件里有可识别明细，截图中止", file=sys.stderr)
        raise SystemExit(1)
    tail = [line for line in output.splitlines() if line.strip()][-3:]
    for line in tail:
        print(f"  {line}")


# --------------------------------------------------------------------------
# 阶段 5：索引核对
# --------------------------------------------------------------------------


def stage_index() -> None:
    """每张截图、每份证据都要在 README 索引里有一行说明。"""

    print("[7/7] 证据索引核对 …")
    index = OUT_DIR / "README.md"
    if not index.is_file():
        print(f"  索引不存在：{index}", file=sys.stderr)
        raise SystemExit(1)
    text = index.read_text(encoding="utf-8")
    missing = []
    for path in sorted(OUT_DIR.iterdir()):
        if path.name == "README.md" or path.suffix not in {".png", ".txt", ".csv", ".html"}:
            continue
        if path.name not in text:
            missing.append(path.name)
    if missing:
        print(f"  !! 这些证据在索引里没有说明：{missing}", file=sys.stderr)
        raise SystemExit(1)
    total = sum(
        1
        for path in OUT_DIR.iterdir()
        if path.suffix in {".png", ".txt", ".csv", ".html"}
    )
    print(f"  ok：{total} 份证据都有说明")


# --------------------------------------------------------------------------
# 入口
# --------------------------------------------------------------------------

STAGES = ("gate", "ui", "pending", "terminal", "export", "pii", "index")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="采集收尾交付证据集（真实截图 + 真实终端 / 导出件）")
    parser.add_argument(
        "--stage",
        action="append",
        choices=STAGES,
        help="只跑某一阶段（可重复）；默认按固定顺序跑全部",
    )
    parser.add_argument("--skip-ui", action="store_true", help="跳过界面截图（快）")
    args = parser.parse_args(argv)

    stages = list(args.stage) if args.stage else list(STAGES)
    if args.skip_ui and "ui" in stages:
        stages.remove("ui")

    for name in stages:
        if name == "gate":
            stage_gate()
        elif name == "ui":
            stage_ui()
        elif name == "pending":
            stage_pending()
        elif name == "terminal":
            stage_terminal()
        elif name == "export":
            stage_export()
        elif name == "pii":
            stage_pii()
        elif name == "index":
            stage_index()
    print(f"证据已落：{OUT_DIR}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
