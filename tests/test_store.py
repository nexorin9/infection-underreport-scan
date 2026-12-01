"""状态库（SQLite 存储层）的验收。

**这一层在钉什么**：常驻服务的状态全靠这一层落地，钉不住就会出四类事故：

1. **迁移不幂等** —— 服务重启一次就炸一次，或者表结构悄悄变了两份；
2. **幂等键不唯一** —— 同一份标本投递两次，候选台账里躺两条，
   漏报率的分母就错了；
3. **并发写炸库** —— 常驻服务与 CLI 运维通道同时写同一个库文件，
   报 ``database is locked``，服务直接挂；
4. **分区查询算不准** —— 跨年的 12 个月窗口少算月份，周报的分月数据对不上。

另外还钉一条**脱敏硬线**：状态库里只允许出现脱敏形态的病例主键
（``HMAC(住院号)#住院次数``）——原始住院号 + 姓名躺进库里，事后没法补救。
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

import pytest

from infection_scan.confirm.gate import CandidateRecord
from infection_scan.migrations import (
    MigrationError,
    apply_migrations,
    current_version,
    discover_migrations,
    schema_snapshot,
)
from infection_scan.store import (
    Store,
    StoreError,
    month_span,
    period_key,
)

# 合法的脱敏病例主键（HMAC 派生形态）
CASE_A = "0123456789abcdef#1"
CASE_B = "fedcba9876543210#2"
CASE_C = "00112233445566aa#3"


@pytest.fixture()
def store(tmp_path: Path) -> Store:
    """开一个临时文件库（WAL 需要真文件，内存库没有 WAL）。"""

    instance = Store(tmp_path / "state.sqlite3")
    yield instance
    instance.close()


def _candidate(case_key: str, period: str, **overrides) -> dict:
    payload = {
        "case_key": case_key,
        "period": period,
        "rule_version": "v2",
        "idempotency_key": f"{case_key}|{period}|v2",
        "verdict": "missing",
        "basis_ref": "WS/T 312—2023 附录 A.2.2@v2",
        "dept_code": "0103",
        "dept_name": "呼吸内科",
        "missing_elements": ["体温"],
        "source_views": ["LIS_培养视图"],
        "status": "draft",
    }
    payload.update(overrides)
    return payload


# ---------------------------------------------------------------------------
# 迁移
# ---------------------------------------------------------------------------


def test_migration_is_idempotent(store: Store) -> None:
    """连跑两次迁移：第二次什么都不做，表结构逐字不变。"""

    before = store.schema()
    assert store.schema_version() == "004"

    applied = store.migrate()
    assert applied == ()  # 第二次没有新版本要执行

    after = store.schema()
    assert after == before


def test_store_creates_missing_parent_dir(tmp_path: Path) -> None:
    """库文件所在目录不存在就建出来——院内机器上 ``data/`` 常常还没有。"""

    target = tmp_path / "fresh" / "data" / "infection_scan.sqlite3"
    instance = Store(target)
    try:
        assert target.exists()
        assert instance.schema_version() == "004"
    finally:
        instance.close()


def test_migration_records_versions(store: Store) -> None:
    """版本登记表里能看到已执行版本，且迁移清单是版本化脚本。"""

    assert store.schema_version() == "004"
    assert store.migration_versions() == (
        "001_init",
        "002_ledger_scan_index",
        "003_outbound_retry",
        "004_ledger_pathogen",
    )


def test_raw_migration_sql_can_be_replayed(store: Store) -> None:
    """迁移脚本本身幂等：手工重放 ``001_init.sql`` 不炸、结构不变。"""

    before = store.schema()
    migration = next(
        item for item in discover_migrations() if item.version == "001"
    )
    with store._lock:  # noqa: SLF001 - 测试直接重放脚本
        store._conn.executescript(migration.sql)  # noqa: SLF001
    assert store.schema() == before


def test_new_migration_applies_on_top_of_older_one(tmp_path: Path) -> None:
    """版本化补齐：先迁到 001，再补 002 —— 结构补齐且不重跑 001。"""

    path = tmp_path / "staged.sqlite3"
    conn = sqlite3.connect(str(path), isolation_level=None)
    try:
        applied = apply_migrations(conn, target_version="001")
        assert applied == ("001",)
        assert current_version(conn) == "001"
        names_001 = {name for _, name, _ in schema_snapshot(conn)}
        assert "ix_candidates_status_created" not in names_001

        applied_2 = apply_migrations(conn)
        assert applied_2 == ("002", "003", "004")
        assert current_version(conn) == "004"
        names_002 = {name for _, name, _ in schema_snapshot(conn)}
        assert "ix_candidates_status_created" in names_002
        # 004 补齐候选台账的病原体名称列（周报的科室感染谱按它统计分布）
        candidate_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(candidates)").fetchall()
        }
        assert "pathogen_names" in candidate_cols
        # 003 补齐回执台账的写回留痕列（上报时刻 / 请求摘要 / 响应摘要 / 对端原码）
        report_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(reports)").fetchall()
        }
        assert {
            "reported_at",
            "request_summary",
            "response_summary",
            "peer_error_code",
            "retry_delays",
            "last_attempt_at",
        } <= report_cols
        # 重跑一次什么都没有
        assert apply_migrations(conn) == ()
    finally:
        conn.close()


def test_changed_migration_file_is_rejected(tmp_path: Path) -> None:
    """历史被改过就报错：已落库的版本不许改，要改发新版本。"""

    scripts = tmp_path / "migrations"
    scripts.mkdir()
    (scripts / "001_init.sql").write_text(
        "CREATE TABLE IF NOT EXISTS t (id INTEGER PRIMARY KEY);\n", encoding="utf-8"
    )
    conn = sqlite3.connect(str(tmp_path / "x.sqlite3"), isolation_level=None)
    try:
        apply_migrations(conn, base=tmp_path)
        (scripts / "001_init.sql").write_text(
            "CREATE TABLE IF NOT EXISTS t (id INTEGER PRIMARY KEY, extra TEXT);\n",
            encoding="utf-8",
        )
        with pytest.raises(MigrationError) as excinfo:
            apply_migrations(conn, base=tmp_path)
        assert excinfo.value.code == "MIGRATION_CHECKSUM_MISMATCH"
    finally:
        conn.close()


def test_missing_migration_dir_is_reported(tmp_path: Path) -> None:
    """迁移目录缺失要显式报错，不静默当成「没有要迁的」。"""

    with pytest.raises(MigrationError) as excinfo:
        discover_migrations(tmp_path / "nope")
    assert excinfo.value.code == "MIGRATION_DIR_MISSING"


# ---------------------------------------------------------------------------
# 连接 PRAGMA
# ---------------------------------------------------------------------------


def test_wal_mode_is_on(store: Store) -> None:
    """WAL 模式生效（读写不互相阻塞）。"""

    assert store.journal_mode == "wal"


def test_wal_sidecar_file_created(store: Store, tmp_path: Path) -> None:
    """库文件旁出现 WAL 附属文件（WAL 真的落盘了）。"""

    assert (tmp_path / "state.sqlite3-wal").exists()


def test_foreign_keys_pragmas_enabled(store: Store) -> None:
    """外键约束开启 —— 没登记过幂等键的回执写不进来。"""

    assert store.foreign_keys_enabled is True
    with pytest.raises(StoreError) as excinfo:
        store.save_report(
            idempotency_key="nobody-registered-this-key",
            case_key=CASE_A,
            period="2026-01",
        )
    assert excinfo.value.code == "STORE_CONSTRAINT_VIOLATION"


def test_busy_timeout_is_set(store: Store) -> None:
    """busy_timeout 有值（并发写撞上时等，而不是立刻炸）。"""

    assert store.busy_timeout_ms >= 1000
    row = store._read(  # noqa: SLF001 - 直接查 PRAGMA
        lambda conn: conn.execute("PRAGMA busy_timeout").fetchone()
    )
    assert int(row[0]) == store.busy_timeout_ms


# ---------------------------------------------------------------------------
# 幂等键：唯一索引 + 并发
# ---------------------------------------------------------------------------


def test_idempotency_key_claim_is_idempotent(store: Store) -> None:
    """同一幂等键认领两次：第二次拿不到钥匙，但复用既有那行（不报冲突）。"""

    acquired, row = store.claim_idempotency(
        "key-1", scope="scan", case_key=CASE_A, period="2026-01", rule_version="v2"
    )
    assert acquired is True
    assert row is not None and row["status"] == "claimed"

    acquired_2, row_2 = store.claim_idempotency(
        "key-1", scope="scan", case_key=CASE_A, period="2026-01", rule_version="v2"
    )
    assert acquired_2 is False
    assert row_2 is not None and row_2["idempotency_key"] == "key-1"
    assert store.count_idempotency() == 1


def test_failed_idempotency_key_can_be_reclaimed(store: Store) -> None:
    """失败留下的幂等键可重投（钥匙还回去）。"""

    store.claim_idempotency("key-fail", scope="scan", case_key=CASE_A)
    store.fail_idempotency("key-fail", detail="视图字段改名")
    acquired, row = store.claim_idempotency("key-fail", scope="scan", case_key=CASE_A)
    assert acquired is True
    assert row is not None and row["status"] == "claimed"
    assert store.count_idempotency() == 1


def test_idempotency_key_unique_under_concurrency(store: Store) -> None:
    """并发认领同一幂等键：库里只留一条，只有一个线程拿到钥匙。"""

    winners: list[bool] = []
    lock = threading.Lock()
    barrier = threading.Barrier(8)

    def _worker() -> None:
        barrier.wait()
        acquired, _ = store.claim_idempotency(
            "race-key", scope="scan", case_key=CASE_A, period="2026-01"
        )
        with lock:
            winners.append(acquired)

    threads = [threading.Thread(target=_worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sum(1 for item in winners if item) == 1
    assert store.count_idempotency() == 1


# ---------------------------------------------------------------------------
# 并发：多连接写同一个库文件
# ---------------------------------------------------------------------------


def test_concurrent_writes_from_multiple_connections(tmp_path: Path) -> None:
    """多个连接（服务 + 运维通道）同时写同一个库文件：不出现 database is locked。"""

    path = tmp_path / "shared.sqlite3"
    errors: list[str] = []
    lock = threading.Lock()
    barrier = threading.Barrier(6)

    def _worker(index: int) -> None:
        local = Store(path)
        try:
            barrier.wait()
            for step in range(10):
                local.claim_idempotency(
                    f"w{index}-s{step}",
                    scope="scan",
                    case_key=CASE_A,
                    period="2026-01",
                )
                local.append_verdict_step(
                    {
                        "case_key": CASE_A,
                        "period": "2026-01",
                        "element": "培养",
                        "verdict": "complete",
                        "basis_ref": "附录 A.2.2@v2",
                        "rule_version": "v2",
                    }
                )
        except sqlite3.Error as exc:  # pragma: no cover - 失败时才有
            with lock:
                errors.append(f"sqlite: {exc}")
        except StoreError as exc:  # pragma: no cover - 失败时才有
            with lock:
                errors.append(f"store: {exc}")
        finally:
            local.close()

    threads = [threading.Thread(target=_worker, args=(index,)) for index in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    checker = Store(path)
    try:
        assert checker.count_idempotency() == 60
        assert checker.count_verdict_steps() == 60
    finally:
        checker.close()


def test_concurrent_candidate_saves_keep_one_row(tmp_path: Path) -> None:
    """并发登记同一条候选：台账里只留一条（幂等键唯一索引兜底）。"""

    path = tmp_path / "candidates.sqlite3"
    errors: list[str] = []
    barrier = threading.Barrier(6)

    def _worker() -> None:
        local = Store(path)
        try:
            barrier.wait()
            for _ in range(5):
                local.save_candidate(_candidate(CASE_A, "2026-01"))
        except (sqlite3.Error, StoreError) as exc:  # pragma: no cover
            errors.append(str(exc))
        finally:
            local.close()

    threads = [threading.Thread(target=_worker) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    checker = Store(path)
    try:
        assert checker.count_candidates() == 1
    finally:
        checker.close()


def test_concurrent_first_open_of_same_db_file_does_not_deadlock(tmp_path: Path) -> None:
    """并发首次建库：多个连接同时打开同一个**新**库文件，不炸也不死锁。

    **坑在哪**：``PRAGMA journal_mode = WAL`` 需要短暂独占，而它**不吃
    ``busy_timeout``** —— 一个连接刚把库切成 WAL，另一个连接正在切时会拿到
    ``database is locked``。常驻服务与运维通道同时对一个新库首次启动就会撞上
    （撞上的那个连接直接挂掉，剩下的卡在 barrier 上，整轮测试死等）。

    **修法**：先读当前模式（读不需要锁），已是 WAL 就跳过；真要切就退避重试。
    """

    path = tmp_path / "first_open.sqlite3"
    errors: list[str] = []
    lock = threading.Lock()
    barrier = threading.Barrier(6)

    def _worker() -> None:
        try:
            local = Store(path)
        except BaseException as exc:  # noqa: BLE001 - 失败也要记下来
            with lock:
                errors.append(f"{type(exc).__name__}: {exc}")
            return
        try:
            barrier.wait(timeout=20)
        except threading.BrokenBarrierError as exc:
            with lock:
                errors.append(f"barrier: {exc}")
        finally:
            local.close()

    threads = [threading.Thread(target=_worker) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert not any(thread.is_alive() for thread in threads), "并发建库死锁了"
    assert errors == []
    checker = Store(path)
    try:
        assert checker.schema_version() == "004"
        assert checker.journal_mode == "wal"
    finally:
        checker.close()


def test_receipt_ledger_columns_are_present_after_migration(tmp_path: Path) -> None:
    """回执台账补齐写回留痕列（任务 id 41）：上报时刻 / 请求摘要 / 响应摘要 / 对端原码。"""

    store = Store(tmp_path / "ledger.sqlite3")
    try:
        columns = {row[1] for row in store._conn.execute("PRAGMA table_info(reports)")}
        assert {
            "receipt",
            "reported_at",
            "request_summary",
            "response_summary",
            "error_code",
            "peer_error_code",
            "attempts",
            "retry_delays",
            "last_attempt_at",
        } <= columns
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 候选台账
# ---------------------------------------------------------------------------


def test_candidate_registration_is_idempotent(store: Store) -> None:
    """同一幂等键重复登记候选：台账只留一条。"""

    assert store.save_candidate(_candidate(CASE_A, "2026-01")) is True
    assert store.save_candidate(_candidate(CASE_A, "2026-01")) is False
    assert store.count_candidates() == 1


def test_candidate_accepts_confirm_gate_record(store: Store) -> None:
    """能直接吃确认门的候选记录（不另造一套字段）。"""

    record = CandidateRecord(
        case_key=CASE_A,
        period="2026-01",
        rule_version="v2",
        idempotency_key=f"{CASE_A}|2026-01|v2",
        verdict="missing",
        basis_ref="附录 A.2.2@v2",
        missing_elements=("体温",),
    )
    assert store.save_candidate(record) is True
    row = store.get_candidate(CASE_A)
    assert row is not None
    assert row["status"] == "draft"
    assert row["missing_elements"] == ("体温",)
    assert row["period_key"] == 202601


def test_candidate_status_update(store: Store) -> None:
    """确认动作改状态，``updated_at`` 跟着走。"""

    store.save_candidate(_candidate(CASE_A, "2026-01"))
    assert store.update_candidate(
        CASE_A, status="confirmed", confirmed_by="院感医师-A", confirmed_at="2026-02-01 09:00:00"
    ) is True
    row = store.get_candidate(CASE_A)
    assert row is not None
    assert row["status"] == "confirmed"
    assert row["confirmed_by"] == "院感医师-A"
    assert row["updated_at"] >= row["created_at"]


def test_candidate_update_rejects_unknown_columns(store: Store) -> None:
    """监测月份 / 幂等键不许改 —— 改了就是另一条记录。"""

    store.save_candidate(_candidate(CASE_A, "2026-01"))
    for forbidden in ({"period": "2026-02"}, {"idempotency_key": "other-key"}):
        with pytest.raises(StoreError) as excinfo:
            store.update_candidate(CASE_A, **forbidden)
        assert excinfo.value.code == "STORE_PAYLOAD_INVALID"
    assert store.get_candidate(CASE_A)["period"] == "2026-01"


def test_candidate_rejects_non_desensitized_case_key(store: Store) -> None:
    """原始住院号 / 姓名形态的主键直接拒收，不落库。"""

    with pytest.raises(StoreError) as excinfo:
        store.save_candidate(_candidate("INPATIENT_NO_0001", "2026-01"))
    assert excinfo.value.code == "STORE_CASE_KEY_INVALID"
    assert store.count_candidates() == 0


def test_candidate_filter_and_pagination(store: Store) -> None:
    """按月份 / 科室 / 状态筛 + 分页。"""

    store.save_candidate(_candidate(CASE_A, "2026-01", dept_code="0103"))
    store.save_candidate(
        _candidate(CASE_B, "2026-02", dept_code="0204", status="confirmed")
    )
    store.save_candidate(_candidate(CASE_C, "2026-03", dept_code="0103"))

    assert store.count_candidates() == 3
    assert store.count_candidates(period="2026-02") == 1
    assert store.count_candidates(dept_code="0103") == 2
    assert store.count_candidates(status="confirmed") == 1

    page = store.list_candidates(limit=2, offset=0)
    assert len(page) == 2
    assert [item["period"] for item in page] == ["2026-01", "2026-02"]
    page2 = store.list_candidates(limit=2, offset=2)
    assert [item["period"] for item in page2] == ["2026-03"]


# ---------------------------------------------------------------------------
# 分区：跨年 12 个月窗口
# ---------------------------------------------------------------------------


def test_month_span_crosses_year_boundary() -> None:
    """跨年窗口取满 12 个月。"""

    span = month_span("2025-07", 12)
    assert len(span) == 12
    assert span[0] == "2025-07"
    assert span[-1] == "2026-06"


def test_candidates_in_window_returns_twelve_months(store: Store) -> None:
    """分区查询：12 个月窗口内的候选全取到，且跨年不漏。"""

    for index in range(14):
        period = month_span("2025-07", 12)[index] if index < 12 else "2026-07"
        store.save_candidate(_candidate(f"{index:016x}#1", period))

    window = store.candidates_in_window("2025-07", 12)
    assert len(window) == 12
    assert [item["period"] for item in window] == list(month_span("2025-07", 12))

    # 窗口外的一条不进来
    assert all(item["period"] != "2026-07" for item in window)


def test_period_key_is_numeric_for_cross_year_range(store: Store) -> None:
    """分区键是数值列：跨年区间用数值比较才查得全。"""

    store.save_candidate(_candidate(CASE_A, "2025-12"))
    store.save_candidate(_candidate(CASE_B, "2026-01"))

    assert period_key("2025-12") == 202512
    assert period_key("2026-01") == 202601
    rows = store.list_candidates(period_from="2025-12", period_to="2026-01")
    assert len(rows) == 2


def test_invalid_period_is_rejected(store: Store) -> None:
    """月份格式非法要显式报错，不静默归到别的月份。"""

    with pytest.raises(StoreError) as excinfo:
        store.save_candidate(_candidate(CASE_A, "2026-13"))
    assert excinfo.value.code == "STORE_PERIOD_INVALID"


# ---------------------------------------------------------------------------
# 步骤账：只增不改
# ---------------------------------------------------------------------------


def test_verdict_steps_are_append_only(store: Store) -> None:
    """同键重跑 → 追加新行（revision 递增），历史行一个字节都不改。"""

    for revision in (1, 2, 3):
        store.append_verdict_step(
            {
                "case_key": CASE_A,
                "period": "2026-01",
                "element": "培养",
                "verdict": "complete",
                "basis_ref": "附录 A.2.2@v2",
                "rule_version": "v2",
                "revision": revision,
            }
        )
    steps = store.verdict_steps_for(CASE_A)
    assert len(steps) == 3
    assert [item["revision"] for item in steps] == [1, 2, 3]
    assert store.count_verdict_steps() == 3


def test_verdict_steps_have_no_update_or_delete_api(store: Store) -> None:
    """步骤账没有改 / 删入口——「只增不改」靠 API 面守住，不靠约定。"""

    forbidden = {
        "update_verdict_step",
        "delete_verdict_step",
        "clear_verdict_steps",
        "truncate_verdict_steps",
    }
    assert forbidden.isdisjoint(set(dir(store)))


def test_verdict_steps_reject_non_desensitized_case_key(store: Store) -> None:
    """步骤账是审计件，主键形态不对直接拒收。"""

    with pytest.raises(StoreError) as excinfo:
        store.append_verdict_step(
            {
                "case_key": "张三-0123",
                "element": "培养",
                "verdict": "complete",
                "rule_version": "v2",
            }
        )
    assert excinfo.value.code == "STORE_CASE_KEY_INVALID"
    assert store.count_verdict_steps() == 0


def test_verdict_steps_in_window(store: Store) -> None:
    """步骤账也按监测月份分区。"""

    for index, period in enumerate(month_span("2025-07", 12)):
        store.append_verdict_step(
            {
                "case_key": CASE_A,
                "period": period,
                "element": "培养",
                "verdict": "complete",
                "rule_version": "v2",
                "step_number": index,
            }
        )
    rows = store.verdict_steps_in_window("2025-07", 12)
    assert len(rows) == 12
    assert rows[0]["period"] == "2025-07"
    assert rows[-1]["period"] == "2026-06"


def test_chain_output_persists_into_store(tmp_path: Path) -> None:
    """端到端互操作：真实判定链跑出来的步骤账 → 落进状态库 → 读回逐条相等。

    这一条钉的是「状态库接的是产品自己的对象」，不是另造一套字段：
    ``chain/steps.py`` 的 :class:`StepEntry` 与 ``confirm/gate.py`` 的
    :class:`CandidateRecord` 都能直接落库，落完读回内容一字不差。
    """

    import datetime as dt

    from infection_scan.chain.runner import run_chain
    from infection_scan.chain.steps import StepLedger, record_chain_result
    from infection_scan.normalize import CaseRecord

    record = CaseRecord(
        case_key="04e0a31d4d408a55#1",
        inpatient_times=1,
        dept_code="0301",
        dept_name="呼吸内科",
        specimen_no="<SPECIMEN_NO_0001>",
        specimen_type="痰液",
        pathogen_name="铜绿假单胞菌",
        susceptibility=[{"drug": "头孢曲松", "result": "敏感"}],
        culture_send_date=dt.date(2026, 2, 1),
        culture_report_time=dt.datetime(2026, 2, 3, 9, 0),
        diagnosis=[{"name": "肺部感染", "code": "J15.9", "time": "2026-01-31"}],
        operation=[
            {
                "name": "剖腹探查术",
                "code": "54.25",
                "time": "2026-01-20",
                "incision_type": "清洁切口",
            }
        ],
        antibiotic_order=[
            {"name": "环丙沙星", "start": "2026-01-30", "stop": "2026-02-04", "status": "已停"}
        ],
        temperature=[{"time": "2026-02-01T06:00:00", "value": 36.8}],
    )

    result = run_chain(record)
    ledger = StepLedger()
    entries = record_chain_result(ledger, result)
    assert len(entries) == 5  # 五要素各一步

    instance = Store(tmp_path / "e2e.sqlite3")
    try:
        for entry in entries:
            instance.append_verdict_step({**entry.to_json(), "period": "2026-02"})

        rows = instance.verdict_steps_for("04e0a31d4d408a55#1")
        assert len(rows) == len(entries)
        for entry, row in zip(entries, rows):
            assert row["element"] == entry.element
            assert row["verdict"] == entry.verdict
            assert row["basis_ref"] == entry.basis_ref
            assert row["source_views"] == entry.source_views
            assert row["duration_ms"] == pytest.approx(entry.duration_ms)
            assert row["rule_version"] == entry.rule_version
            assert row["period"] == "2026-02"

        # 候选级结论一并落台账（确认门的状态起点）
        candidate = CandidateRecord(
            case_key="04e0a31d4d408a55#1",
            period="2026-02",
            rule_version=result.rule_version,
            idempotency_key=f"04e0a31d4d408a55#1|2026-02|{result.rule_version}",
            verdict=result.summary.verdict.verdict,
            basis_ref=result.summary.verdict.basis_ref,
        )
        assert instance.save_candidate(candidate) is True
        assert instance.count_candidates() == 1
        assert instance.count_verdict_steps() == 5
    finally:
        instance.close()


# ---------------------------------------------------------------------------
# 口径版本表
# ---------------------------------------------------------------------------


def test_rule_versions_track_active_version(store: Store) -> None:
    """登记两版口径：只有最后登记的那版生效，旧版保留可查。"""

    store.record_rule_version("v1", rules_hash="aaa", rule_count=11)
    assert store.active_rule_version() == "v1"
    store.record_rule_version("v2", rules_hash="bbb", rule_count=12)
    assert store.active_rule_version() == "v2"
    assert store.rule_version_row("v1") is not None
    assert store.rule_version_row("v1")["is_active"] == 0
    assert len(store.rule_versions()) == 2


def test_rule_version_registration_is_idempotent(store: Store) -> None:
    """同一版本重复登记不新增行。"""

    store.record_rule_version("v2", rules_hash="aaa")
    store.record_rule_version("v2", rules_hash="bbb")
    assert len(store.rule_versions()) == 1
    assert store.rule_version_row("v2")["rules_hash"] == "bbb"


# ---------------------------------------------------------------------------
# 回执表
# ---------------------------------------------------------------------------


def test_report_lifecycle(store: Store) -> None:
    """回执：登记 → 写回成功拿到回执号 → 查得到。"""

    store.claim_idempotency("rep-1", scope="report", case_key=CASE_A, period="2026-01")
    assert store.save_report(
        idempotency_key="rep-1", case_key=CASE_A, period="2026-01", rule_version="v2"
    ) is True
    assert store.save_report(
        idempotency_key="rep-1", case_key=CASE_A, period="2026-01", rule_version="v2"
    ) is False

    assert store.update_report("rep-1", status="reported", receipt="RCPT-0001") is True
    row = store.report_row("rep-1")
    assert row is not None
    assert row["status"] == "reported"
    assert row["receipt"] == "RCPT-0001"
    assert store.reports_for(period="2026-01")[0]["idempotency_key"] == "rep-1"


def test_report_failure_keeps_error_code(store: Store) -> None:
    """写回失败：状态、错误码、重试次数都留在台账里（可重投）。"""

    store.claim_idempotency("rep-2", scope="report", case_key=CASE_A, period="2026-01")
    store.save_report(idempotency_key="rep-2", case_key=CASE_A, period="2026-01")
    store.update_report(
        "rep-2", status="failed", error_code="OUTBOUND_TIMEOUT", attempts=2
    )
    row = store.report_row("rep-2")
    assert row is not None
    assert row["error_code"] == "OUTBOUND_TIMEOUT"
    assert row["attempts"] == 2


# ---------------------------------------------------------------------------
# 审计表
# ---------------------------------------------------------------------------


def test_audit_log_is_append_only_and_queryable(store: Store) -> None:
    """审计按病例 / 动作可查，顺序稳定。"""

    store.append_audit(
        action="confirm", case_key=CASE_A, actor="院感医师-A", to_status="confirmed"
    )
    store.append_audit(
        action="reject", case_key=CASE_A, actor="院感医师-B", reason="污染标本"
    )
    store.append_audit(action="confirm", case_key=CASE_B, actor="院感医师-A")

    rows = store.audit_for(CASE_A)
    assert [item["action"] for item in rows] == ["confirm", "reject"]
    assert rows[1]["reason"] == "污染标本"
    assert len(store.audit_for(action="confirm")) == 2


def test_audit_rejects_non_desensitized_case_key(store: Store) -> None:
    """审计里的病例主键也要是脱敏形态。"""

    with pytest.raises(StoreError) as excinfo:
        store.append_audit(action="confirm", case_key="住院号-12345")
    assert excinfo.value.code == "STORE_CASE_KEY_INVALID"


# ---------------------------------------------------------------------------
# 落库内容自检
# ---------------------------------------------------------------------------


def test_stored_rows_contain_no_pii(store: Store) -> None:
    """落库件不含姓名 / 床号 / 身份证 / 原始住院号。"""

    store.save_candidate(_candidate(CASE_A, "2026-01"))
    store.append_verdict_step(
        {
            "case_key": CASE_A,
            "period": "2026-01",
            "element": "培养",
            "verdict": "complete",
            "basis_ref": "附录 A.2.2@v2",
            "rule_version": "v2",
        }
    )
    dump = "\n".join(
        str(row)
        for table in ("candidates", "verdict_steps", "idempotency_keys", "audit_log")
        for row in store._read(  # noqa: SLF001 - 直接扫全表
            lambda conn, t=table: conn.execute(f"SELECT * FROM {t}").fetchall()
        )
    )
    for token in ("姓名", "床号", "身份证", "INPATIENT_NO", "张三"):
        assert token not in dump


# ---------------------------------------------------------------------------
# 配置面：库路径取自 $infection_scan_db
# ---------------------------------------------------------------------------


def test_store_path_comes_from_env_var(tmp_path: Path, monkeypatch) -> None:
    """库路径由环境变量 ``INFECTION_SCAN_DB`` 决定（不在代码里写死）。

    这是任务书点名的一条：「库路径取自 ``$infection_scan_db``」。钉它是为了
    防住「服务起来了、状态却落到了开发机默认路径」这种事——常驻服务与 CLI
    运维通道必须指着**同一个**库文件。
    """

    from infection_scan.config import Config
    from infection_scan.store import store_from_config

    target = tmp_path / "config" / "状态库.sqlite3"
    monkeypatch.setenv("INFECTION_SCAN_DB", str(target))

    config = Config.from_env()
    assert config.infection_scan_db == str(target)

    with store_from_config(config) as instance:
        assert instance.path == str(target)
        assert instance.schema_version() == "004"
        assert instance.save_candidate(_candidate(CASE_A, "2026-01")) is True

    assert target.exists()
    # 重新打开同一路径 → 上一轮登记的候选还在（状态真的落盘了）
    with store_from_config(Config.from_env()) as reopened:
        assert reopened.count_candidates() == 1


def test_store_rejects_invalid_period_key() -> None:
    """月份格式非法 → 显式错误码，不静默归到别的月份。"""

    assert period_key("") == 0  # 空月份 = 未归月，不进任何月度分区
    with pytest.raises(StoreError) as excinfo:
        period_key("2026-13")
    assert excinfo.value.code == "STORE_PERIOD_INVALID"


def test_status_outside_vocabulary_is_rejected(store: Store) -> None:
    """状态越界拒收：``pending`` 是上报意向的状态，不是候选的状态。"""

    with pytest.raises(StoreError) as excinfo:
        store.save_candidate(_candidate(CASE_A, "2026-01", status="pending"))
    assert excinfo.value.code == "STORE_STATUS_INVALID"
    assert store.count_candidates() == 0

    with pytest.raises(StoreError) as excinfo:
        store.update_candidate(CASE_A, status="not-a-status")
    assert excinfo.value.code == "STORE_STATUS_INVALID"
