"""竖切验收：真实形态病原学回报 → 带依据的判定行 → 落盘产物。

覆盖本任务承诺的四类东西：

* 真实形态输入（多表头合并单元格 / GB18030 生僻字 / Excel 日期序列号 /
  空值脏行 / 重复行 / 必填列缺失）
* 四值结论中本轮可出现的 complete / missing / undetermined（conflict 需多来源，
  由后续冲突检测任务覆盖）
* 每条结论必带 basis_ref / source_views / duration_ms
* 脏数据不被静默丢弃：进待人工处理清单，且定位到行号与列名
"""

from __future__ import annotations

import csv
from pathlib import Path

import pytest

from infection_scan.checkers.rules import check_culture_core
from infection_scan.cli import main
from infection_scan.normalize import (
    IngestErrorCode,
    derive_case_key,
    read_culture_report_xlsx,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SAMPLE = PROJECT_ROOT / "tests" / "samples" / "培养回报_真实形态.xlsx"
SECRET = "unit-test-case-key-secret"


@pytest.fixture(scope="module")
def scan_result(tmp_path_factory):
    out_dir = tmp_path_factory.mktemp("scan")
    out_csv = out_dir / "verdicts.csv"
    pending_csv = out_dir / "pending_ingest.csv"
    exit_code = main(
        [
            "scan",
            "--sample",
            str(SAMPLE),
            "--out",
            str(out_csv),
            "--pending-out",
            str(pending_csv),
        ]
    )
    assert exit_code == 0, "scan 子命令应以 0 退出"
    with out_csv.open(encoding="utf-8-sig", newline="") as handle:
        verdicts = list(csv.DictReader(handle))
    pending: list[dict[str, str]] = []
    if pending_csv.exists():
        with pending_csv.open(encoding="utf-8-sig", newline="") as handle:
            pending = list(csv.DictReader(handle))
    return {"verdicts": verdicts, "pending": pending, "out_csv": out_csv}


def test_scan_produces_verdict_rows(scan_result):
    """一条命令产出至少 1 条判定，且每条都带依据条款号。"""

    verdicts = scan_result["verdicts"]
    assert len(verdicts) >= 1
    for row in verdicts:
        assert row["case_key"], "结论必须带 case_key"
        assert row["basis_ref"], "结论必须带依据条款号"
        assert "WS/T 312—2023" in row["basis_ref"], "依据须指向 WS/T 312—2023"
        assert row["source_views"], "结论必须带来源视图清单"
        assert float(row["duration_ms"]) >= 0.0


def test_verdicts_cover_four_value_semantics(scan_result):
    """本轮样例应同时出现 complete / missing / undetermined 三种结论。"""

    verdicts = {row["verdict"] for row in scan_result["verdicts"]}
    assert "complete" in verdicts
    assert "missing" in verdicts
    assert "undetermined" in verdicts
    assert verdicts <= {"complete", "missing", "conflict", "undetermined"}


def test_empty_susceptibility_is_undetermined_not_missing(scan_result):
    """药敏整段为空 → undetermined（药敏未回报 ≠ 药敏阴性），不是 missing。"""

    rows = [r for r in scan_result["verdicts"] if "药敏整段为空" in r["detail"]]
    assert len(rows) == 1
    assert rows[0]["verdict"] == "undetermined"
    assert "附录 A.2.2" in rows[0]["basis_ref"]


def test_missing_send_date_is_missing_with_element_name(scan_result):
    """送检日期缺失 → missing，并点名缺哪个要素。"""

    rows = [r for r in scan_result["verdicts"] if r["verdict"] == "missing"]
    assert len(rows) == 1
    assert "送检日期" in rows[0]["expected_missing_elements"]


def test_dirty_rows_go_to_pending_list_with_coordinates(scan_result):
    """脏行不被静默丢弃：重复行 / 缺列 / 空值行都进待人工处理清单。"""

    codes = {row["原因码"] for row in scan_result["pending"]}
    assert IngestErrorCode.FILE_DUPLICATE_ROW in codes
    assert IngestErrorCode.FILE_MISSING_VALUE in codes
    assert IngestErrorCode.FILE_EMPTY_ROW in codes
    for row in scan_result["pending"]:
        assert row["行号"], "每条问题必须定位到行号"
        assert row["说明"], "每条问题必须有原因说明"


def test_merged_header_and_excel_serial_are_handled():
    """多表头合并单元格被摊平；Excel 日期序列号被正确还原。"""

    result = read_culture_report_xlsx(SAMPLE, case_key_secret=SECRET)
    assert result.rejected_batch is False
    assert result.header_row == 3, "表头行应是叶子表头所在行"
    assert "标本号" in result.columns and "送检日期" in result.columns

    serial_rows = [r for r in result.records if r.specimen_no == "<SPECIMEN_NO_0005>"]
    assert len(serial_rows) == 1
    assert serial_rows[0].culture_send_date is not None
    assert serial_rows[0].culture_send_date.year == 2026
    assert serial_rows[0].culture_send_date.month == 3
    assert serial_rows[0].culture_send_date.day == 10


def test_multi_drug_rows_group_into_one_case_record():
    """同一标本的多行药敏聚成一条病例事实，药敏结果成对保留。"""

    result = read_culture_report_xlsx(SAMPLE, case_key_secret=SECRET)
    rows = [r for r in result.records if r.specimen_no == "<SPECIMEN_NO_0001>"]
    assert len(rows) == 1
    drugs = {s["drug"]: s["result"] for s in rows[0].susceptibility}
    assert drugs == {"头孢曲松": "敏感", "美罗培南": "耐药"}


def test_case_key_is_hmac_derived_and_carries_no_raw_identifiers():
    """case_key 是 HMAC 派生值，不含住院号原文，也区分住院次数。"""

    key_a = derive_case_key("<INPATIENT_NO_A>", 1, SECRET)
    key_b = derive_case_key("<INPATIENT_NO_A>", 2, SECRET)
    assert key_a != key_b, "同住院号不同住院次数必须判为两例"
    assert "<INPATIENT_NO_A>" not in key_a
    assert key_a.endswith("#1")

    result = read_culture_report_xlsx(SAMPLE, case_key_secret=SECRET)
    for record in result.records:
        assert "<INPATIENT_NO" not in record.case_key
        assert record.dept_name  # 科室保留，床号/姓名不进来


def test_no_pii_fields_in_outputs(scan_result):
    """产出件里不出现姓名 / 床号 / 身份证等可识别字段。"""

    forbidden = ("姓名", "床号", "身份证", "门诊号")
    for row in scan_result["verdicts"] + scan_result["pending"]:
        for key, value in row.items():
            assert not any(word in key for word in forbidden), f"产出件出现可识别字段名：{key}"
            assert not any(word in str(value) for word in forbidden), f"产出件出现可识别字段值：{key}"


def test_missing_column_rejects_whole_batch(tmp_path):
    """缺期望列 → 整批拒收，给出期望列 vs 实际列。"""

    from openpyxl import Workbook

    workbook = Workbook()
    worksheet = workbook.active
    worksheet.cell(row=1, column=1, value="标本号")
    worksheet.cell(row=1, column=2, value="标本类型")
    path = tmp_path / "缺列.xlsx"
    workbook.save(path)

    result = read_culture_report_xlsx(path, case_key_secret=SECRET)
    assert result.rejected_batch is True
    assert result.records == []
    issue = result.issues[0]
    assert issue.error_code == IngestErrorCode.FILE_MISSING_COLUMN
    assert "病原体名称" in issue.detail


def test_checker_uses_declared_basis_ref():
    """判定内核与规则表共用一份依据条款号，不写死字符串。"""

    from infection_scan.checkers.rules import RULE_R2_CULTURE_CORE, basis_of

    result = read_culture_report_xlsx(SAMPLE, case_key_secret=SECRET)
    verdict = check_culture_core(result.records[0], source_views=["文件投递:测试"])
    assert verdict.basis_ref == basis_of(RULE_R2_CULTURE_CORE)
    assert verdict.basis_ref.startswith("WS/T 312—2023 附录 A.2.2@")
