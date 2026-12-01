#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""采集「视觉骨架」阶段的真实渲染截图（任务 3 用）。

这是**开发期工具**，不是产品功能：它用本机 Chromium 把
``web/static/index.html`` 渲染成 PNG，落到 ``docs/screenshots/``，
用于界面自检与四档视口核对。

与收尾任务 16 的 ``scripts/capture_screenshots.py`` 的区别：
    * 本脚本渲染**静态骨架页**（占位行），不依赖服务、不依赖真实数据；
    * 任务 16 的脚本起真实服务、用真实语料灌数据，产出交付级截图，
      两者文件名不重叠（骨架为 ``skeleton-*``）。

用法：
    python scripts/capture_skeleton_screenshots.py            # 采集全部
    python scripts/capture_skeleton_screenshots.py --state empty

依赖：playwright（开发期依赖，见 requirements-dev.txt）
    python -m playwright install chromium
未安装 playwright 时脚本给出明确提示并以退出码 2 结束，不静默跳过。
"""

from __future__ import annotations

import argparse
import pathlib
import sys

PROJECT_ROOT = pathlib.Path(__file__).resolve().parent.parent
PAGE = PROJECT_ROOT / "web" / "static" / "index.html"
OUT_DIR = PROJECT_ROOT / "docs" / "screenshots"

# (文件名, 视口宽, 视口高, 页面状态)
SHOTS = [
    ("skeleton-01-main-1440.png", 1440, 900, "ready"),
    ("skeleton-02-empty-1440.png", 1440, 900, "empty"),
    ("skeleton-03-loading-1440.png", 1440, 900, "loading"),
    ("skeleton-04-error-1440.png", 1440, 900, "error"),
    ("skeleton-05-main-1024.png", 1024, 900, "ready"),
    ("skeleton-06-main-768.png", 768, 1024, "ready"),
    ("skeleton-07-main-390.png", 390, 844, "ready"),
]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="采集视觉骨架的真实渲染截图")
    parser.add_argument("--state", choices=["ready", "loading", "empty", "error"],
                        help="只采集某一状态")
    args = parser.parse_args(argv)

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print(
            "缺少 playwright：pip install playwright && python -m playwright install chromium",
            file=sys.stderr,
        )
        return 2

    if not PAGE.is_file():
        print(f"找不到静态页：{PAGE}", file=sys.stderr)
        return 2

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    shots = [s for s in SHOTS if args.state is None or s[3] == args.state]

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        for name, width, height, state in shots:
            page = browser.new_page(
                viewport={"width": width, "height": height},
                device_scale_factor=2,
            )
            url = PAGE.as_uri()
            if state != "ready":
                url = f"{url}?state={state}"
            page.goto(url)
            page.wait_for_timeout(400)
            # 四档视口都不得出现页面级横向滚动
            metrics = page.evaluate(
                "() => ({doc: document.documentElement.scrollWidth,"
                " win: window.innerWidth})"
            )
            if metrics["doc"] > metrics["win"]:
                print(f"{name} 出现横向溢出：{metrics}", file=sys.stderr)
            page.screenshot(path=str(OUT_DIR / name))
            page.close()
            print(f"已采集 {name}（{width}×{height}，状态 {state}）")
        browser.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
