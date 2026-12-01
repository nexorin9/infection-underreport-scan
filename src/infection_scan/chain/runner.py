"""有界多步判定链 runner：逐病例跑五要素检查器。

**这一层的来历**：源产品把「多步执行」做成一个有界循环
（``agents.py:540-611`` ``_run_stream()``）：

* ``while not returned_final_answer and self.step_number <= max_steps``（``:545``）
  —— 步数有上限，跑不完就停；
* 单步抛错时把异常收进该步的 ``error`` 字段后**继续下一轮**（``:594-599``），
  不中断整批；
* 每步结束 ``_finalize_step()`` 收尾、把步骤挂进 memory 并 yield 出去
  （``:600-604``）—— 每一步完成即可见。

本轮把这套「多步 agent 循环」改写成**判定链**：

* 「一步」不再是「模型思考 + 调工具」，而是**判一个要素**
  （诊断 → 培养 → 手术 → 抗菌药物 → 体温，顺序固定）；
* 「最终答案」不再是自由文本，而是**候选级结论**——五要素结论按优先级归并
  （见 ``checkers/summary.py``：冲突 > 缺失 > 不可判定 > 齐备）；
* 模型字段（``model_output`` / ``token_usage``）全部删除——本轮 ``ai_role: none``，
  没有模型可调。

**改写后的语义（与源产品的差异逐条写在这里）**

=========================  ==============================  ==============================
关注点                      源产品                          本轮判定链
=========================  ==============================  ==============================
步数上限                    ``max_steps``；超限走            ``ChainPolicy.max_steps``
                            ``_handle_max_steps_reached``    （默认 = 五要素数 + 2）；
                            产出带 ``AgentMaxStepsError``    超限**显式抛** ``ChainError``
                            的最终答案                       （code = ``CHAIN_MAX_STEPS_EXCEEDED``），
                                                          **不产出半条候选结论**
单步异常                    ``AgentError`` 收进该步          同一纪律：收进该步
                            ``error`` 后继续；               ``ChainStep.error``（异常类型 +
                            ``AgentGenerationError``         摘要截断 200 字符），该要素
                            则重抛中断整批                  降级 ``undetermined``，其余要素
                                                          照常完成，**整批不被中断**
单步耗时上限                无（源产品靠模型侧超时）         ``ChainPolicy.timeout_ms``：
                                                          超时 → 该步结论**作废**并降级
                                                          ``undetermined``，记
                                                          ``CHAIN_STEP_TIMEOUT``，
                                                          后续要素照常
逐步推送                    生成器逐条 yield（Gradio 逐条     ``on_step`` 回调：每步结束
                            画步骤）                         立即回调，供 SSE 逐步点亮
=========================  ==============================  ==============================

**为什么超时判定是「事后 + 放弃线程」两段**：要素检查器是**纯函数**（输入一条
病例记录，输出一条结论），函数体内没有可中断点；真正能中断的只有线程。本轮把
每步放进工作线程、用 ``future.result(timeout=…)`` 等待：超时后**放弃**该线程的
结果（它继续跑完，但链不再等它），该步立刻降级、链继续往下走。被放弃的线程在
进程退出前会被 ``concurrent.futures`` 的 atexit 钩子 join —— 检查器是纯函数、
不写外部状态，所以这是安全的。事后另核一次耗时，是防「线程调度让超时晚触发」
的第二道闸。

**操作数上限**：源产品对应的是 ``local_python_executor`` 的 ``MAX_OPERATIONS``
（限制表达式求值做了多少次操作）。本轮的对应物是「本次判定链允许读取多少条
病例事实」——诊断 / 手术 / 抗菌药物 / 体温 / 药敏各条目数之和。超限 → 显式报
``CHAIN_OPERAND_LIMIT_EXCEEDED``，**不静默截断**（截断会让结论看着完整，其实
缺了数据）。

**runner 的边界**：单次运行只处理**一个 case_key 的一个口径版本**。批处理由上层
循环驱动（常驻服务 / 批处理守护），本模块不内置批量循环——批量会把「单例失败
不拖垮整批」的责任搅混。
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable, Mapping, Sequence

from ..checkers.registry import ELEMENTS, REGISTRY, CheckerRegistry, ElementChecker
from ..checkers.summary import (
    DEFAULT_SUMMARY_POLICY,
    CandidateSummary,
    SummaryPolicy,
    summarize,
)
from ..checkers.verdict import RULE_VERSION, VERDICT_UNDETERMINED, Verdict, build_verdict

if TYPE_CHECKING:  # pragma: no cover - 仅供类型检查
    from ..normalize import CaseRecord

__all__ = [
    "CHAIN_ERROR_CODES",
    "DEFAULT_CHAIN_POLICY",
    "DEFAULT_MAX_OPERANDS",
    "DEFAULT_MAX_STEPS",
    "DEFAULT_TIMEOUT_MS",
    "ERROR_SUMMARY_MAX_CHARS",
    "ChainError",
    "ChainPolicy",
    "ChainResult",
    "ChainStep",
    "ChainStepError",
    "count_operands",
    "run_chain",
]


# ---------------------------------------------------------------------------
# 默认参数
# ---------------------------------------------------------------------------

#: 步数上限默认值 = 五要素数 + 2（留两步余量给后续扩展的要素）。
DEFAULT_MAX_STEPS = len(ELEMENTS) + 2

#: 单步耗时上限默认值（毫秒）。要素检查器是纯计算，2 秒足够；超时只可能来自
#: 口径规则里的病态表达式或数据异常。
DEFAULT_TIMEOUT_MS = 2000

#: 操作数上限默认值（本次判定链允许读取的病例事实条目数）。
DEFAULT_MAX_OPERANDS = 5000

#: 单步异常摘要的最大长度（超出截断）。源产品的 ``ActionStep.error`` 存的是
#: 异常对象，本轮存「异常类型 + 截断后的摘要」——足够定位，不无限长。
ERROR_SUMMARY_MAX_CHARS = 200


# ---------------------------------------------------------------------------
# 稳定错误码（界面与 ``doctor`` 自检按错误码归类，不解析文案）
# ---------------------------------------------------------------------------

CHAIN_ERROR_CODES: dict[str, str] = {
    "CHAIN_MAX_STEPS_EXCEEDED": "步数上限用尽，剩余要素未判定",
    "CHAIN_STEP_TIMEOUT": "单步判定耗时超过上限，该步结论作废并降级",
    "CHAIN_STEP_FAILED": "单步判定抛异常，该步结论降级并继续其余步骤",
    "CHAIN_OPERAND_LIMIT_EXCEEDED": "本次判定链读取的病例事实条目数超过上限",
    "CHAIN_ELEMENT_UNKNOWN": "要素未注册检查器",
    "CHAIN_ELEMENT_ORDER_INVALID": "要素顺序含重复项或非五要素",
    "CHAIN_RULE_VERSION_MISMATCH": "要素结论的口径版本与本链口径版本不一致",
    "CHAIN_CASE_KEY_MISMATCH": "要素结论的病例主键与本链病例主键不一致",
    "CHAIN_POLICY_INVALID": "判定链策略参数非法",
}


class ChainError(RuntimeError):
    """判定链级错误（**策略类**：不是某一步判错）。

    带稳定错误码 ``code``；``completed_steps`` 保留出错前已完成的步骤，
    ``pending_elements`` 列出还没判的要素——上层批处理据此把这一例挂起，
    不静默丢。
    """

    def __init__(
        self,
        message: str,
        code: str,
        *,
        completed_steps: Sequence["ChainStep"] = (),
        pending_elements: Sequence[str] = (),
    ) -> None:
        super().__init__(message)
        self.code = code
        self.completed_steps = tuple(completed_steps)
        self.pending_elements = tuple(pending_elements)


# ---------------------------------------------------------------------------
# 策略
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ChainPolicy:
    """判定链的策略参数。

    * ``max_steps`` —— 步数上限。默认 = 五要素数 + 2。**用尽即显式报错**，
      不产出只判了一半的候选结论。
    * ``timeout_ms`` —— **单步**耗时上限（毫秒）。超时 → 该步结论作废并降级
      ``undetermined``，记 ``CHAIN_STEP_TIMEOUT``，后续要素照常。
    * ``max_operands`` —— 操作数上限（本次允许读取的病例事实条目数）。
      超限 → 显式报 ``CHAIN_OPERAND_LIMIT_EXCEEDED``，不静默截断。
    * ``element_order`` —— 要素执行顺序，默认五要素固定序
      （诊断 → 培养 → 手术 → 抗菌药物 → 体温）。
    """

    max_steps: int = DEFAULT_MAX_STEPS
    timeout_ms: int = DEFAULT_TIMEOUT_MS
    max_operands: int = DEFAULT_MAX_OPERANDS
    element_order: tuple[str, ...] = ELEMENTS

    def __post_init__(self) -> None:
        if not isinstance(self.max_steps, int) or isinstance(self.max_steps, bool):
            raise ChainError(
                f"max_steps 必须是整数，当前为 {self.max_steps!r}",
                "CHAIN_POLICY_INVALID",
            )
        if self.max_steps < 1:
            raise ChainError(
                f"max_steps 必须 ≥ 1，当前为 {self.max_steps}",
                "CHAIN_POLICY_INVALID",
            )
        if not isinstance(self.timeout_ms, int) or isinstance(self.timeout_ms, bool):
            raise ChainError(
                f"timeout_ms 必须是整数（毫秒），当前为 {self.timeout_ms!r}",
                "CHAIN_POLICY_INVALID",
            )
        if self.timeout_ms <= 0:
            raise ChainError(
                f"timeout_ms 必须 > 0，当前为 {self.timeout_ms}",
                "CHAIN_POLICY_INVALID",
            )
        if not isinstance(self.max_operands, int) or isinstance(self.max_operands, bool):
            raise ChainError(
                f"max_operands 必须是整数，当前为 {self.max_operands!r}",
                "CHAIN_POLICY_INVALID",
            )
        if self.max_operands < 1:
            raise ChainError(
                f"max_operands 必须 ≥ 1，当前为 {self.max_operands}",
                "CHAIN_POLICY_INVALID",
            )
        order = tuple(self.element_order or ())
        if not order:
            raise ChainError("element_order 不能为空", "CHAIN_ELEMENT_ORDER_INVALID")
        if len(set(order)) != len(order):
            raise ChainError(
                f"element_order 含重复要素：{order}", "CHAIN_ELEMENT_ORDER_INVALID"
            )
        unknown = [element for element in order if element not in ELEMENTS]
        if unknown:
            raise ChainError(
                f"element_order 含非五要素的取值：{unknown}；五要素为 {list(ELEMENTS)}",
                "CHAIN_ELEMENT_ORDER_INVALID",
            )


#: 默认策略
DEFAULT_CHAIN_POLICY = ChainPolicy()


# ---------------------------------------------------------------------------
# 步骤与结果
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ChainStepError:
    """一步的失败信息（对应源产品 ``ActionStep.error``）。

    * ``error_code`` —— 稳定错误码（``CHAIN_STEP_TIMEOUT`` / ``CHAIN_STEP_FAILED`` /
      ``CHAIN_CASE_KEY_MISMATCH`` / ``CHAIN_RULE_VERSION_MISMATCH``）。
    * ``error_type`` —— 异常类型名。
    * ``message`` —— 异常摘要，**截断到 200 字符**。
    """

    error_code: str
    error_type: str
    message: str
    element: str
    step_number: int

    def as_row(self) -> dict[str, str]:
        return {
            "step_number": str(self.step_number),
            "element": self.element,
            "error_code": self.error_code,
            "error_type": self.error_type,
            "message": self.message,
        }


@dataclass(frozen=True)
class ChainStep:
    """判定链的一步。

    与源产品 ``ActionStep``（``memory.py:51-90``）同形但**裁掉模型字段**
    （``model_output`` / ``token_usage``）——本轮没有模型调用。

    * ``status`` —— ``completed``（正常）/ ``degraded``（异常或超时后降级）。
    * ``verdict`` —— 该要素结论；降级时为 ``undetermined`` 且三字段齐全。
    * ``error`` —— 降级原因（``status == "completed"`` 时为 ``None``）。
    """

    step_number: int
    element: str
    status: str
    verdict: Verdict
    error: ChainStepError | None
    duration_ms: float
    started_at: float

    @property
    def degraded(self) -> bool:
        return self.status == "degraded"

    def as_row(self) -> dict[str, str]:
        row = self.verdict.as_row()
        row["step_number"] = str(self.step_number)
        row["status"] = self.status
        row["step_duration_ms"] = f"{self.duration_ms:.3f}"
        row["error_code"] = self.error.error_code if self.error else ""
        row["error_type"] = self.error.error_type if self.error else ""
        row["error_message"] = self.error.message if self.error else ""
        return row


@dataclass(frozen=True)
class ChainResult:
    """一次判定链运行的完整结果。

    * ``steps`` —— 逐步结果，顺序 = 执行顺序（诊断 → 培养 → 手术 → 抗菌药物 → 体温）。
    * ``summary`` —— 候选级结论（五要素结论按优先级归并）。
    * ``status`` —— ``completed``（全部要素判完且无降级）/ ``degraded``
      （有要素降级）/ ``max_steps_exceeded``（步数用尽，**不会走到这里**——
      步数用尽是策略错误，直接抛 ``ChainError``）。
    * ``notices`` —— 非致命提示（如推送回调自身抛错），不影响判定结论。
    """

    case_key: str
    rule_version: str
    steps: tuple[ChainStep, ...]
    summary: CandidateSummary
    status: str
    total_duration_ms: float
    notices: tuple[str, ...] = ()

    @property
    def degraded_elements(self) -> tuple[str, ...]:
        return tuple(step.element for step in self.steps if step.degraded)

    @property
    def errors(self) -> tuple[ChainStepError, ...]:
        return tuple(step.error for step in self.steps if step.error is not None)

    def as_rows(self) -> list[dict[str, str]]:
        """逐步展开成可落盘的行（CSV / JSON 通用）。"""

        return [step.as_row() for step in self.steps]


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------


def _truncate(text: str, limit: int = ERROR_SUMMARY_MAX_CHARS) -> str:
    """把异常摘要截断到指定长度（超长时补一句「已截断」）。"""

    raw = "" if text is None else str(text)
    if len(raw) <= limit:
        return raw
    return raw[:limit] + f"…（已截断，原长 {len(raw)} 字符）"


def count_operands(record: CaseRecord) -> int:
    """本次判定链要读取的病例事实条目数（操作数口径）。

    诊断 / 手术 / 抗菌药物 / 体温 / 药敏各条目数之和。``None``（该来源未取到）
    不计——没取到的东西读不到，也就不构成操作数。
    """

    total = 0
    for field_name in (
        "diagnosis",
        "operation",
        "antibiotic_order",
        "temperature",
        "susceptibility",
    ):
        value = getattr(record, field_name, None)
        if value:
            total += len(value)
    return total


def _degraded_verdict(
    checker: ElementChecker,
    record: CaseRecord,
    *,
    detail: str,
    duration_ms: float,
    rule_version: str,
) -> Verdict:
    """构造降级后的要素结论（``undetermined``，三字段齐全）。

    降级而不是丢：候选结论仍要知道「这个要素没判成」，界面证据卡与「退回补录」
    动作要靠它告诉临床科室缺哪一条。
    """

    return build_verdict(
        case_key=record.case_key,
        element=checker.element,
        verdict=VERDICT_UNDETERMINED,
        basis_ref=f"{checker.basis_ref}@{rule_version}",
        source_views=checker.source_views,
        duration_ms=float(duration_ms),
        detail=detail,
        rule_id=f"{checker.name}-chain-degraded",
        rule_version=rule_version,
    )


# ---------------------------------------------------------------------------
# 单步执行
# ---------------------------------------------------------------------------


def _run_step(
    checker: ElementChecker,
    record: CaseRecord,
    *,
    step_number: int,
    policy: ChainPolicy,
    rule_version: str,
    executor: ThreadPoolExecutor,
) -> ChainStep:
    """跑一个要素，**绝不因为这一步出错而中断整条链**。

    三条降级路径（都记 ``ChainStep.error``）：

    1. 抛异常 → ``CHAIN_STEP_FAILED``；
    2. 超时 → ``CHAIN_STEP_TIMEOUT``；
    3. 结论的主键 / 口径版本对不上 → ``CHAIN_CASE_KEY_MISMATCH`` /
       ``CHAIN_RULE_VERSION_MISMATCH``（结论不可用，作废）。
    """

    started_at = time.time()
    started = time.perf_counter()

    def _elapsed_ms() -> float:
        return (time.perf_counter() - started) * 1000.0

    verdict: Verdict | None = None
    error: ChainStepError | None = None

    try:
        future = executor.submit(checker.run, record)
        try:
            verdict = future.result(timeout=policy.timeout_ms / 1000.0)
        except FutureTimeoutError:
            future.cancel()
            error = ChainStepError(
                error_code="CHAIN_STEP_TIMEOUT",
                error_type="TimeoutError",
                message=_truncate(
                    f"要素「{checker.element}」判定耗时超过上限 {policy.timeout_ms}ms，"
                    "该步结论作废并降级为不可判定"
                ),
                element=checker.element,
                step_number=step_number,
            )
    except Exception as exc:  # noqa: BLE001 - 单步异常一律降级，不中断整批
        error = ChainStepError(
            error_code="CHAIN_STEP_FAILED",
            error_type=type(exc).__name__,
            message=_truncate(str(exc)),
            element=checker.element,
            step_number=step_number,
        )

    duration_ms = _elapsed_ms()

    if verdict is not None and error is None:
        # 第二道闸：线程调度可能让超时晚触发，事后按实测耗时再核一次。
        if duration_ms > policy.timeout_ms:
            error = ChainStepError(
                error_code="CHAIN_STEP_TIMEOUT",
                error_type="TimeoutError",
                message=_truncate(
                    f"要素「{checker.element}」判定耗时 {duration_ms:.1f}ms 超过上限 "
                    f"{policy.timeout_ms}ms，该步结论作废并降级为不可判定"
                ),
                element=checker.element,
                step_number=step_number,
            )
            verdict = None
        elif verdict.case_key != record.case_key:
            error = ChainStepError(
                error_code="CHAIN_CASE_KEY_MISMATCH",
                error_type="CaseKeyMismatch",
                message=_truncate(
                    f"要素「{checker.element}」结论的病例主键与本链不一致，结论不可用"
                ),
                element=checker.element,
                step_number=step_number,
            )
            verdict = None
        elif verdict.rule_version != rule_version:
            error = ChainStepError(
                error_code="CHAIN_RULE_VERSION_MISMATCH",
                error_type="RuleVersionMismatch",
                message=_truncate(
                    f"要素「{checker.element}」结论的口径版本 {verdict.rule_version} "
                    f"与本链口径版本 {rule_version} 不一致，结论不可用"
                ),
                element=checker.element,
                step_number=step_number,
            )
            verdict = None

    if verdict is None:
        assert error is not None  # noqa: S101 - 走到这里必定已有错误
        verdict = _degraded_verdict(
            checker,
            record,
            detail=(
                f"判定步骤执行失败（{error.error_type}）：{error.message}；"
                "该要素降级为不可判定，其余要素照常判定"
            ),
            duration_ms=duration_ms,
            rule_version=rule_version,
        )
        status = "degraded"
    else:
        status = "completed"

    return ChainStep(
        step_number=step_number,
        element=checker.element,
        status=status,
        verdict=verdict,
        error=error,
        duration_ms=duration_ms,
        started_at=started_at,
    )


# ---------------------------------------------------------------------------
# 判定链
# ---------------------------------------------------------------------------


def run_chain(
    record: CaseRecord,
    *,
    policy: ChainPolicy = DEFAULT_CHAIN_POLICY,
    registry: CheckerRegistry = REGISTRY,
    rule_version: str = RULE_VERSION,
    on_step: Callable[[ChainStep], None] | None = None,
    source_duration_ms: float = 0.0,
    summary_policy: SummaryPolicy = DEFAULT_SUMMARY_POLICY,
    resume_from: Mapping[str, ChainStep] | None = None,
) -> ChainResult:
    """对一个病例记录跑一条判定链，返回候选级结论。

    **runner 的边界**：单次运行只处理**一个 case_key 的一个口径版本**。批处理由
    上层循环驱动。

    流程：

    1. 解析要素顺序里的检查器（未注册 → 显式报 ``CHAIN_ELEMENT_UNKNOWN``）；
    2. 核操作数上限（超限 → 显式报 ``CHAIN_OPERAND_LIMIT_EXCEEDED``）；
    3. 按固定顺序逐步执行，每步结束立即回调 ``on_step``（供 SSE 逐步点亮）；
       **步数用尽 → 显式抛 ``ChainError``（``CHAIN_MAX_STEPS_EXCEEDED``）**，
       不产出只判了一半的候选结论；
    4. 单步异常 / 超时 → 该步降级 ``undetermined``，其余要素照常（整批不被中断）；
    5. 五要素结论按优先级归并成候选级结论（``checkers/summary.py``）。

    **断点续跑（``resume_from``）**：传入 ``{要素名: 已完成的 ChainStep}`` 时，
    这些要素**不重算**，直接复用既有结论，其余要素照常跑。输出的 ``steps``
    里，复用的步骤**仍在原来的位置**——因此续跑出来的**结论序列与一次跑完
    逐条相等**（这是任务 id 33 的验收口径）。

    复用的步骤**照样回调** ``on_step``：界面（任务 id 44）要看到完整的五格
    进度带，而不是「续跑后只剩三格亮着」。
    """

    order = tuple(policy.element_order)

    checkers: list[ElementChecker] = []
    for element in order:
        try:
            checkers.append(registry.get(element))
        except KeyError as exc:
            raise ChainError(
                f"要素 {element!r} 未注册检查器；已注册：{list(registry.elements())}",
                "CHAIN_ELEMENT_UNKNOWN",
            ) from exc

    operands = count_operands(record)
    if operands > policy.max_operands:
        raise ChainError(
            f"本次判定链需读取的病例事实条目数为 {operands}，超过上限 "
            f"{policy.max_operands}；不静默截断（截断会让结论看着完整其实缺数据）",
            "CHAIN_OPERAND_LIMIT_EXCEEDED",
        )

    resumed_steps = dict(resume_from or {})
    steps: list[ChainStep] = []
    notices: list[str] = []
    executor = ThreadPoolExecutor(
        max_workers=max(1, len(order)), thread_name_prefix="infection-chain"
    )
    try:
        for index, checker in enumerate(checkers, start=1):
            if index > policy.max_steps:
                raise ChainError(
                    f"步数上限 {policy.max_steps} 用尽，剩余要素未判定："
                    f"{order[index - 1:]}；不产出只判了一半的候选结论",
                    "CHAIN_MAX_STEPS_EXCEEDED",
                    completed_steps=tuple(steps),
                    pending_elements=order[index - 1 :],
                )
            cached = resumed_steps.get(checker.element)
            if cached is not None:
                # 断点续跑：这一步上次已经算过，直接复用，不重算。
                step = cached
            else:
                step = _run_step(
                    checker,
                    record,
                    step_number=index,
                    policy=policy,
                    rule_version=rule_version,
                    executor=executor,
                )
            steps.append(step)
            if on_step is not None:
                try:
                    on_step(step)
                except Exception as exc:  # noqa: BLE001 - 推送失败不影响判定
                    notices.append(
                        f"第 {index} 步（{step.element}）的推送回调抛错："
                        f"{_truncate(str(exc))}"
                    )
    finally:
        # wait=False：被放弃的超时线程不阻塞链，也不阻塞进程退出前的 join
        # （检查器是纯函数，不写外部状态）。
        executor.shutdown(wait=False)

    element_verdicts = [step.verdict for step in steps]
    summary = summarize(
        record,
        element_verdicts,
        source_duration_ms=source_duration_ms,
        policy=summary_policy,
    )

    status = "degraded" if any(step.degraded for step in steps) else "completed"
    return ChainResult(
        case_key=record.case_key,
        rule_version=rule_version,
        steps=tuple(steps),
        summary=summary,
        status=status,
        total_duration_ms=sum(step.duration_ms for step in steps),
        notices=tuple(notices),
    )
