"""候选去重的存储层兜底（幂等键唯一索引）测试。

任务 id 12 的第二条纪律：**重复投递同一标本 → 候选表 1 条**。

去重有**两道**兜底，缺一不可：

* **应用层**（``diff/reconcile.py``）—— 同一 ``(病例主键, 监测月份, 口径版本)``
  只归并出一条候选；同一标本重复投递就地去重并记名。这一层保证「候选级只计
  一次」，多标本同病例按标本分行列出。
* **存储层**（候选表的唯一索引）—— 即使应用层被绕过（并发写、进程重启后重
  放、人工在库里补录），``幂等键`` 上的唯一索引也会挡住第二条。

本文件把两道兜底都钉住，尤其第 ③ 组：**绕过应用层直接往库里插第二条，唯一
索引必须真的把它挡下来** —— 否则「重复投递只算一次」就只是应用层的一句承诺。
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from infection_scan.chain.persist import ChainStore
from infection_scan.checkers.verdict import VERDICT_COMPLETE, VERDICT_MISSING, build_verdict
from infection_scan.diff.reconcile import (
    InMemoryReportedLedger,
    ReconcileItem,
    reconcile,
    save_candidates,
)

CASE_KEY = "04e0a31d4d408a55#1"
PERIOD = "2026-02"
RULE_V2 = "v2"
RULE_V3 = "v3"

VIEWS = ("LIS_培养视图", "HIS_诊断视图")


def _item(
    *,
    case_key: str = CASE_KEY,
    specimen_no: str = "<SPECIMEN_NO_0001>",
    pathogen_name: str = "铜绿假单胞菌",
    value: str = VERDICT_COMPLETE,
    missing: tuple[str, ...] = (),
) -> ReconcileItem:
    verdict = build_verdict(
        case_key=case_key,
        element="候选",
        verdict=value,
        basis_ref="WS/T 312—2023 附录 A.2@v2",
        source_views=VIEWS,
        duration_ms=1.0,
        missing=missing,
    )
    return ReconcileItem(
        case_key=case_key,
        specimen_no=specimen_no,
        pathogen_name=pathogen_name,
        verdict=verdict,
        dept_code="0301",
        dept_name="呼吸内科",
    )


@pytest.fixture()
def store(tmp_path):
    store = ChainStore(tmp_path / "candidates.db")
    try:
        yield store
    finally:
        store.close()


# ---------------------------------------------------------------------------
# ① 应用层去重
# ---------------------------------------------------------------------------


class Test应用层去重:
    def test_重复投递同一标本只产一条候选(self):
        items = [_item(), _item(), _item()]

        result = reconcile(items, InMemoryReportedLedger(), period=PERIOD, rule_version=RULE_V2)

        assert result.candidate_count == 1
        assert len(result.candidates[0].specimen_rows) == 1
        assert result.duplicates_dropped == (
            "<SPECIMEN_NO_0001>",
            "<SPECIMEN_NO_0001>",
        )

    def test_多标本同病例候选级只计一次(self):
        items = [
            _item(specimen_no="<SPECIMEN_NO_0001>", pathogen_name="铜绿假单胞菌"),
            _item(specimen_no="<SPECIMEN_NO_0002>", pathogen_name="肺炎克雷伯菌"),
        ]

        result = reconcile(items, InMemoryReportedLedger(), period=PERIOD, rule_version=RULE_V2)

        assert result.candidate_count == 1
        assert len(result.candidates[0].specimen_rows) == 2

    def test_不同口径版本是两条候选(self):
        """口径升版 → 幂等键不同 → **不该**被当成同一条候选合掉。"""

        first = reconcile(
            [_item()], InMemoryReportedLedger(), period=PERIOD, rule_version=RULE_V2
        )
        second = reconcile(
            [_item()], InMemoryReportedLedger(), period=PERIOD, rule_version=RULE_V3
        )

        assert first.candidates[0].idempotency_key != second.candidates[0].idempotency_key


# ---------------------------------------------------------------------------
# ② 存储层兜底：幂等键唯一索引
# ---------------------------------------------------------------------------


class Test存储层唯一索引兜底:
    def test_候选表上有幂等键唯一索引(self, store):
        rows = store._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='chain_candidate'"
        ).fetchall()

        assert any(row["name"] == "ux_chain_candidate" for row in rows)

    def test_重复投递同一标本候选表一条(self, store):
        """同一份回报投 3 次 → 候选表仍只有 1 条。"""

        items = [_item(), _item(), _item()]
        result = reconcile(items, InMemoryReportedLedger(), period=PERIOD, rule_version=RULE_V2)

        first = save_candidates(store, result)
        second = save_candidates(store, result)
        third = save_candidates(store, result)

        assert first == (1, 0)
        assert second == (0, 1)
        assert third == (0, 1)
        assert store.candidate_count() == 1

    def test_绕过应用层直接插第二条被唯一索引挡下(self, store):
        """唯一索引是**存储层**的兜底，不是应用层的一句承诺。"""

        key = f"{CASE_KEY}|{PERIOD}|{RULE_V2}"
        store.save_candidate(
            idempotency_key=key,
            case_key=CASE_KEY,
            rule_version=RULE_V2,
            verdict=VERDICT_COMPLETE,
            basis_ref="WS/T 312—2023 附录 A.2@v2",
            payload="{}",
        )

        with pytest.raises(sqlite3.IntegrityError):
            store._conn.execute(
                """
                INSERT INTO chain_candidate (
                    idempotency_key, case_key, rule_version,
                    verdict, basis_ref, payload, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (key, CASE_KEY, RULE_V2, VERDICT_COMPLETE, "WS/T 312—2023 附录 A.2@v2", "{}", "2026-02-05 09:00:00"),
            )

        assert store.candidate_count() == 1

    def test_落库用的幂等键是上报口径的三段(self, store):
        result = reconcile([_item()], InMemoryReportedLedger(), period=PERIOD, rule_version=RULE_V2)
        save_candidates(store, result)

        row = store._conn.execute(
            "SELECT idempotency_key FROM chain_candidate"
        ).fetchone()

        assert row["idempotency_key"] == f"{CASE_KEY}|{PERIOD}|{RULE_V2}"
        assert row["idempotency_key"].count("|") == 2

    def test_不同口径版本落库是两条(self, store):
        for version in (RULE_V2, RULE_V3):
            result = reconcile(
                [_item()], InMemoryReportedLedger(), period=PERIOD, rule_version=version
            )
            save_candidates(store, result)

        assert store.candidate_count() == 2


# ---------------------------------------------------------------------------
# ③ 落库载荷
# ---------------------------------------------------------------------------


class Test落库载荷:
    def test_载荷带证据且不含可识别明细(self, store):
        items = [_item(value=VERDICT_MISSING, missing=("送检日期",))]
        result = reconcile(items, InMemoryReportedLedger(), period=PERIOD, rule_version=RULE_V2)
        save_candidates(store, result)

        row = store._conn.execute("SELECT payload FROM chain_candidate").fetchone()
        payload = json.loads(row["payload"])

        assert payload["missing_elements"] == ["送检日期"]
        assert payload["basis_ref"].startswith("WS/T 312")
        assert payload["source_views"] == list(VIEWS)
        for banned in ("姓名", "床号", "身份证", "住院号"):
            assert banned not in json.dumps(payload, ensure_ascii=False)

    def test_多标本同病例落库一条且标本行齐全(self, store):
        items = [
            _item(specimen_no="<SPECIMEN_NO_0001>", pathogen_name="铜绿假单胞菌"),
            _item(specimen_no="<SPECIMEN_NO_0002>", pathogen_name="肺炎克雷伯菌"),
        ]
        result = reconcile(items, InMemoryReportedLedger(), period=PERIOD, rule_version=RULE_V2)
        save_candidates(store, result)

        assert store.candidate_count() == 1
        row = store._conn.execute("SELECT payload FROM chain_candidate").fetchone()
        payload = json.loads(row["payload"])
        assert len(payload["specimen_rows"]) == 2
        assert [r["specimen_no"] for r in payload["specimen_rows"]] == [
            "<SPECIMEN_NO_0001>",
            "<SPECIMEN_NO_0002>",
        ]
