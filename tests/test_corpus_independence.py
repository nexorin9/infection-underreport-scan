"""语料生成器与判定内核的独立性 —— 「不构成自证循环」的结构性保证。

背景
----
金标准夹具的标签必须来自「人读 WS/T 312—2023 条款逐例判定」，而不是判定内核
自己吐出来的结果 —— 否则就是自己给自己判卷。本测试用**静态分析 + 产物内容**
两条口径把这条纪律钉死：

1. 生成器源码**不 import 任何 ``infection_scan`` 模块**（连判定内核、归一化层
   都不 import），因此它在结构上不可能看到判定结论；
2. 生成器源码里**不出现**四值结论词与依据字段名；
3. 生成的病例事实 ``input`` 里**只有事实键**，不含任何标签键（``verdict`` /
   ``expected_basis`` / …），且键集合被金标准 schema 的白名单覆盖；
4. 语料文件**不含姓名 / 床号 / 身份证**等可识别明细。

第 4 条在本轮用本地断言实现；任务 id 43 会把它收敛到共用的
``tests/fixtures/pii_denylist.json`` 黑名单上。
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

from openpyxl import load_workbook

PROJECT_ROOT = Path(__file__).resolve().parents[1]
GEN_SCRIPT = PROJECT_ROOT / "scripts" / "gen_corpus.py"
GOLD_SCHEMA = PROJECT_ROOT / "tests" / "gold" / "schema.json"

#: 判定结论四值与依据字段名 —— 生成器里一个都不该出现
VERDICT_WORDS = ("complete", "conflict", "undetermined", "basis_ref", "expected_verdict",
                 "expected_basis", "expected_missing_elements")

#: 可识别明细字段名（语料里一律不得出现）
PII_FIELD_NAMES = ("姓名", "患者姓名", "床号", "身份证", "身份证号", "门诊号", "手机号")

#: 值形态：18 位身份证样式 / 11 位手机号样式
PII_VALUE_PATTERNS = (re.compile(r"\b\d{17}[\dXx]\b"), re.compile(r"\b1[3-9]\d{9}\b"))


def _imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            modules.add(("." * node.level + base) if node.level else base)
    return modules


def test_generator_does_not_import_product_package() -> None:
    """生成器不得 import 任何 infection_scan 模块（含判定内核与归一化层）。"""

    imports = _imported_modules(GEN_SCRIPT)
    offenders = sorted(m for m in imports if m.startswith("infection_scan"))
    assert offenders == [], f"语料生成器不得依赖产品包，实际 import 了：{offenders}"
    assert "infection_scan" not in "\n".join(sorted(imports))


def test_generator_source_has_no_verdict_vocabulary() -> None:
    """生成器源码里不出现四值结论词与依据字段名。"""

    source = GEN_SCRIPT.read_text(encoding="utf-8")
    hits = [word for word in VERDICT_WORDS if word in source]
    assert hits == [], f"生成器源码出现判定结论词：{hits}"


def test_generator_imports_are_stdlib_and_openpyxl_only() -> None:
    """生成器只依赖标准库 + openpyxl —— 不引判定/数据库/网络类依赖。"""

    imports = _imported_modules(GEN_SCRIPT)
    allowed_prefixes = (
        "argparse", "csv", "datetime", "hashlib", "hmac", "json", "random", "re",
        "socket", "sys", "zipfile", "dataclasses", "pathlib", "typing", "openpyxl",
        "__future__",
    )
    unexpected = sorted(
        m for m in imports
        if m and not m.startswith(allowed_prefixes)
    )
    assert unexpected == [], f"生成器出现未预期依赖：{unexpected}"


def test_case_facts_carry_no_label_keys(generated_corpus) -> None:
    """病例事实只含事实键，不含任何判定标签键。"""

    out_root, _manifest = generated_corpus
    facts_path = out_root / "tests" / "samples" / "语料_病例事实.jsonl"
    lines = facts_path.read_text(encoding="utf-8").splitlines()
    assert lines, "病例事实文件为空"

    schema = json.loads(GOLD_SCHEMA.read_text(encoding="utf-8"))
    allowed = set(schema["input_rules"]["allowed_keys"])
    forbidden_labels = set(schema["input_rules"]["forbidden_label_keys"])

    for line in lines:
        record = json.loads(line)
        payload = record["input"]
        assert set(payload) <= allowed, f"input 含白名单外的键：{sorted(set(payload) - allowed)}"
        assert not (set(payload) & forbidden_labels), "input 携带判定标签键"
        # 标签不得藏在噪声标签之外的地方
        for key in ("verdict", "basis_ref", "expected_basis", "expected_missing_elements"):
            assert key not in record, f"记录顶层出现标签键：{key}"


def test_placeholder_inpatient_numbers_are_irreversible(generated_corpus) -> None:
    """住院号一律是不可逆占位串。"""

    out_root, _manifest = generated_corpus
    facts_path = out_root / "tests" / "samples" / "语料_病例事实.jsonl"
    pattern = re.compile(r"^<[A-Z0-9_]+>$")
    for line in facts_path.read_text(encoding="utf-8").splitlines():
        record = json.loads(line)
        assert pattern.match(record["input"]["inpatient_no"]), record["input"]["inpatient_no"]


def test_corpus_files_carry_no_pii(generated_corpus) -> None:
    """语料文件不含姓名 / 床号 / 身份证等可识别明细（字段名与值形态两种口径）。

    只扫**数据文件**；``README.md`` 是说明文档，正文里会解释「不含姓名 / 床号 /
    身份证」，那是文档而不是数据。
    """

    out_root, _manifest = generated_corpus
    samples_dir = out_root / "tests" / "samples"
    stress_dir = out_root / "tests" / "stress"

    text_files = [
        path
        for path in list(samples_dir.rglob("*")) + list(stress_dir.rglob("*"))
        if path.is_file() and path.suffix in {".csv", ".jsonl", ".json", ".xls"}
    ]
    assert text_files, "未找到文本语料文件"

    for path in text_files:
        raw = path.read_bytes()
        for encoding in ("utf-8-sig", "gb18030"):
            try:
                text = raw.decode(encoding)
            except UnicodeDecodeError:
                continue
            for name in PII_FIELD_NAMES:
                assert name not in text, f"{path.name} 含可识别明细字段名：{name}"
            for pattern in PII_VALUE_PATTERNS:
                assert not pattern.search(text), f"{path.name} 含疑似可识别明细取值"
            break

    for path in list(samples_dir.rglob("*.xlsx")) + list(stress_dir.rglob("*.xlsx")):
        workbook = load_workbook(path, data_only=True)
        try:
            for sheet in workbook.worksheets:
                for row in sheet.iter_rows(values_only=True):
                    for value in row:
                        if value is None:
                            continue
                        text = str(value)
                        for name in PII_FIELD_NAMES:
                            assert name not in text, f"{path.name} 含可识别明细字段名：{name}"
                        for pattern in PII_VALUE_PATTERNS:
                            assert not pattern.search(text), f"{path.name} 含疑似可识别明细取值"
        finally:
            workbook.close()


def test_generator_does_not_read_rule_table_or_gold_fixtures() -> None:
    """生成器不得读取口径规则表或金标准夹具（否则标签会从标注侧回流）。

    查的是**读文件的实参**，不是源码文本 —— 文档里说明「压力集不参与通过判定」
    之类的字样不算引用。
    """

    tree = ast.parse(GEN_SCRIPT.read_text(encoding="utf-8"))
    readers = {"open", "read_text", "read_bytes", "load_workbook", "readlines"}
    offenders: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        if name not in readers:
            continue
        for arg in node.args:
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                lowered = arg.value.lower()
                if "gold" in lowered or "rules" in lowered or "cases.jsonl" in lowered:
                    offenders.append(f"{name}({arg.value!r})")
    assert offenders == [], f"生成器读取了判定/标注侧文件：{offenders}"
