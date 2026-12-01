"""只读 SQL 视图 adapter 的验收测试（取数形态①）。

覆盖 spec.md「取数形态清单」形态①要求的全部失败路径：

1. 连不上 → ``LIS_DB_UNREACHABLE``（整批挂起，可重投）
2. 视图字段改名 → ``LIS_VIEW_COLUMN_RENAMED``（该视图标未取到，不猜列位置）
3. 只读账号无权限 → ``LIS_DB_PERMISSION_DENIED``（附院方可执行建议）
4. 客户端编码非 UTF-8 → ``LIS_DB_ENCODING_MISMATCH``（不静默替换字符）
5. 查询超时 → ``LIS_DB_TIMEOUT``（标出是哪个视图）

外加：正常路径（五视图各自独立查询 → 统一 ``CaseRecord``）、只读纪律
（只发 ``SELECT``）、凭据纪律（连接串只从环境变量读）、部分失败不阻断其余视图。
"""

from __future__ import annotations

import re
import time
from pathlib import Path

import pytest

from fixtures.stub_db import build_stub_db, stub_dsn
from infection_scan.config import Config
from infection_scan.ingest.db_adapter import (
    DbAdapter,
    DbErrorCode,
    ELEMENT_VIEW_MAP,
    LIS_CULTURE_VIEW,
    SUMMARY_MAX_LEN,
    VIEW_SPECS,
    element_undecidable,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DB_ADAPTER_SOURCE = (
    PROJECT_ROOT / "src" / "infection_scan" / "ingest" / "db_adapter.py"
).read_text(encoding="utf-8")

SECRET = "db-adapter-case-key-secret"
STUB_CASES = 60  # 视图导出快照里的脱敏病例数


def _config(dsn: str, **overrides: str) -> Config:
    env = {
        "LIS_DB_DSN": dsn,
        "LIS_DB_USER": "infection_readonly",
        "LIS_DB_PASSWORD": "not-a-real-password",
        "HIS_DB_DSN": dsn,
        "HIS_DB_USER": "infection_readonly",
        "HIS_DB_PASSWORD": "not-a-real-password",
        "CASE_KEY_SECRET": SECRET,
    }
    env.update(overrides)
    return Config.from_env(env)


@pytest.fixture(scope="module")
def stub_db(tmp_path_factory) -> Path:
    """本地替身只读库（tests/ 数据层）。"""

    out_dir = tmp_path_factory.mktemp("stubdb")
    return build_stub_db(out_dir / "lis_his_stub.sqlite3")


@pytest.fixture(scope="module")
def read_result(stub_db):
    return DbAdapter(_config(stub_dsn(stub_db))).read()


# ---------------------------------------------------------------------------
# 正常路径
# ---------------------------------------------------------------------------


def test_five_views_produce_unified_case_records(read_result):
    """五张视图各自独立查询，产出与另两路入站相同的 CaseRecord 结构。"""

    assert len(read_result.records) == STUB_CASES
    assert read_result.issues == []
    assert read_result.batch_suspended is False
    for spec in VIEW_SPECS:
        state = read_result.view_state(spec.name)
        assert state.status == "ok", f"{spec.name} 应取到数据"
        assert state.row_count > 0
    assert set(read_result.source_views()) == {spec.name for spec in VIEW_SPECS}


def test_record_carries_all_five_elements(read_result):
    """一条记录同时挂上培养、诊断、手术、抗菌药物、体温五组事实。"""

    record = read_result.records[0]
    assert record.case_key.endswith("#1")
    assert record.dept_code == "0301"
    assert record.specimen_no == "<SPECIMEN_NO_0001>"
    assert record.pathogen_name == "铜绿假单胞菌"
    assert record.culture_send_date is not None
    assert record.culture_report_time is not None
    assert record.diagnosis and record.diagnosis[0]["name"] == "肺部感染"
    assert record.antibiotic_order and record.antibiotic_order[0]["status"] == "已开未停"
    assert record.temperature and record.temperature[0]["value"] == 38.2
    # 手术视图里该病例确实没有手术记录 → 空列表（不是「未取到」）
    assert record.operation == []
    assert element_undecidable(read_result, "手术") is False


def test_case_key_is_hmac_derived_without_raw_identifiers(read_result):
    """病例主键由 HMAC 派生，产出件不出现原始住院号。"""

    record = read_result.records[0]
    assert record.case_key == "9ae5a776899a8ffa#1"  # 固定密钥下的确定值（HMAC 派生）
    assert "<INPATIENT_NO_" not in record.case_key
    blob = " ".join(
        [record.case_key, record.dept_code, record.dept_name, record.specimen_no]
    )
    assert "<INPATIENT_NO" not in blob


def test_only_select_statements_are_issued(stub_db):
    """只读纪律：发出的 SQL 全部是 SELECT，不写库。"""

    executed: list[str] = []

    class _Cursor:
        description = None

        def execute(self, sql, *args):  # noqa: ANN001 - 测试替身
            executed.append(sql)

        def fetchall(self):  # noqa: ANN001 - 测试替身
            return []

        def close(self):  # noqa: ANN001 - 测试替身
            return None

    class _Conn:
        def cursor(self):  # noqa: ANN001 - 测试替身
            return _Cursor()

        def close(self):  # noqa: ANN001 - 测试替身
            return None

    DbAdapter(
        _config(stub_dsn(stub_db)),
        connector_factory=lambda target: _Conn(),
    ).read()
    assert executed, "应当至少发出一次查询"
    for sql in executed:
        # 只允许 SELECT 与「设置客户端编码」这一条只读 PRAGMA
        assert sql.strip().upper().startswith("SELECT") or sql.strip().lower() == (
            "pragma encoding"
        ), sql
        assert not re.search(r"\b(insert|update|delete|merge|drop|alter|create)\b", sql, re.I)


def test_credentials_come_from_environment_only():
    """凭据纪律：连接串与口令只从环境变量读，代码里不出现字面量。"""

    assert not re.search(r"password\s*=\s*[\"'][^\"']+[\"']", DB_ADAPTER_SOURCE, re.I)
    assert not re.search(r"(dsn|connect_string)\s*=\s*[\"'][^\"']+[\"']", DB_ADAPTER_SOURCE, re.I)
    # 连接串只以 scheme 形式出现（sqlite 是本地替身库的 scheme，不是院内连接串）
    for literal in ("jdbc:", "oracle://thin:", "mysql+pymysql://", "Server=", "password=real"):
        assert literal not in DB_ADAPTER_SOURCE


# ---------------------------------------------------------------------------
# 失败路径①：连不上
# ---------------------------------------------------------------------------


def test_unreachable_connection_suspends_whole_batch():
    """连不上 → LIS_DB_UNREACHABLE，整批挂起可重投，不静默产出半批。"""

    def _boom(target):
        raise ConnectionRefusedError("ORA-12541: TNS:no listener (DESCRIPTION=(ERR=12541))")

    result = DbAdapter(_config("oracle://lis-host:1521/orcl"), connector_factory=_boom).read()

    codes = {issue.error_code for issue in result.issues}
    assert codes == {DbErrorCode.LIS_DB_UNREACHABLE}
    assert result.records == [], "连不上时不得产出半批记录"
    assert result.batch_suspended is True
    for issue in result.issues:
        assert issue.retryable is True
        assert issue.source in {"LIS", "HIS"}
    # 原始异常摘要截断到 200 字符
    summary = result.issues[0].detail.split("｜")[2]
    assert len(summary) <= SUMMARY_MAX_LEN


# ---------------------------------------------------------------------------
# 失败路径②：视图字段改名
# ---------------------------------------------------------------------------


def test_renamed_view_column_is_reported_not_guessed(tmp_path):
    """视图字段改名 → LIS_VIEW_COLUMN_RENAMED，列出期望字段 vs 实际列名，不按位置猜。"""

    db = build_stub_db(
        tmp_path / "renamed.sqlite3",
        column_renames={"his_diagnosis_view": {"诊断名称": "DIAG_NAME"}},
    )
    result = DbAdapter(_config(stub_dsn(db))).read()

    issues = [i for i in result.issues if i.error_code == DbErrorCode.LIS_VIEW_COLUMN_RENAMED]
    assert len(issues) == 1
    detail = issues[0].detail
    assert "诊断名称" in detail, "错误信息必须点名期望字段"
    assert "DIAG_NAME" in detail, "错误信息必须给出实际列名"
    assert issues[0].source == "HIS_诊断视图"

    state = result.view_state("HIS_诊断视图")
    assert state.status == "unavailable"
    assert state.error_code == DbErrorCode.LIS_VIEW_COLUMN_RENAMED
    # 该要素不可判（不能按「要素缺失」处理）
    assert element_undecidable(result, "诊断") is True
    # 其余视图照常取到，记录照常产出（部分失败不阻断其余）
    assert result.view_state("LIS_培养视图").status == "ok"
    assert len(result.records) == STUB_CASES
    # 「视图不可用」= 未取到（None），不是「取到了但没有诊断」（[]）：
    # 前者不可判，后者才是要素缺失。归一化层用 None 与 [] 区分这两件事。
    assert all(record.diagnosis is None for record in result.records)
    assert all(
        "HIS_诊断视图（未取到）" in record.source_views for record in result.records
    )


def test_unavailable_view_is_not_counted_as_empty(read_result):
    """「未取到」与「没有记录」是两回事，视图状态必须区分。"""

    assert read_result.element_state("手术") in ("ok", "empty")
    assert read_result.element_state("诊断") == "ok"
    for element, view in ELEMENT_VIEW_MAP.items():
        assert read_result.view_state(view).status != "unavailable", element


# ---------------------------------------------------------------------------
# 失败路径③：只读账号无权限
# ---------------------------------------------------------------------------


def test_permission_denied_carries_actionable_hint():
    """只读账号无权限 → LIS_DB_PERMISSION_DENIED，并给出院方可执行建议。"""

    def _boom(target):
        raise RuntimeError("ORA-01031: insufficient privileges on table LIS_CULTURE_VIEW")

    result = DbAdapter(_config("oracle://lis-host:1521/orcl"), connector_factory=_boom).read()

    codes = {issue.error_code for issue in result.issues}
    assert codes == {DbErrorCode.LIS_DB_PERMISSION_DENIED}
    detail = result.issues[0].detail
    assert "SELECT 权限" in detail, "必须给出可执行的修复建议"
    assert "insufficient privileges" in detail
    assert result.records == []
    assert result.batch_suspended is False, "权限问题重投无用，不应挂起整批"


# ---------------------------------------------------------------------------
# 失败路径④：客户端编码非 UTF-8
# ---------------------------------------------------------------------------


def test_non_utf8_payload_raises_encoding_mismatch(tmp_path):
    """非 UTF-8 字节 → LIS_DB_ENCODING_MISMATCH，不静默替换字符。"""

    db = build_stub_db(
        tmp_path / "gbk.sqlite3",
        gbk_columns={"lis_culture_view": ["病原体名称"]},
    )
    result = DbAdapter(_config(stub_dsn(db))).read()

    issues = [i for i in result.issues if i.error_code == DbErrorCode.LIS_DB_ENCODING_MISMATCH]
    assert len(issues) == 1
    assert "病原体名称" in issues[0].detail
    assert result.view_state(LIS_CULTURE_VIEW.name).status == "unavailable"
    assert result.records == [], "编码不对时不得产出被替换字符污染的记录"
    # 脏字节没有被悄悄换成替换字符
    assert "�" not in issues[0].detail


# ---------------------------------------------------------------------------
# 失败路径⑤：查询超时
# ---------------------------------------------------------------------------


def test_query_timeout_reports_which_view():
    """查询超时 → LIS_DB_TIMEOUT，并标出是哪个视图。"""

    class _SlowCursor:
        description = None

        def execute(self, sql, *args):  # noqa: ANN001 - 测试替身
            if sql.strip().upper().startswith("SELECT"):
                time.sleep(5)

        def fetchall(self):  # noqa: ANN001 - 测试替身
            return []

        def close(self):  # noqa: ANN001 - 测试替身
            return None

    class _SlowConn:
        def cursor(self):  # noqa: ANN001 - 测试替身
            return _SlowCursor()

    result = DbAdapter(
        _config("sqlite:///tmp/never-used.sqlite3"),
        connector_factory=lambda target: _SlowConn(),
        timeout_s=0.2,
    ).read()

    codes = {issue.error_code for issue in result.issues}
    assert codes == {DbErrorCode.LIS_DB_TIMEOUT}
    for issue in result.issues:
        assert issue.source in {spec.name for spec in VIEW_SPECS}
        # 超时必须标出是哪个视图
        assert issue.source in issue.detail
    assert result.records == []
    assert result.batch_suspended is True


# ---------------------------------------------------------------------------
# 凭据缺失
# ---------------------------------------------------------------------------


def test_missing_credentials_are_reported_not_guessed():
    """环境变量没配 → LIS_DB_CREDENTIAL_MISSING，不静默连本地库。"""

    config = Config.from_env({"CASE_KEY_SECRET": SECRET})
    result = DbAdapter(config).read()

    codes = {issue.error_code for issue in result.issues}
    assert codes == {DbErrorCode.LIS_DB_CREDENTIAL_MISSING}
    assert result.records == []
    assert result.batch_suspended is False


def test_physical_table_name_can_be_overridden_by_env(tmp_path):
    """物理表名可按院内实际改名（环境变量覆盖），只允许标识符形态。"""

    db = build_stub_db(tmp_path / "custom.sqlite3", table_names={"lis_culture_view": "v_lis_culture"})
    config = _config(stub_dsn(db), LIS_CULTURE_TABLE="v_lis_culture")
    result = DbAdapter(config).read()
    assert result.view_state(LIS_CULTURE_VIEW.name).status == "ok"
    assert len(result.records) == STUB_CASES

    bad = DbAdapter(_config(stub_dsn(db), LIS_CULTURE_TABLE="x; drop table y")).read()
    codes = {issue.error_code for issue in bad.issues}
    assert DbErrorCode.LIS_DB_QUERY_FAILED in codes
    assert bad.records == []
