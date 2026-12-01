"""三路摄入失败的**统一登记**与「待人工处理清单」验收。

把 id 21 / 22 / 23 各路已写的失败路径用例汇总成一件事来验：三路的失败在
**待人工处理清单**里长得一样 —— 稳定错误码 + 载体定位（视图名 / 文件名+行列 /
接口路径）+ 原因摘要 + 是否整批拒收 + 是否可重投 + 处理建议。

还验一件更要紧的事：**部分失败不阻断其余**。一次投递里 3 行脏数据 + 20 行
正常数据，20 行正常数据照常入库并进入判定链，3 行脏行进清单 —— 而且那 20 行
与「只有这 20 行」的干净投递**逐字段相等**（失败不静默改数据）。
"""

from __future__ import annotations

import csv
from pathlib import Path

import pytest

from fixtures.stub_api import DEFAULT_TOKEN, StubApiServer
from fixtures.stub_db import build_stub_db, stub_dsn

from infection_scan.cli import main
from infection_scan.config import Config
from infection_scan.ingest.api_adapter import ApiAdapter, ApiErrorCode
from infection_scan.ingest.db_adapter import DbAdapter, DbErrorCode
from infection_scan.ingest.failures import (
    CarrierKind,
    FailureRegistry,
    PENDING_COLUMNS,
    hint_for,
)
from infection_scan.ingest.file_adapter import FileAdapter, FileErrorCode
from infection_scan.ingest.record_schema import compare_records

SECRET = "ingest-failures-case-key-secret"
SNAPSHOT_DIR = Path(__file__).resolve().parent / "samples" / "视图导出快照"
CULTURE_CSV = SNAPSHOT_DIR / "LIS_培养视图.csv"


def _config(**overrides) -> Config:
    return Config(case_key_secret=SECRET, **overrides)


def _clean_rows(count: int) -> list[dict[str, str]]:
    """取前 N 条**标本号互不相同**的干净行（便于断言条数）。"""

    rows: list[dict[str, str]] = []
    seen: set[str] = set()
    with CULTURE_CSV.open(encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            if row["标本号"] in seen:
                continue
            seen.add(row["标本号"])
            rows.append(dict(row))
            if len(rows) >= count:
                break
    return rows


def _write_delivery(
    inbox: Path,
    rows: list[dict[str, str]],
    *,
    dirty: tuple[str, ...] = (),
) -> Path:
    """铺一个投递目录：培养回报 csv（可选掺入若干行脏数据）。

    可用的脏行类型：

    * ``empty`` —— 空值行
    * ``bad_date`` —— 日期越界（不替检验科猜真实日期）
    * ``missing_no`` —— 缺住院号（挂不到病例上）
    * ``duplicate`` —— 与第一行同一份标本-病原体-药物的重复行
    """

    inbox.mkdir(parents=True, exist_ok=True)
    target = inbox / "培养回报.csv"
    header = list(rows[0].keys())
    with target.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=header)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
        for kind in dirty:
            if kind == "empty":
                writer.writerow({name: "" for name in header})
            elif kind == "bad_date":
                broken = dict(rows[0])
                broken["标本号"] = "<SPECIMEN_NO_DIRTY_1>"
                broken["送检日期"] = "2199-01-01"
                writer.writerow(broken)
            elif kind == "missing_no":
                broken = dict(rows[0])
                broken["标本号"] = "<SPECIMEN_NO_DIRTY_2>"
                broken["住院号"] = ""
                writer.writerow(broken)
            elif kind == "duplicate":
                writer.writerow(dict(rows[0]))
            else:  # pragma: no cover - 拼错脏行类型时立刻暴露
                raise AssertionError(f"未知的脏行类型：{kind}")
    return target


# ---------------------------------------------------------------------------
# 失败路径①：只读视图路
# ---------------------------------------------------------------------------


def test_db_failure_is_registered_with_view_name_and_columns(tmp_path):
    """视图字段改名 → 登记错误码 + 视图名 + 期望列与实际列对照。"""

    db_path = build_stub_db(
        tmp_path / "stub.sqlite3",
        column_renames={"his_diagnosis_view": {"诊断名称": "DIAG_NAME"}},
    )
    config = _config(
        lis_db_dsn=stub_dsn(db_path),
        lis_db_user="ro",
        lis_db_password="x",
        his_db_dsn=stub_dsn(db_path),
        his_db_user="ro",
        his_db_password="x",
    )
    result = DbAdapter(config).read()

    registry = FailureRegistry().collect_db(result)
    codes = {failure.error_code for failure in registry}
    assert DbErrorCode.LIS_VIEW_COLUMN_RENAMED in codes

    failure = next(
        item
        for item in registry
        if item.error_code == DbErrorCode.LIS_VIEW_COLUMN_RENAMED
    )
    assert failure.carrier_kind == CarrierKind.VIEW
    assert failure.carrier == "HIS_诊断视图", "失败要定位到具体视图"
    assert "诊断名称" in failure.detail, "错误信息要给出期望字段名"
    assert "DIAG_NAME" in failure.detail, "错误信息要给出实际列名"
    assert failure.hint, "每条失败都要带院方可执行建议"

    # 其余四张视图照常取数 —— 一张视图坏了不牵连别的视图
    assert len(result.records) == 60, "诊断视图不可用不该影响其余视图的记录产出"


def test_db_failure_does_not_silently_change_data(tmp_path):
    """视图失败时，产出的记录内容不被悄悄改写（诊断要素标「未取到」而不是空集合）。"""

    db_path = build_stub_db(
        tmp_path / "stub.sqlite3",
        column_renames={"his_diagnosis_view": {"诊断名称": "DIAG_NAME"}},
    )
    config = _config(
        lis_db_dsn=stub_dsn(db_path),
        lis_db_user="ro",
        lis_db_password="x",
        his_db_dsn=stub_dsn(db_path),
        his_db_user="ro",
        his_db_password="x",
    )
    result = DbAdapter(config).read()

    for record in result.records:
        assert record.diagnosis is None, "视图不可用 → 诊断要素应标「未取到」，不是空集合"
        assert record.operation is not None, "手术视图取到了 → 不该被牵连成未取到"


# ---------------------------------------------------------------------------
# 失败路径②：文件投递路
# ---------------------------------------------------------------------------


def test_file_failure_is_registered_with_row_and_column(tmp_path):
    """文件脏行 → 登记错误码 + 文件名 + 行号 + 列名。"""

    rows = _clean_rows(5)
    inbox = tmp_path / "inbox"
    _write_delivery(inbox, rows, dirty=("empty", "missing_no", "duplicate"))

    result = FileAdapter(_config(), inbox_dir=inbox).read()

    registry = FailureRegistry().collect_file(result)
    codes = {failure.error_code for failure in registry}
    assert FileErrorCode.FILE_EMPTY_ROW in codes
    assert FileErrorCode.FILE_MISSING_VALUE in codes
    assert FileErrorCode.FILE_DUPLICATE_ROW in codes

    for failure in registry:
        assert failure.carrier_kind == CarrierKind.FILE
        assert failure.carrier == "培养回报.csv"
        assert failure.row is not None, "文件路失败必须定位到行号"
        assert failure.detail, "每条失败都要有原因摘要"
        assert failure.hint, "每条失败都要带处理建议"

    located = next(
        item for item in registry if item.error_code == FileErrorCode.FILE_MISSING_VALUE
    )
    assert located.column == "住院号", "要指出是哪一列出的问题"
    assert located.row > 0


def test_file_missing_column_rejects_the_batch(tmp_path):
    """缺期望列 → 整批拒收（不按位置猜列），并在清单里标出来。"""

    inbox = tmp_path / "inbox"
    inbox.mkdir()
    rows = _clean_rows(3)
    header = [name for name in rows[0] if name != "敏感结果"]
    with (inbox / "缺列.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=header)
        writer.writeheader()
        for row in rows:
            writer.writerow({name: row[name] for name in header})

    result = FileAdapter(_config(), inbox_dir=inbox).read()

    assert result.records == []
    assert result.rejected_batch is True
    registry = FailureRegistry().collect_file(result)
    failure = next(
        item for item in registry if item.error_code == FileErrorCode.FILE_MISSING_COLUMN
    )
    assert failure.rejected_batch is True, "整批拒收要在清单里标明"
    assert "敏感结果" in failure.detail


# ---------------------------------------------------------------------------
# 失败路径③：集成接口路
# ---------------------------------------------------------------------------


def test_api_failure_is_registered_and_rejects_the_batch():
    """token 过期 → 登记错误码 + 接口路径 + 整批拒收（不拿旧 token 静默重试）。"""

    items = [
        {
            "msg_control_id": "MSG-0001",
            "标本号": "<SPECIMEN_NO_0001>",
            "病原体名称": "铜绿假单胞菌",
            "住院号": "<INPATIENT_NO_0001>",
            "住院次数": 1,
        }
    ]
    with StubApiServer(items, token="另一个 token") as stub:
        result = ApiAdapter(
            _config(lis_base_url=stub.base_url, lis_token=DEFAULT_TOKEN)
        ).read()

    assert result.records == []
    assert result.rejected_batch is True
    registry = FailureRegistry().collect_api(result)
    failure = next(
        item for item in registry if item.error_code == ApiErrorCode.LIS_API_TOKEN_EXPIRED
    )
    assert failure.carrier_kind == CarrierKind.API
    assert failure.carrier
    assert failure.retryable is False, "token 过期不是重投能解决的"
    assert "token" in failure.detail.lower() or "Token" in failure.detail


# ---------------------------------------------------------------------------
# 部分失败不阻断其余（3 行脏数据 + 20 行正常数据）
# ---------------------------------------------------------------------------


def test_partial_failure_keeps_clean_rows_and_lists_dirty_ones(tmp_path):
    """3 行脏数据 + 20 行正常数据：20 行照常入库并进入判定链，3 行进清单。"""

    rows = _clean_rows(20)
    inbox = tmp_path / "inbox"
    _write_delivery(inbox, rows, dirty=("empty", "bad_date", "duplicate"))
    out_dir = tmp_path / "out"

    exit_code = main(
        [
            "scan",
            "--inbox",
            str(inbox),
            "--out",
            str(out_dir / "verdicts.csv"),
        ]
    )

    assert exit_code == 0, "部分失败不应让整批失败"

    with (out_dir / "verdicts.csv").open(encoding="utf-8-sig", newline="") as handle:
        verdicts = list(csv.DictReader(handle))
    assert len(verdicts) == 20, "20 行正常数据照常进入判定链"
    assert all(row["basis_ref"] for row in verdicts), "每条判定都要带依据条款号"

    with (out_dir / "pending_ingest.csv").open(encoding="utf-8-sig", newline="") as handle:
        pending = list(csv.DictReader(handle))
    assert len(pending) == 3, "3 行脏数据进待人工处理清单"
    codes = {row["原因码"] for row in pending}
    assert codes == {
        FileErrorCode.FILE_EMPTY_ROW,
        FileErrorCode.FILE_BAD_DATE,
        FileErrorCode.FILE_DUPLICATE_ROW,
    }
    for row in pending:
        assert row["行号"], "每条待处理都要定位到行号"
        assert row["说明"], "每条待处理都要有原因说明"
        assert row["来源"] == "培养回报.csv"
        assert row["处理建议"], "每条待处理都要带处理建议"


def test_partial_failure_does_not_change_the_clean_rows(tmp_path):
    """脏数据不静默改数据：掺脏前后的 20 条正常记录逐字段相等。"""

    rows = _clean_rows(20)

    clean_inbox = tmp_path / "clean"
    _write_delivery(clean_inbox, rows)
    clean = FileAdapter(_config(), inbox_dir=clean_inbox).read()

    dirty_inbox = tmp_path / "dirty"
    _write_delivery(dirty_inbox, rows, dirty=("empty", "bad_date", "duplicate"))
    dirty = FileAdapter(_config(), inbox_dir=dirty_inbox).read()

    assert len(clean.records) == len(dirty.records) == 20
    clean_index = {r.case_key + r.specimen_no + r.pathogen_name: r for r in clean.records}
    dirty_index = {r.case_key + r.specimen_no + r.pathogen_name: r for r in dirty.records}
    assert set(clean_index) == set(dirty_index)
    for key, record in clean_index.items():
        assert compare_records(record, dirty_index[key]) == [], f"{key} 被脏数据影响了"


# ---------------------------------------------------------------------------
# 统一登记结构本身
# ---------------------------------------------------------------------------


def test_pending_columns_are_fixed_and_carry_the_contract():
    """待人工处理清单的列固定（检验科与信息科按这张表分头处理）。"""

    assert PENDING_COLUMNS == (
        "来源类型",
        "来源",
        "行号",
        "列名",
        "原因码",
        "说明",
        "整批拒收",
        "可重投",
        "发生时刻",
        "处理建议",
    )


def test_registry_summary_groups_by_error_code(tmp_path):
    """登记表按错误码汇总（院感科按码分头处理）。"""

    rows = _clean_rows(3)
    inbox = tmp_path / "inbox"
    _write_delivery(inbox, rows, dirty=("empty", "bad_date", "duplicate"))
    result = FileAdapter(_config(), inbox_dir=inbox).read()

    registry = FailureRegistry().collect_file(result)
    summary = registry.summary()
    assert summary[FileErrorCode.FILE_EMPTY_ROW] == 1
    assert summary[FileErrorCode.FILE_BAD_DATE] == 1
    assert summary[FileErrorCode.FILE_DUPLICATE_ROW] == 1
    assert len(registry) == 3


def test_failure_carries_timestamp_and_hint():
    """每条失败都带发生时刻与处理建议（没有时刻的清单没法追责）。"""

    registry = FailureRegistry()
    failure = registry.add(
        FileAdapter(_config(), inbox_dir=Path("/tmp/不存在的目录")).read().issues[0],
        carrier_kind=CarrierKind.FILE,
    )
    assert failure.occurred_at
    assert len(failure.occurred_at) == 19 and failure.occurred_at[4] == "-"
    assert failure.hint


def test_hint_lookup_covers_all_three_routes():
    """三路错误码都能查到处理建议（缺建议 = 院里不知道该找谁）。"""

    assert hint_for(DbErrorCode.LIS_DB_UNREACHABLE)
    assert hint_for(FileErrorCode.FILE_MISSING_COLUMN)
    assert hint_for(ApiErrorCode.LIS_API_TOKEN_EXPIRED)
