#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""采集「七态 × 四视口」的真实渲染截图（任务 47 用）。

这是**开发期工具**，不是产品功能。七态（默认 / 悬停 / 按下 / 焦点可见 /
禁用 / 加载 / 空与错）**逐个用真实触发**截出来 —— 不是拼图，也不是往 DOM 里
塞假内容：

============  ==========================================================
状态          真实触发方式
============  ==========================================================
默认          真语料 → 真判定链 → 真服务 → 真数据渲染完，什么都不碰
悬停          ``page.hover()`` 真按钮，等真的 ``:hover`` 生效
按下          ``page.mouse.down()`` 不松手，真的 ``:active`` 生效
焦点可见      真按 Tab 键走到目标控件，``:focus-visible`` 由浏览器判定
禁用          真实的 ``aria-disabled`` 控件（首页的「上一页」按钮）
加载          Playwright 拦一手 ``/api/candidates`` 并延迟响应，
              界面走真的 ``loading`` 分支（骨架屏）
空            筛一个台账里确实没有的状态，界面走真的空态分支
错            **真的把服务停掉**再取数，界面走真的「服务不可达」分支
============  ==========================================================

与 ``scripts/capture_main_screen.py`` 的区别：那支只截候选表格的整页画面，
本支覆盖**七态的每一个**（含悬停 / 按下 / 焦点 / 禁用这四个微观态），
并且逐档断言不塌。

用法::

    python scripts/capture_ui_states.py            # 采集全部
    python scripts/capture_ui_states.py --keep-db  # 保留演示状态库

依赖：playwright（开发期依赖，见 requirements-dev.txt）
    python -m playwright install chromium
未安装 playwright 时脚本给出明确提示并以退出码 2 结束，不静默跳过。
"""

from __future__ import annotations

import argparse
import os
import pathlib
import subprocess
import sys
import tempfile
import time

PROJECT_ROOT = pathlib.Path(__file__).resolve().parent.parent
SRC = PROJECT_ROOT / "src"
OUT_DIR = PROJECT_ROOT / "docs" / "screenshots"

# 复用采集主屏那支已经跑通的「真语料 → 真判定链 → 真确认门」造数逻辑，
# 不重写一遍（两份造数逻辑漂移，截图就不可比了）。
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

#: 四档视口（与 docs/DESIGN.md 的响应式四档一一对应）。
VIEWPORTS = {
    "1440": (1440, 900),
    "1024": (1024, 900),
    "768": (768, 1024),
    "390": (390, 844),
}

#: 整页场景：满数据 / 加载 / 空 × 视口。
#: **错态不在这一组** —— 那一幕要真的把服务停掉，排在最后单独做。
PAGE_SCENES = [
    ("states-01-default-1440.png", "default", "1440"),
    ("states-02-default-1024.png", "default", "1024"),
    ("states-03-default-768.png", "default", "768"),
    ("states-04-default-390.png", "default", "390"),
    ("states-05-loading-1440.png", "loading", "1440"),
    ("states-06-loading-390.png", "loading", "390"),
    ("states-07-empty-1440.png", "empty", "1440"),
    ("states-08-empty-768.png", "empty", "768"),
    ("states-09-empty-390.png", "empty", "390"),
]

#: 错态：真的停掉服务后的两档视口（同一页面前后截，服务一停就没第二页了）。
ERROR_SCENES = [
    ("states-10-error-1440.png", "1440"),
    ("states-11-error-390.png", "390"),
]

#: 微观场景：悬停 / 按下 / 焦点可见 / 禁用 —— 只截控件那一小块，
#: 目的是让「焦点环到底看不看得见」一眼可判。
MICRO_SCENES = [
    ("states-12-hover-1440.png", "hover", "1440"),
    ("states-13-active-1440.png", "active", "1440"),
    ("states-14-focus-1440.png", "focus", "1440"),
    ("states-15-focus-390.png", "focus", "390"),
    ("states-16-disabled-1440.png", "disabled", "1440"),
    ("states-17-disabled-390.png", "disabled", "390"),
]

#: 微观态的目标控件：真按钮、真禁用控件组。
HOVER_TARGET = "#btn-refresh"
#: 证据卡底部的四个动作按钮：未选中候选时**全部**是禁用态，
#: 且每个都带 title 说明为什么不能点。
DISABLED_TARGET = "#evidence-actions"

#: 加载态的慢响应注入（在页面里延迟 fetch，不在 Playwright 侧阻塞）。
#:
#: 为什么不在 Playwright 的 route 回调里 sleep：那个回调跑在调度线程上，
#: 一睡就把整个浏览器会话卡住 —— 截图等到的已经是「加载完」的画面，
#: 截不到骨架屏。注入到页面里才是真的「服务端慢」。
SLOW_FETCH_SCRIPT = """
(() => {
  const original = window.fetch;
  window.fetch = function (...args) {
    return new Promise((resolve, reject) => {
      setTimeout(() => {
        original.apply(window, args).then(resolve, reject);
      }, 2600);
    });
  };
})();
"""


def _start_server(db_path: pathlib.Path, workdir: pathlib.Path):
    """起真服务（真 uvicorn + 真 REST + 真 SSE）。"""

    from capture_main_screen import _free_port, _wait_ready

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
    if not _wait_ready(port):
        server.kill()
        raise RuntimeError(
            "服务没起来：" + (workdir / "server.log").read_text(
                encoding="utf-8", errors="replace"
            )[-1500:]
        )
    return server, port, server_log


def _metrics(page) -> dict:
    """取一份界面度量，用于逐档断言「不塌」。"""

    return page.evaluate(
        "() => ({"
        "  scrollWidth: document.documentElement.scrollWidth,"
        "  innerWidth: window.innerWidth,"
        "  viewState: document.body.getAttribute('data-view-state'),"
        "  rows: document.querySelectorAll('#candidate-body tr.table__row').length,"
        "  errorCode: (document.getElementById('error-code-value')||{}).textContent,"
        "  skeletonVisible: (function () {"
        "    var el = document.querySelector('.skeleton');"
        "    return !!(el && el.offsetParent !== null);"
        "  })(),"
        "  emptyVisible: (function () {"
        "    var el = document.querySelector('.state-block.is-empty');"
        "    return !!(el && el.offsetParent !== null);"
        "  })(),"
        "  errorVisible: (function () {"
        "    var el = document.querySelector('.state-block.is-error');"
        "    return !!(el && el.offsetParent !== null);"
        "  })(),"
        "  focusOutline: (function () {"
        "    var el = document.activeElement;"
        "    if (!el || el === document.body) { return ''; }"
        "    var s = getComputedStyle(el);"
        "    return (s.outlineStyle || '') + ' ' + (s.outlineWidth || '') + ' ' + (s.outlineColor || '');"
        "  })()"
        "})"
    )


def _shot_element(page, selector: str, target: pathlib.Path, pad: int = 18) -> None:
    """截控件那一块（带一点边距，看得清焦点环 / 悬停底色）。"""

    locator = page.locator(selector).first
    locator.scroll_into_view_if_needed(timeout=8000)
    box = locator.bounding_box()
    if not box:
        raise RuntimeError(f"找不到控件 {selector}")
    viewport = page.viewport_size
    clip = {
        "x": max(0, box["x"] - pad),
        "y": max(0, box["y"] - pad),
        "width": min(box["width"] + pad * 2, viewport["width"]),
        "height": min(box["height"] + pad * 2, viewport["height"]),
    }
    clip["width"] = min(clip["width"], viewport["width"] - clip["x"])
    clip["height"] = min(clip["height"], viewport["height"] - clip["y"])
    page.screenshot(path=str(target), clip=clip)


def _bg_of(page, selector: str) -> str:
    """取控件当前的计算背景色（用来证明悬停态真的上了色）。"""

    return page.evaluate(
        "(sel) => { var el = document.querySelector(sel);"
        " return el ? getComputedStyle(el).backgroundColor : ''; }",
        selector,
    )


def _tab_to(page, selector: str, max_tabs: int = 40) -> bool:
    """真按 Tab 键走到目标控件。

    **不能用 ``element.focus()``** —— 脚本化聚焦不保证命中
    ``:focus-visible``（浏览器按「上一次交互是不是键盘」判定），
    那样截出来的图**没有焦点环**，等于伪造证据。
    """

    for _ in range(max_tabs):
        page.keyboard.press("Tab")
        current = page.evaluate(
            "(sel) => { var el = document.querySelector(sel);"
            " return !!(el && el === document.activeElement); }",
            selector,
        )
        if current:
            return True
    return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="采集七态 × 四视口的真实渲染截图")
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

    from capture_main_screen import FACTS, _seed_demo_db

    if not FACTS.is_file():
        print(f"找不到语料：{FACTS}", file=sys.stderr)
        return 2

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    workdir = pathlib.Path(tempfile.mkdtemp(prefix="infection-ui-states-"))
    db_path = workdir / "demo.sqlite3"

    stats = _seed_demo_db(db_path)
    print(f"演示台账：{stats}")

    server, port, server_log = _start_server(db_path, workdir)
    failures: list[str] = []
    recorded: list[str] = []

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch()

            # -----------------------------------------------------------
            # 一、整页场景
            # -----------------------------------------------------------
            for name, scene, vp in PAGE_SCENES:
                width, height = VIEWPORTS[vp]
                page = browser.new_page(
                    viewport={"width": width, "height": height}, device_scale_factor=2
                )
                if scene == "loading":
                    # **在页面里**把 fetch 变慢 —— 服务端真的还没回，
                    # 界面走真的 loading 分支（骨架屏）。
                    page.add_init_script(SLOW_FETCH_SCRIPT)
                page.goto(f"http://127.0.0.1:{port}/", wait_until="load")
                if scene == "loading":
                    page.wait_for_selector('body[data-view-state="loading"]', timeout=8000)
                    page.wait_for_timeout(400)
                else:
                    try:
                        page.wait_for_selector(
                            "#candidate-body tr.table__row", timeout=15000
                        )
                    except Exception:  # noqa: BLE001 - 空态没有数据行
                        pass
                    page.wait_for_timeout(500)

                if scene == "empty":
                    # 筛一个台账里确实没有的状态 → 走真实的空态分支
                    page.select_option("#f-status", "rejected")
                    page.wait_for_selector('body[data-view-state="empty"]', timeout=8000)
                    page.wait_for_timeout(400)

                target = OUT_DIR / name
                page.screenshot(path=str(target))
                recorded.append(name)

                m = _metrics(page)
                print(
                    f"{name}: 视口 {width}×{height} · 状态 {m['viewState']} · "
                    f"行数 {m['rows']} · 骨架屏 {m['skeletonVisible']} · "
                    f"空态 {m['emptyVisible']} · 错态 {m['errorVisible']} · "
                    f"错误码 {m['errorCode']} · scrollWidth {m['scrollWidth']} "
                    f"(innerWidth {m['innerWidth']})"
                )
                if m["scrollWidth"] > m["innerWidth"]:
                    failures.append(f"{name} 出现页面级横向滚动")
                    print(f"  !! {name} 出现页面级横向滚动", file=sys.stderr)
                page.close()

            # -----------------------------------------------------------
            # 二、微观场景（悬停 / 按下 / 焦点可见 / 禁用）
            # -----------------------------------------------------------
            for name, scene, vp in MICRO_SCENES:
                width, height = VIEWPORTS[vp]
                page = browser.new_page(
                    viewport={"width": width, "height": height}, device_scale_factor=2
                )
                page.goto(f"http://127.0.0.1:{port}/", wait_until="load")
                try:
                    page.wait_for_selector("#candidate-body tr.table__row", timeout=15000)
                except Exception:  # noqa: BLE001 - 服务已停（错态排最后），容忍
                    pass
                page.wait_for_timeout(500)

                target = OUT_DIR / name
                if scene == "hover":
                    before = _bg_of(page, HOVER_TARGET)
                    page.hover(HOVER_TARGET)
                    page.wait_for_timeout(350)
                    after = _bg_of(page, HOVER_TARGET)
                    if before == after:
                        failures.append(f"{name} 悬停底色没变（{before}）")
                        print(f"  !! {name} 悬停底色没变", file=sys.stderr)
                    _shot_element(page, HOVER_TARGET, target)
                elif scene == "active":
                    page.hover(HOVER_TARGET)
                    page.wait_for_timeout(150)
                    page.mouse.down()          # 不松手 → 真 :active
                    page.wait_for_timeout(250)
                    _shot_element(page, HOVER_TARGET, target)
                    page.mouse.up()
                elif scene == "focus":
                    if not _tab_to(page, HOVER_TARGET):
                        failures.append(f"{name} Tab 走不到 {HOVER_TARGET}")
                        print(f"  !! {name} Tab 走不到 {HOVER_TARGET}", file=sys.stderr)
                    page.wait_for_timeout(250)
                    _shot_element(page, HOVER_TARGET, target)
                elif scene == "disabled":
                    buttons = page.locator("#evidence-actions button")
                    count = buttons.count()
                    disabled_count = 0
                    for index in range(count):
                        if buttons.nth(index).get_attribute("aria-disabled") == "true":
                            disabled_count += 1
                    if disabled_count == 0:
                        failures.append(f"{name} 证据卡动作按钮没有禁用态")
                        print(f"  !! {name} 证据卡动作按钮没有禁用态", file=sys.stderr)
                    page.wait_for_timeout(250)
                    _shot_element(page, DISABLED_TARGET, target)
                recorded.append(name)

                m = _metrics(page)
                print(
                    f"{name}: 视口 {width}×{height} · {scene} · "
                    f"焦点环 {m['focusOutline'] or '（无）'}"
                )
                if scene == "focus" and "none" in (m["focusOutline"] or ""):
                    failures.append(f"{name} 焦点环不可见：{m['focusOutline']}")
                    print(f"  !! {name} 焦点环不可见", file=sys.stderr)
                page.close()

            # -----------------------------------------------------------
            # 三、错态：**真的把服务停掉**（所以排在最后）
            #    两档视口用**同一个页面**前后截 —— 服务一停就没第二页可开了。
            # -----------------------------------------------------------
            width, height = VIEWPORTS[ERROR_SCENES[0][1]]
            page = browser.new_page(
                viewport={"width": width, "height": height}, device_scale_factor=2
            )
            page.goto(f"http://127.0.0.1:{port}/", wait_until="load")
            try:
                page.wait_for_selector("#candidate-body tr.table__row", timeout=15000)
            except Exception:  # noqa: BLE001 - 容忍取数慢
                pass
            page.wait_for_timeout(500)

            # 页面先加载好，停服务后调页面里的取数入口，走的是真实的
            # 「服务不可达」分支；停服务前就刷新页面会连页面本身都打不开
            # （ERR_CONNECTION_REFUSED），截不到界面自己的错态。
            server.terminate()
            try:
                server.wait(timeout=8)
            except subprocess.TimeoutExpired:
                server.kill()

            for name, vp in ERROR_SCENES:
                vw, vh = VIEWPORTS[vp]
                page.set_viewport_size({"width": vw, "height": vh})
                page.evaluate("() => window.infectionScan.loadCandidates()")
                page.wait_for_selector('body[data-view-state="error"]', timeout=15000)
                page.wait_for_timeout(400)

                target = OUT_DIR / name
                page.screenshot(path=str(target))
                recorded.append(name)

                m = _metrics(page)
                print(
                    f"{name}: 视口 {vw}×{vh} · 状态 {m['viewState']} · "
                    f"错态 {m['errorVisible']} · 错误码 {m['errorCode']} · "
                    f"scrollWidth {m['scrollWidth']} (innerWidth {m['innerWidth']})"
                )
                if m["viewState"] != "error":
                    failures.append(f"{name} 没进错态（当前 {m['viewState']}）")
                if not m["errorCode"] or m["errorCode"] == "—":
                    failures.append(f"{name} 错态没有真实错误码")
                if m["scrollWidth"] > m["innerWidth"]:
                    failures.append(f"{name} 出现页面级横向滚动")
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
    print(f"截图已落：{OUT_DIR}（{len(recorded)} 张）")
    if failures:
        print("未通过：", file=sys.stderr)
        for item in failures:
            print(f"  - {item}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
