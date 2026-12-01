"""院内口径表达式 DSL 的 **AST 白名单受限求值沙箱**。

**这一层要解决什么**：院感科要自己写「要素齐备口径」（哪几个字段齐了才算这条
监测记录齐备），但口径是业务规则，不该让院方去改 Python 代码；同时口径又绝
不能变成「随手一段脚本」—— 表达式一旦能 import、能读文件、能 while 循环，口径
表就变成了一个能动的后门。

因此这一层做三件事，**都是「拒」而不是「放」**：

1. **静态体检**（:meth:`ExpressionSandbox.validate`）：把表达式解析成 AST，
   逐节点核对白名单 —— 出现 ``import`` / 未定义变量 / 未注册函数 / 属性访问 /
   lambda / 赋值 / f-string 一律**拒绝**，并给出**稳定错误码**。体检在口径
   **登记时**就跑（口径表加载期），不是等到跑病例才炸。
2. **受限求值**（:meth:`ExpressionSandbox.evaluate`）：只解释白名单节点，
   只认**已注册且声明为纯函数**的函数调用；运行期再兜一遍同样的三条硬拒绝
   （静态体检可能被绕过，运行期不许漏）。
3. **有界执行**：步数 / 耗时 / 操作数 / 输入长度 / 嵌套层级五个上限，超限抛
   **显式异常**（稳定错误码），不静默返回 ``False``。

**与源产品的机制对照**：源产品用 ``ast.NodeVisitor`` 在工具注册期做静态校验
（禁本地 import、禁引用未定义名、类属性须为字面量），并在本地执行器上设了
操作数上限与执行时长上限。本轮把这两条机制改写到「院内口径表达式」上：

============================  ==========================  ==========================
关注点                          源产品                      本轮
============================  ==========================  ==========================
静态校验时机                    工具注册时                  口径登记时
校验对象                        Python 方法源码             口径表达式（AST）
硬拒绝                        import / 未定义名            import / 未定义名 / **未注册函数**
执行上限                        操作数上限 + 执行时长上限     步数 / 时长 / 操作数 / 长度 / 层级
上限触发                        抛错                        抛错（**带稳定错误码**）
失败是否静默                    否                          **否**（不降级成 ``False``）
============================  ==========================  ==========================

**边界声明（重要）**：本受限求值层**不是安全边界**，与源产品对其本地执行器
的声明一致。它是一道**防手滑**的闸门——挡住「口径表达式里不小心写了 import /
while / 属性访问」这类事故，**不**承诺能抵御蓄意构造的绕过手法。院内口径表
的变更权限、变更审计与发布流程仍由院感科与信息科负责（见 ``docs/SANDBOX.md``）。

**三条硬拒绝的稳定错误码**：

* ``SANDBOX_IMPORT_FORBIDDEN`` —— 表达式里出现 import（本地导入一律禁止）
* ``SANDBOX_NAME_UNDEFINED`` —— 表达式引用了上下文里没有的变量
* ``SANDBOX_FUNCTION_NOT_REGISTERED`` —— 表达式调用了未注册的函数

任何一条命中都**不得**静默降级为 ``False``（那是「判不出」冒充「判为假」，
会把一条本该挂起交人工的病例直接推进补录队列）。
"""

from __future__ import annotations

import ast
import builtins
import datetime as dt
import inspect
import keyword
import time
import unicodedata
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping, Sequence

# ---------------------------------------------------------------------------
# 稳定错误码
# ---------------------------------------------------------------------------

#: 沙箱拒绝的稳定错误码 → 中文说明。
#:
#: 界面与 ``doctor`` 自检按错误码归类，**不解析文案**；文案可以改，错误码不能。
SANDBOX_ERROR_CODES: dict[str, str] = {
    # —— 硬拒绝三条 ——
    "SANDBOX_IMPORT_FORBIDDEN": "表达式里出现 import（本地导入一律禁止）",
    "SANDBOX_NAME_UNDEFINED": "表达式引用了上下文里没有的变量",
    "SANDBOX_FUNCTION_NOT_REGISTERED": "表达式调用了未注册的函数",
    # —— 语法与形态 ——
    "SANDBOX_SYNTAX_ERROR": "表达式语法不合法",
    "SANDBOX_EXPRESSION_TYPE_INVALID": "表达式不是文本",
    "SANDBOX_INPUT_TOO_LONG": "表达式源码超长",
    "SANDBOX_DEPTH_EXCEEDED": "表达式嵌套层级超过上限",
    "SANDBOX_NODE_NOT_ALLOWED": "表达式节点类型不在白名单内",
    "SANDBOX_ATTRIBUTE_FORBIDDEN": "表达式里出现属性访问",
    "SANDBOX_LAMBDA_FORBIDDEN": "表达式里出现 lambda",
    "SANDBOX_ASSIGNMENT_FORBIDDEN": "表达式里出现赋值",
    "SANDBOX_FSTRING_FORBIDDEN": "表达式里出现 f-string",
    "SANDBOX_ASYNC_FORBIDDEN": "表达式里出现异步语法",
    "SANDBOX_STARRED_FORBIDDEN": "表达式里出现解包",
    # —— 有界执行 ——
    "SANDBOX_STEPS_EXCEEDED": "求值步数超过上限",
    "SANDBOX_TIMEOUT": "求值耗时超过上限",
    "SANDBOX_OPERAND_LIMIT_EXCEEDED": "求值操作数超过上限",
    "SANDBOX_RECURSION_EXCEEDED": "求值递归层级过深",
    # —— 注册期 ——
    "SANDBOX_FUNCTION_ARITY_UNDECLARED": "注册函数未声明参数个数",
    "SANDBOX_FUNCTION_ARITY_MISMATCH": "调用实参与函数声明的参数个数不符",
    "SANDBOX_FUNCTION_DUPLICATE": "同名函数重复注册",
    "SANDBOX_FUNCTION_NAME_INVALID": "函数标识不合法",
    "SANDBOX_FUNCTION_PURITY_UNDECLARED": "注册函数未声明是否为纯函数",
    "SANDBOX_FUNCTION_IMPURE": "只接受纯函数（有副作用的函数不得进沙箱）",
    # —— 求值期语义 ——
    "SANDBOX_TYPE_ERROR": "表达式里的运算或比较不成立",
    "SANDBOX_DIVISION_BY_ZERO": "表达式里出现除零",
    "SANDBOX_SUBSCRIPT_ERROR": "表达式里取下标失败",
    "SANDBOX_RESULT_NOT_BOOL": "口径表达式的结果不是布尔值",
}


class SandboxError(Exception):
    """沙箱拒绝。

    带稳定错误码 ``code``（界面与 ``doctor`` 自检按错误码归类）与拒绝原因
    ``reason``（人读）。**拒绝一律抛错**，不降级成 ``False``。
    """

    def __init__(self, code: str, reason: str) -> None:
        super().__init__(f"[{code}] {reason}")
        self.code = code
        self.reason = reason


# ---------------------------------------------------------------------------
# 节点白名单
# ---------------------------------------------------------------------------

#: 允许出现在口径表达式里的 AST 节点类型（**显式枚举**，不靠默认放行）。
#:
#: 白名单只覆盖「算一条口径需要的最小集合」：字面量、比较、布尔运算、算术、
#: 条件表达式、集合/列表/字典构造、推导式（白名单子集）、下标与函数调用。
#: 赋值、循环、异常处理、属性访问、lambda 一律**不在**白名单内。
ALLOWED_NODE_TYPES: frozenset[str] = frozenset(
    {
        # 表达式骨架与取值
        "Expression",
        "Constant",
        "Name",
        "Load",
        "Store",
        # 容器构造
        "List",
        "Tuple",
        "Set",
        "Dict",
        # 布尔与算术
        "BoolOp",
        "And",
        "Or",
        "UnaryOp",
        "Not",
        "USub",
        "UAdd",
        "BinOp",
        "Add",
        "Sub",
        "Mult",
        "Div",
        "FloorDiv",
        "Mod",
        # 比较
        "Compare",
        "Eq",
        "NotEq",
        "Lt",
        "LtE",
        "Gt",
        "GtE",
        "In",
        "NotIn",
        "Is",
        "IsNot",
        # 条件与调用
        "IfExp",
        "Call",
        "keyword",
        # 推导式（白名单子集：单层、目标为单个变量名）
        "ListComp",
        "SetComp",
        "DictComp",
        "GeneratorExp",
        "comprehension",
        # 下标
        "Subscript",
        "Slice",
    }
)

#: 明确禁止的节点类型 → 稳定错误码。
#:
#: 逐条点名，是因为「为什么这条不行」要能被院感科与信息科读懂：
#: 口径表达式是业务规则，不是脚本。
DENIED_NODE_CODES: dict[str, str] = {
    "Import": "SANDBOX_IMPORT_FORBIDDEN",
    "ImportFrom": "SANDBOX_IMPORT_FORBIDDEN",
    "Attribute": "SANDBOX_ATTRIBUTE_FORBIDDEN",
    "Lambda": "SANDBOX_LAMBDA_FORBIDDEN",
    "NamedExpr": "SANDBOX_ASSIGNMENT_FORBIDDEN",
    "JoinedStr": "SANDBOX_FSTRING_FORBIDDEN",
    "FormattedValue": "SANDBOX_FSTRING_FORBIDDEN",
    "Await": "SANDBOX_ASYNC_FORBIDDEN",
    "AsyncFunctionDef": "SANDBOX_ASYNC_FORBIDDEN",
    "AsyncFor": "SANDBOX_ASYNC_FORBIDDEN",
    "AsyncWith": "SANDBOX_ASYNC_FORBIDDEN",
    "Starred": "SANDBOX_STARRED_FORBIDDEN",
}


# ---------------------------------------------------------------------------
# 有界执行策略
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SandboxPolicy:
    """有界执行的五个上限。

    * ``max_steps`` —— 求值步数上限（每个 AST 节点算一步）
    * ``timeout_ms`` —— 求值耗时上限（毫秒）
    * ``max_operands`` —— 操作数上限（容器元素、调用实参、比较两侧各算一个）
    * ``max_input_length`` —— 表达式源码长度上限（字符）
    * ``max_depth`` —— AST 嵌套层级上限

    五个上限各自对应一类事故：写歪的死循环、写歪的巨型推导式、粘贴了半篇
    文档进来、层层套娃、机器自动生成的口径越写越深。
    """

    max_steps: int = 2000
    timeout_ms: int = 200
    max_operands: int = 2000
    max_input_length: int = 1000
    max_depth: int = 24

    def describe(self) -> dict[str, int]:
        """机读形态（可落 JSON 供院方与界面核对）。"""

        return {
            "max_steps": self.max_steps,
            "timeout_ms": self.timeout_ms,
            "max_operands": self.max_operands,
            "max_input_length": self.max_input_length,
            "max_depth": self.max_depth,
        }


#: 默认策略：口径表达式是短小的一条判据，不是脚本。
DEFAULT_POLICY = SandboxPolicy()


# ---------------------------------------------------------------------------
# 函数注册表
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RegisteredFunction:
    """一个注册进沙箱的函数。

    * ``name`` —— 口径里用的调用名（合法标识符）
    * ``func`` —— 实际可调用对象（**必须是纯函数**）
    * ``min_args`` / ``max_args`` —— 参数个数区间（注册时声明）
    * ``description`` —— 一句话说明（注册时必填；缺了就没人知道这个函数干什么）
    * ``pure`` —— 是否纯函数（有副作用的函数一律不得进沙箱）
    """

    name: str
    func: Callable[..., Any]
    min_args: int
    max_args: int
    description: str
    pure: bool = True


class FunctionRegistry:
    """沙箱可调用的函数表。

    **注册期纪律**（与要素检查器的注册期校验同一条思路）：

    1. 函数名必须是合法标识符，且不是 Python 关键字；
    2. **必须声明参数个数**（能从签名推断就用推断值，推断不出来则报错）；
    3. **必须声明纯度**且为纯函数 —— 有副作用的函数（写文件、发请求）不进沙箱；
    4. 同名函数重复注册 → 报错（不静默覆盖）。
    """

    def __init__(self) -> None:
        self._functions: dict[str, RegisteredFunction] = {}

    def register(
        self,
        func: Callable[..., Any],
        *,
        name: str | None = None,
        min_args: int | None = None,
        max_args: int | None = None,
        description: str,
        pure: bool | None = None,
    ) -> RegisteredFunction:
        """注册一个函数；声明不全或声明非法 → 抛 :class:`SandboxError`。"""

        func_name = name or getattr(func, "__name__", "")
        if (
            not func_name.isidentifier()
            or not func_name.isascii()
            or keyword.iskeyword(func_name)
        ):
            raise SandboxError(
                "SANDBOX_FUNCTION_NAME_INVALID",
                f"函数标识 {func_name!r} 不合法"
                "（须为 ASCII 合法标识符且不是 Python 关键字）",
            )
        if func_name in self._functions:
            raise SandboxError(
                "SANDBOX_FUNCTION_DUPLICATE",
                f"函数 {func_name!r} 已注册，不允许重复注册（口径表里同名两套口径会互相盖掉）",
            )
        if not str(description).strip():
            raise SandboxError(
                "SANDBOX_FUNCTION_ARITY_UNDECLARED",
                f"函数 {func_name!r} 未写明说明（缺了谁也不知道这个函数干什么）",
            )
        if pure is None:
            raise SandboxError(
                "SANDBOX_FUNCTION_PURITY_UNDECLARED",
                f"函数 {func_name!r} 未声明是否为纯函数（有副作用的函数不得进沙箱）",
            )
        if not pure:
            raise SandboxError(
                "SANDBOX_FUNCTION_IMPURE",
                f"函数 {func_name!r} 声明为非纯函数，不得注册进沙箱",
            )
        if not callable(func):
            raise SandboxError(
                "SANDBOX_FUNCTION_NAME_INVALID",
                f"注册对象 {func_name!r} 不可调用",
            )

        declared_min, declared_max = self._infer_arity(func, min_args, max_args)
        entry = RegisteredFunction(
            name=func_name,
            func=func,
            min_args=declared_min,
            max_args=declared_max,
            description=description,
            pure=True,
        )
        self._functions[func_name] = entry
        return entry

    @staticmethod
    def _infer_arity(
        func: Callable[..., Any],
        min_args: int | None,
        max_args: int | None,
    ) -> tuple[int, int]:
        """确定参数个数区间；推不出来且未显式声明 → 报错。"""

        if min_args is None or max_args is None:
            try:
                signature = inspect.signature(func)
            except (TypeError, ValueError):  # pragma: no cover - 内建函数无签名
                raise SandboxError(
                    "SANDBOX_FUNCTION_ARITY_UNDECLARED",
                    f"函数 {getattr(func, '__name__', func)!r} 无法推断参数个数，请显式声明",
                ) from None
            kinds = [
                param.kind
                for param in signature.parameters.values()
                if param.kind
                in (param.POSITIONAL_ONLY, param.POSITIONAL_OR_KEYWORD, param.VAR_POSITIONAL)
            ]
            has_varargs = any(
                param.kind == param.VAR_POSITIONAL
                for param in signature.parameters.values()
            )
            required = sum(
                1
                for param in signature.parameters.values()
                if param.default is param.empty
                and param.kind in (param.POSITIONAL_ONLY, param.POSITIONAL_OR_KEYWORD)
            )
            inferred_min = min_args if min_args is not None else required
            inferred_max = max_args if max_args is not None else (len(kinds) if not has_varargs else len(kinds))
        else:
            inferred_min = min_args
            inferred_max = max_args
        if inferred_min > inferred_max:
            raise SandboxError(
                "SANDBOX_FUNCTION_ARITY_UNDECLARED",
                f"函数参数个数声明矛盾：min_args={inferred_min} > max_args={inferred_max}",
            )
        return inferred_min, inferred_max

    def get(self, name: str) -> RegisteredFunction:
        """按名取函数；未注册 → 抛 :class:`SandboxError`（不静默跳过）。"""

        try:
            return self._functions[name]
        except KeyError:
            raise SandboxError(
                "SANDBOX_FUNCTION_NOT_REGISTERED",
                f"函数 {name!r} 未注册；已注册：{sorted(self._functions)}",
            ) from None

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._functions))

    def describe(self) -> list[dict[str, Any]]:
        """机读形态（可落 JSON 供院方核对：口径表能调哪些函数、参数几个）。"""

        return [
            {
                "name": entry.name,
                "min_args": entry.min_args,
                "max_args": entry.max_args,
                "description": entry.description,
                "pure": entry.pure,
            }
            for entry in sorted(self._functions.values(), key=lambda e: e.name)
        ]

    def __contains__(self, name: object) -> bool:
        return name in self._functions

    def __len__(self) -> int:
        return len(self._functions)


# ---------------------------------------------------------------------------
# 标准函数表（院内口径 DSL）
# ---------------------------------------------------------------------------


def _normalize_text(value: Any) -> str:
    """文本归一：NFKC → 去首尾空白 → 大小写折叠。

    院内同一件事常有全角/半角、前后空格、大小写几种写法（口径表里最常见的
    「写法差异不算冲突」判据），归一一次再比。
    """

    if value is None:
        return ""
    text = value if isinstance(value, str) else str(value)
    return unicodedata.normalize("NFKC", text).strip().casefold()


def _as_number(value: Any, *, func: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SandboxError(
            "SANDBOX_TYPE_ERROR",
            f"{func}() 的参数必须是数值，当前为 {type(value).__name__}",
        )
    return float(value)


def _as_date(value: Any, *, func: str) -> dt.date:
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    if isinstance(value, str):
        try:
            return dt.date.fromisoformat(value[:10])
        except ValueError:
            raise SandboxError(
                "SANDBOX_TYPE_ERROR",
                f"{func}() 的参数不是可解析的日期：{value!r}",
            ) from None
    raise SandboxError(
        "SANDBOX_TYPE_ERROR",
        f"{func}() 的参数不是日期：{type(value).__name__}",
    )


def build_standard_functions() -> FunctionRegistry:
    """院内口径表达式的标准函数表。

    全部是**纯函数**：只看入参、只返回值，不读环境变量、不写文件、不发请求。
    口径表要能被人复核，就不能有「看不见的副作用」。
    """

    registry = FunctionRegistry()

    def present(value: Any) -> bool:
        """值是否取到了（``None``、空串、空容器都算没取到）。"""

        if value is None:
            return False
        if isinstance(value, str):
            return bool(value.strip())
        if isinstance(value, (list, tuple, set, dict)):
            return len(value) > 0
        return True

    def size(value: Any) -> int:
        """容器或字符串的条目数（``None`` 记 0）。"""

        if value is None:
            return 0
        if isinstance(value, (str, bytes, list, tuple, set, dict)):
            return len(value)
        raise SandboxError(
            "SANDBOX_TYPE_ERROR",
            f"size() 的参数须是容器或字符串，当前为 {type(value).__name__}",
        )

    def contains(items: Any, value: Any) -> bool:
        """值是否在容器内（``items`` 为 ``None`` 记否）。"""

        if items is None:
            return False
        try:
            return value in items
        except TypeError as exc:
            raise SandboxError(
                "SANDBOX_TYPE_ERROR",
                f"contains() 的第一个参数不可做成员判断：{exc}",
            ) from None

    def field(item: Any, key: str) -> Any:
        """取字典条目的某个键；键不存在返回 ``None``（不抛错，口径自己判）。"""

        if isinstance(item, Mapping):
            return item.get(key)
        return None

    def within(value: Any, low: Any, high: Any) -> bool:
        """数值或日期是否落在闭区间 ``[low, high]`` 内。"""

        if isinstance(value, (dt.date, dt.datetime)) or isinstance(low, (dt.date, dt.datetime)):
            point = _as_date(value, func="within")
            lower = _as_date(low, func="within")
            upper = _as_date(high, func="within")
            return lower <= point <= upper
        number = _as_number(value, func="within")
        return _as_number(low, func="within") <= number <= _as_number(high, func="within")

    def in_set(value: Any, options: Any) -> bool:
        """取值是否落在给定取值集合内（先做文本归一，规避全角/空格差异）。"""

        if not isinstance(options, (list, tuple, set)):
            raise SandboxError(
                "SANDBOX_TYPE_ERROR",
                f"in_set() 的第二个参数须是集合，当前为 {type(options).__name__}",
            )
        if isinstance(value, str):
            needle = _normalize_text(value)
            return any(_normalize_text(option) == needle for option in options)
        return value in options

    def days_between(later: Any, earlier: Any) -> int:
        """两个日期之间相差的整天数（``later`` 减 ``earlier``）。"""

        return (_as_date(later, func="days_between") - _as_date(earlier, func="days_between")).days

    def any_of(items: Any) -> bool:
        """容器里是否有任一为真（空容器记否）。"""

        if items is None:
            return False
        if not isinstance(items, (list, tuple, set)):
            raise SandboxError(
                "SANDBOX_TYPE_ERROR",
                f"any_of() 的参数须是容器，当前为 {type(items).__name__}",
            )
        return any(bool(item) for item in items)

    def all_of(items: Any) -> bool:
        """容器里是否全部为真（空容器记是：没有反例）。"""

        if items is None:
            return True
        if not isinstance(items, (list, tuple, set)):
            raise SandboxError(
                "SANDBOX_TYPE_ERROR",
                f"all_of() 的参数须是容器，当前为 {type(items).__name__}",
            )
        return all(bool(item) for item in items)

    def text_eq(left: Any, right: Any) -> bool:
        """文本归一后是否相等（NFKC + 去空白 + 大小写折叠）。"""

        return _normalize_text(left) == _normalize_text(right)

    def range(stop: int, *rest: int) -> range:
        """整数区间（惰性）。展开量受沙箱步数与操作数上限约束。"""

        # 用 builtins.range：局部函数名 range 会把内建 range 遮住。
        return builtins.range(stop, *rest)

    registry.register(present, pure=True, description="值是否取到（非 None、非空串、非空容器）")
    registry.register(size, pure=True, description="容器或字符串的条目数")
    registry.register(contains, pure=True, description="值是否在容器内")
    registry.register(field, pure=True, description="取字典条目的某个键（缺键返回 None）")
    registry.register(within, pure=True, description="数值或日期是否落在闭区间内")
    registry.register(in_set, pure=True, description="取值是否落在给定取值集合内（文本先归一）")
    registry.register(days_between, pure=True, description="两个日期之间相差的整天数")
    registry.register(any_of, pure=True, description="容器里是否有任一为真")
    registry.register(all_of, pure=True, description="容器里是否全部为真")
    registry.register(text_eq, pure=True, description="文本归一后是否相等")
    registry.register(
        range,
        pure=True,
        min_args=1,
        max_args=3,
        description="整数区间（惰性；展开量受沙箱步数与操作数上限约束）",
    )
    return registry


#: 默认函数表（模块级单例；函数本身无状态，注册表本身不共享可变状态）。
STANDARD_FUNCTIONS = build_standard_functions()


# ---------------------------------------------------------------------------
# 体检结果与求值结果
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SandboxIssue:
    """一条体检问题。"""

    code: str
    reason: str
    node: str = ""

    def as_dict(self) -> dict[str, str]:
        return {"code": self.code, "reason": self.reason, "node": self.node}


@dataclass(frozen=True)
class SandboxResult:
    """一次成功求值的结果。"""

    value: Any
    steps_used: int
    operands_used: int
    duration_ms: float


@dataclass(frozen=True)
class SandboxOutcome:
    """一次求值的完整结论（成功或被拒）。

    **被拒时** ``value`` 恒为 ``None``、``ok`` 为 ``False``、``error_code`` 给出
    稳定错误码 —— **绝不把「判不出」写成 ``False``**。
    """

    ok: bool
    value: Any = None
    error_code: str = ""
    reason: str = ""
    steps_used: int = 0
    operands_used: int = 0
    duration_ms: float = 0.0
    issues: tuple[SandboxIssue, ...] = ()

    @property
    def verdict(self) -> str:
        """结论词：``accepted`` / ``rejected``。"""

        return "accepted" if self.ok else "rejected"


# ---------------------------------------------------------------------------
# 静态体检
# ---------------------------------------------------------------------------


def _max_depth(node: ast.AST, _current: int = 1) -> int:
    """AST 最大嵌套层级。"""

    depth = _current
    for child in ast.iter_child_nodes(node):
        depth = max(depth, _max_depth(child, _current + 1))
    return depth


def _bound_names(tree: ast.AST) -> set[str]:
    """表达式里被绑定的名字（只有推导式目标变量会被绑定）。"""

    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            for generator in node.generators:
                for target in ast.walk(generator.target):
                    if isinstance(target, ast.Name):
                        names.add(target.id)
    return names


#: 语句级硬拒绝：口径表达式只能是**单条表达式**，不是脚本。
_STATEMENT_DENIED_CODES: dict[str, str] = {
    "Import": "SANDBOX_IMPORT_FORBIDDEN",
    "ImportFrom": "SANDBOX_IMPORT_FORBIDDEN",
    "Assign": "SANDBOX_ASSIGNMENT_FORBIDDEN",
    "AnnAssign": "SANDBOX_ASSIGNMENT_FORBIDDEN",
    "AugAssign": "SANDBOX_ASSIGNMENT_FORBIDDEN",
    "While": "SANDBOX_NODE_NOT_ALLOWED",
    "For": "SANDBOX_NODE_NOT_ALLOWED",
    "AsyncFor": "SANDBOX_NODE_NOT_ALLOWED",
    "Try": "SANDBOX_NODE_NOT_ALLOWED",
    "With": "SANDBOX_NODE_NOT_ALLOWED",
    "AsyncWith": "SANDBOX_NODE_NOT_ALLOWED",
    "FunctionDef": "SANDBOX_NODE_NOT_ALLOWED",
    "AsyncFunctionDef": "SANDBOX_NODE_NOT_ALLOWED",
    "ClassDef": "SANDBOX_NODE_NOT_ALLOWED",
    "Raise": "SANDBOX_NODE_NOT_ALLOWED",
    "Assert": "SANDBOX_NODE_NOT_ALLOWED",
    "Delete": "SANDBOX_NODE_NOT_ALLOWED",
    "Global": "SANDBOX_NODE_NOT_ALLOWED",
    "Nonlocal": "SANDBOX_NODE_NOT_ALLOWED",
    "Pass": "SANDBOX_NODE_NOT_ALLOWED",
    "Break": "SANDBOX_NODE_NOT_ALLOWED",
    "Continue": "SANDBOX_NODE_NOT_ALLOWED",
}


def _parse_expression(expression: str) -> tuple[ast.AST | None, SandboxIssue | None]:
    """把口径源码解析成**单条表达式**的 AST。

    先用 ``mode="exec"`` 解析：``mode="eval"`` 遇到 ``import`` / ``while`` 会直接
    抛语法错，那样就分不清「写错了」与「写了不许写的东西」。这里把语句级形态
    一条条映射到稳定错误码 —— 院感科看到的是「这里出现了 import」，而不是
    一句 ``invalid syntax``。

    返回 ``(表达式节点, 问题)``：成功时问题为 ``None``，失败时节点为 ``None``。
    """

    try:
        module = ast.parse(expression, mode="exec")
    except SyntaxError as exc:
        return None, SandboxIssue(
            "SANDBOX_SYNTAX_ERROR",
            f"表达式语法不合法：第 {exc.lineno} 行 {exc.msg}",
        )

    for statement in module.body:
        statement_type = type(statement).__name__
        code = _STATEMENT_DENIED_CODES.get(statement_type)
        if code is not None:
            return None, SandboxIssue(
                code,
                f"口径表达式里出现 {statement_type} 语句"
                f"（{SANDBOX_ERROR_CODES[code]}）",
                statement_type,
            )

    if len(module.body) != 1 or not isinstance(module.body[0], ast.Expr):
        return None, SandboxIssue(
            "SANDBOX_SYNTAX_ERROR",
            "口径表达式只能是单条表达式（不能是多语句脚本）",
        )
    return module.body[0].value, None



class ExpressionSandbox:
    """院内口径表达式的受限求值器。

    用法：

    .. code-block:: python

        sandbox = ExpressionSandbox()
        issues = sandbox.validate("present(susceptibility)", known_names={"susceptibility"})
        result = sandbox.evaluate("present(susceptibility)", {"susceptibility": []})
    """

    def __init__(
        self,
        functions: FunctionRegistry | None = None,
        policy: SandboxPolicy | None = None,
    ) -> None:
        self._functions = functions if functions is not None else STANDARD_FUNCTIONS
        self._policy = policy if policy is not None else DEFAULT_POLICY

    @property
    def functions(self) -> FunctionRegistry:
        return self._functions

    @property
    def policy(self) -> SandboxPolicy:
        return self._policy

    # —— 静态体检 ---------------------------------------------------------

    def validate(
        self,
        expression: str,
        *,
        known_names: Iterable[str] = (),
    ) -> tuple[SandboxIssue, ...]:
        """静态体检：把表达式当口径**登记**时先过这一道。

        返回体检问题清单（**空清单 = 通过**）。三条硬拒绝在这里先拦一道：
        import / 未定义变量 / 未注册函数。
        """

        if not isinstance(expression, str):
            return (
                SandboxIssue(
                    "SANDBOX_EXPRESSION_TYPE_INVALID",
                    f"表达式必须是文本，当前为 {type(expression).__name__}",
                ),
            )
        if len(expression) > self._policy.max_input_length:
            return (
                SandboxIssue(
                    "SANDBOX_INPUT_TOO_LONG",
                    f"表达式长度 {len(expression)} 超过上限 {self._policy.max_input_length}",
                ),
            )

        try:
            tree, issue = _parse_expression(expression)
        except Exception:  # pragma: no cover - 解析器自身异常按语法错处理
            tree, issue = None, SandboxIssue("SANDBOX_SYNTAX_ERROR", "表达式无法解析")
        if tree is None:
            return (issue,) if issue is not None else ()

        depth = _max_depth(tree)
        if depth > self._policy.max_depth:
            return (
                SandboxIssue(
                    "SANDBOX_DEPTH_EXCEEDED",
                    f"表达式嵌套层级 {depth} 超过上限 {self._policy.max_depth}",
                ),
            )

        allowed = set(known_names) | set(self._functions.names()) | _bound_names(tree)
        issues: list[SandboxIssue] = []
        for node in ast.walk(tree):
            node_type = type(node).__name__
            denied = DENIED_NODE_CODES.get(node_type)
            if denied is not None:
                issues.append(
                    SandboxIssue(
                        denied,
                        f"表达式里出现 {node_type} 节点（{SANDBOX_ERROR_CODES[denied]}）",
                        node_type,
                    )
                )
                continue
            if node_type not in ALLOWED_NODE_TYPES:
                issues.append(
                    SandboxIssue(
                        "SANDBOX_NODE_NOT_ALLOWED",
                        f"节点类型 {node_type} 不在白名单内",
                        node_type,
                    )
                )
                continue
            if isinstance(node, ast.Name):
                if isinstance(node.ctx, ast.Load) and node.id not in allowed:
                    issues.append(
                        SandboxIssue(
                            "SANDBOX_NAME_UNDEFINED",
                            f"变量 {node.id!r} 不在上下文里；可用变量：{sorted(set(known_names))}",
                            node_type,
                        )
                    )
                continue
            if isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name):
                    if node.func.id not in self._functions:
                        issues.append(
                            SandboxIssue(
                                "SANDBOX_FUNCTION_NOT_REGISTERED",
                                f"函数 {node.func.id!r} 未注册；已注册：{list(self._functions.names())}",
                                node_type,
                            )
                        )
                else:
                    issues.append(
                        SandboxIssue(
                            "SANDBOX_ATTRIBUTE_FORBIDDEN",
                            "只能按名调用已注册函数（不能取方法再调）",
                            node_type,
                        )
                    )
        return tuple(issues)

    # —— 受限求值 ---------------------------------------------------------

    def evaluate(
        self,
        expression: str,
        context: Mapping[str, Any],
    ) -> SandboxResult:
        """求值一条口径表达式。

        体检不通过 → 抛 :class:`SandboxError`（带稳定错误码）；求值越界 → 同样
        抛 :class:`SandboxError`。**不返回 ``False`` 冒充「判为假」。**
        """

        issues = self.validate(expression, known_names=context.keys())
        if issues:
            first = issues[0]
            raise SandboxError(first.code, first.reason)

        tree, issue = _parse_expression(expression)
        if tree is None:  # pragma: no cover - validate 已拦过
            raise SandboxError(
                issue.code if issue else "SANDBOX_SYNTAX_ERROR",
                issue.reason if issue else "表达式无法解析",
            )

        evaluator = _Evaluator(self._functions, self._policy, dict(context))
        try:
            value = evaluator.run(tree)
        except RecursionError:
            raise SandboxError(
                "SANDBOX_RECURSION_EXCEEDED",
                "求值递归层级过深（口径表达式套得太深，或触到解释器递归上限）",
            ) from None
        return SandboxResult(
            value=value,
            steps_used=evaluator.steps_used,
            operands_used=evaluator.operands_used,
            duration_ms=evaluator.duration_ms,
        )

    def try_evaluate(
        self,
        expression: str,
        context: Mapping[str, Any],
    ) -> SandboxOutcome:
        """求值但不抛错：把拒绝变成 ``ok=False`` + 稳定错误码。

        **注意**：被拒时 ``value`` 是 ``None``（不是 ``False``）。口径层据此
        落「不可判定」，而不是落「判为假」。
        """

        try:
            result = self.evaluate(expression, context)
        except SandboxError as exc:
            return SandboxOutcome(
                ok=False,
                value=None,
                error_code=exc.code,
                reason=exc.reason,
            )
        return SandboxOutcome(
            ok=True,
            value=result.value,
            steps_used=result.steps_used,
            operands_used=result.operands_used,
            duration_ms=result.duration_ms,
        )

    def evaluate_bool(
        self,
        expression: str,
        context: Mapping[str, Any],
    ) -> bool:
        """求值并要求结果是布尔值；不是布尔 → 抛 :class:`SandboxError`。"""

        result = self.evaluate(expression, context)
        if not isinstance(result.value, bool):
            raise SandboxError(
                "SANDBOX_RESULT_NOT_BOOL",
                f"口径表达式的结果须为布尔值，当前为 {type(result.value).__name__}",
            )
        return result.value


# ---------------------------------------------------------------------------
# 求值器
# ---------------------------------------------------------------------------


class _Evaluator:
    """AST 解释器（只认白名单节点）。"""

    def __init__(
        self,
        registry: FunctionRegistry,
        policy: SandboxPolicy,
        context: dict[str, Any],
    ) -> None:
        self._registry = registry
        self._policy = policy
        self._context = context
        self._steps = 0
        self._operands = 0
        self._start = time.perf_counter()

    # —— 预算 ——————————————————————————————————————————————

    @property
    def steps_used(self) -> int:
        return self._steps

    @property
    def operands_used(self) -> int:
        return self._operands

    @property
    def duration_ms(self) -> float:
        return (time.perf_counter() - self._start) * 1000.0

    def _tick(self) -> None:
        """记一步并核对三个上限。"""

        self._steps += 1
        if self._steps > self._policy.max_steps:
            raise SandboxError(
                "SANDBOX_STEPS_EXCEEDED",
                f"求值步数超过上限 {self._policy.max_steps}"
                "（口径表达式里可能有写歪的推导式或死循环）",
            )
        elapsed_ms = (time.perf_counter() - self._start) * 1000.0
        if elapsed_ms > self._policy.timeout_ms:
            raise SandboxError(
                "SANDBOX_TIMEOUT",
                f"求值耗时 {elapsed_ms:.1f}ms 超过上限 {self._policy.timeout_ms}ms",
            )

    def _count_operands(self, count: int = 1) -> None:
        self._operands += count
        if self._operands > self._policy.max_operands:
            raise SandboxError(
                "SANDBOX_OPERAND_LIMIT_EXCEEDED",
                f"求值操作数超过上限 {self._policy.max_operands}",
            )

    # —— 主循环 ————————————————————————————————————————————

    def run(self, tree: ast.AST) -> Any:
        return self._eval(tree, {})

    def _eval(self, node: ast.AST, scope: Mapping[str, Any]) -> Any:
        self._tick()
        node_type = type(node)

        if node_type is ast.Constant:
            return node.value

        if node_type is ast.Name:
            if node.id in scope:
                return scope[node.id]
            if node.id in self._context:
                return self._context[node.id]
            raise SandboxError(
                "SANDBOX_NAME_UNDEFINED",
                f"变量 {node.id!r} 不在上下文里",
            )

        if node_type in (ast.List, ast.Tuple, ast.Set):
            items = [self._eval(element, scope) for element in node.elts]
            self._count_operands(len(items))
            if node_type is ast.List:
                return items
            if node_type is ast.Tuple:
                return tuple(items)
            return set(items)

        if node_type is ast.Dict:
            result: dict[Any, Any] = {}
            for key_node, value_node in zip(node.keys, node.values):
                if key_node is None:
                    raise SandboxError(
                        "SANDBOX_STARRED_FORBIDDEN",
                        "字典解包（**）不在白名单内",
                    )
                key = self._eval(key_node, scope)
                result[key] = self._eval(value_node, scope)
                self._count_operands(1)
            return result

        if node_type is ast.BoolOp:
            values = node.values
            if isinstance(node.op, ast.And):
                result_value: Any = True
                for value_node in values:
                    result_value = self._eval(value_node, scope)
                    if not result_value:
                        return result_value
                return result_value
            result_value = False
            for value_node in values:
                result_value = self._eval(value_node, scope)
                if result_value:
                    return result_value
            return result_value

        if node_type is ast.UnaryOp:
            operand = self._eval(node.operand, scope)
            if isinstance(node.op, ast.Not):
                return not operand
            if isinstance(node.op, ast.USub):
                return -operand
            if isinstance(node.op, ast.UAdd):
                return +operand
            raise SandboxError(
                "SANDBOX_NODE_NOT_ALLOWED",
                f"一元运算 {node_type} 不在白名单内",
            )

        if node_type is ast.BinOp:
            left = self._eval(node.left, scope)
            right = self._eval(node.right, scope)
            self._count_operands(2)
            return self._apply_binop(node.op, left, right)

        if node_type is ast.Compare:
            left = self._eval(node.left, scope)
            for operator, comparator in zip(node.ops, node.comparators):
                right = self._eval(comparator, scope)
                self._count_operands(2)
                if not self._apply_compare(operator, left, right):
                    return False
                left = right
            return True

        if node_type is ast.IfExp:
            if self._eval(node.test, scope):
                return self._eval(node.body, scope)
            return self._eval(node.orelse, scope)

        if node_type is ast.Call:
            return self._call(node, scope)

        if node_type is ast.Subscript:
            target = self._eval(node.value, scope)
            key = self._eval(node.slice, scope)
            self._count_operands(1)
            try:
                return target[key]
            except (KeyError, IndexError, TypeError) as exc:
                raise SandboxError(
                    "SANDBOX_SUBSCRIPT_ERROR",
                    f"取下标失败：{exc}",
                ) from None

        if node_type is ast.Slice:
            lower = self._eval(node.lower, scope) if node.lower is not None else None
            upper = self._eval(node.upper, scope) if node.upper is not None else None
            step = self._eval(node.step, scope) if node.step is not None else None
            return slice(lower, upper, step)

        if node_type in (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp):
            return self._comprehension(node, scope)

        raise SandboxError(
            "SANDBOX_NODE_NOT_ALLOWED",
            f"节点类型 {node_type} 不在白名单内",
        )

    def _apply_binop(self, operator: ast.AST, left: Any, right: Any) -> Any:
        try:
            if isinstance(operator, ast.Add):
                return left + right
            if isinstance(operator, ast.Sub):
                return left - right
            if isinstance(operator, ast.Mult):
                return left * right
            if isinstance(operator, ast.Div):
                if right == 0:
                    raise SandboxError("SANDBOX_DIVISION_BY_ZERO", "口径表达式里出现除零")
                return left / right
            if isinstance(operator, ast.FloorDiv):
                if right == 0:
                    raise SandboxError("SANDBOX_DIVISION_BY_ZERO", "口径表达式里出现除零")
                return left // right
            if isinstance(operator, ast.Mod):
                if right == 0:
                    raise SandboxError("SANDBOX_DIVISION_BY_ZERO", "口径表达式里出现除零")
                return left % right
        except SandboxError:
            raise
        except TypeError as exc:
            raise SandboxError("SANDBOX_TYPE_ERROR", f"运算不成立：{exc}") from None
        raise SandboxError(
            "SANDBOX_NODE_NOT_ALLOWED",
            f"二元运算 {type(operator).__name__} 不在白名单内",
        )

    def _apply_compare(self, operator: ast.AST, left: Any, right: Any) -> bool:
        try:
            if isinstance(operator, ast.Eq):
                return bool(left == right)
            if isinstance(operator, ast.NotEq):
                return bool(left != right)
            if isinstance(operator, ast.Lt):
                return bool(left < right)
            if isinstance(operator, ast.LtE):
                return bool(left <= right)
            if isinstance(operator, ast.Gt):
                return bool(left > right)
            if isinstance(operator, ast.GtE):
                return bool(left >= right)
            if isinstance(operator, ast.In):
                return bool(left in right)
            if isinstance(operator, ast.NotIn):
                return bool(left not in right)
            if isinstance(operator, ast.Is):
                return left is right
            if isinstance(operator, ast.IsNot):
                return left is not right
        except TypeError as exc:
            raise SandboxError("SANDBOX_TYPE_ERROR", f"比较不成立：{exc}") from None
        raise SandboxError(
            "SANDBOX_NODE_NOT_ALLOWED",
            f"比较运算 {type(operator).__name__} 不在白名单内",
        )

    def _call(self, node: ast.Call, scope: Mapping[str, Any]) -> Any:
        if not isinstance(node.func, ast.Name):
            raise SandboxError(
                "SANDBOX_ATTRIBUTE_FORBIDDEN",
                "只能按名调用已注册函数（不能取方法再调）",
            )
        function = self._registry.get(node.func.id)
        args: list[Any] = []
        for argument in node.args:
            if isinstance(argument, ast.Starred):
                raise SandboxError(
                    "SANDBOX_STARRED_FORBIDDEN",
                    "调用实参解包（*）不在白名单内",
                )
            args.append(self._eval(argument, scope))
        kwargs: dict[str, Any] = {}
        for keyword in node.keywords:
            if keyword.arg is None:
                raise SandboxError(
                    "SANDBOX_STARRED_FORBIDDEN",
                    "调用实参解包（**）不在白名单内",
                )
            kwargs[keyword.arg] = self._eval(keyword.value, scope)
        self._count_operands(len(args) + len(kwargs))
        if not (function.min_args <= len(args) + len(kwargs) <= function.max_args):
            raise SandboxError(
                "SANDBOX_FUNCTION_ARITY_MISMATCH",
                f"函数 {function.name!r} 声明的参数个数为 "
                f"{function.min_args}–{function.max_args}，实际传入 {len(args) + len(kwargs)}",
            )
        return function.func(*args, **kwargs)

    def _comprehension(self, node: ast.AST, scope: Mapping[str, Any]) -> Any:
        generators = node.generators  # type: ignore[attr-defined]
        if len(generators) != 1:
            raise SandboxError(
                "SANDBOX_NODE_NOT_ALLOWED",
                "推导式只支持单层（多层推导式在口径里读不懂）",
            )
        generator = generators[0]
        if not isinstance(generator.target, ast.Name):
            raise SandboxError(
                "SANDBOX_NODE_NOT_ALLOWED",
                "推导式目标必须是单个变量名",
            )
        iterable = self._eval(generator.iter, scope)
        if not isinstance(iterable, (list, tuple, set, range, str)):
            raise SandboxError(
                "SANDBOX_TYPE_ERROR",
                f"推导式只能遍历容器，当前为 {type(iterable).__name__}",
            )
        results: list[Any] = []
        for item in iterable:
            self._tick()
            self._count_operands(1)
            inner = dict(scope)
            inner[generator.target.id] = item
            keep = True
            for condition in generator.ifs:
                if not self._eval(condition, inner):
                    keep = False
                    break
            if not keep:
                continue
            if isinstance(node, ast.DictComp):
                results.append((self._eval(node.key, inner), self._eval(node.value, inner)))
            else:
                results.append(self._eval(node.elt, inner))
        if isinstance(node, ast.ListComp):
            return results
        if isinstance(node, ast.SetComp):
            return set(results)
        if isinstance(node, ast.DictComp):
            return dict(results)
        return iter(results)


# ---------------------------------------------------------------------------
# 口径表达式样例（院内口径 DSL 的示范口径）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ExpressionSample:
    """一条示例口径表达式。

    这些不是「临床判断」，而是**要素齐备性**口径：回答「这条监测记录的最小
    数据量齐不齐」。每条都标了依据条款号，与要素检查器共用同一套依据。
    """

    key: str
    element: str
    basis_ref: str
    description: str
    expression: str
    context_fields: tuple[str, ...]


#: 示例口径表达式（院感科照着改的模板）。
EXPRESSION_SAMPLES: tuple[ExpressionSample, ...] = (
    ExpressionSample(
        key="culture-core-complete",
        element="培养",
        basis_ref="WS/T 312—2023 附录 A.2.2",
        description="病原体培养标本名称 / 送检日期 / 病原体名称三项是否齐备",
        expression=(
            "present(specimen_type) and present(culture_send_date) "
            "and present(pathogen_name)"
        ),
        context_fields=("specimen_type", "culture_send_date", "pathogen_name"),
    ),
    ExpressionSample(
        key="susceptibility-reported",
        element="培养",
        basis_ref="WS/T 312—2023 附录 A.2.2",
        description="药物敏感试验结果是否已回报（未回报 ≠ 阴性）",
        expression="present(susceptibility) and size(susceptibility) > 0",
        context_fields=("susceptibility",),
    ),
    ExpressionSample(
        key="temperature-sampling-present",
        element="体温",
        basis_ref="WS/T 312—2023 附录 A.2.2",
        description="体温单里是否存在 38.5℃ 及以上的采样时点",
        expression=(
            'any_of([present(field(t, "value")) and field(t, "value") >= 38.5 '
            "for t in temperature])"
        ),
        context_fields=("temperature",),
    ),
    ExpressionSample(
        key="antibiotic-status-distinguishable",
        element="抗菌药物",
        basis_ref="WS/T 312—2023 §6.3.5",
        description="抗菌药物医嘱是否都带状态位（停嘱与未开可区分）",
        expression=(
            'present(antibiotic_order) and all_of([present(field(o, "status")) '
            "for o in antibiotic_order])"
        ),
        context_fields=("antibiotic_order",),
    ),
    ExpressionSample(
        key="operation-record-present",
        element="手术",
        basis_ref="WS/T 312—2023 附录 A.2.1",
        description="手术记录是否取到（切口类型随手术记录一并登记）",
        expression="present(operation)",
        context_fields=("operation",),
    ),
    ExpressionSample(
        key="diagnosis-infection-present",
        element="诊断",
        basis_ref="WS/T 312—2023 附录 A.2.2",
        description="诊断条目里是否已分出感染诊断",
        expression=(
            'present(diagnosis) and any_of([field(d, "category") == "感染诊断" '
            "for d in diagnosis])"
        ),
        context_fields=("diagnosis",),
    ),
)


# ---------------------------------------------------------------------------
# 便捷入口
# ---------------------------------------------------------------------------


def evaluate_expression(
    expression: str,
    context: Mapping[str, Any],
    *,
    functions: FunctionRegistry | None = None,
    policy: SandboxPolicy | None = None,
) -> SandboxResult:
    """用默认函数表与策略求值一条口径表达式。"""

    sandbox = ExpressionSandbox(functions=functions, policy=policy)
    return sandbox.evaluate(expression, context)


def try_evaluate_expression(
    expression: str,
    context: Mapping[str, Any],
    *,
    functions: FunctionRegistry | None = None,
    policy: SandboxPolicy | None = None,
) -> SandboxOutcome:
    """不抛错版：被拒时 ``ok=False`` 且给出稳定错误码（**不降级成 False**）。"""

    sandbox = ExpressionSandbox(functions=functions, policy=policy)
    return sandbox.try_evaluate(expression, context)


def evaluate_rule_expression(
    expression: str,
    context: Mapping[str, Any],
    *,
    functions: FunctionRegistry | None = None,
    policy: SandboxPolicy | None = None,
) -> SandboxOutcome:
    """口径规则表用的入口：求值并要求布尔结论。

    口径表达式判出来必须是「是 / 否」。结果不是布尔 → ``SANDBOX_RESULT_NOT_BOOL``；
    表达式被拒 → ``ok=False`` + 稳定错误码。**两种情况都不产出「否」**——
    「判不出」必须由调用方落 ``undetermined``，不能混进「否」。
    """

    sandbox = ExpressionSandbox(functions=functions, policy=policy)
    outcome = sandbox.try_evaluate(expression, context)
    if not outcome.ok:
        return outcome
    if not isinstance(outcome.value, bool):
        return SandboxOutcome(
            ok=False,
            value=None,
            error_code="SANDBOX_RESULT_NOT_BOOL",
            reason=(
                "口径表达式的结果须为布尔值，当前为 "
                f"{type(outcome.value).__name__}"
            ),
            steps_used=outcome.steps_used,
            operands_used=outcome.operands_used,
            duration_ms=outcome.duration_ms,
        )
    return outcome
