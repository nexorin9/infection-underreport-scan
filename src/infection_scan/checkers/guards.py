"""五个要素检查器共用的**前置守卫**与文本 / 日期工具。

**这一层解决什么**：判定一个要素之前，有四件事是**与要素无关**的公共判定：

1. **主键能不能派生**（附录 A.1）：住院次数非法 → 主键派生不出来 → 拒判挂起，
   不猜、不与同住院号的其他住院次合并；
2. **要素是不是分散在别的科室**（附录 A.3.5）：院内视图常按科室分片存放，
   事实条目的归属科室与本次监测归属科室不一致时，该要素**不可判**——
   既不判缺失（当前科室视图确实查不到），也不跨科室借用；
3. **来源到底取到没有**（``None`` vs ``[]``）：``None`` = 该来源未取到 →
   不可判；``[]`` = 取到了但为空 → 要素缺失。两者混为一谈会把「没查」报成「缺」；
4. **结论三字段齐不齐**（``basis_ref`` / ``source_views`` / ``duration_ms``）：
   缺任一 → 降级为不可判定，不允许出现「半条结论」。

这些守卫与具体要素无关，放在本模块里由五个检查器共用：**同一件事只有一个判定
口径**，不会出现「诊断要素把来源未取到判成缺失、体温要素判成不可判」这种
同一批次里结论互相打架的情况。

**为什么单独一层**：守卫需要引用规则条目（``RuleSpec``），若写在
``checkers/rules.py`` 里，各要素检查器模块就得 ``import rules``，而 ``rules``
又要 ``import`` 各要素检查器 —— 互相 import 即成环。本模块只依赖
``checkers/verdict.py`` 与 ``checkers/rule_spec.py``，依赖单向，导入顺序不踩环。
"""

from __future__ import annotations

import datetime as dt
import time
from typing import TYPE_CHECKING, Sequence

from .rule_spec import RuleSpec, basis_of
from .verdict import VERDICT_UNDETERMINED, Verdict, build_verdict

if TYPE_CHECKING:  # pragma: no cover - 仅供类型检查
    from ..normalize import CaseRecord


# ---------------------------------------------------------------------------
# 文本 / 日期工具（各要素共用同一口径：不猜、不静默置空）
# ---------------------------------------------------------------------------


def text_value(value: object) -> str:
    """取文本值；``None`` → 空串（**不是**「未取到」，那是 ``None`` 本身的语义）。"""

    if value is None:
        return ""
    return str(value).strip()


def parse_date_text(value: object) -> dt.date | None:
    """把 ISO 文本日期解析成 date；解析不出来返回 None（不猜）。"""

    text = text_value(value)
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d", "%Y-%m", "%Y年%m月%d日"):
        try:
            return dt.datetime.strptime(text.replace("T", " "), fmt).date()
        except ValueError:
            continue
    return None


def parse_datetime_text(value: object) -> dt.datetime | None:
    """把 ISO 文本时间解析成 datetime；解析不出来返回 None（不猜）。"""

    text = text_value(value)
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime(text.replace("T", " "), fmt)
        except ValueError:
            continue
    return None


# ---------------------------------------------------------------------------
# 结论生成
# ---------------------------------------------------------------------------


def verdict_from_rule(
    record: CaseRecord,
    rule: RuleSpec,
    views: Sequence[str],
    verdict: str,
    *,
    detail: str = "",
    missing: Sequence[str] = (),
    conflict: Sequence[str] = (),
    started: float,
    element: str = "",
) -> Verdict:
    """结论生成统一走 ``verdict.build_verdict``（三字段齐备 + 兜底降级）。

    本函数只做「把规则口径的上下文接上」，不再自己拼 ``Verdict``——
    这样「缺依据条款号 / 缺来源清单 / 判齐备却带缺失字段」这些半条结论
    在一处统一兜住。

    ``element`` 用于**跨要素复用的规则**改写结论的要素名：附录 A.1 的主键规则
    被五个要素共用，它的 ``rule.element`` 只对「培养」成立；别的要素借用这条
    规则时必须显式传自己的要素名，否则结论会顶着别的要素名进步骤账
    （要素名串味，界面证据卡会指错地方）。留空则用规则自身的要素名。
    """

    return build_verdict(
        case_key=record.case_key,
        element=element or rule.element,
        verdict=verdict,
        basis_ref=basis_of(rule),
        source_views=tuple(views),
        started=started,
        detail=detail,
        missing=missing,
        conflict=conflict,
        rule_id=rule.rule_id,
        rule_version=rule.rule_version,
    )


# ---------------------------------------------------------------------------
# 共享前置判定
# ---------------------------------------------------------------------------


def primary_key_guard(
    record: CaseRecord,
    rule: RuleSpec,
    views: Sequence[str],
    started: float,
    *,
    element: str = "",
) -> Verdict | None:
    """R3 主键守卫（附录 A.1）：主键不可派生 → 拒判挂起。

    住院次数非法（``0``、``"第一次"``、缺失）时**不猜**、**不与同住院号其他
    住院次合并**：本例挂起待人工处理，按不可判定处理。

    ``element`` 见 :func:`verdict_from_rule`：这条规则被五个要素共用，规则自身
    的 ``element`` 只对「培养」成立，其他要素必须显式传自己的要素名。
    """

    raw = text_value(record.inpatient_times_raw)
    if record.inpatient_times >= 1:
        return None
    reason = (
        f"住院次数非法（原始取值 {raw or '缺失'}），无法派生 (住院号, 住院次数) 主键"
        if raw
        else "住院次数缺失，无法派生 (住院号, 住院次数) 主键"
    )
    return verdict_from_rule(
        record,
        rule,
        views,
        VERDICT_UNDETERMINED,
        detail=f"{reason}；挂起待人工处理，不猜、不合并。",
        started=started,
        element=element,
    )


def cross_dept_guard(
    record: CaseRecord,
    rule: RuleSpec,
    views: Sequence[str],
    entries: Sequence[dict] | None,
    started: float,
) -> Verdict | None:
    """跨科室归属守卫（附录 A.3.5）：要素分散跨科室 → 不可判。

    院内视图常按科室分片存放（手术视图按执行科室分片、护理体温单按所在科室
    分片）。事实条目的归属科室与本次监测归属科室不一致时，该要素**不可判**：
    既不判 missing（当前科室视图确实查不到），也不借用他科室记录。
    """

    if entries is None:
        return None
    dept_code = text_value(record.dept_code)
    if not dept_code:
        return None
    for entry in entries:
        entry_dept = text_value(entry.get("dept"))
        if entry_dept and entry_dept != dept_code:
            return verdict_from_rule(
                record,
                rule,
                views,
                VERDICT_UNDETERMINED,
                detail=(
                    f"要素分散跨科室：记录归属科室 {entry_dept} ≠ 监测归属科室 "
                    f"{dept_code}，该要素不可判（不判缺失，也不跨科室借用）。"
                ),
                started=started,
            )
    return None


def not_retrieved_guard(
    record: CaseRecord,
    rule: RuleSpec,
    views: Sequence[str],
    element_label: str,
    entries: Sequence[dict] | None,
    started: float,
) -> Verdict | None:
    """「该来源未取到」守卫：来源不可用 → 不可判。

    归一化层用 ``None`` 表示「这张视图没取到」（见 ``ingest/normalize.py``），
    与「取到了但为空集合」（``[]``）是两回事：前者**不可判**，后者才是要素
    缺失或视图语义问题。两者混为一谈会把「没查」报成「缺」。
    """

    if entries is not None:
        return None
    return verdict_from_rule(
        record,
        rule,
        views,
        VERDICT_UNDETERMINED,
        detail=(
            f"{element_label}来源未取到（视图不可用或本路未接该来源），"
            "证据不足以判定该要素，不判缺失。"
        ),
        started=started,
    )


#: 供各要素检查器复用的「本步耗时」计时器（只计判定本身，不计取数）
def step_timer() -> float:
    """开始计时：判定耗时的口径是**只计判定本身**，取数耗时分列。"""

    return time.perf_counter()
