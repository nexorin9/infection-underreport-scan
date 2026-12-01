"""判定链 runner 的行为钉死：有界、单步失败降级、超时、逐步推送。

**这一层在钉什么**：判定链是「一个病例 → 五要素结论 → 一条候选结论」这条主路径
的骨架。源产品（``agents.py:540-611`` ``_run_stream()``）对多步循环有三条硬纪律：

1. 步数有上限（``while ... self.step_number <= max_steps``）；
2. 单步异常收进该步的 ``error`` 后**继续下一轮**（``:594-599``）——不中断整批；
3. 每步结束即可见（``:600-604`` yield 出去）。

本文件逐条对照这三条钉死本轮实现，并额外钉住本轮**有意改写**的地方：超限不再
产出「带错误的最终答案」而是**显式报错**；超时语义本轮新增（源产品无此维度）。

对照测试**直接跑源产品的 ``_run_stream``**（只读参考代码，本轮产品代码不依赖
它）：用一个最小替身把源循环跑起来，验证「单步抛错后循环继续、错误记在该步上」
这条共享语义两边一致；差异项（源对实现级错误重抛、本轮一律降级）**单列**，
不混进「一致」里充数。
"""

from __future__ import annotations

import datetime as dt
import sys
import time
from pathlib import Path

import pytest

from infection_scan.checkers.antibiotic import AntibioticChecker
from infection_scan.checkers.culture import CultureChecker
from infection_scan.checkers.diagnosis import DiagnosisChecker
from infection_scan.checkers.operation import OperationChecker
from infection_scan.checkers.registry import ELEMENTS, CheckerRegistry, ElementChecker, InputField
from infection_scan.checkers.summary import aggregate_value
from infection_scan.checkers.temperature import TemperatureChecker
from infection_scan.checkers.verdict import (
    RULE_VERSION,
    VERDICT_COMPLETE,
    VERDICT_UNDETERMINED,
    Verdict,
    build_verdict,
)
from infection_scan.chain.runner import (
    CHAIN_ERROR_CODES,
    ChainError,
    ChainPolicy,
    ChainResult,
    count_operands,
    run_chain,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_SRC_DIR = PROJECT_ROOT.parent / "github_ref" / "smolagents" / "src"

#: 判定链的固定执行顺序（源产品里没有顺序概念，本轮写死并在文档与界面一致）
EXPECTED_ORDER = ("诊断", "培养", "手术", "抗菌药物", "体温")

#: 结论里不允许出现的可识别字段（脱敏纪律）
PII_MARKERS = ("姓名", "床号", "身份证")


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


def _record(**overrides):
    """一条最小病例记录（五要素上下文都取到，便于断言「其余四步照常完成」）。"""

    from infection_scan.normalize import CaseRecord

    base = {
        "case_key": "04e0a31d4d408a55#1",
        "inpatient_times": 1,
        "dept_code": "0301",
        "dept_name": "呼吸内科",
        "specimen_no": "<SPECIMEN_NO_0001>",
        "specimen_type": "痰液",
        "pathogen_name": "铜绿假单胞菌",
        "susceptibility": [{"drug": "头孢曲松", "result": "敏感"}],
        "culture_send_date": dt.date(2026, 2, 1),
        "culture_report_time": dt.datetime(2026, 2, 3, 9, 0),
        "diagnosis": [{"name": "肺部感染", "code": "J15.9", "time": "2026-01-31"}],
        "operation": [
            {
                "name": "剖腹探查术",
                "code": "54.25",
                "time": "2026-01-20",
                "incision_type": "清洁切口",
            }
        ],
        "antibiotic_order": [
            {"name": "环丙沙星", "start": "2026-01-30", "stop": "2026-02-04", "status": "已停"}
        ],
        "temperature": [{"time": "2026-02-01T06:00:00", "value": 36.8}],
    }
    base.update(overrides)
    return CaseRecord(**base)


class _ExplodingChecker(ElementChecker):
    """必失败检查器：抛异常，验证「单步异常不中断整批」。"""

    element = "手术"
    name = "exploding-operation"
    description = "必失败检查器（测试用）：抛异常验证单步降级"
    basis_ref = "WS/T 312—2023 附录 A.2.1"
    source_views = ("HIS_手术视图",)
    inputs = {
        "operation": InputField(
            name="operation", type="array", description="手术记录列表（测试用）"
        ),
    }

    def check(self, record, source_views=None) -> Verdict:  # noqa: ANN001
        raise RuntimeError("口径表达式求值失败：模拟单步异常 " + "长" * 500)


class _SlowChecker(ElementChecker):
    """必超时检查器：睡过 timeout_ms，验证超时降级。"""

    element = "体温"
    name = "slow-temperature"
    description = "必超时检查器（测试用）：验证单步超时降级"
    basis_ref = "WS/T 312—2023 附录 A.2.2"
    source_views = ("护理_体温视图",)
    inputs = {
        "temperature": InputField(
            name="temperature", type="array", description="体温记录列表（测试用）"
        ),
    }

    def check(self, record, source_views=None) -> Verdict:  # noqa: ANN001
        time.sleep(0.5)
        return build_verdict(
            case_key=record.case_key,
            element=self.element,
            verdict=VERDICT_COMPLETE,
            basis_ref=f"{self.basis_ref}@{RULE_VERSION}",
            source_views=self.source_views,
            duration_ms=0.0,
            detail="（不应走到这里：这一步应先被判超时）",
            rule_id=self.name,
            rule_version=RULE_VERSION,
        )


def _registry(*, replace: dict[str, ElementChecker] | None = None) -> CheckerRegistry:
    """一张只含五要素的注册表（可替换其中某个要素为测试用检查器）。"""

    registry = CheckerRegistry()
    checkers: dict[str, ElementChecker] = {
        "诊断": DiagnosisChecker(),
        "培养": CultureChecker(),
        "手术": OperationChecker(),
        "抗菌药物": AntibioticChecker(),
        "体温": TemperatureChecker(),
    }
    checkers.update(replace or {})
    for element in ELEMENTS:
        registry.register(checkers[element])
    return registry


# ---------------------------------------------------------------------------
# 路径一：正常路径 —— 五要素按固定顺序各走一步
# ---------------------------------------------------------------------------


class Test正常路径:
    def test_五要素按固定顺序各走一步(self) -> None:
        """执行顺序写死：诊断 → 培养 → 手术 → 抗菌药物 → 体温。"""

        result = run_chain(_record())

        assert isinstance(result, ChainResult)
        assert [step.element for step in result.steps] == list(EXPECTED_ORDER)
        assert [step.step_number for step in result.steps] == [1, 2, 3, 4, 5]
        assert all(step.status == "completed" for step in result.steps)
        assert result.status == "completed"
        assert result.degraded_elements == ()

    def test_每步结论三字段齐全(self) -> None:
        """依据条款号 / 来源视图 / 耗时三字段缺一不可（不允许半条结论）。"""

        result = run_chain(_record())

        for step in result.steps:
            assert step.verdict.basis_ref.strip(), step.element
            assert step.verdict.source_views, step.element
            assert step.verdict.duration_ms >= 0
            assert step.verdict.rule_version == RULE_VERSION
        assert result.summary.verdict.basis_ref.strip()
        assert result.summary.verdict.source_views
        assert result.summary.verdict.duration_ms >= 0

    def test_候选结论等于五要素结论按优先级归并(self) -> None:
        """链自己不做归并判断——归并口径只有一处（checkers/summary.py）。"""

        result = run_chain(_record())

        expected = aggregate_value([step.verdict for step in result.steps])
        assert result.summary.verdict.verdict == expected
        assert result.summary.verdict.element == "候选"

    def test_结论主键一致且无PII(self) -> None:
        """链只处理一个 case_key；产出件不含姓名 / 床号 / 身份证。"""

        result = run_chain(_record())

        assert result.case_key == "04e0a31d4d408a55#1"
        for step in result.steps:
            assert step.verdict.case_key == result.case_key
        blob = "|".join(
            "|".join(f"{k}={v}" for k, v in row.items()) for row in result.as_rows()
        )
        for marker in PII_MARKERS:
            assert marker not in blob, marker


# ---------------------------------------------------------------------------
# 路径二：单步异常 —— 降级、其余照常、整批不被中断
# ---------------------------------------------------------------------------


class Test单步异常降级:
    def test_必失败检查器只降级该步其余四步照常(self) -> None:
        """构造必失败检查器：其余四步完成、该步 error 非空且结论为不可判定。"""

        registry = _registry(replace={"手术": _ExplodingChecker()})
        result = run_chain(_record(), registry=registry)

        failed = [step for step in result.steps if step.element == "手术"]
        assert len(failed) == 1
        step = failed[0]
        assert step.status == "degraded"
        assert step.verdict.verdict == VERDICT_UNDETERMINED
        assert step.error is not None
        assert step.error.error_code == "CHAIN_STEP_FAILED"
        assert step.error.error_type == "RuntimeError"
        assert step.error.message.strip()

        others = [s for s in result.steps if s.element != "手术"]
        assert len(others) == 4
        assert all(s.status == "completed" for s in others), [
            (s.element, s.status) for s in others
        ]
        assert all(s.error is None for s in others)

    def test_异常摘要截断到200字符(self) -> None:
        """异常摘要超长时截断（源产品的 ActionStep.error 是异常对象，本轮存文本）。"""

        registry = _registry(replace={"手术": _ExplodingChecker()})
        result = run_chain(_record(), registry=registry)

        step = next(s for s in result.steps if s.element == "手术")
        assert step.error is not None
        assert "已截断" in step.error.message
        # 原始摘要 500+ 字，截断后不得原样保留
        assert len(step.error.message) < 600

    def test_整批不被中断仍产出候选结论(self) -> None:
        """单步异常不得让整条链抛错——院内流程要的是「挂起这一条」，不是崩掉。"""

        registry = _registry(replace={"手术": _ExplodingChecker()})
        result = run_chain(_record(), registry=registry)

        assert result.status == "degraded"
        assert result.degraded_elements == ("手术",)
        assert result.summary.verdict.verdict  # 候选结论照常产出
        assert result.summary.verdict.basis_ref.strip()
        assert result.errors and len(result.errors) == 1

    def test_降级结论仍带齐三字段(self) -> None:
        """降级不是「丢结论」——依据条款号 / 来源视图 / 耗时仍要有。"""

        registry = _registry(replace={"手术": _ExplodingChecker()})
        result = run_chain(_record(), registry=registry)

        step = next(s for s in result.steps if s.element == "手术")
        assert step.verdict.basis_ref.strip()
        assert step.verdict.source_views
        assert step.verdict.duration_ms >= 0
        assert "不可判定" in step.verdict.detail or "降级" in step.verdict.detail

    def test_单例失败不拖垮同批其他病例(self) -> None:
        """一条记录失败不影响下一条记录照常跑完。"""

        registry = _registry(replace={"手术": _ExplodingChecker()})
        first = run_chain(_record(), registry=registry)
        second = run_chain(
            _record(case_key="9ae5a776899a8ffa#2"), registry=registry
        )

        assert first.status == "degraded"
        assert second.status == "degraded"
        assert first.case_key != second.case_key
        for result in (first, second):
            assert len(result.steps) == 5


# ---------------------------------------------------------------------------
# 路径三：步数上限 —— 显式报错，不产出半条候选结论
# ---------------------------------------------------------------------------


class Test步数上限:
    def test_步数用尽显式报稳定错误码(self) -> None:
        """超出 max_steps → 报 CHAIN_MAX_STEPS_EXCEEDED。"""

        with pytest.raises(ChainError) as excinfo:
            run_chain(_record(), policy=ChainPolicy(max_steps=2))

        assert excinfo.value.code == "CHAIN_MAX_STEPS_EXCEEDED"
        assert excinfo.value.code in CHAIN_ERROR_CODES

    def test_步数用尽时已完成步骤与待判要素都保留(self) -> None:
        """出错时不能把已判的步骤丢掉——上层批处理要据此挂起这一例。"""

        with pytest.raises(ChainError) as excinfo:
            run_chain(_record(), policy=ChainPolicy(max_steps=2))

        error = excinfo.value
        assert len(error.completed_steps) == 2
        assert [step.element for step in error.completed_steps] == ["诊断", "培养"]
        assert error.pending_elements == ("手术", "抗菌药物", "体温")

    def test_默认步数上限为五要素数加二(self) -> None:
        """默认 max_steps = 五要素数 + 2（留两步余量）。"""

        assert ChainPolicy().max_steps == len(ELEMENTS) + 2
        # 默认策略下五要素一次跑完，不触上限
        result = run_chain(_record())
        assert len(result.steps) == 5


# ---------------------------------------------------------------------------
# 路径四：单步超时 —— 降级并继续
# ---------------------------------------------------------------------------


class Test单步超时:
    def test_超时步骤降级且后续要素照常(self) -> None:
        """单步超时 → 该步降级不可判定并记 CHAIN_STEP_TIMEOUT，后续要素照常。"""

        registry = _registry(replace={"体温": _SlowChecker()})
        result = run_chain(
            _record(),
            registry=registry,
            policy=ChainPolicy(timeout_ms=100),
        )

        slow = next(s for s in result.steps if s.element == "体温")
        assert slow.status == "degraded"
        assert slow.verdict.verdict == VERDICT_UNDETERMINED
        assert slow.error is not None
        assert slow.error.error_code == "CHAIN_STEP_TIMEOUT"

        others = [s for s in result.steps if s.element != "体温"]
        assert len(others) == 4
        assert all(s.status == "completed" for s in others)
        assert all(s.error is None for s in others)

    def test_超时错误码在稳定错误码表内(self) -> None:
        assert "CHAIN_STEP_TIMEOUT" in CHAIN_ERROR_CODES
        assert "CHAIN_STEP_FAILED" in CHAIN_ERROR_CODES
        assert "CHAIN_MAX_STEPS_EXCEEDED" in CHAIN_ERROR_CODES
        assert "CHAIN_OPERAND_LIMIT_EXCEEDED" in CHAIN_ERROR_CODES


# ---------------------------------------------------------------------------
# 路径五：逐步推送（SSE 逐步点亮的挂点）
# ---------------------------------------------------------------------------


class Test逐步推送:
    def test_每步结束立即回调且顺序与执行序一致(self) -> None:
        """on_step 回调：每步结束立即触发，供 SSE 逐步点亮。"""

        pushed: list[tuple[int, str, str]] = []

        def _on_step(step):
            pushed.append((step.step_number, step.element, step.status))

        result = run_chain(_record(), on_step=_on_step)

        assert len(pushed) == 5
        assert [item[1] for item in pushed] == list(EXPECTED_ORDER)
        assert [item[0] for item in pushed] == [1, 2, 3, 4, 5]
        assert all(item[2] == "completed" for item in pushed)
        assert result.status == "completed"

    def test_降级步骤同样会推送(self) -> None:
        """失败的那一步也要推——界面要点亮它并显示失败原因。"""

        pushed = []
        registry = _registry(replace={"手术": _ExplodingChecker()})

        run_chain(_record(), registry=registry, on_step=lambda step: pushed.append(step))

        assert len(pushed) == 5
        degraded = [step for step in pushed if step.status == "degraded"]
        assert len(degraded) == 1
        assert degraded[0].element == "手术"
        assert degraded[0].error is not None

    def test_推送回调抛错不影响判定结论(self) -> None:
        """推送失败是界面侧的问题，不能反过来把判定结论搞坏。"""

        def _boom(step):
            raise RuntimeError("SSE 连接已断开")

        result = run_chain(_record(), on_step=_boom)

        assert result.status == "completed"
        assert len(result.steps) == 5
        assert result.notices, "推送失败应记进 notices，而不是吞掉"
        assert "SSE" in result.notices[0]


# ---------------------------------------------------------------------------
# 路径六：操作数上限与策略校验
# ---------------------------------------------------------------------------


class Test有界参数:
    def test_操作数超限显式报错不静默截断(self) -> None:
        """读取的病例事实条目数超上限 → 显式报 CHAIN_OPERAND_LIMIT_EXCEEDED。"""

        record = _record(
            temperature=[{"time": "2026-02-01T06:00:00", "value": 36.8}] * 50
        )
        with pytest.raises(ChainError) as excinfo:
            run_chain(record, policy=ChainPolicy(max_operands=10))

        assert excinfo.value.code == "CHAIN_OPERAND_LIMIT_EXCEEDED"

    def test_操作数口径只算取到的条目(self) -> None:
        """未取到的来源（None）不计操作数——没取到的东西读不到。"""

        assert count_operands(_record(operation=None, antibiotic_order=None)) < count_operands(
            _record()
        )

    @pytest.mark.parametrize(
        "kwargs, code",
        [
            ({"max_steps": 0}, "CHAIN_POLICY_INVALID"),
            ({"max_steps": -1}, "CHAIN_POLICY_INVALID"),
            ({"timeout_ms": 0}, "CHAIN_POLICY_INVALID"),
            ({"max_operands": 0}, "CHAIN_POLICY_INVALID"),
            ({"element_order": ("诊断", "诊断")}, "CHAIN_ELEMENT_ORDER_INVALID"),
            ({"element_order": ("诊断", "不存在的要素")}, "CHAIN_ELEMENT_ORDER_INVALID"),
            ({"element_order": ()}, "CHAIN_ELEMENT_ORDER_INVALID"),
        ],
    )
    def test_策略非法显式报错(self, kwargs, code) -> None:
        """策略参数非法在构造期就报错，不留到运行时。"""

        with pytest.raises(ChainError) as excinfo:
            ChainPolicy(**kwargs)
        assert excinfo.value.code == code

    def test_未注册要素显式报错(self) -> None:
        """要素没注册检查器 → 显式报 CHAIN_ELEMENT_UNKNOWN，不静默跳过。"""

        registry = CheckerRegistry()
        registry.register(DiagnosisChecker())

        with pytest.raises(ChainError) as excinfo:
            run_chain(_record(), registry=registry)

        assert excinfo.value.code == "CHAIN_ELEMENT_UNKNOWN"


# ---------------------------------------------------------------------------
# 对照测试：直接跑源产品的 _run_stream（只读参考代码）
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def source_agents():
    """载入源产品的多步执行模块（只读参考；不可用时跳过对照测试）。"""

    if str(SOURCE_SRC_DIR) not in sys.path:
        sys.path.insert(0, str(SOURCE_SRC_DIR))
    try:
        import smolagents.agents as module
    except Exception as exc:  # pragma: no cover - 参考代码不在场时跳过
        pytest.skip(f"源产品参考代码不可用（{exc}），跳过对照测试")
    return module


class _NullLogger:
    """源循环用到的日志接口占位（不打印，避免污染测试输出）。"""

    def log_rule(self, text, level=None):  # noqa: ANN001, D102
        return None

    def log(self, text, level=None):  # noqa: ANN001, D102
        return None

    def log_error(self, text, *args, **kwargs):  # noqa: ANN001, D102
        return None


class _SourceLoopHarness:
    """按鸭子类型喂给源产品 ``_run_stream`` 的最小替身。

    只实现源循环真正用到的东西：步数计数、记忆、日志、闸门、每步产出与收尾。
    """

    def __init__(self, source_agents, *, fail_at=None, total_steps=4):  # noqa: ANN001
        self._source = source_agents
        self.fail_at = fail_at
        self.total_steps = total_steps
        self.step_number = 0
        self.interrupt_switch = False
        self.planning_interval = None
        self.memory = source_agents.AgentMemory(system_prompt="")
        self.final_answer_checks = []
        self.step_callbacks = source_agents.CallbackRegistry()
        self.logger = _NullLogger()
        self.steps = []

    def _step_stream(self, action_step):  # noqa: ANN001, D102
        self.steps.append(action_step)
        if self.fail_at is not None and action_step.step_number == self.fail_at:
            raise self._source.AgentError("模拟单步异常", self.logger)
        yield self._source.ActionOutput(
            output="结论", is_final_answer=action_step.step_number == self.total_steps
        )

    def _finalize_step(self, memory_step):  # noqa: ANN001, D102
        return None

    def _handle_max_steps_reached(self, task):  # noqa: ANN001, D102
        return "MAX_STEPS"

    def provide_final_answer(self, task):  # noqa: ANN001, D102
        return "FINAL"


class Test与源产品的对照:
    """共享语义两边一致；差异项单列，不混进「一致」里充数。"""

    def test_共享语义_单步异常不中断整批(self, source_agents) -> None:
        """源产品：单步抛错收进该步 error，循环继续跑完剩下的步。"""

        harness = _SourceLoopHarness(source_agents, fail_at=2, total_steps=4)
        list(harness._source.MultiStepAgent._run_stream(harness, task="t", max_steps=4))

        assert len(harness.steps) == 4, "源产品的循环不该被单步异常打断"
        failed = harness.steps[1]
        assert failed.error is not None, "源产品把异常记在该步的 error 上"
        assert all(step.error is None for step in (harness.steps[0], harness.steps[2], harness.steps[3]))

        # 本轮判定链：同一语义
        registry = _registry(replace={"手术": _ExplodingChecker()})
        result = run_chain(_record(), registry=registry)
        assert len(result.steps) == 5
        failed_step = next(s for s in result.steps if s.element == "手术")
        assert failed_step.error is not None
        assert all(s.error is None for s in result.steps if s.element != "手术")

    def test_差异项_源产品对实现级错误重抛本轮一律降级(self, source_agents) -> None:
        """源产品的 ``AgentGenerationError`` 会中断整批；本轮改成降级并继续。"""

        class _ImplErrorHarness(_SourceLoopHarness):
            def _step_stream(self, action_step):  # noqa: ANN001, D102
                self.steps.append(action_step)
                raise source_agents.AgentGenerationError("实现错误", self.logger)
                yield  # pragma: no cover - 仅为语法完整

        harness = _ImplErrorHarness(source_agents, total_steps=4)
        with pytest.raises(source_agents.AgentGenerationError):
            list(
                harness._source.MultiStepAgent._run_stream(
                    harness, task="t", max_steps=4
                )
            )

        # 本轮：同类异常只降级该步，整条链照常跑完
        registry = _registry(replace={"手术": _ExplodingChecker()})
        result = run_chain(_record(), registry=registry)
        assert result.status == "degraded"
        assert len(result.steps) == 5

    def test_差异项_源产品超限产出带错误的最终答案本轮显式报错(self, source_agents) -> None:
        """源产品超限走 ``_handle_max_steps_reached`` 产出「带错误的最终答案」；本轮显式报错。"""

        harness = _SourceLoopHarness(source_agents, total_steps=9)
        outputs = list(
            harness._source.MultiStepAgent._run_stream(harness, task="t", max_steps=2)
        )
        # 源产品：跑满 max_steps 后仍产出一条最终答案步骤
        assert outputs, "源产品超限后仍产出收尾步骤"

        with pytest.raises(ChainError) as excinfo:
            run_chain(_record(), policy=ChainPolicy(max_steps=2))
        assert excinfo.value.code == "CHAIN_MAX_STEPS_EXCEEDED"
