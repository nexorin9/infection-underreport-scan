"""回放一致性：同一病例在同一口径版本下，两次回放的结论序列与依据逐条相等。

**这一层在验什么**：院感科点开一条历史候选，要能看清它**当时**怎么判的；
口径升版后重跑一次，还要能把新旧两版结论**并排比**。这两件事都要求回放
**可复现**——同样的输入、同样的口径版本，回放出来的结论序列、依据条款号、
来源清单必须**逐条相等**。

对照源产品 ``github_ref/smolagents/src/smolagents/memory.py:242``
``get_full_steps()`` 与 ``:248`` ``replay()``（**只读**回看历史步骤）：
共享语义（按执行顺序取回全步骤、回放不改状态）逐条一致；差异项
（源 ``steps`` 可覆盖 / 可 ``reset()``、本轮只增不改；源回放靠模型重跑、
本轮按指定口径版本确定性重判）单列，不混进「一致」里充数。
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

import pytest

from infection_scan.chain.replay import (
    ChainReplayer,
    ReplayError,
    replay_case,
    rerun_case,
)
from infection_scan.chain.steps import StepLedger

from fixtures.chain_support import make_record, make_registry

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_SRC_DIR = PROJECT_ROOT.parent / "github_ref" / "smolagents" / "src"

CASE_KEY = "04e0a31d4d408a55#1"


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


def _seed_ledger(ledger: StepLedger, *, rule_version: str = "v2") -> None:
    """往账里落一条完整的五要素判定（结论 / 依据 / 来源 / 耗时）。"""

    from infection_scan.chain.pipeline import IdempotentChainPipeline  # noqa: F401

    from infection_scan.chain.runner import run_chain
    from infection_scan.chain.steps import record_chain_result

    result = run_chain(
        make_record(),
        registry=make_registry(),
        rule_version=rule_version,
    )
    record_chain_result(ledger, result)


# ---------------------------------------------------------------------------
# 一、回放取回的是「当时怎么走的」
# ---------------------------------------------------------------------------


def test_回放取回五要素结论序列与依据条款号():
    ledger = StepLedger()
    _seed_ledger(ledger)

    trace = replay_case(CASE_KEY, ledger=ledger)

    assert trace.elements == ("诊断", "培养", "手术", "抗菌药物", "体温")
    assert len(trace.verdicts) == 5
    assert all(verdict for verdict in trace.verdicts)
    # 每一步都要带依据条款号与来源清单（回放是给院感科看依据用的）
    assert all(basis for basis in trace.basis_refs)
    for step in trace.steps:
        assert step.source_views
        assert step.duration_ms >= 0
        assert step.rule_version == "v2"


def test_回放给出每步耗时且合计等于各步之和():
    ledger = StepLedger()
    _seed_ledger(ledger)

    trace = replay_case(CASE_KEY, ledger=ledger)

    assert trace.total_duration_ms == pytest.approx(
        round(sum(step.duration_ms for step in trace.steps), 3)
    )
    # 人读的一行一步：含耗时、依据、来源
    line = trace.lines()[0]
    assert "ms" in line
    assert "依据" in line
    assert "来源" in line


def test_回放只给该口径版本下的步骤():
    ledger = StepLedger()
    _seed_ledger(ledger, rule_version="v2")
    _seed_ledger(ledger, rule_version="v3")

    v2 = replay_case(CASE_KEY, ledger=ledger, rule_version="v2")
    v3 = replay_case(CASE_KEY, ledger=ledger, rule_version="v3")

    assert {step.rule_version for step in v2.steps} == {"v2"}
    assert {step.rule_version for step in v3.steps} == {"v3"}
    assert len(v2.steps) == len(v3.steps) == 5


def test_回放默认取最新一次落账的口径版本():
    ledger = StepLedger()
    _seed_ledger(ledger, rule_version="v2")
    _seed_ledger(ledger, rule_version="v3")

    trace = replay_case(CASE_KEY, ledger=ledger)

    assert trace.rule_version == "v3"


def test_全量留痕按写入顺序给出跨版本跨修订的每一步():
    ledger = StepLedger()
    _seed_ledger(ledger, rule_version="v2")
    _seed_ledger(ledger, rule_version="v3")

    history = ChainReplayer(ledger).history(CASE_KEY)

    assert len(history) == 10
    assert [step.seq for step in history] == sorted(step.seq for step in history)
    assert [step.rule_version for step in history[:5]] == ["v2"] * 5
    assert [step.rule_version for step in history[5:]] == ["v3"] * 5


# ---------------------------------------------------------------------------
# 二、一致性：同一 case_key + 同一口径版本，两次回放逐条相等
# ---------------------------------------------------------------------------


def test_同一口径版本两次回放_结论序列与依据逐条相等():
    ledger = StepLedger()
    _seed_ledger(ledger)

    first = replay_case(CASE_KEY, ledger=ledger)
    second = replay_case(CASE_KEY, ledger=ledger)

    assert first.verdicts == second.verdicts
    assert first.basis_refs == second.basis_refs
    assert first.elements == second.elements
    assert first.source_views == second.source_views
    assert first.comparable() == second.comparable()


def test_回放一致性不因耗时抖动而变():
    """耗时是墙钟测量值，两次跑不可能逐位相同——一致性看的是结论与依据。"""

    ledger = StepLedger()
    _seed_ledger(ledger)

    first = replay_case(CASE_KEY, ledger=ledger)
    second = replay_case(CASE_KEY, ledger=ledger)

    assert first.comparable() == second.comparable()
    assert "duration_ms" not in repr(first.comparable())


def test_同一口径版本两次回放_逐条结论一致且逐条依据一致():
    ledger = StepLedger()
    _seed_ledger(ledger)

    first = replay_case(CASE_KEY, ledger=ledger)
    second = replay_case(CASE_KEY, ledger=ledger)

    assert len(first.steps) == len(second.steps) == 5
    for left, right in zip(first.steps, second.steps):
        assert left.element == right.element
        assert left.verdict == right.verdict
        assert left.basis_ref == right.basis_ref
        assert left.source_views == right.source_views
        assert left.step_number == right.step_number


# ---------------------------------------------------------------------------
# 三、重投：按口径版本重跑，步骤账只增不改
# ---------------------------------------------------------------------------


def test_重投产出新一批步骤账且旧版本结论原样留着():
    ledger = StepLedger()
    _seed_ledger(ledger, rule_version="v2")
    before = [entry.to_json() for entry in ledger.entries]

    trace = rerun_case(
        make_record(),
        ledger=ledger,
        rule_version="v3",
        registry=make_registry(),
    )

    assert trace.written is True
    assert trace.readonly is False
    assert trace.rule_version == "v3"
    # 旧行一字未改（只增不改）
    after = [entry.to_json() for entry in ledger.entries[: len(before)]]
    assert after == before
    # 新一批追加在后面
    assert len(ledger.entries) == 10
    assert {entry.rule_version for entry in ledger.entries} == {"v2", "v3"}


def test_重投同版本时修订号递增且旧结论仍可回放():
    ledger = StepLedger()
    _seed_ledger(ledger, rule_version="v2")

    rerun_case(
        make_record(),
        ledger=ledger,
        rule_version="v2",
        registry=make_registry(),
    )

    revisions = [entry.revision for entry in ledger.entries]
    assert revisions == [1, 1, 1, 1, 1, 2, 2, 2, 2, 2]
    # 回放给出的是「当前有效」的那一批（第 2 次写入）
    trace = replay_case(CASE_KEY, ledger=ledger, rule_version="v2")
    assert {step.revision for step in trace.steps} == {2}
    # 全量留痕仍能看到第 1 次
    assert len(ChainReplayer(ledger).history(CASE_KEY)) == 10


def test_重投结论与原版本可并排比():
    ledger = StepLedger()
    _seed_ledger(ledger, rule_version="v2")
    v2 = replay_case(CASE_KEY, ledger=ledger, rule_version="v2")

    v3 = rerun_case(
        make_record(),
        ledger=ledger,
        rule_version="v3",
        registry=make_registry(),
    )

    assert len(v2.steps) == len(v3.steps) == 5
    assert v2.elements == v3.elements
    # 口径版本不同 → 结论可不同，但依据条款号逐条可比
    assert len(v2.basis_refs) == len(v3.basis_refs)


def test_重投同版本时结论与原判定逐条相等():
    """按**原口径版本**重投 = 复现当时那次判定（结论、依据、来源逐条相等）。"""

    ledger = StepLedger()
    _seed_ledger(ledger, rule_version="v2")
    original = replay_case(CASE_KEY, ledger=ledger, rule_version="v2")

    rerun = rerun_case(
        make_record(),
        ledger=ledger,
        rule_version="v2",
        registry=make_registry(),
    )

    assert rerun.verdicts == original.verdicts
    assert rerun.basis_refs == original.basis_refs
    assert rerun.source_views == original.source_views


def test_重投跨口径版本时逐要素降级且写明口径版本不一致():
    """检查器绑定在当前编译口径版本上：跨版本重投**降级为不可判定**，
    不静默拿旧口径的结论冒充新口径的结论。"""

    ledger = StepLedger()
    _seed_ledger(ledger, rule_version="v2")

    rerun = rerun_case(
        make_record(),
        ledger=ledger,
        rule_version="v9",
        registry=make_registry(),
    )

    assert rerun.verdicts == ("undetermined",) * 5
    for step in rerun.steps:
        assert step.status == "degraded"
        assert "口径版本" in step.error


def test_重投不写候选也不登记上报意向():
    """重投是排障动作：候选状态与上报意向由确认门那一侧推进。"""

    from fixtures.chain_support import make_store

    ledger = StepLedger()
    store = make_store(Path(tempfile.mkdtemp(prefix="replay-store-")))
    try:
        _seed_ledger(ledger)
        before_candidates = store.candidate_count()
        before_intents = store.report_intent_count()

        rerun_case(
            make_record(),
            ledger=ledger,
            rule_version="v3",
            registry=make_registry(),
        )

        assert store.candidate_count() == before_candidates
        assert store.report_intent_count() == before_intents
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 四、CLI 重投：产出必须落回步骤账文件（否则「只增不改」在文件层就断了）
# ---------------------------------------------------------------------------


def test_cli重投子命令_新一批步骤账落回账本文件(tmp_path, monkeypatch):
    """CLI 重投是**写**动作：新一批步骤账必须追加进账本文件。

    只落在进程内存里不算数——下一次 ``replay`` 读的是文件，看不到那一批，
    「只增不改」的台账语义在文件层就断了。
    """

    import json

    from infection_scan.cli import main
    from infection_scan.ingest.normalize import records_from_facts
    from infection_scan.normalize import derive_case_key

    secret = "replay-cli-secret"
    monkeypatch.setenv("CASE_KEY_SECRET", secret)

    inpatient_no = "<INPATIENT_NO_R1>"
    facts = {
        "inpatient_no": inpatient_no,
        "inpatient_times": 1,
        "dept_code": "0301",
        "dept_name": "呼吸内科",
        "specimen_no": "<SPECIMEN_NO_9001>",
        "specimen_type": "痰液",
        "pathogen_name": "铜绿假单胞菌",
        "susceptibility": [{"drug": "头孢曲松", "result": "敏感"}],
        "culture_send_date": "2026-02-01",
        "culture_report_time": "2026-02-03T09:00:00",
    }
    facts_path = tmp_path / "facts.jsonl"
    facts_path.write_text(
        json.dumps({"corpus_case_id": "R1", "input": facts}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    case_key = derive_case_key(inpatient_no, 1, secret)
    records = records_from_facts([facts], case_key_secret=secret).records
    assert records and records[0].case_key == case_key

    from infection_scan.chain.runner import run_chain
    from infection_scan.chain.steps import record_chain_result

    ledger = StepLedger()
    record_chain_result(ledger, run_chain(records[0], registry=make_registry(), rule_version="v2"))
    ledger_path = tmp_path / "steps.jsonl"
    ledger.append_jsonl(ledger_path)

    before_bytes = ledger_path.read_bytes()
    before_lines = before_bytes.decode("utf-8").splitlines()

    exit_code = main(
        [
            "replay",
            "--case-key",
            case_key,
            "--ledger",
            str(ledger_path),
            "--rerun-facts",
            str(facts_path),
            "--rule-version",
            "v2",
        ]
    )

    assert exit_code == 0

    after_bytes = ledger_path.read_bytes()
    after_lines = after_bytes.decode("utf-8").splitlines()

    # 旧行一字未改（只增不改），新一批接在后面
    assert after_lines[: len(before_lines)] == before_lines
    assert len(after_lines) == len(before_lines) + 5

    revisions = [json.loads(line)["revision"] for line in after_lines]
    assert revisions == [1] * 5 + [2] * 5

    # 再回放一次，读回来的就是第 2 次写入的那一批
    replayer = ChainReplayer(StepLedger.load_jsonl(ledger_path))
    trace = replayer.replay(case_key, rule_version="v2")
    assert {step.revision for step in trace.steps} == {2}


# ---------------------------------------------------------------------------
# 五、错误路径
# ---------------------------------------------------------------------------


def test_回放不存在的病例报REPLAY_CASE_NOT_FOUND():
    ledger = StepLedger()

    with pytest.raises(ReplayError) as excinfo:
        replay_case("0a1b2c3d4e5f6071#1", ledger=ledger)

    assert excinfo.value.code == "REPLAY_CASE_NOT_FOUND"


def test_回放不存在的口径版本报REPLAY_RULE_VERSION_NOT_FOUND():
    ledger = StepLedger()
    _seed_ledger(ledger, rule_version="v2")

    with pytest.raises(ReplayError) as excinfo:
        replay_case(CASE_KEY, ledger=ledger, rule_version="v9")

    assert excinfo.value.code == "REPLAY_RULE_VERSION_NOT_FOUND"


def test_回放非法病例键报REPLAY_CASE_KEY_INVALID():
    ledger = StepLedger()

    with pytest.raises(ReplayError) as excinfo:
        replay_case("住院号-12345", ledger=ledger)

    assert excinfo.value.code == "REPLAY_CASE_KEY_INVALID"


def test_重投缺少病例事实报REPLAY_RECORD_MISSING():
    ledger = StepLedger()

    with pytest.raises(ReplayError) as excinfo:
        rerun_case(None, ledger=ledger, rule_version="v3")

    assert excinfo.value.code == "REPLAY_RECORD_MISSING"


def test_重投缺口径版本报REPLAY_RULE_VERSION_MISSING():
    """回放器本身没配口径版本、调用方也没指定 → 拒判，不猜是哪一版。"""

    ledger = StepLedger()
    replayer = ChainReplayer(ledger, rule_version="")

    with pytest.raises(ReplayError) as excinfo:
        replayer.rerun(make_record())

    assert excinfo.value.code == "REPLAY_RULE_VERSION_MISSING"


# ---------------------------------------------------------------------------
# 六、与源产品对照（只读参考代码）
# ---------------------------------------------------------------------------


def _source_memory_module():
    """导入源产品的 ``smolagents.memory``（只读参考，不可用则跳过）。"""

    if str(SOURCE_SRC_DIR) not in sys.path:
        sys.path.insert(0, str(SOURCE_SRC_DIR))
    try:
        import smolagents.memory as module
    except Exception as exc:  # pragma: no cover - 参考代码不在场时跳过
        pytest.skip(f"源产品参考代码不可用（{exc}），跳过对照测试")
    return module


def test_与源产品对照_共享语义_回放按执行序取回全步骤且不改状态():
    """共享语义：源 ``AgentMemory.get_full_steps()`` 与本轮回放都**按执行顺序**
    取回全步骤，且回放**不改变**被回看的那份留痕。"""

    module = _source_memory_module()
    from smolagents.monitoring import Timing

    memory = module.AgentMemory(system_prompt="院感监测")
    for index in range(3):
        memory.steps.append(
            module.ActionStep(
                step_number=index + 1,
                timing=Timing(start_time=float(index), end_time=float(index + 1)),
                observations=f"第 {index + 1} 步",
            )
        )

    source_before = memory.get_full_steps()
    module.AgentMemory.replay(memory, logger=_NullLogger(), detailed=False)
    source_after = memory.get_full_steps()

    assert [step["step_number"] for step in source_before] == [1, 2, 3]
    # 源产品的回放只打印：回看前后步骤序列逐条相等
    assert source_before == source_after

    ledger = StepLedger()
    _seed_ledger(ledger)
    ours_before = [entry.to_json() for entry in ledger.entries]

    replay_case(CASE_KEY, ledger=ledger)
    ours_after = [entry.to_json() for entry in ledger.entries]

    assert ours_before == ours_after
    assert [step.step_number for step in replay_case(CASE_KEY, ledger=ledger).steps] == [1, 2, 3, 4, 5]


def test_与源产品对照_差异项_本轮只增不改且重投按版本确定性重判():
    """差异项单列，不混进「一致」：源 ``steps`` 可覆盖 / 可 ``reset()``；本轮账
    只增不改，且重投按指定口径版本**确定性**重判（不靠模型重跑）。"""

    module = _source_memory_module()

    memory = module.AgentMemory(system_prompt="院感监测")
    memory.steps.append(
        module.ActionStep(step_number=1, timing=None, observations="x")  # type: ignore[arg-type]
    )
    memory.steps[0] = module.ActionStep(step_number=9, timing=None, observations="y")  # type: ignore[arg-type]
    memory.reset()
    assert memory.steps == []

    ledger = StepLedger()
    _seed_ledger(ledger)
    assert not hasattr(ledger, "reset")

    # 本轮重投：按口径版本重判，结论确定（两次重投结论逐条相等）
    first = rerun_case(make_record(), ledger=ledger, rule_version="v3", registry=make_registry())
    second = rerun_case(make_record(), ledger=ledger, rule_version="v3", registry=make_registry())
    assert first.verdicts == second.verdicts
    assert first.basis_refs == second.basis_refs


class _NullLogger:
    """源产品 ``replay()`` 需要的 logger（只吃 ``console.log`` 与 ``log_*``）。"""

    class _Console:
        def log(self, *args, **kwargs):  # noqa: ANN002, ANN003, D102
            return None

    def __init__(self) -> None:
        self.console = self._Console()

    def log_markdown(self, *args, **kwargs):  # noqa: ANN002, ANN003, D102
        return None

    def log_rule(self, *args, **kwargs):  # noqa: ANN002, ANN003, D102
        return None

    def log_task(self, *args, **kwargs):  # noqa: ANN002, ANN003, D102
        return None

    def log_messages(self, *args, **kwargs):  # noqa: ANN002, ANN003, D102
        return None
