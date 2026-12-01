"""步骤账（只增不改）的行为钉死：条数、覆盖、顺序、脱敏、落盘往返。

**这一层在钉什么**：步骤账是「事后追责」的唯一凭据。院感科要回答的问题是
「**上周那条候选，当时是按哪一版口径、按哪张表、判成了什么**」——这要求步骤
账满足三条硬纪律：

1. **步骤数对得上**：判定链跑了几步，账里就有几行（不重不漏）；
2. **只增不改**：口径升版后重跑，旧行**一字不改**，新行追加在后面
   （否则「当时怎么判的」这个问题就再也答不上了）；
3. **落账的是可核对的结论**：缺依据条款号 / 缺来源清单 / 主键不是脱敏形态 →
   拒收，不落半条结论。

对照测试**直接跑源产品的** ``github_ref/smolagents/src/smolagents/memory.py``
（只读参考代码，本轮产品代码不依赖它）：源产品的 ``ActionStep`` +
``AgentMemory`` 是「步骤一等留痕」的原型，本轮把它的模型字段裁掉、把
「可覆盖 / 可 reset」改成「只增不改」。
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import sys
from pathlib import Path

import pytest

from infection_scan.checkers.registry import ElementChecker, InputField
from infection_scan.checkers.verdict import (
    RULE_VERSION,
    VERDICT_COMPLETE,
    VERDICT_UNDETERMINED,
    Verdict,
    build_verdict,
)
from infection_scan.chain.runner import run_chain
from infection_scan.chain.steps import (
    REDACTED,
    STEP_ERROR_CODES,
    STEP_LEDGER_COLUMNS,
    StepEntry,
    StepLedger,
    StepLedgerError,
    assert_desensitized_case_key,
    record_chain_result,
    scrub_secrets,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_SRC_DIR = PROJECT_ROOT.parent / "github_ref" / "smolagents" / "src"

#: 判定链的固定执行顺序（与 chain/runner.py 一致）
EXPECTED_ORDER = ("诊断", "培养", "手术", "抗菌药物", "体温")

#: 脱敏形态的病例主键（HMAC 派生 + 住院次数）
CASE_KEY = "04e0a31d4d408a55#1"
OTHER_CASE_KEY = "9ae5a776899a8ffa#2"


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


def _record(**overrides):
    """一条最小病例记录（五要素上下文都取到）。"""

    from infection_scan.normalize import CaseRecord

    base = {
        "case_key": CASE_KEY,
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
    """必失败检查器：验证「失败也要留痕」（降级步照记）。"""

    element = "手术"
    name = "exploding-operation-steps"
    description = "必失败检查器（测试用）：验证降级步也留痕"
    basis_ref = "WS/T 312—2023 附录 A.2.1"
    source_views = ("HIS_手术视图",)
    inputs = {
        "operation": InputField(
            name="operation", type="array", description="手术记录列表（测试用）"
        ),
    }

    def check(self, record, source_views=None) -> Verdict:  # noqa: ANN001
        raise RuntimeError("口径表达式求值失败：模拟单步异常")


def _ledger_with_run(record=None, created_at: str = "2026-03-01 08:00:00"):
    """跑一次判定链并把每一步记进步骤账。"""

    ledger = StepLedger()
    result = run_chain(record or _record())
    entries = record_chain_result(ledger, result, created_at=created_at)
    return ledger, result, entries


def _append(ledger: StepLedger, **overrides):
    """往账里追加一步（默认参数是一条齐备的诊断结论）。"""

    payload = {
        "case_key": CASE_KEY,
        "element": "诊断",
        "verdict": VERDICT_COMPLETE,
        "basis_ref": "WS/T 312—2023 附录 A.2.1@v2",
        "source_views": ("HIS_诊断视图",),
        "duration_ms": 1.5,
        "error": "",
        "rule_version": RULE_VERSION,
        "created_at": "2026-03-01 08:00:00",
        "step_number": 1,
        "status": "completed",
        "rule_id": "R1-DIAGNOSIS",
    }
    payload.update(overrides)
    return ledger.append(**payload)


# ---------------------------------------------------------------------------
# 一、写入接口：步骤账条数 = 步骤数
# ---------------------------------------------------------------------------


def test_步骤账条数等于判定链步数():
    """跑一条五要素判定链 → 账里正好五行，一要素一行。"""

    ledger, result, entries = _ledger_with_run()

    assert len(result.steps) == 5
    assert len(entries) == 5
    assert len(ledger) == 5
    assert [entry.element for entry in ledger.entries] == list(EXPECTED_ORDER)


def test_每条账的九个必备字段与该步结论逐字段相等():
    """case_key / element / verdict / basis_ref / source_views / duration_ms /
    error / rule_version / created_at 全部对得上。"""

    ledger, result, entries = _ledger_with_run()

    for step, entry in zip(result.steps, entries):
        assert entry.case_key == step.verdict.case_key == CASE_KEY
        assert entry.element == step.element == step.verdict.element
        assert entry.verdict == step.verdict.verdict
        assert entry.basis_ref == step.verdict.basis_ref
        assert entry.source_views == step.verdict.source_views
        # 落的是判定链实测的该步墙钟耗时（不是检查器自报的内部计时）
        assert entry.duration_ms == pytest.approx(step.duration_ms)
        assert entry.rule_version == result.rule_version == step.verdict.rule_version
        assert entry.error == ""
        assert entry.created_at == "2026-03-01 08:00:00"
        assert entry.step_number == step.step_number


def test_账行字段齐全且列序固定():
    """账行落盘字段齐全（列序 = STEP_LEDGER_COLUMNS）。

    ``error`` 是唯一允许为空的字段——正常步没有异常。
    """

    ledger, _, _ = _ledger_with_run()

    row = ledger.rows()[0]
    assert tuple(row.keys()) == STEP_LEDGER_COLUMNS
    for key in (
        "case_key",
        "element",
        "verdict",
        "basis_ref",
        "source_views",
        "duration_ms",
        "rule_version",
        "created_at",
    ):
        assert row[key] != ""
    assert row["error"] == ""  # 正常步无异常


def _registry_with_exploding_operation() -> "CheckerRegistry":
    """一张把「手术」换成必失败检查器的注册表。"""

    from infection_scan.checkers.antibiotic import AntibioticChecker
    from infection_scan.checkers.culture import CultureChecker
    from infection_scan.checkers.diagnosis import DiagnosisChecker
    from infection_scan.checkers.operation import OperationChecker
    from infection_scan.checkers.registry import ELEMENTS, CheckerRegistry
    from infection_scan.checkers.temperature import TemperatureChecker

    registry = CheckerRegistry()
    checkers = {
        "诊断": DiagnosisChecker(),
        "培养": CultureChecker(),
        "手术": OperationChecker(),
        "抗菌药物": AntibioticChecker(),
        "体温": TemperatureChecker(),
    }
    checkers["手术"] = _ExplodingChecker()
    for element in ELEMENTS:
        registry.register(checkers[element])
    return registry


def test_降级步也留痕_失败不静默丢():
    """单步异常 → 该步仍落一行（status=degraded、error 非空、结论不可判定）。"""

    ledger = StepLedger()
    result = run_chain(_record(), registry=_registry_with_exploding_operation())
    entries = record_chain_result(ledger, result)

    assert len(entries) == 5
    failed = [entry for entry in entries if entry.element == "手术"]
    assert len(failed) == 1
    assert failed[0].status == "degraded"
    assert failed[0].verdict == VERDICT_UNDETERMINED
    assert failed[0].error


# ---------------------------------------------------------------------------
# 二、只增不改
# ---------------------------------------------------------------------------


def test_重跑后条数只增不减():
    """同一病例跑两遍 → 10 行（不是 5 行被覆盖成 5 行）。"""

    ledger, _, _ = _ledger_with_run()
    first_snapshot = ledger.rows()

    run_chain_result = run_chain(_record())
    record_chain_result(ledger, run_chain_result)

    assert len(ledger) == 10
    assert ledger.rows()[:5] == first_snapshot


def test_旧行内容未被覆盖_同键重写只追加():
    """同一 (case_key, element, rule_version) 重写 → 旧行一字不改，新行追加。"""

    ledger = StepLedger()
    first = _append(ledger, verdict=VERDICT_COMPLETE, duration_ms=1.5)
    second = _append(ledger, verdict="missing", duration_ms=9.9)

    assert len(ledger) == 2
    assert ledger.entries[0] is first
    assert ledger.entries[0].verdict == VERDICT_COMPLETE
    assert ledger.entries[0].duration_ms == pytest.approx(1.5)
    assert ledger.entries[1] is second
    assert ledger.entries[1].verdict == "missing"
    assert first.revision == 1
    assert second.revision == 2


def test_条目不可变_改不动():
    """StepEntry 是 frozen dataclass —— 「只增不改」靠类型，不靠约定。"""

    entry = _append(StepLedger())
    with pytest.raises(dataclasses.FrozenInstanceError):
        entry.verdict = "missing"  # type: ignore[misc]


def test_口径升版另起一行_互不覆盖():
    """同病例同要素但口径版本不同 → 两行各自 revision=1（互不覆盖）。"""

    ledger = StepLedger()
    old = _append(ledger, rule_version="v1", verdict=VERDICT_COMPLETE)
    new = _append(ledger, rule_version="v2", verdict=VERDICT_UNDETERMINED)

    assert len(ledger) == 2
    assert old.revision == 1 and new.revision == 1
    assert ledger.entries[0].verdict == VERDICT_COMPLETE
    assert ledger.entries[1].verdict == VERDICT_UNDETERMINED


# ---------------------------------------------------------------------------
# 三、查询接口
# ---------------------------------------------------------------------------


def test_按病例取全步骤序列_顺序稳定():
    """steps_for 返回该病例的全部步骤，按写入顺序（= 判定链执行顺序）。"""

    ledger, _, _ = _ledger_with_run()
    entries = ledger.steps_for(CASE_KEY)

    assert [entry.element for entry in entries] == list(EXPECTED_ORDER)
    assert [entry.seq for entry in entries] == sorted(entry.seq for entry in entries)
    # 顺序稳定：重复查询结果一致
    assert ledger.steps_for(CASE_KEY) == entries


def test_按口径版本取历史版本序列():
    """history_for(case_key, rule_version) 只给该口径版本下的步骤。"""

    ledger = StepLedger()
    _append(ledger, rule_version="v1", element="诊断")
    _append(ledger, rule_version="v2", element="诊断")
    _append(ledger, rule_version="v2", element="培养")

    v1 = ledger.history_for(CASE_KEY, "v1")
    v2 = ledger.history_for(CASE_KEY, "v2")
    every = ledger.history_for(CASE_KEY)

    assert [entry.rule_version for entry in v1] == ["v1"]
    assert [entry.rule_version for entry in v2] == ["v2", "v2"]
    assert len(every) == 3
    assert [entry.rule_version for entry in every] == ["v1", "v2", "v2"]


def test_取最新一次结论():
    """latest_for 返回该要素最新写入的一行（升版影响分析比的就是它）。"""

    ledger = StepLedger()
    _append(ledger, verdict=VERDICT_COMPLETE)
    _append(ledger, verdict=VERDICT_UNDETERMINED)

    latest = ledger.latest_for(CASE_KEY, "诊断")
    assert latest is not None
    assert latest.verdict == VERDICT_UNDETERMINED
    assert ledger.latest_for(CASE_KEY, "体温") is None


def test_口径版本序列按首次写入顺序去重():
    ledger = StepLedger()
    _append(ledger, rule_version="v1")
    _append(ledger, rule_version="v2")
    _append(ledger, rule_version="v1")

    assert ledger.rule_versions(CASE_KEY) == ("v1", "v2")


def test_回放行含要素结论与依据():
    """回放行把「判成什么、按哪条口径、读了哪张表」写在一行里。"""

    ledger, _, _ = _ledger_with_run()
    lines = ledger.replay_lines(CASE_KEY)

    assert len(lines) == 5
    assert "诊断" in lines[0]
    assert "WS/T 312" in lines[0]
    assert "HIS" in lines[0]


# ---------------------------------------------------------------------------
# 四、写入校验：不落半条结论
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "expected_code"),
    [
        ({"case_key": "住院号-0001"}, "STEP_CASE_KEY_INVALID"),
        ({"case_key": ""}, "STEP_CASE_KEY_INVALID"),
        ({"case_key": "04e0a31d4d408a55#1#2"}, "STEP_CASE_KEY_INVALID"),
        ({"element": "药敏"}, "STEP_ELEMENT_INVALID"),
        ({"verdict": "probably_fine"}, "STEP_VERDICT_INVALID"),
        ({"basis_ref": ""}, "STEP_BASIS_REF_MISSING"),
        ({"source_views": ()}, "STEP_SOURCE_VIEWS_MISSING"),
        ({"rule_version": ""}, "STEP_RULE_VERSION_MISSING"),
        ({"duration_ms": -1.0}, "STEP_DURATION_INVALID"),
    ],
)
def test_非法写入被拒收_带稳定错误码(overrides, expected_code):
    ledger = StepLedger()
    with pytest.raises(StepLedgerError) as excinfo:
        _append(ledger, **overrides)

    assert excinfo.value.code == expected_code
    assert expected_code in STEP_ERROR_CODES
    assert len(ledger) == 0  # 拒收后账里一行都没有


def test_拒收后账本保持原样():
    """校验失败不污染账本（前面的行还在，条数不变）。"""

    ledger = StepLedger()
    _append(ledger)
    before = ledger.rows()

    with pytest.raises(StepLedgerError):
        _append(ledger, verdict="nope")

    assert ledger.rows() == before


def test_脱敏形态校验可单独调用():
    assert_desensitized_case_key(CASE_KEY)
    with pytest.raises(StepLedgerError) as excinfo:
        assert_desensitized_case_key("<INPATIENT_NO_0001>#1")
    assert excinfo.value.code == "STEP_CASE_KEY_INVALID"


# ---------------------------------------------------------------------------
# 五、脱敏：连接串 / 口令 / token 不落账
# ---------------------------------------------------------------------------


def test_异常摘要脱敏连接串与口令():
    """错误摘要里的连接串 / 口令 / token 一律脱敏后才落账。"""

    ledger = StepLedger()
    entry = _append(
        ledger,
        error=(
            "连不上视图 LIS_培养视图：could not connect to server: "
            "postgresql://lis_user:s3cr3t@10.0.0.8:5432/lis?sslmode=require "
            "password=hunter2 token=abcdef123456"
        ),
    )

    assert "s3cr3t" not in entry.error
    assert "hunter2" not in entry.error
    assert "abcdef123456" not in entry.error
    assert "postgresql://" not in entry.error
    assert "10.0.0.8" not in entry.error
    assert REDACTED in entry.error
    # 定位信息保留（信息科排障要靠它）
    assert "LIS_培养视图" in entry.error


def test_脱敏保留可读定位信息():
    ledger = StepLedger()
    entry = _append(
        ledger,
        error="视图 LIS_培养视图 第 12 行「病原体名称」列与期望列名不符",
    )

    assert "LIS_培养视图" in entry.error
    assert "第 12 行" in entry.error
    assert REDACTED not in entry.error


def test_异常摘要超长被截断():
    ledger = StepLedger()
    entry = _append(ledger, error="错" * 500)

    assert len(entry.error) < 300
    assert "已截断" in entry.error


def test_脱敏函数逐条():
    assert scrub_secrets(None) == ""
    assert scrub_secrets("jdbc:oracle:thin:@10.1.1.1:1521:orcl") == REDACTED
    assert scrub_secrets("Bearer abc.def-ghi") == f"Bearer {REDACTED}"
    assert scrub_secrets("pass=xyz") == f"pass={REDACTED}"
    assert scrub_secrets("普通错误信息") == "普通错误信息"


# ---------------------------------------------------------------------------
# 六、落盘：追加写 + 往返
# ---------------------------------------------------------------------------


def test_落盘往返一致(tmp_path):
    """JSONL 落盘再读回，条目逐字段相等。"""

    ledger, _, _ = _ledger_with_run()
    path = tmp_path / "steps.jsonl"
    ledger.append_jsonl(path)

    reloaded = StepLedger.load_jsonl(path)
    assert len(reloaded) == len(ledger)
    assert [entry.as_row() for entry in reloaded] == [entry.as_row() for entry in ledger]


def test_落盘是追加写_既有行不被重写(tmp_path):
    """第二次落盘只往后追加，既有的行字节不变。"""

    path = tmp_path / "steps.jsonl"
    ledger, _, _ = _ledger_with_run()
    ledger.append_jsonl(path)
    first_bytes = path.read_bytes()

    record_chain_result(ledger, run_chain(_record()))
    ledger.append_jsonl(path)
    second_bytes = path.read_bytes()

    assert second_bytes.startswith(first_bytes)
    assert len(second_bytes) > len(first_bytes)
    assert len(second_bytes.decode("utf-8").strip().splitlines()) == 10


def test_读回非法行报错(tmp_path):
    path = tmp_path / "steps.jsonl"
    path.write_text("{不是合法 JSON}\n", encoding="utf-8")

    with pytest.raises(StepLedgerError) as excinfo:
        StepLedger.load_jsonl(path)
    assert excinfo.value.code == "STEP_LEDGER_READ_FAILED"


def test_读回不存在文件报错(tmp_path):
    with pytest.raises(StepLedgerError) as excinfo:
        StepLedger.load_jsonl(tmp_path / "nope.jsonl")
    assert excinfo.value.code == "STEP_LEDGER_READ_FAILED"


def test_落盘行是逐行JSON_不拼串(tmp_path):
    """JSONL 一行一步，source_views 保持数组形态。"""

    ledger, _, _ = _ledger_with_run()
    path = tmp_path / "steps.jsonl"
    ledger.append_jsonl(path)

    lines = path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 5
    payload = json.loads(lines[0])
    assert isinstance(payload["source_views"], list)
    assert payload["case_key"] == CASE_KEY


# ---------------------------------------------------------------------------
# 七、与源产品对照（只读参考代码）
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


def test_与源产品对照_共享语义_步骤按序可全量取回():
    """共享语义：源 ``AgentMemory.get_full_steps()`` 与本轮 ``steps_for()``
    都返回**按执行顺序**的全步骤序列。差异项（可覆盖 / 可 reset）单列。"""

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

    source_steps = memory.get_full_steps()
    assert [step["step_number"] for step in source_steps] == [1, 2, 3]

    ledger = StepLedger()
    for index, element in enumerate(("诊断", "培养", "手术")):
        _append(ledger, element=element, step_number=index + 1)
    ours = ledger.steps_for(CASE_KEY)

    assert [entry.step_number for entry in ours] == [1, 2, 3]
    assert [entry.element for entry in ours] == ["诊断", "培养", "手术"]


def test_与源产品对照_差异项_本轮只增不改且无模型字段():
    """差异项单列，不混进「一致」：源产品可覆盖 / 可 reset，且带模型字段；
    本轮账只增不改，且裁掉了模型字段。"""

    module = _source_memory_module()

    # 源产品：steps 是普通列表 —— 可整段清空、可覆盖
    memory = module.AgentMemory(system_prompt="院感监测")
    memory.steps.append(
        module.ActionStep(step_number=1, timing=None, observations="x")  # type: ignore[arg-type]
    )
    memory.steps[0] = module.ActionStep(step_number=9, timing=None, observations="y")  # type: ignore[arg-type]
    memory.reset()
    assert memory.steps == []

    # 本轮：账只增不改
    ledger = StepLedger()
    _append(ledger, verdict=VERDICT_COMPLETE)
    _append(ledger, verdict="missing")
    assert len(ledger) == 2
    assert not hasattr(ledger, "reset")

    # 本轮裁掉模型字段
    entry = ledger.entries[0]
    assert not hasattr(entry, "model_output")
    assert not hasattr(entry, "token_usage")
    assert not hasattr(entry, "model_input_messages")


def test_与源产品对照_字段裁剪口径一致():
    """源 ``ActionStep`` 的字段里，模型侧字段本轮一律没有；留痕侧字段
    （步骤次序 / 异常）本轮都有。"""

    module = _source_memory_module()
    source_fields = {field.name for field in dataclasses.fields(module.ActionStep)}
    ledger = StepLedger()
    _append(ledger)
    ours = {field.name for field in dataclasses.fields(ledger.entries[0])}

    for dropped in ("model_output", "token_usage", "model_input_messages", "tool_calls"):
        assert dropped in source_fields
        assert dropped not in ours

    # 源产品用 ``timing``（Timing 对象）记耗时，本轮用标量 ``duration_ms``
    for kept in ("step_number", "error"):
        assert kept in source_fields
        assert kept in ours
    assert "timing" in source_fields
    assert "duration_ms" in ours
