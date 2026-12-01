"""检验科 xlsx / csv / .xls 文件投递 adapter 的验收测试（取数形态②）。

覆盖 spec.md「取数形态清单」形态②要求的全部失败路径与真实形态：

1. **GB18030 生僻字** → 编码探测走到 gb18030，生僻字不丢、不被替换字符污染
2. **多表头合并单元格** → 摊平成叶子列名；表头行判定依据可复核
3. **缺列** → **整批拒收**（不按位置猜列），给出期望列 vs 实际列对照
4. **空值脏行** → 进待人工处理清单（带行号）
5. **重复行** → 按业务键去重并记去重条数
6. **Excel 日期序列号** → 还原成真实日期
7. **`.xls` 旧格式** → 按**内容**嗅探判型（实为 HTML 表格编码）

外加：投递目录不存在、编码探测全败（给「第 N 行第 M 列」坐标）、日期越界、
多形态混投一致、同号不同次判两例、case_key 脱敏、产出件无 PII、CLI 端到端。
"""

from __future__ import annotations

import csv
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from infection_scan.config import Config
from infection_scan.ingest.file_adapter import (
    EXPECTED_DELIVERY_COLUMNS,
    FileAdapter,
    FileErrorCode,
    decode_bytes,
)
from infection_scan.normalize import EXPECTED_COLUMNS

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SAMPLES = PROJECT_ROOT / "tests" / "samples"
FACTS_PATH = SAMPLES / "语料_病例事实.jsonl"
SECRET = "file-adapter-case-key-secret"

#: GB18030 专有字符（GBK 编不出）—— 用来逼出 gb18030 分支
GB18030_ONLY_CHAR = "\U0002b740"

DELIVERY_HEADER = [
    "标本号",
    "标本类型",
    "病原体名称",
    "药物名称",
    "敏感结果",
    "送检日期",
    "回报时间",
    "住院号",
    "住院次数",
    "科室编码",
    "科室名称",
]


def _config(**overrides: str) -> Config:
    env = {"CASE_KEY_SECRET": SECRET}
    env.update(overrides)
    return Config.from_env(env)


def _inbox(tmp_path: Path, *names: str) -> Path:
    """建一个投递目录并拷入指定的语料文件。"""

    inbox = tmp_path / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    for name in names:
        shutil.copy(SAMPLES / name, inbox / name)
    return inbox


def _facts() -> list[dict]:
    """语料病例事实（只含事实与噪声标签，无判定标签）。"""

    with FACTS_PATH.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle]


def _issue(result, code: str):
    matches = [issue for issue in result.issues if issue.error_code == code]
    assert matches, f"期望出现 {code}，实际错误码：{sorted({i.error_code for i in result.issues})}"
    return matches


# ---------------------------------------------------------------------------
# 正常路径
# ---------------------------------------------------------------------------


def test_real_shape_xlsx_delivery_produces_records(tmp_path):
    """真实形态 xlsx → 统一 CaseRecord；表头行不是标题行。"""

    inbox = _inbox(tmp_path, "语料_主集_真实形态.xlsx")
    result = FileAdapter(_config(), inbox_dir=inbox).read()

    state = result.file_state("语料_主集_真实形态.xlsx")
    assert state is not None
    assert state.status == "ok"
    assert state.format == "xlsx"
    assert state.header_row == 2, "第 1 行是标题，第 2 行才是表头"
    assert len(result.records) == 406

    first = result.records[0]
    assert first.specimen_no == "<SPECIMEN_NO_0001>"
    assert first.pathogen_name == "铜绿假单胞菌"
    assert first.culture_send_date == dt.date(2026, 2, 1)
    assert first.culture_report_time == dt.datetime(2026, 2, 3, 7, 0)
    assert first.dept_name == "呼吸内科"


def test_merged_header_is_flattened_to_leaf_columns(tmp_path):
    """多表头合并单元格 → 摊平成叶子列名，组名不得当列名。"""

    inbox = _inbox(tmp_path, "语料_主集_合并表头.xlsx")
    result = FileAdapter(_config(), inbox_dir=inbox).read()

    state = result.file_state("语料_主集_合并表头.xlsx")
    assert state is not None and state.status == "ok"
    assert state.header_row == 3, "两级表头：第 2 行是组名，第 3 行才是叶子表头"
    assert set(EXPECTED_DELIVERY_COLUMNS).issubset(set(state.columns))
    assert "标本信息" not in state.columns, "合并区域的组名不能当列名"
    assert "药敏" not in state.columns

    # 与单行表头那份读出的病例集合必须一致（表头形态不同，数据相同）
    plain_inbox = _inbox(tmp_path / "plain", "语料_主集_真实形态.xlsx")
    plain = FileAdapter(_config(), inbox_dir=plain_inbox).read()
    assert {r.case_key for r in result.records} == {r.case_key for r in plain.records}


def test_utf8_sig_csv_delivery_is_read(tmp_path):
    """UTF-8-BOM CSV → 与 xlsx 读出同一批病例。"""

    inbox = _inbox(tmp_path, "语料_主集.csv")
    result = FileAdapter(_config(), inbox_dir=inbox).read()

    state = result.file_state("语料_主集.csv")
    assert state is not None and state.status == "ok"
    assert state.format == "csv"
    assert state.encoding == "utf-8-sig"
    assert state.header_row == 1
    assert len(result.records) == 406


def test_old_xls_is_sniffed_as_html_table_by_content(tmp_path):
    """旧版 .xls 实为 HTML 表格编码 → 判型按内容，不按扩展名。"""

    raw = (SAMPLES / "语料_主集_旧格式.xls").read_bytes()
    assert raw[:6].lower() == b"<html ", "语料里的 .xls 确实是 HTML 表格编码"

    inbox = _inbox(tmp_path, "语料_主集_旧格式.xls")
    result = FileAdapter(_config(), inbox_dir=inbox).read()

    state = result.file_state("语料_主集_旧格式.xls")
    assert state is not None and state.status == "ok"
    assert state.format == "html_table", "扩展名是 .xls，内容是 HTML —— 必须按内容判型"
    assert state.encoding == "gbk"
    assert len(result.records) == 406
    # 单元格里的尖括号占位串不能被 HTML 解析器当成标签吃掉
    assert result.records[0].specimen_no == "<SPECIMEN_NO_0001>"


def test_mixed_formats_in_one_inbox_agree(tmp_path):
    """一个投递目录里混放三种形态 → 三份都读到，且病例集合一致。"""

    inbox = _inbox(
        tmp_path,
        "语料_主集_真实形态.xlsx",
        "语料_主集.csv",
        "语料_主集_旧格式.xls",
    )
    result = FileAdapter(_config(), inbox_dir=inbox).read()

    assert [state.status for state in result.file_states] == ["ok", "ok", "ok"]
    assert {state.format for state in result.file_states} == {"xlsx", "csv", "html_table"}
    assert len(result.records) == 406 * 3

    keys_by_file: dict[str, set[str]] = {}
    for state in result.file_states:
        keys_by_file[state.source] = {r.case_key for r in result.records}
    assert len({frozenset(keys) for keys in keys_by_file.values()}) == 1


def test_case_key_is_hmac_derived_and_differs_by_inpatient_times(tmp_path):
    """case_key = HMAC(住院号)+住院次数；同号不同次 → 两例，不合并。"""

    facts = _facts()
    readmitted = next(f for f in facts if "SAME_INPATIENT_DIFF_TIMES" in f["noise_types"])
    inpatient_no = readmitted["input"]["inpatient_no"]
    sibling = next(
        f
        for f in facts
        if f["input"]["inpatient_no"] == inpatient_no
        and f["input"]["inpatient_times"] != readmitted["input"]["inpatient_times"]
    )

    inbox = _inbox(tmp_path, "语料_主集_真实形态.xlsx")
    result = FileAdapter(_config(), inbox_dir=inbox).read()
    by_specimen = {r.specimen_no: r for r in result.records}

    first = by_specimen[readmitted["input"]["specimen_no"]]
    second = by_specimen[sibling["input"]["specimen_no"]]
    assert first.case_key != second.case_key, "同住院号不同住院次数必须判为两例"
    assert first.case_key.endswith(f"#{readmitted['input']['inpatient_times']}")
    assert second.case_key.endswith(f"#{sibling['input']['inpatient_times']}")
    for record in (first, second):
        assert re.fullmatch(r"[0-9a-f]{16}#\d+", record.case_key)
        assert inpatient_no not in record.case_key, "case_key 不得含原始住院号"


# ---------------------------------------------------------------------------
# 失败路径
# ---------------------------------------------------------------------------


def test_missing_column_rejects_whole_batch(tmp_path):
    """缺期望列 → 整批拒收，并给出期望列 vs 实际列对照。"""

    inbox = _inbox(tmp_path, "语料_主集_缺列.xlsx")
    result = FileAdapter(_config(), inbox_dir=inbox).read()

    assert result.records == [], "缺列的批次不得产出任何病例事实"
    issue = _issue(result, FileErrorCode.FILE_MISSING_COLUMN)[0]
    assert "敏感结果" in issue.detail
    assert "实际列" in issue.detail and "住院号" in issue.detail
    assert result.rejected_batch is True

    state = result.file_state("语料_主集_缺列.xlsx")
    assert state is not None and state.status == "rejected"
    assert state.error_code == FileErrorCode.FILE_MISSING_COLUMN


def test_csv_missing_column_is_also_rejected(tmp_path):
    """CSV 形态同样按列名校验，不按位置猜列。"""

    inbox = tmp_path / "inbox"
    inbox.mkdir()
    header = [name for name in DELIVERY_HEADER if name != "住院次数"]
    with (inbox / "缺列回报.csv").open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerow(["<SPECIMEN_NO_1>", "痰液", "铜绿假单胞菌", "阿米卡星", "敏感",
                         "2026-01-01", "2026-01-02 08:00", "0301", "呼吸内科"])

    result = FileAdapter(_config(), inbox_dir=inbox).read()
    assert result.records == []
    issue = _issue(result, FileErrorCode.FILE_MISSING_COLUMN)[0]
    assert "住院次数" in issue.detail


def test_empty_rows_go_to_pending_list_with_row_number(tmp_path):
    """空值脏行 → 待人工处理清单，带行号，不静默丢弃。"""

    inbox = _inbox(tmp_path, "语料_主集_真实形态.xlsx")
    result = FileAdapter(_config(), inbox_dir=inbox).read()

    empties = _issue(result, FileErrorCode.FILE_EMPTY_ROW)
    assert len(empties) == 32
    assert all(issue.row and issue.row > 0 for issue in empties)
    assert all(issue.source == "语料_主集_真实形态.xlsx" for issue in empties)
    assert all("空值行" in issue.detail for issue in empties)


def test_duplicate_rows_are_deduped_and_counted(tmp_path):
    """重复行 → 按业务键去重并记去重条数。"""

    inbox = _inbox(tmp_path, "语料_主集_真实形态.xlsx")
    result = FileAdapter(_config(), inbox_dir=inbox).read()

    duplicates = _issue(result, FileErrorCode.FILE_DUPLICATE_ROW)
    assert result.duplicate_rows == len(duplicates) == 24
    assert all(issue.row and issue.row > 0 for issue in duplicates)
    assert all("标本号+病原体+送检日期" in issue.detail for issue in duplicates)


def test_multi_drug_rows_expand_and_only_true_duplicates_are_dropped(tmp_path):
    """同一标本多行药敏 → 展开成一条病例事实的多条药敏，不是重复行。"""

    inbox = tmp_path / "inbox"
    inbox.mkdir()
    with (inbox / "多药敏回报.csv").open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(DELIVERY_HEADER)
        base = ["<SPECIMEN_NO_1>", "痰液", "铜绿假单胞菌"]
        tail = ["2026-01-01", "2026-01-02 08:00", "<INPATIENT_NO_1>", "1", "0301", "呼吸内科"]
        writer.writerow(base + ["阿米卡星", "敏感"] + tail)
        writer.writerow(base + ["头孢他啶", "耐药"] + tail)
        writer.writerow(base + ["阿米卡星", "敏感"] + tail)  # 真重复行

    result = FileAdapter(_config(), inbox_dir=inbox).read()

    assert len(result.records) == 1, "一个标本-病原体只产出一条病例事实"
    record = result.records[0]
    assert [(d["drug"], d["result"]) for d in record.susceptibility] == [
        ("阿米卡星", "敏感"),
        ("头孢他啶", "耐药"),
    ]
    assert result.duplicate_rows == 1
    duplicates = _issue(result, FileErrorCode.FILE_DUPLICATE_ROW)
    assert len(duplicates) == 1 and duplicates[0].row == 4


def test_excel_serial_date_is_restored(tmp_path):
    """Excel 日期序列号 → 还原成真实日期（不按序号猜）。"""

    facts = _facts()
    serial_case = next(f for f in facts if "EXCEL_SERIAL" in f["noise_types"])
    expected = dt.date.fromisoformat(serial_case["input"]["culture_send_date"])

    inbox = _inbox(tmp_path, "语料_主集_真实形态.xlsx")
    result = FileAdapter(_config(), inbox_dir=inbox).read()

    record = next(
        r for r in result.records if r.specimen_no == serial_case["input"]["specimen_no"]
    )
    assert record.culture_send_date == expected


def test_undecodable_file_reports_encoding_error_with_coordinates(tmp_path):
    """三种编码都解不出 → FILE_ENCODING_ERROR，并给「第 N 行第 M 列」。"""

    inbox = tmp_path / "inbox"
    inbox.mkdir()
    # 表头用 ASCII（三种编码解出来一致，字节对齐不受影响），第 2 行首字节是非法前导字节
    (inbox / "坏编码.csv").write_bytes(
        b"specimen,pathogen,send_date\n" + b"\x81\x20" + b"x,y,z\n"
    )

    result = FileAdapter(_config(), inbox_dir=inbox).read()

    assert result.records == []
    issue = _issue(result, FileErrorCode.FILE_ENCODING_ERROR)[0]
    assert issue.row == 2, "出错字节在第 2 行"
    assert issue.column == "1", "出错字节在第 1 列"
    assert "第 2 行第 1 列" in issue.detail
    assert "utf-8-sig" in issue.detail and "gb18030" in issue.detail
    state = result.file_state("坏编码.csv")
    assert state is not None and state.status == "rejected"


def test_gb18030_delivery_keeps_rare_characters(tmp_path):
    """GB18030 生僻字 → 走 gb18030 分支，生僻字不丢。"""

    raw = (SAMPLES / "语料_主集_GB18030.csv").read_bytes()
    with pytest.raises(UnicodeDecodeError):
        raw.decode("gbk")  # GBK 解不出 → 没有 gb18030 分支这份文件根本读不了

    text, encoding = decode_bytes(raw, source="语料_主集_GB18030.csv")
    assert encoding == "gb18030"
    assert GB18030_ONLY_CHAR in text, "GB18030 专有字不能被吞掉或替换"

    inbox = _inbox(tmp_path, "语料_主集_GB18030.csv")
    result = FileAdapter(_config(), inbox_dir=inbox).read()

    state = result.file_state("语料_主集_GB18030.csv")
    assert state is not None and state.status == "ok"
    assert state.encoding == "gb18030", "GBK 编不出的字符逼出 gb18030 分支"

    # 与 UTF-8 版读出的病例集合一致（编码不同，数据相同）
    utf8_inbox = _inbox(tmp_path / "utf8", "语料_主集.csv")
    utf8_result = FileAdapter(_config(), inbox_dir=utf8_inbox).read()
    assert {r.case_key for r in result.records} == {r.case_key for r in utf8_result.records}


def test_date_outside_window_is_rejected_as_bad_date(tmp_path):
    """日期换算/解析落在合理区间外 → FILE_BAD_DATE（行号 + 列名）。"""

    inbox = tmp_path / "inbox"
    inbox.mkdir()
    with (inbox / "越界日期.csv").open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(DELIVERY_HEADER)
        writer.writerow(
            ["<SPECIMEN_NO_1>", "痰液", "铜绿假单胞菌", "阿米卡星", "敏感",
             "2199-01-01", "2199-01-02 08:00", "<INPATIENT_NO_1>", "1", "0301", "呼吸内科"]
        )

    result = FileAdapter(_config(), inbox_dir=inbox).read()

    assert result.records == []
    issue = _issue(result, FileErrorCode.FILE_BAD_DATE)[0]
    assert issue.row == 2
    assert issue.column == "送检日期"
    assert "2100-12-31" in issue.detail


def test_missing_inbox_directory_is_reported_and_retryable(tmp_path):
    """投递目录不存在 → 整批挂起，可重投。"""

    result = FileAdapter(_config(), inbox_dir=tmp_path / "没有这个目录").read()

    assert result.records == []
    issue = _issue(result, FileErrorCode.FILE_INBOX_NOT_FOUND)[0]
    assert issue.retryable is True
    assert result.rejected_batch is True


def test_unsupported_suffix_is_reported_not_silently_skipped(tmp_path):
    """看着像数据但形态不支持 → 明确报错，不静默跳过。"""

    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / "回报说明.txt").write_text("检验科导出说明", encoding="utf-8")

    result = FileAdapter(_config(), inbox_dir=inbox).read()

    issue = _issue(result, FileErrorCode.FILE_UNSUPPORTED_FORMAT)[0]
    assert issue.source == "回报说明.txt"
    state = result.file_state("回报说明.txt")
    assert state is not None and state.status == "skipped"


def test_one_broken_file_does_not_block_the_others(tmp_path):
    """部分失败不阻断其余：坏文件被拒，好文件的记录照常产出。"""

    inbox = _inbox(tmp_path, "语料_主集.csv")
    (inbox / "坏编码.csv").write_bytes(b"\x81\x20\xfe\xff")

    result = FileAdapter(_config(), inbox_dir=inbox).read()

    assert len(result.records) == 406, "好文件的病例事实照常入库"
    _issue(result, FileErrorCode.FILE_ENCODING_ERROR)
    assert result.rejected_batch is False, "只有一份坏文件，不构成整批拒收"


# ---------------------------------------------------------------------------
# 契约与脱敏
# ---------------------------------------------------------------------------


def test_expected_columns_share_one_source_with_normalize():
    """期望列只有一份真源（与 normalize 同源），避免两处漂移。"""

    assert EXPECTED_DELIVERY_COLUMNS == EXPECTED_COLUMNS


def test_header_basis_is_recorded_for_review(tmp_path):
    """表头行判定依据要留痕：出了「表头认错」的问题时院方要看这句话。"""

    inbox = _inbox(tmp_path, "语料_主集_合并表头.xlsx")
    result = FileAdapter(_config(), inbox_dir=inbox).read()

    state = result.file_state("语料_主集_合并表头.xlsx")
    assert state is not None
    assert "表头行取第 3 行" in state.header_basis
    assert "唯一值最多" in state.header_basis


def test_header_basis_is_written_to_log(tmp_path, caplog):
    """表头判定依据要写进日志（院方排障时看得到，不必翻代码）。"""

    import logging

    caplog.set_level(logging.INFO, logger="infection_scan.ingest.file_adapter")
    inbox = _inbox(tmp_path, "语料_主集_合并表头.xlsx")
    FileAdapter(_config(), inbox_dir=inbox).read()

    assert any(
        "表头行取第 3 行" in record.getMessage() for record in caplog.records
    ), "表头判定依据必须进日志"


def test_records_carry_no_patient_identifiers(tmp_path):
    """产出件不含姓名 / 床号 / 身份证等可识别明细。"""

    inbox = _inbox(tmp_path, "语料_主集_真实形态.xlsx")
    result = FileAdapter(_config(), inbox_dir=inbox).read()

    blob = json.dumps([record.as_row() for record in result.records], ensure_ascii=False)
    for marker in ("姓名", "床号", "身份证", "患者姓名"):
        assert marker not in blob
    assert "<INPATIENT_NO_0001>" not in blob, "原始住院号不得出现在产出件里"


def test_cli_scan_inbox_runs_end_to_end(tmp_path):
    """CLI 端到端：投递目录 → 判定行 CSV，一条命令可复现。"""

    inbox = _inbox(tmp_path, "语料_主集.csv")
    out_path = tmp_path / "out" / "verdicts.csv"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(PROJECT_ROOT / "src")
    env["CASE_KEY_SECRET"] = SECRET

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "infection_scan.cli",
            "scan",
            "--inbox",
            str(inbox),
            "--out",
            str(out_path),
        ],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        env=env,
    )
    assert proc.returncode == 0, f"退出码 {proc.returncode}\n{proc.stdout}\n{proc.stderr}"
    assert out_path.exists()

    with out_path.open(encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 406
    assert all(row["basis_ref"] for row in rows), "每条判定都要带依据条款号"
    assert "投递目录" in proc.stdout
