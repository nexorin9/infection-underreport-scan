"""幂等差异比对 → 漏报候选（与本院已上报台账对账）。

**这一层是本产品的主价值所在**：判定链（``chain/``）判的是「这条病例的监测
最小数据量齐不齐」；而**漏不漏报**要跟**本院已上报台账**对账才知道 ——
有病原学回报、没上报，就是漏报候选。

**为什么单独一层**：判定链管「单条病例怎么判」，差异比对管「这一批里哪些
还没报」。两者口径必须一致，否则会出现「判定链说齐备、差异比对说已上报」
这种互相打架的结论。本模块**不重算**判定 —— 它复用判定链产出的**候选级结论**
（``checkers/summary.py`` 的 :class:`CandidateSummary`），只做「比对 + 归并
成候选」这一件事。

**幂等键 = ``case_key|period|rule_version``**（口径规则表 ``checkers/rule_table.py``
的真源）。口径版本进键是这一层最要紧的一条纪律：

* 台账里存着 ``case|2026-02|v2``，当前口径也是 ``v2`` → **命中** → 已上报 →
  不再产候选；
* 口径升到 ``v3`` → 按 ``case|2026-02|v3`` **精确匹配不命中** → 重新产出候选，
  并标注「口径变更后重筛」。

**不做宽松匹配**：若按「同病例同月份就算报过」来匹配，口径一升版就再也不产
候选 —— 升版等于白升。这条纪律由 ``checkers/rule_table.py`` 的
``find_matching_idempotency_key()`` 实现，本模块直接复用它。

**候选级只计一次，多标本按行并列**：同一次住院可能送检多个标本（痰液 + 血
培养），那是**同一条候选**的多个标本行，不是多条候选 —— 漏报率按病例算，
按标本算会重复计数。

**冲突优先于缺失，候选只挂一个标签**：同要素多来源打架时，候选结论是
``conflict``，此时**不再叠加** ``missing`` 标签 —— 一条候选挂两个标签，会让
「漏报候选数」与「待补录数」各算一遍，同一例被数两次。冲突明细与缺失清单
仍分别留在候选的证据字段里（**不丢信息**），只是**标签只有一个**。

**与源产品的对应关系**：源产品（``agents.py``）在登记工具时就**拒绝重名**
（``_validate_tools_and_managed_agents``，``:405-413``）—— 重复的名字一次都
不许进下游，且把重复的名字**逐个点名**报出来。本轮把这套「重复项在进入
下游前被挡下 + 逐个点名」的纪律改写成院内口径：候选登记前按幂等键做差异
比对，重复投递的标本**只落一条候选**，重复的幂等键逐个点名记在
:attr:`InMemoryReportedLedger.duplicate_keys`。

**有意改写一处**：源产品遇重复名直接**抛错**（整个 agent 起不来）；院内一批
回报里有一条重复，不该让整批崩掉 —— 本轮是**去重后继续**，重复项记名留痕。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Iterable, Mapping, Protocol, Sequence

from ..checkers.rule_table import (
    RuleTableError,
    find_matching_idempotency_key,
    idempotency_key,
    split_idempotency_key,
)
from ..checkers.summary import aggregate_value, merge_source_views
from ..checkers.verdict import (
    RULE_VERSION,
    VERDICT_COMPLETE,
    VERDICT_CONFLICT,
    VERDICT_MISSING,
    VERDICT_UNDETERMINED,
    VERDICT_VALUES,
    Verdict,
)

__all__ = [
    "CANDIDATE_LABEL_COMPLETE",
    "CANDIDATE_LABEL_CONFLICT",
    "CANDIDATE_LABEL_MISSING",
    "CANDIDATE_LABEL_UNDETERMINED",
    "RECONCILE_ERROR_CODES",
    "CandidateSpecimenRow",
    "InMemoryReportedLedger",
    "ReconcileError",
    "ReconcileItem",
    "ReconcileResult",
    "ReportedEntry",
    "ReportedLedger",
    "UnderReportCandidate",
    "load_reported_ledger",
    "reconcile",
    "save_candidates",
]


#: 候选的四个标签，与结论四值同名同义。**一条候选只挂一个标签**。
CANDIDATE_LABEL_CONFLICT = VERDICT_CONFLICT
CANDIDATE_LABEL_MISSING = VERDICT_MISSING
CANDIDATE_LABEL_UNDETERMINED = VERDICT_UNDETERMINED
CANDIDATE_LABEL_COMPLETE = VERDICT_COMPLETE

#: 「口径变更后重筛」的标注文案（界面与周报共用）。
RESCREEN_LABEL = "口径变更后重筛"

RECONCILE_ERROR_CODES: dict[str, str] = {
    "RECONCILE_PERIOD_INVALID": "监测月份（period）为空，不能算幂等键",
    "RECONCILE_RULE_VERSION_INVALID": "口径版本为空，不能算幂等键",
    "RECONCILE_ITEM_INVALID": "待比对条目缺病例主键或候选级结论",
    "RECONCILE_VERDICT_INVALID": "候选级结论取值不在结论四值内",
    "RECONCILE_LEDGER_KEY_INVALID": "已上报台账条目的幂等键格式非法",
    "RECONCILE_LEDGER_ROW_INVALID": "已上报台账文件的一行不可解析",
    "RECONCILE_SINK_FAILED": "漏报候选落库失败",
}


class ReconcileError(ValueError):
    """差异比对错误（带稳定错误码 ``code``）。"""

    def __init__(self, message: str, code: str = "RECONCILE_ITEM_INVALID") -> None:
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------
# 已上报台账
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ReportedEntry:
    """本院已上报台账里的一条记录。

    * ``idempotency_key`` —— 上报时用的幂等键 ``case_key|period|rule_version``；
    * ``receipt`` —— 院感监测系统回执号（空 = 还没拿到回执）；
    * ``reported_at`` —— 上报时刻（文本即可，格式 ``YYYY-MM-DD HH:mm``）。
    """

    idempotency_key: str
    case_key: str
    period: str
    rule_version: str
    receipt: str = ""
    reported_at: str = ""
    dept_code: str = ""

    @classmethod
    def from_idempotency_key(
        cls,
        key: str,
        *,
        receipt: str = "",
        reported_at: str = "",
        dept_code: str = "",
    ) -> "ReportedEntry":
        """从幂等键构造一条已上报记录。

        键格式非法 → 抛 :class:`ReconcileError`（``RECONCILE_LEDGER_KEY_INVALID``），
        **不静默拼一个坏键**。
        """

        try:
            case_key, period, rule_version = split_idempotency_key(key)
        except RuleTableError as exc:
            raise ReconcileError(
                f"已上报台账条目的幂等键格式非法：{key!r}（{exc}）",
                "RECONCILE_LEDGER_KEY_INVALID",
            ) from exc
        return cls(
            idempotency_key=key,
            case_key=case_key,
            period=period,
            rule_version=rule_version,
            receipt=receipt,
            reported_at=reported_at,
            dept_code=dept_code,
        )


class ReportedLedger(Protocol):
    """已上报台账的读取协议。

    实现方可以是内存表（测试 / 一次性对账），也可以是 SQLite 上的回执台账
    （任务 id 39 / 41 落库）。本模块只依赖这三个读取动作。
    """

    def entries(self) -> Sequence[ReportedEntry]:
        """台账里的全部记录。"""
        ...

    def keys(self) -> Sequence[str]:
        """台账里全部幂等键。"""
        ...

    def find(
        self, case_key: str, period: str, rule_version: str
    ) -> ReportedEntry | None:
        """按 (病例主键, 监测月份, 口径版本) 精确查一条；查不到 → ``None``。"""
        ...

    def versions_for(self, case_key: str, period: str) -> Sequence[str]:
        """同一 (病例主键, 监测月份) 下台账里出现过的**全部**口径版本。"""
        ...


class InMemoryReportedLedger:
    """内存态已上报台账。

    * 幂等键唯一：同一条记录重复投递**只留一条**，重复的键逐个记名
      （:attr:`duplicate_keys`）—— 对齐源产品登记工具时「重名逐个点名」的
      纪律，只是这里**不抛错**：院内一批回报里有一条重复，不该让整批崩掉。
    """

    def __init__(self, entries: Iterable[ReportedEntry] = ()) -> None:
        self._by_key: dict[str, ReportedEntry] = {}
        self._duplicates: list[str] = []
        for entry in entries:
            self.add(entry)

    # -- 写入 ---------------------------------------------------------------

    def add(self, entry: ReportedEntry) -> bool:
        """落一条已上报记录。

        返回 ``True`` = 新落了一条；``False`` = 幂等键已存在（复用，不重复落，
        并把该键记进 :attr:`duplicate_keys`）。
        """

        key = str(entry.idempotency_key or "").strip()
        if not key:
            raise ReconcileError(
                "已上报台账条目的幂等键为空", "RECONCILE_LEDGER_KEY_INVALID"
            )
        if key in self._by_key:
            self._duplicates.append(key)
            return False
        self._by_key[key] = entry
        return True

    # -- 读取 ---------------------------------------------------------------

    def entries(self) -> tuple[ReportedEntry, ...]:
        return tuple(self._by_key.values())

    def keys(self) -> tuple[str, ...]:
        return tuple(self._by_key.keys())

    def find(
        self, case_key: str, period: str, rule_version: str
    ) -> ReportedEntry | None:
        expected = idempotency_key(case_key, period, rule_version)
        return self._by_key.get(expected)

    def versions_for(self, case_key: str, period: str) -> tuple[str, ...]:
        found: list[str] = []
        for entry in self._by_key.values():
            if entry.case_key == case_key and entry.period == period:
                if entry.rule_version not in found:
                    found.append(entry.rule_version)
        return tuple(found)

    # -- 留痕 ---------------------------------------------------------------

    @property
    def duplicate_keys(self) -> tuple[str, ...]:
        """重复投送的幂等键（逐个点名，顺序即投送顺序）。"""

        return tuple(self._duplicates)

    def __len__(self) -> int:
        return len(self._by_key)


def load_reported_ledger(path: str | Path) -> InMemoryReportedLedger:
    """从 JSONL 文件读入已上报台账。

    每行一个对象，至少含 ``idempotency_key``；可选 ``receipt`` /
    ``reported_at`` / ``dept_code``。这是院感科从院感监测系统导出「已上报
    清单」后的落地入口 —— 首次对账时台账是空的，用这份导出补齐历史。

    某行不可解析 → 抛 :class:`ReconcileError`（``RECONCILE_LEDGER_ROW_INVALID``），
    并在消息里点名行号，**不静默跳过**（跳一行就可能漏掉一条已上报记录，
    漏报率立刻偏了）。
    """

    raw = Path(path)
    if not raw.exists():
        raise ReconcileError(
            f"已上报台账文件不存在：{raw}", "RECONCILE_LEDGER_ROW_INVALID"
        )
    ledger = InMemoryReportedLedger()
    for lineno, line in enumerate(raw.read_text(encoding="utf-8").splitlines(), start=1):
        text = line.strip()
        if not text:
            continue
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ReconcileError(
                f"已上报台账文件第 {lineno} 行不是合法 JSON：{exc}",
                "RECONCILE_LEDGER_ROW_INVALID",
            ) from exc
        if not isinstance(payload, Mapping):
            raise ReconcileError(
                f"已上报台账文件第 {lineno} 行不是对象",
                "RECONCILE_LEDGER_ROW_INVALID",
            )
        key = str(payload.get("idempotency_key", "") or "").strip()
        if not key:
            raise ReconcileError(
                f"已上报台账文件第 {lineno} 行缺 idempotency_key",
                "RECONCILE_LEDGER_ROW_INVALID",
            )
        ledger.add(
            ReportedEntry.from_idempotency_key(
                key,
                receipt=str(payload.get("receipt", "") or ""),
                reported_at=str(payload.get("reported_at", "") or ""),
                dept_code=str(payload.get("dept_code", "") or ""),
            )
        )
    return ledger


# ---------------------------------------------------------------------------
# 待比对条目
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ReconcileItem:
    """一条待与台账比对的候选级结论。

    * ``case_key`` —— 病例主键（HMAC 派生，不含姓名 / 床号 / 身份证）；
    * ``specimen_no`` / ``pathogen_name`` —— 标本行标识（同病例多标本时并列）；
    * ``verdict`` —— **候选级**结论（``element='候选'``），带齐依据条款号 /
      来源视图 / 耗时三字段。
    """

    case_key: str
    specimen_no: str
    pathogen_name: str
    verdict: Verdict
    dept_code: str = ""
    dept_name: str = ""

    @classmethod
    def from_summary(
        cls, record: Any, summary: Any, *, verdict: Verdict | None = None
    ) -> "ReconcileItem":
        """从「病例记录 + 候选级汇总」构造一条待比对条目。

        ``verdict`` 缺省取 ``summary.verdict``（归并出来的候选级结论）。
        """

        candidate_verdict = verdict if verdict is not None else getattr(summary, "verdict")
        return cls(
            case_key=str(getattr(record, "case_key", "") or ""),
            specimen_no=str(getattr(record, "specimen_no", "") or ""),
            pathogen_name=str(getattr(record, "pathogen_name", "") or ""),
            verdict=candidate_verdict,
            dept_code=str(getattr(record, "dept_code", "") or ""),
            dept_name=str(getattr(record, "dept_name", "") or ""),
        )

    def validate(self) -> None:
        """条目自检：主键与结论四值都要站得住。"""

        if not str(self.case_key or "").strip():
            raise ReconcileError(
                "待比对条目缺病例主键（case_key 为空）", "RECONCILE_ITEM_INVALID"
            )
        value = str(getattr(self.verdict, "verdict", "") or "")
        if value not in VERDICT_VALUES:
            raise ReconcileError(
                f"候选级结论取值非法：{value!r} 不在 {VERDICT_VALUES} 内",
                "RECONCILE_VERDICT_INVALID",
            )


# ---------------------------------------------------------------------------
# 候选
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CandidateSpecimenRow:
    """候选下的一条标本行（同病例多标本时并列展示）。"""

    specimen_no: str
    pathogen_name: str
    verdict: str
    basis_ref: str
    source_views: tuple[str, ...] = ()
    detail: str = ""

    def as_row(self) -> dict[str, str]:
        return {
            "specimen_no": self.specimen_no,
            "pathogen_name": self.pathogen_name,
            "verdict": self.verdict,
            "basis_ref": self.basis_ref,
            "source_views": ";".join(self.source_views),
            "detail": self.detail,
        }


@dataclass(frozen=True)
class UnderReportCandidate:
    """一条漏报候选 —— 本院有病原学回报、但当前口径下未上报的病例。

    **证据字段（界面点回用）**：

    * ``basis_ref`` —— 依据 WS/T 312 哪一节；
    * ``source_views`` —— 读了哪几张表；
    * ``missing_elements`` —— 缺哪个要素；
    * ``conflict_items`` —— 跟哪条口径冲突。
    """

    case_key: str
    period: str
    rule_version: str
    idempotency_key: str
    verdict: str
    basis_ref: str
    source_views: tuple[str, ...] = ()
    missing_elements: tuple[str, ...] = ()
    conflict_items: tuple[str, ...] = ()
    specimen_rows: tuple[CandidateSpecimenRow, ...] = ()
    #: 口径变更后重筛：台账里这条病例是按**别的**口径版本报过的。
    rescreened: bool = False
    previous_rule_versions: tuple[str, ...] = ()
    #: 本批里被去重掉的重复标本行（同一标本重复投递）。
    duplicate_specimens: tuple[str, ...] = ()
    dept_code: str = ""
    dept_name: str = ""
    duration_ms: float = 0.0
    detail: str = ""

    @property
    def label(self) -> str:
        """候选的**唯一标签**（结论四值之一）。

        冲突优先于缺失：候选结论是 ``conflict`` 时标签就是 ``conflict``，
        **不再叠加** ``missing``（一病例挂两个标签会被重复计数）。
        """

        return self.verdict

    @property
    def labels(self) -> tuple[str, ...]:
        """标签清单（恒为 0 或 1 项 —— 候选只挂一个标签）。"""

        return (self.label,) if self.label else ()

    def as_payload(self) -> dict[str, Any]:
        """落库载荷（**不含**姓名 / 床号 / 身份证 / 原始住院号）。"""

        return {
            "case_key": self.case_key,
            "period": self.period,
            "rule_version": self.rule_version,
            "idempotency_key": self.idempotency_key,
            "verdict": self.verdict,
            "label": self.label,
            "basis_ref": self.basis_ref,
            "source_views": list(self.source_views),
            "missing_elements": list(self.missing_elements),
            "conflict_items": list(self.conflict_items),
            "specimen_rows": [row.as_row() for row in self.specimen_rows],
            "rescreened": self.rescreened,
            "previous_rule_versions": list(self.previous_rule_versions),
            "duplicate_specimens": list(self.duplicate_specimens),
            "dept_code": self.dept_code,
            "dept_name": self.dept_name,
            "duration_ms": round(self.duration_ms, 3),
            "detail": self.detail,
        }

    def as_row(self) -> dict[str, str]:
        """展开成可落盘的标量行（CSV / JSON 通用）。"""

        return {
            "case_key": self.case_key,
            "period": self.period,
            "rule_version": self.rule_version,
            "idempotency_key": self.idempotency_key,
            "verdict": self.verdict,
            "label": self.label,
            "basis_ref": self.basis_ref,
            "source_views": ";".join(self.source_views),
            "missing_elements": ";".join(self.missing_elements),
            "conflict_items": ";".join(self.conflict_items),
            "specimen_rows": ";".join(
                f"{row.specimen_no}/{row.pathogen_name}={row.verdict}"
                for row in self.specimen_rows
            ),
            "rescreened": "是" if self.rescreened else "否",
            "previous_rule_versions": ";".join(self.previous_rule_versions),
            "duplicate_specimens": ";".join(self.duplicate_specimens),
            "dept_code": self.dept_code,
            "dept_name": self.dept_name,
            "duration_ms": f"{self.duration_ms:.3f}",
            "detail": self.detail,
        }


@dataclass(frozen=True)
class ReconcileResult:
    """一次差异比对的结果。"""

    candidates: tuple[UnderReportCandidate, ...] = ()
    #: 已上报被跳过的幂等键（不产候选）。
    already_reported: tuple[str, ...] = ()
    #: 口径变更后重筛的幂等键（产候选，但标注了重筛）。
    rescreened: tuple[str, ...] = ()
    #: 本批里被去重掉的重复标本（同一标本重复投递）。
    duplicates_dropped: tuple[str, ...] = ()
    period: str = ""
    rule_version: str = ""

    @property
    def candidate_count(self) -> int:
        return len(self.candidates)

    def labels(self) -> dict[str, int]:
        """按标签分组的候选数（一条候选只挂一个标签，不会重复计数）。"""

        counts: dict[str, int] = {}
        for candidate in self.candidates:
            counts[candidate.label] = counts.get(candidate.label, 0) + 1
        return counts

    def candidates_by_case(self) -> dict[str, UnderReportCandidate]:
        """按病例主键索引（同一病例只一条候选）。"""

        return {candidate.case_key: candidate for candidate in self.candidates}


# ---------------------------------------------------------------------------
# 比对主流程
# ---------------------------------------------------------------------------


def _dedup_items(items: Sequence[ReconcileItem]) -> tuple[list[ReconcileItem], list[str]]:
    """同一标本重复投递 → 只留一条，多余的记名。

    去重键 = ``(case_key, specimen_no, pathogen_name)``：同一标本同一病原体
    投两次是**重复投递**；同一标本不同病原体是**多病原体标本**，不是重复。
    """

    unique: list[ReconcileItem] = []
    seen: dict[tuple[str, str, str], int] = {}
    duplicates: list[str] = []
    for item in items:
        key = (item.case_key, item.specimen_no, item.pathogen_name)
        if key in seen:
            duplicates.append(item.specimen_no)
            continue
        seen[key] = len(unique)
        unique.append(item)
    return unique, duplicates


def _merge_group(
    items: Sequence[ReconcileItem],
    *,
    period: str,
    rule_version: str,
    duplicates: Sequence[str],
) -> UnderReportCandidate:
    """把同一病例的若干标本行归并成**一条**候选。

    归并口径与判定链一致（冲突 > 缺失 > 不可判定 > 齐备），并且**证据只取
    与归并结论同值的那几条** —— 结论是 ``conflict`` 就只带冲突明细，
    **不叠加**缺失标签（避免一病例多标签被重复计数）。
    """

    merged = aggregate_value([item.verdict for item in items])
    winners = [item for item in items if item.verdict.verdict == merged]

    missing_elements: list[str] = []
    conflict_items: list[str] = []
    for item in winners:
        for name in item.verdict.expected_missing_elements or ():
            if name not in missing_elements:
                missing_elements.append(name)
        for entry in item.verdict.conflict_detail or ():
            if entry not in conflict_items:
                conflict_items.append(entry)

    # 冲突优先于缺失：结论是冲突时，缺失清单**不叠加**到标签上。
    # （正常路径下 winners 里本就没有 missing 结论的条目；这里是防御，
    #   保证口径被改成别的归并顺序时也不会出现「冲突 + 缺失」双标签。）
    if merged == VERDICT_CONFLICT:
        missing_elements = []

    specimen_rows = tuple(
        CandidateSpecimenRow(
            specimen_no=item.specimen_no,
            pathogen_name=item.pathogen_name,
            verdict=item.verdict.verdict,
            basis_ref=item.verdict.basis_ref,
            source_views=tuple(item.verdict.source_views or ()),
            detail=item.verdict.detail,
        )
        for item in items
    )

    head = items[0]
    source_views = merge_source_views([item.verdict for item in items])
    duration_ms = sum(float(item.verdict.duration_ms or 0.0) for item in items)

    detail = "候选归并：" + " > ".join(
        f"{row.specimen_no}/{row.pathogen_name}={row.verdict}" for row in specimen_rows
    )
    if missing_elements:
        detail += "。缺要素：" + "、".join(missing_elements)
    if conflict_items:
        detail += "。冲突：" + "；".join(conflict_items)
    if duplicates:
        detail += "。重复投递已去重：" + "、".join(duplicates)

    return UnderReportCandidate(
        case_key=head.case_key,
        period=period,
        rule_version=rule_version,
        idempotency_key=idempotency_key(head.case_key, period, rule_version),
        verdict=merged,
        basis_ref=winners[0].verdict.basis_ref,
        source_views=source_views,
        missing_elements=tuple(missing_elements),
        conflict_items=tuple(conflict_items),
        specimen_rows=specimen_rows,
        duplicate_specimens=tuple(duplicates),
        dept_code=head.dept_code,
        dept_name=head.dept_name,
        duration_ms=duration_ms,
        detail=detail,
    )


def reconcile(
    items: Iterable[ReconcileItem],
    ledger: ReportedLedger,
    *,
    period: str,
    rule_version: str = RULE_VERSION,
) -> ReconcileResult:
    """与已上报台账做幂等差异比对，产出漏报候选。

    流程：

    1. 校验监测月份与口径版本（两者进幂等键，任一为空都不该算出键）；
    2. **按 (病例主键, 监测月份, 口径版本) 分组** —— 同病例多标本归成一条
       候选，标本级重复投递就地去重；
    3. 逐组查台账：命中当前口径版本 → **已上报**，不产候选；未命中但台账里
       有别的口径版本 → **口径变更后重筛**，产候选并标注；
    4. 未命中 → 产候选：结论按判定链的归并口径合并，证据字段（缺哪个要素 /
       跟哪条口径冲突 / 依据哪一节 / 读了哪几张表）随候选一起落。

    **不做宽松匹配**：已上报的判定只认精确命中当前口径版本的幂等键。
    """

    period_text = str(period or "").strip()
    if not period_text:
        raise ReconcileError(
            "监测月份（period）为空，不能算幂等键", "RECONCILE_PERIOD_INVALID"
        )
    version_text = str(rule_version or "").strip()
    if not version_text:
        raise ReconcileError(
            "口径版本为空，不能算幂等键", "RECONCILE_RULE_VERSION_INVALID"
        )

    # ① 分组（保持首次出现顺序，产出顺序稳定）
    groups: dict[tuple[str, str, str], list[ReconcileItem]] = {}
    for item in items:
        item.validate()
        key = (item.case_key, period_text, version_text)
        groups.setdefault(key, []).append(item)

    candidates: list[UnderReportCandidate] = []
    already_reported: list[str] = []
    rescreened: list[str] = []
    duplicates_dropped: list[str] = []

    for (case_key, group_period, group_version), group in groups.items():
        unique, duplicates = _dedup_items(group)
        duplicates_dropped.extend(duplicates)

        key = idempotency_key(case_key, group_period, group_version)

        # ② 台账精确命中当前口径版本 → 已上报，不产候选。
        matched = find_matching_idempotency_key(
            case_key,
            group_period,
            ledger.keys(),
            rule_version=group_version,
        )
        if matched is not None:
            already_reported.append(matched)
            continue

        # ③ 台账里同病例同月份但口径版本不同 → 口径变更后重筛。
        others = [
            version
            for version in ledger.versions_for(case_key, group_period)
            if version != group_version
        ]

        candidate = _merge_group(
            unique, period=group_period, rule_version=group_version, duplicates=duplicates
        )
        if others:
            candidate = replace(
                candidate,
                rescreened=True,
                previous_rule_versions=tuple(others),
                detail=(
                    f"{RESCREEN_LABEL}（台账里按 {'/'.join(others)} 报过）。"
                    + candidate.detail
                ),
            )
            rescreened.append(candidate.idempotency_key)

        candidates.append(candidate)

    return ReconcileResult(
        candidates=tuple(candidates),
        already_reported=tuple(already_reported),
        rescreened=tuple(rescreened),
        duplicates_dropped=tuple(duplicates_dropped),
        period=period_text,
        rule_version=version_text,
    )


# ---------------------------------------------------------------------------
# 落库
# ---------------------------------------------------------------------------


def save_candidates(store: Any, result: ReconcileResult) -> tuple[int, int]:
    """把漏报候选落进候选表，返回 ``(新增条数, 复用条数)``。

    幂等键用**上报口径的** ``case_key|period|rule_version`` —— 候选表上的
    唯一索引（``ux_chain_candidate``）兜底：同一病例同一监测月份同一口径版本
    只可能有一条候选，重复投递 / 重复比对都不会多出一条。

    落库失败 → 抛 :class:`ReconcileError`（``RECONCILE_SINK_FAILED``），
    **不静默丢候选**。
    """

    created = 0
    reused = 0
    for candidate in result.candidates:
        try:
            ok = store.save_candidate(
                idempotency_key=candidate.idempotency_key,
                case_key=candidate.case_key,
                rule_version=candidate.rule_version,
                verdict=candidate.verdict,
                basis_ref=candidate.basis_ref,
                payload=json.dumps(candidate.as_payload(), ensure_ascii=False),
            )
        except Exception as exc:  # noqa: BLE001 - 落库异常统一转成稳定错误码
            raise ReconcileError(
                f"漏报候选落库失败（{candidate.idempotency_key}）：{exc}",
                "RECONCILE_SINK_FAILED",
            ) from exc
        if ok:
            created += 1
        else:
            reused += 1
    return created, reused
