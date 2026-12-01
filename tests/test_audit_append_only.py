"""步骤账只增不改的**产出件视角**复核。

**这一层在钉什么**：任务 id 32 钉的是「步骤账 API 只增不改」——从**调用面**
上看，写入口只有追加、没有改写。本文件从**产出件**这一侧再看一遍：账落成
**文件**（JSONL）与**状态库**（SQLite 表）之后，多跑几轮之后，旧的那几行
还在不在？内容有没有被后来的重跑改掉？

这一层非钉不可的原因：**内存里的性质不自动继承到磁盘**。一个 API 只暴露
``append`` 的对象，照样可以在序列化那一步把旧行覆盖掉；一个只暴露
``INSERT`` 的表，照样能被一条 ``UPDATE`` 改掉。所以两个产出件形态各扫一遍：

* **JSONL 落盘件** —— 追加写之后，旧行的**字节**必须一字不差；
* **SQLite 步骤账表** —— 重复写之后，行数只增不减，旧行的 ``verdict`` /
  ``basis_ref`` / ``revision`` / ``updated_at`` 全部不动。

另外把两半接起来：一份**只增不改**的产出件，本身还得是**干净**的 ——
步骤账落盘件要过产出件 PII 扫描器（0 命中）。只增不改的脏账比改掉的干净账
更麻烦：改掉至少能看出被动过，脏账只会一直躺在那儿。

**「只增不减」不是「不许重写」**：口径升版后同一病例重新判定，**追加**一条
新行（``revision`` 递增），旧行**原样留着**——事后才答得出「当时按哪一版
口径判的」。本文件把这条语义也钉死。
"""

from __future__ import annotations

import ast
import datetime as dt
import json
import re
from pathlib import Path

import pytest

from infection_scan.audit import load_denylist, scan_file
from infection_scan.chain.runner import run_chain
from infection_scan.chain.steps import StepLedger, record_chain_result
from infection_scan.ingest.normalize import (
    DIAGNOSIS_VIEW,
    RawCaseContext,
    RawCultureRow,
    normalize_records,
)
from infection_scan.store import Store

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SECRET = "audit-append-only-secret"

#: 合法的脱敏病例主键（HMAC 派生形态）
CASE_A = "0123456789abcdef#1"

RAW_INPATIENT_NO = "<INPATIENT_NO_0001>"


def _record():
    """构造一条脱敏病例记录（上下文里带姓名 / 床号 / 身份证，归一化时剥掉）。"""

    row = RawCultureRow(
        specimen_no="<SPECIMEN_NO_0001>",
        pathogen_name="铜绿假单胞菌",
        specimen_type="痰液",
        drug_name="头孢曲松",
        susceptibility_result="敏感",
        culture_send_date=dt.date(2026, 2, 1),
        culture_report_time=dt.datetime(2026, 2, 3, 9, 0),
        inpatient_no=RAW_INPATIENT_NO,
        inpatient_times=1,
        row_number=2,
    )
    context = RawCaseContext(
        diagnosis=[{"name": "肺部感染", "code": "J15.9", "dept": "0301"}],
        source_views=(DIAGNOSIS_VIEW,),
    )
    result = normalize_records(
        [row],
        case_key_secret=SECRET,
        contexts={(RAW_INPATIENT_NO, 1): context},
    )
    assert result.records, "样例记录未生成"
    return result.records[0]


def _run_once(ledger: StepLedger) -> None:
    """跑一轮判定链并落账（一次完整五要素）。"""

    record_chain_result(ledger, run_chain(_record()))


# ---------------------------------------------------------------------------
# 一、内存账：重跑只增不减
# ---------------------------------------------------------------------------


def test_重跑后条数只增不减():
    """同一份账跑三轮 → 条数只增不减（第一轮 5 步 → 三轮 15 行）。"""

    ledger = StepLedger()
    counts = []
    for _ in range(3):
        _run_once(ledger)
        counts.append(len(ledger))

    assert counts[0] == 5, "一轮判定链应落五要素各一行"
    assert counts == sorted(counts), f"条数必须单调不减：{counts}"
    assert counts[-1] == counts[0] * 3


def test_重跑后旧行内容未被覆盖():
    """重跑之后，第一轮的每一行逐字段与快照相等。"""

    ledger = StepLedger()
    _run_once(ledger)
    snapshot = [dict(row) for row in ledger.rows()]

    _run_once(ledger)

    current = [dict(row) for row in ledger.rows()]
    assert current[: len(snapshot)] == snapshot, "旧行内容被覆盖了"
    assert len(current) == len(snapshot) * 2


def test_同键重判追加新行且旧行原样():
    """口径升版后的重判 = **追加**一条新行（revision 递增），旧行原样留着。"""

    ledger = StepLedger()
    first = ledger.append(
        case_key=CASE_A,
        element="培养",
        verdict="complete",
        basis_ref="WS/T 312—2023 附录 A.2.2@v1",
        source_views=("LIS_培养视图",),
        duration_ms=1.5,
        rule_version="v1",
    )
    ledger.append(
        case_key=CASE_A,
        element="培养",
        verdict="missing",
        basis_ref="WS/T 312—2023 附录 A.2.2@v2",
        source_views=("LIS_培养视图",),
        duration_ms=2.5,
        rule_version="v2",
    )

    assert len(ledger) == 2
    old = ledger.entries[0]
    assert old.verdict == "complete"
    assert old.basis_ref.endswith("@v1")
    assert old.revision == 1
    # 旧行原样（不被后写的重判覆盖）
    assert ledger.entries[0] is not ledger.entries[1]
    assert ledger.entries[0].verdict == "complete"
    # 新行带自己的口径版本
    assert ledger.entries[1].rule_version == "v2"
    assert ledger.entries[1].revision == 1, "不同口径版本各自从第 1 版起算"


def test_同键同版本重写只追加且revision递增():
    """同 (case_key, element, rule_version) 重写 → 只追加，revision 递增。"""

    ledger = StepLedger()
    for _ in range(3):
        ledger.append(
            case_key=CASE_A,
            element="体温",
            verdict="complete",
            basis_ref="WS/T 312—2023 附录 A.2.2@v2",
            source_views=("护理_体温视图",),
            duration_ms=0.5,
            rule_version="v2",
        )

    assert len(ledger) == 3
    assert [entry.revision for entry in ledger.entries] == [1, 2, 3]
    assert [entry.verdict for entry in ledger.entries] == ["complete"] * 3


# ---------------------------------------------------------------------------
# 二、JSONL 落盘件：追加写，旧行字节不变
# ---------------------------------------------------------------------------


def test_落盘件多次重跑后旧行字节不变(tmp_path):
    """JSONL 落盘件重跑三轮 → 前两轮的字节一字不差。"""

    path = tmp_path / "steps.jsonl"
    snapshots = []
    for _ in range(3):
        # 真实路径：先把已落盘的账读回来，再跑一轮追加进去
        ledger = StepLedger.load_jsonl(path) if path.exists() else StepLedger()
        _run_once(ledger)
        ledger.append_jsonl(path)
        snapshots.append(path.read_text(encoding="utf-8"))

    # 每次落盘都是在上一次的文件上追加
    assert snapshots[1].startswith(snapshots[0])
    assert snapshots[2].startswith(snapshots[1])
    assert len(snapshots[2]) > len(snapshots[1]) > len(snapshots[0])

    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 15, "三轮各五行，追加后共十五行"
    for line in lines:
        payload = json.loads(line)
        assert payload["case_key"], "落盘行必须有病例主键"


def test_落盘件旧行不被同键重写覆盖(tmp_path):
    """同键重判只**追加**新行，旧行字节不动（口径升版后旧结论原样留着）。"""

    path = tmp_path / "steps.jsonl"
    ledger = StepLedger()
    _run_once(ledger)
    ledger.append_jsonl(path)
    first_bytes = path.read_bytes()

    # 读回旧账 → 同键重判（口径 v1 → v2）→ 追加落盘
    reloaded = StepLedger.load_jsonl(path)
    reloaded.append(
        case_key=CASE_A,
        element="培养",
        verdict="missing",
        basis_ref="WS/T 312—2023 附录 A.2.2@v2",
        source_views=("LIS_培养视图",),
        duration_ms=2.0,
        rule_version="v2",
    )
    reloaded.append_jsonl(path)

    after = path.read_bytes()
    assert after.startswith(first_bytes), "追加写覆盖了旧字节"
    assert len(after) > len(first_bytes)
    # 旧行仍可读回，且内容未被改写
    rows = StepLedger.load_jsonl(path).rows()
    assert len(rows) == 6
    assert rows[0]["verdict"] == "complete"


def test_落盘件行数只增不减(tmp_path):
    """反复重跑 → 文件行数单调不减（5 → 10 → 15）。"""

    path = tmp_path / "steps.jsonl"
    counts = []
    for _ in range(3):
        ledger = StepLedger.load_jsonl(path) if path.exists() else StepLedger()
        _run_once(ledger)
        ledger.append_jsonl(path)
        counts.append(len(path.read_text(encoding="utf-8").splitlines()))

    assert counts == [5, 10, 15]
    assert counts == sorted(counts)


# ---------------------------------------------------------------------------
# 三、状态库步骤账表：只增不改
# ---------------------------------------------------------------------------


@pytest.fixture()
def store(tmp_path: Path):
    instance = Store(tmp_path / "state.sqlite3")
    yield instance
    instance.close()


def _step_payload(case_key: str = CASE_A, **overrides) -> dict:
    payload = {
        "case_key": case_key,
        "period": "2026-02",
        "element": "培养",
        "verdict": "complete",
        "basis_ref": "WS/T 312—2023 附录 A.2.2@v2",
        "source_views": ("LIS_培养视图",),
        "duration_ms": 1.25,
        "rule_version": "v2",
        "step_number": 2,
        "revision": 1,
    }
    payload.update(overrides)
    return payload


def test_状态库步骤账行数只增不减(store):
    """同一病例反复写步骤 → 表里行数只增不减。"""

    counts = []
    for index in range(4):
        store.append_verdict_step(_step_payload(revision=index + 1))
        counts.append(store.count_verdict_steps())

    assert counts == [1, 2, 3, 4]
    assert counts == sorted(counts)


def test_状态库旧行未被后写覆盖(store):
    """后写的行不改动先前那几行（verdict / basis_ref / updated_at 全不动）。"""

    store.append_verdict_step(_step_payload(verdict="complete", revision=1))
    before = store.verdict_steps_for(CASE_A)
    assert len(before) == 1
    snapshot = dict(before[0])

    store.append_verdict_step(_step_payload(verdict="missing", revision=2))

    after = store.verdict_steps_for(CASE_A)
    assert len(after) == 2
    assert after[0] == snapshot, "旧行被后写的行改动了"
    assert after[0]["verdict"] == "complete"
    assert after[1]["verdict"] == "missing"
    assert after[1]["revision"] == 2


def test_状态库按口径版本分区取回各自完整(store):
    """两个口径版本各写各的，取回时互不覆盖（历史版本仍在）。"""

    store.append_verdict_step(_step_payload(rule_version="v1", revision=1))
    store.append_verdict_step(_step_payload(rule_version="v2", revision=1))

    v1 = store.verdict_steps_for(CASE_A, rule_version="v1")
    v2 = store.verdict_steps_for(CASE_A, rule_version="v2")
    assert len(v1) == 1 and len(v2) == 1
    assert v1[0]["rule_version"] == "v1"
    assert v2[0]["rule_version"] == "v2"


def test_状态库没有改写步骤账的入口():
    """状态库对步骤账表**只开 INSERT**，没有 UPDATE / DELETE。"""

    source = (PROJECT_ROOT / "src" / "infection_scan" / "store.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    statements: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr in {"execute", "executemany"}:
                for arg in node.args:
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        statements.append(arg.value.upper())
            elif isinstance(func, ast.Name) and func.id == "execute":
                for arg in node.args:
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        statements.append(arg.value.upper())

    mutating = [
        text
        for text in statements
        if "VERDICT_STEPS" in text and re.search(r"\b(UPDATE|DELETE)\b", text)
    ]
    assert mutating == [], f"步骤账表出现了改写语句：{mutating}"


# ---------------------------------------------------------------------------
# 四、两半接起来：只增不改的产出件还得是干净的
# ---------------------------------------------------------------------------


def test_只增不改的落盘件过PII扫描(tmp_path):
    """步骤账落盘件追加三轮后，PII 扫描器零命中。"""

    path = tmp_path / "steps.jsonl"
    for _ in range(3):
        ledger = StepLedger()
        _run_once(ledger)
        ledger.append_jsonl(path)

    findings = scan_file(path, load_denylist(), root=tmp_path)
    assert findings == [], [f.message for f in findings]


def test_落盘件里没有原始住院号(tmp_path):
    """落盘件只有 HMAC 派生的主键，原始住院号一个字节都不留。"""

    path = tmp_path / "steps.jsonl"
    ledger = StepLedger()
    _run_once(ledger)
    ledger.append_jsonl(path)

    blob = path.read_text(encoding="utf-8")
    assert RAW_INPATIENT_NO not in blob
    assert "姓名" not in blob
    assert "床号" not in blob
    assert "身份证" not in blob
