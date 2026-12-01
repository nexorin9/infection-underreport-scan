"""回放只读：回放期间候选状态与上报记录条数不变，出站客户端调用计数为 0。

**这一层在验什么**：回放是「查看历史」，不是「重新上报」。院感科在候选列表里
点开一条历史候选看看当时怎么判的，**不该**因为这一下点击而：

* 步骤账多出一行（回放不是重跑）；
* 候选表多了一条 / 候选状态被改（回放不是确认）；
* 上报意图表多了一条（回放不是上报）；
* 发出任何一次出站 HTTP 请求（回放**不外发**）。

对照源产品 ``github_ref/smolagents/src/smolagents/memory.py:248``
``AgentMemory.replay()`` —— 源产品的回放也只打印、不改状态；本轮把它落成
**可断言**的纪律：回放前后步骤账逐字段相等、候选与上报意向条数不变、
出站调用计数为 0。
"""

from __future__ import annotations

import tempfile
import urllib.request
from pathlib import Path

import pytest

from infection_scan.chain.persist import ChainStore
from infection_scan.chain.pipeline import IdempotentChainPipeline
from infection_scan.chain.replay import ChainReplayer
from infection_scan.chain.steps import StepLedger

from fixtures.chain_support import make_record, make_registry, make_store

CASE_KEY = "04e0a31d4d408a55#1"


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


def _seed_pipeline(store: ChainStore, ledger: StepLedger) -> str:
    """跑一条完整流水线（落候选 + 登记上报意向 + 步骤账）。"""

    pipeline = IdempotentChainPipeline(
        store=store,
        ledger=ledger,
        registry=make_registry(),
    )
    outcome = pipeline.process(make_record())
    return outcome.candidate_ref


@pytest.fixture()
def outbound_counter(monkeypatch):
    """统计出站 HTTP 调用次数（回放期间必须为 0）。"""

    calls: list[str] = []

    def _fake_urlopen(request, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003
        url = getattr(request, "full_url", None) or str(request)
        calls.append(url)
        raise AssertionError(f"回放期间不该发出出站请求：{url}")

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)
    return calls


# ---------------------------------------------------------------------------
# 一、回放期间状态不变
# ---------------------------------------------------------------------------


def test_回放期间步骤账条数与内容逐字段不变():
    ledger = StepLedger()
    store = make_store(Path(tempfile.mkdtemp(prefix="replay-ro-")))
    try:
        _seed_pipeline(store, ledger)
        before = [entry.to_json() for entry in ledger.entries]

        replayer = ChainReplayer(ledger)
        replayer.replay(CASE_KEY)
        replayer.replay(CASE_KEY, rule_version="v2")
        replayer.history(CASE_KEY)

        after = [entry.to_json() for entry in ledger.entries]
        assert after == before
        assert len(ledger) == len(before)
    finally:
        store.close()


def test_回放期间候选条数与上报意向条数不变():
    ledger = StepLedger()
    store = make_store(Path(tempfile.mkdtemp(prefix="replay-ro-")))
    try:
        _seed_pipeline(store, ledger)
        candidates_before = store.candidate_count()
        intents_before = store.report_intent_count()
        assert candidates_before >= 1
        assert intents_before >= 1

        replayer = ChainReplayer(ledger)
        for _ in range(3):
            replayer.replay(CASE_KEY)

        assert store.candidate_count() == candidates_before
        assert store.report_intent_count() == intents_before
    finally:
        store.close()


def test_回放期间出站客户端调用计数为0(outbound_counter):
    ledger = StepLedger()
    store = make_store(Path(tempfile.mkdtemp(prefix="replay-ro-")))
    try:
        _seed_pipeline(store, ledger)

        ChainReplayer(ledger).replay(CASE_KEY)

        assert outbound_counter == []
    finally:
        store.close()


def test_回放期间候选状态不被改写():
    """候选状态由确认门那一侧推进；回放看一眼不该动它。"""

    ledger = StepLedger()
    store = make_store(Path(tempfile.mkdtemp(prefix="replay-ro-")))
    try:
        candidate_ref = _seed_pipeline(store, ledger)
        before = store.report_intents()
        assert before

        ChainReplayer(ledger).replay(CASE_KEY)

        assert store.report_intents() == before
        assert store.idempotency_count() >= 1
        assert candidate_ref
    finally:
        store.close()


def test_回放不新建也不删除幂等键():
    ledger = StepLedger()
    store = make_store(Path(tempfile.mkdtemp(prefix="replay-ro-")))
    try:
        _seed_pipeline(store, ledger)
        before = store.idempotency_count()

        ChainReplayer(ledger).replay(CASE_KEY)

        assert store.idempotency_count() == before
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 二、回放是纯读：同样的回放调用不产生任何副作用
# ---------------------------------------------------------------------------


def test_连续两次回放的产出逐条相等且账不变():
    ledger = StepLedger()
    store = make_store(Path(tempfile.mkdtemp(prefix="replay-ro-")))
    try:
        _seed_pipeline(store, ledger)
        before = [entry.to_json() for entry in ledger.entries]

        replayer = ChainReplayer(ledger)
        first = replayer.replay(CASE_KEY)
        second = replayer.replay(CASE_KEY)

        assert first.comparable() == second.comparable()
        assert [entry.to_json() for entry in ledger.entries] == before
    finally:
        store.close()


def test_回放不触发候选登记路径():
    """回放器本身不持有候选落点——它没有能力落候选。"""

    ledger = StepLedger()
    store = make_store(Path(tempfile.mkdtemp(prefix="replay-ro-")))
    try:
        _seed_pipeline(store, ledger)
        before = store.candidate_count()

        replayer = ChainReplayer(ledger)
        assert not hasattr(replayer, "candidate_sink")
        assert not hasattr(replayer, "report_sink")

        replayer.replay(CASE_KEY)
        assert store.candidate_count() == before
    finally:
        store.close()


def test_回放产物不含可识别明细():
    """回放产物与步骤账同纪律：只有脱敏病例键，没有姓名 / 床号 / 身份证。"""

    ledger = StepLedger()
    store = make_store(Path(tempfile.mkdtemp(prefix="replay-ro-")))
    try:
        _seed_pipeline(store, ledger)

        trace = ChainReplayer(ledger).replay(CASE_KEY)
        blob = repr(trace.to_json())

        assert CASE_KEY in blob
        for forbidden in ("姓名", "床号", "身份证", "id_card", "bed_no", "patient_name"):
            assert forbidden not in blob
    finally:
        store.close()


def test_回放对账本只读_不调用写入接口():
    """结构性保证：回放走的是**快照副本**，账本上不会出现新行。"""

    ledger = StepLedger()
    store = make_store(Path(tempfile.mkdtemp(prefix="replay-ro-")))
    try:
        _seed_pipeline(store, ledger)
        seq_before = [entry.seq for entry in ledger.entries]

        ChainReplayer(ledger).replay(CASE_KEY)

        assert [entry.seq for entry in ledger.entries] == seq_before
        assert ledger._seq == max(seq_before)
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 三、CLI 回放子命令（端到端）
# ---------------------------------------------------------------------------


def test_cli回放子命令输出逐行回放(tmp_path):
    from infection_scan.cli import main

    ledger = StepLedger()
    store = make_store(tmp_path)
    try:
        _seed_pipeline(store, ledger)
        ledger_path = tmp_path / "steps.jsonl"
        ledger.append_jsonl(ledger_path)
    finally:
        store.close()

    exit_code = main(
        ["replay", "--case-key", CASE_KEY, "--ledger", str(ledger_path)]
    )

    assert exit_code == 0


def test_cli回放子命令_json输出含每步依据与耗时(tmp_path, capsys):
    import json

    from infection_scan.cli import main

    ledger = StepLedger()
    store = make_store(tmp_path)
    try:
        _seed_pipeline(store, ledger)
        ledger_path = tmp_path / "steps.jsonl"
        ledger.append_jsonl(ledger_path)
    finally:
        store.close()

    exit_code = main(
        ["replay", "--case-key", CASE_KEY, "--ledger", str(ledger_path), "--json"]
    )
    captured = capsys.readouterr()

    assert exit_code == 0
    payload = json.loads(captured.out)
    assert payload["case_key"] == CASE_KEY
    assert payload["readonly"] is True
    assert payload["written"] is False
    assert len(payload["steps"]) == 5
    for step in payload["steps"]:
        assert step["basis_ref"]
        assert step["source_views"]
        assert step["duration_ms"] >= 0
        assert step["rule_version"]


def test_cli回放子命令_账不存在时退出码为2(tmp_path, capsys):
    from infection_scan.cli import main

    exit_code = main(
        ["replay", "--case-key", CASE_KEY, "--ledger", str(tmp_path / "nope.jsonl")]
    )
    captured = capsys.readouterr()

    assert exit_code == 2
    assert "步骤账文件不存在" in captured.err


def test_cli回放子命令_病例不存在时退出码为2(tmp_path, capsys):
    from infection_scan.cli import main

    ledger = StepLedger()
    store = make_store(tmp_path)
    try:
        _seed_pipeline(store, ledger)
        ledger_path = tmp_path / "steps.jsonl"
        ledger.append_jsonl(ledger_path)
    finally:
        store.close()

    exit_code = main(
        ["replay", "--case-key", "0a1b2c3d4e5f6071#1", "--ledger", str(ledger_path)]
    )
    captured = capsys.readouterr()

    assert exit_code == 2
    assert "REPLAY_CASE_NOT_FOUND" in captured.err
