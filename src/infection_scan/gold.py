"""金标准夹具的加载与校验（夹具 schema 的唯一实现）。

**为什么要单独一个模块**：金标准夹具（``tests/gold/cases.jsonl``）既要被评测脚本
（``scripts/eval_gold.py``）读，又要被测试读。两边各写一份校验必然漂移，所以把
「加载 + 校验」做成一份可复用实现：

* **字段口径真源** = ``tests/gold/schema.json``（机读，字段名 / 类型 / 必填 /
  取值域 / 正则 / 门槛）
* **标注口径散文** = ``tests/gold/README.md``（四值语义、负样本分类、仲裁流程）
* **仲裁记录** = ``tests/gold/annotations.md``

**纪律**：本模块只做「读一行、判一行合不合规」。它**不认识** complete / missing /
conflict / undetermined 的语义，只认识取值域；判定语义由标注人按 WS/T 312—2023
条款执行。这样校验器与判定内核互不可见，不会出现「用规则判卷」的自证循环。
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

#: 项目根（src/infection_scan/gold.py → 上溯三层）
PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _resolve_gold_dir() -> Path:
    """金标准目录：默认 ``<项目根>/tests/gold``，可用环境变量覆盖（离线评测机）。

    项目根按「源码所在树」推导；源码被安装到别处时回落到当前工作目录，
    避免评测脚本在 site-packages 里找不到夹具。
    """

    override = os.environ.get("INFECTION_SCAN_GOLD_DIR")
    if override:
        return Path(override)
    candidates = [PROJECT_ROOT / "tests" / "gold", Path.cwd() / "tests" / "gold"]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return candidates[0]


GOLD_DIR = _resolve_gold_dir()
CASES_PATH = GOLD_DIR / "cases.jsonl"
SCHEMA_PATH = GOLD_DIR / "schema.json"

#: 判定结论取值域（**只作枚举**，语义见标注指南）
VERDICT_VALUES: tuple[str, ...] = ("complete", "missing", "conflict", "undetermined")

#: 五要素名
ELEMENTS: tuple[str, ...] = ("诊断", "培养", "手术", "抗菌药物", "体温")

#: 负样本分类机器码 → 含义（与标注指南「负样本分类」表逐条对应）
NEGATIVE_CATEGORIES: dict[str, str] = {
    "NEG-UNDECIDABLE": "应判不出：证据不足（来源不可区分、口径未定义、字段语义不明）",
    "NEG-REJECT": "应拒绝：缺必填标识，无法派生 case_key（住院号 / 住院次数非法）",
    "NEG-MISJUDGE": "应判错：同名不同属病原体不得模糊合并",
    "NEG-FIELD-MISSING": "字段缺失：某必需要素在所有来源中均缺失",
    "NEG-SOURCE-CONFLICT": "来源冲突：同要素多来源取值不一致（集合差非空）",
    "NEG-CROSS-DEPT": "要素分散跨科室：单要素需跨多张表拼装",
    "NEG-MULTI-CULTURE": "同次住院多次培养：多标本多病原体",
    "NEG-READMIT": "转科再入院：同住院号不同住院次数须判为两例",
    "NEG-IDEMPOTENT-DUP": "已上报幂等重复：不得重复产出候选",
    "NEG-SUS-EMPTY": "药敏整段为空：判 undetermined 而非 missing",
    "NEG-TEMP-SAMPLING": "体温缺 38.5℃ 采样时点：报时点缺口而非要素缺失",
    "NEG-ENUM-OUT-OF-DOMAIN": "取值越界：切口类型 / 疾病转归 / 感染关系 / 药敏结果枚举外取值",
    "NEG-TIME-ORDER": "时间序矛盾：送检日期晚于回报时间等",
    "NEG-RULE-VERSION-STALE": "口径版本变更后旧结论失效：按新口径重新筛查",
}

#: 字段类型 → 判定函数
_TYPE_CHECKERS: dict[str, Any] = {
    "string": lambda v: isinstance(v, str),
    "boolean": lambda v: isinstance(v, bool),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "object": lambda v: isinstance(v, dict),
    "array[string]": lambda v: isinstance(v, list) and all(isinstance(x, str) for x in v),
}


class GoldFixtureError(Exception):
    """金标准夹具本身坏了（文件缺失 / 某行不是合法 JSON）——不是「用例不合规」。"""


@dataclass(frozen=True)
class GoldIssue:
    """一条夹具合规问题（**不是** 判定结论）。"""

    code: str
    field: str
    detail: str

    def as_text(self) -> str:
        return f"{self.code} @ {self.field}: {self.detail}"


def load_schema(path: str | Path = SCHEMA_PATH) -> dict[str, Any]:
    """读机读 schema（字段口径真源）。"""

    schema_path = Path(path)
    if not schema_path.exists():
        raise GoldFixtureError(f"金标准 schema 不存在：{schema_path}")
    with schema_path.open(encoding="utf-8") as handle:
        return json.load(handle)


def iter_cases(path: str | Path = CASES_PATH) -> Iterator[tuple[int, dict[str, Any]]]:
    """逐行读夹具，产出 (行号, 行对象)；某行不是合法 JSON → 抛 GoldFixtureError。"""

    cases_path = Path(path)
    if not cases_path.exists():
        raise GoldFixtureError(f"金标准夹具不存在：{cases_path}")
    with cases_path.open(encoding="utf-8") as handle:
        for lineno, line in enumerate(handle, start=1):
            text = line.strip()
            if not text:
                continue
            try:
                row = json.loads(text)
            except json.JSONDecodeError as exc:
                raise GoldFixtureError(
                    f"{cases_path.name} 第 {lineno} 行不是合法 JSON：{exc.msg}"
                ) from exc
            if not isinstance(row, dict):
                raise GoldFixtureError(f"{cases_path.name} 第 {lineno} 行不是 JSON 对象")
            yield lineno, row


def load_cases(path: str | Path = CASES_PATH) -> list[dict[str, Any]]:
    """读全部夹具行（不含行号）。"""

    return [row for _, row in iter_cases(path)]


def validate_case(row: Any, schema: dict[str, Any]) -> list[GoldIssue]:
    """校验单行是否合 schema + 跨字段规则；返回问题清单（空 = 合规）。"""

    if not isinstance(row, dict):
        return [GoldIssue("E_SCHEMA_TYPE", "<row>", "整行不是 JSON 对象")]

    issues: list[GoldIssue] = []
    fields = {spec["name"]: spec for spec in schema["fields"]}

    for name, spec in fields.items():
        if name not in row:
            if spec.get("required"):
                issues.append(
                    GoldIssue("E_SCHEMA_MISSING_FIELD", name, spec.get("description", "必填字段缺失"))
                )
            continue
        value = row[name]
        checker = _TYPE_CHECKERS.get(spec["type"])
        if checker is not None and not checker(value):
            issues.append(GoldIssue("E_SCHEMA_TYPE", name, f"期望类型 {spec['type']}"))
            continue
        enum = spec.get("enum")
        if enum is not None and value not in enum:
            issues.append(GoldIssue("E_SCHEMA_ENUM", name, f"取值须在 {enum} 内"))
        pattern = spec.get("pattern")
        if pattern and isinstance(value, str) and not re.fullmatch(pattern, value):
            issues.append(GoldIssue("E_SCHEMA_PATTERN", name, f"不匹配格式 {pattern}"))

    reported_fields = {issue.field for issue in issues}

    for name in row:
        if name not in fields and name not in reported_fields:
            issues.append(GoldIssue("E_SCHEMA_UNKNOWN_FIELD", name, "schema 未声明该字段"))

    issues.extend(_validate_cross_field(row, schema))
    return issues


def _validate_cross_field(row: dict[str, Any], schema: dict[str, Any]) -> list[GoldIssue]:
    """跨字段规则（对应 schema.json 的 rules R1–R7）。"""

    issues: list[GoldIssue] = []
    annotator_a = row.get("annotator_a")
    annotator_b = row.get("annotator_b")
    arbiter = row.get("arbiter", "")
    disputed = row.get("disputed")
    is_negative = row.get("is_negative")
    category = row.get("negative_category", "")
    verdict = row.get("expected_verdict")
    missing = row.get("expected_missing_elements")
    conflict = row.get("expected_conflict_detail")

    # R1：两名标注人必须不同
    if isinstance(annotator_a, str) and isinstance(annotator_b, str) and annotator_a == annotator_b:
        issues.append(GoldIssue("E_SCHEMA_SAME_ANNOTATOR", "annotator_b", "两名标注人不得为同一人"))

    # R2：有分歧必须第三人仲裁，且仲裁人不得是标注人本人
    if disputed is True:
        if not str(arbiter).strip():
            issues.append(GoldIssue("E_SCHEMA_ARBITER_REQUIRED", "arbiter", "有分歧必须记录仲裁人"))
        elif arbiter in (annotator_a, annotator_b):
            issues.append(
                GoldIssue("E_SCHEMA_ARBITER_REQUIRED", "arbiter", "仲裁人不得是两名标注人之一")
            )

    # R3：负样本必须分类；非负样本分类必须为空串
    if is_negative is True and not str(category or "").strip():
        issues.append(GoldIssue("E_SCHEMA_NEGATIVE_CATEGORY_MISMATCH", "negative_category", "负样本必须填分类码"))
    if is_negative is False and str(category or "").strip():
        issues.append(
            GoldIssue("E_SCHEMA_NEGATIVE_CATEGORY_MISMATCH", "negative_category", "非负样本的分类必须为空串")
        )

    # R4：结论与清单自洽
    if verdict == "complete" and isinstance(missing, list) and missing:
        issues.append(
            GoldIssue("E_SCHEMA_VERDICT_MISMATCH", "expected_missing_elements", "complete 不得带缺失要素清单")
        )
    if verdict == "missing" and not (isinstance(missing, list) and missing):
        issues.append(GoldIssue("E_SCHEMA_VERDICT_MISMATCH", "expected_missing_elements", "missing 必须列出缺失要素"))
    if verdict == "conflict" and not (isinstance(conflict, list) and conflict):
        issues.append(GoldIssue("E_SCHEMA_VERDICT_MISMATCH", "expected_conflict_detail", "conflict 必须列出差集内容"))

    # R5 / R6：输入侧的纪律
    payload = row.get("input")
    if isinstance(payload, dict):
        input_rules = schema.get("input_rules", {})
        for bad_key in input_rules.get("forbidden_keys", []):
            if bad_key in payload:
                issues.append(
                    GoldIssue("E_SCHEMA_PII_FIELD", f"input.{bad_key}", "输入事实不得含可识别明细字段")
                )
        label_keys = set(input_rules.get("forbidden_label_keys", []))
        for bad_key in input_rules.get("forbidden_label_keys", []):
            if bad_key in payload:
                issues.append(
                    GoldIssue("E_SCHEMA_LABEL_IN_INPUT", f"input.{bad_key}", "输入事实不得携带判定标签")
                )
        for field_name, pattern in input_rules.get("placeholder_fields", {}).items():
            value = payload.get(field_name)
            if value is not None and not re.fullmatch(pattern, str(value)):
                issues.append(
                    GoldIssue(
                        "E_SCHEMA_PLACEHOLDER",
                        f"input.{field_name}",
                        f"须为不可逆占位串，形如 {pattern}",
                    )
                )
        allowed = input_rules.get("allowed_keys")
        if allowed is not None:
            for key in payload:
                if key not in allowed and key not in label_keys:
                    issues.append(GoldIssue("E_SCHEMA_UNKNOWN_FIELD", f"input.{key}", "input 未声明该字段"))

        # 附录 A.2.2 两个字段的嵌套类型口径（**只校验类型，不校验值域**）：
        # 值域越界正是负样本要考的东西（切口类型、关系枚举），校验器不得替
        # 标注人把越界事实判成非法行。
        risk_factors = payload.get("risk_factors")
        if risk_factors is not None and not (
            isinstance(risk_factors, list) and all(isinstance(x, str) for x in risk_factors)
        ):
            issues.append(GoldIssue("E_SCHEMA_TYPE", "input.risk_factors", "须为字符串数组"))
        relation = payload.get("infection_relation")
        if relation is not None and not isinstance(relation, str):
            issues.append(GoldIssue("E_SCHEMA_TYPE", "input.infection_relation", "须为字符串"))

        issues.extend(_validate_nested(payload, schema))

    return issues


def _validate_nested(payload: dict[str, Any], schema: dict[str, Any]) -> list[GoldIssue]:
    """事实列表条目的键白名单 + 归属科室（dept）格式。

    **为什么校验嵌套键**：事实条目里的 ``dept`` 是「该条记录归属哪个科室」
    （院内视图常按科室分片）。跨科室拼装出来的要素必须能被人一眼看出归属
    对不上，否则「要素分散跨科室」这条负样本就退化成一句注释。
    """

    issues: list[GoldIssue] = []
    input_rules = schema.get("input_rules", {})
    nested_allowed = input_rules.get("nested_allowed_keys", {})
    nested_patterns = input_rules.get("nested_patterns", {})

    for field_name, allowed in nested_allowed.items():
        items = payload.get(field_name)
        if items is None:
            continue
        if not isinstance(items, list):
            issues.append(GoldIssue("E_SCHEMA_TYPE", f"input.{field_name}", "须为数组"))
            continue
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                issues.append(
                    GoldIssue("E_SCHEMA_TYPE", f"input.{field_name}[{index}]", "条目须为对象")
                )
                continue
            for key in item:
                if key not in allowed:
                    issues.append(
                        GoldIssue(
                            "E_SCHEMA_NESTED_UNKNOWN_FIELD",
                            f"input.{field_name}[{index}].{key}",
                            f"该列表条目未声明的字段（允许：{allowed}）",
                        )
                    )
            for key, pattern in nested_patterns.items():
                value = item.get(key)
                if value is not None and not re.fullmatch(pattern, str(value)):
                    issues.append(
                        GoldIssue(
                            "E_SCHEMA_PATTERN",
                            f"input.{field_name}[{index}].{key}",
                            f"须匹配格式 {pattern}",
                        )
                    )
    return issues


def validate_dataset(rows: list[dict[str, Any]], schema: dict[str, Any]) -> list[GoldIssue]:
    """校验整份夹具（逐行 + R7 编号唯一）。"""

    issues: list[GoldIssue] = []
    seen: dict[str, int] = {}
    for index, row in enumerate(rows, start=1):
        for issue in validate_case(row, schema):
            issues.append(issue)
        case_id = row.get("case_id")
        if isinstance(case_id, str):
            if case_id in seen:
                issues.append(
                    GoldIssue("E_SCHEMA_DUPLICATE_ID", "case_id", f"与第 {seen[case_id]} 行编号重复")
                )
            else:
                seen[case_id] = index
    return issues


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """夹具构成统计（条数 / 负样本占比 / 四值分布 / 分类分布 / 要素分布）。"""

    by_verdict: dict[str, int] = {value: 0 for value in VERDICT_VALUES}
    by_category: dict[str, int] = {}
    by_element: dict[str, int] = {}
    negatives = 0
    for row in rows:
        verdict = row.get("expected_verdict")
        if isinstance(verdict, str):
            by_verdict[verdict] = by_verdict.get(verdict, 0) + 1
        if row.get("is_negative") is True:
            negatives += 1
            category = str(row.get("negative_category") or "未分类")
            by_category[category] = by_category.get(category, 0) + 1
        element = row.get("element")
        if isinstance(element, str):
            by_element[element] = by_element.get(element, 0) + 1
    total = len(rows)
    return {
        "total": total,
        "negatives": negatives,
        "negative_ratio": (negatives / total) if total else 0.0,
        "by_verdict": by_verdict,
        "by_negative_category": by_category,
        "by_element": by_element,
    }
