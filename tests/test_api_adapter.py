"""入站③：集成平台 REST + HL7 v2 前置机 adapter 的行为测试。

覆盖任务要求的五条失败路径（401 token 过期 / 超时 / 部分成功 / 幂等重投 /
HL7 段缺失），外加正常路径、响应结构不符、凭据缺失、报文快照落盘与
「REST 与文件投递读出的病例主键集合一致」。

对端是 :mod:`fixtures.stub_api` 起的**本地真实 HTTP 替身**（tests/ 数据层），
走真协议、真 Bearer 头、真分页；替身只用于验证，产品的最终对接是院内
集成平台的正式接口。
"""

from __future__ import annotations

import csv
import json
from pathlib import Path

import pytest

from fixtures.stub_api import DEFAULT_TOKEN, StubApiServer

from infection_scan.config import Config
from infection_scan.ingest.api_adapter import (
    ApiAdapter,
    ApiErrorCode,
    InMemoryDedupeStore,
)
from infection_scan.ingest.file_adapter import FileAdapter
from infection_scan.ingest.hl7 import Hl7ErrorCode, parse_oru_r01

PROJECT_ROOT = Path(__file__).resolve().parents[1]
HL7_DIR = PROJECT_ROOT / "tests" / "samples" / "hl7"
CULTURE_CSV = PROJECT_ROOT / "tests" / "samples" / "视图导出快照" / "LIS_培养视图.csv"

TEST_SECRET = "test-only-case-key-secret"


def _config(base_url: str | None, token: str | None = DEFAULT_TOKEN) -> Config:
    return Config(
        lis_base_url=base_url,
        lis_token=token,
        case_key_secret=TEST_SECRET,
    )


def _item(
    index: int,
    *,
    specimen_no: str | None = None,
    inpatient_no: str | None = None,
    inpatient_times: int = 1,
    pathogen: str = "铜绿假单胞菌",
    msg_control_id: str | None = None,
) -> dict[str, object]:
    return {
        "msg_control_id": msg_control_id or f"MSG-{index:04d}",
        "标本号": specimen_no or f"<SPECIMEN_NO_{index:04d}>",
        "标本类型": "痰液",
        "病原体名称": pathogen,
        "送检日期": "2026-01-20",
        "回报时间": "2026-01-23 09:00:00",
        "住院号": inpatient_no or f"<INPATIENT_NO_{index:04d}>",
        "住院次数": inpatient_times,
        "科室编码": "0301",
        "科室名称": "呼吸内科",
        "药敏结果": [{"药物名称": "头孢曲松", "敏感结果": "敏感"}],
    }


def _codes(result) -> list[str]:
    return [issue.error_code for issue in result.issues]


# ---------------------------------------------------------------------------
# 正常路径
# ---------------------------------------------------------------------------


def test_rest_paginates_and_produces_case_records() -> None:
    """三页数据分页拉完，每条产出带 case_key 的病例事实。"""

    items = [_item(i) for i in range(1, 6)]
    with StubApiServer(items, page_size=2) as stub:
        adapter = ApiAdapter(_config(stub.base_url))
        result = adapter.read()

    assert result.pages_fetched == [1, 2, 3]
    assert len(result.records) == 5
    assert result.missing_pages == []
    assert not result.rejected_batch
    assert all(record.case_key for record in result.records)
    assert all("#" in record.case_key for record in result.records)
    assert len({record.case_key for record in result.records}) == 5


def test_rest_output_has_no_pii_and_case_key_is_derived() -> None:
    """产出件不含姓名 / 床号 / 身份证；case_key 是 HMAC 派生而非原始住院号。"""

    with StubApiServer([_item(1, inpatient_no="<INPATIENT_NO_0001>")]) as stub:
        result = ApiAdapter(_config(stub.base_url)).read()

    record = result.records[0]
    assert "<INPATIENT_NO_0001>" not in record.case_key
    assert len(record.case_key.split("#")[0]) == 16
    dumped = json.dumps(record.as_row(), ensure_ascii=False, default=str)
    for forbidden in ("姓名", "床号", "身份证"):
        assert forbidden not in dumped


def test_rest_snapshot_written_per_page(tmp_path: Path) -> None:
    """逐页原始报文快照落盘，便于复现。"""

    items = [_item(i) for i in range(1, 4)]
    with StubApiServer(items, page_size=2) as stub:
        result = ApiAdapter(_config(stub.base_url), snapshot_dir=tmp_path).read()

    assert (tmp_path / "page-001.json").exists()
    assert (tmp_path / "page-002.json").exists()
    assert len(result.snapshots) == 2
    payload = json.loads((tmp_path / "page-001.json").read_text(encoding="utf-8"))
    assert payload["items"][0]["msg_control_id"] == "MSG-0001"


def test_rest_and_file_paths_agree_on_case_keys(tmp_path: Path) -> None:
    """同一份培养视图数据，REST 与文件投递两条路读出的病例主键集合一致。"""

    rows = list(csv.DictReader(CULTURE_CSV.open(encoding="utf-8-sig")))
    items: list[dict[str, object]] = []
    for index, row in enumerate(rows, start=1):
        items.append(
            {
                "msg_control_id": f"MSG-{index:04d}",
                "标本号": row["标本号"],
                "标本类型": row["标本类型"],
                "病原体名称": row["病原体名称"],
                "送检日期": row["送检日期"],
                "回报时间": row["回报时间"],
                "住院号": row["住院号"],
                "住院次数": int(row["住院次数"]),
                "科室编码": row["科室编码"],
                "科室名称": row["科室名称"],
            }
        )

    with StubApiServer(items, page_size=50) as stub:
        rest = ApiAdapter(_config(stub.base_url)).read()
        base_url = stub.base_url

    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / "培养视图.csv").write_text(
        CULTURE_CSV.read_text(encoding="utf-8-sig"), encoding="utf-8"
    )
    files = FileAdapter(_config(base_url), inbox_dir=inbox).read()

    assert {r.case_key for r in rest.records} == {r.case_key for r in files.records}
    assert {(r.specimen_no, r.pathogen_name) for r in rest.records} == {
        (r.specimen_no, r.pathogen_name) for r in files.records
    }


# ---------------------------------------------------------------------------
# 失败路径 1：401 token 过期
# ---------------------------------------------------------------------------


def test_401_token_expired_is_not_retried_with_old_token() -> None:
    """token 过期 → 记 LIS_API_TOKEN_EXPIRED，提示重新取 token，且不静默重试。"""

    with StubApiServer([_item(1)], token="right-token") as stub:
        adapter = ApiAdapter(_config(stub.base_url, token="expired-token"))
        result = adapter.read()

    assert ApiErrorCode.LIS_API_TOKEN_EXPIRED in _codes(result)
    assert result.records == []
    assert result.rejected_batch
    issue = next(i for i in result.issues if i.error_code == ApiErrorCode.LIS_API_TOKEN_EXPIRED)
    assert issue.retryable is False
    assert "重新申请 token" in issue.detail
    # 只发了一次请求：不得拿旧 token 静默重试
    assert len(stub.requests) == 1


# ---------------------------------------------------------------------------
# 失败路径 2：超时
# ---------------------------------------------------------------------------


def test_timeout_marks_page_and_keeps_already_fetched_records() -> None:
    """第 2 页超时 → 已取到的第 1 页照常入库，超时页带页码记为待补取。"""

    items = [_item(i) for i in range(1, 5)]
    with StubApiServer(items, page_size=2, slow_page=2, slow_seconds=1.0) as stub:
        adapter = ApiAdapter(_config(stub.base_url), timeout_s=0.25)
        result = adapter.read()

    assert ApiErrorCode.LIS_API_TIMEOUT in _codes(result)
    assert result.pages_fetched == [1]
    assert len(result.records) == 2  # 已取到的页照常入库
    assert result.missing_pages == [2]
    issue = next(i for i in result.issues if i.error_code == ApiErrorCode.LIS_API_TIMEOUT)
    assert "第 2 页" in issue.detail
    assert issue.retryable is True


# ---------------------------------------------------------------------------
# 失败路径 3：部分成功
# ---------------------------------------------------------------------------


def test_partial_success_keeps_fetched_pages_and_marks_missing() -> None:
    """第 2 页 5xx → 第 1 页照常入库，缺失页记为「待补取」，不得把半批当全批。"""

    items = [_item(i) for i in range(1, 6)]
    with StubApiServer(items, page_size=2, fail_page=2, fail_status=503) as stub:
        result = ApiAdapter(_config(stub.base_url)).read()

    assert ApiErrorCode.LIS_API_SERVER_ERROR in _codes(result)
    assert ApiErrorCode.LIS_API_PAGE_MISSING in _codes(result)
    assert result.pages_fetched == [1]
    assert len(result.records) == 2
    assert result.missing_pages == [2, 3]
    assert result.partial is True
    assert result.rejected_batch is False
    page_issue = next(i for i in result.issues if i.error_code == ApiErrorCode.LIS_API_PAGE_MISSING)
    assert "2" in page_issue.detail and "3" in page_issue.detail
    assert page_issue.retryable is True


# ---------------------------------------------------------------------------
# 失败路径 4：幂等重投
# ---------------------------------------------------------------------------


def test_duplicate_msg_control_id_produces_one_record() -> None:
    """同一条 msg_control_id 重复投递 → 只产出一条记录 + 去重计数。"""

    items = [_item(1, msg_control_id="MSG-DUP"), _item(2, msg_control_id="MSG-DUP")]
    with StubApiServer(items, page_size=10) as stub:
        result = ApiAdapter(_config(stub.base_url)).read()

    assert len(result.records) == 1
    assert result.duplicate_messages == 1
    assert ApiErrorCode.LIS_API_DUPLICATE_MESSAGE in _codes(result)


def test_replayed_batch_does_not_duplicate_candidates() -> None:
    """整批重投（同一批再投一次）→ 候选不产生第二条。"""

    store = InMemoryDedupeStore()
    items = [_item(1), _item(2)]
    with StubApiServer(items, page_size=10) as stub:
        first = ApiAdapter(_config(stub.base_url), dedupe_store=store).read()
        second = ApiAdapter(_config(stub.base_url), dedupe_store=store).read()

    assert len(first.records) == 2
    assert second.records == []
    assert second.duplicate_messages == 2
    assert ApiErrorCode.LIS_API_DUPLICATE_MESSAGE in _codes(second)


# ---------------------------------------------------------------------------
# 失败路径 5：HL7 段缺失
# ---------------------------------------------------------------------------


def test_hl7_missing_obx_segment_points_at_the_segment() -> None:
    """报文缺 OBX 段 → HL7_MISSING_SEGMENT，并指明缺哪一段。"""

    text = (HL7_DIR / "MSG-0002.hl7").read_text(encoding="utf-8")
    with pytest.raises(Exception) as excinfo:
        parse_oru_r01(text, source="MSG-0002.hl7")

    error = excinfo.value
    assert error.code == Hl7ErrorCode.HL7_MISSING_SEGMENT
    assert error.segment == "OBX"
    assert "OBX" in error.message
    assert error.as_issue().error_code == Hl7ErrorCode.HL7_MISSING_SEGMENT


def test_hl7_bad_message_type_is_rejected() -> None:
    """非 ORU 报文（ADT）→ HL7_BAD_MESSAGE_TYPE。"""

    text = (HL7_DIR / "MSG-0003.hl7").read_text(encoding="utf-8")
    with pytest.raises(Exception) as excinfo:
        parse_oru_r01(text, source="MSG-0003.hl7")
    assert excinfo.value.code == Hl7ErrorCode.HL7_BAD_MESSAGE_TYPE


def test_hl7_message_ingestion_keeps_other_messages(tmp_path: Path) -> None:
    """一条报文缺段 → 记问题；同批其余报文照常入库。"""

    good = (HL7_DIR / "MSG-0001.hl7").read_text(encoding="utf-8")
    bad = (HL7_DIR / "MSG-0002.hl7").read_text(encoding="utf-8")
    items = [{"hl7": good}, {"hl7": bad}]

    with StubApiServer(items, page_size=10) as stub:
        result = ApiAdapter(_config(stub.base_url)).read()

    assert len(result.records) == 1
    assert Hl7ErrorCode.HL7_MISSING_SEGMENT in _codes(result)


def test_hl7_dropped_files_are_read_from_inbox(tmp_path: Path) -> None:
    """前置机落盘目录 → 逐份解析；缺段报文记问题，不静默丢弃。"""

    inbox = tmp_path / "hl7_inbox"
    inbox.mkdir()
    for name in ("MSG-0001.hl7", "MSG-0002.hl7", "MSG-0003.hl7"):
        (inbox / name).write_text((HL7_DIR / name).read_text(encoding="utf-8"), encoding="utf-8")

    adapter = ApiAdapter(_config("http://127.0.0.1:1"))
    result = adapter.read_hl7_dir(inbox)

    assert len(result.records) == 1
    codes = _codes(result)
    assert Hl7ErrorCode.HL7_MISSING_SEGMENT in codes
    assert Hl7ErrorCode.HL7_BAD_MESSAGE_TYPE in codes


def test_hl7_missing_drop_directory_is_reported() -> None:
    """落盘目录不存在 → 明确报错，不静默返回空。"""

    result = ApiAdapter(_config("http://127.0.0.1:1")).read_hl7_dir(Path("/tmp/不存在的目录-xyz"))
    assert result.records == []
    assert len(result.issues) == 1
    assert "不存在" in result.issues[0].detail


# ---------------------------------------------------------------------------
# HL7 字段映射
# ---------------------------------------------------------------------------


def test_hl7_oru_r01_field_mapping() -> None:
    """OBR 取标本与送检 / 回报时间，OBX 取病原体与药敏，MSH-10 取消息控制号。"""

    text = (HL7_DIR / "MSG-0001.hl7").read_text(encoding="utf-8")
    message = parse_oru_r01(text, source="MSG-0001.hl7")

    assert message.msg_control_id == "MSG-0001"
    assert message.message_type.startswith("ORU")
    assert message.specimen_no == "SPECIMEN_NO_0001"
    assert message.specimen_type == "痰液"
    assert message.inpatient_no == "<INPATIENT_NO_0001>"
    assert message.inpatient_times == 1
    assert message.dept_name == "呼吸内科"
    assert message.dept_code == "0301"
    assert message.culture_send_date is not None
    assert message.culture_send_date.isoformat() == "2026-01-20"
    assert message.culture_report_time is not None
    assert message.culture_report_time.isoformat() == "2026-01-23T09:00:00"
    assert message.pathogen_name == "铜绿假单胞菌"
    assert message.susceptibility == [
        {"drug": "头孢曲松", "result": "敏感"},
        {"drug": "美罗培南", "result": "耐药"},
    ]
    assert message.missing_fields == []


def test_hl7_cr_separators_are_supported() -> None:
    """前置机用 CR 作段结束符 → 解析结果与 LF 版一致。"""

    text = (HL7_DIR / "MSG-0001.hl7").read_text(encoding="utf-8")
    cr_text = text.replace("\n", "\r")
    message = parse_oru_r01(cr_text, source="MSG-0001.hl7")
    assert message.specimen_no == "SPECIMEN_NO_0001"
    assert message.pathogen_name == "铜绿假单胞菌"


def test_hl7_pid_extra_components_are_dropped() -> None:
    """PID-3 除住院号外的分量（姓名 / 身份证）一律丢弃，不进任何产出件。"""

    text = (HL7_DIR / "MSG-0001.hl7").read_text(encoding="utf-8")
    message = parse_oru_r01(text, source="MSG-0001.hl7")
    facts = message.to_facts()
    assert facts["inpatient_no"] == "<INPATIENT_NO_0001>"
    dumped = json.dumps(facts, ensure_ascii=False, default=str)
    assert "身份证" not in dumped


def test_hl7_message_without_inpatient_visit_is_not_guessed() -> None:
    """报文缺住院号 / 住院次数 → 不猜：case_key 为空并记问题，不入库。"""

    text = (HL7_DIR / "MSG-0001.hl7").read_text(encoding="utf-8")
    stripped = "\n".join(
        line for line in text.splitlines() if not line.startswith(("PID|", "PV1|"))
    )
    items = [{"hl7": stripped}]
    with StubApiServer(items, page_size=10) as stub:
        result = ApiAdapter(_config(stub.base_url)).read()

    assert result.records == []
    assert ApiErrorCode.LIS_API_ITEM_INVALID in _codes(result)


# ---------------------------------------------------------------------------
# 凭据纪律与响应结构
# ---------------------------------------------------------------------------


def test_missing_credentials_are_not_silently_defaulted() -> None:
    """缺 LIS_BASE_URL / LIS_TOKEN → 明确报错，不落到本地默认端点。"""

    result = ApiAdapter(_config(None, token=None)).read()
    assert result.records == []
    assert ApiErrorCode.LIS_API_CREDENTIAL_MISSING in _codes(result)
    issue = next(i for i in result.issues if i.error_code == ApiErrorCode.LIS_API_CREDENTIAL_MISSING)
    assert "LIS_BASE_URL" in issue.detail and "LIS_TOKEN" in issue.detail


def test_bad_response_shape_is_reported() -> None:
    """响应体不是约定结构 → LIS_API_BAD_RESPONSE，该页不猜字段。"""

    with StubApiServer([_item(1)], bad_shape_page=1) as stub:
        result = ApiAdapter(_config(stub.base_url)).read()

    assert ApiErrorCode.LIS_API_BAD_RESPONSE in _codes(result)
    assert result.records == []
    assert result.missing_pages == [1]


def test_non_json_response_is_reported() -> None:
    """响应体不是合法 JSON → LIS_API_BAD_RESPONSE。"""

    with StubApiServer([_item(1)], bad_json_page=1) as stub:
        result = ApiAdapter(_config(stub.base_url)).read()

    assert ApiErrorCode.LIS_API_BAD_RESPONSE in _codes(result)


def test_unreachable_endpoint_is_reported() -> None:
    """连不上 → LIS_API_UNREACHABLE，可重投。"""

    result = ApiAdapter(_config("http://127.0.0.1:1")).read()
    assert ApiErrorCode.LIS_API_UNREACHABLE in _codes(result)
    issue = next(i for i in result.issues if i.error_code == ApiErrorCode.LIS_API_UNREACHABLE)
    assert issue.retryable is True


def test_no_token_literal_in_source() -> None:
    """凭据纪律：源码里不出现 token 字面量，token 只从环境变量读。"""

    source = (PROJECT_ROOT / "src" / "infection_scan" / "ingest" / "api_adapter.py").read_text(
        encoding="utf-8"
    )
    assert "Bearer " in source  # 只允许拼接形式，不允许内置 token
    for literal in ("test-lis-token", "sk-", "eyJ"):
        assert literal not in source
    assert "os.environ" not in source  # 凭据统一由 Config 装载
    assert "config.lis_token" in source


def test_timeout_is_configurable_via_env() -> None:
    """超时上限可配（环境变量 INFECTION_SCAN_API_TIMEOUT_S）。"""

    config = Config.from_env({"INFECTION_SCAN_API_TIMEOUT_S": "3.5"})
    assert config.infection_scan_api_timeout_s == 3.5
    config = Config.from_env({"INFECTION_SCAN_API_TIMEOUT_S": "不是数字"})
    assert config.infection_scan_api_timeout_s == 20.0
