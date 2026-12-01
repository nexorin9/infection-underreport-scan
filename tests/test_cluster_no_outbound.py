"""聚集信号**不外发**：出站客户端调用计数为 0。

**这一层在验什么**：聚集信号是**院内**的事 —— 院感科看到「呼吸内科一周 4 例
铜绿假单胞菌」之后，走**院内暴发处置流程**（上报院感科主任 → 流行病学调查 →
按院内流程处置）。这件事**不由本产品代劳**：产品把信号推给某个外部系统，
等于替院感科宣布「这里发生了暴发」，那是越权，也是误判。

所以本模块有一条硬纪律：**聚集信号只进界面与周报，出站调用计数必须为 0**。

这一层用两条互相独立的办法把它钉死：

1. **运行期计数** —— 把 ``urllib.request.urlopen`` 换成计数替身，跑完整检测
   流程（含渲染），断言调用次数为 **0**（真调了就会炸出来）；
2. **静态扫描** —— AST 扫 ``cluster.py`` 的 import 与调用名，断言它**没有**
   任何 HTTP / socket 能力，也不 import 出站写回模块（出站写回是人工确认门
   之后的事，聚集信号走不到那条路上）。
"""

from __future__ import annotations

import ast
import datetime as dt
import urllib.request
from pathlib import Path

import pytest

from infection_scan.diff.cluster import (
    CLUSTER_OUTBOUND_POLICY,
    ClusterObservation,
    detect_clusters,
    render_cluster_markdown,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CLUSTER_MODULE = PROJECT_ROOT / "src" / "infection_scan" / "diff" / "cluster.py"

#: 聚集信号**不得**具备的出站能力（import 层面）。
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
    "ftplib",
    "telnetlib",
}

#: 聚集信号**不得**调用的出站函数名（调用层面）。
FORBIDDEN_CALLS = {
    "urlopen",
    "urlretrieve",
    "Request",
    "post",
    "put",
    "patch",
    "delete",
    "send",
    "sendall",
    "sendto",
    "publish",
    "notify",
}


@pytest.fixture()
def outbound_counter(monkeypatch):
    """统计出站 HTTP 调用次数（聚集检测期间必须为 0）。"""

    calls: list[str] = []

    def _fake_urlopen(request, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003
        url = getattr(request, "full_url", None) or str(request)
        calls.append(url)
        raise AssertionError(f"聚集信号不该发出出站请求：{url}")

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)
    return calls


def _observations() -> list[ClusterObservation]:
    """一批足以触发聚集信号的观测（3 例同科室同病原体）。"""

    return [
        ClusterObservation(
            case_key=f"c{index}#1",
            period="2026-02",
            rule_version="v2",
            status="confirmed",
            dept_code="0301",
            dept_name="呼吸内科",
            pathogen_name="铜绿假单胞菌",
            observed_on=dt.date(2026, 2, index),
        )
        for index in (1, 2, 3)
    ]


# ---------------------------------------------------------------------------
# 一、运行期：出站调用计数为 0
# ---------------------------------------------------------------------------


def test_聚集检测期间出站客户端调用计数为0(outbound_counter):
    result = detect_clusters(_observations(), period="2026-02", rule_version="v2")

    assert result.signal_count == 1
    assert outbound_counter == []


def test_渲染聚集信号期间出站客户端调用计数为0(outbound_counter):
    result = detect_clusters(_observations(), period="2026-02", rule_version="v2")

    text = render_cluster_markdown(result)

    assert "聚集信号" in text
    assert outbound_counter == []


def test_无信号时同样不出站(outbound_counter):
    result = detect_clusters([], period="2026-02", rule_version="v2")

    assert result.signal_count == 0
    assert outbound_counter == []


def test_信号自带不外发声明():
    """每条信号都带着这句声明（界面 / 周报上直接显示）。"""

    result = detect_clusters(_observations(), period="2026-02", rule_version="v2")
    signal = result.signals[0]

    assert signal.outbound_policy == CLUSTER_OUTBOUND_POLICY
    assert "不外发" in signal.outbound_policy
    assert "暴发处置" in signal.outbound_policy


# ---------------------------------------------------------------------------
# 二、静态扫描：模块没有出站能力
# ---------------------------------------------------------------------------


def test_聚集模块不import任何出站能力():
    """AST 扫 import：没有 urllib / httpx / requests / socket 这一类。"""

    tree = ast.parse(CLUSTER_MODULE.read_text(encoding="utf-8"))

    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imported.add(node.module)
            for alias in node.names:
                imported.add(f"{node.module}.{alias.name}" if node.module else alias.name)

    offending = {
        name
        for name in imported
        if name.split(".")[0] in {item.split(".")[0] for item in FORBIDDEN_MODULES}
        or name in FORBIDDEN_MODULES
    }
    assert not offending, f"聚集模块不该 import 出站能力：{sorted(offending)}"


def test_聚集模块不调用任何出站函数():
    """AST 扫调用名：没有 urlopen / post / send / publish 之类。"""

    tree = ast.parse(CLUSTER_MODULE.read_text(encoding="utf-8"))

    called: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name):
                called.add(func.id)
            elif isinstance(func, ast.Attribute):
                called.add(func.attr)

    offending = called & FORBIDDEN_CALLS
    assert not offending, f"聚集模块不该调用出站函数：{sorted(offending)}"


def test_聚集模块不依赖出站写回模块():
    """出站写回（人工确认门之后）走 ``infection_scan.outbound``；聚集信号走不到。"""

    source = CLUSTER_MODULE.read_text(encoding="utf-8")

    assert "infection_scan.outbound" not in source
    assert "from ..outbound" not in source
    assert "from infection_scan.outbound" not in source


def test_聚集模块源码里没有硬编码地址或凭据():
    """信号不外发 ⇒ 模块里也不该出现任何端点地址或凭据。"""

    source = CLUSTER_MODULE.read_text(encoding="utf-8")

    for token in ("http://", "https://", "Bearer", "api_key", "token"):
        assert token not in source, f"聚集模块不该出现 {token!r}"
