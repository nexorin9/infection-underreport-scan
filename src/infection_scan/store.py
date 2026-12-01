"""常驻服务的状态落地处：SQLite 存储层（**不引 ORM**）。

**这一层解决什么**：常驻服务要在「进程重启后」还知道

* 哪些候选已经判过、医师确认到哪一步了（**候选台账**）；
* 每一步当时是怎么判的、依据哪一条款、读了哪几张表（**步骤账 · 只增不改**）；
* 哪些标本已经算过、不能重复计数（**幂等键表**）；
* 现在用的是哪一版院内口径（**口径版本表**）；
* 上报写回拿到哪个回执号、失败了几次（**回执表**）；
* 谁在什么时候对哪条候选做了什么（**审计表**）。

六张表 = 六件事，不做「一张大表 + JSON 兜底」：

===================================  ==================================  ==============================
表                                   管什么                                唯一性
===================================  ==================================  ==============================
``candidates``                       候选台账：一条候选的当前状态          幂等键唯一
``verdict_steps``                    步骤账：**只增不改**的判定留痕        无（追加语义）
``idempotency_keys``                 幂等键：同一份标本只算一次            幂等键唯一
``rule_versions``                    口径版本：版本进幂等键                版本号唯一
``reports``                          回执：写回请求 / 回执号 / 重试次数     幂等键唯一
``audit_log``                        审计：谁在什么时候做了什么            无（追加语义）
===================================  ==================================  ==============================

**分区**：候选与步骤账都带 ``period``（监测月份 ``YYYY-MM``）与 ``period_key``
（``年*100 + 月``）。分区用「列 + 索引」实现——SQLite 没有原生分区表，
而月度台账的查询模式就是「按 (年, 月) 取区间」。``period_key`` 是数值列，
跨年的 12 个月窗口（``2025-07`` … ``2026-06``）用字符串比较会漏，
用数值区间才查得全。

**并发**：一个进程一个连接（``check_same_thread=False`` + 内部锁），
但**多个连接指向同一个库文件**也是常态（常驻服务 + CLI 运维通道同时在跑）。
所以：

* ``journal_mode=WAL`` —— 读写不互相阻塞；
* ``busy_timeout``（默认 5 秒）—— 撞上写锁时**等**，而不是直接抛
  ``database is locked``；
* 写操作一律 ``BEGIN IMMEDIATE`` —— 避免「先读后写」的事务升级死锁
  （这是 SQLite 并发最常见的 ``database is locked`` 来源）。

**脱敏纪律**：病例主键只接受**脱敏形态**（``HMAC(住院号)#住院次数``，
16 位十六进制 + ``#`` + 次数），形态不对直接拒收——库里躺着的
「原始住院号 + 姓名」是事后没法补救的泄漏。复用
:func:`infection_scan.chain.steps.assert_desensitized_case_key`，
不在这里另写一套正则。

**与判定链内存储的关系**：``chain/persist.py`` 的 :class:`ChainStore` 管的是
「**这一次判定链运行**的临时状态」（幂等键、检查点、候选意向），跑完就完；
本模块管的是「**服务长期状态**」（台账、步骤账、口径版本、回执、审计）。
两者表名不同、生命周期不同，不互相替代。

**上报意向 vs 回执**：这两件事容易混，本层只管**回执**。
上报意向（还没写回、等人工确认的那条）在 ``chain/persist.py`` 的
``chain_report_intent`` 表与 ``confirm/gate.py`` 的 :class:`ReportIntent` 里，
**不再另造一张**。本层的 ``reports`` 表记的是**写回尝试的结果**：
状态取确认门同一套词表（``pending`` 待写回 / 待重投、``reported`` 已拿到回执、
``withdrawn`` 已撤回），另加 ``failed``（写回失败且已记下错误码与重试次数），
见 :data:`REPORT_STATUSES`。
"""

from __future__ import annotations

import datetime as dt
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from .chain.steps import assert_desensitized_case_key
from .confirm.state_machine import CANDIDATE_STATUSES, INTENT_STATUSES
from .diff.report import parse_period, shift_period
from .migrations import (
    MigrationError,
    apply_migrations,
    current_version,
    discover_migrations,
    schema_snapshot,
)

__all__ = [
    "REPORT_STATUSES",
    "STORE_ERROR_CODES",
    "Store",
    "StoreError",
    "month_span",
    "open_store",
    "period_key",
    "store_from_config",
]


# ---------------------------------------------------------------------------
# 稳定错误码
# ---------------------------------------------------------------------------

STORE_ERROR_CODES: dict[str, str] = {
    "STORE_DB_PATH_INVALID": "状态库路径非法",
    "STORE_DB_CONNECT_FAILED": "状态库连接失败",
    "STORE_DB_OPEN_FAILED": "状态库打开失败",
    "STORE_WRITE_FAILED": "状态库写入失败",
    "STORE_READ_FAILED": "状态库读取失败",
    "STORE_CONSTRAINT_VIOLATION": "违反状态库约束",
    "STORE_PAYLOAD_INVALID": "状态库载荷格式非法",
    "STORE_PERIOD_INVALID": "监测月份格式非法",
    "STORE_CASE_KEY_INVALID": "病例主键不是脱敏形态",
    "STORE_STATUS_INVALID": "状态值不在确认门词表内",
    "STORE_MIGRATION_FAILED": "状态库迁移失败",
    "STORE_NOT_FOUND": "状态库中查无此记录",
}


class StoreError(RuntimeError):
    """状态库错误（带稳定错误码 ``code``）。"""

    def __init__(self, message: str, code: str) -> None:
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------
# 监测月份（分区键）
# ---------------------------------------------------------------------------

#: 默认分区窗口长度（连续 12 个月）
DEFAULT_WINDOW_MONTHS = 12

#: **回执行**的状态词表：确认门的上报意图表三态（``pending`` 待写回 /
#: 待重投、``reported`` 已拿到回执、``withdrawn`` 已撤回）+ ``failed``
#: 写回失败且已记录错误码与重试次数。
#:
#: 候选行用 :data:`CANDIDATE_STATUSES`（七态里去掉 ``pending``——那是
#: **上报意向**的状态，不是候选的状态），回执行用本词表，两边不混用。
REPORT_STATUSES: tuple[str, ...] = (*INTENT_STATUSES, "failed")


def period_key(period: str) -> int:
    """监测月份 → 分区键（``2026-01`` → ``202601``）。

    空月份 → ``0``（表示「未归月」，不进任何月度分区）。
    格式非法 → 抛 :class:`StoreError`（``STORE_PERIOD_INVALID``）。
    """

    text = str(period or "").strip()
    if not text:
        return 0
    try:
        year, month = parse_period(text)
    except Exception as exc:  # ReportError(ValueError)
        raise StoreError(
            f"监测月份格式非法：{period!r}（应为 YYYY-MM）", "STORE_PERIOD_INVALID"
        ) from exc
    return year * 100 + month


def month_span(start_period: str, months: int = DEFAULT_WINDOW_MONTHS) -> tuple[str, ...]:
    """从起始月份往后取连续 ``months`` 个月（跨年正确）。

    ``month_span("2025-07", 12)`` → ``2025-07`` … ``2026-06``。
    """

    count = int(months)
    if count <= 0:
        raise StoreError(
            f"分区窗口长度非法：{months!r}（应为正整数）", "STORE_PERIOD_INVALID"
        )
    start = str(start_period or "").strip()
    if not start:
        raise StoreError(
            "分区窗口的起始监测月份为空", "STORE_PERIOD_INVALID"
        )
    try:
        span = [shift_period(start, offset) for offset in range(count)]
    except Exception as exc:
        raise StoreError(
            f"监测月份格式非法：{start_period!r}（应为 YYYY-MM）", "STORE_PERIOD_INVALID"
        ) from exc
    return tuple(span)


def _now() -> str:
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _join(values: Iterable[str]) -> str:
    """列表 → 落库用的分号串（空列表落空串，不落 ``"None"``）。"""

    return ";".join(str(item) for item in values if str(item) != "")


def _split(text: str) -> tuple[str, ...]:
    """分号串 → 列表（空串 → 空元组）。"""

    raw = str(text or "").strip()
    if not raw:
        return ()
    return tuple(item for item in raw.split(";") if item)


# ---------------------------------------------------------------------------
# 存储
# ---------------------------------------------------------------------------


class Store:
    """常驻服务状态库（标准库 ``sqlite3``，**不引 ORM**）。

    * WAL 模式 + ``foreign_keys=ON`` + ``busy_timeout``；
    * 迁移幂等：构造时默认把库迁到最新版本（``auto_migrate=True``）；
    * 写操作走 ``BEGIN IMMEDIATE``，并发下靠 ``busy_timeout`` 等而不是炸。
    """

    def __init__(
        self,
        path: str | Path,
        *,
        busy_timeout_ms: int = 5000,
        auto_migrate: bool = True,
    ) -> None:
        raw = str(path or "").strip()
        if not raw:
            raise StoreError("状态库路径为空", "STORE_DB_PATH_INVALID")
        self.path = raw
        self._busy_timeout_ms = int(busy_timeout_ms)
        self._lock = threading.RLock()
        self._ensure_parent_dir(raw)
        self._conn = self._connect(raw)
        self._configure()
        if auto_migrate:
            self.migrate()

    def _ensure_parent_dir(self, raw: str) -> None:
        """库文件所在目录不存在就建出来（内存库不建）。

        服务部署在院内机器上时 ``data/`` 目录常常还没有——直接建出来，
        免得服务起来第一件事就是 ``unable to open database file``。
        """

        if raw == ":memory:" or raw.startswith("file::memory:"):
            return
        parent = Path(raw).expanduser().parent
        if str(parent) in ("", "."):
            return
        try:
            parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise StoreError(
                f"状态库所在目录建不出来（{parent}）：{exc}", "STORE_DB_OPEN_FAILED"
            ) from exc

    # -- 连接与 pragma ------------------------------------------------------

    def _connect(self, raw: str) -> sqlite3.Connection:
        try:
            conn = sqlite3.connect(
                raw,
                check_same_thread=False,
                timeout=self._busy_timeout_ms / 1000.0,
                # autocommit：事务边界由我们自己用 BEGIN IMMEDIATE 显式声明，
                # 避免 sqlite3 的隐式事务在「先读后写」时升级死锁。
                isolation_level=None,
            )
        except sqlite3.Error as exc:
            raise StoreError(
                f"状态库连接失败（{raw}）：{exc}", "STORE_DB_CONNECT_FAILED"
            ) from exc
        conn.row_factory = sqlite3.Row
        return conn

    def _configure(self) -> None:
        """设 PRAGMA：WAL / foreign_keys / busy_timeout / synchronous。"""

        in_memory = self.path == ":memory:" or self.path.startswith("file::memory:")
        with self._lock:
            try:
                self._conn.execute(f"PRAGMA busy_timeout = {self._busy_timeout_ms}")
                self._conn.execute("PRAGMA foreign_keys = ON")
                self._conn.execute("PRAGMA synchronous = NORMAL")
            except sqlite3.Error as exc:
                raise StoreError(
                    f"状态库 PRAGMA 设置失败（{self.path}）：{exc}",
                    "STORE_DB_OPEN_FAILED",
                ) from exc
        if not in_memory:
            self._switch_to_wal()

    def _switch_to_wal(self, attempts: int = 6) -> None:
        """把库切到 WAL 模式（**并发建库时不能一撞就炸**）。

        **坑在哪**：``PRAGMA journal_mode = WAL`` 需要短暂独占，而它
        **不吃 ``busy_timeout``** —— 另一个连接正在读写时它会**立刻**回
        ``database is locked``。常驻服务与运维通道同时对一个**新库文件**
        首次建库就会撞上（一个连接刚把库切成 WAL，另一个连接正在切）。

        **怎么办**：① 先读当前模式（读模式不需要锁）—— 已经是 WAL 就**跳过**
        （同一个库文件被第二个连接打开时走的就是这条路）；② 真要切就**重试**
        （退避 50ms → 100ms → …），撞上的概率随库文件被打开的时间窗收敛。
        """

        for attempt in range(max(1, int(attempts))):
            try:
                current = str(
                    self._conn.execute("PRAGMA journal_mode").fetchone()[0]
                ).lower()
                if current == "wal":
                    return
                mode = str(
                    self._conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]
                ).lower()
                if mode != "wal":
                    raise StoreError(
                        f"状态库切 WAL 模式失败（当前模式 {mode}）",
                        "STORE_DB_OPEN_FAILED",
                    )
                return
            except sqlite3.Error as exc:
                message = str(exc).lower()
                if "locked" not in message or attempt >= max(1, int(attempts)) - 1:
                    raise StoreError(
                        f"状态库 PRAGMA 设置失败（{self.path}）：{exc}",
                        "STORE_DB_OPEN_FAILED",
                    ) from exc
                time.sleep(0.05 * (attempt + 1))

    # -- 只读属性（doctor 自检与测试用） -------------------------------------

    @property
    def journal_mode(self) -> str:
        """当前日志模式（文件库应为 ``wal``；内存库为 ``memory``）。"""

        with self._lock:
            row = self._conn.execute("PRAGMA journal_mode").fetchone()
        return str(row[0]) if row is not None else ""

    @property
    def foreign_keys_enabled(self) -> bool:
        """外键约束是否生效（``PRAGMA foreign_keys``）。"""

        with self._lock:
            row = self._conn.execute("PRAGMA foreign_keys").fetchone()
        return bool(row[0]) if row is not None else False

    @property
    def busy_timeout_ms(self) -> int:
        return self._busy_timeout_ms

    def schema_version(self) -> str:
        """当前库结构版本号（空库 → 空串）。"""

        with self._lock:
            return current_version(self._conn)

    def schema(self) -> tuple[tuple[str, str, str], ...]:
        """库结构快照（类型 + 对象名 + SQL）。"""

        with self._lock:
            return schema_snapshot(self._conn)

    # -- 迁移 ---------------------------------------------------------------

    def migrate(self, *, target_version: str | None = None) -> tuple[str, ...]:
        """把库迁到最新版本，返回**本次新执行**的版本号（幂等）。

        连跑两次 → 第二次返回空元组、表结构逐字不变。
        """

        with self._lock:
            try:
                return apply_migrations(self._conn, target_version=target_version)
            except MigrationError as exc:
                raise StoreError(
                    f"状态库迁移失败：{exc}", "STORE_MIGRATION_FAILED"
                ) from exc

    def migration_versions(self) -> tuple[str, ...]:
        """迁移脚本清单（``001_init`` 形态）。"""

        return tuple(item.describe() for item in discover_migrations())

    # -- 事务辅助 -----------------------------------------------------------

    def _write(self, action: Callable[[sqlite3.Connection], Any]) -> Any:
        """跑一个写事务（``BEGIN IMMEDIATE`` → ``COMMIT``）。

        写锁冲突时靠 ``busy_timeout`` 等；真等不到才抛
        ``STORE_WRITE_FAILED``（不静默吞掉）。
        """

        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
            except sqlite3.Error as exc:
                raise StoreError(
                    f"状态库写事务开启失败（{self.path}）：{exc}", "STORE_WRITE_FAILED"
                ) from exc
            try:
                result = action(self._conn)
            except sqlite3.Error as exc:
                try:
                    self._conn.execute("ROLLBACK")
                except sqlite3.Error:  # pragma: no cover - 回滚失败不掩盖原错
                    pass
                if "UNIQUE constraint failed" in str(exc) or "FOREIGN KEY" in str(exc):
                    raise StoreError(
                        f"状态库约束冲突（{self.path}）：{exc}",
                        "STORE_CONSTRAINT_VIOLATION",
                    ) from exc
                raise StoreError(
                    f"状态库写入失败（{self.path}）：{exc}", "STORE_WRITE_FAILED"
                ) from exc
            except Exception:
                try:
                    self._conn.execute("ROLLBACK")
                except sqlite3.Error:  # pragma: no cover
                    pass
                raise
            try:
                self._conn.execute("COMMIT")
            except sqlite3.Error as exc:
                raise StoreError(
                    f"状态库提交失败（{self.path}）：{exc}", "STORE_WRITE_FAILED"
                ) from exc
            return result

    def _read(self, action: Callable[[sqlite3.Connection], Any]) -> Any:
        with self._lock:
            try:
                return action(self._conn)
            except sqlite3.Error as exc:
                raise StoreError(
                    f"状态库读取失败（{self.path}）：{exc}", "STORE_READ_FAILED"
                ) from exc

    # -- 候选台账 -----------------------------------------------------------

    def save_candidate(self, record: Mapping[str, Any] | Any) -> bool:
        """登记一条漏报候选（**幂等**：同一幂等键只留一条）。

        ``record`` 可以是 :class:`infection_scan.confirm.gate.CandidateRecord`
        （有 ``to_json()``）或一个普通字典。

        返回 ``True`` = 本次新登记；``False`` = 已存在（复用，不重复登记）。
        """

        payload = _record_payload(record)
        case_key = str(payload.get("case_key") or "").strip()
        if not case_key:
            raise StoreError("候选缺病例主键", "STORE_PAYLOAD_INVALID")
        _assert_case_key(case_key)
        _assert_status(payload.get("status") or "draft", CANDIDATE_STATUSES, "候选")
        period = str(payload.get("period") or "").strip()
        key = period_key(period)
        stamp = _now()

        columns = {
            "case_key": case_key,
            "period": period,
            "period_key": key,
            "dept_code": str(payload.get("dept_code") or ""),
            "dept_name": str(payload.get("dept_name") or ""),
            "rule_version": str(payload.get("rule_version") or ""),
            "idempotency_key": str(payload.get("idempotency_key") or ""),
            "verdict": str(payload.get("verdict") or ""),
            "basis_ref": str(payload.get("basis_ref") or ""),
            "source_views": _join(payload.get("source_views") or ()),
            "missing_elements": _join(payload.get("missing_elements") or ()),
            "conflict_items": _join(payload.get("conflict_items") or ()),
            "status": str(payload.get("status") or "draft"),
            "confirmed_by": str(payload.get("confirmed_by") or ""),
            "confirmed_at": str(payload.get("confirmed_at") or ""),
            "reported_by": str(payload.get("reported_by") or ""),
            "reported_at": str(payload.get("reported_at") or ""),
            "receipt": str(payload.get("receipt") or ""),
            "rejected_reason": str(payload.get("rejected_reason") or ""),
            "withdrawn_reason": str(payload.get("withdrawn_reason") or ""),
            "returned_elements": _join(payload.get("returned_elements") or ()),
            "pathogen_names": _join(payload.get("pathogen_names") or ()),
            "detail": str(payload.get("detail") or ""),
            "payload": str(payload.get("payload") or ""),
            "created_at": stamp,
            "updated_at": stamp,
        }

        def _action(conn: sqlite3.Connection) -> bool:
            cursor = conn.execute(
                """
                INSERT INTO candidates (
                    case_key, period, period_key, dept_code, dept_name,
                    rule_version, idempotency_key, verdict, basis_ref,
                    source_views, missing_elements, conflict_items, status,
                    confirmed_by, confirmed_at, reported_by, reported_at,
                    receipt, rejected_reason, withdrawn_reason,
                    returned_elements, pathogen_names, detail, payload,
                    created_at, updated_at
                ) VALUES (
                    :case_key, :period, :period_key, :dept_code, :dept_name,
                    :rule_version, :idempotency_key, :verdict, :basis_ref,
                    :source_views, :missing_elements, :conflict_items, :status,
                    :confirmed_by, :confirmed_at, :reported_by, :reported_at,
                    :receipt, :rejected_reason, :withdrawn_reason,
                    :returned_elements, :pathogen_names, :detail, :payload,
                    :created_at, :updated_at
                )
                ON CONFLICT(idempotency_key) WHERE idempotency_key <> '' DO NOTHING
                """,
                columns,
            )
            return cursor.rowcount > 0

        return bool(self._write(_action))

    def update_candidate(self, case_key: str, **fields: Any) -> bool:
        """改候选行的状态类字段（**只允许白名单列**）。

        允许改的：状态、确认人 / 确认时间、上报人 / 上报时间、回执号、
        驳回 / 撤回理由、退回补录要素清单、结论、依据条款号、明细。
        不允许改的：病例主键、监测月份、幂等键、创建时间——**改了就是另一条记录**。
        """

        allowed = {
            "status",
            "confirmed_by",
            "confirmed_at",
            "reported_by",
            "reported_at",
            "receipt",
            "rejected_reason",
            "withdrawn_reason",
            "returned_elements",
            "verdict",
            "basis_ref",
            "source_views",
            "missing_elements",
            "conflict_items",
            "dept_code",
            "dept_name",
            "detail",
            "payload",
        }
        unknown = sorted(set(fields) - allowed)
        if unknown:
            raise StoreError(
                f"候选行不允许改这些列：{unknown}；可改列为 {sorted(allowed)}",
                "STORE_PAYLOAD_INVALID",
            )
        key = str(case_key or "").strip()
        if not key:
            raise StoreError("候选缺病例主键", "STORE_PAYLOAD_INVALID")
        _assert_case_key(key)
        if "status" in fields:
            _assert_status(fields["status"], CANDIDATE_STATUSES, "候选")
        if not fields:
            return False

        assignments: dict[str, Any] = {}
        for name, value in fields.items():
            if name in {"source_views", "missing_elements", "conflict_items", "returned_elements"}:
                assignments[name] = _join(value or ())
            else:
                assignments[name] = str(value)
        assignments["updated_at"] = _now()

        def _action(conn: sqlite3.Connection) -> bool:
            cursor = conn.execute(
                "UPDATE candidates SET "
                + ", ".join(f"{name} = :{name}" for name in assignments)
                + " WHERE case_key = :case_key",
                {**assignments, "case_key": key},
            )
            return cursor.rowcount > 0

        return bool(self._write(_action))

    def get_candidate(self, case_key: str) -> dict[str, Any] | None:
        """按病例主键取候选行（没有 → ``None``）。"""

        key = str(case_key or "").strip()
        rows = self._read(
            lambda conn: conn.execute(
                "SELECT * FROM candidates WHERE case_key = ? ORDER BY id ASC", (key,)
            ).fetchall()
        )
        if not rows:
            return None
        return _candidate_row(rows[-1])

    def list_candidates(
        self,
        *,
        period: str | None = None,
        dept_code: str | None = None,
        status: str | None = None,
        statuses: Iterable[str] | None = None,
        period_from: str | None = None,
        period_to: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[dict[str, Any], ...]:
        """按条件取候选（分页）。

        ``statuses`` —— **多个状态**的过滤（台账视图要「已确认 + 已上报」
        一起列；``status`` 只认一个值）。两者都给了 → 取交集（``status``
        必须是 ``statuses`` 里的一个）。
        """

        where: list[str] = []
        params: dict[str, Any] = {}
        if period:
            where.append("period_key = :period_key")
            params["period_key"] = period_key(period)
        if dept_code:
            where.append("dept_code = :dept_code")
            params["dept_code"] = str(dept_code)
        if status:
            where.append("status = :status")
            params["status"] = str(status)
        if statuses is not None:
            values = [str(item) for item in statuses if str(item)]
            if not values:
                return ()
            placeholders = ", ".join(f":status_{index}" for index in range(len(values)))
            where.append(f"status IN ({placeholders})")
            for index, value in enumerate(values):
                params[f"status_{index}"] = value
        if period_from:
            where.append("period_key >= :period_from")
            params["period_from"] = period_key(period_from)
        if period_to:
            where.append("period_key <= :period_to")
            params["period_to"] = period_key(period_to)
        clause = ("WHERE " + " AND ".join(where)) if where else ""
        params["limit"] = max(1, int(limit))
        params["offset"] = max(0, int(offset))
        rows = self._read(
            lambda conn: conn.execute(
                f"SELECT * FROM candidates {clause} "
                "ORDER BY period_key ASC, id ASC LIMIT :limit OFFSET :offset",
                params,
            ).fetchall()
        )
        return tuple(_candidate_row(row) for row in rows)

    def count_candidates(
        self,
        *,
        period: str | None = None,
        dept_code: str | None = None,
        status: str | None = None,
        statuses: Iterable[str] | None = None,
        period_from: str | None = None,
        period_to: str | None = None,
    ) -> int:
        """候选计数（与 :meth:`list_candidates` 同一套过滤条件）。"""

        where: list[str] = []
        params: dict[str, Any] = {}
        if period:
            where.append("period_key = :period_key")
            params["period_key"] = period_key(period)
        if dept_code:
            where.append("dept_code = :dept_code")
            params["dept_code"] = str(dept_code)
        if status:
            where.append("status = :status")
            params["status"] = str(status)
        if statuses is not None:
            values = [str(item) for item in statuses if str(item)]
            if not values:
                return 0
            placeholders = ", ".join(f":status_{index}" for index in range(len(values)))
            where.append(f"status IN ({placeholders})")
            for index, value in enumerate(values):
                params[f"status_{index}"] = value
        if period_from:
            where.append("period_key >= :period_from")
            params["period_from"] = period_key(period_from)
        if period_to:
            where.append("period_key <= :period_to")
            params["period_to"] = period_key(period_to)
        clause = ("WHERE " + " AND ".join(where)) if where else ""
        row = self._read(
            lambda conn: conn.execute(
                f"SELECT COUNT(*) AS n FROM candidates {clause}", params
            ).fetchone()
        )
        return int(row["n"]) if row is not None else 0

    def candidate_facets(self) -> dict[str, tuple[tuple[str, str], ...], ...]:
        """台账里出现过的筛选取值面（科室 / 监测月份）。

        界面上的「科室」「监测月份」下拉**不能写死**：写死的清单一旦与院内
        科室设置对不上，筛选就会把候选藏起来（看起来像「没有漏报」）。
        这里从台账里读实际出现过的取值，读不到就返回空 —— 界面据此显示
        「全部」，而不是给一份对不上的假清单。

        科室按 ``dept_code`` 去重（同名不同码是两条候选，不能并成一条），
        同码不同名取**字典序最小**的名字（台账里先落的那条为准）。
        """

        rows = self._read(
            lambda conn: conn.execute(
                "SELECT dept_code, dept_name, period FROM candidates"
            ).fetchall()
        )
        depts: dict[str, str] = {}
        periods: set[str] = set()
        for row in rows:
            code = str(row["dept_code"] or "")
            name = str(row["dept_name"] or "")
            period = str(row["period"] or "")
            if period:
                periods.add(period)
            if not code:
                continue
            if code not in depts or (name and name < depts[code]):
                depts[code] = name
        return {
            "depts": tuple(sorted(depts.items(), key=lambda item: (item[1], item[0]))),
            "periods": tuple(sorted(periods)),
        }

    def candidates_in_window(
        self, start_period: str, months: int = DEFAULT_WINDOW_MONTHS
    ) -> tuple[dict[str, Any], ...]:
        """取连续 ``months`` 个月的候选（跨年窗口也算得全）。

        窗口内某个月没有候选时**不补空行**——补了会让「该月一条都没有」
        和「该月没查过」在报表上长得一样。
        """

        span = month_span(start_period, months)
        low = period_key(span[0])
        high = period_key(span[-1])
        rows = self._read(
            lambda conn: conn.execute(
                "SELECT * FROM candidates WHERE period_key BETWEEN ? AND ? "
                "ORDER BY period_key ASC, id ASC",
                (low, high),
            ).fetchall()
        )
        return tuple(_candidate_row(row) for row in rows)

    # -- 步骤账（只增不改） -------------------------------------------------

    def append_verdict_step(self, entry: Mapping[str, Any] | Any) -> int:
        """追加一行步骤账，返回该行 id。

        **只增不改**：本表没有 UPDATE / DELETE 的入口——同键重跑就追加新行
        （``revision`` 递增），历史那几行一个字节都不动。
        """

        payload = _record_payload(entry)
        case_key = str(payload.get("case_key") or "").strip()
        if not case_key:
            raise StoreError("步骤账缺病例主键", "STORE_PAYLOAD_INVALID")
        _assert_case_key(case_key)
        period = str(payload.get("period") or "").strip()
        stamp = _now()
        revision = int(payload.get("revision") or 1)
        if revision <= 0:
            revision = 1
        columns = {
            "case_key": case_key,
            "period": period,
            "period_key": period_key(period),
            "element": str(payload.get("element") or ""),
            "verdict": str(payload.get("verdict") or ""),
            "basis_ref": str(payload.get("basis_ref") or ""),
            "source_views": _join(payload.get("source_views") or ()),
            "duration_ms": float(payload.get("duration_ms") or 0.0),
            "error": str(payload.get("error") or ""),
            "rule_id": str(payload.get("rule_id") or ""),
            "rule_version": str(payload.get("rule_version") or ""),
            "step_number": int(payload.get("step_number") or 0),
            "status": str(payload.get("status") or "completed"),
            "revision": revision,
            "payload": str(payload.get("payload") or ""),
            "created_at": str(payload.get("created_at") or stamp),
            "updated_at": stamp,
        }

        def _action(conn: sqlite3.Connection) -> int:
            cursor = conn.execute(
                """
                INSERT INTO verdict_steps (
                    case_key, period, period_key, element, verdict, basis_ref,
                    source_views, duration_ms, error, rule_id, rule_version,
                    step_number, status, revision, payload, created_at, updated_at
                ) VALUES (
                    :case_key, :period, :period_key, :element, :verdict, :basis_ref,
                    :source_views, :duration_ms, :error, :rule_id, :rule_version,
                    :step_number, :status, :revision, :payload, :created_at, :updated_at
                )
                """,
                columns,
            )
            return int(cursor.lastrowid or 0)

        return int(self._write(_action))

    def verdict_steps_for(
        self, case_key: str, *, rule_version: str | None = None
    ) -> tuple[dict[str, Any], ...]:
        """取某病例的步骤账（按写入顺序）。"""

        key = str(case_key or "").strip()
        if rule_version:
            rows = self._read(
                lambda conn: conn.execute(
                    "SELECT * FROM verdict_steps WHERE case_key = ? AND rule_version = ? "
                    "ORDER BY id ASC",
                    (key, str(rule_version)),
                ).fetchall()
            )
        else:
            rows = self._read(
                lambda conn: conn.execute(
                    "SELECT * FROM verdict_steps WHERE case_key = ? ORDER BY id ASC",
                    (key,),
                ).fetchall()
            )
        return tuple(_step_row(row) for row in rows)

    def verdict_steps_in_window(
        self, start_period: str, months: int = DEFAULT_WINDOW_MONTHS
    ) -> tuple[dict[str, Any], ...]:
        """取连续 ``months`` 个月的步骤账（跨年窗口也算得全）。"""

        span = month_span(start_period, months)
        low = period_key(span[0])
        high = period_key(span[-1])
        rows = self._read(
            lambda conn: conn.execute(
                "SELECT * FROM verdict_steps WHERE period_key BETWEEN ? AND ? "
                "ORDER BY period_key ASC, id ASC",
                (low, high),
            ).fetchall()
        )
        return tuple(_step_row(row) for row in rows)

    def count_verdict_steps(self) -> int:
        """步骤账总行数。"""

        row = self._read(
            lambda conn: conn.execute("SELECT COUNT(*) AS n FROM verdict_steps").fetchone()
        )
        return int(row["n"]) if row is not None else 0

    # -- 幂等键 -------------------------------------------------------------

    def claim_idempotency(
        self,
        key: str,
        *,
        scope: str,
        case_key: str = "",
        period: str = "",
        rule_version: str = "",
        payload_hash: str = "",
    ) -> tuple[bool, dict[str, Any] | None]:
        """认领一个幂等键，返回 ``(是否拿到钥匙, 既有那一行)``。

        * 拿到钥匙 → ``(True, None)``；
        * 已被别人认领（处理中 / 已完成）→ ``(False, 既有行)``——**不报冲突**，
          调用方按「已存在即复用」处理；
        * 上一轮**失败**留下的行 → **重新认领**（``(True, 既有行)``），失败可重投。

        唯一索引保证并发下不会出现第二行。
        """

        idempotency_key = str(key or "").strip()
        if not idempotency_key:
            raise StoreError("幂等键为空", "STORE_PAYLOAD_INVALID")
        stamp = _now()

        def _action(conn: sqlite3.Connection) -> tuple[bool, dict[str, Any] | None]:
            cursor = conn.execute(
                """
                INSERT INTO idempotency_keys (
                    idempotency_key, scope, case_key, period, period_key,
                    rule_version, payload_hash, status, result_payload, detail,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'claimed', '', '', ?, ?)
                ON CONFLICT(idempotency_key) DO NOTHING
                """,
                (
                    idempotency_key,
                    str(scope),
                    str(case_key),
                    str(period),
                    period_key(period),
                    str(rule_version),
                    str(payload_hash),
                    stamp,
                    stamp,
                ),
            )
            acquired = cursor.rowcount > 0
            row = conn.execute(
                "SELECT * FROM idempotency_keys WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            existing = dict(row) if row is not None else None
            if acquired:
                return True, existing
            if existing is not None and existing.get("status") == "failed":
                # 上一轮失败：钥匙还回去，允许重投。
                conn.execute(
                    "UPDATE idempotency_keys SET status = 'claimed', detail = '', "
                    "updated_at = ? WHERE idempotency_key = ?",
                    (stamp, idempotency_key),
                )
                row = conn.execute(
                    "SELECT * FROM idempotency_keys WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                return True, (dict(row) if row is not None else None)
            return False, existing

        return self._write(_action)

    def complete_idempotency(
        self, key: str, *, result_payload: str = "", detail: str = ""
    ) -> None:
        """把幂等键标成「处理完了」，并把结论载荷存下来（供下次复用）。"""

        idempotency_key = str(key or "").strip()
        if not idempotency_key:
            raise StoreError("幂等键为空", "STORE_PAYLOAD_INVALID")

        def _action(conn: sqlite3.Connection) -> None:
            conn.execute(
                "UPDATE idempotency_keys SET status = 'completed', result_payload = ?, "
                "detail = ?, updated_at = ? WHERE idempotency_key = ?",
                (str(result_payload), str(detail), _now(), idempotency_key),
            )

        self._write(_action)

    def fail_idempotency(self, key: str, *, detail: str = "") -> None:
        """把幂等键标成「失败、可重投」（**不删行**：留痕比删掉好查）。"""

        idempotency_key = str(key or "").strip()
        if not idempotency_key:
            raise StoreError("幂等键为空", "STORE_PAYLOAD_INVALID")

        def _action(conn: sqlite3.Connection) -> None:
            conn.execute(
                "UPDATE idempotency_keys SET status = 'failed', detail = ?, "
                "updated_at = ? WHERE idempotency_key = ?",
                (str(detail), _now(), idempotency_key),
            )

        self._write(_action)

    def idempotency_row(self, key: str) -> dict[str, Any] | None:
        """按幂等键取那一行（没有 → ``None``）。"""

        idempotency_key = str(key or "").strip()
        row = self._read(
            lambda conn: conn.execute(
                "SELECT * FROM idempotency_keys WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
        )
        return dict(row) if row is not None else None

    def count_idempotency(self) -> int:
        """幂等键表行数（对账口径：投递 N 份标本应有 N 行）。"""

        row = self._read(
            lambda conn: conn.execute(
                "SELECT COUNT(*) AS n FROM idempotency_keys"
            ).fetchone()
        )
        return int(row["n"]) if row is not None else 0

    # -- 口径版本 -----------------------------------------------------------

    def record_rule_version(
        self,
        version: str,
        *,
        rules_hash: str = "",
        rule_count: int = 0,
        source: str = "",
        note: str = "",
        activate: bool = True,
    ) -> bool:
        """登记一版院内口径（幂等：同一版本重复登记不报错）。

        ``activate=True`` 时把这一版设为**当前生效**版本（旧版本保留，
        历史结论按旧版本号查得回来）。
        """

        text = str(version or "").strip()
        if not text:
            raise StoreError("口径版本号为空", "STORE_PAYLOAD_INVALID")
        stamp = _now()

        def _action(conn: sqlite3.Connection) -> bool:
            cursor = conn.execute(
                """
                INSERT INTO rule_versions (
                    version, rules_hash, rule_count, source, note, is_active,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(version) DO UPDATE SET
                    rules_hash = excluded.rules_hash,
                    rule_count = excluded.rule_count,
                    source = excluded.source,
                    note = excluded.note,
                    updated_at = excluded.updated_at
                """,
                (
                    text,
                    str(rules_hash),
                    int(rule_count),
                    str(source),
                    str(note),
                    1 if activate else 0,
                    stamp,
                    stamp,
                ),
            )
            if activate:
                conn.execute(
                    "UPDATE rule_versions SET is_active = 0, updated_at = ? "
                    "WHERE version <> ?",
                    (stamp, text),
                )
                conn.execute(
                    "UPDATE rule_versions SET is_active = 1, updated_at = ? "
                    "WHERE version = ?",
                    (stamp, text),
                )
            return cursor.rowcount > 0

        return bool(self._write(_action))

    def rule_version_row(self, version: str) -> dict[str, Any] | None:
        text = str(version or "").strip()
        row = self._read(
            lambda conn: conn.execute(
                "SELECT * FROM rule_versions WHERE version = ?", (text,)
            ).fetchone()
        )
        return dict(row) if row is not None else None

    def active_rule_version(self) -> str:
        """当前生效的口径版本（没有 → 空串）。"""

        row = self._read(
            lambda conn: conn.execute(
                "SELECT version FROM rule_versions WHERE is_active = 1 ORDER BY id DESC LIMIT 1"
            ).fetchone()
        )
        return str(row["version"]) if row is not None else ""

    def rule_versions(self) -> tuple[dict[str, Any], ...]:
        """全部口径版本（按登记顺序）。"""

        rows = self._read(
            lambda conn: conn.execute(
                "SELECT * FROM rule_versions ORDER BY id ASC"
            ).fetchall()
        )
        return tuple(dict(row) for row in rows)

    # -- 回执表 -------------------------------------------------------------

    def save_report(
        self,
        *,
        idempotency_key: str,
        case_key: str = "",
        period: str = "",
        rule_version: str = "",
        status: str = "pending",
        receipt: str = "",
        detail: str = "",
        payload: str = "",
        reported_at: str = "",
        request_summary: str = "",
        response_summary: str = "",
        peer_error_code: str = "",
        retry_delays: str = "",
        last_attempt_at: str = "",
    ) -> bool:
        """登记一条上报写回记录（幂等：同一幂等键只留一条）。

        幂等键必须已在 ``idempotency_keys`` 里登记过——这是表上的外键约束
        （``foreign_keys=ON`` 时生效）：没登记就写不进来。

        回执台账的六件套（任务 id 41）：``receipt``（回执号）、``reported_at``
        （上报时刻）、``request_summary``（请求体摘要）、``response_summary``
        （响应体摘要）、``error_code``（本地稳定错误码）、
        ``peer_error_code``（对端业务错误码原样留档）。
        """

        key = str(idempotency_key or "").strip()
        if not key:
            raise StoreError("回执缺幂等键", "STORE_PAYLOAD_INVALID")
        _assert_status(status, REPORT_STATUSES, "回执")
        stamp = _now()

        def _action(conn: sqlite3.Connection) -> bool:
            cursor = conn.execute(
                """
                INSERT INTO reports (
                    idempotency_key, case_key, period, period_key, rule_version,
                    status, receipt, attempts, error_code, detail, payload,
                    created_at, updated_at,
                    reported_at, request_summary, response_summary,
                    peer_error_code, retry_delays, last_attempt_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(idempotency_key) DO NOTHING
                """,
                (
                    key,
                    str(case_key),
                    str(period),
                    period_key(period),
                    str(rule_version),
                    str(status),
                    str(receipt),
                    str(detail),
                    str(payload),
                    stamp,
                    stamp,
                    str(reported_at),
                    str(request_summary),
                    str(response_summary),
                    str(peer_error_code),
                    str(retry_delays),
                    str(last_attempt_at),
                ),
            )
            return cursor.rowcount > 0

        return bool(self._write(_action))

    def ensure_report(
        self,
        *,
        idempotency_key: str,
        case_key: str = "",
        period: str = "",
        rule_version: str = "",
        status: str = "pending",
        scope: str = "report",
    ) -> bool:
        """登记或复用一条回执行 —— **同一幂等键永远只有一条**。

        **双保险**：① ``reports.idempotency_key`` 上的唯一索引兜底（并发下
        撞键不会插出第二行）；② 写前先查一次（:meth:`report_row`），
        已存在就**复用**那一行而不是再插一条。同幂等键重投 →
        回执台账里仍然只有一条记录（任务 id 41 的验收项）。

        返回 ``True`` 表示这是**新建**的行，``False`` 表示复用既有行。
        """

        key = str(idempotency_key or "").strip()
        if not key:
            raise StoreError("回执缺幂等键", "STORE_PAYLOAD_INVALID")
        _assert_status(status, REPORT_STATUSES, "回执")

        # 外键要求幂等键先在幂等键表里登记；没有就登记一条（scope=report）。
        claimed, _existing = self.claim_idempotency(
            key,
            scope=scope,
            case_key=case_key,
            period=period,
            rule_version=rule_version,
        )
        if not claimed and self.idempotency_row(key) is None:
            raise StoreError("幂等键登记失败", "STORE_WRITE_FAILED")

        # 写前检查：同一幂等键已有回执行 → 复用，不产生第二条。
        if self.report_row(key) is not None:
            return False
        return self.save_report(
            idempotency_key=key,
            case_key=case_key,
            period=period,
            rule_version=rule_version,
            status=status,
        )

    def update_report(
        self,
        idempotency_key: str,
        *,
        status: str | None = None,
        receipt: str | None = None,
        detail: str | None = None,
        attempts: int | None = None,
        error_code: str | None = None,
        reported_at: str | None = None,
        request_summary: str | None = None,
        response_summary: str | None = None,
        peer_error_code: str | None = None,
        retry_delays: str | None = None,
        last_attempt_at: str | None = None,
    ) -> bool:
        """更新回执行（状态 / 回执号 / 重试次数 / 错误码 / 台账六件套）。"""

        key = str(idempotency_key or "").strip()
        if not key:
            raise StoreError("回执缺幂等键", "STORE_PAYLOAD_INVALID")
        fields: dict[str, Any] = {}
        if status is not None:
            fields["status"] = _assert_status(status, REPORT_STATUSES, "回执")
        if receipt is not None:
            fields["receipt"] = str(receipt)
        if detail is not None:
            fields["detail"] = str(detail)
        if attempts is not None:
            fields["attempts"] = int(attempts)
        if error_code is not None:
            fields["error_code"] = str(error_code)
        if reported_at is not None:
            fields["reported_at"] = str(reported_at)
        if request_summary is not None:
            fields["request_summary"] = str(request_summary)
        if response_summary is not None:
            fields["response_summary"] = str(response_summary)
        if peer_error_code is not None:
            fields["peer_error_code"] = str(peer_error_code)
        if retry_delays is not None:
            fields["retry_delays"] = str(retry_delays)
        if last_attempt_at is not None:
            fields["last_attempt_at"] = str(last_attempt_at)
        if not fields:
            return False
        fields["updated_at"] = _now()

        def _action(conn: sqlite3.Connection) -> bool:
            cursor = conn.execute(
                "UPDATE reports SET "
                + ", ".join(f"{name} = :{name}" for name in fields)
                + " WHERE idempotency_key = :idempotency_key",
                {**fields, "idempotency_key": key},
            )
            return cursor.rowcount > 0

        return bool(self._write(_action))

    def report_row(self, idempotency_key: str) -> dict[str, Any] | None:
        key = str(idempotency_key or "").strip()
        row = self._read(
            lambda conn: conn.execute(
                "SELECT * FROM reports WHERE idempotency_key = ?", (key,)
            ).fetchone()
        )
        return dict(row) if row is not None else None

    def reports_for(
        self, *, period: str | None = None, status: str | None = None
    ) -> tuple[dict[str, Any], ...]:
        """按月份 / 状态取回执行。"""

        where: list[str] = []
        params: dict[str, Any] = {}
        if period:
            where.append("period_key = :period_key")
            params["period_key"] = period_key(period)
        if status:
            where.append("status = :status")
            params["status"] = str(status)
        clause = ("WHERE " + " AND ".join(where)) if where else ""
        rows = self._read(
            lambda conn: conn.execute(
                f"SELECT * FROM reports {clause} ORDER BY id ASC", params
            ).fetchall()
        )
        return tuple(dict(row) for row in rows)

    def pending_write_backs(self) -> tuple[dict[str, Any], ...]:
        """**待重投**的写回（界面顶部告警区的数据源）。

        判据是「**还没拿到回执号**」：``receipt = ''`` 且状态落在
        ``pending`` / ``failed`` 两档 —— 也就是「登记了要报，但没报成」。
        已拿到回执号的行（``reported``）不在这里，它已经落进漏报率的分母。

        左连 ``candidates`` 取科室与结论 —— **只取脱敏字段**，
        姓名 / 床号 / 身份证一律不落库。
        """

        rows = self._read(
            lambda conn: conn.execute(
                """
                SELECT r.id, r.idempotency_key, r.case_key, r.period,
                       r.rule_version, r.status, r.receipt, r.attempts,
                       r.error_code, r.detail, r.reported_at,
                       r.request_summary, r.response_summary,
                       r.peer_error_code, r.retry_delays,
                       r.last_attempt_at, r.created_at, r.updated_at,
                       c.dept_code, c.dept_name, c.verdict, c.basis_ref
                FROM reports AS r
                LEFT JOIN candidates AS c ON c.idempotency_key = r.idempotency_key
                WHERE r.receipt = '' AND r.status IN ('pending', 'failed')
                ORDER BY r.updated_at DESC, r.id ASC
                """
            ).fetchall()
        )
        return tuple(dict(row) for row in rows)

    # -- 审计表 -------------------------------------------------------------

    def append_audit(
        self,
        *,
        action: str,
        case_key: str = "",
        actor: str = "",
        subject: str = "",
        from_status: str = "",
        to_status: str = "",
        reason: str = "",
        detail: str = "",
    ) -> int:
        """追加一条审计（**只增不改**），返回该行 id。"""

        what = str(action or "").strip()
        if not what:
            raise StoreError("审计缺动作名", "STORE_PAYLOAD_INVALID")
        key = str(case_key or "").strip()
        if key:
            _assert_case_key(key)
        stamp = _now()

        def _action(conn: sqlite3.Connection) -> int:
            cursor = conn.execute(
                """
                INSERT INTO audit_log (
                    case_key, actor, action, subject, from_status, to_status,
                    reason, detail, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    key,
                    str(actor),
                    what,
                    str(subject),
                    str(from_status),
                    str(to_status),
                    str(reason),
                    str(detail),
                    stamp,
                    stamp,
                ),
            )
            return int(cursor.lastrowid or 0)

        return int(self._write(_action))

    def audit_for(
        self, case_key: str | None = None, *, action: str | None = None
    ) -> tuple[dict[str, Any], ...]:
        """按病例 / 动作取审计（按写入顺序）。"""

        where: list[str] = []
        params: dict[str, Any] = {}
        if case_key:
            where.append("case_key = :case_key")
            params["case_key"] = str(case_key)
        if action:
            where.append("action = :action")
            params["action"] = str(action)
        clause = ("WHERE " + " AND ".join(where)) if where else ""
        rows = self._read(
            lambda conn: conn.execute(
                f"SELECT * FROM audit_log {clause} ORDER BY id ASC", params
            ).fetchall()
        )
        return tuple(dict(row) for row in rows)

    # -- 生命周期 -----------------------------------------------------------

    def close(self) -> None:
        """关连接（进程退出 / 测试收尾用）。"""

        with self._lock:
            try:
                self._conn.close()
            except sqlite3.Error:  # pragma: no cover - 关闭失败不影响数据
                pass

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()


# ---------------------------------------------------------------------------
# 载荷与行的归一
# ---------------------------------------------------------------------------


def _record_payload(record: Mapping[str, Any] | Any) -> dict[str, Any]:
    """把候选记录 / 步骤条目摊平成字典。

    支持三种来源：:class:`confirm.gate.CandidateRecord`（有 ``to_json()``）、
    :class:`chain.steps.StepEntry`（有 ``to_json()``）、普通字典。
    """

    if isinstance(record, Mapping):
        return {str(key): value for key, value in record.items()}
    to_json = getattr(record, "to_json", None)
    if callable(to_json):
        payload = to_json()
        if isinstance(payload, Mapping):
            return {str(key): value for key, value in payload.items()}
    raise StoreError(
        f"无法把 {type(record).__name__} 摊平成候选/步骤载荷", "STORE_PAYLOAD_INVALID"
    )


def _assert_case_key(case_key: str) -> None:
    """病例主键必须是脱敏形态（HMAC 派生 + 住院次数）。"""

    try:
        assert_desensitized_case_key(case_key)
    except Exception as exc:
        raise StoreError(
            f"病例主键不是脱敏形态：{case_key!r}；状态库只接受 "
            f"<16 位十六进制>#<住院次数>（不含姓名 / 床号 / 身份证 / 原始住院号）",
            "STORE_CASE_KEY_INVALID",
        ) from exc


def _assert_status(value: Any, vocabulary: Iterable[str], subject: str) -> str:
    """状态值必须在词表内（**不静默归到别的状态**）。

    状态词表直接复用确认门（``confirm/state_machine.py``）的那一套，
    不在本模块另立一份——两处词表各写各的，迟早会把 ``pending``
    写进候选行（它其实是上报意向的状态，不是候选的状态）。
    """

    text = str(value or "").strip()
    allowed = tuple(vocabulary)
    if text not in allowed:
        raise StoreError(
            f"{subject}状态取值非法：{value!r} 不在词表 {list(allowed)} 内",
            "STORE_STATUS_INVALID",
        )
    return text


def _candidate_row(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    data["source_views"] = _split(data.get("source_views", ""))
    data["missing_elements"] = _split(data.get("missing_elements", ""))
    data["conflict_items"] = _split(data.get("conflict_items", ""))
    data["returned_elements"] = _split(data.get("returned_elements", ""))
    # 病原体名称（周报的科室感染谱按它统计分布；老库没这列时读出来是空列表）
    data["pathogen_names"] = _split(data.get("pathogen_names", ""))
    return data


def _step_row(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    data["source_views"] = _split(data.get("source_views", ""))
    return data


def open_store(
    path: str | Path,
    *,
    busy_timeout_ms: int = 5000,
    auto_migrate: bool = True,
) -> Store:
    """开一个状态库（便捷函数）。"""

    return Store(
        path, busy_timeout_ms=busy_timeout_ms, auto_migrate=auto_migrate
    )


def store_from_config(config: Any, **kwargs: Any) -> Store:
    """按 :class:`infection_scan.config.Config` 开状态库（路径取自环境变量）。"""

    path = getattr(config, "infection_scan_db", "") or ""
    return Store(path, **kwargs)
