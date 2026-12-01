"""判定链包：有界多步执行器（runner）、逐步结果与步骤账（steps）、
并发与幂等（singleflight / persist / pipeline）、回放与重投（replay）。

「判定链」= **逐病例跑五要素检查器**的这条主路径。源产品对应的是多步 agent
执行循环（``agents.py:540-611`` ``_run_stream()``）——步数有上限、单步异常不中断
整批、每步完成即可见。本轮把这套循环改写成院内判定链：一步 = 判一个要素，
最终答案 = 候选级结论。

「步骤账」（``chain/steps.py``）= 源产品 ``memory.py`` 的 ``ActionStep`` +
``AgentMemory``（可回看、可追责的一等留痕对象）改写成的**只增不改**台账。

「单飞 + 幂等 + 续跑」（``chain/singleflight.py`` / ``chain/persist.py`` /
``chain/pipeline.py``）= **新建**能力：源产品没有「同一份输入重复产出两条
候选」这个问题（模型调用本就不保证确定性），改写成院内判定链之后它才成为
真问题。

「回放与重投」（``chain/replay.py``）= 源产品 ``memory.py:242``
``get_full_steps()`` 与 ``:248`` ``replay()``（**只读**回看历史步骤）改写成的
院内单例回放：按病例键回看「当时怎么判的」，按口径版本重投一次（只增不改）。

见各模块的文档（含与源产品的逐条差异说明）。
"""

from __future__ import annotations

from .steps import (  # noqa: F401
    STEP_ERROR_CODES,
    STEP_LEDGER_COLUMNS,
    StepEntry,
    StepLedger,
    StepLedgerError,
    assert_desensitized_case_key,
    record_chain_result,
    scrub_secrets,
)
from .runner import (  # noqa: F401
    CHAIN_ERROR_CODES,
    DEFAULT_CHAIN_POLICY,
    DEFAULT_MAX_OPERANDS,
    DEFAULT_MAX_STEPS,
    DEFAULT_TIMEOUT_MS,
    ERROR_SUMMARY_MAX_CHARS,
    ChainError,
    ChainPolicy,
    ChainResult,
    ChainStep,
    ChainStepError,
    count_operands,
    run_chain,
)
from .singleflight import (  # noqa: F401
    INGEST_IDEMPOTENCY_SEPARATOR,
    SINGLEFLIGHT_ERROR_CODES,
    SingleFlight,
    SingleFlightError,
    SingleFlightTimeout,
    ingest_idempotency_key,
    single_flight_key,
)
from .persist import (  # noqa: F401
    CHAIN_STORE_ERROR_CODES,
    ChainStore,
    ChainStoreError,
    chain_result_from_payload,
    chain_result_payload,
    verdict_from_payload,
    verdict_payload,
)
from .pipeline import (  # noqa: F401
    PIPELINE_ERROR_CODES,
    IdempotentChainPipeline,
    PipelineError,
    PipelineOutcome,
    process_record,
)
from .replay import (  # noqa: F401
    REPLAY_ERROR_CODES,
    ChainReplayer,
    ReplayError,
    ReplayStep,
    ReplayTrace,
    replay_case,
    rerun_case,
)

__all__ = [
    "CHAIN_ERROR_CODES",
    "CHAIN_STORE_ERROR_CODES",
    "DEFAULT_CHAIN_POLICY",
    "DEFAULT_MAX_OPERANDS",
    "DEFAULT_MAX_STEPS",
    "DEFAULT_TIMEOUT_MS",
    "ERROR_SUMMARY_MAX_CHARS",
    "INGEST_IDEMPOTENCY_SEPARATOR",
    "PIPELINE_ERROR_CODES",
    "REPLAY_ERROR_CODES",
    "SINGLEFLIGHT_ERROR_CODES",
    "STEP_ERROR_CODES",
    "STEP_LEDGER_COLUMNS",
    "ChainError",
    "ChainPolicy",
    "ChainResult",
    "ChainStep",
    "ChainStepError",
    "ChainStore",
    "ChainStoreError",
    "ChainReplayer",
    "IdempotentChainPipeline",
    "PipelineError",
    "PipelineOutcome",
    "ReplayError",
    "ReplayStep",
    "ReplayTrace",
    "SingleFlight",
    "SingleFlightError",
    "SingleFlightTimeout",
    "StepEntry",
    "StepLedger",
    "StepLedgerError",
    "assert_desensitized_case_key",
    "chain_result_from_payload",
    "chain_result_payload",
    "count_operands",
    "ingest_idempotency_key",
    "process_record",
    "record_chain_result",
    "replay_case",
    "rerun_case",
    "run_chain",
    "scrub_secrets",
    "single_flight_key",
    "verdict_from_payload",
    "verdict_payload",
]
