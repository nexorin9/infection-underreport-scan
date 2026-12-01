"""入站幂等 + 单飞并发：重复投递 3 次 → 候选 1 条、上报意向 1 条、判定链只跑 1 次。

**这一层在钉什么**：院感科的拿料方式天然并发——检验科投 xlsx、集成平台同时推
REST/HL7、护士站手工补录再走一遍。同一份标本在这些路上**同时**出现是常态。
不管的话，候选表会多出第二行、上报意向会多出第二条、漏报率跟着翻倍。

本文件钉四条：

1. **入站幂等键**的构成（标本号 + 病原体 + 送检日期 + 病例主键）与去重效果；
2. **重复投递 3 次** → 候选表 1 条、上报意图表 1 条、步骤账按口径版本 1 组；
3. **并发同病例发起** → 判定链**实际执行 1 次**，其余等待复用；
4. **幂等键表**的唯一索引与「写入冲突按已存在即复用处理，不报冲突」。

**为什么源产品没有对照测试**：源产品（多步 agent 循环）的 ``final_answer`` 是
给模型看的自然语言答案，**不存在**「同一份输入重复产出两条候选」这个问题
（模型调用本就不保证确定性）。改写成院内判定链之后它才成为真问题，因此本层
是**新建**能力，没有可对照的上游语义——只在本轮内部钉死。
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Iterator

import pytest
from fixtures.chain_support import make_record, make_registry, make_store

from infection_scan.checkers.registry import ELEMENTS
from infection_scan.checkers.verdict import RULE_VERSION
from infection_scan.chain.persist import ChainStore
from infection_scan.chain.pipeline import IdempotentChainPipeline
from infection_scan.chain.singleflight import (
    INGEST_IDEMPOTENCY_SEPARATOR,
    SingleFlight,
    SingleFlightError,
    ingest_idempotency_key,
    single_flight_key,
)
from infection_scan.chain.steps import StepLedger

#: 结论里不允许出现的可识别字段（脱敏纪律）
PII_MARKERS = ("姓名", "床号", "身份证")


@pytest.fixture()
def store(tmp_path: Path) -> Iterator[ChainStore]:
    state = make_store(tmp_path)
    yield state
    state.close()


# ---------------------------------------------------------------------------
# 一、入站幂等键的构成
# ---------------------------------------------------------------------------


class Test入站幂等键:
    def test_键由四段构成(self) -> None:
        """标本号 + 病原体 + 送检日期 + 病例主键，缺一不可。"""

        record = make_record()
        key = ingest_idempotency_key(record)

        parts = key.split(INGEST_IDEMPOTENCY_SEPARATOR)
        assert len(parts) == 4
        assert parts[0] == record.specimen_no
        assert parts[1] == record.pathogen_name
        assert parts[2] == record.culture_send_date.isoformat()
        assert parts[3] == record.case_key

    def test_同标本同病原体同日期同病例_键相同(self) -> None:
        """完全相同的一份回报 → 同一个键。"""

        assert ingest_idempotency_key(make_record()) == ingest_idempotency_key(
            make_record()
        )

    def test_同标本不同病原体_键不同(self) -> None:
        """一份标本检出多个病原体 → **各自成条**（键必须能分开）。"""

        base = ingest_idempotency_key(make_record())
        other = ingest_idempotency_key(
            make_record(pathogen_name="肺炎克雷伯菌")
        )
        assert base != other

    def test_同标本不同送检日期_键不同(self) -> None:
        """标本号复用（不同送检日期）→ 两次送检，不是一条。"""

        import datetime as dt

        base = ingest_idempotency_key(make_record())
        other = ingest_idempotency_key(
            make_record(culture_send_date=dt.date(2026, 3, 1))
        )
        assert base != other

    def test_不同病例同标本号_键不同(self) -> None:
        """不同病例撞上同一个标本号 → 不合并。"""

        base = ingest_idempotency_key(make_record())
        other = ingest_idempotency_key(make_record(case_key="04e0a31d4d408a55#2"))
        assert base != other

    def test_送检日期缺失_用占位符不静默并单(self) -> None:
        """缺送检日期 → 占位符进键；不与「有日期但同日」混作一条。"""

        key = ingest_idempotency_key(make_record(culture_send_date=None))
        assert "<NA>" in key
        assert key != ingest_idempotency_key(make_record())

    def test_标本号缺失_报错不静默拼坏键(self) -> None:
        """标本号为空 → 稳定错误码，不落候选。"""

        with pytest.raises(SingleFlightError) as excinfo:
            ingest_idempotency_key(make_record(specimen_no=""))
        assert excinfo.value.code == "INGEST_IDEMPOTENCY_KEY_INVALID"

    def test_某段含分隔符_报错不静默拼坏键(self) -> None:
        """病原体名里带分隔符 → 报错（否则键会被拆错段）。"""

        with pytest.raises(SingleFlightError) as excinfo:
            ingest_idempotency_key(make_record(pathogen_name="铜绿|假单胞菌"))
        assert excinfo.value.code == "INGEST_IDEMPOTENCY_KEY_INVALID"


# ---------------------------------------------------------------------------
# 二、重复投递 3 次 → 候选 1 条、上报意向 1 条
# ---------------------------------------------------------------------------


class Test重复投递:
    def test_重复投递三次_候选一条上报意向一条(self, store: ChainStore) -> None:
        """同一份标本投递 3 次 → 候选表 1 条、上报意图表 1 条。"""

        counter: dict[str, int] = {}
        pipeline = IdempotentChainPipeline(
            store=store,
            ledger=StepLedger(),
            registry=make_registry(counter),
        )
        record = make_record()

        outcomes = [pipeline.process(record) for _ in range(3)]

        assert store.candidate_count() == 1
        assert store.report_intent_count() == 1
        assert store.idempotency_count() == 1
        # 只有第一次真跑了判定链，后两次是复用。
        assert [outcome.executed for outcome in outcomes] == [True, False, False]
        assert [outcome.reused for outcome in outcomes] == [False, True, True]

    def test_重复投递三次_判定链只执行一次(self, store: ChainStore) -> None:
        """3 次投递 → 五要素各只判 1 次（不是 3 次）。"""

        counter: dict[str, int] = {}
        pipeline = IdempotentChainPipeline(
            store=store, ledger=StepLedger(), registry=make_registry(counter)
        )
        record = make_record()

        for _ in range(3):
            pipeline.process(record)

        assert counter == {
            "诊断": 1,
            "培养": 1,
            "手术": 1,
            "抗菌药物": 1,
            "体温": 1,
        }

    def test_重复投递三次_步骤账按口径版本一组(self, store: ChainStore) -> None:
        """步骤账里这一条病例在这个口径版本下**只有一组**（五步各一条）。"""

        ledger = StepLedger()
        pipeline = IdempotentChainPipeline(
            store=store, ledger=ledger, registry=make_registry()
        )
        record = make_record()

        for _ in range(3):
            pipeline.process(record)

        entries = ledger.steps_for(record.case_key)
        assert len(entries) == 5
        assert {entry.element for entry in entries} == set(ELEMENTS)
        # 同一口径版本下每个要素只记一条（revision 全为 1）。
        assert {entry.revision for entry in entries} == {1}
        assert {entry.rule_version for entry in entries} == {RULE_VERSION}

    def test_重复投递三次_结论逐条相等(self, store: ChainStore) -> None:
        """3 次投递拿到的**结论序列逐条相等**（复用不是「另判一遍」）。"""

        pipeline = IdempotentChainPipeline(
            store=store, ledger=StepLedger(), registry=make_registry()
        )
        record = make_record()

        results = [pipeline.process(record).result for _ in range(3)]

        def _signature(result):
            return [
                (
                    step.element,
                    step.verdict.verdict,
                    step.verdict.basis_ref,
                    step.verdict.source_views,
                )
                for step in result.steps
            ]

        assert _signature(results[0]) == _signature(results[1])
        assert _signature(results[1]) == _signature(results[2])

    def test_幂等命中_不再登记第二条上报意向(self, store: ChainStore) -> None:
        """上报意向是「待确认」的意向，不是自动外发——但也只登记一次。"""

        pipeline = IdempotentChainPipeline(
            store=store, ledger=StepLedger(), registry=make_registry()
        )
        record = make_record()

        pipeline.process(record)
        pipeline.process(record)

        intents = store.report_intents()
        assert len(intents) == 1
        # 意向 ≠ 已上报：状态是 pending，真正的外发在人工确认之后。
        assert intents[0]["status"] == "pending"
        assert intents[0]["receipt"] == ""

    def test_产出件无姓名床号身份证(self, store: ChainStore) -> None:
        """候选与上报意向的载荷里不含可识别字段。"""

        pipeline = IdempotentChainPipeline(
            store=store, ledger=StepLedger(), registry=make_registry()
        )
        pipeline.process(make_record())

        row = store.idempotency_row(ingest_idempotency_key(make_record()))
        assert row is not None
        payload = row["result_payload"]
        for marker in PII_MARKERS:
            assert marker not in payload


# ---------------------------------------------------------------------------
# 三、并发同病例发起 → 判定链实际执行 1 次
# ---------------------------------------------------------------------------


class Test并发单飞:
    def test_并发同病例_判定链只执行一次(self, store: ChainStore) -> None:
        """4 个线程同时投递同一份标本 → 判定链只跑 1 次，其余等待复用。"""

        counter: dict[str, int] = {}
        pipeline = IdempotentChainPipeline(
            store=store, ledger=StepLedger(), registry=make_registry(counter)
        )
        record = make_record()

        gate = threading.Barrier(4)
        outcomes: list = []
        errors: list[BaseException] = []

        def _worker() -> None:
            try:
                gate.wait(timeout=10)
                outcomes.append(pipeline.process(record))
            except BaseException as exc:  # noqa: BLE001 - 测试要看到失败
                errors.append(exc)

        threads = [threading.Thread(target=_worker) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

        assert not errors, f"并发处理报错：{errors}"
        assert len(outcomes) == 4
        # 五要素各只判 1 次：并发没有把判定链跑成 4 条。
        assert counter == {
            "诊断": 1,
            "培养": 1,
            "手术": 1,
            "抗菌药物": 1,
            "体温": 1,
        }
        assert store.candidate_count() == 1
        assert store.report_intent_count() == 1

    def test_并发同病例_结论一致(self, store: ChainStore) -> None:
        """并发拿到的结论与串行跑一次**逐条相等**。"""

        pipeline = IdempotentChainPipeline(
            store=store, ledger=StepLedger(), registry=make_registry()
        )
        record = make_record()

        gate = threading.Barrier(3)
        results: list = []

        def _worker() -> None:
            gate.wait(timeout=10)
            results.append(pipeline.process(record).result)

        threads = [threading.Thread(target=_worker) for _ in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

        assert len(results) == 3
        first = [
            (step.element, step.verdict.verdict, step.verdict.basis_ref)
            for step in results[0].steps
        ]
        for result in results[1:]:
            assert [
                (step.element, step.verdict.verdict, step.verdict.basis_ref)
                for step in result.steps
            ] == first

    def test_不同病例_互不阻塞各跑各的(self, store: ChainStore) -> None:
        """不同病例是两条链，不该被单飞合并。"""

        counter: dict[str, int] = {}
        pipeline = IdempotentChainPipeline(
            store=store, ledger=StepLedger(), registry=make_registry(counter)
        )

        pipeline.process(make_record(case_key="04e0a31d4d408a55#1"))
        pipeline.process(make_record(case_key="04e0a31d4d408a56#1"))

        assert counter["诊断"] == 2
        assert store.candidate_count() == 2


class Test幂等键存储:
    def test_四条唯一索引都在(self, store: ChainStore) -> None:
        """唯一索引是「不重复」的**保证**，不是碰巧——索引名钉死。"""

        with store._lock:  # noqa: SLF001 - 直接查 sqlite_master 核对索引
            rows = store._conn.execute(  # noqa: SLF001
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            ).fetchall()
        names = {row["name"] for row in rows}
        assert {
            "ux_ingest_idempotency_key",
            "ux_chain_checkpoint",
            "ux_chain_candidate",
            "ux_chain_report_intent",
        } <= names

    def test_重复认领_不报冲突只说没拿到(self, store: ChainStore) -> None:
        """「写入冲突按已存在即复用处理，不报冲突」。"""

        first, row = store.claim_idempotency(
            "k1", scope="ingest_culture", case_key="04e0a31d4d408a55#1",
            rule_version="v2",
        )
        assert first is True
        assert row is not None

        second, existing = store.claim_idempotency(
            "k1", scope="ingest_culture", case_key="04e0a31d4d408a55#1",
            rule_version="v2",
        )
        assert second is False
        assert existing is not None
        assert existing["idempotency_key"] == "k1"
        # 表里仍然只有一行。
        assert store.idempotency_count() == 1

    def test_失败态可重投(self, store: ChainStore) -> None:
        """失败不吞钥匙：``failed`` 的行能被重新认领。"""

        store.claim_idempotency(
            "k1", scope="ingest_culture", case_key="04e0a31d4d408a55#1",
            rule_version="v2",
        )
        store.fail_idempotency("k1", detail="模拟失败")

        acquired, _row = store.claim_idempotency(
            "k1", scope="ingest_culture", case_key="04e0a31d4d408a55#1",
            rule_version="v2",
        )
        assert acquired is True
        assert store.idempotency_count() == 1


class Test单飞原语:
    def test_同键并发只执行一次(self) -> None:
        """单飞原语本身：同键并发 → 领跑者跑一次，等待者复用。"""

        flight = SingleFlight()
        calls = {"n": 0}
        started = threading.Event()
        release = threading.Event()

        def _slow() -> str:
            calls["n"] += 1
            started.set()
            release.wait(timeout=10)
            return "结论"

        results: list = []

        def _worker() -> None:
            results.append(flight.do("k", _slow))

        leader = threading.Thread(target=_worker)
        leader.start()
        assert started.wait(timeout=10)

        waiter = threading.Thread(target=_worker)
        waiter.start()
        time.sleep(0.05)
        release.set()
        leader.join(timeout=10)
        waiter.join(timeout=10)

        assert calls["n"] == 1
        assert sorted(value for value, _ in results) == ["结论", "结论"]
        assert sorted(reused for _, reused in results) == [False, True]

    def test_领跑者失败_等待者收到同一异常(self) -> None:
        """领跑者抛错 → 等待者看到**同一个**异常（不吞、不换成成功）。"""

        flight = SingleFlight()
        started = threading.Event()
        release = threading.Event()
        errors: list[BaseException] = []

        def _boom() -> str:
            started.set()
            release.wait(timeout=10)
            raise RuntimeError("口径表达式求值失败")

        def _worker() -> None:
            try:
                flight.do("k", _boom)
            except BaseException as exc:  # noqa: BLE001 - 测试要看到失败
                errors.append(exc)

        leader = threading.Thread(target=_worker)
        leader.start()
        assert started.wait(timeout=10)
        waiter = threading.Thread(target=_worker)
        waiter.start()
        time.sleep(0.05)
        release.set()
        leader.join(timeout=10)
        waiter.join(timeout=10)

        assert len(errors) == 2
        assert all(isinstance(exc, RuntimeError) for exc in errors)
        assert {str(exc) for exc in errors} == {"口径表达式求值失败"}

    def test_空键_报错(self) -> None:
        """空键 → 稳定错误码（不静默当成同一个键合并）。"""

        with pytest.raises(SingleFlightError) as excinfo:
            SingleFlight().do("", lambda: None)
        assert excinfo.value.code == "SINGLEFLIGHT_KEY_INVALID"

    def test_单飞键含口径版本(self) -> None:
        """口径版本必须在单飞键里：升版后同病例是另一次执行。"""

        assert single_flight_key("04e0a31d4d408a55#1", "v2") == (
            "04e0a31d4d408a55#1|v2"
        )
        assert single_flight_key("04e0a31d4d408a55#1", "v2") != single_flight_key(
            "04e0a31d4d408a55#1", "v3"
        )
