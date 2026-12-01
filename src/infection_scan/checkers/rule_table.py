"""院内口径规则表（版本化）：条目、生效期、表达式口径与幂等键。

**这一层解决什么问题**：WS/T 312—2023 只规定了**最小数据量清单**（附录 A.2.1 /
A.2.2），没规定「哪几个要素算齐备」「送检日期后第几天还算本次感染」「再入院算
不算本院感染」——这些是**院内细则**。细则写在代码里，改一次就要动一次判定逻辑、
重跑一次全院；细则写在**规则表**里，改一次只改数据，升级一次口径版本，旧结论
自然失效（幂等键带版本，不会误命中）。

**三类条目**（同一张表，靠字段区分）：

============  ==========================================  ==================
条目类型      判定算子在哪                                是否参与正式判定
============  ==========================================  ==================
代码口径条目  要素检查器的代码（``expression`` 为空）      是
表达式口径条目 受限表达式（``expression`` 非空）          是（且已确认）
待确认条目    ``confirmed=False``                        **否**，只提示
============  ==========================================  ==================

**口径版本与幂等键**：幂等键 = ``case_key|period|rule_version``。口径升版后，
旧版本幂等键**不再命中**（本院已上报的旧记录不会被当成「本口径下已上报」），
同一病例在新口径下会重新产出候选 —— 这是「口径升版 → 结论重筛」能落地的前提。

**表达式口径怎么判**：表达式在 ``checkers/sandbox.py`` 的受限求值器里求值
（禁 import / 禁未定义名 / 禁未注册函数 / 有界执行）。求值为真 → ``true_verdict``
（默认「要素齐备」），为假 → ``false_verdict``（默认「要素缺失」），**求值被拒
或结果非布尔 → ``undetermined``（拒判，不猜），并记稳定错误码**。口径细则写在
数据里（``false_verdict`` 字段），不藏在代码的 ``if`` 里。

**待确认条目**（``confirmed=False``）：WS/T 312 没规定、院内还没定的细则。正式
判定路径**直接跳过**它们，只在界面提示「口径待确认」—— 系统不在细则未定时替
院方认领事实。

**与源产品的对应关系**：源产品（``tool_validation.py``）的 ``MethodChecker`` 在
**注册期**就检查「属性是不是字面量」「名字有没有定义」，写错的工具在注册时就
报错，不等到运行时。本轮把这条纪律改写到规则表：条目构造时即校验（版本非空、
规则 id 不重复、生效期格式合法、表达式引用名都在病例上下文里），**表建不起来
就不让它进正式判定**。
"""

from __future__ import annotations

import ast
import datetime as dt
import re
import time
from dataclasses import dataclass, replace
from typing import Any, Iterable, Sequence

from ..normalize import CaseRecord
from .rule_spec import RULES, RuleSpec
from .sandbox import ExpressionSandbox, SandboxOutcome
from .verdict import (
    RULE_VERSION,
    VERDICT_COMPLETE,
    VERDICT_UNDETERMINED,
    VERDICT_VALUES,
)

__all__ = [
    "IDEMPOTENCY_KEY_SEPARATOR",
    "RULE_TABLE_ERROR_CODES",
    "RULE_TABLE",
    "RuleEvaluation",
    "RuleTable",
    "RuleTableError",
    "RuleTableApplication",
    "apply_rule_table",
    "build_expression_context",
    "evaluate_rule_expression",
    "find_matching_idempotency_key",
    "idempotency_key",
    "is_already_reported",
    "split_idempotency_key",
]


# ---------------------------------------------------------------------------
# 稳定错误码
# ---------------------------------------------------------------------------

#: 规则表与幂等键的稳定错误码（界面提示与排障按码取文案，不按文案匹配）。
RULE_TABLE_ERROR_CODES: dict[str, str] = {
    "RULE_TABLE_VERSION_EMPTY": "规则表口径版本为空",
    "RULE_TABLE_DUPLICATE_RULE_ID": "规则表里出现重复的规则标识",
    "RULE_TABLE_INVALID_WINDOW": "规则生效期/失效期格式非法（须为 YYYY-MM-DD）",
    "RULE_TABLE_WINDOW_REVERSED": "规则失效期早于生效期",
    "RULE_TABLE_INVALID_VERDICT_MAPPING": "规则的表达式结论映射取值非法",
    "RULE_TABLE_INVALID_PRIORITY": "规则的归并优先级不是结论四值的一个排列",
    "RULE_EXPRESSION_EMPTY": "规则声明走表达式口径，但表达式为空",
    "RULE_EXPRESSION_REJECTED": "口径表达式在受限求值器里被拒（判不出，不当齐备）",
    "RULE_EXPRESSION_RESULT_NOT_BOOL": "口径表达式的结果不是布尔值",
    "RULE_NOT_CONFIRMED": "该口径为「经验推断 · 待院方确认」，不参与正式判定",
    "RULE_NOT_ACTIVE": "该规则不在生效期内",
    "IDEMPOTENCY_KEY_INVALID": "幂等键三段之一为空，或段内含分隔符",
    "IDEMPOTENCY_KEY_MALFORMED": "幂等键不是「case_key|period|rule_version」三段",
}

#: 幂等键分隔符。三段之间用 ``|``，段内不得再出现 ``|``。
IDEMPOTENCY_KEY_SEPARATOR = "|"

#: 生效期 / 失效期的日期格式（ISO 日期）。
_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class RuleTableError(ValueError):
    """规则表构造 / 使用期错误（编码错，不是业务结论）。

    带稳定错误码，界面与日志按码取文案。
    """

    def __init__(self, message: str, code: str = "RULE_TABLE_VERSION_EMPTY") -> None:
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------
# 幂等键
# ---------------------------------------------------------------------------


def idempotency_key(case_key: str, period: str, rule_version: str) -> str:
    """幂等键 = ``case_key|period|rule_version``。

    三段任一为空、或段内含 ``|`` → 抛 :class:`RuleTableError`
    （错误码 ``IDEMPOTENCY_KEY_INVALID``），**不静默拼一个坏键**。
    """

    segments = (("case_key", case_key), ("period", period), ("rule_version", rule_version))
    for name, value in segments:
        text = "" if value is None else str(value).strip()
        if not text:
            raise RuleTableError(
                f"幂等键的 {name} 为空",
                "IDEMPOTENCY_KEY_INVALID",
            )
        if IDEMPOTENCY_KEY_SEPARATOR in text:
            raise RuleTableError(
                f"幂等键的 {name} 含分隔符 {IDEMPOTENCY_KEY_SEPARATOR!r}：{text!r}",
                "IDEMPOTENCY_KEY_INVALID",
            )
    return IDEMPOTENCY_KEY_SEPARATOR.join(
        str(value).strip() for _name, value in segments
    )


def split_idempotency_key(key: str) -> tuple[str, str, str]:
    """把幂等键拆回三段（``case_key`` / ``period`` / ``rule_version``）。

    不是三段 → 抛 :class:`RuleTableError`（``IDEMPOTENCY_KEY_MALFORMED``）。
    拆出来的 ``rule_version`` 用来判断「这条记录是不是旧口径下的」。
    """

    parts = str(key or "").split(IDEMPOTENCY_KEY_SEPARATOR)
    if len(parts) != 3 or not all(part.strip() for part in parts):
        raise RuleTableError(
            f"幂等键格式非法（应为 case_key|period|rule_version）：{key!r}",
            "IDEMPOTENCY_KEY_MALFORMED",
        )
    return parts[0], parts[1], parts[2]


def find_matching_idempotency_key(
    case_key: str,
    period: str,
    existing_keys: Iterable[str],
    *,
    rule_version: str,
) -> str | None:
    """在已有幂等键里找**当前口径下**匹配的那一条（找不到 → ``None``）。

    口径升版的要害就在这里：台账里存着 ``case|period|v2``，当前口径是 ``v3``，
    本函数按 ``case|period|v3`` 精确匹配 → **不命中** → 该病例在新口径下重新
    产出候选。旧键不会被「宽松匹配」当成已上报。
    """

    expected = idempotency_key(case_key, period, rule_version)
    for key in existing_keys:
        if key == expected:
            return key
    return None


def is_already_reported(
    case_key: str,
    period: str,
    existing_keys: Iterable[str],
    *,
    rule_version: str,
) -> bool:
    """当前口径下这条病例是否**已上报**（幂等键命中 → 已上报）。"""

    return (
        find_matching_idempotency_key(
            case_key, period, existing_keys, rule_version=rule_version
        )
        is not None
    )


# ---------------------------------------------------------------------------
# 表达式上下文
# ---------------------------------------------------------------------------


def build_expression_context(record: CaseRecord) -> dict[str, Any]:
    """把病例记录摊成受限表达式的上下文（变量名 = 统一结构字段名）。

    口径表达式里能引用的变量就是这份清单；引不到的变量在体检阶段就被
    ``SANDBOX_NAME_UNDEFINED`` 拦下，不会「碰巧」算成假。
    """

    return {
        "case_key": record.case_key,
        "inpatient_times": record.inpatient_times,
        "dept_code": record.dept_code,
        "dept_name": record.dept_name,
        "specimen_no": record.specimen_no,
        "specimen_type": record.specimen_type,
        "pathogen_name": record.pathogen_name,
        "susceptibility": list(record.susceptibility or []),
        "culture_send_date": record.culture_send_date,
        "culture_report_time": record.culture_report_time,
        "diagnosis": list(record.diagnosis or []),
        "operation": list(record.operation or []),
        "antibiotic_order": list(record.antibiotic_order or []),
        "temperature": list(record.temperature or []),
        "risk_factors": record.risk_factors,
        "infection_relation": record.infection_relation,
    }


def _referenced_names(expression: str) -> tuple[str, ...]:
    """取表达式里引用到的上下文变量名（AST 层面，只取 Load 上下文的名字）。"""

    names: list[str] = []
    try:
        tree = ast.parse(expression, mode="exec")
    except SyntaxError:
        return ()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            if node.id not in names:
                names.append(node.id)
    return tuple(names)


# ---------------------------------------------------------------------------
# 规则表
# ---------------------------------------------------------------------------


def _validate_date(text: str, *, field: str, rule_id: str) -> None:
    if not text:
        return
    if not _DATE_PATTERN.match(text):
        raise RuleTableError(
            f"规则 {rule_id} 的 {field} 格式非法（须为 YYYY-MM-DD）：{text!r}",
            "RULE_TABLE_INVALID_WINDOW",
        )
    try:
        dt.date.fromisoformat(text)
    except ValueError as exc:
        raise RuleTableError(
            f"规则 {rule_id} 的 {field} 不是合法日期：{text!r}",
            "RULE_TABLE_INVALID_WINDOW",
        ) from exc


@dataclass(frozen=True)
class RuleTable:
    """一张版本化的院内口径规则表。

    * ``version`` —— 口径版本（进幂等键；升版后旧结论失效）。
    * ``rules`` —— 规则条目（``rule_id`` 唯一）。

    构造时即校验：版本非空、规则 id 不重复、生效期合法、失效期不早于生效期、
    表达式结论映射取值在结论四值域内。**表建不起来就不让它进正式判定。**
    """

    version: str
    rules: tuple[RuleSpec, ...] = ()

    def __post_init__(self) -> None:
        if not str(self.version or "").strip():
            raise RuleTableError(
                "规则表口径版本为空",
                "RULE_TABLE_VERSION_EMPTY",
            )
        seen: set[str] = set()
        for rule in self.rules:
            if rule.rule_id in seen:
                raise RuleTableError(
                    f"规则表里出现重复的规则标识：{rule.rule_id}",
                    "RULE_TABLE_DUPLICATE_RULE_ID",
                )
            seen.add(rule.rule_id)
            _validate_date(
                rule.effective_from, field="生效期", rule_id=rule.rule_id
            )
            _validate_date(rule.effective_to, field="失效期", rule_id=rule.rule_id)
            if rule.effective_from and rule.effective_to:
                if rule.effective_to < rule.effective_from:
                    raise RuleTableError(
                        f"规则 {rule.rule_id} 的失效期早于生效期"
                        f"（{rule.effective_to} < {rule.effective_from}）",
                        "RULE_TABLE_WINDOW_REVERSED",
                    )
            for label, value in (
                ("true_verdict", rule.true_verdict),
                ("false_verdict", rule.false_verdict),
            ):
                if value not in VERDICT_VALUES:
                    raise RuleTableError(
                        f"规则 {rule.rule_id} 的 {label} 取值非法：{value!r}"
                        f"（不在 {VERDICT_VALUES} 内）",
                        "RULE_TABLE_INVALID_VERDICT_MAPPING",
                    )
            if rule.priority:
                parts = [item.strip() for item in rule.priority.split(">") if item.strip()]
                if sorted(parts) != sorted(VERDICT_VALUES):
                    raise RuleTableError(
                        f"规则 {rule.rule_id} 的归并优先级非法：{rule.priority!r}"
                        f"（须是结论四值 {VERDICT_VALUES} 的一个排列）",
                        "RULE_TABLE_INVALID_PRIORITY",
                    )

    # —— 取条目 ---------------------------------------------------------

    def rule(self, rule_id: str) -> RuleSpec:
        """按规则标识取条目（找不到 → 抛 :class:`RuleTableError`）。"""

        for rule in self.rules:
            if rule.rule_id == rule_id:
                return rule
        raise RuleTableError(
            f"规则表里没有规则 {rule_id!r}",
            "RULE_TABLE_DUPLICATE_RULE_ID",
        )

    def active_rules(self, as_of: str = "") -> tuple[RuleSpec, ...]:
        """生效期内的规则（``as_of`` 空 = 今天）。

        生效期口径：``effective_from <= as_of <= effective_to``；两端留空表示
        不设边界。
        """

        moment = self._resolve_as_of(as_of)
        active: list[RuleSpec] = []
        for rule in self.rules:
            if rule.effective_from and rule.effective_from > moment:
                continue
            if rule.effective_to and rule.effective_to < moment:
                continue
            active.append(rule)
        return tuple(active)

    def pending_rules(self, as_of: str = "") -> tuple[RuleSpec, ...]:
        """**待院方确认**的生效条目（``confirmed=False``）。

        这些条目不参与正式判定，只在界面提示「口径待确认」。
        """

        return tuple(rule for rule in self.active_rules(as_of) if not rule.confirmed)

    def expression_rules(self, as_of: str = "") -> tuple[RuleSpec, ...]:
        """走受限表达式的口径条目（``expression`` 非空）。"""

        return tuple(rule for rule in self.active_rules(as_of) if rule.expression)

    def official_expression_rules(self, as_of: str = "") -> tuple[RuleSpec, ...]:
        """参与**正式判定**的表达式条目：生效 ∧ 已确认 ∧ 有表达式。"""

        return tuple(
            rule
            for rule in self.active_rules(as_of)
            if rule.expression and rule.confirmed
        )

    # —— 升版 ------------------------------------------------------------

    def with_version(
        self,
        version: str,
        *,
        replace_rules: Sequence[RuleSpec] = (),
    ) -> "RuleTable":
        """升版：返回一张新表，版本与各条目的口径版本同步改成新版本。

        升版**不覆盖**旧表 —— 旧表仍在调用方手里，比对与影响分析（升版后哪些
        历史候选会变）才有依据。

        ``replace_rules`` 里给出的条目按 ``rule_id`` 覆盖同名旧条目；新增条目
        直接追加。
        """

        new_version = str(version or "").strip()
        if not new_version:
            raise RuleTableError("升版目标版本为空", "RULE_TABLE_VERSION_EMPTY")
        overrides = {rule.rule_id: rule for rule in replace_rules}
        rules: list[RuleSpec] = []
        for rule in self.rules:
            override = overrides.pop(rule.rule_id, None)
            chosen = override if override is not None else rule
            rules.append(replace(chosen, rule_version=new_version))
        for leftover in overrides.values():
            rules.append(replace(leftover, rule_version=new_version))
        return RuleTable(version=new_version, rules=tuple(rules))

    # —— 幂等键 ----------------------------------------------------------

    def idempotency_key(self, case_key: str, period: str) -> str:
        """本表口径下的幂等键（``case_key|period|<本表版本>``）。"""

        return idempotency_key(case_key, period, self.version)

    def is_already_reported(
        self,
        case_key: str,
        period: str,
        existing_keys: Iterable[str],
    ) -> bool:
        """本表口径下这条病例是否已上报（旧口径的键**不算**）。"""

        return is_already_reported(
            case_key, period, existing_keys, rule_version=self.version
        )

    # —— 机读导出 -------------------------------------------------------

    def as_spec(self) -> dict[str, Any]:
        """机读导出（界面「口径表」页与院方核对都用这份）。"""

        return {
            "version": self.version,
            "rules": [
                {
                    "rule_id": rule.rule_id,
                    "element": rule.element,
                    "operator": rule.operator,
                    "basis_ref": rule.basis_ref,
                    "rule_version": rule.rule_version,
                    "title": rule.title,
                    "confirmed": rule.confirmed,
                    "status": "现行" if rule.confirmed else "待院感科确认",
                    "effective_from": rule.effective_from,
                    "effective_to": rule.effective_to,
                    "expression": rule.expression,
                    "true_verdict": rule.true_verdict,
                    "false_verdict": rule.false_verdict,
                    "priority": rule.priority,
                    "window_days": rule.window_days,
                    "threshold": rule.threshold,
                    "threshold_inclusive": rule.threshold_inclusive,
                    "basis_with_version": f"{rule.basis_ref}@{rule.rule_version}",
                }
                for rule in self.rules
            ],
            "pending_rule_ids": [rule.rule_id for rule in self.pending_rules()],
        }

    @staticmethod
    def _resolve_as_of(as_of: str) -> str:
        text = str(as_of or "").strip()
        if text:
            _validate_date(text, field="查询日期", rule_id="<参数>")
            return text
        return dt.date.today().isoformat()


#: 现行口径规则表（版本 = 口径版本真源 ``RULE_VERSION``）。
RULE_TABLE = RuleTable(version=RULE_VERSION, rules=RULES)


# ---------------------------------------------------------------------------
# 表达式口径求值
# ---------------------------------------------------------------------------

#: 规则求值状态。
STATUS_EVALUATED = "evaluated"
STATUS_SKIPPED_PENDING = "skipped_pending"
STATUS_SKIPPED_INACTIVE = "skipped_inactive"
STATUS_REJECTED = "rejected"


@dataclass(frozen=True)
class RuleEvaluation:
    """一条表达式口径的求值结果（可核对：依据 / 来源 / 耗时 / 错误码）。"""

    rule_id: str
    element: str
    status: str
    verdict: str
    basis_ref: str
    expression: str
    rule_version: str
    detail: str = ""
    error_code: str = ""
    source_views: tuple[str, ...] = ()
    duration_ms: float = 0.0
    missing_elements: tuple[str, ...] = ()

    @property
    def evaluated(self) -> bool:
        """是否真的求值了（被跳过 / 被拒的都不算）。"""

        return self.status == STATUS_EVALUATED

    def as_row(self) -> dict[str, str]:
        """展开成可落盘的标量行（CSV / JSON 通用）。"""

        return {
            "rule_id": self.rule_id,
            "element": self.element,
            "status": self.status,
            "verdict": self.verdict,
            "basis_ref": self.basis_ref,
            "rule_version": self.rule_version,
            "error_code": self.error_code,
            "detail": self.detail,
            "expression": self.expression,
            "source_views": ";".join(self.source_views),
            "duration_ms": f"{self.duration_ms:.3f}",
            "missing_elements": ";".join(self.missing_elements),
        }


def evaluate_rule_expression(
    rule: RuleSpec,
    record: CaseRecord,
    *,
    sandbox: ExpressionSandbox | None = None,
    as_of: str = "",
) -> RuleEvaluation:
    """对一条记录跑一条表达式口径，返回可核对的求值结果。

    判定口径：

    1. 规则不在生效期内 → ``skipped_inactive``（不算判不出，是这一期不适用）；
    2. 规则带「待院方确认」标记 → ``skipped_pending``（**不参与正式判定**）；
    3. 表达式为空 → ``rejected`` + ``RULE_EXPRESSION_EMPTY``；
    4. 表达式被受限求值器拒绝 → ``rejected`` + ``RULE_EXPRESSION_REJECTED``
       （detail 里带沙箱的具体错误码），结论落 ``undetermined``；
    5. 求值为真 → ``true_verdict``；为假 → ``false_verdict``。
    """

    started = time.perf_counter()
    basis = f"{rule.basis_ref}@{rule.rule_version}"
    views = tuple(record.source_views or ())

    def _elapsed() -> float:
        return (time.perf_counter() - started) * 1000.0

    # 1) 生效期
    moment = RuleTable._resolve_as_of(as_of)
    if rule.effective_from and rule.effective_from > moment:
        return RuleEvaluation(
            rule_id=rule.rule_id,
            element=rule.element,
            status=STATUS_SKIPPED_INACTIVE,
            verdict=VERDICT_UNDETERMINED,
            basis_ref=basis,
            expression=rule.expression,
            rule_version=rule.rule_version,
            detail=(
                f"规则 {rule.rule_id} 自 {rule.effective_from} 起生效，"
                f"当前口径日期 {moment} 尚未生效"
            ),
            error_code="RULE_NOT_ACTIVE",
            source_views=views,
            duration_ms=_elapsed(),
        )
    if rule.effective_to and rule.effective_to < moment:
        return RuleEvaluation(
            rule_id=rule.rule_id,
            element=rule.element,
            status=STATUS_SKIPPED_INACTIVE,
            verdict=VERDICT_UNDETERMINED,
            basis_ref=basis,
            expression=rule.expression,
            rule_version=rule.rule_version,
            detail=(
                f"规则 {rule.rule_id} 已于 {rule.effective_to} 失效，"
                f"当前口径日期 {moment} 不再适用"
            ),
            error_code="RULE_NOT_ACTIVE",
            source_views=views,
            duration_ms=_elapsed(),
        )

    # 2) 待院方确认 —— 不参与正式判定
    if not rule.confirmed:
        return RuleEvaluation(
            rule_id=rule.rule_id,
            element=rule.element,
            status=STATUS_SKIPPED_PENDING,
            verdict=VERDICT_UNDETERMINED,
            basis_ref=basis,
            expression=rule.expression,
            rule_version=rule.rule_version,
            detail=(
                f"口径待院感科确认，不参与正式判定：{rule.title}"
            ),
            error_code="RULE_NOT_CONFIRMED",
            source_views=views,
            duration_ms=_elapsed(),
        )

    # 3) 表达式为空
    if not rule.expression.strip():
        return RuleEvaluation(
            rule_id=rule.rule_id,
            element=rule.element,
            status=STATUS_REJECTED,
            verdict=VERDICT_UNDETERMINED,
            basis_ref=basis,
            expression=rule.expression,
            rule_version=rule.rule_version,
            detail=f"规则 {rule.rule_id} 声明走表达式口径，但表达式为空",
            error_code="RULE_EXPRESSION_EMPTY",
            source_views=views,
            duration_ms=_elapsed(),
        )

    # 4) 受限求值
    context = build_expression_context(record)
    engine = sandbox if sandbox is not None else ExpressionSandbox()
    outcome = engine.try_evaluate(rule.expression, context)
    if outcome.ok and not isinstance(outcome.value, bool):
        outcome = SandboxOutcome(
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
    if not outcome.ok:
        code = outcome.error_code or "RULE_EXPRESSION_REJECTED"
        detail = (
            f"口径表达式求值被拒（{code}）：{outcome.reason}；"
            "该规则判不可判定，不静默当齐备"
        )
        return RuleEvaluation(
            rule_id=rule.rule_id,
            element=rule.element,
            status=STATUS_REJECTED,
            verdict=VERDICT_UNDETERMINED,
            basis_ref=basis,
            expression=rule.expression,
            rule_version=rule.rule_version,
            detail=detail,
            error_code="RULE_EXPRESSION_REJECTED",
            source_views=views,
            duration_ms=_elapsed(),
        )

    # 5) 真 / 假
    value = bool(outcome.value)
    verdict = rule.true_verdict if value else rule.false_verdict
    missing: tuple[str, ...] = ()
    if verdict == "missing":
        missing = (rule.element,)
    referenced = _referenced_names(rule.expression)
    detail = (
        f"表达式求值={'成立' if value else '不成立'}"
        f"（引用变量：{'、'.join(referenced) or '无'}）"
    )
    if not value and verdict == VERDICT_UNDETERMINED:
        detail += "；口径规定该情形判不可判定，不判要素缺失"
    return RuleEvaluation(
        rule_id=rule.rule_id,
        element=rule.element,
        status=STATUS_EVALUATED,
        verdict=verdict,
        basis_ref=basis,
        expression=rule.expression,
        rule_version=rule.rule_version,
        detail=detail,
        error_code="",
        source_views=views,
        duration_ms=_elapsed(),
        missing_elements=missing,
    )


@dataclass(frozen=True)
class RuleTableApplication:
    """一次规则表应用的产出。

    * ``evaluations`` —— 逐条表达式的求值结果（含被跳过 / 被拒的）。
    * ``pending_rules`` —— **待院方确认**的条目（界面提示用）。
    * ``table_version`` —— 本次应用的口径版本。
    """

    table_version: str
    evaluations: tuple[RuleEvaluation, ...]
    pending_rules: tuple[RuleSpec, ...]

    def verdicts(self) -> tuple[str, ...]:
        """参与正式判定的结论值序列（被跳过 / 被拒的条目不计入）。"""

        return tuple(
            item.verdict for item in self.evaluations if item.evaluated
        )

    def rejected(self) -> tuple[RuleEvaluation, ...]:
        """被拒（求值不成立 / 出错）的条目。"""

        return tuple(item for item in self.evaluations if item.status == STATUS_REJECTED)

    def notices(self) -> tuple[str, ...]:
        """界面提示文案（待确认口径 + 被拒条目）。"""

        texts: list[str] = []
        for rule in self.pending_rules:
            texts.append(
                f"口径待院感科确认：{rule.rule_id}（{rule.title}）—— 不参与正式判定"
            )
        for item in self.rejected():
            texts.append(
                f"口径表达式求值失败：{item.rule_id}（{item.error_code}）—— 该规则判不可判定"
            )
        return tuple(texts)

    def as_rows(self) -> list[dict[str, str]]:
        """展开成可落盘的标量行。"""

        return [item.as_row() for item in self.evaluations]


def apply_rule_table(
    record: CaseRecord,
    table: RuleTable = RULE_TABLE,
    *,
    as_of: str = "",
    sandbox: ExpressionSandbox | None = None,
) -> RuleTableApplication:
    """把一条记录跑过整张规则表的表达式口径（正式判定路径）。

    * **只跑**参与正式判定的条目（生效 ∧ 已确认 ∧ 有表达式）；
    * **待确认条目不参与判定**，但随结果一起返回，界面据此提示口径待确认；
    * 任一条表达式求值被拒 → 该条判不可判定（**不影响其余条目照常求值**）。
    """

    evaluations: list[RuleEvaluation] = []
    for rule in table.official_expression_rules(as_of):
        evaluations.append(
            evaluate_rule_expression(rule, record, sandbox=sandbox, as_of=as_of)
        )
    return RuleTableApplication(
        table_version=table.version,
        evaluations=tuple(evaluations),
        pending_rules=table.pending_rules(as_of),
    )
