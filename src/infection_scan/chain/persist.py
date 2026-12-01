"""判定链的本地状态存储：入站幂等键表 + 断点检查点表 + 候选与上报意图。

**这一层解决什么**：判定链要能在**并发**下不重复计数，也要能在**中途挂掉**之后
接着跑。这两件事都需要「上一次发生了什么」能落盘、能查、能唯一。

四张表，各管一件事：

=================================  ==================================  ==================================
表                                 管什么                              唯一性
=================================  ==================================  ==================================
``ingest_idempotency_key``         摄入幂等键：这份标本**投递过没有**    ``ux_ingest_idempotency_key``
``chain_checkpoint``               断点续跑：**已完成到第几步**          ``ux_chain_checkpoint``
``chain_candidate``               候选结论：**一条幂等键一条候选**       ``ux_chain_candidate``
``chain_report_intent``           上报意图：**一条幂等键一条上报意向**   ``ux_chain_report_intent``
=================================  ==================================  ==================================

**幂等表的状态机**（三态，不是二态）：

* ``claimed`` —— 有人正在处理这条（可能正在跑，也可能上次跑崩了）；
* ``completed`` —— 处理完了，结论已存；再来一次直接**复用**，不重跑；
* ``failed`` —— 处理失败，**可重投**：下一次投递会重新拿钥匙并从断点续跑。

「写入冲突按『已存在即复用』处理，不报冲突」——这是本层的硬纪律：同一份标本
再投一次**不是错误**，是常态。唯一索引保证不出现第二条，冲突时读回既有那行。

**上报意图 ≠ 已上报**：本产品的人工确认门（``confirm/``，任务 id 13）要求
「医师确认后才写回院感监测系统」。所以候选落库时只写一条**上报意图**
（``status='pending'``），**不自动外发**——真正的 ``POST`` 由任务 id 14 在
确认之后发起。幂等纪律管的是「上报意向只登记一次」，不是「自动上报一次」。

**断点续跑的检查点**：每判完一个要素就落一行（``(case_key, rule_version,
element)`` 唯一）。进程挂掉后重跑，从检查点里读回已完成的要素**直接复用**，
只重算没做完的那几步。复用时结论序列与一次跑完**逐条相等**——这是任务 id 33
的验收口径。

**为什么用 SQLite 标准库而不是引 ORM**：本产品只需要四张窄表 + 两条唯一索引；
引 ORM 会把「通用 CRUD 层」挤进主路径预算（plan.md 明确「不引 ORM」）。
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import threading
from pathlib import Path
from typing import Any, Iterable, Mapping

from ..checkers.verdict import Verdict
from .runner import ChainStep, ChainStepError

__all__ = [
    "CHAIN_STORE_ERROR_CODES",
    "ChainStore",
    "ChainStoreError",
    "chain_result_from_payload",
    "chain_result_payload",
    "verdict_from_payload",
    "verdict_payload",
]


# ---------------------------------------------------------------------------
# 稳定错误码
# ---------------------------------------------------------------------------

CHAIN_STORE_ERROR_CODES: dict[str, str] = {
    "CHAIN_STORE_PATH_INVALID": "本地状态库路径非法",
    "CHAIN_STORE_SCHEMA_FAILED": "本地状态库建表失败",
    "CHAIN_STORE_WRITE_FAILED": "本地状态库写入失败",
    "CHAIN_STORE_READ_FAILED": "本地状态库读取失败",
    "CHAIN_STORE_PAYLOAD_INVALID": "存取的结论载荷格式非法",
}


class ChainStoreError(RuntimeError):
    """本地状态存储错误（带稳定错误码 ``code``）。"""

    def __init__(self, message: str, code: str) -> None:
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------
# 载荷编解码（结论 → 可落库的字面量 → 结论）
# ---------------------------------------------------------------------------


def verdict_payload(verdict: Verdict) -> dict[str, Any]:
    """把一条要素结论编码成可落库的字典（**不含任何患者可识别字段**）。"""

    return {
        "case_key": str(verdict.case_key),
        "element": str(verdict.element),
        "verdict": str(verdict.verdict),
        "basis_ref": str(verdict.basis_ref),
        "source_views": [str(item) for item in verdict.source_views],
        "duration_ms": float(verdict.duration_ms),
        "detail": str(verdict.detail),
        "expected_missing_elements": [
            str(item) for item in verdict.expected_missing_elements
        ],
        "conflict_detail": [str(item) for item in verdict.conflict_detail],
        "rule_id": str(verdict.rule_id),
        "rule_version": str(verdict.rule_version),
    }


def verdict_from_payload(payload: Mapping[str, Any]) -> Verdict:
    """从落库的字典还原一条要素结论。"""

    try:
        return Verdict(
            case_key=str(payload["case_key"]),
            element=str(payload["element"]),
            verdict=str(payload["verdict"]),
            basis_ref=str(payload["basis_ref"]),
            source_views=tuple(str(item) for item in payload.get("source_views", ())),
            duration_ms=float(payload.get("duration_ms", 0.0)),
            detail=str(payload.get("detail", "")),
            expected_missing_elements=tuple(
                str(item) for item in payload.get("expected_missing_elements", ())
            ),
            conflict_detail=tuple(str(item) for item in payload.get("conflict_detail", ())),
            rule_id=str(payload.get("rule_id", "")),
            rule_version=str(payload.get("rule_version", "")),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ChainStoreError(
            f"结论载荷格式非法，无法还原：{exc}", "CHAIN_STORE_PAYLOAD_INVALID"
        ) from exc


def _step_payload(step: ChainStep) -> dict[str, Any]:
    """把一步编码成可落库的字典。"""

    error = step.error
    return {
        "step_number": int(step.step_number),
        "element": str(step.element),
        "status": str(step.status),
        "verdict": verdict_payload(step.verdict),
        "error": (
            None
            if error is None
            else {
                "error_code": str(error.error_code),
                "error_type": str(error.error_type),
                "message": str(error.message),
                "element": str(error.element),
                "step_number": int(error.step_number),
            }
        ),
        "duration_ms": float(step.duration_ms),
        "started_at": float(step.started_at),
    }


def _step_from_payload(payload: Mapping[str, Any]) -> ChainStep:
    """从落库的字典还原一步。"""

    error_payload = payload.get("error")
    error = None
    if error_payload:
        error = ChainStepError(
            error_code=str(error_payload["error_code"]),
            error_type=str(error_payload["error_type"]),
            message=str(error_payload["message"]),
            element=str(error_payload["element"]),
            step_number=int(error_payload["step_number"]),
        )
    return ChainStep(
        step_number=int(payload.get("step_number", 0)),
        element=str(payload.get("element", "")),
        status=str(payload.get("status", "completed")),
        verdict=verdict_from_payload(payload["verdict"]),
        error=error,
        duration_ms=float(payload.get("duration_ms", 0.0)),
        started_at=float(payload.get("started_at", 0.0)),
    )


def chain_result_payload(result: Any) -> dict[str, Any]:
    """把一次判定链运行的结论编码成可落库的字典。

    幂等命中时靠这份载荷**原样复用**上次的结论——所以它必须能完整还原
    「结论序列」（逐步结论 + 候选级归并结论）。
    """

    summary = getattr(result, "summary", None)
    return {
        "case_key": str(getattr(result, "case_key", "")),
        "rule_version": str(getattr(result, "rule_version", "")),
        "status": str(getattr(result, "status", "")),
        "total_duration_ms": float(getattr(result, "total_duration_ms", 0.0) or 0.0),
        "steps": [_step_payload(step) for step in getattr(result, "steps", ()) or ()],
        "summary": _summary_payload(summary),
        "notices": [str(item) for item in getattr(result, "notices", ()) or ()],
    }


def chain_result_from_payload(payload: Mapping[str, Any]) -> Any:
    """从落库的字典还原一次判定链运行的结论。

    还原出来的是**结论序列**（不是可执行的 runner）——幂等命中时上层要的正是
    「上次判成了什么」，不是「再判一遍」。
    """

    from ..checkers.summary import CandidateSummary

    try:
        steps = tuple(
            _step_from_payload(item) for item in payload.get("steps", ())
        )
        summary_payload = payload.get("summary") or {}
        summary = CandidateSummary(
            case_key=str(summary_payload.get("case_key", "")),
            verdict=verdict_from_payload(summary_payload.get("verdict") or {}),
            element_verdicts=tuple(
                verdict_from_payload(item)
                for item in summary_payload.get("element_verdicts", ())
            ),
            degraded_elements=tuple(
                str(item) for item in summary_payload.get("degraded_elements", ())
            ),
            missing_elements=tuple(
                str(item) for item in summary_payload.get("missing_elements", ())
            ),
            conflict_items=tuple(
                str(item) for item in summary_payload.get("conflict_items", ())
            ),
            source_duration_ms=float(summary_payload.get("source_duration_ms", 0.0)),
            policy_version=str(summary_payload.get("policy_version", "")),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ChainStoreError(
            f"判定链结论载荷格式非法，无法还原：{exc}", "CHAIN_STORE_PAYLOAD_INVALID"
        ) from exc

    from .runner import ChainResult

    return ChainResult(
        case_key=str(payload.get("case_key", "")),
        rule_version=str(payload.get("rule_version", "")),
        steps=steps,
        summary=summary,
        status=str(payload.get("status", "")),
        total_duration_ms=float(payload.get("total_duration_ms", 0.0) or 0.0),
        notices=tuple(str(item) for item in payload.get("notices", ()) or ()),
    )


def _summary_payload(summary: Any) -> dict[str, Any]:
    """候选级归并结论的载荷。"""

    if summary is None:
        return {}
    return {
        "case_key": str(getattr(summary, "case_key", "")),
        "verdict": verdict_payload(getattr(summary, "verdict", None))
        if getattr(summary, "verdict", None) is not None
        else {},
        "element_verdicts": [
            verdict_payload(item)
            for item in getattr(summary, "element_verdicts", ()) or ()
        ],
        "degraded_elements": [
            str(item) for item in getattr(summary, "degraded_elements", ()) or ()
        ],
        "missing_elements": [
            str(item) for item in getattr(summary, "missing_elements", ()) or ()
        ],
        "conflict_items": [
            str(item) for item in getattr(summary, "conflict_items", ()) or ()
        ],
        "source_duration_ms": float(getattr(summary, "source_duration_ms", 0.0) or 0.0),
        "policy_version": str(getattr(summary, "policy_version", "")),
    }


# ---------------------------------------------------------------------------
# 存储
# ---------------------------------------------------------------------------

_SCHEMA: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS ingest_idempotency_key (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        idempotency_key TEXT    NOT NULL,
        scope           TEXT    NOT NULL,
        case_key        TEXT    NOT NULL,
        rule_version    TEXT    NOT NULL,
        payload_hash    TEXT    NOT NULL DEFAULT '',
        status          TEXT    NOT NULL,
        result_payload  TEXT    NOT NULL DEFAULT '',
        detail          TEXT    NOT NULL DEFAULT '',
        created_at      TEXT    NOT NULL,
        updated_at      TEXT    NOT NULL
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS ux_ingest_idempotency_key
        ON ingest_idempotency_key(idempotency_key)
    """,
    """
    CREATE TABLE IF NOT EXISTS chain_checkpoint (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        case_key        TEXT    NOT NULL,
        rule_version    TEXT    NOT NULL,
        element         TEXT    NOT NULL,
        step_number     INTEGER NOT NULL DEFAULT 0,
        status          TEXT    NOT NULL DEFAULT 'completed',
        verdict_payload TEXT    NOT NULL,
        duration_ms     REAL    NOT NULL DEFAULT 0,
        error_payload   TEXT    NOT NULL DEFAULT '',
        created_at      TEXT    NOT NULL
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS ux_chain_checkpoint
        ON chain_checkpoint(case_key, rule_version, element)
    """,
    """
    CREATE TABLE IF NOT EXISTS chain_candidate (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        idempotency_key TEXT    NOT NULL,
        case_key        TEXT    NOT NULL,
        rule_version    TEXT    NOT NULL,
        verdict         TEXT    NOT NULL DEFAULT '',
        basis_ref       TEXT    NOT NULL DEFAULT '',
        payload         TEXT    NOT NULL DEFAULT '',
        created_at      TEXT    NOT NULL
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS ux_chain_candidate
        ON chain_candidate(idempotency_key)
    """,
    """
    CREATE TABLE IF NOT EXISTS chain_report_intent (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        idempotency_key TEXT    NOT NULL,
        case_key        TEXT    NOT NULL,
        rule_version    TEXT    NOT NULL,
        status          TEXT    NOT NULL DEFAULT 'pending',
        receipt         TEXT    NOT NULL DEFAULT '',
        detail          TEXT    NOT NULL DEFAULT '',
        created_at      TEXT    NOT NULL,
        updated_at      TEXT    NOT NULL
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS ux_chain_report_intent
        ON chain_report_intent(idempotency_key)
    """,
)

#: 幂等键的三个状态
IDEMPOTENCY_STATUS_CLAIMED = "claimed"
IDEMPOTENCY_STATUS_COMPLETED = "completed"
IDEMPOTENCY_STATUS_FAILED = "failed"

#: 上报意图的状态（本轮只落 ``pending``：等人工确认后才真正外发）
REPORT_INTENT_STATUS_PENDING = "pending"


def _now() -> str:
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class ChainStore:
    """判定链的本地状态存储（标准库 ``sqlite3``，**不引 ORM**）。

    * 一个进程一个连接（``check_same_thread=False`` + 内部锁），并发写由唯一
      索引兜底；
    * ``busy_timeout`` 给足（默认 5 秒），并发写撞上时**等**而不是直接报错；
    * 建表语句全部 ``IF NOT EXISTS``——**重复执行幂等**（进程重启、doctor 自检
      反复跑都不会炸）。
    """

    def __init__(self, path: str | Path, *, busy_timeout_ms: int = 5000) -> None:
        raw = str(path or "").strip()
        if not raw:
            raise ChainStoreError(
                "本地状态库路径为空", "CHAIN_STORE_PATH_INVALID"
            )
        self.path = raw
        self._lock = threading.RLock()
        try:
            self._conn = sqlite3.connect(
                raw, check_same_thread=False, timeout=busy_timeout_ms / 1000.0
            )
        except sqlite3.Error as exc:
            raise ChainStoreError(
                f"本地状态库连接失败（{raw}）：{exc}", "CHAIN_STORE_SCHEMA_FAILED"
            ) from exc
        self._conn.row_factory = sqlite3.Row
        self._busy_timeout_ms = busy_timeout_ms
        self._init_schema()

    # -- 建表 ---------------------------------------------------------------

    def _init_schema(self) -> None:
        with self._lock:
            try:
                self._conn.execute(
                    f"PRAGMA busy_timeout = {int(self._busy_timeout_ms)}"
                )
                for statement in _SCHEMA:
                    self._conn.execute(statement)
                self._conn.commit()
            except sqlite3.Error as exc:
                raise ChainStoreError(
                    f"本地状态库建表失败（{self.path}）：{exc}",
                    "CHAIN_STORE_SCHEMA_FAILED",
                ) from exc

    # -- 幂等键 -------------------------------------------------------------

    def idempotency_row(self, key: str) -> dict[str, Any] | None:
        """按幂等键取那一行（没有 → ``None``）。"""

        with self._lock:
            try:
                cursor = self._conn.execute(
                    "SELECT * FROM ingest_idempotency_key WHERE idempotency_key = ?",
                    (str(key),),
                )
                row = cursor.fetchone()
            except sqlite3.Error as exc:
                raise ChainStoreError(
                    f"幂等键读取失败（{self.path}）：{exc}", "CHAIN_STORE_READ_FAILED"
                ) from exc
        return dict(row) if row is not None else None

    def claim_idempotency(
        self,
        key: str,
        *,
        scope: str,
        case_key: str,
        rule_version: str,
        payload_hash: str = "",
    ) -> tuple[bool, dict[str, Any] | None]:
        """认领一个幂等键。

        返回 ``(是否拿到钥匙, 既有那一行)``：

        * 拿到钥匙 → ``(True, None)``；
        * 已被别人认领且**处理中 / 已完成** → ``(False, 既有行)``（**不报冲突**，
          调用方按「已存在即复用」处理）；
        * 上一轮**失败**留下的行 → **重新认领**（``(True, 既有行)``），失败可重投。

        唯一索引保证并发下不会出现第二行；``ON CONFLICT DO NOTHING`` 让
        「撞上了」不是异常，而是「复用」。
        """

        stamp = _now()
        with self._lock:
            try:
                cursor = self._conn.execute(
                    """
                    INSERT INTO ingest_idempotency_key (
                        idempotency_key, scope, case_key, rule_version,
                        payload_hash, status, result_payload, detail,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, '', '', ?, ?)
                    ON CONFLICT(idempotency_key) DO NOTHING
                    """,
                    (
                        str(key),
                        str(scope),
                        str(case_key),
                        str(rule_version),
                        str(payload_hash),
                        IDEMPOTENCY_STATUS_CLAIMED,
                        stamp,
                        stamp,
                    ),
                )
                acquired = cursor.rowcount > 0
                self._conn.commit()
            except sqlite3.Error as exc:
                raise ChainStoreError(
                    f"幂等键写入失败（{self.path}）：{exc}", "CHAIN_STORE_WRITE_FAILED"
                ) from exc

            row = self.idempotency_row(key)
            if acquired:
                return True, row

            if row is not None and row.get("status") == IDEMPOTENCY_STATUS_FAILED:
                # 上一轮失败：钥匙还回去，允许重投（从断点续跑）。
                try:
                    self._conn.execute(
                        """
                        UPDATE ingest_idempotency_key
                        SET status = ?, detail = '', updated_at = ?
                        WHERE idempotency_key = ?
                        """,
                        (IDEMPOTENCY_STATUS_CLAIMED, stamp, str(key)),
                    )
                    self._conn.commit()
                except sqlite3.Error as exc:
                    raise ChainStoreError(
                        f"幂等键重领失败（{self.path}）：{exc}",
                        "CHAIN_STORE_WRITE_FAILED",
                    ) from exc
                return True, self.idempotency_row(key)

        return False, row

    def complete_idempotency(
        self, key: str, *, result_payload: str = "", detail: str = ""
    ) -> None:
        """把幂等键标成「处理完了」，并把结论载荷存下来（供下次复用）。"""

        with self._lock:
            try:
                self._conn.execute(
                    """
                    UPDATE ingest_idempotency_key
                    SET status = ?, result_payload = ?, detail = ?, updated_at = ?
                    WHERE idempotency_key = ?
                    """,
                    (
                        IDEMPOTENCY_STATUS_COMPLETED,
                        str(result_payload),
                        str(detail),
                        _now(),
                        str(key),
                    ),
                )
                self._conn.commit()
            except sqlite3.Error as exc:
                raise ChainStoreError(
                    f"幂等键收尾失败（{self.path}）：{exc}", "CHAIN_STORE_WRITE_FAILED"
                ) from exc

    def fail_idempotency(self, key: str, *, detail: str = "") -> None:
        """把幂等键标成「失败、可重投」（**不删行**：留痕比删掉好查）。"""

        with self._lock:
            try:
                self._conn.execute(
                    """
                    UPDATE ingest_idempotency_key
                    SET status = ?, detail = ?, updated_at = ?
                    WHERE idempotency_key = ?
                    """,
                    (IDEMPOTENCY_STATUS_FAILED, str(detail), _now(), str(key)),
                )
                self._conn.commit()
            except sqlite3.Error as exc:
                raise ChainStoreError(
                    f"幂等键标失败失败（{self.path}）：{exc}", "CHAIN_STORE_WRITE_FAILED"
                ) from exc

    def idempotency_count(self) -> int:
        """幂等键表的行数（对账口径：投递 N 份标本应有 N 行）。"""

        with self._lock:
            try:
                cursor = self._conn.execute(
                    "SELECT COUNT(*) AS n FROM ingest_idempotency_key"
                )
                row = cursor.fetchone()
            except sqlite3.Error as exc:
                raise ChainStoreError(
                    f"幂等键计数失败（{self.path}）：{exc}", "CHAIN_STORE_READ_FAILED"
                ) from exc
        return int(row["n"]) if row is not None else 0

    # -- 断点检查点 ---------------------------------------------------------

    def save_checkpoint(
        self,
        step: ChainStep,
        *,
        case_key: str,
        rule_version: str,
    ) -> None:
        """落一个「已完成步骤」的检查点（同键覆盖为最新）。

        覆盖而不是追加：检查点表达的是「**当前**已算到哪一步」，不是流水账；
        流水账是步骤账（``chain/steps.py``，只增不改）的事。
        """

        payload = json.dumps(_step_payload(step), ensure_ascii=False)
        error_payload = ""
        if step.error is not None:
            error_payload = json.dumps(
                {
                    "error_code": step.error.error_code,
                    "error_type": step.error.error_type,
                    "message": step.error.message,
                },
                ensure_ascii=False,
            )
        with self._lock:
            try:
                self._conn.execute(
                    """
                    INSERT INTO chain_checkpoint (
                        case_key, rule_version, element, step_number, status,
                        verdict_payload, duration_ms, error_payload, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(case_key, rule_version, element) DO UPDATE SET
                        step_number = excluded.step_number,
                        status = excluded.status,
                        verdict_payload = excluded.verdict_payload,
                        duration_ms = excluded.duration_ms,
                        error_payload = excluded.error_payload,
                        created_at = excluded.created_at
                    """,
                    (
                        str(case_key),
                        str(rule_version),
                        str(step.element),
                        int(step.step_number),
                        str(step.status),
                        payload,
                        float(step.duration_ms),
                        error_payload,
                        _now(),
                    ),
                )
                self._conn.commit()
            except sqlite3.Error as exc:
                raise ChainStoreError(
                    f"检查点写入失败（{self.path}）：{exc}", "CHAIN_STORE_WRITE_FAILED"
                ) from exc

    def load_checkpoints(
        self, case_key: str, rule_version: str
    ) -> dict[str, ChainStep]:
        """读回这条病例在这个口径版本下**已完成**的步骤（按要素名索引）。"""

        with self._lock:
            try:
                cursor = self._conn.execute(
                    """
                    SELECT verdict_payload FROM chain_checkpoint
                    WHERE case_key = ? AND rule_version = ?
                    ORDER BY step_number ASC, id ASC
                    """,
                    (str(case_key), str(rule_version)),
                )
                rows = cursor.fetchall()
            except sqlite3.Error as exc:
                raise ChainStoreError(
                    f"检查点读取失败（{self.path}）：{exc}", "CHAIN_STORE_READ_FAILED"
                ) from exc

        resumed: dict[str, ChainStep] = {}
        for row in rows:
            try:
                payload = json.loads(row["verdict_payload"])
            except (json.JSONDecodeError, TypeError) as exc:
                raise ChainStoreError(
                    f"检查点载荷格式非法（case_key={case_key}）：{exc}",
                    "CHAIN_STORE_PAYLOAD_INVALID",
                ) from exc
            step = _step_from_payload(payload)
            resumed[step.element] = step
        return resumed

    def clear_checkpoints(self, case_key: str, rule_version: str) -> int:
        """清掉这条病例在这个口径版本下的检查点（重跑前用）。"""

        with self._lock:
            try:
                cursor = self._conn.execute(
                    """
                    DELETE FROM chain_checkpoint
                    WHERE case_key = ? AND rule_version = ?
                    """,
                    (str(case_key), str(rule_version)),
                )
                self._conn.commit()
            except sqlite3.Error as exc:
                raise ChainStoreError(
                    f"检查点清理失败（{self.path}）：{exc}", "CHAIN_STORE_WRITE_FAILED"
                ) from exc
        return int(cursor.rowcount or 0)

    # -- 候选与上报意图 -----------------------------------------------------

    def save_candidate(
        self,
        *,
        idempotency_key: str,
        case_key: str,
        rule_version: str,
        verdict: str,
        basis_ref: str,
        payload: str = "",
    ) -> bool:
        """落一条候选结论。

        返回 ``True`` = 本次**新落**了一条；``False`` = 已存在（复用，不重复落）。
        """

        with self._lock:
            try:
                cursor = self._conn.execute(
                    """
                    INSERT INTO chain_candidate (
                        idempotency_key, case_key, rule_version,
                        verdict, basis_ref, payload, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(idempotency_key) DO NOTHING
                    """,
                    (
                        str(idempotency_key),
                        str(case_key),
                        str(rule_version),
                        str(verdict),
                        str(basis_ref),
                        str(payload),
                        _now(),
                    ),
                )
                self._conn.commit()
            except sqlite3.Error as exc:
                raise ChainStoreError(
                    f"候选写入失败（{self.path}）：{exc}", "CHAIN_STORE_WRITE_FAILED"
                ) from exc
        return cursor.rowcount > 0

    def candidate_count(self) -> int:
        """候选表行数（对账口径：同一份标本只应有一条）。"""

        with self._lock:
            try:
                cursor = self._conn.execute("SELECT COUNT(*) AS n FROM chain_candidate")
                row = cursor.fetchone()
            except sqlite3.Error as exc:
                raise ChainStoreError(
                    f"候选计数失败（{self.path}）：{exc}", "CHAIN_STORE_READ_FAILED"
                ) from exc
        return int(row["n"]) if row is not None else 0

    def save_report_intent(
        self,
        *,
        idempotency_key: str,
        case_key: str,
        rule_version: str,
        detail: str = "",
    ) -> bool:
        """登记一条**上报意图**（不是已上报）。

        返回 ``True`` = 本次新登记；``False`` = 已登记过（复用，不重复登记）。
        """

        stamp = _now()
        with self._lock:
            try:
                cursor = self._conn.execute(
                    """
                    INSERT INTO chain_report_intent (
                        idempotency_key, case_key, rule_version,
                        status, receipt, detail, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, '', ?, ?, ?)
                    ON CONFLICT(idempotency_key) DO NOTHING
                    """,
                    (
                        str(idempotency_key),
                        str(case_key),
                        str(rule_version),
                        REPORT_INTENT_STATUS_PENDING,
                        str(detail),
                        stamp,
                        stamp,
                    ),
                )
                self._conn.commit()
            except sqlite3.Error as exc:
                raise ChainStoreError(
                    f"上报意图写入失败（{self.path}）：{exc}", "CHAIN_STORE_WRITE_FAILED"
                ) from exc
        return cursor.rowcount > 0

    def report_intent_count(self) -> int:
        """上报意图表行数（对账口径：同一份标本只应有一条意向）。"""

        with self._lock:
            try:
                cursor = self._conn.execute(
                    "SELECT COUNT(*) AS n FROM chain_report_intent"
                )
                row = cursor.fetchone()
            except sqlite3.Error as exc:
                raise ChainStoreError(
                    f"上报意图计数失败（{self.path}）：{exc}", "CHAIN_STORE_READ_FAILED"
                ) from exc
        return int(row["n"]) if row is not None else 0

    def report_intents(self) -> tuple[dict[str, Any], ...]:
        """上报意图全表（供 doctor 自检与对账）。"""

        with self._lock:
            try:
                cursor = self._conn.execute(
                    "SELECT * FROM chain_report_intent ORDER BY id ASC"
                )
                rows = cursor.fetchall()
            except sqlite3.Error as exc:
                raise ChainStoreError(
                    f"上报意图读取失败（{self.path}）：{exc}", "CHAIN_STORE_READ_FAILED"
                ) from exc
        return tuple(dict(row) for row in rows)

    # -- 生命周期 -----------------------------------------------------------

    def close(self) -> None:
        """关连接（进程退出 / 测试收尾用）。"""

        with self._lock:
            try:
                self._conn.close()
            except sqlite3.Error:  # pragma: no cover - 关闭失败不影响数据
                pass

    def __enter__(self) -> "ChainStore":
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()


def iter_checkpoints(steps: Iterable[ChainStep]) -> list[dict[str, Any]]:
    """把一组步骤展开成可落库的检查点载荷（测试与导出用）。"""

    return [_step_payload(step) for step in steps]
