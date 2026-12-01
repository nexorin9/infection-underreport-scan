"""断点续跑：中途失败后从最后一个成功步骤继续，结论序列与一次跑完逐条相等。

**这一层在钉什么**：判定链是常驻服务里的长任务——一份批里几十条病例，跑着跑着
进程被运维重启、被信号打断、被某条数据卡住。**从头重算**看着最省事，但代价是
已经算完的要素白算一遍，而且重算期间的结论会漂（口径表热更新时尤其明显）。

本文件钉三条：

1. **中途失败真的停得住**：进程退出类异常**不被**当成单步失败降级（链必须停）；
2. **续跑不重算**：已完成的要素直接复用检查点里的结论，只补没做完的那几步；
3. **续跑结论与一次跑完逐条相等**：五个要素的结论值、依据条款号、来源清单
   逐条比对，不是「差不多」。
"""

from __future__ import annotations

from pathlib import Path
from typing import Iterator

import pytest
from fixtures.chain_support import (
    AbortingChecker,
    ProcessAbort,
    make_record,
    make_registry,
    make_store,
)

from infection_scan.checkers.registry import ELEMENTS
from infection_scan.chain.persist import ChainStore
from infection_scan.chain.pipeline import IdempotentChainPipeline
from infection_scan.chain.runner import run_chain
from infection_scan.chain.steps import StepLedger


@pytest.fixture()
def store(tmp_path: Path) -> Iterator[ChainStore]:
    state = make_store(tmp_path)
    yield state
    state.close()


def _signature(result) -> list[tuple]:  # noqa: ANN001
    """结论序列的可比对签名（结论值 + 依据 + 来源 + 缺失要素）。"""

    return [
        (
            step.element,
            step.verdict.verdict,
            step.verdict.basis_ref,
            step.verdict.source_views,
            step.verdict.expected_missing_elements,
        )
        for step in result.steps
    ]


# ---------------------------------------------------------------------------
# 一、中途失败：链真的停得住
# ---------------------------------------------------------------------------


class Test中途失败:
    def test_进程退出类异常_不被当成单步降级(self, store: ChainStore) -> None:
        """``BaseException``（模拟进程退出）**不被**单步降级吞掉。"""

        pipeline = IdempotentChainPipeline(
            store=store,
            ledger=StepLedger(),
            registry=make_registry(replace={"手术": AbortingChecker()}),
        )

        with pytest.raises(ProcessAbort):
            pipeline.process(make_record())

    def test_失败后_已完成的步骤留有检查点(self, store: ChainStore) -> None:
        """崩在第 3 步 → 前两步的检查点在库里。"""

        pipeline = IdempotentChainPipeline(
            store=store,
            ledger=StepLedger(),
            registry=make_registry(replace={"手术": AbortingChecker()}),
        )
        record = make_record()

        with pytest.raises(ProcessAbort):
            pipeline.process(record)

        checkpoints = store.load_checkpoints(record.case_key, "v2")
        assert sorted(checkpoints) == ["培养", "诊断"]
        assert checkpoints["诊断"].verdict.verdict in {
            "complete",
            "missing",
            "conflict",
            "undetermined",
        }

    def test_失败后_幂等钥匙还回去可重投(self, store: ChainStore) -> None:
        """失败不吞钥匙：状态是 ``failed``，下一次投递能重新认领。"""

        pipeline = IdempotentChainPipeline(
            store=store,
            ledger=StepLedger(),
            registry=make_registry(replace={"手术": AbortingChecker()}),
        )
        record = make_record()

        with pytest.raises(ProcessAbort):
            pipeline.process(record)

        row = store.idempotency_row(_ingest_key(record))
        assert row is not None
        assert row["status"] == "failed"

    def test_失败后_不落候选不登记上报意向(self, store: ChainStore) -> None:
        """失败的一轮**不产生**候选与上报意向（不落半条结论）。"""

        pipeline = IdempotentChainPipeline(
            store=store,
            ledger=StepLedger(),
            registry=make_registry(replace={"手术": AbortingChecker()}),
        )

        with pytest.raises(ProcessAbort):
            pipeline.process(make_record())

        assert store.candidate_count() == 0
        assert store.report_intent_count() == 0


# ---------------------------------------------------------------------------
# 二、续跑：从最后一个成功步骤继续，不重算
# ---------------------------------------------------------------------------


class Test断点续跑:
    def test_续跑_未重算已完成步骤(self, store: ChainStore) -> None:
        """续跑时已完成的要素**不再判一遍**。"""

        record = make_record()

        # 第一轮：崩在第 3 步。
        crashing = IdempotentChainPipeline(
            store=store,
            ledger=StepLedger(),
            registry=make_registry(replace={"手术": AbortingChecker()}),
        )
        with pytest.raises(ProcessAbort):
            crashing.process(record)

        # 第二轮：同样的数据，检查器恢复正常。
        counter: dict[str, int] = {}
        resumed = IdempotentChainPipeline(
            store=store,
            ledger=StepLedger(),
            registry=make_registry(counter),
        )
        outcome = resumed.process(record)

        assert counter.get("诊断", 0) == 0
        assert counter.get("培养", 0) == 0
        assert counter.get("手术", 0) == 1
        assert counter.get("抗菌药物", 0) == 1
        assert counter.get("体温", 0) == 1
        assert outcome.steps_resumed == 2
        assert outcome.steps_executed == 3

    def test_续跑_结论序列与一次跑完逐条相等(self, store: ChainStore) -> None:
        """续跑出来的结论与一次跑完**逐条相等**（不是「差不多」）。"""

        record = make_record()

        crashing = IdempotentChainPipeline(
            store=store,
            ledger=StepLedger(),
            registry=make_registry(replace={"手术": AbortingChecker()}),
        )
        with pytest.raises(ProcessAbort):
            crashing.process(record)

        resumed = IdempotentChainPipeline(
            store=store, ledger=StepLedger(), registry=make_registry()
        )
        resumed_result = resumed.process(record).result

        # 干净跑一遍（独立状态库，互不干扰）。
        clean_store = make_store(Path(store.path).parent, name="clean.sqlite3")
        try:
            clean = IdempotentChainPipeline(
                store=clean_store, ledger=StepLedger(), registry=make_registry()
            )
            clean_result = clean.process(record).result
        finally:
            clean_store.close()

        assert _signature(resumed_result) == _signature(clean_result)
        assert len(resumed_result.steps) == 5

    def test_续跑_步骤账合计仍是一组(self, store: ChainStore) -> None:
        """第一轮记 2 步、续跑记 3 步 → 合计 5 步（一组，不重复）。"""

        ledger = StepLedger()
        record = make_record()

        crashing = IdempotentChainPipeline(
            store=store,
            ledger=ledger,
            registry=make_registry(replace={"手术": AbortingChecker()}),
        )
        with pytest.raises(ProcessAbort):
            crashing.process(record)

        resumed = IdempotentChainPipeline(
            store=store, ledger=ledger, registry=make_registry()
        )
        resumed.process(record)

        entries = ledger.steps_for(record.case_key)
        assert len(entries) == 5
        assert {entry.element for entry in entries} == set(ELEMENTS)
        assert {entry.revision for entry in entries} == {1}

    def test_续跑_候选与上报意向各一条(self, store: ChainStore) -> None:
        """崩过一次再续跑，候选仍然只有一条。"""

        record = make_record()

        crashing = IdempotentChainPipeline(
            store=store,
            ledger=StepLedger(),
            registry=make_registry(replace={"手术": AbortingChecker()}),
        )
        with pytest.raises(ProcessAbort):
            crashing.process(record)

        resumed = IdempotentChainPipeline(
            store=store, ledger=StepLedger(), registry=make_registry()
        )
        resumed.process(record)
        resumed.process(record)

        assert store.candidate_count() == 1
        assert store.report_intent_count() == 1

    def test_续跑_口径版本不同_不复用旧断点(self, store: ChainStore) -> None:
        """口径升版后是**另一次**执行：旧口径的断点不被复用。"""

        record = make_record()

        crashing = IdempotentChainPipeline(
            store=store,
            ledger=StepLedger(),
            registry=make_registry(replace={"手术": AbortingChecker()}),
            rule_version="v2",
        )
        with pytest.raises(ProcessAbort):
            crashing.process(record)

        counter: dict[str, int] = {}
        upgraded = IdempotentChainPipeline(
            store=store,
            ledger=StepLedger(),
            registry=make_registry(counter),
            rule_version="v3",
        )
        outcome = upgraded.process(record)

        assert outcome.steps_resumed == 0
        assert counter.get("诊断", 0) == 1


# ---------------------------------------------------------------------------
# 三、runner 的续跑原语
# ---------------------------------------------------------------------------


class TestRunner续跑原语:
    def test_传入resume_from_不重算对应要素(self) -> None:
        """``run_chain(resume_from=...)`` 直接跳过已完成的要素。"""

        record = make_record()
        counter: dict[str, int] = {}
        registry = make_registry(counter)

        first = run_chain(record, registry=registry)
        assert counter["诊断"] == 1

        resumed = run_chain(
            record,
            registry=make_registry(counter),
            resume_from={step.element: step for step in first.steps},
        )
        # 第二次一行都没重算。
        assert counter["诊断"] == 1
        assert len(resumed.steps) == 5

    def test_续跑_输出顺序与一次跑完一致(self) -> None:
        """复用的步骤**仍在原来的位置**（界面进度带不会错位）。"""

        record = make_record()
        first = run_chain(record, registry=make_registry())
        resumed = run_chain(
            record,
            registry=make_registry(),
            resume_from={step.element: step for step in first.steps},
        )

        assert [step.element for step in resumed.steps] == [
            step.element for step in first.steps
        ]
        assert _signature(resumed) == _signature(first)

    def test_续跑_只复用在resume_from里的要素(self) -> None:
        """只给一部分断点 → 只复用那部分，其余照常算。"""

        record = make_record()
        first = run_chain(record, registry=make_registry())
        partial = {step.element: step for step in first.steps if step.element == "诊断"}

        counter: dict[str, int] = {}
        resumed = run_chain(
            record, registry=make_registry(counter), resume_from=partial
        )

        assert counter.get("诊断", 0) == 0
        assert counter.get("培养", 0) == 1
        assert len(resumed.steps) == 5


def _ingest_key(record) -> str:
    """入站幂等键（测试里直接取，避免依赖流水线的私有属性）。"""

    from infection_scan.chain.singleflight import ingest_idempotency_key

    return ingest_idempotency_key(record)
