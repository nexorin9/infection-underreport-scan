"""数据集隔离断言：**判定回归只读 `tests/gold/`，压力集绝不参与准确率**。

**为什么要有这个文件**：一句「压力集不参与准确率统计」写在文档里，三个月后没人
会记得；等有人真的拿压力集算了一次 precision 并写进周报，错误就已经流到业务侧
了。所以这条纪律必须**机器断言**：任何人想在压力集上算准确率，CI 直接红。

**本文件断言的四件事**

1. **金标准里没有压力集的影子**：夹具不得出现 `STRESS-` 编号 / `压力集` 来源；
   金标准目录里不得出现压力集文件。
2. **压力集过不了金标准校验器**：压力集的行缺标注字段，校验器必须判它不合格
   —— 这从结构上证明「压力集不是金标准」，而不是靠文档声明。
3. **测试代码里不得用压力集算准确率**：AST 扫描全部测试模块，任何「引用了
   stress 路径 **且** 断言了准确率类指标」的测试函数 → 直接判失败。
4. **两套语料物理分开**：住院号 / 标本号集合无交集；压力集的文件名与 README
   都带「不参与通过判定」标记。

**本文件自身豁免**：扫描器要读测试代码的源码，必然同时出现 `stress` 与
`precision` 字样，所以本模块不参与第 3 条的自扫描（豁免写死在代码里，不靠
「我记得跳过」）。
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from infection_scan import gold

PROJECT_ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = PROJECT_ROOT / "tests"
GOLD_DIR = TESTS_DIR / "gold"
STRESS_DIR = TESTS_DIR / "stress"
FIXTURES_DIR = TESTS_DIR / "fixtures"
SCRIPTS_DIR = PROJECT_ROOT / "scripts"

#: 本模块是扫描器自身，豁免自扫描
SELF_MODULE = Path(__file__).name

#: 「准确率类指标」字面量：出现这些说明该测试在谈判得准不准
METRIC_TOKENS = (
    "precision",
    "recall",
    "accuracy",
    "f1",
    "confusion",
    "gold_matrix",
    "混淆矩阵",
    "拒判率",
    "准确率",
    "召回率",
)

#: 压力集必须带的标记（文件名与 README 都要有）
STRESS_MARKER = "不参与通过判定"


# ---------------------------------------------------------------------------
# 一、金标准里没有压力集的影子
# ---------------------------------------------------------------------------


def test_gold_fixture_contains_no_stress_rows() -> None:
    """夹具正文不得出现压力集编号或压力集来源。"""

    text = (GOLD_DIR / "cases.jsonl").read_text(encoding="utf-8")
    assert "STRESS-" not in text, "金标准夹具里出现了压力集编号"
    assert "压力集" not in text, "金标准夹具里出现了压力集来源"

    for row in gold.load_cases(GOLD_DIR / "cases.jsonl"):
        assert "stress" not in row["source_ref"].lower(), row["case_id"]
        assert "压力集" not in row["source_ref"], row["case_id"]


def test_gold_directory_holds_no_stress_artifacts() -> None:
    """金标准目录里不得出现压力集文件（物理隔离）。"""

    names = [p.name for p in GOLD_DIR.iterdir() if p.is_file()]
    for name in names:
        assert "stress" not in name.lower(), f"金标准目录里出现压力集文件：{name}"
        assert "压力集" not in name, f"金标准目录里出现压力集文件：{name}"


def test_validator_rejects_stress_rows() -> None:
    """压力集的行**过不了**金标准校验器 —— 结构上证明它不是金标准。"""

    schema = gold.load_schema(GOLD_DIR / "schema.json")
    stress_file = STRESS_DIR / "压力集_200例_不参与通过判定.jsonl"
    assert stress_file.exists(), f"压力集文件缺失：{stress_file}"

    checked = 0
    for line in stress_file.read_text(encoding="utf-8").splitlines()[:20]:
        if not line.strip():
            continue
        row = json.loads(line)
        issues = gold.validate_case(row, schema)
        assert issues, "压力集的行竟然通过了金标准校验器 —— 校验器分不清两套数据集"
        codes = {issue.code for issue in issues}
        assert "E_SCHEMA_MISSING_FIELD" in codes, f"压力集行应因缺标注字段而不合规：{codes}"
        checked += 1
    assert checked >= 20, f"抽查的压力集行数过少：{checked}"


def test_fixture_examples_are_not_gold_cases() -> None:
    """校验器自测样例留在 tests/fixtures/，不占金标准的名额。"""

    examples = FIXTURES_DIR / "gold_schema_examples.jsonl"
    assert examples.exists(), "校验器自测样例缺失"
    assert not (GOLD_DIR / "gold_schema_examples.jsonl").exists(), (
        "校验器自测样例必须留在 tests/fixtures/，不得混进金标准目录"
    )
    gold_ids = {row["case_id"] for row in gold.load_cases(GOLD_DIR / "cases.jsonl")}
    for line in examples.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        assert row.get("case_id") not in gold_ids, "自测样例与金标准用例重号"


# ---------------------------------------------------------------------------
# 二、测试代码不得用压力集算准确率
# ---------------------------------------------------------------------------


def _module_tokens(tree: ast.Module) -> set[str]:
    """收集模块里出现的字符串字面量与标识符名。"""

    tokens: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            tokens.add(node.value)
        elif isinstance(node, ast.Name):
            tokens.add(node.id)
        elif isinstance(node, ast.Attribute):
            tokens.add(node.attr)
    return tokens


def _test_functions(tree: ast.Module) -> list[ast.FunctionDef]:
    return [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name.startswith("test_")
    ]


def _scan_violations(paths: list[Path]) -> list[str]:
    """在给定测试模块里找「引用压力集 + 断言准确率类指标」的测试函数。"""

    violations: list[str] = []
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for func in _test_functions(tree):
            tokens = _module_tokens(func)
            joined = " ".join(tokens).lower()
            mentions_stress = "stress" in joined or "压力集" in joined
            mentions_metric = any(token.lower() in joined for token in METRIC_TOKENS)
            if mentions_stress and mentions_metric:
                violations.append(f"{path.name}::{func.name}")
    return violations


def test_no_test_uses_stress_set_for_accuracy_metrics() -> None:
    """扫描全部测试模块：引用 stress **且** 断言准确率类指标 → 判失败。"""

    paths = [p for p in sorted(TESTS_DIR.rglob("test_*.py")) if p.name != SELF_MODULE]
    violations = _scan_violations(paths)
    assert not violations, (
        "以下测试引用了压力集并涉及准确率类指标（压力集不参与通过判定）："
        + "、".join(violations)
    )


def test_scanner_catches_a_synthetic_violation(tmp_path) -> None:
    """扫描器本身要能抓到违规 —— 防「恒真扫描器」。"""

    offender = tmp_path / "test_offender.py"
    offender.write_text(
        "def test_violation():\n"
        "    path = 'tests/stress/压力集_200例_不参与通过判定.jsonl'\n"
        "    assert precision >= 0.9\n",
        encoding="utf-8",
    )
    assert _scan_violations([offender]), "扫描器没抓到合成违规 —— 扫描器恒真"

    innocent = tmp_path / "test_innocent.py"
    innocent.write_text(
        "def test_ok():\n"
        "    path = 'tests/gold/cases.jsonl'\n"
        "    assert precision >= 0.9\n",
        encoding="utf-8",
    )
    assert not _scan_violations([innocent]), "扫描器把合规用例误判成违规"


def test_metric_scripts_read_only_the_gold_directory() -> None:
    """评测 / 基准脚本若已存在，其源码不得引用压力集。"""

    candidates = sorted(SCRIPTS_DIR.glob("eval_*.py")) + sorted(SCRIPTS_DIR.glob("bench_*.py"))
    if not candidates:
        pytest.skip("评测脚本尚未落盘（判定内核在 id 20 落盘）；脚本落盘后本断言自动生效")
    for path in candidates:
        text = path.read_text(encoding="utf-8")
        assert "tests/stress" not in text, f"{path.name} 引用了压力集路径"
        assert "压力集" not in text, f"{path.name} 引用了压力集"


# ---------------------------------------------------------------------------
# 三、两套语料物理分开 + 标记齐全
# ---------------------------------------------------------------------------


def _inpatient_numbers(rows: list[dict]) -> set[str]:
    return {str(row["input"].get("inpatient_no")) for row in rows}


def _specimen_numbers(rows: list[dict]) -> set[str]:
    return {str(row["input"].get("specimen_no")) for row in rows}


def test_stress_and_gold_datasets_are_disjoint() -> None:
    """压力集与金标准的住院号 / 标本号集合不得有交集。"""

    stress_file = STRESS_DIR / "压力集_200例_不参与通过判定.jsonl"
    stress_rows = [
        json.loads(line)
        for line in stress_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    gold_rows = gold.load_cases(GOLD_DIR / "cases.jsonl")

    assert len(stress_rows) >= 200, f"压力集规模不足：{len(stress_rows)}"
    assert _inpatient_numbers(stress_rows) & _inpatient_numbers(gold_rows) == set(), (
        "压力集与金标准出现了相同住院号，两套数据集被污染"
    )
    assert _specimen_numbers(stress_rows) & _specimen_numbers(gold_rows) == set(), (
        "压力集与金标准出现了相同标本号，两套数据集被污染"
    )


def test_stress_artifacts_are_marked_not_for_pass_fail() -> None:
    """压力集的文件名与 README 都必须带「不参与通过判定」标记。"""

    data_files = [p for p in STRESS_DIR.iterdir() if p.is_file() and p.suffix in {".jsonl", ".xlsx"}]
    assert data_files, "压力集目录里没有数据文件"
    for path in data_files:
        assert STRESS_MARKER in path.name, f"压力集文件名缺少「{STRESS_MARKER}」标记：{path.name}"

    readme = (STRESS_DIR / "README.md").read_text(encoding="utf-8")
    assert STRESS_MARKER in readme, "压力集 README 缺少「不参与通过判定」标记"
    assert "tests/gold/" in readme, "压力集 README 必须写清判定回归只读金标准"


def test_stress_rows_carry_no_verdict_labels() -> None:
    """压力集不得携带任何判定标签（它是输入语料，不是标注集）。"""

    stress_file = STRESS_DIR / "压力集_200例_不参与通过判定.jsonl"
    label_keys = set(gold.load_schema(GOLD_DIR / "schema.json")["input_rules"]["forbidden_label_keys"])
    for line in stress_file.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        payload = json.loads(line)["input"]
        assert not (label_keys & set(payload)), "压力集输入里出现了判定标签键"
