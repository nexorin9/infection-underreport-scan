"""五要素检查器注册表与**注册期**校验的测试。

**为什么要有这一层**：院内口径里「哪些字段必填」「值域是什么」是院感科与
信息科反复对账的地方。写在代码注释里没人看，写成 schema 就能在**注册时**
拦一道（类定义即校验，import 就报错），运行期再按声明的类型拦一道。

本文件还做一件对照测试：把同一批「坏 schema」分别喂给**源产品的工具注册
校验**与本轮的实现，逐条比对「接不接受」的判定是否一致；源产品没覆盖、
本轮加严的地方单列一组，不混进「一致」里充数。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]

#: 源产品参考代码（只读）。本轮产品代码不依赖它，只在测试里作为对照基准。
SOURCE_SRC_DIR = PROJECT_ROOT.parent / "github_ref" / "smolagents" / "src"


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------


#: 对照测试用的合法入参声明（本轮侧）
_PROBE_INPUTS = {
    "culture_send_date": {"type": "date", "description": "送检日期"},
}


def _make_forward(param_names: tuple[str, ...]):
    """造一个形参名固定的 ``forward``（源产品会校验形参名与 inputs 键一致）。"""

    source = "def forward(self, " + ", ".join(f"{p}: str" for p in param_names) + ") -> str:\n    return ''\n"
    namespace: dict[str, Any] = {}
    exec(source, namespace)  # noqa: S102 - 测试内造函数，参数名固定来自用例表
    return namespace["forward"]


def _build_checker(spec: dict[str, Any]):
    """按用例表造一个要素检查器类；类定义即触发注册期校验。"""

    from infection_scan.checkers.registry import ElementChecker

    namespace = {
        "element": spec.get("element", "体温"),
        "name": spec.get("name", "probe-element"),
        "description": spec.get("description", "对照测试用探针检查器"),
        "inputs": spec.get("inputs", {}),
        "source_views": spec.get("source_views", ("HIS_诊断视图",)),
        "basis_ref": spec.get("basis_ref", "WS/T 312—2023 附录 A.2.1"),
        "check": lambda self, record, source_views=None: None,
    }
    return type("ProbeChecker", (ElementChecker,), namespace)


def _ours_decision(spec: dict[str, Any]) -> tuple[str, str, str]:
    """本轮实现的判定：``(accept|reject, 异常类名, 异常文案)``。"""

    try:
        _build_checker(spec)
    except Exception as exc:  # noqa: BLE001 - 测试要拿到任何异常形态
        return ("reject", type(exc).__name__, str(exc))
    return ("accept", "", "")


def _source_decision(source_tools, spec: dict[str, Any]) -> tuple[str, str, str]:
    """源产品的判定：``(accept|reject, 异常类名, 异常文案)``。"""

    inputs = spec["inputs"]
    params = spec.get("forward_params", tuple(inputs))
    namespace = {
        "name": spec["name"],
        "description": spec.get("description", "对照测试用探针工具"),
        "inputs": inputs,
        "output_type": spec.get("output_type", "string"),
        "forward": _make_forward(params),
    }
    try:
        probe_cls = type("ProbeTool", (source_tools.Tool,), namespace)
        probe_cls()
    except Exception as exc:  # noqa: BLE001 - 测试要拿到任何异常形态
        return ("reject", type(exc).__name__, str(exc))
    return ("accept", "", "")


@pytest.fixture(scope="module")
def source_tools():
    """载入源产品的工具注册模块（只读参考；不可用时跳过对照测试）。"""

    if str(SOURCE_SRC_DIR) not in sys.path:
        sys.path.insert(0, str(SOURCE_SRC_DIR))
    try:
        import smolagents.tools as module
    except Exception as exc:  # pragma: no cover - 参考代码不在场时跳过
        pytest.skip(f"源产品参考代码不可用（{exc}），跳过对照测试")
    return module


# ---------------------------------------------------------------------------
# 注册期校验：非法 schema 必抛 TypeError
# ---------------------------------------------------------------------------

INVALID_SCHEMAS: list[tuple[str, dict[str, Any], str, str]] = [
    (
        "未知类型",
        {"inputs": {"culture_send_date": {"type": "text", "description": "送检日期"}}},
        "CHECKER_INPUT_TYPE_UNKNOWN",
        "culture_send_date",
    ),
    (
        "类型声明不是字符串",
        {"inputs": {"culture_send_date": {"type": 123, "description": "送检日期"}}},
        "CHECKER_INPUT_TYPE_UNKNOWN",
        "culture_send_date",
    ),
    (
        "必填入参缺说明",
        {"inputs": {"culture_send_date": {"type": "date", "description": "   "}}},
        "CHECKER_INPUT_DESCRIPTION_MISSING",
        "culture_send_date",
    ),
    (
        "入参缺说明键",
        {"inputs": {"culture_send_date": {"type": "date"}}},
        "CHECKER_INPUT_DESCRIPTION_MISSING",
        "culture_send_date",
    ),
    (
        "值域声明为空",
        {
            "inputs": {
                "infection_relation": {
                    "type": "string",
                    "description": "感染与原发疾病的关系",
                    "enum": [],
                }
            }
        },
        "CHECKER_ENUM_EMPTY",
        "infection_relation",
    ),
    (
        "值域只有一个取值",
        {
            "inputs": {
                "infection_relation": {
                    "type": "string",
                    "description": "感染与原发疾病的关系",
                    "enum": ["无影响"],
                }
            }
        },
        "CHECKER_ENUM_SINGLE",
        "infection_relation",
    ),
    (
        "值域取值不是字符串",
        {
            "inputs": {
                "infection_relation": {
                    "type": "string",
                    "description": "感染与原发疾病的关系",
                    "enum": ["无影响", 3],
                }
            }
        },
        "CHECKER_ENUM_TYPE_INVALID",
        "infection_relation",
    ),
    (
        "入参不存在于统一结构",
        {"inputs": {"not_a_record_field": {"type": "string", "description": "并不存在的字段"}}},
        "CHECKER_REQUIRED_FIELD_MISSING",
        "not_a_record_field",
    ),
    ("未声明入参 schema", {"inputs": {}}, "CHECKER_INPUTS_EMPTY", "inputs"),
    (
        "要素不在五要素内",
        {"element": "院感登记", "inputs": {"temperature": {"type": "array", "description": "体温"}}},
        "CHECKER_ELEMENT_UNKNOWN",
        "院感登记",
    ),
    (
        "未声明来源视图",
        {
            "source_views": (),
            "inputs": {"temperature": {"type": "array", "description": "体温"}},
        },
        "CHECKER_SOURCE_VIEWS_EMPTY",
        "source_views",
    ),
    (
        "标识不是 kebab-case",
        {
            "name": "probe_element",
            "inputs": {"temperature": {"type": "array", "description": "体温"}},
        },
        "CHECKER_NAME_INVALID",
        "probe_element",
    ),
    (
        "缺依据条款号",
        {
            "basis_ref": "",
            "inputs": {"temperature": {"type": "array", "description": "体温"}},
        },
        "CHECKER_SCHEMA_INVALID",
        "basis_ref",
    ),
]


@pytest.mark.parametrize("label,spec,expected_code,expected_field", INVALID_SCHEMAS)
def test_invalid_schema_raises_type_error(label, spec, expected_code, expected_field):
    """注册期校验：非法 schema 在**类定义那一刻**就抛 TypeError（附期望字段名）。"""

    from infection_scan.checkers.registry import CheckerSchemaError

    with pytest.raises(TypeError) as excinfo:
        _build_checker(spec)

    assert isinstance(excinfo.value, CheckerSchemaError), label
    assert excinfo.value.code == expected_code, f"{label}: {excinfo.value}"
    assert expected_field in str(excinfo.value), f"{label}: 报错文案要指出是哪个字段"


def test_valid_schema_registers_successfully():
    """合法 schema 注册成功；类可实例化且带机读入参说明。"""

    from infection_scan.checkers.registry import ElementChecker

    checker_cls = _build_checker(
        {
            "element": "培养",
            "name": "probe-element",
            "inputs": {
                "specimen_type": {"type": "string", "description": "病原体培养标本名称"},
                "culture_send_date": {"type": "date", "description": "送检日期"},
            },
        }
    )
    assert issubclass(checker_cls, ElementChecker)
    instance = checker_cls()
    spec = instance.input_spec()
    assert spec["specimen_type"]["type"] == "string"
    assert spec["specimen_type"]["description"] == "病原体培养标本名称"
    assert spec["culture_send_date"]["type"] == "date"


def test_registry_enumerates_five_element_checkers():
    """注册表可枚举出五个要素检查器，且顺序固定。"""

    from infection_scan.checkers.registry import ELEMENTS, REGISTRY

    assert REGISTRY.elements() == ELEMENTS
    assert len(REGISTRY) == 5
    for element in ELEMENTS:
        checker = REGISTRY.get(element)
        assert checker.inputs, f"{element} 检查器没声明入参 schema"
        assert checker.source_views, f"{element} 检查器没声明来源视图"
        assert checker.basis_ref.startswith("WS/T 312—2023 "), checker.basis_ref


def test_registry_schema_spec_is_machine_readable():
    """整张注册表的机读 schema 可落 JSON（五要素 × 入参 × 值域）。"""

    from infection_scan.checkers.registry import REGISTRY

    spec = REGISTRY.schema_spec()
    payload = json.dumps(spec, ensure_ascii=False)
    assert len(payload) > 500
    assert [item["element"] for item in spec["elements"]] == [
        "诊断",
        "培养",
        "手术",
        "抗菌药物",
        "体温",
    ]
    for item in spec["elements"]:
        assert item["basis_ref"].startswith("WS/T 312—2023 ")
        assert item["source_views"]
        assert item["inputs"]


def test_declared_inputs_exist_on_case_record():
    """每个检查器声明的入参名都存在于统一结构 CaseRecord。"""

    from infection_scan.checkers.registry import REGISTRY, record_field_names

    available = record_field_names()
    for checker in REGISTRY:
        for field_name in checker.inputs:
            assert field_name in available, f"{checker.name} 声明了不存在的字段 {field_name}"


# ---------------------------------------------------------------------------
# 重复注册
# ---------------------------------------------------------------------------


def test_duplicate_element_registration_raises():
    """同名要素重复注册 → 明确报错（不静默覆盖）。"""

    from infection_scan.checkers.registry import CheckerRegistry, CheckerSchemaError

    registry = CheckerRegistry()
    registry.register(_build_checker({"element": "体温", "name": "first-element", "inputs": _PROBE_INPUTS})())
    with pytest.raises(CheckerSchemaError) as excinfo:
        registry.register(_build_checker({"element": "体温", "name": "second-element", "inputs": _PROBE_INPUTS})())
    assert excinfo.value.code == "CHECKER_DUPLICATE_ELEMENT"
    assert "体温" in str(excinfo.value)


def test_duplicate_name_registration_raises():
    """检查器标识重复注册（跨要素）→ 明确报错（标识会进步骤账与幂等键）。"""

    from infection_scan.checkers.registry import CheckerRegistry, CheckerSchemaError

    registry = CheckerRegistry()
    registry.register(_build_checker({"element": "体温", "name": "same-element", "inputs": _PROBE_INPUTS})())
    with pytest.raises(CheckerSchemaError) as excinfo:
        registry.register(_build_checker({"element": "诊断", "name": "same-element", "inputs": _PROBE_INPUTS})())
    assert excinfo.value.code == "CHECKER_DUPLICATE_NAME"
    assert "same-element" in str(excinfo.value)


def test_register_rejects_non_checker_object():
    """注册非检查器对象 → 报错。"""

    from infection_scan.checkers.registry import CheckerRegistry, CheckerSchemaError

    registry = CheckerRegistry()
    with pytest.raises(CheckerSchemaError) as excinfo:
        registry.register(object())  # type: ignore[arg-type]
    assert excinfo.value.code == "CHECKER_SCHEMA_INVALID"


def test_get_unregistered_element_raises():
    """取未注册的要素 → 报错并列出已注册项（不静默跳过）。"""

    from infection_scan.checkers.registry import CheckerRegistry

    registry = CheckerRegistry()
    with pytest.raises(KeyError) as excinfo:
        registry.get("体温")
    assert "体温" in str(excinfo.value)


# ---------------------------------------------------------------------------
# 运行期入参校验：类型不符 → 拒判（undetermined），不猜
# ---------------------------------------------------------------------------


def _make_record(**overrides):
    from infection_scan.normalize import CaseRecord

    base = dict(
        case_key="0123456789abcdef#1",
        inpatient_times=1,
        dept_code="0301",
        dept_name="呼吸内科",
        specimen_no="<SPECIMEN_NO_0001>",
        specimen_type="痰液",
        pathogen_name="铜绿假单胞菌",
    )
    base.update(overrides)
    return CaseRecord(**base)


def test_runtime_type_mismatch_is_undetermined():
    """记录里的字段类型与声明不符 → 判 undetermined（拒判，不猜），并写明是哪个字段。"""

    from infection_scan.checkers.registry import REGISTRY

    record = _make_record(culture_send_date="2026-01-20")  # 日期存成了自由文本
    verdict = REGISTRY.get("培养").run(record)
    assert verdict.verdict == "undetermined"
    assert "culture_send_date" in verdict.detail
    assert "拒判" in verdict.detail
    assert verdict.basis_ref.startswith("WS/T 312—2023 ")
    assert verdict.source_views


def test_runtime_well_typed_record_is_judged():
    """类型相符的记录正常进入要素算子，不会被注册层误拒。"""

    import datetime as dt

    from infection_scan.checkers.registry import REGISTRY

    record = _make_record(
        culture_send_date=dt.date(2026, 1, 20),
        culture_report_time=dt.datetime(2026, 1, 23, 9, 0),
        susceptibility=[{"drug": "美罗培南", "result": "耐药"}],
    )
    verdict = REGISTRY.get("培养").run(record)
    assert verdict.verdict in {"complete", "missing", "conflict", "undetermined"}
    assert verdict.verdict != "undetermined", verdict.detail
    assert verdict.basis_ref.startswith("WS/T 312—2023 ")
    assert verdict.source_views


# ---------------------------------------------------------------------------
# 对照测试：源产品的注册/入参校验 vs 本轮实现
# ---------------------------------------------------------------------------

#: 共享语义组：同一批坏 schema，源产品与本轮的「接受 / 拒绝」判定必须一致。
SHARED_SEMANTICS_CASES: list[dict[str, Any]] = [
    {
        "label": "合法 schema",
        "source": {
            "name": "probe_tool",
            "inputs": {"x": {"type": "string", "description": "入参"}},
        },
        "ours": {
            "name": "probe-element",
            "inputs": {"culture_send_date": {"type": "date", "description": "送检日期"}},
        },
    },
    {
        "label": "未知类型",
        "source": {
            "name": "probe_tool",
            "inputs": {"x": {"type": "text", "description": "入参"}},
        },
        "ours": {
            "name": "probe-element",
            "inputs": {"culture_send_date": {"type": "text", "description": "送检日期"}},
        },
    },
    {
        "label": "入参缺说明键",
        "source": {
            "name": "probe_tool",
            "inputs": {"x": {"type": "string"}},
        },
        "ours": {
            "name": "probe-element",
            "inputs": {"culture_send_date": {"type": "date"}},
        },
    },
    {
        "label": "类型声明不是字符串",
        "source": {
            "name": "probe_tool",
            "inputs": {"x": {"type": 123, "description": "入参"}},
        },
        "ours": {
            "name": "probe-element",
            "inputs": {"culture_send_date": {"type": 123, "description": "送检日期"}},
        },
    },
    {
        "label": "类型声明为字符串列表",
        "source": {
            "name": "probe_tool",
            "inputs": {"x": {"type": ["string", "null"], "description": "入参"}},
        },
        "ours": {
            "name": "probe-element",
            "inputs": {"culture_send_date": {"type": ["date", "null"], "description": "送检日期"}},
        },
    },
    {
        "label": "缺必填类属性（description）",
        "source": {
            "name": "probe_tool",
            "description": None,
            "inputs": {"x": {"type": "string", "description": "入参"}},
        },
        "ours": {
            "name": "probe-element",
            "description": None,
            "inputs": {"culture_send_date": {"type": "date", "description": "送检日期"}},
        },
    },
]


@pytest.mark.parametrize("case", SHARED_SEMANTICS_CASES, ids=[c["label"] for c in SHARED_SEMANTICS_CASES])
def test_shared_semantics_match_source(case, source_tools):
    """共享语义组：本轮与源产品对同一批 schema 的接受/拒绝判定逐条一致。"""

    source_decision = _source_decision(source_tools, case["source"])
    ours_decision = _ours_decision(case["ours"])

    assert source_decision[0] == ours_decision[0], (
        f"{case['label']}: 源产品判定 {source_decision}，本轮判定 {ours_decision}"
    )
    if ours_decision[0] == "reject":
        # 本轮统一抛 TypeError（CheckerSchemaError 继承 TypeError）。
        assert ours_decision[1] == "CheckerSchemaError", ours_decision
        from infection_scan.checkers.registry import CheckerSchemaError

        assert issubclass(CheckerSchemaError, TypeError)


def test_source_rejects_what_we_reject_on_type_whitelist(source_tools):
    """类型白名单这条关键行为：源产品与本轮都用「类型必须在白名单内」拦。"""

    source_decision = _source_decision(
        source_tools,
        {"name": "probe_tool", "inputs": {"x": {"type": "text", "description": "入参"}}},
    )
    ours_decision = _ours_decision(
        {"name": "probe-element", "inputs": {"culture_send_date": {"type": "text", "description": "送检日期"}}}
    )
    assert source_decision[0] == "reject"
    assert ours_decision[0] == "reject"
    assert "AUTHORIZED_TYPES" in source_decision[2] or "must be one of" in source_decision[2]
    assert "AUTHORIZED_TYPES" in ours_decision[2] or "白名单" in ours_decision[2]


def test_source_rejects_what_we_reject_on_missing_description(source_tools):
    """缺必填报错这条关键行为：源产品与本轮都拦「入参没写说明」。"""

    source_decision = _source_decision(
        source_tools,
        {"name": "probe_tool", "inputs": {"x": {"type": "string"}}},
    )
    ours_decision = _ours_decision(
        {"name": "probe-element", "inputs": {"culture_send_date": {"type": "date"}}}
    )
    assert source_decision[0] == "reject"
    assert ours_decision[0] == "reject"


def test_hardened_cases_source_does_not_cover(source_tools):
    """本轮加严项：源产品不拦的，本轮在注册期就拦下（单列，不混进「一致」里）。"""

    from infection_scan.checkers.registry import CheckerSchemaError

    # ① 空 inputs：源产品放行，本轮拦（拦不住等于没声明口径）。
    source_decision = _source_decision(
        source_tools,
        {"name": "probe_tool", "inputs": {}, "forward_params": ()},
    )
    ours_decision = _ours_decision({"name": "probe-element", "inputs": {}})
    assert source_decision[0] == "accept", "源产品不拦空 inputs，本轮加严属有意为之"
    assert ours_decision[0] == "reject"
    assert ours_decision[1] == "CheckerSchemaError"

    # ② 声明了值域但取值为空。
    ours_decision = _ours_decision(
        {
            "name": "probe-element",
            "inputs": {
                "infection_relation": {"type": "string", "description": "关系", "enum": []}
            },
        }
    )
    assert ours_decision[0] == "reject"
    assert ours_decision[1] == "CheckerSchemaError"
    assert issubclass(CheckerSchemaError, TypeError)

    # ③ 入参名不存在于统一结构 CaseRecord。
    ours_decision = _ours_decision(
        {
            "name": "probe-element",
            "inputs": {"not_a_record_field": {"type": "string", "description": "并不存在"}},
        }
    )
    assert ours_decision[0] == "reject"
    assert ours_decision[1] == "CheckerSchemaError"

    # ④ 空字符串说明：源产品只判 None，放过空串；本轮判空串也拦
    #    （空说明等于没写，界面拿不出「缺的是什么」）。
    source_decision = _source_decision(
        source_tools,
        {
            "name": "probe_tool",
            "description": "",
            "inputs": {"x": {"type": "string", "description": "入参"}},
        },
    )
    ours_decision = _ours_decision(
        {
            "name": "probe-element",
            "description": "",
            "inputs": {"culture_send_date": {"type": "date", "description": "送检日期"}},
        }
    )
    assert source_decision[0] == "accept", "源产品放过空串说明，本轮加严属有意为之"
    assert ours_decision[0] == "reject"
    assert ours_decision[1] == "CheckerSchemaError"


def test_name_convention_divergence_is_documented(source_tools):
    """标识形态差异：源产品要合法 Python 标识符，本轮用 kebab-case（各按各的规则）。"""

    from infection_scan.checkers.registry import CheckerSchemaError

    # 源产品：带连字符的标识不合法。
    assert (
        _source_decision(
            source_tools,
            {"name": "probe-tool", "inputs": {"x": {"type": "string", "description": "入参"}}},
        )[0]
        == "reject"
    )
    # 源产品：下划线合法。
    assert (
        _source_decision(
            source_tools,
            {"name": "probe_tool", "inputs": {"x": {"type": "string", "description": "入参"}}},
        )[0]
        == "accept"
    )
    # 本轮：kebab-case 合法、下划线不合法。
    assert (
        _ours_decision(
            {
                "name": "probe-element",
                "inputs": {"culture_send_date": {"type": "date", "description": "送检日期"}},
            }
        )[0]
        == "accept"
    )
    with pytest.raises(CheckerSchemaError) as excinfo:
        _build_checker(
            {
                "name": "probe_element",
                "inputs": {"culture_send_date": {"type": "date", "description": "送检日期"}},
            }
        )
    assert excinfo.value.code == "CHECKER_NAME_INVALID"
