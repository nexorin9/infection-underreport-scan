"""事件总线：判定链逐步推送 + 候选变更（常驻服务的实时界面靠它）。

**这一层对应源产品什么**（溯源见 round 根 ``spec.md`` → ``## 开源对照``）：

* 源产品把「多步执行」做成**生成器**：``agents.py:540-611`` ``_run_stream()``
  每完成一步就 ``yield`` 一次，界面（``gradio_ui.py:82-163``）消费生成器
  逐条画步骤 —— **每步完成即可见**，不是跑完一次性倒出来；
* 源产品再叠一层**步骤回调注册表**：``agents.py:416-434``
  ``_setup_step_callbacks()`` 把回调按步骤类型注册，
  ``agents.py:620-623`` ``_finalize_step()`` 每步收尾时回调一次；
* 源产品的观察者（``monitoring.py:81-117`` ``Monitor.update_metrics()``）
  按步累计耗时，是「逐步可见」的一个消费者。

本轮把这一套改写成院内形态：**判定链每判完一个要素 → 往事件总线发一条
``step_done``**；界面通过 SSE 订阅，边判边亮。载体从 Gradio 换成
FastAPI + SSE（源 README 明说默认 UI 皮肤是负担，本轮不引重型 UI 框架）。

**与源产品的两处有意改写**：

1. 源产品的生成器**一次性消费**（消费完就没了），断线重连拿不回漏掉的事件；
   本轮的事件总线保留**最近 N 条**（N 可配），客户端按 ``Last-Event-ID``
   重连即可补齐 —— 漏掉的判定步骤要能补回来，不能让院感科以为「没判过」。
2. 源产品的回调注册表按**步骤类型**分派；本轮只有一种步骤类型（要素判定），
   但事件**类型**分四种（步骤 / 候选变更 / 摄入失败 / 出站结果），
   界面按类型分别着色与提示。

**事件字段纪律**：每条事件都带 ``case_key`` / ``element`` / ``verdict`` /
``basis_ref`` / ``duration_ms`` —— 界面上的证据卡直接用这几个字段渲染，
不需要再回查一次接口。
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

__all__ = [
    "BUSINESS_EVENT_TYPES",
    "DEFAULT_EVENT_BUFFER_SIZE",
    "EVENT_CANDIDATE_CHANGED",
    "EVENT_INGEST_FAILED",
    "EVENT_OUTBOUND_RESULT",
    "EVENT_STEP_DONE",
    "EVENT_STREAM_GAP",
    "EVENT_TYPES",
    "EventHub",
    "EventHubError",
    "StreamEvent",
]


#: 判定链跑完一个要素 —— 界面据此点亮判定链进度带的一格。
EVENT_STEP_DONE = "step_done"

#: 候选状态变了（登记 / 确认 / 驳回 / 退回 / 撤回 / 上报）。
EVENT_CANDIDATE_CHANGED = "candidate_changed"

#: 一路摄入失败（视图不可用 / 文件缺列 / 接口 401 …）—— 界面顶部告警区用。
EVENT_INGEST_FAILED = "ingest_failed"

#: 出站写回的结果（成功拿回执号 / 失败退避重试耗尽）。
EVENT_OUTBOUND_RESULT = "outbound_result"

#: **控制事件**（不是业务事件）：断线重连时漏掉的事件超出缓冲区，
#: 客户端需要知道「这中间有一段没拿到」，否则会以为那段时间真的没发生什么。
EVENT_STREAM_GAP = "stream_gap"

#: 四种业务事件（界面按类型分别处理）。
BUSINESS_EVENT_TYPES: tuple[str, ...] = (
    EVENT_STEP_DONE,
    EVENT_CANDIDATE_CHANGED,
    EVENT_INGEST_FAILED,
    EVENT_OUTBOUND_RESULT,
)

#: 全部事件类型（业务事件 + 控制事件）。
EVENT_TYPES: tuple[str, ...] = BUSINESS_EVENT_TYPES + (EVENT_STREAM_GAP,)

#: 事件缓冲区默认条数（保留最近 N 条，供断线重连补齐）。
DEFAULT_EVENT_BUFFER_SIZE = 512


class EventHubError(RuntimeError):
    """事件总线错误（带稳定错误码 ``code``）。"""

    def __init__(self, message: str, code: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class StreamEvent:
    """一条事件。

    * ``id`` —— **单调递增**的事件序号（客户端按它做 ``Last-Event-ID`` 补齐）；
    * ``type`` —— 事件类型（四种业务事件 + 一种控制事件）；
    * ``case_key`` / ``element`` / ``verdict`` / ``basis_ref`` / ``duration_ms``
      —— 界面渲染证据卡直接用的五个字段；
    * ``data`` —— 该事件的附加载荷（如错误码、载体定位、回执号）。
    """

    id: int
    type: str
    case_key: str = ""
    element: str = ""
    verdict: str = ""
    basis_ref: str = ""
    duration_ms: float = 0.0
    data: Mapping[str, Any] = field(default_factory=dict)
    created_at: str = ""

    def to_payload(self) -> dict[str, Any]:
        """落 JSON（接口返回 / SSE ``data:`` 行都用它）。"""

        return {
            "id": self.id,
            "type": self.type,
            "case_key": self.case_key,
            "element": self.element,
            "verdict": self.verdict,
            "basis_ref": self.basis_ref,
            "duration_ms": self.duration_ms,
            "data": dict(self.data),
            "created_at": self.created_at,
        }

    def to_sse(self) -> str:
        """落 SSE 帧（``id:`` / ``event:`` / ``data:`` 三段 + 空行）。"""

        body = json.dumps(self.to_payload(), ensure_ascii=False, sort_keys=True)
        return f"id: {self.id}\nevent: {self.type}\ndata: {body}\n\n"


class EventHub:
    """事件总线：发布 + 保留最近 N 条 + 按 ``Last-Event-ID`` 补齐。

    **线程安全**：判定链在后台线程里跑、HTTP 请求在事件循环线程里发，
    两条路径都会动这个总线 → 写入与读取都在同一把锁里。

    **只增不改**：缓冲区满了丢**最旧**的（不是丢最新的），并记住丢了多少条
    ——客户端拿着过期的 ``Last-Event-ID`` 回来时，要能知道中间缺了一段。
    """

    def __init__(self, *, buffer_size: int = DEFAULT_EVENT_BUFFER_SIZE) -> None:
        size = int(buffer_size)
        if size <= 0:
            raise EventHubError(
                f"事件缓冲区条数非法：{buffer_size!r}（须为正整数）", "EVENT_BUFFER_INVALID"
            )
        self._buffer_size = size
        self._events: list[StreamEvent] = []
        self._next_id = 1
        self._dropped = 0
        self._lock = threading.Lock()

    # -- 发布 ---------------------------------------------------------------

    def publish(
        self,
        event_type: str,
        *,
        case_key: str = "",
        element: str = "",
        verdict: str = "",
        basis_ref: str = "",
        duration_ms: float = 0.0,
        data: Mapping[str, Any] | None = None,
        created_at: str = "",
    ) -> StreamEvent:
        """发布一条事件，返回落定的事件（含分配到的 ``id``）。"""

        kind = str(event_type or "").strip()
        if kind not in EVENT_TYPES:
            raise EventHubError(
                f"未知事件类型：{event_type!r}（可用：{list(EVENT_TYPES)}）",
                "EVENT_TYPE_UNKNOWN",
            )
        with self._lock:
            event = StreamEvent(
                id=self._next_id,
                type=kind,
                case_key=str(case_key or "").strip(),
                element=str(element or "").strip(),
                verdict=str(verdict or "").strip(),
                basis_ref=str(basis_ref or "").strip(),
                duration_ms=float(duration_ms or 0.0),
                data=dict(data or {}),
                created_at=str(created_at or ""),
            )
            self._next_id += 1
            self._events.append(event)
            while len(self._events) > self._buffer_size:
                self._events.pop(0)
                self._dropped += 1
            return event

    # -- 读取 ---------------------------------------------------------------

    @property
    def buffer_size(self) -> int:
        return self._buffer_size

    @property
    def latest_id(self) -> int:
        """已发布事件的最大序号（还没有事件时为 0）。"""

        with self._lock:
            return self._next_id - 1

    @property
    def oldest_id(self) -> int:
        """缓冲区里最旧一条的序号（缓冲区空时为 0）。"""

        with self._lock:
            return self._events[0].id if self._events else 0

    @property
    def dropped_count(self) -> int:
        """因缓冲区满了被丢掉的**最旧**事件累计条数。"""

        with self._lock:
            return self._dropped

    def snapshot(self) -> tuple[StreamEvent, ...]:
        """取缓冲区里的全部事件（按发布顺序）。"""

        with self._lock:
            return tuple(self._events)

    def events_after(self, last_event_id: int) -> tuple[StreamEvent, ...]:
        """取序号**大于** ``last_event_id`` 的事件（断线重连补齐用）。"""

        marker = int(last_event_id or 0)
        with self._lock:
            return tuple(event for event in self._events if event.id > marker)

    def dropped_since(self, last_event_id: int) -> int:
        """客户端拿着 ``last_event_id`` 回来时，中间**丢了多少条**。

        丢了就说明这段时间的事件**已经补不回来了** —— 界面要显式提示，
        不能让「没收到」看起来像「没发生」。
        """

        marker = int(last_event_id or 0)
        with self._lock:
            if not self._events:
                # 缓冲区空：要么还没发过事件，要么全被挤掉了。
                return max(0, self._dropped - max(0, marker))
            oldest = self._events[0].id
            if marker + 1 >= oldest:
                return 0
            return oldest - (marker + 1)

    def make_gap_event(self, last_event_id: int) -> StreamEvent | None:
        """构造一条 ``stream_gap`` 控制事件（没有缺口时返回 ``None``）。

        **这条事件不进缓冲区** —— 它是「补不齐」的说明，不是业务事件；
        进了缓冲区反而会把客户端的续传位置顶到缓冲区之外，让剩下的事件
        也补不回来。

        事件 ``id`` 取「缓冲区最旧一条的前一条」= 客户端**该从哪儿续**的
        位置：客户端拿它当 ``Last-Event-ID`` 回来，正好能拿到缓冲区里
        剩下的全部事件，不重不漏。
        """

        dropped = self.dropped_since(last_event_id)
        if dropped <= 0:
            return None
        with self._lock:
            oldest = self._events[0].id if self._events else 0
            resume_from = max(0, oldest - 1)
        return StreamEvent(
            id=resume_from,
            type=EVENT_STREAM_GAP,
            data={
                "last_event_id": int(last_event_id or 0),
                "dropped": dropped,
                "resume_from": resume_from,
                "note": "缓冲区已滚动，中间这段事件补不回来；请重新拉一次候选列表",
            },
        )
