"""住院视图统计测试（同期住院患者总数 = 发病例次率的分母）。

这一层的纪律只有两条，但都是硬纪律：

1. **分母只能来自住院视图** —— 病例基础视图里没有病原学回报，它**不产出病例
   记录**，只回答「这个监测月份同期有多少住院患者」；
2. **取不到就说取不到** —— 视图不可用时报错（不拿候选表反推一个数字凑分母）；
   日期解析不了的行**计入跳过条数**，不静默吞掉。

本文件覆盖：按入院/出院日期落月分组、住院号去重、计数基准校验、
跳过行计数、只读替身库实跑、视图不可用与字段改名的失败路径。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from fixtures.stub_db import build_stub_db, stub_dsn
from infection_scan.config import Config
from infection_scan.ingest.census import (
    CENSUS_ERROR_CODES,
    CensusError,
    ViewInpatientCensus,
    build_census,
    read_census,
)
from infection_scan.ingest.db_adapter import HIS_INPATIENT_VIEW

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_SRC_DIR = PROJECT_ROOT.parent / "github_ref" / "smolagents" / "src"


def _rows() -> list[dict[str, str]]:
    """四行住院记录（脱敏占位住院号）。"""

    return [
        {
            "住院号": "<INPATIENT_NO_A>",
            "住院次数": "1",
            "入院日期": "2026-02-01",
            "出院日期": "2026-02-09",
            "科室编码": "0301",
            "科室名称": "呼吸内科",
        },
        {
            "住院号": "<INPATIENT_NO_B>",
            "住院次数": "1",
            "入院日期": "2026-02-05",
            "出院日期": "2026-03-02",
            "科室编码": "0302",
            "科室名称": "呼吸与危重症医学科",
        },
        {
            "住院号": "<INPATIENT_NO_A>",
            "住院次数": "2",
            "入院日期": "2026-03-11",
            "出院日期": "2026-03-20",
            "科室编码": "0301",
            "科室名称": "呼吸内科",
        },
        {
            "住院号": "<INPATIENT_NO_C>",
            "住院次数": "1",
            "入院日期": "2026-03-15",
            "出院日期": "",
            "科室编码": "0501",
            "科室名称": "消化内科",
        },
    ]


class Test按监测月份统计:
    def test_按入院日期落月分组并按住院号去重(self):
        census = build_census(_rows())
        assert census.counts["2026-02"] == 2
        assert census.counts["2026-03"] == 2
        assert census.basis == "admission_date"

    def test_同一住院号不同住院次各计一人(self):
        """住院号去重是**按监测月份内**去重；换一次住院就是另一个人次。"""

        census = build_census(_rows())
        assert census.counts["2026-03"] == 2

    def test_按出院日期落月分组(self):
        census = build_census(_rows(), basis="discharge_date")
        assert census.counts["2026-02"] == 1
        assert census.counts["2026-03"] == 2

    def test_统计到的月份按升序给出(self):
        census = build_census(_rows())
        assert list(census.periods()) == ["2026-02", "2026-03"]

    def test_月份未统计到时报错而不是零(self):
        census = build_census(_rows())
        with pytest.raises(CensusError) as excinfo:
            census.count_for("2026-09")
        assert excinfo.value.code == "CENSUS_VIEW_UNAVAILABLE"


class Test计数基准:
    def test_基准非法被拒(self):
        with pytest.raises(CensusError) as excinfo:
            build_census(_rows(), basis="visit_date")
        assert excinfo.value.code == "CENSUS_BASIS_UNKNOWN"

    def test_错误码表覆盖基准错误(self):
        assert "CENSUS_BASIS_UNKNOWN" in CENSUS_ERROR_CODES


class Test脏数据不静默吞掉:
    def test_日期无法解析的行计入跳过条数(self):
        rows = _rows() + [
            {
                "住院号": "<INPATIENT_NO_D>",
                "住院次数": "1",
                "入院日期": "不详",
                "出院日期": "2026-02-09",
                "科室编码": "0301",
                "科室名称": "呼吸内科",
            }
        ]
        census = build_census(rows)
        assert census.skipped_rows == 1
        assert census.counts["2026-02"] == 2

    def test_缺住院号的行计入跳过条数(self):
        rows = _rows() + [
            {
                "住院号": "",
                "住院次数": "1",
                "入院日期": "2026-02-01",
                "出院日期": "2026-02-09",
                "科室编码": "0301",
                "科室名称": "呼吸内科",
            }
        ]
        census = build_census(rows)
        assert census.skipped_rows == 1

    def test_出院日期基准下在院患者不计入任何月份(self):
        """在院（出院日期为空）按出院日期落月无从归属 —— 计入跳过，不硬塞进某月。"""

        census = build_census(_rows(), basis="discharge_date")
        assert census.skipped_rows == 1
        assert census.counts["2026-03"] == 2


class Test只读替身库实跑:
    def test_读病例基础视图统计出各月住院患者数(self, tmp_path):
        db = build_stub_db(tmp_path / "stub.sqlite3")
        census = read_census(
            Config(his_db_dsn=stub_dsn(db), his_db_user="ro", his_db_password="")
        )
        assert census.source_view == HIS_INPATIENT_VIEW.name
        assert census.skipped_rows == 0
        assert census.counts["2026-02"] > 0
        assert sum(census.counts.values()) == 60

    def test_住院视图不可用时报错不反推分母(self):
        with pytest.raises(CensusError) as excinfo:
            read_census(Config(his_db_dsn="", his_db_user="", his_db_password=""))
        assert excinfo.value.code == "CENSUS_VIEW_UNAVAILABLE"
        assert "LIS_DB_CREDENTIAL_MISSING" in str(excinfo.value)

    def test_视图字段改名时报错并点名底层错误码(self, tmp_path):
        db = build_stub_db(
            tmp_path / "stub.sqlite3",
            column_renames={"his_case_base_view": {"入院日期": "入科日期"}},
        )
        with pytest.raises(CensusError) as excinfo:
            read_census(
                Config(his_db_dsn=stub_dsn(db), his_db_user="ro", his_db_password="")
            )
        assert excinfo.value.code == "CENSUS_VIEW_UNAVAILABLE"
        assert "LIS_VIEW_COLUMN_RENAMED" in str(excinfo.value)

    def test_统计结果不含可识别明细(self, tmp_path):
        db = build_stub_db(tmp_path / "stub.sqlite3")
        census = read_census(
            Config(his_db_dsn=stub_dsn(db), his_db_user="ro", his_db_password="")
        )
        blob = repr(dict(census.counts))
        for field in ("姓名", "床号", "身份证"):
            assert field not in blob
