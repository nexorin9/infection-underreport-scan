"""口径变更影响分析：升版后哪些历史候选结论会变。

**这一层解决什么问题**：院内口径细则（WS/T 312 只给最小数据量，「哪几个要素算
齐备」是院内自己定的）改一次，历史候选的结论就可能变 —— 昨天判「要素齐备」的
病例，今天按新口径可能是「要素缺失」；昨天判「缺药敏」不成立的，今天可能成立。
如果每次升版都「全量重跑全院，然后把结果全当新的」，院感科会收到一屏看不出
哪几条真的变了的通知，等于没有信号。

本模块给的是**差集信号**：

1. **规则差集**（:func:`diff_rule_tables`）—— 新旧两版规则表逐条比对，得出
   「新增 / 修改 / 失效」三类规则 id 及其字段级差异；
2. **受影响候选定位**——候选结论**依赖的规则 id** 落在差异集内 → 该候选受影响；
   不在差异集内 → **不受影响**（不重算，也不假装「重算过但没变」）；
3. **逐条给出旧结论 / 新结论 / 变化原因**（哪条规则、哪个字段、期望依据条款号）
   —— 院感科要能点回「为什么这条变了」；
4. **预演优先**（:func:`analyze_impact`）—— 默认**只算不落库**，不改任何台账
   记录；落库必须显式开关且记录操作人。

**为什么这是「可维护的口径」与「一次性脚本」的分界**：口径改一次，程序能说出
「这一批历史候选里，有 3 条会变，分别因为哪条规则、哪个字段」；口径改一次只
留一句「已重新筛查」，等于把判断成本又推回院感科。

**与源产品的对应关系**：源产品（``memory.py``）的 ``AgentMemory`` 把每一步留成
一等对象（``ActionStep``），并提供 ``get_full_steps()``（``memory.py:242``）与
``replay()``（``memory.py:248``）**按需回看历史步骤**；本轮改写为「按 case_key
回看历史候选结论 + 按规则差集定位受影响的那几条」—— 源产品回看的是「agent 当
时怎么走的」，本轮回看的是「**这条候选当时按哪条口径判的**」。差集计算本身在
源产品里**没有对应能力**（新建）：源是单次运行、无版本化配置。

**一个容易做错的地方**：规则表升版时，**每一条规则的 ``rule_version`` 都会变**
（``…@v2 → …@v3``）。若把它算进字段差异，**每条规则都会显示「被修改」**，整个
差集就废了 —— 升版本身不是口径变化。因此 :data:`COMPARED_FIELDS` **显式排除**
``rule_version``，只比口径语义字段（依据条款号 / 判定算子 / 表达式 / 结论映射 /
生效期 / 确认标记 …）。
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Protocol, Sequence

from ..normalize import CaseRecord
from .rule_spec import (
    ELEMENT_CANDIDATE,
    RULE_R12_SUMMARY_PRIORITY,
    RuleSpec,
    basis_of,
)
from .rule_table import RuleTable, RuleTableError
from .verdict import VERDICT_VALUES, Verdict

__all__ = [
    "COMPARED_FIELDS",
    "CHANGE_ADDED",
    "CHANGE_MODIFIED",
    "CHANGE_REMOVED",
    "IMPACT_ERROR_CODES",
    "HistoricalCandidate",
    "ImpactError",
    "ImpactReport",
    "ImpactSink",
    "ImpactedCandidate",
    "InMemoryImpactSink",
    "RuleChange",
    "RuleTableDiff",
    "analyze_impact",
    "dependencies_of",
    "diff_rule_tables",
    "recompute_from_record",
    "rule_table_from_spec",
    "summary_policy_from_table",
]


# ---------------------------------------------------------------------------
# 稳定错误码
# ---------------------------------------------------------------------------

#: 影响分析的稳定错误码（界面提示与排障按码取文案，不按文案匹配）。
IMPACT_ERROR_CODES: dict[str, str] = {
    "IMPACT_DIFF_VERSION_SAME": "新旧口径版本相同，算不出升版影响",
    "IMPACT_COMMIT_OPERATOR_REQUIRED": "落库影响分析结果必须记录操作人",
    "IMPACT_SINK_MISSING": "落库模式必须给出台账落点",
    "IMPACT_RECORD_MISSING": "受影响候选缺少病例事实，无法按新口径重算",
    "IMPACT_RECOMPUTE_FAILED": "按新口径重算失败",
    "IMPACT_SPEC_INVALID": "口径规则表规格文件不合法",
}


class ImpactError(ValueError):
    """影响分析错误（编码错，不是业务结论）。

    带稳定错误码，界面与日志按码取文案。
    """

    def __init__(self, message: str, code: str = "IMPACT_SPEC_INVALID") -> None:
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------
# 变化类型与比对字段
# ---------------------------------------------------------------------------

#: 规则变化类型：新增 / 修改 / 失效。
CHANGE_ADDED = "added"
CHANGE_MODIFIED = "modified"
CHANGE_REMOVED = "removed"

#: 参与「口径是否真的变了」比对的字段。
#:
#: **不含 ``rule_version``**：升版时每条规则的版本号都会变（``…@v2 → …@v3``），
#: 那是升版本身，不是口径变化。把它算进差异会让**每条规则都显示「被修改」**，
#: 差集信号直接作废。
COMPARED_FIELDS: tuple[str, ...] = (
    "basis_ref",
    "element",
    "operator",
    "title",
    "confirmed",
    "effective_from",
    "effective_to",
    "expression",
    "true_verdict",
    "false_verdict",
    "priority",
)


# ---------------------------------------------------------------------------
# 历史候选
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HistoricalCandidate:
    """一条历史候选结论（升版影响分析的比对对象）。

    * ``case_key`` —— 脱敏病例主键（HMAC 派生 + 住院次数），**不含**姓名 / 床号 /
      身份证 / 原始住院号；
    * ``period`` —— 监测月份（分区用）；
    * ``rule_version`` —— 这条结论产自哪一版口径；
    * ``verdict`` —— 旧结论值（四值之一）；
    * ``basis_ref`` —— 旧结论的依据条款号 + 口径版本；
    * ``rule_ids`` —— **这条结论依赖的规则 id**（判定链依赖集）。受影响判定就
      看它与规则差集有没有交集；
    * ``record`` —— 病例事实（重算用；缺了就只能定位、不能给新结论）。
    """

    case_key: str
    period: str
    rule_version: str
    verdict: str
    basis_ref: str
    rule_ids: tuple[str, ...] = ()
    element: str = ELEMENT_CANDIDATE
    missing_elements: tuple[str, ...] = ()
    conflict_items: tuple[str, ...] = ()
    source_views: tuple[str, ...] = ()
    record: CaseRecord | None = None

    def as_row(self) -> dict[str, str]:
        """展开成可落盘的标量行（CSV / JSON 通用）。"""

        return {
            "case_key": self.case_key,
            "period": self.period,
            "rule_version": self.rule_version,
            "element": self.element,
            "verdict": self.verdict,
            "basis_ref": self.basis_ref,
            "rule_ids": ";".join(self.rule_ids),
            "missing_elements": ";".join(self.missing_elements),
            "conflict_detail": ";".join(self.conflict_items),
            "source_views": ";".join(self.source_views),
        }


def dependencies_of(
    summary: Any,
    extra_rule_ids: Iterable[str] = (),
) -> tuple[str, ...]:
    """从候选级汇总里抽依赖的规则 id 集合（去重、顺序稳定）。

    ``summary`` 是 ``checkers/summary.py`` 的 :class:`CandidateSummary`（或任何
    带 ``element_verdicts`` 与 ``verdict`` 属性的对象）：

    * 逐条要素结论的 ``rule_id``（要素检查器按口径条目判，结论带着规则 id）；
    * 候选级结论的 ``rule_id``（归并口径 R12 —— 改归并顺序会影响**每一条**候选，
      所以它必须进依赖集）。

    ``extra_rule_ids`` 供调用方补充**表达式口径条目**（R13–R18）——那几条由
    ``apply_rule_table`` 单独求值，不进要素结论，但仍是这条候选的口径依赖。
    """

    ids: list[str] = []
    for verdict in getattr(summary, "element_verdicts", ()) or ():
        rule_id = getattr(verdict, "rule_id", "")
        if rule_id and rule_id not in ids:
            ids.append(rule_id)
    candidate_rule_id = getattr(getattr(summary, "verdict", None), "rule_id", "")
    if candidate_rule_id and candidate_rule_id not in ids:
        ids.append(candidate_rule_id)
    for rule_id in extra_rule_ids:
        if rule_id and rule_id not in ids:
            ids.append(rule_id)
    return tuple(ids)


# ---------------------------------------------------------------------------
# 规则差集
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RuleChange:
    """一条规则在新旧两版之间的变化。

    * ``rule_id`` —— 规则标识；
    * ``change_type`` —— ``added`` / ``modified`` / ``removed``；
    * ``changed_fields`` —— **哪些字段变了**（``modified`` 时非空）；
    * ``old_snapshot`` / ``new_snapshot`` —— 变化字段的旧值 / 新值；
    * ``element`` —— 规则服务的要素；
    * ``basis_ref`` —— **期望依据条款号（含口径版本）** —— 变化原因里要写给人看
      的那一条（新增取新表口径，失效取旧表口径，修改取新表口径）。
    """

    rule_id: str
    change_type: str
    changed_fields: tuple[str, ...] = ()
    old_snapshot: Mapping[str, str] = field(default_factory=dict)
    new_snapshot: Mapping[str, str] = field(default_factory=dict)
    element: str = ""
    basis_ref: str = ""
    title: str = ""

    def describe(self) -> str:
        """一句话说清「哪条规则、哪个字段、旧值→新值、期望依据条款号」。"""

        if self.change_type == CHANGE_ADDED:
            return (
                f"新增规则 {self.rule_id}（要素：{self.element or '未声明'}）"
                f"：{self.title or '（无标题）'}"
                f"；口径依据：{self.basis_ref or '未声明'}"
            )
        if self.change_type == CHANGE_REMOVED:
            return (
                f"规则 {self.rule_id} 失效（要素：{self.element or '未声明'}）"
                f"：{self.title or '（无标题）'}"
                f"；原口径依据：{self.basis_ref or '未声明'}"
            )
        parts: list[str] = []
        for name in self.changed_fields:
            old_value = self.old_snapshot.get(name, "")
            new_value = self.new_snapshot.get(name, "")
            parts.append(f"{name}：{old_value or '（空）'} → {new_value or '（空）'}")
        return (
            f"规则 {self.rule_id} 的 "
            + "；".join(parts)
            + f"；新口径依据：{self.basis_ref or '未声明'}"
        )

    def as_row(self) -> dict[str, str]:
        """展开成可落盘的标量行。"""

        return {
            "rule_id": self.rule_id,
            "change_type": self.change_type,
            "element": self.element,
            "changed_fields": ";".join(self.changed_fields),
            "old_values": ";".join(
                f"{name}={self.old_snapshot.get(name, '')}" for name in self.changed_fields
            ),
            "new_values": ";".join(
                f"{name}={self.new_snapshot.get(name, '')}" for name in self.changed_fields
            ),
            "basis_ref": self.basis_ref,
        }


@dataclass(frozen=True)
class RuleTableDiff:
    """新旧两版口径规则表的差集。"""

    from_version: str
    to_version: str
    added: tuple[RuleChange, ...] = ()
    modified: tuple[RuleChange, ...] = ()
    removed: tuple[RuleChange, ...] = ()

    @property
    def changed_rule_ids(self) -> tuple[str, ...]:
        """差异集里的全部规则 id（新增 + 修改 + 失效），顺序稳定。"""

        return tuple(
            change.rule_id for change in (*self.added, *self.modified, *self.removed)
        )

    @property
    def is_empty(self) -> bool:
        """差异集为空（口径语义没变，只有版本号变了）。"""

        return not self.changed_rule_ids

    def change_of(self, rule_id: str) -> RuleChange | None:
        """按规则 id 取变化条目（找不到 → ``None``）。"""

        for change in (*self.added, *self.modified, *self.removed):
            if change.rule_id == rule_id:
                return change
        return None

    def as_rows(self) -> list[dict[str, str]]:
        """展开成可落盘的标量行。"""

        return [
            change.as_row()
            for change in (*self.added, *self.modified, *self.removed)
        ]

    def describe(self) -> str:
        """一句话摘要（报告头部用）。"""

        return (
            f"{self.from_version} → {self.to_version}："
            f"新增 {len(self.added)} 条、修改 {len(self.modified)} 条、"
            f"失效 {len(self.removed)} 条"
        )


def _snapshot(rule: RuleSpec) -> dict[str, str]:
    """取规则参与比对的字段快照（标量化，便于落盘与展示）。"""

    snapshot: dict[str, str] = {}
    for name in COMPARED_FIELDS:
        value = getattr(rule, name, "")
        if isinstance(value, bool):
            snapshot[name] = "是" if value else "否"
        else:
            snapshot[name] = "" if value is None else str(value)
    return snapshot


def diff_rule_tables(old_table: RuleTable, new_table: RuleTable) -> RuleTableDiff:
    """比对新旧两版规则表，得出「新增 / 修改 / 失效」差集。

    * 新表有、旧表没有 → **新增**；
    * 旧表有、新表没有 → **失效**；
    * 两边都有且参与比对的字段有差异 → **修改**（并列出差异字段）；
    * 两边都有且口径语义字段完全一致 → **未变**（不差集里）。

    **版本号不同不算「口径变了」**：``rule_version`` 不在
    :data:`COMPARED_FIELDS` 内。

    新旧版本号相同 → 抛 :class:`ImpactError`（错误码
    ``IMPACT_DIFF_VERSION_SAME``）：同版本之间不存在「升版影响」。
    """

    if str(old_table.version).strip() == str(new_table.version).strip():
        raise ImpactError(
            f"新旧口径版本相同（{old_table.version}），算不出升版影响",
            "IMPACT_DIFF_VERSION_SAME",
        )

    old_rules = {rule.rule_id: rule for rule in old_table.rules}
    new_rules = {rule.rule_id: rule for rule in new_table.rules}

    added: list[RuleChange] = []
    modified: list[RuleChange] = []
    removed: list[RuleChange] = []

    for rule_id, new_rule in new_rules.items():
        old_rule = old_rules.get(rule_id)
        if old_rule is None:
            added.append(
                RuleChange(
                    rule_id=rule_id,
                    change_type=CHANGE_ADDED,
                    changed_fields=tuple(COMPARED_FIELDS),
                    old_snapshot={},
                    new_snapshot=_snapshot(new_rule),
                    element=new_rule.element,
                    basis_ref=basis_of(new_rule),
                    title=new_rule.title,
                )
            )
            continue
        old_snapshot = _snapshot(old_rule)
        new_snapshot = _snapshot(new_rule)
        changed = tuple(
            name for name in COMPARED_FIELDS if old_snapshot[name] != new_snapshot[name]
        )
        if changed:
            modified.append(
                RuleChange(
                    rule_id=rule_id,
                    change_type=CHANGE_MODIFIED,
                    changed_fields=changed,
                    old_snapshot={name: old_snapshot[name] for name in changed},
                    new_snapshot={name: new_snapshot[name] for name in changed},
                    element=new_rule.element,
                    basis_ref=basis_of(new_rule),
                    title=new_rule.title,
                )
            )

    for rule_id, old_rule in old_rules.items():
        if rule_id not in new_rules:
            removed.append(
                RuleChange(
                    rule_id=rule_id,
                    change_type=CHANGE_REMOVED,
                    changed_fields=tuple(COMPARED_FIELDS),
                    old_snapshot=_snapshot(old_rule),
                    new_snapshot={},
                    element=old_rule.element,
                    basis_ref=basis_of(old_rule),
                    title=old_rule.title,
                )
            )

    return RuleTableDiff(
        from_version=old_table.version,
        to_version=new_table.version,
        added=tuple(added),
        modified=tuple(modified),
        removed=tuple(removed),
    )


# ---------------------------------------------------------------------------
# 受影响候选
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ImpactedCandidate:
    """一条受口径变更影响的历史候选。

    * ``old_verdict`` / ``new_verdict`` —— 旧结论 / 新结论（``new_verdict`` 为空
      表示**尚未重算**，不是「重算了没变」）；
    * ``recomputed`` —— 是否真的按新口径重算过；
    * ``verdict_changed`` —— 结论是否真的变了（仅在 ``recomputed`` 时有意义）；
    * ``changed_rule_ids`` —— 命中的差异规则 id；
    * ``reason`` —— 变化原因（哪条规则、哪个字段、期望依据条款号）。
    """

    case_key: str
    period: str
    old_verdict: str
    new_verdict: str
    recomputed: bool
    verdict_changed: bool
    changed_rule_ids: tuple[str, ...]
    reason: str
    old_basis_ref: str = ""
    new_basis_ref: str = ""
    missing_elements: tuple[str, ...] = ()
    conflict_items: tuple[str, ...] = ()
    source_views: tuple[str, ...] = ()
    old_rule_version: str = ""

    def as_row(self) -> dict[str, str]:
        """展开成可落盘的标量行（CSV / JSON 通用）。"""

        return {
            "case_key": self.case_key,
            "period": self.period,
            "old_rule_version": self.old_rule_version,
            "old_verdict": self.old_verdict,
            "new_verdict": self.new_verdict,
            "recomputed": "是" if self.recomputed else "否",
            "verdict_changed": "是" if self.verdict_changed else "否",
            "changed_rule_ids": ";".join(self.changed_rule_ids),
            "old_basis_ref": self.old_basis_ref,
            "new_basis_ref": self.new_basis_ref,
            "missing_elements": ";".join(self.missing_elements),
            "conflict_detail": ";".join(self.conflict_items),
            "source_views": ";".join(self.source_views),
            "reason": self.reason,
        }


#: 重算回调：给一条候选与新口径表，返回新口径下的候选结论。
Recompute = Callable[[HistoricalCandidate, RuleTable], Verdict]


def summary_policy_from_table(table: RuleTable):
    """从口径规则表里取出**归并口径**（R12）声明的归并优先级。

    * 表里声明了 ``priority`` → 按它建一份 :class:`SummaryPolicy`（口径版本随表）；
    * 没声明 → 沿用代码里的默认归并口径。

    这是「口径细则写在数据里」的一处兑现：**归并顺序改了，候选结论就会跟着变**，
    且这个改动能被差异集看见（``priority`` 是 :data:`COMPARED_FIELDS` 之一）。
    """

    from .summary import DEFAULT_SUMMARY_POLICY, SummaryPolicy

    rule = None
    for candidate_rule in table.rules:
        if candidate_rule.rule_id == RULE_R12_SUMMARY_PRIORITY.rule_id:
            rule = candidate_rule
            break
    if rule is None or not rule.priority:
        return DEFAULT_SUMMARY_POLICY
    priority = tuple(
        item.strip() for item in rule.priority.split(">") if item.strip()
    )
    if sorted(priority) != sorted(VERDICT_VALUES):
        raise ImpactError(
            f"归并口径 {rule.rule_id} 的优先级非法：{rule.priority!r}"
            f"（须是结论四值 {VERDICT_VALUES} 的一个排列）",
            "IMPACT_SPEC_INVALID",
        )
    return SummaryPolicy(
        priority=priority,
        version=table.version,
        confirmed=rule.confirmed,
        basis_ref=basis_of(rule),
        rule_id=rule.rule_id,
    )


def recompute_from_record(
    candidate: HistoricalCandidate,
    new_table: RuleTable,
    *,
    policy: Any = None,
) -> Verdict:
    """默认重算实现：按新口径重跑五要素检查器并归并成候选结论。

    **口径说明**：候选级结论由五要素检查器归并得出，归并顺序取自**新表**的归并
    口径 R12（:func:`summary_policy_from_table`）—— 表里改了顺序，重算就按新顺序
    归并。**表达式口径条目（R13–R18）当前不进候选级归并**（它们是要素级细则），
    因此某条表达式规则改动时，受影响候选被正确**定位**，但候选级结论可能不变；
    报告里会写明这一点，不把「规则变了」说成「结论变了」。

    候选没有病例事实 → 抛 :class:`ImpactError`（错误码
    ``IMPACT_RECORD_MISSING``），**不拿旧结论冒充新结论**。
    """

    from .summary import summarize_record

    if candidate.record is None:
        raise ImpactError(
            f"候选 {candidate.case_key} 缺少病例事实，无法按新口径重算",
            "IMPACT_RECORD_MISSING",
        )
    summary = summarize_record(
        candidate.record,
        policy=policy if policy is not None else summary_policy_from_table(new_table),
    )
    return summary.verdict


# ---------------------------------------------------------------------------
# 台账落点
# ---------------------------------------------------------------------------


class ImpactSink(Protocol):
    """影响分析结果的落点。

    任务 id 39（SQLite 存储层）落地后由台账实现本协议；本模块只依赖协议，
    不依赖具体存储。
    """

    def write_impact(
        self,
        records: Sequence[ImpactedCandidate],
        *,
        operator: str,
        from_version: str,
        to_version: str,
    ) -> int:
        """落库影响分析结果，返回落库条数。"""

        ...  # pragma: no cover - 协议声明


@dataclass
class InMemoryImpactSink:
    """内存落点（测试与预演用；生产落库在任务 id 39）。

    记录每次 ``write_impact`` 的调用参数，便于断言「预演模式下一条都没落」。
    """

    rows: list[dict[str, str]] = field(default_factory=list)
    calls: list[dict[str, Any]] = field(default_factory=list)

    def write_impact(
        self,
        records: Sequence[ImpactedCandidate],
        *,
        operator: str,
        from_version: str,
        to_version: str,
    ) -> int:
        self.calls.append(
            {
                "operator": operator,
                "from_version": from_version,
                "to_version": to_version,
                "count": len(records),
            }
        )
        for record in records:
            row = record.as_row()
            row["operator"] = operator
            row["from_version"] = from_version
            row["to_version"] = to_version
            self.rows.append(row)
        return len(records)

    def row_count(self) -> int:
        """当前落库条数。"""

        return len(self.rows)


# ---------------------------------------------------------------------------
# 影响分析
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ImpactReport:
    """一次口径变更影响分析的产出。

    * ``diff`` —— 规则差集；
    * ``impacted`` —— 受影响候选（逐条带旧结论 / 新结论 / 变化原因）；
    * ``total_candidates`` —— 参与分析的历史候选总数；
    * ``unaffected_count`` —— **不受影响**的候选数（这些**没有**被重算）；
    * ``stale_version_count`` —— 产自其它口径版本的历史候选数（仍按规则 id 定位，
      但报告里单列，便于院感科判断这批数据是哪一版留下的）；
    * ``dry_run`` —— 是否为预演（预演不落库）；
    * ``persisted_count`` —— 实际落库条数。
    """

    diff: RuleTableDiff
    impacted: tuple[ImpactedCandidate, ...] = ()
    total_candidates: int = 0
    unaffected_count: int = 0
    stale_version_count: int = 0
    dry_run: bool = True
    persisted_count: int = 0
    operator: str = ""

    def changed_verdict_count(self) -> int:
        """结论真的变了的候选数。"""

        return sum(1 for item in self.impacted if item.verdict_changed)

    def pending_rerun_count(self) -> int:
        """受影响但**尚未重算**的候选数（不能拿旧结论冒充新结论）。"""

        return sum(1 for item in self.impacted if not item.recomputed)

    def as_rows(self) -> list[dict[str, str]]:
        """展开成可落盘的标量行。"""

        return [item.as_row() for item in self.impacted]

    def as_markdown(self) -> str:
        """渲染成 Markdown 报告（界面与周报附注用这份）。"""

        lines: list[str] = []
        lines.append(f"# 口径变更影响分析：{self.diff.from_version} → {self.diff.to_version}")
        lines.append("")
        lines.append(f"- 规则差集：{self.diff.describe()}")
        lines.append(
            f"- 历史候选：{self.total_candidates} 条；"
            f"受影响 {len(self.impacted)} 条；"
            f"不受影响 {self.unaffected_count} 条；"
            f"结论已变 {self.changed_verdict_count()} 条；"
            f"待重算 {self.pending_rerun_count()} 条"
        )
        lines.append(
            f"- 模式：{'预演（只算不落库）' if self.dry_run else '落库'}"
            + (f"；操作人：{self.operator}" if self.operator else "")
        )
        if self.stale_version_count:
            lines.append(
                f"- 其中 {self.stale_version_count} 条候选产自其它口径版本"
                "（仍按规则 id 定位受影响）"
            )
        lines.append("")
        lines.append("## 规则差集")
        lines.append("")
        lines.append("| 规则 | 变化 | 差异字段 | 依据 |")
        lines.append("|------|------|----------|------|")
        for change in (*self.diff.added, *self.diff.modified, *self.diff.removed):
            label = {
                CHANGE_ADDED: "新增",
                CHANGE_MODIFIED: "修改",
                CHANGE_REMOVED: "失效",
            }[change.change_type]
            lines.append(
                f"| {change.rule_id} | {label} | "
                f"{'、'.join(change.changed_fields) or '—'} | {change.basis_ref or '—'} |"
            )
        lines.append("")
        lines.append("## 受影响候选")
        lines.append("")
        if not self.impacted:
            lines.append("（没有候选落在规则差集内 —— 本次口径变更不影响历史结论。）")
            lines.append("")
            return "\n".join(lines)
        lines.append("| 病例主键 | 监测月份 | 旧结论 | 新结论 | 命中规则 | 变化原因 |")
        lines.append("|----------|----------|--------|--------|----------|----------|")
        for item in self.impacted:
            new_value = item.new_verdict or "（待重跑）"
            reason = item.reason.replace("|", "／")
            lines.append(
                f"| {item.case_key} | {item.period} | {item.old_verdict} | "
                f"{new_value} | {'、'.join(item.changed_rule_ids)} | {reason} |"
            )
        lines.append("")
        return "\n".join(lines)


def _change_reason(
    diff: RuleTableDiff,
    rule_ids: Sequence[str],
    candidate: HistoricalCandidate,
    *,
    new_verdict: Verdict | None,
) -> str:
    """拼出「变化原因」：哪条规则、哪个字段、期望依据条款号。"""

    parts: list[str] = []
    for rule_id in rule_ids:
        change = diff.change_of(rule_id)
        if change is None:  # pragma: no cover - 差异集与命中集合同源，正常不会发生
            continue
        parts.append(change.describe())
        if change.change_type == CHANGE_MODIFIED and "false_verdict" in change.changed_fields:
            parts.append(
                "该口径「为假」时的结论落点变了（口径细则改判，"
                "按新口径重跑才作数）"
            )
    if not parts:
        parts.append("候选依赖的规则落在本次口径差异集内")
    reason = "；".join(parts)

    if new_verdict is None:
        reason += "。尚未按新口径重算（旧结论保留，待重算后才可比）"
    else:
        changed = new_verdict.verdict != candidate.verdict
        reason += (
            f"。按新口径重算：{candidate.verdict} → {new_verdict.verdict}"
            f"（{'结论已变' if changed else '结论未变'}）"
        )
        if new_verdict.basis_ref:
            reason += f"；新依据：{new_verdict.basis_ref}"
    return reason


def analyze_impact(
    *,
    old_table: RuleTable,
    new_table: RuleTable,
    candidates: Sequence[HistoricalCandidate],
    recompute: Recompute | None = None,
    sink: ImpactSink | None = None,
    persist: bool = False,
    operator: str = "",
) -> ImpactReport:
    """分析一次口径升版对历史候选结论的影响。

    流程：

    1. 比对新旧两版规则表，得出差集（:func:`diff_rule_tables`）；
    2. 逐条历史候选：其依赖的规则 id 落在差集内 → **受影响**；否则 →
       **不受影响**（**不重算**，也不写进受影响清单 —— 不得全量重算后假装
       「都没变」）；
    3. 受影响候选逐条给出旧结论 / 新结论 / 变化原因（哪条规则、哪个字段、
       期望依据条款号）；
    4. **预演优先**：``persist=False``（默认）只产出报告，**不改任何台账记录**；
       ``persist=True`` 时必须给出台账落点（``sink``）并记录操作人。

    重算失败（缺病例事实 / 重算抛错）→ 抛 :class:`ImpactError`，**不静默说
    「没变」**：受影响但没算出来的候选，结论值留空并标注「待重跑」。
    """

    diff = diff_rule_tables(old_table, new_table)
    changed_ids = set(diff.changed_rule_ids)

    impacted: list[ImpactedCandidate] = []
    unaffected = 0
    stale_version = 0

    for candidate in candidates:
        hit = tuple(
            rule_id for rule_id in candidate.rule_ids if rule_id in changed_ids
        )
        if not hit:
            unaffected += 1
            continue

        if candidate.rule_version and candidate.rule_version != old_table.version:
            stale_version += 1

        new_verdict: Verdict | None = None
        if recompute is not None:
            try:
                new_verdict = recompute(candidate, new_table)
            except ImpactError:
                raise
            except Exception as exc:  # pragma: no cover - 兜底：重算异常不静默
                raise ImpactError(
                    f"候选 {candidate.case_key} 按新口径重算失败："
                    f"{type(exc).__name__} {str(exc)[:200]}",
                    "IMPACT_RECOMPUTE_FAILED",
                ) from exc

        if new_verdict is not None and new_verdict.verdict not in VERDICT_VALUES:
            raise ImpactError(
                f"候选 {candidate.case_key} 重算得到的结论值非法："
                f"{new_verdict.verdict!r}",
                "IMPACT_RECOMPUTE_FAILED",
            )

        impacted.append(
            ImpactedCandidate(
                case_key=candidate.case_key,
                period=candidate.period,
                old_verdict=candidate.verdict,
                new_verdict=new_verdict.verdict if new_verdict is not None else "",
                recomputed=new_verdict is not None,
                verdict_changed=bool(
                    new_verdict is not None
                    and new_verdict.verdict != candidate.verdict
                ),
                changed_rule_ids=hit,
                reason=_change_reason(
                    diff, hit, candidate, new_verdict=new_verdict
                ),
                old_basis_ref=candidate.basis_ref,
                new_basis_ref=new_verdict.basis_ref if new_verdict is not None else "",
                missing_elements=(
                    tuple(new_verdict.expected_missing_elements or ())
                    if new_verdict is not None
                    else candidate.missing_elements
                ),
                conflict_items=(
                    tuple(new_verdict.conflict_detail or ())
                    if new_verdict is not None
                    else candidate.conflict_items
                ),
                source_views=candidate.source_views,
                old_rule_version=candidate.rule_version,
            )
        )

    persisted = 0
    if persist:
        if sink is None:
            raise ImpactError(
                "落库模式必须给出台账落点（sink）",
                "IMPACT_SINK_MISSING",
            )
        if not str(operator or "").strip():
            raise ImpactError(
                "落库影响分析结果必须记录操作人",
                "IMPACT_COMMIT_OPERATOR_REQUIRED",
            )
        persisted = int(
            sink.write_impact(
                impacted,
                operator=str(operator).strip(),
                from_version=diff.from_version,
                to_version=diff.to_version,
            )
        )

    return ImpactReport(
        diff=diff,
        impacted=tuple(impacted),
        total_candidates=len(candidates),
        unaffected_count=unaffected,
        stale_version_count=stale_version,
        dry_run=not persist,
        persisted_count=persisted,
        operator=str(operator or "").strip(),
    )


# ---------------------------------------------------------------------------
# 规则表规格装载（CLI / 院方交表用）
# ---------------------------------------------------------------------------


def rule_table_from_spec(spec: Mapping[str, Any]) -> RuleTable:
    """从机读规格（JSON）装载一张口径规则表。

    规格形如::

        {"version": "v3", "rules": [{"rule_id": "...", "element": "...",
          "operator": "...", "basis_ref": "...", "title": "...",
          "confirmed": true, "expression": "", "true_verdict": "complete",
          "false_verdict": "missing"}]}

    ``rule_version`` 不由规格给（由表版本统一改写，与
    :meth:`RuleTable.with_version` 的口径一致）。装载失败 → 抛
    :class:`ImpactError`（错误码 ``IMPACT_SPEC_INVALID``）或
    :class:`RuleTableError`（表本身的构造期校验）。
    """

    if not isinstance(spec, Mapping):
        raise ImpactError(
            f"口径规则表规格必须是对象，实际是 {type(spec).__name__}",
            "IMPACT_SPEC_INVALID",
        )
    version = str(spec.get("version") or "").strip()
    if not version:
        raise ImpactError("口径规则表规格缺版本号", "IMPACT_SPEC_INVALID")
    raw_rules = spec.get("rules")
    if not isinstance(raw_rules, Sequence) or isinstance(raw_rules, (str, bytes)):
        raise ImpactError("口径规则表规格的 rules 必须是数组", "IMPACT_SPEC_INVALID")

    rules: list[RuleSpec] = []
    for index, entry in enumerate(raw_rules):
        if not isinstance(entry, Mapping):
            raise ImpactError(
                f"口径规则表规格第 {index + 1} 条不是对象",
                "IMPACT_SPEC_INVALID",
            )
        missing = [
            name
            for name in ("rule_id", "element", "operator", "basis_ref", "title")
            if not str(entry.get(name) or "").strip()
        ]
        if missing:
            raise ImpactError(
                f"口径规则表规格第 {index + 1} 条缺字段：{'、'.join(missing)}",
                "IMPACT_SPEC_INVALID",
            )
        rules.append(
            RuleSpec(
                rule_id=str(entry["rule_id"]).strip(),
                element=str(entry["element"]).strip(),
                operator=str(entry["operator"]).strip(),
                basis_ref=str(entry["basis_ref"]).strip(),
                rule_version=version,
                title=str(entry["title"]).strip(),
                confirmed=bool(entry.get("confirmed", True)),
                effective_from=str(entry.get("effective_from") or ""),
                effective_to=str(entry.get("effective_to") or ""),
                expression=str(entry.get("expression") or ""),
                true_verdict=str(entry.get("true_verdict") or "complete"),
                false_verdict=str(entry.get("false_verdict") or "missing"),
                priority=str(entry.get("priority") or ""),
            )
        )

    try:
        return RuleTable(version=version, rules=tuple(rules))
    except RuleTableError as exc:
        raise ImpactError(
            f"口径规则表规格不合法（{exc.code}）：{exc}",
            "IMPACT_SPEC_INVALID",
        ) from exc


def _now_iso() -> str:
    """当前时刻（ISO，秒级）—— 报告落库时刻用。"""

    return dt.datetime.now().replace(microsecond=0).isoformat()
