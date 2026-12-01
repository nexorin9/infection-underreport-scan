"""五要素检查器的注册表与**注册期**入参校验。

**这一层的来历**：源产品把「工具」注册进一张表，每个工具在类定义时就声明
``inputs``（字段名 → 类型 / 说明），注册即校验——写错的工具在**注册时**就报错，
不是运行时才崩；跑之前还要按声明的类型逐个校验入参。本轮把这个机制改写到
「要素齐备口径检查器」上：

* :class:`ElementChecker` —— 要素检查器基类。子类声明 ``element`` /
  ``inputs`` / ``source_views`` / ``basis_ref``；类一建成就跑
  :func:`validate_checker_class`，schema 非法当场抛 ``TypeError``。
* :class:`CheckerRegistry` —— 注册表。重复注册同名要素报错；可枚举、取。
* :func:`validate_record_inputs` —— 运行期入参校验：类型不符 / 必填缺失
  → 该要素判 ``undetermined``（**拒判，不猜**），绝不静默当成齐备。

**为什么入参 schema 要写死**：院内口径里「哪些字段是必填」「值域是什么」
是院感科与信息科反复对账的地方，写在代码注释里没人看，写成 schema 就能在
注册时与运行期各拦一道。

**与源产品语义的差异（有意为之，均在 docs/CHECKERS.md 写明）**：

============================  ==========================  ==========================
关注点                        源产品                      本轮
============================  ==========================  ==========================
入参类型白名单                JSON Schema 风格 10 类       同样式 10 类 **+ date / datetime**
入参是否必须写说明            是（缺键即报错）            是（说明为空即报错）
声明的入参名与被调对象对得上   forward 形参名 == inputs 键  inputs 键 ⊆ 统一结构 CaseRecord 字段
标识名形态                    合法 Python 标识符          kebab-case（名称会进步骤账与幂等键）
空 inputs                     源产品不拦                  **本轮拦**（拦不住等于没声明）
「声明了值域但取值为空」       源产品无此概念              **本轮拦**
============================  ==========================  ==========================
"""

from __future__ import annotations

import abc
import datetime as dt
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Iterator, Mapping, Sequence

from .verdict import RULE_VERSION, VERDICT_VALUES

if TYPE_CHECKING:  # pragma: no cover - 仅供类型检查，避免与 rules.py 形成环
    from ..normalize import CaseRecord
    from .rules import Verdict

#: 允许出现在 ``inputs`` 里的类型白名单。类型名刻意用 JSON Schema 风格的
#: 字符串，这样 schema 可以直接落成机读 JSON 供院方核对。
#: 源产品的白名单是 10 类；本轮多了 ``date`` / ``datetime`` 两类——
#: 院内口径里「送检日期」「回报时间」本身就是日期型，混进字符串里就会出现
#: 「日期存成自由文本」这种没法判的记录。
AUTHORIZED_TYPES: tuple[str, ...] = (
    "string",
    "integer",
    "number",
    "boolean",
    "date",
    "datetime",
    "array",
    "object",
    "any",
    "null",
)

#: 判定结论取值域与口径版本的**真源**在 ``checkers/verdict.py``（那里还有四值
#: 语义、判定算子优先级与结论生成契约）。此处转发一次，避免同一套取值域在多个
#: 文件里各写一份而漂移。
#: 口径版本进幂等键（case_key|period|rule_version），升版后旧幂等键不得误命中；
#: 口径规则表本体见 ``checkers/rules.py``。

#: 五要素名（与院内「医院感染监测」五要素一一对应）
ELEMENTS: tuple[str, ...] = ("诊断", "培养", "手术", "抗菌药物", "体温")

#: 检查器标识的形态：kebab-case。名称会进步骤账、幂等键与界面证据卡，
#: 所以要求短、稳定、可读。
NAME_PATTERN = re.compile(r"^[a-z][a-z0-9]*(-[a-z0-9]+)*$")

#: 注册期稳定错误码（界面与 ``doctor`` 自检按错误码归类，不解析文案）
SCHEMA_ERROR_CODES: dict[str, str] = {
    "CHECKER_SCHEMA_INVALID": "检查器类声明缺失或形态不符",
    "CHECKER_NAME_INVALID": "检查器标识不是合法的 kebab-case",
    "CHECKER_ELEMENT_UNKNOWN": "要素不在五要素内",
    "CHECKER_INPUTS_EMPTY": "未声明入参 schema 或 schema 为空",
    "CHECKER_INPUT_TYPE_UNKNOWN": "入参类型不在白名单内",
    "CHECKER_INPUT_DESCRIPTION_MISSING": "入参未写明说明（缺了谁也不知道缺的是什么）",
    "CHECKER_REQUIRED_FIELD_MISSING": "声明的入参不存在于统一结构 CaseRecord",
    "CHECKER_ENUM_EMPTY": "声明了值域但取值为空（等于没约束）",
    "CHECKER_ENUM_SINGLE": "值域只有一个取值（等于没约束）",
    "CHECKER_ENUM_TYPE_INVALID": "值域取值不是字符串",
    "CHECKER_SOURCE_VIEWS_EMPTY": "未声明来源视图（结论说不清读了哪几张表）",
    "CHECKER_DUPLICATE_ELEMENT": "同名要素重复注册",
    "CHECKER_DUPLICATE_NAME": "检查器标识重复注册",
}


def _is_date(value: Any) -> bool:
    return isinstance(value, dt.date) and not isinstance(value, dt.datetime)


#: 各声明类型对应的运行时判定（``datetime`` 不算 ``date``）
_TYPE_PREDICATES: dict[str, Any] = {
    "string": lambda value: isinstance(value, str),
    "integer": lambda value: isinstance(value, int) and not isinstance(value, bool),
    "number": lambda value: isinstance(value, (int, float)) and not isinstance(value, bool),
    "boolean": lambda value: isinstance(value, bool),
    "date": _is_date,
    "datetime": lambda value: isinstance(value, dt.datetime),
    "array": lambda value: isinstance(value, (list, tuple)),
    "object": lambda value: isinstance(value, dict),
    "any": lambda value: True,
    "null": lambda value: value is None,
}


@dataclass(frozen=True)
class InputField:
    """一个入参字段的类型化声明。

    * ``type`` —— 必须在 :data:`AUTHORIZED_TYPES` 白名单内；可以是单个类型名，
      也可以是一组类型名（任一类型命中即算类型相符）。
    * ``required`` —— 必填；运行期缺失 → 拒判（``undetermined``）
    * ``enum`` —— 值域；非空时取值越界 → 冲突（``conflict``）
    """

    name: str
    type: str | tuple[str, ...]
    description: str
    required: bool = False
    enum: tuple[str, ...] = ()

    @property
    def types(self) -> tuple[str, ...]:
        """归一后的类型元组。"""

        if isinstance(self.type, str):
            return (self.type,)
        return tuple(self.type)

    def accepts(self, value: Any) -> bool:
        """运行期类型判定：任一声明类型命中即算相符。"""

        return any(_TYPE_PREDICATES[t](value) for t in self.types if t in _TYPE_PREDICATES)

    def as_spec(self) -> dict[str, Any]:
        """机读形态（可落 JSON 供院方核对）。"""

        return {
            "type": self.type if isinstance(self.type, str) else list(self.types),
            "description": self.description,
            "required": self.required,
            "enum": list(self.enum),
        }


class CheckerSchemaError(TypeError):
    """注册期 schema 非法。

    继承 ``TypeError``（与源产品的报错类型一致），并带稳定错误码
    ``code``——界面与 ``doctor`` 自检按错误码归类，不去解析文案。
    """

    def __init__(self, message: str, code: str = "CHECKER_SCHEMA_INVALID") -> None:
        super().__init__(message)
        self.code = code


#: 统一结构 CaseRecord 的字段名缓存（延迟导入，避免与 normalize 形成环）
_RECORD_FIELDS: frozenset[str] | None = None


def record_field_names() -> frozenset[str]:
    """统一结构 ``CaseRecord`` 的字段名集合。

    检查器声明的入参名必须落在统一结构内——否则这条检查器永远拿不到它要的
    字段，判出来的结论没有意义。源产品对应的机制是「forward 形参名必须与
    inputs 键一致」，本轮改成「inputs 键必须落在统一结构字段内」。
    """

    global _RECORD_FIELDS
    if _RECORD_FIELDS is None:
        from ..normalize import CaseRecord  # 局部导入：normalize 不依赖 checkers

        _RECORD_FIELDS = frozenset(CaseRecord.__dataclass_fields__)
    return _RECORD_FIELDS


def _read_field(field: Any) -> tuple[Any, str, bool, tuple[str, ...], bool]:
    """把两种声明形态（``InputField`` / dict）读成同一组值。

    返回 ``(type, description, required, enum, enum_declared)``；最后一项用来
    区分「没声明值域」与「声明了值域但取值为空」——后者是错误，前者不是。
    """

    if isinstance(field, InputField):
        return (
            field.type,
            field.description,
            field.required,
            tuple(field.enum),
            bool(field.enum),
        )
    if isinstance(field, dict):
        enum_declared = "enum" in field
        return (
            field.get("type"),
            field.get("description", ""),
            bool(field.get("required", False)),
            tuple(field.get("enum", ()) or ()),
            enum_declared,
        )
    raise CheckerSchemaError(
        f"入参声明非法：应为 InputField 或 dict，当前为 {type(field).__name__}",
        "CHECKER_SCHEMA_INVALID",
    )


def validate_checker_class(cls: type) -> None:
    """注册期校验：检查器类的声明是否自洽。

    校验项（每条都带稳定错误码，异常类型统一为 :class:`TypeError`）：

    1. ``element`` / ``name`` / ``description`` / ``basis_ref`` 必须非空字符串
    2. ``name`` 必须是 kebab-case 标识
    3. ``element`` 必须落在五要素内
    4. ``inputs`` 必须是非空字典
    5. 每个入参的类型必须在白名单内（附期望白名单）
    6. 每个入参都必须写明说明
    7. 声明了值域但取值为空 / 值域只有一个取值 → 报错（等于没约束）
    8. 入参名必须存在于统一结构 ``CaseRecord``（附期望字段清单）
    9. ``source_views`` 必须非空——一条结论若说不清读了哪几张表，就没法复核
    """

    for attr in ("element", "name", "description", "basis_ref"):
        value = getattr(cls, attr, None)
        if not isinstance(value, str) or not value.strip():
            raise CheckerSchemaError(
                f"检查器 {cls.__name__} 必须声明非空字符串属性 {attr}，当前为 {value!r}",
                "CHECKER_SCHEMA_INVALID",
            )

    if not NAME_PATTERN.match(cls.name):
        raise CheckerSchemaError(
            f"检查器 {cls.__name__} 的 name={cls.name!r} 不是合法的 kebab-case 标识"
            "（小写字母、数字与连字符，如 diagnosis-element）",
            "CHECKER_NAME_INVALID",
        )

    if cls.element not in ELEMENTS:
        raise CheckerSchemaError(
            f"检查器 {cls.__name__} 的 element={cls.element!r} 不在五要素 {ELEMENTS} 内",
            "CHECKER_ELEMENT_UNKNOWN",
        )

    inputs = getattr(cls, "inputs", None)
    if not isinstance(inputs, dict) or not inputs:
        raise CheckerSchemaError(
            f"检查器 {cls.__name__} 必须声明非空 inputs schema，当前为 {inputs!r}",
            "CHECKER_INPUTS_EMPTY",
        )

    available = record_field_names()
    for field_name, field in inputs.items():
        spec_type, description, required, enum, enum_declared = _read_field(field)

        if not isinstance(spec_type, (str, list, tuple)):
            raise CheckerSchemaError(
                f"检查器 {cls.__name__} 的入参 {field_name!r} 类型声明必须是字符串或字符串列表，"
                f"当前为 {type(spec_type).__name__}",
                "CHECKER_INPUT_TYPE_UNKNOWN",
            )
        declared_types = (
            (spec_type,) if isinstance(spec_type, str) else tuple(spec_type or ())
        )
        if not declared_types or any(t not in AUTHORIZED_TYPES for t in declared_types):
            raise CheckerSchemaError(
                f"检查器 {cls.__name__} 的入参 {field_name!r} 类型 {spec_type!r} 不在白名单 "
                f"{AUTHORIZED_TYPES} 内",
                "CHECKER_INPUT_TYPE_UNKNOWN",
            )

        if not str(description).strip():
            raise CheckerSchemaError(
                f"检查器 {cls.__name__} 的入参 {field_name!r} 必须写明 description"
                "（缺了谁也不知道缺的是什么）",
                "CHECKER_INPUT_DESCRIPTION_MISSING",
            )

        if enum_declared and not enum:
            raise CheckerSchemaError(
                f"检查器 {cls.__name__} 的入参 {field_name!r} 声明了值域但取值为空，等于没约束",
                "CHECKER_ENUM_EMPTY",
            )
        if len(enum) == 1:
            raise CheckerSchemaError(
                f"检查器 {cls.__name__} 的入参 {field_name!r} 值域只有一个取值，等于没约束",
                "CHECKER_ENUM_SINGLE",
            )
        if any(not isinstance(value, str) for value in enum):
            raise CheckerSchemaError(
                f"检查器 {cls.__name__} 的入参 {field_name!r} 值域取值必须是字符串",
                "CHECKER_ENUM_TYPE_INVALID",
            )

        if field_name not in available:
            raise CheckerSchemaError(
                f"检查器 {cls.__name__} 的入参 {field_name!r} 不在统一结构 CaseRecord 的字段内；"
                f"可用字段：{sorted(available)}",
                "CHECKER_REQUIRED_FIELD_MISSING",
            )

    source_views = getattr(cls, "source_views", None)
    if not isinstance(source_views, (tuple, list)) or not source_views:
        raise CheckerSchemaError(
            f"检查器 {cls.__name__} 必须声明非空 source_views（结论要说得清读了哪几张表）",
            "CHECKER_SOURCE_VIEWS_EMPTY",
        )


def validate_record_inputs(
    checker: type,
    record: CaseRecord,
) -> list[str]:
    """运行期入参**类型**校验。

    返回类型与声明不符的字段清单。调用方据此判 ``undetermined``（拒判，不猜）：

    * 字段缺失（``None``）不算类型问题——「缺要素」是要素语义，由各要素检查器
      自己判 ``missing`` 还是 ``undetermined``；
    * 取值越界也不在这里判——越界要报 ``conflict``（附差集内容），同样是要素语义。

    这里只拦一件事：**记录里的东西根本不是声明的那种类型**（比如送检日期存成
    一段自由文本）。这种记录拿来判要素等于猜，直接拒判。
    """

    problems: list[str] = []
    for field_name, field in checker.inputs.items():
        spec_type, _description, _required, _enum, _enum_declared = _read_field(field)
        value = getattr(record, field_name, None)
        if value is None:
            continue
        declared_types = (
            (spec_type,) if isinstance(spec_type, str) else tuple(spec_type or ())
        )
        predicates = [_TYPE_PREDICATES[t] for t in declared_types if t in _TYPE_PREDICATES]
        if not predicates or any(predicate(value) for predicate in predicates):
            continue
        problems.append(
            f"{field_name} 声明为 {'/'.join(declared_types)}，实际为 {type(value).__name__}"
        )
    return problems


class ElementChecker(abc.ABC):
    """要素检查器基类。

    子类必须声明：

    * ``element`` —— 五要素之一（诊断 / 培养 / 手术 / 抗菌药物 / 体温）
    * ``name`` —— 检查器标识（kebab-case）
    * ``description`` —— 一句话说明这个检查器判什么
    * ``inputs`` —— 入参 schema（``{字段名: InputField}``）
    * ``source_views`` —— 本检查器读哪几张表（结论的来源清单）
    * ``basis_ref`` —— 依据条款号（WS/T 312—2023 的节/附录条目）

    并实现 :meth:`check`。
    """

    element: str = ""
    name: str = ""
    description: str = ""
    inputs: dict[str, InputField] = {}
    source_views: tuple[str, ...] = ()
    basis_ref: str = ""

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        # 注册即校验：类定义的那一刻就验 schema，不等到运行时。
        validate_checker_class(cls)

    @abc.abstractmethod
    def check(self, record: CaseRecord, source_views: Sequence[str] | None = None) -> Verdict:
        """对一个病例记录判一个要素，返回带依据的结论。"""

    def input_spec(self) -> dict[str, Any]:
        """本检查器的机读入参 schema（可落 JSON 供院方核对）。"""

        spec: dict[str, Any] = {}
        for field_name, field in self.inputs.items():
            spec_type, description, required, enum, _declared = _read_field(field)
            spec[field_name] = {
                "type": spec_type if isinstance(spec_type, str) else list(spec_type or ()),
                "description": description,
                "required": required,
                "enum": list(enum),
            }
        return spec

    def run(self, record: CaseRecord, source_views: Sequence[str] | None = None) -> Verdict:
        """运行一次判定（供判定链与评测脚本调用）。

        先做运行期入参**类型**校验：记录里的东西根本不是声明的那种类型时，
        直接判 ``undetermined``（拒判，不猜），不进入要素算子。
        """

        problems = validate_record_inputs(type(self), record)
        if problems:
            from .rules import Verdict as _Verdict  # 局部导入，避免与 rules 形成环

            return _Verdict(
                case_key=record.case_key,
                element=self.element,
                verdict="undetermined",
                basis_ref=f"{self.basis_ref}@{RULE_VERSION}",
                source_views=tuple(source_views or self.source_views),
                duration_ms=0.0,
                detail="入参类型与声明不符，拒判（不猜）：" + "；".join(problems),
                rule_id=f"{self.name}-input-type",
                rule_version=RULE_VERSION,
            )
        return self.check(record, source_views=tuple(source_views or self.source_views))


class CheckerRegistry:
    """检查器注册表：按要素名索引，拒绝重复注册。"""

    def __init__(self) -> None:
        self._checkers: dict[str, ElementChecker] = {}

    def register(self, checker: ElementChecker) -> ElementChecker:
        """注册一个检查器；同名要素或同名标识重复注册 → 报错（不静默覆盖）。"""

        if not isinstance(checker, ElementChecker):
            raise CheckerSchemaError(
                f"注册对象必须是 ElementChecker 实例，当前为 {type(checker).__name__}",
                "CHECKER_SCHEMA_INVALID",
            )
        element = getattr(checker, "element", "")
        if not element:
            raise CheckerSchemaError(
                f"检查器 {checker!r} 没有 element，无法注册",
                "CHECKER_SCHEMA_INVALID",
            )
        if element in self._checkers:
            raise CheckerSchemaError(
                f"要素 {element!r} 已注册过检查器 {self._checkers[element].name!r}，"
                f"不允许重复注册 {getattr(checker, 'name', checker)!r}",
                "CHECKER_DUPLICATE_ELEMENT",
            )
        for other in self._checkers.values():
            if other.name == checker.name:
                raise CheckerSchemaError(
                    f"检查器标识 {checker.name!r} 已被要素 {other.element!r} 使用，"
                    "不允许重复注册（标识会进步骤账与幂等键）",
                    "CHECKER_DUPLICATE_NAME",
                )
        self._checkers[element] = checker
        return checker

    def get(self, element: str) -> ElementChecker:
        """按要素名取检查器；未注册 → 报错（不静默跳过）。"""

        try:
            return self._checkers[element]
        except KeyError as exc:
            raise KeyError(
                f"要素 {element!r} 未注册检查器；已注册：{sorted(self._checkers)}"
            ) from exc

    def elements(self) -> tuple[str, ...]:
        """已注册的五要素（按固定顺序，未注册的排在后面）。"""

        ordered = tuple(e for e in ELEMENTS if e in self._checkers)
        rest = tuple(sorted(set(self._checkers) - set(ordered)))
        return ordered + rest

    def as_mapping(self) -> Mapping[str, ElementChecker]:
        return dict(self._checkers)

    def schema_spec(self) -> dict[str, Any]:
        """整张注册表的机读 schema（可落 JSON 供院方与界面核对）。"""

        return {
            "rule_version": RULE_VERSION,
            "authorized_types": list(AUTHORIZED_TYPES),
            "elements": [
                {
                    "element": self._checkers[element].element,
                    "name": self._checkers[element].name,
                    "description": self._checkers[element].description,
                    "basis_ref": self._checkers[element].basis_ref,
                    "source_views": list(self._checkers[element].source_views),
                    "inputs": self._checkers[element].input_spec(),
                }
                for element in self.elements()
            ],
        }

    def __contains__(self, element: object) -> bool:
        return element in self._checkers

    def __len__(self) -> int:
        return len(self._checkers)

    def __iter__(self) -> Iterator[ElementChecker]:
        return iter(self._checkers.values())


#: 全局注册表（模块导入时由 ``checkers.rules`` 填入五个要素检查器）
REGISTRY = CheckerRegistry()
