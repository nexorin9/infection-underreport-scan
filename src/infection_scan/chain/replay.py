"""回放与重投：按病例键回看「当时是怎么判的」，按口径版本重跑一次。

**这一层的来历**：源产品把「多步执行」做成**可回看的步骤对象**——
``github_ref/smolagents/src/smolagents/memory.py:214-277`` ``AgentMemory`` 串起
步骤序列，并给两条取数口径：``get_full_steps()``（``:242``，按需取全步骤序列）
与 ``replay()``（``:248``，回放历史步骤）。源产品的 ``replay()`` 是**只读**的
——它只把 ``self.steps`` 逐条打印出来，不改任何状态。

本轮把这条「回看」能力改写成**院内单例回放**：院感科在候选列表里点开任意一条
历史候选，要能看清它**当时**怎么判的、依据哪一条款、读了哪几张表；口径升版后
还要能**按原口径版本重投**一次，把同一病例在新旧两版口径下的结论并排比。

======================  ==============================  ==========================
关注点                  源产品                          本轮回放
======================  ==============================  ==========================
步骤载体                ``AgentMemory.steps`` 普通列表  :class:`StepLedger`
                        （可覆盖、可 ``reset()``）       （**只增不改**，落盘 JSONL）
回看入口                ``get_full_steps()``            :meth:`ChainReplayer.replay`
                                                        （该口径版本下的有效结论
                                                        序列，按执行序）
全量留痕                ``self.steps`` 全量遍历         :meth:`ChainReplayer.history`
                                                        （跨版本、跨修订，按写入序）
回放的副作用            无（只打印）                    **无**（不写台账、不改候选
                                                        状态、不触发上报）
重跑一遍                靠模型重跑（不确定性）          :meth:`ChainReplayer.rerun`
                                                        （按指定口径版本重跑，
                                                        产出**新一批**步骤账）
======================  ==============================  ==========================

**回放只读是硬纪律**：回放是「查看历史」，不是「重新上报」。所以
:meth:`ChainReplayer.replay` 只读步骤账的**快照副本**，不写台账、不碰候选表、
不发任何出站请求——否则「院感科点开看看」就会变成「又上报了一遍」。

**重投只增不改**：:meth:`ChainReplayer.rerun` 按指定口径版本把该病例重判一遍，
新结论**追加**进步骤账（同键 ``revision`` 递增），**旧口径版本的旧结论原样留着**
——院感科要的正是「上周那个结论是按哪版口径判出来的」这个答案。

**为什么重投不落候选、不登记上报意向**：重投是「口径变了，重算一遍看看差在哪」，
属排障与核对动作；候选状态与上报意向由确认门那一侧推进（任务 id 14 / 35）。
重投若顺手落了候选，就会凭空多出一条没经人工确认的候选。

字段清单、查询口径与对照表见 ``docs/CHAIN.md`` §12。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

from ..checkers.registry import REGISTRY, CheckerRegistry
from ..checkers.summary import DEFAULT_SUMMARY_POLICY, SummaryPolicy
from ..checkers.verdict import RULE_VERSION
from .runner import DEFAULT_CHAIN_POLICY, ChainPolicy, run_chain
from .steps import (
    StepEntry,
    StepLedger,
    StepLedgerError,
    assert_desensitized_case_key,
    now_stamp,
    record_chain_result,
)

__all__ = [
    "REPLAY_ERROR_CODES",
    "ChainReplayer",
    "ReplayError",
    "ReplayStep",
    "ReplayTrace",
    "replay_case",
    "rerun_case",
]


# ---------------------------------------------------------------------------
# 稳定错误码（界面与 doctor 自检按错误码归类，不解析文案）
# ---------------------------------------------------------------------------

REPLAY_ERROR_CODES: dict[str, str] = {
    "REPLAY_CASE_KEY_INVALID": "病例主键不是脱敏形态（HMAC 派生 + 住院次数），无法回放",
    "REPLAY_CASE_NOT_FOUND": "步骤账里没有这条病例的任何留痕",
    "REPLAY_RULE_VERSION_NOT_FOUND": "步骤账里没有这条病例在该口径版本下的留痕",
    "REPLAY_RECORD_MISSING": "重投缺少病例事实，无法重跑判定链",
    "REPLAY_RULE_VERSION_MISSING": "重投缺少口径版本，无法定位是哪一版口径判的",
    "REPLAY_RERUN_FAILED": "重投判定链失败",
}


class ReplayError(RuntimeError):
    """回放 / 重投级错误（带稳定错误码 ``code``）。"""

    def __init__(self, message: str, code: str) -> None:
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------
# 回放出来的一步（只读快照）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ReplayStep:
    """回放序列里的一步。

    是 :class:`~infection_scan.chain.steps.StepEntry` 的**只读投影**：字段一一
    对应（结论 / 依据条款号 / 来源清单 / 耗时 / 异常摘要 / 口径版本 / 修订号），
    但不带可变状态——回放产物不参与任何写入。
    """

    step_number: int
    element: str
    verdict: str
    basis_ref: str
    source_views: tuple[str, ...]
    duration_ms: float
    error: str
    rule_version: str
    status: str
    revision: int
    created_at: str
    seq: int

    @classmethod
    def from_entry(cls, entry: StepEntry) -> "ReplayStep":
        """从步骤账的一行投影出回放的一步。"""

        return cls(
            step_number=int(entry.step_number),
            element=str(entry.element),
            verdict=str(entry.verdict),
            basis_ref=str(entry.basis_ref),
            source_views=tuple(entry.source_views),
            duration_ms=float(entry.duration_ms),
            error=str(entry.error),
            rule_version=str(entry.rule_version),
            status=str(entry.status),
            revision=int(entry.revision),
            created_at=str(entry.created_at),
            seq=int(entry.seq),
        )

    def as_line(self) -> str:
        """人读的一行（每步的结论、依据、来源、耗时、口径版本、修订号）。"""

        head = (
            f"[{self.created_at}] 第 {self.step_number} 步 {self.element} → {self.verdict}"
            f"（依据 {self.basis_ref}；来源 {';'.join(self.source_views)}；"
            f"{self.duration_ms:.1f}ms；口径 {self.rule_version}；第 {self.revision} 次）"
        )
        if self.error:
            head = f"{head}｜异常：{self.error}"
        return head

    def to_json(self) -> dict[str, Any]:
        """落 JSON 用（``source_views`` 保持数组形态）。"""

        return {
            "step_number": self.step_number,
            "element": self.element,
            "verdict": self.verdict,
            "basis_ref": self.basis_ref,
            "source_views": list(self.source_views),
            "duration_ms": self.duration_ms,
            "error": self.error,
            "rule_version": self.rule_version,
            "status": self.status,
            "revision": self.revision,
            "created_at": self.created_at,
            "seq": self.seq,
        }


# ---------------------------------------------------------------------------
# 一次回放的完整结果
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ReplayTrace:
    """一次回放（或重投）的结果。

    * ``steps`` —— 回放出来的步骤序列（**按执行序**）；
    * ``replayed_at`` —— **回放时刻**（不是判定时刻）——两者不能混：审计要看
      「什么时候判的」，回放只是「什么时候看的」；
    * ``readonly`` —— 本次是否只读（回放为 ``True``，重投为 ``False``）；
    * ``written`` —— 本次是否写了步骤账（重投为 ``True``）。
    """

    case_key: str
    rule_version: str
    steps: tuple[ReplayStep, ...]
    replayed_at: str = ""
    readonly: bool = True
    written: bool = False

    @property
    def elements(self) -> tuple[str, ...]:
        """要素序列（执行序）。"""

        return tuple(step.element for step in self.steps)

    @property
    def verdicts(self) -> tuple[str, ...]:
        """结论序列（与要素序列一一对应）。"""

        return tuple(step.verdict for step in self.steps)

    @property
    def basis_refs(self) -> tuple[str, ...]:
        """依据条款号序列（与要素序列一一对应）。"""

        return tuple(step.basis_ref for step in self.steps)

    @property
    def source_views(self) -> tuple[str, ...]:
        """全部来源视图（去重、保序）。"""

        seen: list[str] = []
        for step in self.steps:
            for view in step.source_views:
                if view not in seen:
                    seen.append(view)
        return tuple(seen)

    @property
    def total_duration_ms(self) -> float:
        """该序列的耗时合计（毫秒）。"""

        return round(sum(step.duration_ms for step in self.steps), 3)

    def lines(self) -> tuple[str, ...]:
        """人读的逐行回放。"""

        return tuple(step.as_line() for step in self.steps)

    def comparable(self) -> tuple[Any, ...]:
        """两次回放「是否一致」的比对键。

        **刻意不含耗时**：耗时是墙钟测量值，两次跑不可能逐位相同；一致性看的是
        **结论序列 + 依据条款号 + 来源清单 + 要素序**——这四项必须逐条相等。
        """

        return (
            self.elements,
            self.verdicts,
            self.basis_refs,
            self.source_views,
        )

    def to_json(self) -> dict[str, Any]:
        """落 JSON 用。"""

        return {
            "case_key": self.case_key,
            "rule_version": self.rule_version,
            "replayed_at": self.replayed_at,
            "readonly": self.readonly,
            "written": self.written,
            "total_duration_ms": self.total_duration_ms,
            "source_views": list(self.source_views),
            "steps": [step.to_json() for step in self.steps],
        }


# ---------------------------------------------------------------------------
# 回放器
# ---------------------------------------------------------------------------


class ChainReplayer:
    """回放 / 重投器。

    :param ledger: 步骤账（**只读**用于回放；重投时**只增不改**地追加）。
    :param registry: 要素检查器注册表（重投时用）。
    :param policy: 判定链策略（重投时用）。
    :param summary_policy: 候选级归并口径（重投时用）。
    :param rule_version: 默认口径版本（重投时未指定则用它）。
    """

    def __init__(
        self,
        ledger: StepLedger,
        *,
        registry: CheckerRegistry = REGISTRY,
        policy: ChainPolicy = DEFAULT_CHAIN_POLICY,
        summary_policy: SummaryPolicy = DEFAULT_SUMMARY_POLICY,
        rule_version: str = RULE_VERSION,
    ) -> None:
        self.ledger = ledger
        self.registry = registry
        self.policy = policy
        self.summary_policy = summary_policy
        self.rule_version = rule_version

    # -- 只读回放 -----------------------------------------------------------

    def replay(self, case_key: str, *, rule_version: str | None = None) -> ReplayTrace:
        """回放一条病例的判定链（**只读**：不写台账、不改候选、不触发上报）。

        * ``rule_version`` 给了 → 只回放该口径版本下的步骤（「按 v2 重跑一次，
          当时判成什么」）；
        * 不给 → 取该病例**最新**一次落账的口径版本。

        对应源产品 ``AgentMemory.replay()``（``memory.py:248``）——回放的是
        **当时怎么走的**，不是重新判一遍。
        """

        key = self._validate_case_key(case_key)

        # 只读快照：回放只看副本，结构上就不可能写回账里。
        snapshot = tuple(self.ledger.entries)

        entries = [entry for entry in snapshot if entry.case_key == key]
        if not entries:
            raise ReplayError(
                f"步骤账里没有病例 {key} 的任何留痕；先跑判定链让步骤账落盘",
                "REPLAY_CASE_NOT_FOUND",
            )

        versions: list[str] = []
        for entry in entries:
            if entry.rule_version not in versions:
                versions.append(entry.rule_version)

        version = str(rule_version).strip() if rule_version else versions[-1]
        if version:
            selected = [entry for entry in entries if entry.rule_version == version]
        else:  # pragma: no cover - 账里每行都必带口径版本，走不到
            selected = list(entries)
        if not selected:
            raise ReplayError(
                f"病例 {key} 在口径版本 {version} 下没有留痕；"
                f"已有版本：{versions}",
                "REPLAY_RULE_VERSION_NOT_FOUND",
            )

        return ReplayTrace(
            case_key=key,
            rule_version=version,
            steps=self._effective_steps(selected),
            replayed_at=now_stamp(),
            readonly=True,
            written=False,
        )

    def history(self, case_key: str) -> tuple[ReplayStep, ...]:
        """这条病例的**全量留痕**（跨口径版本、跨修订，按写入顺序）。

        对应源产品 ``AgentMemory.get_full_steps()``（``memory.py:242``）——
        取回全部步骤，不做取舍。
        """

        key = self._validate_case_key(case_key)
        return tuple(
            ReplayStep.from_entry(entry)
            for entry in tuple(self.ledger.entries)
            if entry.case_key == key
        )

    # -- 重投 ---------------------------------------------------------------

    def rerun(self, record: Any, *, rule_version: str | None = None) -> ReplayTrace:
        """按指定口径版本把该病例**重判一遍**（写步骤账：只增不改）。

        * 新结论**追加**进步骤账（同键 ``revision`` 递增），旧口径版本的旧结论
          **原样留着**（可并排比）；
        * **不落候选、不登记上报意向、不外发**——重投是排障与核对动作，
          候选状态由确认门那一侧推进。

        **跨口径版本重投会逐要素降级**：检查器绑定在当前编译口径版本上
        （``checkers/verdict.py`` 的 ``RULE_VERSION``）。指定的版本与它不一致时，
        判定链按 ``CHAIN_RULE_VERSION_MISMATCH`` **把该要素降级为
        ``undetermined`` 并写明「口径版本不一致」**——不静默拿旧口径的结论冒充
        新口径的结论。要看「新口径下这条会变成什么」，走口径变更影响分析
        （``checkers/impact.py``），那条路会去比**规则差集**，不是拿旧结论顶替。

        ``record`` 是归一后的 :class:`~infection_scan.normalize.CaseRecord`
        （重判需要病例事实；回放不需要）。
        """

        if record is None:
            raise ReplayError("重投缺少病例事实，无法重跑判定链", "REPLAY_RECORD_MISSING")

        version = str(rule_version or self.rule_version or "").strip()
        if not version:
            raise ReplayError(
                "重投缺少口径版本，无法定位是哪一版口径判的", "REPLAY_RULE_VERSION_MISSING"
            )

        case_key = str(getattr(record, "case_key", "") or "")
        self._validate_case_key(case_key)

        try:
            result = run_chain(
                record,
                policy=self.policy,
                registry=self.registry,
                rule_version=version,
                summary_policy=self.summary_policy,
            )
        except Exception as exc:  # noqa: BLE001 - 统一转成稳定错误码
            raise ReplayError(
                f"重投判定链失败（{type(exc).__name__}）：{exc}", "REPLAY_RERUN_FAILED"
            ) from exc

        record_chain_result(self.ledger, result)

        return ReplayTrace(
            case_key=case_key,
            rule_version=version,
            steps=self._effective_steps(
                [entry for entry in self.ledger.entries if entry.case_key == case_key]
            ),
            replayed_at=now_stamp(),
            readonly=False,
            written=True,
        )

    # -- 内部 ---------------------------------------------------------------

    @staticmethod
    def _validate_case_key(case_key: str) -> str:
        """校验病例主键是脱敏形态（复用步骤账的同一份校验，不另写一套）。"""

        key = str(case_key or "").strip()
        try:
            assert_desensitized_case_key(key)
        except StepLedgerError as exc:
            raise ReplayError(str(exc), "REPLAY_CASE_KEY_INVALID") from exc
        return key

    @staticmethod
    def _effective_steps(entries: Sequence[StepEntry]) -> tuple[ReplayStep, ...]:
        """取「有效结论序列」。

        同一 ``(case_key, element, rule_version)`` 可能有多次写入（重跑 →
        ``revision`` 递增）。回放要回答的是「**这一版口径下当前有效的结论**」，
        因此每个要素取**最后一次写入**的那一行；全量留痕另有 :meth:`history`。

        排序：先按 ``step_number``（执行序），同序号再按 ``seq``（写入序）。
        """

        latest: dict[str, StepEntry] = {}
        for entry in entries:
            current = latest.get(entry.element)
            if current is None or entry.seq >= current.seq:
                latest[entry.element] = entry
        ordered = sorted(
            latest.values(),
            key=lambda entry: (entry.step_number, entry.seq, entry.element),
        )
        return tuple(ReplayStep.from_entry(entry) for entry in ordered)


# ---------------------------------------------------------------------------
# 便捷函数
# ---------------------------------------------------------------------------


def replay_case(
    case_key: str,
    *,
    ledger: StepLedger,
    rule_version: str | None = None,
) -> ReplayTrace:
    """回放一条病例（便捷入口；内部自建回放器）。"""

    return ChainReplayer(ledger).replay(case_key, rule_version=rule_version)


def rerun_case(
    record: Any,
    *,
    ledger: StepLedger,
    rule_version: str | None = None,
    registry: CheckerRegistry = REGISTRY,
    policy: ChainPolicy = DEFAULT_CHAIN_POLICY,
    summary_policy: SummaryPolicy = DEFAULT_SUMMARY_POLICY,
) -> ReplayTrace:
    """按口径版本重投一条病例（便捷入口；内部自建回放器）。"""

    return ChainReplayer(
        ledger,
        registry=registry,
        policy=policy,
        summary_policy=summary_policy,
    ).rerun(record, rule_version=rule_version)
