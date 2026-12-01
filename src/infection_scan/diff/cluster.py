"""科室 × 病原体滑动窗聚集信号（只做计数与信号 · **不下暴发结论 · 不外发**）。

**这一层回答的问题是「同一科室同一病原体是不是扎堆了」**：判定链判的是「这条
病例的监测最小数据量齐不齐」，差异比对判的是「这一批里哪些还没报」，复算层
判的是「院感科自己报得怎么样」；而聚集信号判的是**分布** —— 呼吸内科一周里
冒出 4 例铜绿假单胞菌，这是院感科**该知道**的事。

**边界（本模块最重要的一条）**：本模块只产出**聚集信号**，**不下感染暴发结论**。

依据在标准本身：WS/T 312—2023 §2「规范性引用文件」把**医院感染暴发控制**
指向 **WS/T 524《医院感染暴发控制指南》** —— 「什么情况算暴发、暴发怎么处置」
是**另一份标准**的事，而 WS/T 524 的正文**不在**本项目资产层（与 WS 670 同
性质：外部规范引用，**不得臆造其条款号**）。所以本轮的口径条目 R28 标
「**经验推断 · 待院感科确认**」：窗口多长、阈值几例、等于阈值算不算，三项
都是**院内细则**，标准没规定，院方填了之后改规则表里的三个数并升一次口径版本
即可，**统计代码不动**。

**信号不外发**：聚集信号**只进界面与周报**，本模块**没有任何出站调用** ——
暴发处置走院内流程（上报院感科主任 → 按院内暴发处置流程走），不由本产品把
信号推给任何外部系统。``tests/test_cluster_no_outbound.py`` 用出站调用计数
把这条纪律钉死。

**只统计已确认记录**：候选草稿（``draft``）、退回补录（``returned``）、医师
驳回（``rejected``）、撤回（``withdrawn``）**一律不进聚集计数** —— 未经医师
确认的候选**不是感染事实**，拿它当病例数，聚集信号就成了「疑似病例扎堆」，
那是替院感科下结论。

**三条去重纪律**（避免同一例被数成好几例）：

1. **同一病例多标本去重** —— 一次住院查了痰液 + 血培养是**一例**，不是两例；
   同一 (科室, 病原体) 组内按 ``case_key`` 归并，保留最早日期与最大例次数；
2. **跨窗样本只计一次** —— 滑动窗会在同一个病例上滑过多次，合并成一段聚集
   期时该病例**只计一次**（``case_keys`` 去重）；
3. **例次数按病例累计** —— 一次住院里两次感染是两例次，按 ``episode_count``
   计入窗口，不按标本行计。

**与源产品的对应关系**：源产品（``agents.py``）在最终答案落地前跑一组
``final_answer_checks``，**不通过就抛错** —— 不合格的结论绝不静默通过。本轮把
这条纪律落到聚集信号上：跨口径版本混算 → **拒绝**（不出信号）；阈值包含关系
（≥ / >）→ **写进口径规则表**，不靠代码里的 ``if`` 猜；窗口与阈值 → 写进
规则表并**版本化**，口径升版后旧信号不会与新信号混着看。

**有意改写一处**：源产品是「不合格就抛错、整批崩掉」，本轮对**单条观测**的
问题（缺主键、缺日期）走「拒绝并说明」，对**整批口径不一致**才中止检测 ——
院感科宁可看到「这批数据不能算聚集」这句话，也不要一个算错的聚集信号。
"""

from __future__ import annotations

import datetime as dt
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from ..checkers.rule_spec import (
    CLUSTER_DEFAULT_THRESHOLD,
    CLUSTER_DEFAULT_WINDOW_DAYS,
    RULE_R28_CLUSTER_SIGNAL,
)
from ..checkers.verdict import RULE_VERSION
from .metrics import CONFIRMED_STATUSES, LIFECYCLE_STATUSES

__all__ = [
    "CLUSTER_DEFAULT_THRESHOLD",
    "CLUSTER_DEFAULT_WINDOW_DAYS",
    "CLUSTER_ERROR_CODES",
    "CLUSTER_OBSERVATION_DATE_FIELDS",
    "CLUSTER_OUTBOUND_POLICY",
    "CLUSTER_SIGNAL_LABEL",
    "ClusterError",
    "ClusterObservation",
    "ClusterPolicy",
    "ClusterResult",
    "ClusterSignal",
    "detect_clusters",
    "load_observations",
    "observation_from_row",
    "observations_from_rows",
    "render_cluster_markdown",
]


# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

#: 聚集信号上的固定标注 —— **不是**暴发结论。
CLUSTER_SIGNAL_LABEL = "聚集信号，非暴发结论"

#: 不外发声明（界面 / 周报上都写这一句）。
CLUSTER_OUTBOUND_POLICY = (
    "不外发：信号只进界面与周报，暴发判定与处置按院内暴发处置流程走"
)

#: 观测日期可用的行内字段名（按优先级）。缺任一 → 明确报错，不拿监测月份凑。
CLUSTER_OBSERVATION_DATE_FIELDS: tuple[str, ...] = (
    "observed_on",
    "culture_send_date",
    "infection_date",
    "report_date",
)

#: 监测月份格式（``YYYY-MM``）
_PERIOD_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")

#: 稳定错误码 → 一句话说明
CLUSTER_ERROR_CODES: dict[str, str] = {
    "CLUSTER_MIXED_RULE_VERSION": "一次聚集检测只用一个口径版本；跨版本混算已拒绝，不出信号",
    "CLUSTER_RULE_VERSION_MISSING": "口径版本为空，不能做聚集检测",
    "CLUSTER_PERIOD_INVALID": "监测月份格式非法（应为 YYYY-MM）",
    "CLUSTER_OBSERVATION_INVALID": "观测缺科室 / 病原体 / 状态越界 / 例次数非法",
    "CLUSTER_OBSERVATION_DATE_MISSING": "观测缺观测日期（聚集检测需要时间轴，不拿监测月份凑）",
    "CLUSTER_STATUS_UNKNOWN": "观测状态取值不在生命周期词表内",
    "CLUSTER_POLICY_INVALID": "聚集口径非法（窗口天数或阈值非正）",
    "CLUSTER_LEDGER_INVALID": "台账文件不可读（行号已点名）",
}


class ClusterError(ValueError):
    """聚集检测错误（带稳定错误码 ``code``）。"""

    def __init__(self, message: str, code: str = "CLUSTER_OBSERVATION_INVALID") -> None:
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------
# 口径
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ClusterPolicy:
    """聚集检测的口径（窗口 / 阈值 / 阈值包含关系）。

    三项参数**来自口径规则表**（``RULE_R28_CLUSTER_SIGNAL``），不是写死在代码
    里的常量 —— 院方要改窗口或阈值，改规则表并升一次口径版本即可。

    * ``window_days`` —— 滑动窗长度（天）；
    * ``threshold`` —— 窗口内例次数阈值；
    * ``threshold_inclusive`` —— ``True`` = **≥** 阈值即触发；``False`` = **>**
      阈值才触发。「恰好等于阈值算不算」写死在这里，不含糊。
    """

    window_days: int = CLUSTER_DEFAULT_WINDOW_DAYS
    threshold: int = CLUSTER_DEFAULT_THRESHOLD
    threshold_inclusive: bool = True
    basis_ref: str = RULE_R28_CLUSTER_SIGNAL.basis_ref
    rule_id: str = RULE_R28_CLUSTER_SIGNAL.rule_id
    rule_version: str = RULE_R28_CLUSTER_SIGNAL.rule_version
    #: 口径是否已由院方确认（``False`` = 经验推断 · 待院感科确认）
    confirmed: bool = RULE_R28_CLUSTER_SIGNAL.confirmed

    @classmethod
    def from_rule(cls, rule: Any = RULE_R28_CLUSTER_SIGNAL) -> "ClusterPolicy":
        """由口径规则条目构造检测口径。"""

        return cls(
            window_days=int(getattr(rule, "window_days", 0) or 0),
            threshold=int(getattr(rule, "threshold", 0) or 0),
            threshold_inclusive=bool(getattr(rule, "threshold_inclusive", True)),
            basis_ref=str(getattr(rule, "basis_ref", "")),
            rule_id=str(getattr(rule, "rule_id", "")),
            rule_version=str(getattr(rule, "rule_version", RULE_VERSION)),
            confirmed=bool(getattr(rule, "confirmed", False)),
        )

    def validate(self) -> None:
        """口径自检：窗口与阈值都必须是正整数。"""

        if int(self.window_days) < 1:
            raise ClusterError(
                f"聚集口径非法：滑动窗长度 {self.window_days!r}（至少 1 天）",
                "CLUSTER_POLICY_INVALID",
            )
        if int(self.threshold) < 1:
            raise ClusterError(
                f"聚集口径非法：阈值 {self.threshold!r}（至少 1 例）",
                "CLUSTER_POLICY_INVALID",
            )

    def meets(self, count: int) -> bool:
        """窗口内例次数是否达到阈值（按声明的包含关系判定）。"""

        value = int(count)
        if self.threshold_inclusive:
            return value >= int(self.threshold)
        return value > int(self.threshold)

    @property
    def threshold_text(self) -> str:
        """人读的阈值表述（含包含关系）：``≥ 3 例`` / ``> 3 例``。"""

        symbol = "≥" if self.threshold_inclusive else ">"
        return f"{symbol} {self.threshold} 例"

    def as_row(self) -> dict[str, Any]:
        """机读口径（落盘 / 界面展示共用）。"""

        return {
            "rule_id": self.rule_id,
            "basis_ref": self.basis_ref,
            "rule_version": self.rule_version,
            "window_days": self.window_days,
            "threshold": self.threshold,
            "threshold_inclusive": self.threshold_inclusive,
            "threshold_text": self.threshold_text,
            "confirmed": self.confirmed,
        }


# ---------------------------------------------------------------------------
# 输入
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ClusterObservation:
    """一条进入聚集检测的观测（一个病例在一个病原体上的一次出现）。

    * ``case_key`` —— 病例主键（HMAC 派生，不含姓名 / 床号 / 身份证）；
    * ``period`` —— 监测月份（``YYYY-MM``）；
    * ``rule_version`` —— 这条结论是按哪版口径判的；
    * ``status`` —— 生命周期状态（**只有已确认才进聚集计数**）；
    * ``dept_code`` / ``dept_name`` —— 科室（聚集分组键之一）；
    * ``pathogen_name`` —— 病原体名称（聚集分组键之一；同名不同属**不合并**）；
    * ``observed_on`` —— **观测日期**（聚集检测的时间轴）；
    * ``specimen_no`` —— 标本号（同一病例多标本时用于留痕）；
    * ``episode_count`` —— 例次数（一次住院里多次感染 = 多例次，默认 1）。
    """

    case_key: str
    period: str
    rule_version: str
    status: str
    dept_code: str
    dept_name: str = ""
    pathogen_name: str = ""
    observed_on: dt.date = dt.date.min
    specimen_no: str = ""
    episode_count: int = 1

    def validate(self) -> None:
        """观测自检：分组键、状态、例次数都要站得住。"""

        if not str(self.case_key or "").strip():
            raise ClusterError(
                "观测缺病例主键（case_key 为空）", "CLUSTER_OBSERVATION_INVALID"
            )
        if not str(self.dept_code or "").strip():
            raise ClusterError(
                f"观测 {self.case_key} 缺科室编码（没有科室就归不了聚集组）",
                "CLUSTER_OBSERVATION_INVALID",
            )
        if not str(self.pathogen_name or "").strip():
            raise ClusterError(
                f"观测 {self.case_key} 缺病原体名称（没有病原体就归不了聚集组）",
                "CLUSTER_OBSERVATION_INVALID",
            )
        if self.status not in LIFECYCLE_STATUSES:
            raise ClusterError(
                f"观测 {self.case_key} 状态取值非法：{self.status!r} 不在 {LIFECYCLE_STATUSES} 内",
                "CLUSTER_STATUS_UNKNOWN",
            )
        if int(self.episode_count or 0) < 1:
            raise ClusterError(
                f"观测 {self.case_key} 例次数非法：{self.episode_count!r}（至少 1）",
                "CLUSTER_OBSERVATION_INVALID",
            )
        if not isinstance(self.observed_on, dt.date):
            raise ClusterError(
                f"观测 {self.case_key} 的观测日期不是日期对象", "CLUSTER_OBSERVATION_INVALID"
            )


@dataclass(frozen=True)
class _CaseEntry:
    """组内按病例归并后的一条（同病例多标本 / 跨窗只计一次）。"""

    case_key: str
    observed_on: dt.date
    episode_count: int
    specimen_nos: tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# 输出
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ClusterSignal:
    """一条聚集信号（**不是**暴发结论）。

    * ``dept_code`` / ``dept_name`` —— 科室；
    * ``pathogen_name`` —— 病原体；
    * ``window_count`` —— **触发时的窗口内例次数**；
    * ``episode_count`` —— **命中区间内累计例次数**；
    * ``case_count`` —— 命中区间内涉及的病例数（去重）；
    * ``threshold`` / ``threshold_inclusive`` —— 阈值与包含关系；
    * ``start_date`` / ``end_date`` —— **命中区间**（参与例次的实际日期跨度）；
    * ``case_keys`` —— 参与的病例主键（脱敏 HMAC 派生串，可点回）。
    """

    dept_code: str
    dept_name: str
    pathogen_name: str
    period: str
    window_count: int
    episode_count: int
    case_count: int
    threshold: int
    threshold_inclusive: bool
    window_days: int
    start_date: dt.date
    end_date: dt.date
    case_keys: tuple[str, ...] = ()
    specimen_nos: tuple[str, ...] = ()
    basis_ref: str = RULE_R28_CLUSTER_SIGNAL.basis_ref
    rule_id: str = RULE_R28_CLUSTER_SIGNAL.rule_id
    rule_version: str = RULE_VERSION
    label: str = CLUSTER_SIGNAL_LABEL
    outbound_policy: str = CLUSTER_OUTBOUND_POLICY

    @property
    def threshold_text(self) -> str:
        symbol = "≥" if self.threshold_inclusive else ">"
        return f"{symbol} {self.threshold} 例"

    @property
    def span_days(self) -> int:
        """命中区间跨度（天，含首尾）。"""

        return (self.end_date - self.start_date).days + 1

    def display(self) -> str:
        """人读一行（终端 / 周报直接用）。"""

        dept = self.dept_name or self.dept_code
        return (
            f"{dept} · {self.pathogen_name}："
            f"{self.start_date} ~ {self.end_date} 窗口内 {self.window_count} 例次"
            f"（阈值 {self.threshold_text}，命中区间累计 {self.episode_count} 例次 / "
            f"{self.case_count} 例）—— {self.label}"
        )

    def as_row(self) -> dict[str, str]:
        """展开成可落盘的标量行（CSV / JSON 通用）。"""

        return {
            "dept_code": self.dept_code,
            "dept_name": self.dept_name,
            "pathogen_name": self.pathogen_name,
            "period": self.period,
            "start_date": self.start_date.isoformat(),
            "end_date": self.end_date.isoformat(),
            "span_days": str(self.span_days),
            "window_days": str(self.window_days),
            "window_count": str(self.window_count),
            "episode_count": str(self.episode_count),
            "case_count": str(self.case_count),
            "threshold": str(self.threshold),
            "threshold_inclusive": "是" if self.threshold_inclusive else "否",
            "threshold_text": self.threshold_text,
            "case_keys": ";".join(self.case_keys),
            "specimen_nos": ";".join(self.specimen_nos),
            "basis_ref": self.basis_ref,
            "rule_id": self.rule_id,
            "rule_version": self.rule_version,
            "label": self.label,
            "outbound_policy": self.outbound_policy,
        }


@dataclass(frozen=True)
class ClusterResult:
    """一次聚集检测的结果。"""

    period: str
    rule_version: str
    policy: ClusterPolicy
    signals: tuple[ClusterSignal, ...] = ()
    #: 本期观测到的病例数（含未确认候选 —— 未确认不进聚集计数，但要能看见）
    observed_case_count: int = 0
    #: 参与计数的已确认病例数
    confirmed_case_count: int = 0
    #: 被排除的状态计数（未确认候选不进聚集）
    excluded_status_counts: Mapping[str, int] = field(default_factory=dict)
    #: 其他监测月份的观测数（本期检测不看）
    excluded_other_period: int = 0
    duration_ms: float = 0.0

    @property
    def signal_count(self) -> int:
        """聚集信号条数。"""

        return len(self.signals)

    @property
    def involved_case_count(self) -> int:
        """涉及病例数（**跨信号去重** —— 同一例出现在多段聚集期里只计一次）。"""

        keys: set[str] = set()
        for signal in self.signals:
            keys.update(signal.case_keys)
        return len(keys)

    @property
    def involved_episode_count(self) -> int:
        """涉及例次数（跨信号去重后按病例累加）。"""

        episodes: dict[str, int] = {}
        for signal in self.signals:
            for key in signal.case_keys:
                episodes[key] = max(episodes.get(key, 0), signal.episode_count)
        return sum(episodes.values())

    def as_rows(self) -> list[dict[str, str]]:
        """信号落成标量行（CSV / JSON 通用）。"""

        return [signal.as_row() for signal in self.signals]

    def as_json(self) -> dict[str, Any]:
        """机读结果。"""

        return {
            "period": self.period,
            "rule_version": self.rule_version,
            "policy": self.policy.as_row(),
            "signal_count": self.signal_count,
            "involved_case_count": self.involved_case_count,
            "involved_episode_count": self.involved_episode_count,
            "observed_case_count": self.observed_case_count,
            "confirmed_case_count": self.confirmed_case_count,
            "excluded_status_counts": dict(self.excluded_status_counts),
            "excluded_other_period": self.excluded_other_period,
            "label": CLUSTER_SIGNAL_LABEL,
            "outbound_policy": CLUSTER_OUTBOUND_POLICY,
            "signals": self.as_rows(),
            "duration_ms": round(self.duration_ms, 3),
        }


# ---------------------------------------------------------------------------
# 检测
# ---------------------------------------------------------------------------


def _validate_period(period: str) -> str:
    text = str(period or "").strip()
    if not _PERIOD_RE.match(text):
        raise ClusterError(
            f"监测月份格式非法：{period!r}（应为 YYYY-MM）", "CLUSTER_PERIOD_INVALID"
        )
    return text


def _dedupe_by_case(
    observations: Sequence[ClusterObservation],
) -> list[_CaseEntry]:
    """组内按病例归并：**同一病例多标本只计一次**。

    保留最早观测日期（第一次查出来的日子）与最大例次数；标本号并集留痕。
    """

    merged: dict[str, _CaseEntry] = {}
    for obs in observations:
        current = merged.get(obs.case_key)
        if current is None:
            merged[obs.case_key] = _CaseEntry(
                case_key=obs.case_key,
                observed_on=obs.observed_on,
                episode_count=int(obs.episode_count),
                specimen_nos=(obs.specimen_no,) if obs.specimen_no else (),
            )
            continue
        specimen_nos = current.specimen_nos
        if obs.specimen_no and obs.specimen_no not in specimen_nos:
            specimen_nos = specimen_nos + (obs.specimen_no,)
        merged[obs.case_key] = _CaseEntry(
            case_key=obs.case_key,
            observed_on=min(current.observed_on, obs.observed_on),
            episode_count=max(current.episode_count, int(obs.episode_count)),
            specimen_nos=specimen_nos,
        )
    return sorted(merged.values(), key=lambda entry: (entry.observed_on, entry.case_key))


@dataclass(frozen=True)
class _Trigger:
    """一次触发（某个锚点日期上的窗口）。"""

    window_start: dt.date
    window_end: dt.date
    count: int
    entries: tuple[_CaseEntry, ...]


def _detect_group(
    entries: Sequence[_CaseEntry],
    *,
    policy: ClusterPolicy,
    period: str,
    rule_version: str,
    dept_code: str,
    dept_name: str,
    pathogen_name: str,
) -> list[ClusterSignal]:
    """在一个 (科室, 病原体) 组内做滑动窗计数并出信号。"""

    if not entries:
        return []

    anchors = sorted({entry.observed_on for entry in entries})
    triggers: list[_Trigger] = []
    for anchor in anchors:
        window_start = anchor - dt.timedelta(days=policy.window_days - 1)
        in_window = tuple(
            entry for entry in entries if window_start <= entry.observed_on <= anchor
        )
        count = sum(entry.episode_count for entry in in_window)
        if not policy.meets(count):
            continue
        triggers.append(
            _Trigger(
                window_start=window_start,
                window_end=anchor,
                count=count,
                entries=in_window,
            )
        )

    if not triggers:
        return []

    signals: list[ClusterSignal] = []
    for window_start, window_end, group in _merge_triggers(triggers):
        # **跨窗样本只计一次**：合并后的参与病例按 case_key 去重（每个病例只留一条）。
        unique: dict[str, _CaseEntry] = {}
        for entry in group:
            unique.setdefault(entry.case_key, entry)
        participants = sorted(unique.values(), key=lambda item: (item.observed_on, item.case_key))
        if not participants:
            continue
        specimen_nos: list[str] = []
        for entry in participants:
            for number in entry.specimen_nos:
                if number not in specimen_nos:
                    specimen_nos.append(number)
        episode_count = sum(entry.episode_count for entry in participants)
        start_date = min(entry.observed_on for entry in participants)
        end_date = max(entry.observed_on for entry in participants)
        signals.append(
            ClusterSignal(
                dept_code=dept_code,
                dept_name=dept_name,
                pathogen_name=pathogen_name,
                period=period,
                window_count=max(trigger.count for trigger in triggers),
                episode_count=episode_count,
                case_count=len(participants),
                threshold=policy.threshold,
                threshold_inclusive=policy.threshold_inclusive,
                window_days=policy.window_days,
                start_date=start_date,
                end_date=end_date,
                case_keys=tuple(entry.case_key for entry in participants),
                specimen_nos=tuple(specimen_nos),
                basis_ref=policy.basis_ref,
                rule_id=policy.rule_id,
                rule_version=rule_version,
            )
        )
    return signals


def _merge_triggers(
    triggers: Sequence[_Trigger],
) -> list[tuple[dt.date, dt.date, tuple[_CaseEntry, ...]]]:
    """把时间上重叠的触发合并成一段聚集期。

    合并后参与病例取各触发参与病例的**并集**（按 case_key 去重）—— 这正是
    「跨窗样本只计一次」的落点：同一个病例在多个窗口里滑过，合并后只算一次。
    """

    ordered = sorted(triggers, key=lambda trigger: (trigger.window_start, trigger.window_end))
    merged: list[tuple[dt.date, dt.date, tuple[_CaseEntry, ...]]] = []
    current_start: dt.date | None = None
    current_end: dt.date | None = None
    current_entries: list[_CaseEntry] = []

    for trigger in ordered:
        if current_start is None or current_end is None:
            current_start, current_end = trigger.window_start, trigger.window_end
            current_entries = list(trigger.entries)
            continue
        if trigger.window_start <= current_end:
            # 窗口与当前聚集期重叠 → 并入同一段（**不重复计数参与病例**）
            current_end = max(current_end, trigger.window_end)
            seen = {entry.case_key for entry in current_entries}
            current_entries.extend(
                entry for entry in trigger.entries if entry.case_key not in seen
            )
            continue
        merged.append((current_start, current_end, tuple(current_entries)))
        current_start, current_end = trigger.window_start, trigger.window_end
        current_entries = list(trigger.entries)

    if current_start is not None and current_end is not None:
        merged.append((current_start, current_end, tuple(current_entries)))
    return merged


def detect_clusters(
    observations: Iterable[ClusterObservation],
    *,
    period: str,
    rule_version: str = RULE_VERSION,
    policy: ClusterPolicy | None = None,
) -> ClusterResult:
    """按 (科室, 病原体) 做滑动窗聚集检测，产出**聚集信号**。

    * ``observations`` —— 监测观测（本期 + 别的月份都传进来也行，别月自动排除）；
    * ``period`` —— 本期监测月份（``YYYY-MM``）；
    * ``rule_version`` —— 本次检测所用的口径版本；**跨版本混算 → 拒绝**；
    * ``policy`` —— 聚集口径（默认取口径规则表里的 R28）。

    **只统计已确认记录**（``confirmed`` / ``reported``）；未确认候选不计入聚集，
    但会记在 ``excluded_status_counts`` 里，让院感科知道「这批里有多少条候选
    没进聚集计数」。
    """

    started = dt.datetime.now()
    period_text = _validate_period(period)
    version = str(rule_version or "").strip()
    if not version:
        raise ClusterError(
            "口径版本为空，不能做聚集检测", "CLUSTER_RULE_VERSION_MISSING"
        )
    active = policy if policy is not None else ClusterPolicy.from_rule()
    active.validate()

    confirmed: list[ClusterObservation] = []
    excluded_status: dict[str, int] = {}
    other_period = 0
    observed_cases: set[str] = set()
    confirmed_cases: set[str] = set()

    for obs in observations:
        obs.validate()
        if obs.rule_version != version:
            raise ClusterError(
                f"一次聚集检测只用一个口径版本：本次按 {version} 检测，"
                f"但观测里有按 {obs.rule_version!r} 判的记录"
                "（跨版本混算已拒绝，不出信号）",
                "CLUSTER_MIXED_RULE_VERSION",
            )
        if obs.period != period_text:
            other_period += 1
            continue
        observed_cases.add(obs.case_key)
        if obs.status not in CONFIRMED_STATUSES:
            excluded_status[obs.status] = excluded_status.get(obs.status, 0) + 1
            continue
        confirmed.append(obs)
        confirmed_cases.add(obs.case_key)

    groups: dict[tuple[str, str], list[ClusterObservation]] = {}
    for obs in confirmed:
        groups.setdefault((obs.dept_code, obs.pathogen_name), []).append(obs)

    signals: list[ClusterSignal] = []
    for (dept_code, pathogen_name), group in sorted(groups.items()):
        entries = _dedupe_by_case(group)
        dept_name = next((obs.dept_name for obs in group if obs.dept_name), "")
        signals.extend(
            _detect_group(
                entries,
                policy=active,
                period=period_text,
                rule_version=version,
                dept_name=dept_name,
                dept_code=dept_code,
                pathogen_name=pathogen_name,
            )
        )

    signals.sort(key=lambda item: (-item.episode_count, item.dept_code, item.pathogen_name))

    return ClusterResult(
        period=period_text,
        rule_version=version,
        policy=active,
        signals=tuple(signals),
        observed_case_count=len(observed_cases),
        confirmed_case_count=len(confirmed_cases),
        excluded_status_counts=dict(excluded_status),
        excluded_other_period=other_period,
        duration_ms=(dt.datetime.now() - started).total_seconds() * 1000.0,
    )


# ---------------------------------------------------------------------------
# 台账 → 观测
# ---------------------------------------------------------------------------


def _parse_date(value: Any, *, case_key: str) -> dt.date:
    """解析观测日期（ISO 日期文本或 ``date`` 对象）。"""

    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    text = str(value or "").strip()
    if not text:
        raise ClusterError(
            f"观测 {case_key} 缺观测日期"
            f"（可用字段：{' / '.join(CLUSTER_OBSERVATION_DATE_FIELDS)}）；"
            "聚集检测需要时间轴，不拿监测月份凑",
            "CLUSTER_OBSERVATION_DATE_MISSING",
        )
    try:
        return dt.date.fromisoformat(text[:10])
    except ValueError as exc:
        raise ClusterError(
            f"观测 {case_key} 的观测日期无法解析：{text!r}（应为 YYYY-MM-DD）",
            "CLUSTER_OBSERVATION_DATE_MISSING",
        ) from exc


def _pathogen_list(row: Mapping[str, Any]) -> tuple[str, ...]:
    """行里的病原体清单（认列表或分号分隔字符串两种形态）。"""

    raw = row.get("pathogen_names", ())
    if isinstance(raw, str):
        items = [item.strip() for item in raw.split(";") if item.strip()]
    elif isinstance(raw, (list, tuple)):
        items = [str(item).strip() for item in raw if str(item).strip()]
    else:
        items = []
    if not items:
        single = str(row.get("pathogen_name", "") or "").strip()
        if single:
            items = [single]
    return tuple(items)


def observation_from_row(row: Mapping[str, Any]) -> list[ClusterObservation]:
    """把一行台账记录拆成按病原体展开的观测。

    一行台账里如果有多个病原体 → 拆成多条观测（每条进各自的聚集组）。
    同一病例同一病原体的多个标本 → 拆出来的多条会在检测时按病例归并去重。
    """

    case_key = str(row.get("case_key", "") or "").strip()
    observed_raw: Any = ""
    for field_name in CLUSTER_OBSERVATION_DATE_FIELDS:
        if str(row.get(field_name, "") or "").strip():
            observed_raw = row[field_name]
            break
    observed_on = _parse_date(observed_raw, case_key=case_key)
    pathogens = _pathogen_list(row)
    if not pathogens:
        raise ClusterError(
            f"观测 {case_key} 缺病原体名称（没有病原体就归不了聚集组）",
            "CLUSTER_OBSERVATION_INVALID",
        )
    shared = {
        "case_key": case_key,
        "period": str(row.get("period", "") or ""),
        "rule_version": str(row.get("rule_version", "") or ""),
        "status": str(row.get("status", "") or ""),
        "dept_code": str(row.get("dept_code", "") or ""),
        "dept_name": str(row.get("dept_name", "") or ""),
        "observed_on": observed_on,
        "specimen_no": str(row.get("specimen_no", "") or ""),
        "episode_count": int(row.get("episode_count", 1) or 1),
    }
    return [
        ClusterObservation(pathogen_name=name, **shared) for name in pathogens
    ]


def observations_from_rows(rows: Iterable[Mapping[str, Any]]) -> list[ClusterObservation]:
    """多行台账 → 观测清单。"""

    observations: list[ClusterObservation] = []
    for row in rows:
        observations.extend(observation_from_row(row))
    return observations


def load_observations(path: str | Path) -> list[ClusterObservation]:
    """读候选台账 JSONL → 观测清单（不可读的行点名行号）。"""

    target = Path(path)
    try:
        text = target.read_text(encoding="utf-8")
    except OSError as exc:
        raise ClusterError(
            f"台账文件不可读：{target}（{exc.__class__.__name__}）",
            "CLUSTER_LEDGER_INVALID",
        ) from exc

    observations: list[ClusterObservation] = []
    for number, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            payload = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise ClusterError(
                f"台账第 {number} 行不是合法 JSON：{exc.msg}", "CLUSTER_LEDGER_INVALID"
            ) from exc
        if not isinstance(payload, Mapping):
            raise ClusterError(
                f"台账第 {number} 行不是对象", "CLUSTER_LEDGER_INVALID"
            )
        try:
            observations.extend(observation_from_row(payload))
        except ClusterError as exc:
            raise ClusterError(f"台账第 {number} 行：{exc}", exc.code) from exc
    return observations


# ---------------------------------------------------------------------------
# 渲染
# ---------------------------------------------------------------------------


def render_cluster_markdown(result: ClusterResult) -> str:
    """人读聚集信号（Markdown）。

    抬头**必须**写清两件事：这是**信号不是结论**，以及**不外发**。
    """

    policy = result.policy
    lines: list[str] = []
    lines.append(f"# 科室 × 病原体聚集信号（{result.period}）")
    lines.append("")
    lines.append(
        f"> 口径版本 {result.rule_version}｜滑动窗 {policy.window_days} 天"
        f"｜阈值 {policy.threshold_text}"
    )
    lines.append(f"> **{CLUSTER_SIGNAL_LABEL}**。{CLUSTER_OUTBOUND_POLICY}。")
    lines.append("")
    lines.append(
        f"本期观测病例 {result.observed_case_count} 例，"
        f"其中已确认 {result.confirmed_case_count} 例参与聚集计数；"
        f"未确认候选不计入"
        + (
            "（"
            + "、".join(
                f"{status} {count} 条"
                for status, count in sorted(result.excluded_status_counts.items())
            )
            + "）"
            if result.excluded_status_counts
            else ""
        )
        + "。"
    )
    lines.append("")

    if not result.signals:
        lines.append("本期未发现达到阈值的聚集信号。")
        lines.append("")
        return "\n".join(lines)

    lines.append("| 科室 | 编码 | 病原体 | 命中区间 | 窗口内例次数 | 命中区间例次数 | 涉及病例数 | 阈值 |")
    lines.append("|------|------|--------|----------|--------------|----------------|------------|------|")
    for signal in result.signals:
        dept = signal.dept_name or "—"
        lines.append(
            f"| {dept} | {signal.dept_code or '—'} | {signal.pathogen_name} "
            f"| {signal.start_date} ~ {signal.end_date} | {signal.window_count} "
            f"| {signal.episode_count} | {signal.case_count} | {signal.threshold_text} |"
        )
    lines.append("")
    lines.append("参与病例（可点回明细；只落脱敏病例主键）：")
    lines.append("")
    for signal in result.signals:
        dept = signal.dept_name or signal.dept_code
        lines.append(
            f"- {dept} · {signal.pathogen_name}（{signal.start_date} ~ "
            f"{signal.end_date}）：{'; '.join(signal.case_keys)}"
        )
    lines.append("")
    lines.append(f"依据：{result.policy.basis_ref}（{result.policy.rule_id}）")
    lines.append("")
    return "\n".join(lines)
