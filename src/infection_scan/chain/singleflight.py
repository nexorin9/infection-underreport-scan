"""单飞（single-flight）+ 入站幂等键。

**为什么需要这两样东西**：判定链跑的是「一个病例 → 五要素结论 → 一条候选」。
院感科的拿料方式是**多路并行**的——检验科每天投一份 xlsx、集成平台同时在推
REST/HL7、护士站手工补录又走一遍。同一份标本在这些路上**同时**出现，是常态，
不是异常：

* 文件投递路读到的标本，集成平台那一刻也正在推同一份回报；
* 院感科点「重新扫描」时，上一次扫描可能还没跑完。

如果不管，重复计数立刻发生：**候选表 2 条、上报 2 次、漏报率翻倍**。这正是
plan.md 列的「判定链并发导致重复计数」风险。

**两条纪律各自解决一半**：

============================  ==============================  ==============================
纪律                          管住什么                        落点
============================  ==============================  ==============================
**单飞**（本模块 :class:`SingleFlight`）  同一病例 + 同一口径版本**同时**只跑一条链；  :func:`single_flight_key`
                              后来的请求**等待**前一条跑完，**复用**它的结论
**入站幂等**（:func:`ingest_idempotency_key`  同一份标本**重复投递**（哪怕是先后  :mod:`chain.persist`
+ :class:`~infection_scan.chain.persist.ChainStore`）  串行地）只产出**一条**候选、
                              **一条**上报意图
============================  ==============================  ==============================

**为什么要分成两层**：单飞管的是「**同时**」，幂等管的是「**重复**」。只做单飞，
顺序投递三次照样产出三条候选；只做幂等，并发投递会在幂等表上撞出「谁先谁后」的
竞态（唯一索引能挡住重复行，但会挡住「先到的那条」还是「后到的」不确定）。两层
一起才稳。

**与上游参考实现的关系**：源产品（多步 agent 执行循环）**没有**对应能力——
它的 ``final_answer`` 是给模型看的自然语言答案，不存在「同一份输入重复产出两条
候选」这个问题（模型调用本来就不保证确定性）。本轮是**新建**：源侧的
「有界多步循环 + 步骤一等留痕」被改写成院内判定链之后，**并发与幂等才成为
真问题**，因此这里新建这两条纪律。详见 ``spec.md`` → ``## 开源对照``。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, TypeVar

__all__ = [
    "INGEST_IDEMPOTENCY_SEPARATOR",
    "SINGLEFLIGHT_ERROR_CODES",
    "SingleFlight",
    "SingleFlightError",
    "SingleFlightTimeout",
    "ingest_idempotency_key",
    "single_flight_key",
]


T = TypeVar("T")


# ---------------------------------------------------------------------------
# 稳定错误码（界面与 doctor 自检按错误码归类，不解析文案）
# ---------------------------------------------------------------------------

SINGLEFLIGHT_ERROR_CODES: dict[str, str] = {
    "SINGLEFLIGHT_KEY_INVALID": "单飞键为空或不可哈希",
    "SINGLEFLIGHT_WAIT_TIMEOUT": "等待前一条判定链完成超时",
    "INGEST_IDEMPOTENCY_KEY_INVALID": "入站幂等键的某一段为空或含分隔符",
}


class SingleFlightError(RuntimeError):
    """单飞层错误（带稳定错误码 ``code``）。"""

    def __init__(self, message: str, code: str) -> None:
        super().__init__(message)
        self.code = code


class SingleFlightTimeout(SingleFlightError):
    """等待前一条判定链完成超时。"""

    def __init__(self, key: str, timeout: float) -> None:
        super().__init__(
            f"等待同一病例（{key}）的前一条判定链完成超时（{timeout}s）；"
            "不并发跑第二条，避免重复计数",
            "SINGLEFLIGHT_WAIT_TIMEOUT",
        )
        self.key = key
        self.timeout = timeout


# ---------------------------------------------------------------------------
# 单飞
# ---------------------------------------------------------------------------


@dataclass
class _Flight:
    """一次正在进行的单飞（同键的后来者共用这一个）。"""

    key: str
    done: threading.Event = field(default_factory=threading.Event)
    result: Any = None
    error: BaseException | None = None


class SingleFlight:
    """按键合并的**单飞**执行器。

    用法::

        sf = SingleFlight()
        result, reused = sf.do("case#1|v2", lambda: expensive())

    语义：

    * 键上**没有**在途执行 → 本次调用成为**领跑者**，真正执行 ``fn``；
    * 键上**已有**在途执行 → 本次调用成为**等待者**，阻塞到领跑者结束，
      **复用**领跑者的结果（``reused=True``），**不重复执行**；
    * 领跑者抛异常 → 等待者收到**同一个异常**（不吞掉、不换成别的错）。

    **为什么等待者复用结果而不是自己再跑一遍**：同一份标本的两路投递算出两条
    结论，哪怕内容一样，候选表也是两条。复用是唯一能把「候选 1 条」这条口径
    守住的做法。

    **领跑者异常时等待者拿到同一个异常**：两路投递是同一件事，失败就一起失败；
    让等待者看到「成功」比让它看到一个假的成功结论安全得多。

    统计口径（:attr:`flights_started` / :attr:`flights_reused` /
    :attr:`waiters`）供界面与自检看「今天复用了多少条」。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._flights: dict[str, _Flight] = {}
        #: 真正领跑过的次数
        self.flights_started = 0
        #: 复用既有结论的次数
        self.flights_reused = 0
        #: 等待过的次数（与 ``flights_reused`` 同口径，单独留一份便于告警）
        self.waiters = 0

    # -- 主入口 -------------------------------------------------------------

    def do(
        self,
        key: str,
        fn: Callable[[], T],
        *,
        timeout: float | None = None,
    ) -> tuple[T, bool]:
        """在 ``key`` 上执行 ``fn``，同键并发只跑一次。

        返回 ``(结果, 是否复用)``：领跑者拿到 ``(结果, False)``，
        等待者拿到 ``(领跑者的结果, True)``。
        """

        flight_key = str(key or "").strip()
        if not flight_key:
            raise SingleFlightError(
                "单飞键为空，无法合并并发请求", "SINGLEFLIGHT_KEY_INVALID"
            )

        with self._lock:
            flight = self._flights.get(flight_key)
            leader = flight is None
            if leader:
                flight = _Flight(key=flight_key)
                self._flights[flight_key] = flight
                self.flights_started += 1
            else:
                self.flights_reused += 1
                self.waiters += 1

        assert flight is not None  # noqa: S101 - 上面的分支保证非空

        if leader:
            return self._run_as_leader(flight, fn), False

        if timeout is None:
            flight.done.wait()
        elif not flight.done.wait(timeout):
            raise SingleFlightTimeout(flight_key, timeout)
        if flight.error is not None:
            raise flight.error
        return flight.result, True

    # -- 内部 ---------------------------------------------------------------

    def _run_as_leader(self, flight: _Flight, fn: Callable[[], T]) -> T:
        """领跑者：执行 ``fn``，无论成败都把在途登记摘掉并唤醒等待者。"""

        try:
            flight.result = fn()
        except BaseException as exc:  # noqa: BLE001 - 原样传给等待者
            flight.error = exc
            raise
        finally:
            with self._lock:
                self._flights.pop(flight.key, None)
            flight.done.set()
        return flight.result

    # -- 查询 ---------------------------------------------------------------

    def in_flight(self, key: str) -> bool:
        """该键上是否**此刻**有在途执行（自检与界面用）。"""

        with self._lock:
            return str(key or "").strip() in self._flights

    def stats(self) -> Mapping[str, int]:
        """统计口径（供界面与自检）。"""

        with self._lock:
            return {
                "flights_started": self.flights_started,
                "flights_reused": self.flights_reused,
                "waiters": self.waiters,
                "in_flight": len(self._flights),
            }


# ---------------------------------------------------------------------------
# 键
# ---------------------------------------------------------------------------

#: 单飞键的分隔符（口径版本与 case_key 之间）。
SINGLE_FLIGHT_SEPARATOR = "|"


def single_flight_key(case_key: str, rule_version: str) -> str:
    """单飞键 = 病例主键 + 口径版本。

    **口径版本必须在键里**：规则表升版后同一条病例要按新口径重判，那是**另一次**
    执行，不该被旧口径那次「在途」挡住。反过来，同一版口径下的重复投递才该合并。
    """

    case = str(case_key or "").strip()
    version = str(rule_version or "").strip()
    if not case or not version:
        raise SingleFlightError(
            f"单飞键的病例主键或口径版本为空（case_key={case!r}, rule_version={version!r}）",
            "SINGLEFLIGHT_KEY_INVALID",
        )
    return f"{case}{SINGLE_FLIGHT_SEPARATOR}{version}"


#: 入站幂等键的分隔符。
INGEST_IDEMPOTENCY_SEPARATOR = "|"

#: 缺值占位（送检日期缺失时用；与语料里 ``<占位串>`` 的写法一致）。
INGEST_IDEMPOTENCY_PLACEHOLDER = "<NA>"


def ingest_idempotency_key(record: Any) -> str:
    """入站幂等键 = 标本号 + 病原体 + 送检日期 + 病例主键。

    四段都要进键，缺一不可：

    * **标本号** —— 同一份标本重复投递的天然标识；
    * **病原体** —— 同一标本可能检出多个病原体，**各自成条**（不做模糊合并）；
    * **送检日期** —— 同一标本号在不同送检日期下是两次送检（标本号复用的情况）；
    * **病例主键** —— 防止不同病例的标本号撞车。

    **为什么不用「住院号 + 住院次数」直接当键**：那是**病例**的标识，而本产品
    的产出粒度是「病例 × 病原体」。一个病例检出三个病原体是三条候选，键必须能
    把它们分开；反过来，同一个病原体在同一份标本上重复投递必须落到**同一条**。

    缺送检日期时用 :data:`INGEST_IDEMPOTENCY_PLACEHOLDER` 占位——**不静默把
    缺日期的标本并进别的标本**，占位本身就是键的一部分。
    """

    parts: dict[str, str] = {
        "specimen_no": str(getattr(record, "specimen_no", "") or "").strip(),
        "pathogen_name": str(getattr(record, "pathogen_name", "") or "").strip(),
        "culture_send_date": _send_date_text(record),
        "case_key": str(getattr(record, "case_key", "") or "").strip(),
    }

    for name, value in parts.items():
        if not value:
            raise SingleFlightError(
                f"入站幂等键的「{name}」为空，无法去重；"
                "缺标本号或病原体的记录不落候选（那是摄入层该拒的）",
                "INGEST_IDEMPOTENCY_KEY_INVALID",
            )
        if INGEST_IDEMPOTENCY_SEPARATOR in value:
            raise SingleFlightError(
                f"入站幂等键的「{name}」含分隔符 {INGEST_IDEMPOTENCY_SEPARATOR!r}："
                f"{value!r}；不静默拼一个坏键",
                "INGEST_IDEMPOTENCY_KEY_INVALID",
            )

    return INGEST_IDEMPOTENCY_SEPARATOR.join(
        (
            parts["specimen_no"],
            parts["pathogen_name"],
            parts["culture_send_date"],
            parts["case_key"],
        )
    )


def _send_date_text(record: Any) -> str:
    """送检日期的键内形态（ISO 文本；缺失 → 占位符）。"""

    value = getattr(record, "culture_send_date", None)
    if value is None:
        return INGEST_IDEMPOTENCY_PLACEHOLDER
    isoformat = getattr(value, "isoformat", None)
    if callable(isoformat):
        return str(isoformat())
    text = str(value).strip()
    return text or INGEST_IDEMPOTENCY_PLACEHOLDER
