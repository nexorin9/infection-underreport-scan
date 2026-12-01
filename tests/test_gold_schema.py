"""金标准夹具的 schema 口径与校验器自检。

**分工（别搞混）**

* 本任务（id 4）落「口径与校验」：机读 schema、标注指南、仲裁规程、校验器实现。
* 夹具本体（≥50 例、负样本 ≥50%）由 id 18 / id 19 落库。

因此本文件的断言分两类：

* **现在就跑**：schema 与代码常量一致；校验器对合法行放行、对每类非法行判出
  对应错误码（**防止校验器恒真**）；已落库的行逐行合规；指南与仲裁规程把
  门槛、纪律、替换条件写全。
* **随夹具落库自动生效**：规模与负样本占比门槛。夹具尚未落库时以 pending 形式
  跳过，跳过原因写明由谁负责——**不静默通过，也不假通过**。

**id 18 起新增的一节（第五节）**：首批夹具的**规模门槛（≥60 例 / 负样本 ≥60%）**
与**来源可核性**——语料原文行必须逐字等于 id 17 的病例事实，边界变体行必须
逐字段只差声明的那一个字段，且改动原因写在 `notes` 里；分歧条目必须在
`annotations.md` 留痕。这些断言是「标注是真的由人做的」的结构性证据。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from infection_scan import gold

PROJECT_ROOT = Path(__file__).resolve().parents[1]
GOLD_DIR = PROJECT_ROOT / "tests" / "gold"
GUIDE_PATH = GOLD_DIR / "README.md"
ANNOTATIONS_PATH = GOLD_DIR / "annotations.md"
EXAMPLES_PATH = PROJECT_ROOT / "tests" / "fixtures" / "gold_schema_examples.jsonl"
CORPUS_FACTS_PATH = PROJECT_ROOT / "tests" / "samples" / "语料_病例事实.jsonl"

#: 附录 A.2.1 切口类型 4 值域（原文：清洁切口、清洁－污染切口、污染切口、感染切口）
INCISION_TYPES = ("清洁切口", "清洁－污染切口", "污染切口", "感染切口")

SCHEMA = gold.load_schema()
FIELDS = {spec["name"]: spec for spec in SCHEMA["fields"]}

#: 任务要求的最小字段集（每条用例至少含这些）
MANDATORY_FIELDS = (
    "case_id",
    "input",
    "expected_verdict",
    "expected_basis",
    "is_negative",
    "expected_missing_elements",
    "annotator_a",
    "annotator_b",
    "arbiter",
)


def _load_examples() -> list[dict]:
    rows: list[dict] = []
    with EXAMPLES_PATH.open(encoding="utf-8") as handle:
        for line in handle:
            text = line.strip()
            if text:
                rows.append(json.loads(text))
    return rows


EXAMPLES = _load_examples()
VALID_EXAMPLES = [e for e in EXAMPLES if e["expect"] == "valid"]
INVALID_EXAMPLES = [e for e in EXAMPLES if e["expect"] == "invalid"]


def _load_gold_rows() -> list[dict]:
    """读夹具本体；尚未落库时以 pending 跳过（跳过原因写明责任任务）。"""

    rows = gold.load_cases(GOLD_DIR / "cases.jsonl")
    if not rows:
        pytest.skip(
            "金标准夹具本体尚未落库（由 id 18 / id 19 落库）；"
            "本任务只落 schema、标注指南、仲裁规程与校验器"
        )
    return rows


# ---------------------------------------------------------------------------
# 一、schema 口径本身
# ---------------------------------------------------------------------------


def test_schema_declares_every_mandatory_field() -> None:
    """任务要求的 9 个字段必须都在 schema 里，且都是必填。"""

    for name in MANDATORY_FIELDS:
        assert name in FIELDS, f"schema 缺少字段：{name}"
        assert FIELDS[name].get("required") is True, f"字段必须是必填：{name}"


def test_schema_thresholds_meet_spec() -> None:
    """规模门槛：硬门槛 ≥50 例 / 负样本 ≥50%，落库目标 60 例 / 60%。"""

    thresholds = SCHEMA["thresholds"]
    assert thresholds["min_cases"] >= 50
    assert thresholds["min_negative_ratio"] >= 0.5
    assert thresholds["target_cases"] >= 60
    assert thresholds["target_negative_ratio"] >= 0.6
    assert thresholds["target_cases"] >= thresholds["min_cases"]
    assert thresholds["target_negative_ratio"] >= thresholds["min_negative_ratio"]


def test_schema_enums_match_module_constants() -> None:
    """schema 的取值域与代码常量必须同源，否则校验器与文档会各说各话。"""

    assert FIELDS["expected_verdict"]["enum"] == list(gold.VERDICT_VALUES)
    assert FIELDS["element"]["enum"] == list(gold.ELEMENTS)
    schema_categories = set(FIELDS["negative_category"]["enum"]) - {""}
    assert schema_categories == set(gold.NEGATIVE_CATEGORIES)


def test_schema_declares_input_rules() -> None:
    """输入侧纪律：禁可识别字段、禁携带标签、住院号必须是占位串。"""

    rules = SCHEMA["input_rules"]
    assert "姓名" in rules["forbidden_keys"]
    assert "床号" in rules["forbidden_keys"]
    assert "身份证" in rules["forbidden_keys"]
    assert "verdict" in rules["forbidden_label_keys"]
    assert "expected_basis" in rules["forbidden_label_keys"]
    assert "inpatient_no" in rules["placeholder_fields"]
    assert "case_key" not in rules["allowed_keys"], "case_key 由评测时派生，不落进 input"


# ---------------------------------------------------------------------------
# 二、校验器自证（证明校验器不是恒真）
# ---------------------------------------------------------------------------


def test_examples_cover_valid_and_invalid() -> None:
    """自测样例本身要有足够覆盖面，否则「校验器有效」无从谈起。"""

    assert len(VALID_EXAMPLES) >= 2
    assert len(INVALID_EXAMPLES) >= 10
    codes = {e["code"] for e in INVALID_EXAMPLES}
    assert {"E_SCHEMA_MISSING_FIELD", "E_SCHEMA_TYPE", "E_SCHEMA_ENUM"} <= codes
    assert {"E_SCHEMA_PATTERN", "E_SCHEMA_SAME_ANNOTATOR"} <= codes
    assert {"E_SCHEMA_ARBITER_REQUIRED", "E_SCHEMA_NEGATIVE_CATEGORY_MISMATCH"} <= codes
    assert {"E_SCHEMA_VERDICT_MISMATCH", "E_SCHEMA_PII_FIELD"} <= codes
    assert {"E_SCHEMA_LABEL_IN_INPUT", "E_SCHEMA_PLACEHOLDER"} <= codes


@pytest.mark.parametrize(
    "example", VALID_EXAMPLES, ids=[e["row"]["case_id"] for e in VALID_EXAMPLES]
)
def test_validator_accepts_valid_example_rows(example: dict) -> None:
    """合法行必须零问题。"""

    issues = gold.validate_case(example["row"], SCHEMA)
    assert issues == [], "合法行被误判：" + "；".join(i.as_text() for i in issues)


@pytest.mark.parametrize(
    "example", INVALID_EXAMPLES, ids=[e["row"]["case_id"] for e in INVALID_EXAMPLES]
)
def test_validator_rejects_broken_example_rows(example: dict) -> None:
    """每类非法行必须被判出对应错误码——校验器不是摆设。"""

    issues = gold.validate_case(example["row"], SCHEMA)
    codes = {issue.code for issue in issues}
    assert example["code"] in codes, (
        f"期望错误码 {example['code']}，实际：{sorted(codes)}"
    )


def test_validator_detects_duplicate_case_ids() -> None:
    """R7：编号必须唯一。"""

    row = dict(VALID_EXAMPLES[0]["row"])
    issues = gold.validate_dataset([row, dict(row)], SCHEMA)
    assert "E_SCHEMA_DUPLICATE_ID" in {issue.code for issue in issues}


# ---------------------------------------------------------------------------
# 三、已落库行的合规性（夹具落库后自动生效）
# ---------------------------------------------------------------------------


def test_cases_file_is_parseable_line_by_line() -> None:
    """cases.jsonl 逐行可解析，且每行都是 JSON 对象。"""

    for lineno, row in gold.iter_cases(GOLD_DIR / "cases.jsonl"):
        assert isinstance(row, dict), f"第 {lineno} 行不是 JSON 对象"


def test_present_rows_conform_to_schema() -> None:
    """已落库的行逐条过 schema；空夹具时以 pending 跳过。"""

    rows = _load_gold_rows()
    issues = gold.validate_dataset(rows, SCHEMA)
    assert issues == [], "夹具存在不合规行：" + "；".join(i.as_text() for i in issues[:20])


def test_present_rows_have_basis_and_boolean_negative() -> None:
    """每条 expected_basis 非空且能匹配条款号格式；is_negative 必须是布尔。"""

    rows = _load_gold_rows()
    pattern = FIELDS["expected_basis"]["pattern"]
    for row in rows:
        basis = row.get("expected_basis", "")
        assert basis, "expected_basis 不得为空"
        assert re.fullmatch(pattern, basis), f"依据条款号格式不合规：{basis}"
        assert isinstance(row.get("is_negative"), bool)


def test_present_rows_have_distinct_annotators() -> None:
    """双标纪律：两名标注人不得是同一人。"""

    rows = _load_gold_rows()
    for row in rows:
        assert row["annotator_a"] != row["annotator_b"], row.get("case_id")


def test_gold_dataset_carries_no_raw_identifier_values() -> None:
    """夹具正文不得出现身份证/手机号样式的长数字串。"""

    text = (GOLD_DIR / "cases.jsonl").read_text(encoding="utf-8")
    assert not re.search(r"\d{17}[\dXx]", text), "夹具出现身份证样式字符串"
    assert not re.search(r"(?<!\d)1[3-9]\d{9}(?!\d)", text), "夹具出现手机号样式字符串"


def test_gold_dataset_is_separate_from_stress_dataset() -> None:
    """金标准与压力集物理分开；压力集只做鲁棒性，不参与通过判定。"""

    names = [p.name for p in GOLD_DIR.iterdir() if p.is_file()]
    assert not any("stress" in name for name in names), "金标准目录里出现压力集文件"
    text = (GOLD_DIR / "cases.jsonl").read_text(encoding="utf-8")
    assert "stress" not in text
    assert not (PROJECT_ROOT / "tests" / "gold" / "gold_schema_examples.jsonl").exists(), (
        "校验器自测样例必须留在 tests/fixtures/，不得混进金标准目录"
    )


# ---------------------------------------------------------------------------
# 四、规模与构成门槛（随夹具落库自动生效）
# ---------------------------------------------------------------------------


def test_gold_meets_minimum_case_count() -> None:
    """金标准总条数须达硬门槛。"""

    rows = _load_gold_rows()
    minimum = SCHEMA["thresholds"]["min_cases"]
    assert len(rows) >= minimum, f"金标准仅 {len(rows)} 例，门槛 {minimum} 例"


def test_negative_ratio_meets_threshold() -> None:
    """负样本占比须达硬门槛。"""

    rows = _load_gold_rows()
    stats = gold.summarize(rows)
    minimum = SCHEMA["thresholds"]["min_negative_ratio"]
    assert stats["negative_ratio"] >= minimum, (
        f"负样本占比 {stats['negative_ratio']:.2%}，门槛 {minimum:.0%}"
    )


def test_negative_categories_are_actually_used() -> None:
    """负样本必须落到具体分类码，不能全挤在一个桶里。"""

    rows = _load_gold_rows()
    stats = gold.summarize(rows)
    used = set(stats["by_negative_category"]) - {"未分类"}
    assert len(used) >= 5, f"负样本分类覆盖不足：{sorted(used)}"
    assert used <= set(gold.NEGATIVE_CATEGORIES)


# ---------------------------------------------------------------------------
# 五、口径文档（指南 / 仲裁规程）
# ---------------------------------------------------------------------------


def test_guide_documents_every_negative_category() -> None:
    """标注指南必须逐条写清每个负样本分类码。"""

    guide = GUIDE_PATH.read_text(encoding="utf-8")
    for code in gold.NEGATIVE_CATEGORIES:
        assert code in guide, f"标注指南缺少负样本分类：{code}"


def test_guide_states_thresholds_and_replacement_conditions() -> None:
    """指南必须写清规模门槛、替换条件与自证循环防线。"""

    guide = GUIDE_PATH.read_text(encoding="utf-8")
    for keyword in ("50", "60", "替换条件", "自证循环", "stress", "负样本"):
        assert keyword in guide, f"标注指南缺少关键内容：{keyword}"


def test_guide_covers_four_value_semantics_and_basis_clauses() -> None:
    """四值口径与依据条款号必须写全（标注人不必回头翻代码）。"""

    guide = GUIDE_PATH.read_text(encoding="utf-8")
    for verdict in gold.VERDICT_VALUES:
        assert verdict in guide, f"标注指南缺少结论口径：{verdict}"
    for clause in ("附录 A.2.1", "附录 A.2.2", "§6.3.5", "§6.2.2"):
        assert clause in guide, f"标注指南缺少依据条款：{clause}"


def test_annotations_protocol_declares_arbitration_rules() -> None:
    """仲裁规程必须写清角色、禁止事项与记录格式。"""

    text = ANNOTATIONS_PATH.read_text(encoding="utf-8")
    for keyword in ("标注人 A", "标注人 B", "仲裁人", "不得投票", "仲裁依据", "分歧类型"):
        assert keyword in text, f"仲裁规程缺少关键内容：{keyword}"


# ---------------------------------------------------------------------------
# 五、首批夹具（id 18）：规模门槛 + 来源可核性 + 口径纪律
# ---------------------------------------------------------------------------


def _load_corpus_facts() -> dict[str, dict]:
    """读 id 17 生成的病例事实（语料原文），键为 corpus_case_id。"""

    facts: dict[str, dict] = {}
    for line in CORPUS_FACTS_PATH.read_text(encoding="utf-8").splitlines():
        if line.strip():
            row = json.loads(line)
            facts[row["corpus_case_id"]] = row["input"]
    return facts


def _split_source_ref(source_ref: str) -> tuple[str, str | None]:
    """``corpus://语料_病例事实.jsonl#CORPUS-0023+变体A`` → (CORPUS-0023, 变体A)。"""

    match = re.fullmatch(r"corpus://语料_病例事实\.jsonl#(CORPUS-\d+)(?:\+(变体[A-Z]))?", source_ref)
    assert match, f"source_ref 不符合语料来源写法：{source_ref}"
    return match.group(1), match.group(2)


def test_batch1_meets_task18_scale_requirements() -> None:
    """任务 id 18 的规模门槛：≥60 例、负样本占比 ≥60%、依据条款号逐条非空且合法。"""

    rows = _load_gold_rows()
    assert len(rows) >= 60, f"首批夹具仅 {len(rows)} 例，任务要求 ≥60 例"
    stats = gold.summarize(rows)
    assert stats["negative_ratio"] >= 0.60, (
        f"负样本占比 {stats['negative_ratio']:.2%}，任务要求 ≥60%"
    )
    pattern = FIELDS["expected_basis"]["pattern"]
    for row in rows:
        basis = row.get("expected_basis", "")
        assert basis and re.fullmatch(pattern, basis), f"依据条款号不合规：{basis}"


def test_batch1_covers_all_elements_and_verdicts() -> None:
    """五个要素与四值结论都要有样本，否则判定内核的某条路径没被考到。"""

    stats = gold.summarize(_load_gold_rows())
    assert set(stats["by_element"]) == set(gold.ELEMENTS), stats["by_element"]
    for verdict in gold.VERDICT_VALUES:
        assert stats["by_verdict"][verdict] >= 1, f"结论 {verdict} 无样本"


def test_batch1_has_the_four_mandated_boundary_categories() -> None:
    """任务 id 18 点名要有的四类边界负样本，各 ≥3 条。"""

    stats = gold.summarize(_load_gold_rows())
    by_category = stats["by_negative_category"]
    for code, minimum in (
        ("NEG-READMIT", 3),          # 同住院号不同住院次数 → 判为两例，不合并
        ("NEG-SUS-EMPTY", 3),        # 药敏整段为空 → undetermined 而非 missing
        ("NEG-UNDECIDABLE", 3),      # 风险因素「无」与「未记录」不可区分 → undetermined
        ("NEG-ENUM-OUT-OF-DOMAIN", 3),  # 切口类型取值不在 4 值枚举内 → conflict
    ):
        assert by_category.get(code, 0) >= minimum, (
            f"{code} 仅 {by_category.get(code, 0)} 条，任务要求 ≥{minimum} 条"
        )


def test_corpus_derived_inputs_match_corpus_verbatim() -> None:
    """语料原文行必须逐字等于 id 17 的病例事实 —— 事实不得被二次编造。"""

    facts = _load_corpus_facts()
    checked = 0
    for row in _load_gold_rows():
        corpus_id, variant = _split_source_ref(row["source_ref"])
        if variant is not None:
            continue
        assert corpus_id in facts, f"来源指向不存在的语料病例：{corpus_id}"
        assert row["input"] == facts[corpus_id], (
            f"{row['case_id']} 的 input 与语料 {corpus_id} 不一致"
        )
        checked += 1
    assert checked >= 40, f"逐字校验的语料原文行过少：{checked}"


def test_variant_rows_change_only_declared_fields_and_document_them() -> None:
    """边界变体行只许改声明的那一个字段，且改动原因必须写在 notes 里。"""

    facts = _load_corpus_facts()
    checked = 0
    for row in _load_gold_rows():
        corpus_id, variant = _split_source_ref(row["source_ref"])
        if variant is None:
            continue
        base = facts[corpus_id]
        payload = row["input"]
        changed = {key for key in set(base) | set(payload) if base.get(key) != payload.get(key)}
        assert len(changed) == 1, (
            f"{row['case_id']} 相对语料 {corpus_id} 改了 {sorted(changed)} 个字段，只许改 1 个"
        )
        assert len(row.get("notes", "")) >= 20, (
            f"{row['case_id']} 是边界变体，notes 必须写清改了什么、依据哪一节"
        )
        checked += 1
    assert checked >= 15, f"边界变体行过少：{checked}"


def test_readmit_cases_are_kept_as_two_cases() -> None:
    """同住院号不同住院次数：夹具里必须同时存在两行，且住院次数不同。"""

    rows = _load_gold_rows()
    for row in rows:
        if row.get("negative_category") != "NEG-READMIT":
            continue
        inpatient_no = row["input"]["inpatient_no"]
        siblings = [
            other for other in rows
            if other["input"]["inpatient_no"] == inpatient_no
            and other["input"]["inpatient_times"] != row["input"]["inpatient_times"]
        ]
        assert siblings, f"{row['case_id']} 声明转科再入院，但夹具里找不到另一次住院"


def test_sus_empty_cases_are_undetermined_not_missing() -> None:
    """药敏整段为空 → undetermined（不是 missing）—— 标注指南 §2 注 1 的硬纪律。"""

    rows = [r for r in _load_gold_rows() if r.get("negative_category") == "NEG-SUS-EMPTY"]
    assert rows
    for row in rows:
        assert row["input"]["susceptibility"] == [], (
            f"{row['case_id']} 标为药敏整段为空，但事实里药敏非空"
        )
        assert row["expected_verdict"] == "undetermined", (
            f"{row['case_id']} 药敏整段为空应判 undetermined，实际 {row['expected_verdict']}"
        )


def test_risk_factor_empty_cases_are_undetermined() -> None:
    """风险因素取到但为空数组 → 「无」与「未记录」不可区分 → undetermined。"""

    rows = [
        r for r in _load_gold_rows()
        if r["input"].get("risk_factors") == []
    ]
    assert len(rows) >= 3, f"风险因素不可区分的样本过少：{len(rows)}"
    for row in rows:
        assert row["expected_verdict"] == "undetermined", row["case_id"]
        assert row["negative_category"] == "NEG-UNDECIDABLE", row["case_id"]


def test_incision_enum_violations_are_conflicts_with_out_of_domain_value() -> None:
    """切口类型越界 → conflict，且事实里的取值确实不在附录 A.2.1 的 4 值域内。"""

    rows = [
        r for r in _load_gold_rows()
        if r["element"] == "手术" and r.get("negative_category") == "NEG-ENUM-OUT-OF-DOMAIN"
    ]
    assert len(rows) >= 3, f"切口类型越界样本过少：{len(rows)}"
    for row in rows:
        assert row["expected_verdict"] == "conflict", row["case_id"]
        for operation in row["input"]["operation"]:
            assert operation["incision_type"] not in INCISION_TYPES, (
                f"{row['case_id']} 标为取值越界，但切口类型 {operation['incision_type']} 在值域内"
            )
        assert row["expected_conflict_detail"], row["case_id"]


def test_disputed_rows_are_logged_in_annotations_and_others_are_not() -> None:
    """分歧条目必须在 annotations.md §3 留痕；无分歧条目不得出现。"""

    text = ANNOTATIONS_PATH.read_text(encoding="utf-8")
    for row in _load_gold_rows():
        case_id = row["case_id"]
        if row.get("disputed") is True:
            assert case_id in text, f"{case_id} 标为分歧但 annotations.md 无记录"
            assert row["arbiter"], f"{case_id} 有分歧却未记录仲裁人"
        else:
            assert case_id not in text, f"{case_id} 无分歧却出现在仲裁记录里"


def test_gold_inputs_never_carry_verdict_labels() -> None:
    """夹具事实里不得出现任何判定标签键（自证循环红线，机器断言）。"""

    label_keys = set(SCHEMA["input_rules"]["forbidden_label_keys"])
    for row in _load_gold_rows():
        hits = label_keys & set(row["input"])
        assert not hits, f"{row['case_id']} 的 input 携带标签键：{sorted(hits)}"


def test_gold_dataset_has_no_stress_rows() -> None:
    """金标准不得混入压力集用例（压力集只做鲁棒性，不参与通过判定）。"""

    for row in _load_gold_rows():
        assert "stress" not in row["source_ref"].lower(), row["case_id"]
        assert "压力集" not in row["source_ref"], row["case_id"]


# ---------------------------------------------------------------------------
# 六、第二批夹具（id 19）：规模门槛 + 分类补齐 + 各类负样本的事实可核性
# ---------------------------------------------------------------------------


def _load_corpus_rows() -> dict[str, dict]:
    """读 id 17 生成的病例事实**整行**（含噪声标记），键为 corpus_case_id。"""

    rows: dict[str, dict] = {}
    for line in CORPUS_FACTS_PATH.read_text(encoding="utf-8").splitlines():
        if line.strip():
            row = json.loads(line)
            rows[row["corpus_case_id"]] = row
    return rows


def test_batch2_meets_scale_requirements() -> None:
    """第二批落库后的规模门槛：≥90 例、负样本占比 ≥70%、依据条款号逐条合法。"""

    rows = _load_gold_rows()
    assert len(rows) >= 90, f"金标准仅 {len(rows)} 例，门槛 90 例"
    stats = gold.summarize(rows)
    assert stats["negative_ratio"] >= 0.70, (
        f"负样本占比 {stats['negative_ratio']:.2%}，门槛 70%"
    )
    pattern = FIELDS["expected_basis"]["pattern"]
    for row in rows:
        basis = row.get("expected_basis", "")
        assert basis and re.fullmatch(pattern, basis), f"依据条款号不合规：{basis}"


def test_all_negative_categories_are_covered() -> None:
    """14 类负样本**每类都要有样本**，每类 ≥3 条 —— 只用生成器造的负样本等于自己判卷。"""

    stats = gold.summarize(_load_gold_rows())
    by_category = stats["by_negative_category"]
    missing = sorted(set(gold.NEGATIVE_CATEGORIES) - set(by_category))
    assert not missing, f"这些负样本分类一条样本都没有：{missing}"
    thin = {code: by_category[code] for code in by_category if by_category[code] < 3}
    assert not thin, f"这些负样本分类样本少于 3 条：{thin}"


def test_batch2_covers_the_four_mandated_categories() -> None:
    """任务 id 19 点名要补的四类负样本，各 ≥3 条。"""

    by_category = gold.summarize(_load_gold_rows())["by_negative_category"]
    for code, meaning in (
        ("NEG-CROSS-DEPT", "要素分散跨科室"),
        ("NEG-MULTI-CULTURE", "同次住院多次培养"),
        ("NEG-IDEMPOTENT-DUP", "已上报幂等重复"),
        ("NEG-RULE-VERSION-STALE", "口径升版后旧结论失效"),
    ):
        assert by_category.get(code, 0) >= 3, (
            f"{code}（{meaning}）仅 {by_category.get(code, 0)} 条，任务要求 ≥3 条"
        )


def test_stale_rule_version_rows_use_the_new_versioned_basis() -> None:
    """口径升版类负样本：依据条款号必须带新版本后缀，且事实真是「新旧结论不同」的那类。"""

    rows = [
        r
        for r in _load_gold_rows()
        if r.get("negative_category") == "NEG-RULE-VERSION-STALE"
    ]
    assert len(rows) >= 3, f"口径升版类负样本过少：{len(rows)}"
    for row in rows:
        assert "@v" in row["expected_basis"], (
            f"{row['case_id']} 口径升版用例的依据条款号没带版本后缀：{row['expected_basis']}"
        )
        assert "旧结论" in row["notes"] and "v2" in row["notes"], (
            f"{row['case_id']} 的 notes 必须写清旧口径结论与失效原因"
        )
        # 事实必须真的落在「v1 / v2 结论不同」的那一类上，否则这条负样本是假的
        payload = row["input"]
        element = row["element"]
        if element == "培养":
            assert payload["susceptibility"] == [], (
                f"{row['case_id']} 培养口径升版用例的药敏并不为空 —— v1/v2 结论不会不同"
            )
        elif element == "手术":
            assert payload["operation"] == [], (
                f"{row['case_id']} 手术口径升版用例的手术列表并不为空"
            )
        elif element == "抗菌药物":
            assert payload["antibiotic_order"] == [], (
                f"{row['case_id']} 抗菌药物口径升版用例的医嘱列表并不为空"
            )
        elif element == "体温":
            assert payload["temperature"], (
                f"{row['case_id']} 体温口径升版用例没有体温记录"
            )
            assert "38.5℃ 采样时点" in row["expected_missing_elements"], (
                f"{row['case_id']} 体温口径升版用例必须报采样时点缺口"
            )


def test_cross_dept_rows_carry_element_dept_mismatch() -> None:
    """要素分散跨科室：事实条目的归属科室必须真的与监测归属科室不一致，且判 undetermined。"""

    rows = [
        r for r in _load_gold_rows() if r.get("negative_category") == "NEG-CROSS-DEPT"
    ]
    assert len(rows) >= 3, f"跨科室类负样本过少：{len(rows)}"
    for row in rows:
        assert row["expected_verdict"] == "undetermined", (
            f"{row['case_id']} 跨科室应判 undetermined，实际 {row['expected_verdict']}"
        )
        payload = row["input"]
        home = payload["dept_code"]
        depts = {
            item["dept"]
            for field in ("diagnosis", "operation", "antibiotic_order", "temperature")
            for item in payload.get(field) or []
            if "dept" in item
        }
        assert depts, f"{row['case_id']} 跨科室用例的事实条目上没有归属科室 dept"
        assert home not in depts, (
            f"{row['case_id']} 的事实条目 dept 与监测归属科室相同 —— 这就不是跨科室场景"
        )


def test_misjudge_rows_have_a_species_level_counterpart() -> None:
    """属级报告必须真有种级对照，否则「不得模糊合并」这条负样本是空转。"""

    rows = [
        r for r in _load_gold_rows() if r.get("negative_category") == "NEG-MISJUDGE"
    ]
    assert len(rows) >= 3, f"属级报告类负样本过少：{len(rows)}"
    names = [r["input"].get("pathogen_name", "") for r in _load_gold_rows()]
    for row in rows:
        genus = row["input"]["pathogen_name"]
        counterparts = [n for n in names if n != genus and n.endswith(genus)]
        assert counterparts, (
            f"{row['case_id']} 的属级名「{genus}」在夹具里找不到只差属名后缀的种级报告 —— "
            "这条负样本考不到「模糊合并」"
        )


def test_source_conflict_rows_declare_the_difference_set() -> None:
    """来源冲突类负样本：差集非空，且差集里的取值能在事实里逐条找到。"""

    rows = [
        r for r in _load_gold_rows() if r.get("negative_category") == "NEG-SOURCE-CONFLICT"
    ]
    assert len(rows) >= 3, f"来源冲突类负样本过少：{len(rows)}"
    for row in rows:
        assert row["expected_verdict"] == "conflict", row["case_id"]
        detail = row.get("expected_conflict_detail") or []
        assert detail, f"{row['case_id']} 来源冲突但差集为空"
        payload = row["input"]
        for item in detail:
            if item.startswith("药敏 "):
                drug, result = item.split(" ", 1)[1].rsplit(": ", 1)
                values = {
                    s["result"] for s in payload["susceptibility"] if s["drug"] == drug
                }
                assert result in values, f"{row['case_id']} 差集里的取值在事实里找不到：{item}"
                assert len(values) >= 2, f"{row['case_id']} 差集里的药在事实里只有一种取值：{drug}"
            elif item.startswith("体温 "):
                moment, value = item.split(" ", 1)[1].rsplit(": ", 1)
                values = {
                    str(t["value"]) for t in payload["temperature"] if t["time"] == moment
                }
                assert value in values, f"{row['case_id']} 差集里的取值在事实里找不到：{item}"
                assert len(values) >= 2, f"{row['case_id']} 差集里的时刻在事实里只有一种取值：{moment}"
            else:
                pytest.fail(f"{row['case_id']} 差集条目格式不合规：{item}")


def test_multi_culture_rows_reference_multi_specimen_corpus_cases() -> None:
    """同次住院多次培养类负样本：必须真的来自带 MULTI_SPECIMEN 标记的语料病例。"""

    corpus = _load_corpus_rows()
    rows = [
        r for r in _load_gold_rows() if r.get("negative_category") == "NEG-MULTI-CULTURE"
    ]
    assert len(rows) >= 3, f"多次培养类负样本过少：{len(rows)}"
    for row in rows:
        corpus_id, _variant = _split_source_ref(row["source_ref"])
        assert "MULTI_SPECIMEN" in corpus[corpus_id]["noise_types"], (
            f"{row['case_id']} 标为多次培养，但语料 {corpus_id} 没有 MULTI_SPECIMEN 标记"
        )
        assert row["expected_verdict"] == "complete", row["case_id"]


def test_idempotent_rows_reference_duplicate_corpus_cases() -> None:
    """已上报幂等重复类负样本：必须真的来自带 DUPLICATE_ROW 标记的语料病例。"""

    corpus = _load_corpus_rows()
    rows = [
        r for r in _load_gold_rows() if r.get("negative_category") == "NEG-IDEMPOTENT-DUP"
    ]
    assert len(rows) >= 3, f"幂等重复类负样本过少：{len(rows)}"
    for row in rows:
        corpus_id, _variant = _split_source_ref(row["source_ref"])
        assert "DUPLICATE_ROW" in corpus[corpus_id]["noise_types"], (
            f"{row['case_id']} 标为幂等重复，但语料 {corpus_id} 没有 DUPLICATE_ROW 标记"
        )
        assert row["expected_verdict"] == "complete", row["case_id"]


def test_every_row_has_two_distinct_annotators_and_arbiter_when_disputed() -> None:
    """双标与仲裁字段：两名标注人非空且不同；分歧条目必须有第三人仲裁。"""

    for row in _load_gold_rows():
        assert row["annotator_a"] and row["annotator_b"], row["case_id"]
        assert row["annotator_a"] != row["annotator_b"], (
            f"{row['case_id']} 两名标注人写成同一人"
        )
        if row["disputed"]:
            assert row["arbiter"], f"{row['case_id']} 有分歧但没记仲裁人"
            assert row["arbiter"] not in (row["annotator_a"], row["annotator_b"]), (
                f"{row['case_id']} 仲裁人是标注人本人"
            )
        else:
            assert not row["arbiter"], f"{row['case_id']} 无分歧却记了仲裁人"


def test_stress_cases_are_not_accepted_as_gold_rows() -> None:
    """压力集用例不得被 gold 校验器命中（压力集不是金标准）。"""

    stress_file = PROJECT_ROOT / "tests" / "stress" / "压力集_200例_不参与通过判定.jsonl"
    assert stress_file.exists(), f"压力集文件缺失：{stress_file}"
    checked = 0
    for line in stress_file.read_text(encoding="utf-8").splitlines()[:20]:
        if not line.strip():
            continue
        issues = gold.validate_case(json.loads(line), SCHEMA)
        assert issues, "压力集的行通过了金标准校验器 —— 两套数据集被混在一起"
        checked += 1
    assert checked >= 20, f"抽查的压力集行数过少：{checked}"


def test_nested_fact_keys_are_whitelisted() -> None:
    """事实条目的键必须在白名单内；`dept` 只能是 4 位科室代码。"""

    nested = SCHEMA["input_rules"]["nested_allowed_keys"]
    patterns = SCHEMA["input_rules"]["nested_patterns"]
    for row in _load_gold_rows():
        payload = row["input"]
        for field, allowed in nested.items():
            for index, item in enumerate(payload.get(field) or []):
                for key in item:
                    assert key in allowed, (
                        f"{row['case_id']} 的 input.{field}[{index}].{key} 不在白名单内"
                    )
                for key, pattern in patterns.items():
                    if key in item:
                        assert re.fullmatch(pattern, str(item[key])), (
                            f"{row['case_id']} 的 input.{field}[{index}].{key} 格式不合规"
                        )
