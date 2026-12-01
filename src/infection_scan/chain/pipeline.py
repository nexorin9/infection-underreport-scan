"""幂等判定链流水线：入站去重 + 单飞并发 + 断点续跑 + 步骤账落账。

**这一层是什么**：把「一份病原学回报进来」到「一条候选落库、一条上报意向登记」
这条主路径上的**并发与重复**问题一次性收住。上游三块能力各管一段：

* :mod:`chain.singleflight` —— **同时**来的同病例请求只跑一条链，后来的复用结论；
* :mod:`chain.persist` —— **重复**投递的标本只落一条候选、一条上报意向；
* :mod:`chain.runner` 的 ``resume_from`` —— 中途挂掉后**从断点接着跑**，不从头重算。

**流水线的顺序（为什么是这个顺序）**：

::

    投递一份标本
        │
        ├─ ① 入站幂等键 = 标本号|病原体|送检日期|病例主键
        │      ├─ 表里已有且已完成 → **直接复用**上次的结论（不跑链、不落候选、不登记上报意向）
        │      └─ 没有 → 认领钥匙（唯一索引挡住第二把）
        │
        ├─ ② 单飞键 = 病例主键|口径版本
        │      ├─ 同键已有在途 → **等**它跑完，复用它的结论
        │      └─ 没有 → 本次领跑
        │
        ├─ ③ 跑判定链（**带上断点**：已完成的要素直接复用，不重算）
        │      每判完一步 → 落检查点（进程挂掉也不丢进度）
        │
        ├─ ④ 落候选（一条幂等键一条候选）+ 登记上报意向（一条一条意向）
        │      → 步骤账落账（**只记本次真算的步骤**，续跑复用的不重复记）
        │
        └─ ⑤ 幂等键标完成（下次投递直接复用）

**上报意向 ≠ 已上报**：本产品的确认门要求「医师确认后才写回院感监测系统」。
所以第 ④ 步只登记**意向**（``status='pending'``），**不自动外发**。真正的
``POST`` 由任务 id 14 在确认之后发起。幂等纪律管的是「意向只登记一次」。

**失败怎么办**：链跑挂了就抛（**不吞**），并把幂等键标成 ``failed``——钥匙还
回去，下一次投递**从断点续跑**，不是从头重算。已完成的步骤不重算，结论序列
与一次跑完逐条相等。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Protocol

from ..checkers.registry import REGISTRY, CheckerRegistry
from ..checkers.summary import DEFAULT_SUMMARY_POLICY, SummaryPolicy
from ..checkers.verdict import RULE_VERSION
from .persist import ChainStore, chain_result_payload
from .runner import (
    DEFAULT_CHAIN_POLICY,
    ChainPolicy,
    ChainResult,
    ChainStep,
    run_chain,
)
from .singleflight import SingleFlight, ingest_idempotency_key, single_flight_key
from .steps import StepLedger, record_chain_result

__all__ = [
    "PIPELINE_ERROR_CODES",
    "CandidateSink",
    "IdempotentChainPipeline",
    "PipelineOutcome",
    "PipelineError",
    "ReportSink",
]


PIPELINE_ERROR_CODES: dict[str, str] = {
    "PIPELINE_RESULT_MISSING": "判定链没有产出结论，无法落候选",
    "PIPELINE_SINK_FAILED": "候选落库或上报意向登记失败",
}


class PipelineError(RuntimeError):
    """流水线级错误（带稳定错误码 ``code``）。"""

    def __init__(self, message: str, code: str) -> None:
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------
# 落点协议
# ---------------------------------------------------------------------------


class CandidateSink(Protocol):
    """候选落点：把一条判定结论变成「一条候选」。

    返回值是候选的引用（幂等键或候选号），供上报意向登记时关联。
    """

    def __call__(self, record: Any, result: ChainResult) -> str: ...


class ReportSink(Protocol):
    """上报意向登记落点。

    **只登记意向，不外发**：真正的写回在人工确认之后（任务 id 14）。
    """

    def __call__(self, candidate_ref: str, record: Any, result: ChainResult) -> str: ...


# ---------------------------------------------------------------------------
# 结果
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PipelineOutcome:
    """一次流水线处理的结果。

    * ``result`` —— 判定链结论（复用时是上次的原样结论）；
    * ``executed`` —— 本次**真的跑了**判定链（``False`` = 幂等命中或单飞复用）；
    * ``reused`` —— 本次结论来自既有结果（幂等命中 / 单飞等待）；
    * ``idempotency_key`` —— 本次用的入站幂等键；
    * ``steps_executed`` —— 本次真算的步骤数；
    * ``steps_resumed`` —— 从断点复用的步骤数；
    * ``candidate_ref`` / ``report_ref`` —— 候选与上报意向的引用（空串 = 没落）。
    """

    result: ChainResult
    executed: bool
    reused: bool
    idempotency_key: str
    idempotency_acquired: bool = False
    steps_executed: int = 0
    steps_resumed: int = 0
    candidate_ref: str = ""
    report_ref: str = ""
    notices: tuple[str, ...] = field(default_factory=tuple)

    @property
    def verdict(self) -> str:
        """候选级结论值（四值之一）。"""

        summary_verdict = getattr(self.result.summary, "verdict", None)
        return str(getattr(summary_verdict, "verdict", ""))


# ---------------------------------------------------------------------------
# 流水线
# ---------------------------------------------------------------------------


class IdempotentChainPipeline:
    """幂等判定链流水线。

    :param store: 本地状态存储（幂等键 / 检查点 / 候选 / 上报意向）。
    :param ledger: 步骤账（只增不改）；``None`` = 不落账。
    :param candidate_sink / report_sink: 候选与上报意向的落点；``None`` = 用
        默认的 SQLite 落点。
    :param single_flight: 单飞执行器；``None`` = 自建一个（同一流水线内共享）。
    """

    def __init__(
        self,
        *,
        store: ChainStore,
        ledger: StepLedger | None = None,
        policy: ChainPolicy = DEFAULT_CHAIN_POLICY,
        registry: CheckerRegistry = REGISTRY,
        rule_version: str = RULE_VERSION,
        summary_policy: SummaryPolicy = DEFAULT_SUMMARY_POLICY,
        candidate_sink: CandidateSink | None = None,
        report_sink: ReportSink | None = None,
        single_flight: SingleFlight | None = None,
        source_duration_ms: float = 0.0,
    ) -> None:
        self.store = store
        self.ledger = ledger
        self.policy = policy
        self.registry = registry
        self.rule_version = rule_version
        self.summary_policy = summary_policy
        self.single_flight = single_flight or SingleFlight()
        self.source_duration_ms = source_duration_ms
        self.candidate_sink = candidate_sink or self._default_candidate_sink
        self.report_sink = report_sink or self._default_report_sink
        #: 统计口径（自检与界面看「今天省了多少次重复判定」）
        self.stats: dict[str, int] = {
            "processed": 0,
            "executed": 0,
            "idempotent_hits": 0,
            "single_flight_reused": 0,
            "resumed_runs": 0,
        }

    # -- 主入口 -------------------------------------------------------------

    def process(self, record: Any) -> PipelineOutcome:
        """处理一份病原学回报，产出**至多一条**候选与**至多一条**上报意向。"""

        key = ingest_idempotency_key(record)
        flight_key = single_flight_key(record.case_key, self.rule_version)

        outcome, reused_by_flight = self.single_flight.do(
            flight_key, lambda: self._process_once(record, key)
        )
        if reused_by_flight:
            # 等来的：结论是领跑者的，**不重复落候选、不重复登记上报意向**。
            self.stats["single_flight_reused"] += 1
            return PipelineOutcome(
                result=outcome.result,
                executed=False,
                reused=True,
                idempotency_key=outcome.idempotency_key,
                idempotency_acquired=False,
                steps_executed=0,
                steps_resumed=outcome.steps_resumed,
                candidate_ref=outcome.candidate_ref,
                report_ref=outcome.report_ref,
                notices=outcome.notices,
            )
        return outcome

    # -- 内部 ---------------------------------------------------------------

    def _process_once(self, record: Any, key: str) -> PipelineOutcome:
        """单飞内部的一次处理（幂等 → 跑链 → 落候选 → 登记上报意向）。"""

        self.stats["processed"] += 1

        # ① 幂等命中：这份标本处理过了，直接复用上次的结论。
        existing = self.store.idempotency_row(key)
        if existing is not None and existing.get("status") == "completed":
            self.stats["idempotent_hits"] += 1
            payload = existing.get("result_payload") or ""
            if not payload:
                raise PipelineError(
                    f"幂等键 {key} 标成已完成但没有结论载荷，无法复用",
                    "PIPELINE_RESULT_MISSING",
                )
            from .persist import chain_result_from_payload

            result = chain_result_from_payload(json.loads(payload))
            return PipelineOutcome(
                result=result,
                executed=False,
                reused=True,
                idempotency_key=key,
                steps_executed=0,
                steps_resumed=len(result.steps),
                candidate_ref=key,
                report_ref=key,
            )

        # ② 认领幂等键（唯一索引保证并发下只有一把钥匙）。
        acquired, _row = self.store.claim_idempotency(
            key,
            scope="ingest_culture",
            case_key=str(record.case_key),
            rule_version=self.rule_version,
        )

        # ③ 读断点：上次跑到哪儿了。
        resumed = self.store.load_checkpoints(record.case_key, self.rule_version)
        if resumed:
            self.stats["resumed_runs"] += 1

        def _on_step(step: ChainStep) -> None:
            # 每判完一步就落检查点：进程挂掉也不丢进度。
            self.store.save_checkpoint(
                step, case_key=record.case_key, rule_version=self.rule_version
            )
            # 步骤账**只记本次真算的步骤**：续跑复用的步骤上一次已经记过，
            # 再记一遍会让「步骤账条数 = 步骤数」这条对账口径失效。
            if self.ledger is not None and step.element not in resumed:
                record_chain_result(
                    self.ledger,
                    _PartialResult(
                        case_key=record.case_key,
                        rule_version=self.rule_version,
                        steps=(step,),
                    ),
                )

        try:
            result = run_chain(
                record,
                policy=self.policy,
                registry=self.registry,
                rule_version=self.rule_version,
                on_step=_on_step,
                source_duration_ms=self.source_duration_ms,
                summary_policy=self.summary_policy,
                resume_from=resumed,
            )
        except BaseException as exc:
            # 钥匙还回去（可重投），但**不吞异常**：失败要让人看见。
            self.store.fail_idempotency(key, detail=f"{type(exc).__name__}: {exc}"[:200])
            raise

        executed_steps = [
            step for step in result.steps if step.element not in resumed
        ]
        resumed_steps = [step for step in result.steps if step.element in resumed]

        # ④ 落候选 + 登记上报意向（各一次；已存在则复用）。
        candidate_ref = self.candidate_sink(record, result)
        report_ref = self.report_sink(candidate_ref, record, result)

        self.store.complete_idempotency(
            key,
            result_payload=json.dumps(
                chain_result_payload(result), ensure_ascii=False
            ),
            detail=f"候选 {candidate_ref}",
        )
        self.stats["executed"] += 1

        return PipelineOutcome(
            result=result,
            executed=True,
            reused=False,
            idempotency_key=key,
            idempotency_acquired=acquired,
            steps_executed=len(executed_steps),
            steps_resumed=len(resumed_steps),
            candidate_ref=candidate_ref,
            report_ref=report_ref,
        )

    # -- 默认落点 -----------------------------------------------------------

    def _default_candidate_sink(self, record: Any, result: ChainResult) -> str:
        """默认候选落点：落 SQLite 候选表（一条幂等键一条候选）。"""

        key = ingest_idempotency_key(record)
        summary = result.summary
        verdict_value = str(getattr(getattr(summary, "verdict", None), "verdict", ""))
        basis_ref = str(getattr(getattr(summary, "verdict", None), "basis_ref", ""))
        self.store.save_candidate(
            idempotency_key=key,
            case_key=result.case_key,
            rule_version=result.rule_version,
            verdict=verdict_value,
            basis_ref=basis_ref,
            payload=json.dumps(chain_result_payload(result), ensure_ascii=False),
        )
        return key

    def _default_report_sink(
        self, candidate_ref: str, record: Any, result: ChainResult
    ) -> str:
        """默认上报意向落点：登记一条 ``pending`` 意向（**不外发**）。"""

        self.store.save_report_intent(
            idempotency_key=candidate_ref,
            case_key=result.case_key,
            rule_version=result.rule_version,
            detail=f"候选级结论 {getattr(result.summary, 'verdict', '')}",
        )
        return candidate_ref


@dataclass(frozen=True)
class _PartialResult:
    """只含部分步骤的判定链结果（给步骤账落账用）。"""

    case_key: str
    rule_version: str
    steps: tuple[ChainStep, ...]


# ---------------------------------------------------------------------------
# 便捷函数
# ---------------------------------------------------------------------------


def process_record(
    record: Any,
    *,
    store: ChainStore,
    ledger: StepLedger | None = None,
    **kwargs: Any,
) -> PipelineOutcome:
    """跑一条记录的完整流水线（便捷入口；内部自建流水线实例）。"""

    pipeline = IdempotentChainPipeline(store=store, ledger=ledger, **kwargs)
    return pipeline.process(record)
