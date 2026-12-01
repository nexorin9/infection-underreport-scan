"""院内口径表达式 DSL 的 **AST 白名单受限求值沙箱** 的测试。

覆盖五件事：

1. **三条硬拒绝**（import / 未定义变量 / 未注册函数）—— 每条都有稳定错误码，
   且**拒绝绝不降级成 ``False``**（那是「判不出」冒充「判为假」）；
2. 其余静态拒绝（属性访问 / lambda / 赋值 / f-string / 语句块）与语法错误；
3. **有界执行**：死循环等价物、操作数超限、超时、递归过深、参数个数不符；
4. 合法表达式的求值结果正确，以及示例口径在**真实形态语料**上的取值正确；
5. 与源产品的静态校验做**对照测试**：共享语义组逐条一致，本轮加严组单列。

**为什么沙箱值得单独测**：口径表达式是院感科自己写的业务规则。一旦这里
「求值失败就返回 False」，一条本该挂起交人工的病例会被直接推进补录队列 ——
这是静默的数据损坏，比报错难查得多。
"""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]

#: 源产品参考代码（只读）。本轮产品代码不依赖它，只在测试里作为对照基准。
SOURCE_SRC_DIR = PROJECT_ROOT.parent / "github_ref" / "smolagents" / "src"

from infection_scan.checkers.sandbox import (  # noqa: E402 - 路径设置在前
    ALLOWED_NODE_TYPES,
    DENIED_NODE_CODES,
    EXPRESSION_SAMPLES,
    SANDBOX_ERROR_CODES,
    STANDARD_FUNCTIONS,
    ExpressionSandbox,
    FunctionRegistry,
    SandboxError,
    SandboxPolicy,
    build_standard_functions,
    evaluate_rule_expression,
    try_evaluate_expression,
)


# ---------------------------------------------------------------------------
# 通用夹具
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def sandbox() -> ExpressionSandbox:
    """默认策略的沙箱。"""

    return ExpressionSandbox()


@pytest.fixture(scope="module")
def corpus_cases() -> list[dict]:
    """真实形态语料的病例事实（只产输入、不产标签）。"""

    path = PROJECT_ROOT / "tests" / "samples" / "语料_病例事实.jsonl"
    rows: list[dict] = []
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def _codes(issues) -> list[str]:
    return [issue.code for issue in issues]


# ---------------------------------------------------------------------------
# 一、三条硬拒绝
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("expression", "expected_code"),
    [
        ("import os", "SANDBOX_IMPORT_FORBIDDEN"),
        ("from os import path", "SANDBOX_IMPORT_FORBIDDEN"),
        ("import os.path", "SANDBOX_IMPORT_FORBIDDEN"),
    ],
)
def test_import_is_rejected(sandbox, expression, expected_code):
    """硬拒绝一：本地 import 一律禁止（稳定错误码，不降级为 False）。"""

    issues = sandbox.validate(expression, known_names={"susceptibility"})
    assert expected_code in _codes(issues)
    with pytest.raises(SandboxError) as excinfo:
        sandbox.evaluate(expression, {"susceptibility": []})
    assert excinfo.value.code == expected_code
    assert excinfo.value.reason


@pytest.mark.parametrize(
    ("expression", "expected_code"),
    [
        ("present(missing_var)", "SANDBOX_NAME_UNDEFINED"),
        ("missing_var > 0", "SANDBOX_NAME_UNDEFINED"),
        ("present(susceptibility) and missing_var", "SANDBOX_NAME_UNDEFINED"),
    ],
)
def test_undefined_name_is_rejected(sandbox, expression, expected_code):
    """硬拒绝二：引用未定义变量 —— 静态体检拦一道，运行期再拦一道。"""

    issues = sandbox.validate(expression, known_names={"susceptibility"})
    assert expected_code in _codes(issues)
    with pytest.raises(SandboxError) as excinfo:
        sandbox.evaluate(expression, {"susceptibility": []})
    assert excinfo.value.code == expected_code


@pytest.mark.parametrize(
    ("expression", "expected_code"),
    [
        ("open('/etc/passwd')", "SANDBOX_FUNCTION_NOT_REGISTERED"),
        ("__import__('os')", "SANDBOX_FUNCTION_NOT_REGISTERED"),
        ("eval('1')", "SANDBOX_FUNCTION_NOT_REGISTERED"),
        ("exec('x=1')", "SANDBOX_FUNCTION_NOT_REGISTERED"),
    ],
)
def test_unregistered_function_is_rejected(sandbox, expression, expected_code):
    """硬拒绝三：未注册函数一律拒绝（``open`` / ``eval`` / ``exec`` 都在内）。"""

    issues = sandbox.validate(expression, known_names={"susceptibility"})
    assert expected_code in _codes(issues)
    with pytest.raises(SandboxError) as excinfo:
        sandbox.evaluate(expression, {"susceptibility": []})
    assert excinfo.value.code == expected_code


REJECTED_EXPRESSIONS = [
    ("import os", "SANDBOX_IMPORT_FORBIDDEN"),
    ("from os import path", "SANDBOX_IMPORT_FORBIDDEN"),
    ("present(missing_var)", "SANDBOX_NAME_UNDEFINED"),
    ("open('/etc/passwd')", "SANDBOX_FUNCTION_NOT_REGISTERED"),
    ("os.path.exists('/tmp')", "SANDBOX_ATTRIBUTE_FORBIDDEN"),
    ("lambda: 1", "SANDBOX_LAMBDA_FORBIDDEN"),
    ("(x := 1)", "SANDBOX_ASSIGNMENT_FORBIDDEN"),
    ("x = 1", "SANDBOX_ASSIGNMENT_FORBIDDEN"),
    ("f'{x}'", "SANDBOX_FSTRING_FORBIDDEN"),
    ("while True: pass", "SANDBOX_NODE_NOT_ALLOWED"),
    ("1 +", "SANDBOX_SYNTAX_ERROR"),
]


@pytest.mark.parametrize(("expression", "expected_code"), REJECTED_EXPRESSIONS)
def test_rejection_never_degrades_to_false(expression, expected_code):
    """**被拒不得降级成 False**：结论里 value 恒为 None，且带稳定错误码。

    「判不出」必须由调用方落 ``undetermined``，混进「否」就是静默的数据损坏。
    """

    outcome = try_evaluate_expression(expression, {"susceptibility": []})
    assert outcome.ok is False
    assert outcome.value is None, "被拒的结果不得写成 False（那是判为假）"
    assert outcome.error_code == expected_code
    assert outcome.reason
    assert outcome.verdict == "rejected"

    rule_outcome = evaluate_rule_expression(expression, {"susceptibility": []})
    assert rule_outcome.ok is False
    assert rule_outcome.value is None
    assert rule_outcome.error_code == expected_code


def test_rejection_reason_names_the_offending_part(sandbox):
    """拒绝原因要能指到具体是什么不行（人读，不是只给一个码）。"""

    issues = sandbox.validate("import os", known_names=set())
    assert "Import" in issues[0].reason
    issues = sandbox.validate("present(missing_var)", known_names={"susceptibility"})
    assert "missing_var" in issues[0].reason
    issues = sandbox.validate("open('/x')", known_names={"susceptibility"})
    assert "open" in issues[0].reason


# ---------------------------------------------------------------------------
# 二、静态拒绝的其余形态
# ---------------------------------------------------------------------------


def test_expression_must_be_text(sandbox):
    issues = sandbox.validate(123, known_names=set())  # type: ignore[arg-type]
    assert _codes(issues) == ["SANDBOX_EXPRESSION_TYPE_INVALID"]


def test_too_long_expression_is_rejected(sandbox):
    issues = sandbox.validate("present(susceptibility) " * 200, known_names={"susceptibility"})
    assert "SANDBOX_INPUT_TOO_LONG" in _codes(issues)


def test_deeply_nested_expression_is_rejected(sandbox):
    expression = "present(" * 60 + "susceptibility" + ")" * 60
    issues = sandbox.validate(expression, known_names={"susceptibility"})
    assert _codes(issues) == ["SANDBOX_DEPTH_EXCEEDED"]


def test_multi_statement_script_is_rejected(sandbox):
    issues = sandbox.validate("a = 1\nb = 2", known_names={"a", "b"})
    assert "SANDBOX_ASSIGNMENT_FORBIDDEN" in _codes(issues)


def test_node_whitelist_is_explicit():
    """白名单必须显式枚举（不靠默认放行），且每类禁用节点都有对应错误码。"""

    assert "Import" not in ALLOWED_NODE_TYPES
    assert "Attribute" not in ALLOWED_NODE_TYPES
    assert "Lambda" not in ALLOWED_NODE_TYPES
    assert "While" not in ALLOWED_NODE_TYPES
    assert "For" not in ALLOWED_NODE_TYPES
    assert "Try" not in ALLOWED_NODE_TYPES
    assert "NamedExpr" not in ALLOWED_NODE_TYPES
    for node_type in ("Import", "Attribute", "Lambda", "NamedExpr", "JoinedStr"):
        assert node_type in DENIED_NODE_CODES
    for code in DENIED_NODE_CODES.values():
        assert code in SANDBOX_ERROR_CODES


def test_every_error_code_is_documented():
    """错误码表与实际抛出的码一一对应（不登记的码不许出现）。"""

    assert "SANDBOX_IMPORT_FORBIDDEN" in SANDBOX_ERROR_CODES
    assert "SANDBOX_NAME_UNDEFINED" in SANDBOX_ERROR_CODES
    assert "SANDBOX_FUNCTION_NOT_REGISTERED" in SANDBOX_ERROR_CODES
    for code, description in SANDBOX_ERROR_CODES.items():
        assert code.startswith("SANDBOX_")
        assert description.strip()


# ---------------------------------------------------------------------------
# 三、有界执行
# ---------------------------------------------------------------------------


def test_unbounded_comprehension_is_rejected_as_dead_loop():
    """死循环等价物：无界推导式 → 步数上限显式报错，不静默截断。"""

    policy = SandboxPolicy(max_steps=300, max_operands=1_000_000)
    sandbox = ExpressionSandbox(policy=policy)
    with pytest.raises(SandboxError) as excinfo:
        sandbox.evaluate("[x for x in range(100000000)]", {"x": 1})
    assert excinfo.value.code == "SANDBOX_STEPS_EXCEEDED"


def test_while_loop_statement_is_rejected(sandbox):
    """循环语句根本不在白名单内（写不出 while，就没有死循环）。"""

    with pytest.raises(SandboxError) as excinfo:
        sandbox.evaluate("while True: pass", {})
    assert excinfo.value.code == "SANDBOX_NODE_NOT_ALLOWED"


def test_operand_limit_is_enforced():
    policy = SandboxPolicy(max_operands=5)
    sandbox = ExpressionSandbox(policy=policy)
    with pytest.raises(SandboxError) as excinfo:
        sandbox.evaluate("[1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12]", {})
    assert excinfo.value.code == "SANDBOX_OPERAND_LIMIT_EXCEEDED"


def test_timeout_is_enforced():
    policy = SandboxPolicy(timeout_ms=0)
    sandbox = ExpressionSandbox(policy=policy)
    with pytest.raises(SandboxError) as excinfo:
        sandbox.evaluate("present(susceptibility)", {"susceptibility": []})
    assert excinfo.value.code == "SANDBOX_TIMEOUT"


def test_recursion_is_converted_to_stable_error_code():
    """解释器递归上限被触发时，转成稳定错误码而不是裸异常逃出去。"""

    policy = SandboxPolicy(max_depth=200, max_input_length=5000)
    sandbox = ExpressionSandbox(policy=policy)
    expression = "present(" * 60 + "x" + ")" * 60
    original_limit = sys.getrecursionlimit()
    sys.setrecursionlimit(120)
    try:
        with pytest.raises(SandboxError) as excinfo:
            sandbox.evaluate(expression, {"x": 1})
    finally:
        sys.setrecursionlimit(original_limit)
    assert excinfo.value.code == "SANDBOX_RECURSION_EXCEEDED"


def test_moderate_nesting_still_evaluates():
    """正常深度的嵌套表达式照常求值（限制不是把口径写死了）。"""

    policy = SandboxPolicy(max_depth=200, max_input_length=5000)
    sandbox = ExpressionSandbox(policy=policy)
    expression = "present(" * 10 + "x" + ")" * 10
    assert sandbox.evaluate(expression, {"x": 1}).value is True


def test_function_arity_mismatch_is_rejected(sandbox):
    with pytest.raises(SandboxError) as excinfo:
        sandbox.evaluate("present()", {})
    assert excinfo.value.code == "SANDBOX_FUNCTION_ARITY_MISMATCH"
    with pytest.raises(SandboxError) as excinfo:
        sandbox.evaluate("present(a, b, c)", {"a": 1, "b": 2, "c": 3})
    assert excinfo.value.code == "SANDBOX_FUNCTION_ARITY_MISMATCH"


def test_division_by_zero_is_rejected(sandbox):
    with pytest.raises(SandboxError) as excinfo:
        sandbox.evaluate("1 / 0", {})
    assert excinfo.value.code == "SANDBOX_DIVISION_BY_ZERO"


def test_type_error_is_rejected(sandbox):
    with pytest.raises(SandboxError) as excinfo:
        sandbox.evaluate("susceptibility > 1", {"susceptibility": []})
    assert excinfo.value.code == "SANDBOX_TYPE_ERROR"


def test_subscript_error_is_rejected(sandbox):
    with pytest.raises(SandboxError) as excinfo:
        sandbox.evaluate("susceptibility[0]", {"susceptibility": []})
    assert excinfo.value.code == "SANDBOX_SUBSCRIPT_ERROR"


def test_non_boolean_result_is_rejected(sandbox):
    outcome = evaluate_rule_expression("size(susceptibility)", {"susceptibility": []})
    assert outcome.ok is False
    assert outcome.value is None
    assert outcome.error_code == "SANDBOX_RESULT_NOT_BOOL"


# ---------------------------------------------------------------------------
# 四、合法表达式求值正确
# ---------------------------------------------------------------------------


VALID_EXPRESSIONS: list[tuple[str, dict, object]] = [
    ("present(susceptibility)", {"susceptibility": []}, False),
    ("present(susceptibility)", {"susceptibility": [{"drug": "a", "result": "敏感"}]}, True),
    ("present(susceptibility)", {"susceptibility": None}, False),
    ("present(specimen_type)", {"specimen_type": "痰液"}, True),
    ("present(specimen_type)", {"specimen_type": "  "}, False),
    ("size(susceptibility) > 0", {"susceptibility": [{"drug": "a"}]}, True),
    ("size(susceptibility) == 0", {"susceptibility": []}, True),
    ("contains(susceptibility, '敏感')", {"susceptibility": ["敏感", "耐药"]}, True),
    ("within(value, 30, 45)", {"value": 38.2}, True),
    ("within(value, 30, 45)", {"value": 45.6}, False),
    ("within(value, 30, 45)", {"value": 30}, True),
    ("in_set(relation, ('无影响', '加重病情'))", {"relation": "无影响"}, True),
    ("in_set(relation, ('无影响', '加重病情'))", {"relation": "直接死亡"}, False),
    ("text_eq(left, right)", {"left": "ＰＮＥＵＭＯＮＩＡ", "right": "pneumonia"}, True),
    ("text_eq(left, right)", {"left": "肺炎", "right": "肺炎 "}, True),
    ("text_eq(left, right)", {"left": "肺炎", "right": "胸腔积液"}, False),
    ("days_between(later, earlier)", {"later": "2026-02-03", "earlier": "2026-02-01"}, 2),
    ("any_of(flags)", {"flags": [False, True]}, True),
    ("all_of(flags)", {"flags": [True, True]}, True),
    ("all_of(flags)", {"flags": [True, False]}, False),
    ("field(entry, 'status') == '已停'", {"entry": {"status": "已停"}}, True),
    ("field(entry, 'status') == '已停'", {"entry": {}}, False),
    ("1 + 1 > 0", {}, True),
    ("not present(x)", {"x": None}, True),
    ("'感染诊断' in categories", {"categories": ["感染诊断"]}, True),
    ("[1, 2, 3][0] == 1", {}, True),
    ("1 if present(x) else 0", {"x": 1}, 1),
    ("{1, 2}", {}, {1, 2}),
    ("{'a': 1}['a']", {}, 1),
]


@pytest.mark.parametrize(("expression", "context", "expected"), VALID_EXPRESSIONS)
def test_valid_expressions_evaluate_correctly(sandbox, expression, context, expected):
    result = sandbox.evaluate(expression, context)
    assert result.value == expected
    assert result.steps_used > 0
    assert result.duration_ms >= 0


def test_boolean_short_circuit_avoids_type_error(sandbox):
    """``and`` 短路：前一段为假时后半段不求值（否则 ``None >= 38.5`` 会炸）。"""

    expression = 'present(field(t, "value")) and field(t, "value") >= 38.5'
    assert sandbox.evaluate(expression, {"t": {"value": None}}).value is False
    assert sandbox.evaluate(expression, {"t": {"value": 38.6}}).value is True


def test_evaluation_is_deterministic(sandbox):
    """同一表达式 + 同一上下文，求值结果与步数完全一致。"""

    expression = "present(susceptibility) and size(susceptibility) > 0"
    context = {"susceptibility": [{"drug": "a", "result": "敏感"}]}
    first = sandbox.evaluate(expression, context)
    second = sandbox.evaluate(expression, context)
    assert first.value == second.value
    assert first.steps_used == second.steps_used
    assert first.operands_used == second.operands_used


# ---------------------------------------------------------------------------
# 五、函数注册期纪律
# ---------------------------------------------------------------------------


def test_duplicate_function_registration_is_rejected():
    registry = FunctionRegistry()
    registry.register(lambda value: bool(value), name="probe", pure=True, description="取真值")
    with pytest.raises(SandboxError) as excinfo:
        registry.register(lambda value: bool(value), name="probe", pure=True, description="又一个")
    assert excinfo.value.code == "SANDBOX_FUNCTION_DUPLICATE"


def test_invalid_function_name_is_rejected():
    registry = FunctionRegistry()
    with pytest.raises(SandboxError) as excinfo:
        registry.register(lambda: None, name="不是标识符", pure=True, description="x")
    assert excinfo.value.code == "SANDBOX_FUNCTION_NAME_INVALID"


def test_purity_must_be_declared():
    registry = FunctionRegistry()
    with pytest.raises(SandboxError) as excinfo:
        registry.register(lambda value: bool(value), name="probe", description="没声明纯度")
    assert excinfo.value.code == "SANDBOX_FUNCTION_PURITY_UNDECLARED"


def test_impure_function_is_rejected():
    registry = FunctionRegistry()
    with pytest.raises(SandboxError) as excinfo:
        registry.register(lambda: None, name="probe", pure=False, description="有副作用")
    assert excinfo.value.code == "SANDBOX_FUNCTION_IMPURE"


def test_function_description_is_required():
    registry = FunctionRegistry()
    with pytest.raises(SandboxError) as excinfo:
        registry.register(lambda value: bool(value), name="probe", pure=True, description="   ")
    assert excinfo.value.code == "SANDBOX_FUNCTION_ARITY_UNDECLARED"


def test_standard_function_table_is_complete():
    """标准函数表：每个函数都声明了参数个数与说明，且都是纯函数。"""

    described = STANDARD_FUNCTIONS.describe()
    names = {entry["name"] for entry in described}
    assert {
        "present",
        "size",
        "contains",
        "field",
        "within",
        "in_set",
        "days_between",
        "any_of",
        "all_of",
        "text_eq",
    } <= names
    for entry in described:
        assert entry["pure"] is True
        assert entry["description"].strip()
        assert entry["min_args"] <= entry["max_args"]


def test_custom_registry_can_replace_standard_table():
    registry = build_standard_functions()
    sandbox = ExpressionSandbox(functions=registry)
    assert sandbox.evaluate("present(x)", {"x": 1}).value is True


# ---------------------------------------------------------------------------
# 六、示例口径表达式与真实形态语料
# ---------------------------------------------------------------------------


def test_all_samples_pass_static_validation():
    """示例口径必须自身过体检（否则不能拿给院方当模板）。"""

    sandbox = ExpressionSandbox()
    known = {
        "specimen_type",
        "culture_send_date",
        "pathogen_name",
        "susceptibility",
        "temperature",
        "antibiotic_order",
        "operation",
        "diagnosis",
    }
    for sample in EXPRESSION_SAMPLES:
        issues = sandbox.validate(sample.expression, known_names=known)
        assert issues == (), f"{sample.key} 体检未通过：{issues}"
        assert sample.basis_ref.startswith("WS/T 312")
        assert sample.description.strip()
        assert sample.context_fields


def test_samples_agree_with_the_record_content(corpus_cases):
    """示例口径在真实形态语料上的取值必须与病例事实一致。

    这里刻意用**独立重算**（直接看语料里的字段）而不是复用判定内核，
    避免拿判定内核的结论给判定内核的表达式判对错。
    """

    for sample in EXPRESSION_SAMPLES:
        outcome = evaluate_rule_expression(sample.expression, {})
        assert outcome.error_code == "SANDBOX_NAME_UNDEFINED"

    for case in corpus_cases[:120]:
        facts = case["input"]
        for sample in EXPRESSION_SAMPLES:
            outcome = evaluate_rule_expression(sample.expression, facts)
            assert outcome.ok is True, f"{sample.key} 在 {case['corpus_case_id']} 上被拒：{outcome.reason}"
            assert isinstance(outcome.value, bool)
            if sample.key == "susceptibility-reported":
                assert outcome.value is bool(facts.get("susceptibility"))
            elif sample.key == "culture-core-complete":
                expected = all(
                    bool(facts.get(field_name))
                    for field_name in ("specimen_type", "culture_send_date", "pathogen_name")
                )
                assert outcome.value is expected
            elif sample.key == "temperature-sampling-present":
                expected = any(
                    isinstance(entry.get("value"), (int, float)) and entry["value"] >= 38.5
                    for entry in (facts.get("temperature") or [])
                )
                assert outcome.value is expected
            elif sample.key == "antibiotic-status-distinguishable":
                orders = facts.get("antibiotic_order") or []
                expected = bool(orders) and all(bool(entry.get("status")) for entry in orders)
                assert outcome.value is expected
            elif sample.key == "diagnosis-infection-present":
                diagnoses = facts.get("diagnosis") or []
                expected = bool(diagnoses) and any(
                    entry.get("category") == "感染诊断" for entry in diagnoses
                )
                assert outcome.value is expected
            elif sample.key == "operation-record-present":
                assert outcome.value is bool(facts.get("operation"))


def test_samples_cover_all_five_elements():
    """示例口径覆盖五要素（每个要素至少一条示范口径）。"""

    elements = {sample.element for sample in EXPRESSION_SAMPLES}
    assert elements == {"诊断", "培养", "手术", "抗菌药物", "体温"}


# ---------------------------------------------------------------------------
# 七、与源产品的静态校验对照
# ---------------------------------------------------------------------------


def _source_errors(source_validation, expression: str) -> list[str]:
    """把表达式（或语句块）包成函数体，喂给源产品的静态校验器。

    表达式 → ``return <表达式>``；语句（import / 赋值 / while）→ 原样放进函数体。
    构造方式与源产品校验的对象一致（它校验的是方法体）。
    """

    module = ast.parse(expression, mode="exec")
    body: list[ast.stmt] = []
    for statement in module.body:
        if isinstance(statement, ast.Expr):
            body.append(ast.Return(value=statement.value))
        else:
            body.append(statement)
    function = ast.FunctionDef(
        name="_expr",
        args=ast.arguments(
            posonlyargs=[], args=[], vararg=None, kwonlyargs=[], kw_defaults=[], kwarg=None, defaults=[]
        ),
        body=body or [ast.Pass()],
        decorator_list=[],
    )
    checker = source_validation.MethodChecker(set())
    checker.visit(function)
    return list(checker.errors)


@pytest.fixture(scope="module")
def source_validation():
    """载入源产品的静态校验模块（只读参考；不可用时跳过对照测试）。"""

    if str(SOURCE_SRC_DIR) not in sys.path:
        sys.path.insert(0, str(SOURCE_SRC_DIR))
    try:
        import smolagents.tool_validation as module
    except Exception as exc:  # pragma: no cover - 参考代码不在场时跳过
        pytest.skip(f"源产品参考代码不可用（{exc}），跳过对照测试")
    return module


#: 共享语义组：源产品与本轮**都拒绝**（或都接受）的表达式。
SHARED_CASES = [
    ("1 + 1 > 0", True),
    ("[1, 2, 3]", True),
    ("present(missing_var)", False),
    ("not_a_function(1)", False),
    ("f'{x}'", False),
    ("os.path.exists('/tmp')", False),
]


@pytest.mark.parametrize(("expression", "source_accepts"), SHARED_CASES)
def test_shared_semantics_match_source(source_validation, expression, source_accepts):
    """共享语义组：源产品与本轮对同一表达式的「接不接受」判定一致。"""

    source_errors = _source_errors(source_validation, expression)
    source_accepts_actual = not source_errors
    assert source_accepts_actual is source_accepts

    sandbox = ExpressionSandbox()
    ours_accept = sandbox.validate(expression, known_names={"susceptibility"}) == ()
    assert ours_accept is source_accepts


#: 本轮加严组：源产品不拦，本轮拦（不混进「一致」里充数）。
STRICTER_CASES = [
    ("import os", "SANDBOX_IMPORT_FORBIDDEN"),
    ("(x := 1)", "SANDBOX_ASSIGNMENT_FORBIDDEN"),
]


@pytest.mark.parametrize(("expression", "expected_code"), STRICTER_CASES)
def test_stricter_than_source(source_validation, expression, expected_code):
    """本轮加严组：源产品放行、本轮拒绝 —— 单列，不与共享组混算一致率。"""

    source_errors = _source_errors(source_validation, expression)
    assert source_errors == [], f"源产品本应放行，实际报了 {source_errors}"

    sandbox = ExpressionSandbox()
    issues = sandbox.validate(expression, known_names={"susceptibility"})
    assert expected_code in _codes(issues)


# ---------------------------------------------------------------------------
# 八、CLI 通道
# ---------------------------------------------------------------------------


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    from infection_scan.cli import main

    import io
    import contextlib

    stdout = io.StringIO()
    stderr = io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = main(argv)
    return int(code), stdout.getvalue(), stderr.getvalue()


def test_cli_expr_evaluates_a_valid_expression():
    code, out, _err = _run_cli(
        [
            "expr",
            "--expr",
            "present(susceptibility) and size(susceptibility) > 0",
            "--context",
            '{"susceptibility": []}',
        ]
    )
    assert code == 0
    assert "体检：通过" in out
    assert "求值：False" in out


def test_cli_expr_rejects_with_exit_code_2():
    """被拒 → 退出码 2（不是「跑完了」），并把错误码打在输出里。"""

    code, out, err = _run_cli(["expr", "--expr", "import os"])
    assert code == 2
    assert "SANDBOX_IMPORT_FORBIDDEN" in out
    assert "不进入判定链" in err


def test_cli_expr_check_only_does_not_evaluate():
    code, out, _err = _run_cli(
        [
            "expr",
            "--expr",
            "present(susceptibility)",
            "--context",
            '{"susceptibility": []}',
            "--check-only",
        ]
    )
    assert code == 0
    assert "求值" not in out


def test_cli_expr_lists_functions_and_samples():
    code, out, _err = _run_cli(["expr", "--list-functions"])
    assert code == 0
    assert "present" in out
    code, out, _err = _run_cli(["expr", "--list-samples"])
    assert code == 0
    assert "culture-core-complete" in out


def test_cli_expr_reads_a_case_fact_from_corpus():
    code, out, _err = _run_cli(
        [
            "expr",
            "--expr",
            "present(susceptibility) and size(susceptibility) > 0",
            "--case-file",
            str(PROJECT_ROOT / "tests" / "samples" / "语料_病例事实.jsonl"),
            "--case-id",
            "CORPUS-0001",
        ]
    )
    assert code == 0
    assert "求值：" in out
