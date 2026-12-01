"""三路一致性对拍样例（tests/ 数据层）。

``tests/samples/视图导出快照/`` 里的**同一批 60 例**脱敏病例，按三种载体
物化成三份输入：

===========  =====================================================  ==================
载体          物化方式                                               对应 adapter
===========  =====================================================  ==================
DB           sqlite 替身库（五张只读视图，``stub_db``）                ``db_adapter``
FILE         投递目录：培养回报 xlsx + 四份上下文导出 csv             ``file_adapter``
API          集成平台 JSON 报文项（``stub_api`` 真 HTTP 协议替身）    ``api_adapter``
===========  =====================================================  ==================

三个载体读出来必须是**同一份** ``CaseRecord``（逐字段相等，含上下文四组
列表的顺序与内容）—— 这就是 ``tests/test_conformance.py`` 断言的事。

**本模块只描述「数据长什么样」，不含任何判定口径**：三路产出的结论由判定
内核负责，对拍只比事实。

**上下文四组事实的载体映射**（与只读视图路同名字段）：

* 诊断 → ``{"name", "code", "time", "dept"}``
* 手术 → ``{"name", "code", "time", "incision_type", "dept"}``
* 抗菌药物 → ``{"name", "start", "stop", "status", "dept"}``
* 体温 → ``{"time", "value", "dept"}``
"""

from __future__ import annotations

import csv
import shutil
from pathlib import Path
from typing import Any, Mapping, Sequence

SNAPSHOT_DIR = Path(__file__).resolve().parents[1] / "samples" / "视图导出快照"

#: 只读视图路：培养视图导出 CSV
CULTURE_CSV = "LIS_培养视图.csv"

#: 文件投递路：检验科培养回报单（xlsx）
CULTURE_XLSX = "回报单_清洁版.xlsx"

#: 上下文四组的来源视图导出 CSV（文件路按这些列名判型）
CONTEXT_CSV: Mapping[str, str] = {
    "diagnosis": "HIS_诊断视图.csv",
    "operation": "HIS_手术视图.csv",
    "antibiotic": "HIS_抗菌药物医嘱视图.csv",
    "temperature": "护理_体温视图.csv",
}


def read_snapshot_csv(name: str) -> list[dict[str, str]]:
    """读一张视图导出快照 CSV，返回字典行。"""

    path = SNAPSHOT_DIR / name
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        return [dict(row) for row in csv.DictReader(handle)]


# ---------------------------------------------------------------------------
# 载体①：只读视图（sqlite 替身库）
# ---------------------------------------------------------------------------


def build_db(db_path: Path) -> Path:
    """建 sqlite 替身库（五张只读视图）。"""

    from .stub_db import build_stub_db

    return build_stub_db(Path(db_path))


# ---------------------------------------------------------------------------
# 载体②：文件投递目录
# ---------------------------------------------------------------------------


def build_file_delivery(inbox: Path) -> Path:
    """铺一个投递目录：培养回报 xlsx + 四份上下文导出 csv。

    院内真实的投递目录不是一个文件，而是一堆文件：检验科丢培养回报单，
    护理部丢体温单，HIS 侧丢诊断 / 手术 / 抗菌药物导出。
    """

    inbox = Path(inbox)
    inbox.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(SNAPSHOT_DIR / CULTURE_XLSX, inbox / CULTURE_XLSX)
    for csv_name in CONTEXT_CSV.values():
        shutil.copyfile(SNAPSHOT_DIR / csv_name, inbox / csv_name)
    return inbox


# ---------------------------------------------------------------------------
# 载体③：集成平台 JSON 报文
# ---------------------------------------------------------------------------


def _opt(value: Any) -> str | None:
    """空文本 → ``None``（与视图路「可选列空值」同一口径）。"""

    text = str(value or "").strip()
    return text or None


def _context_entries() -> dict[tuple[str, int], dict[str, list[dict[str, Any]]]]:
    """按 (住院号, 住院次数) 组装上下文四组事实。

    键集与只读视图路逐字段一致 —— 这里**不借用产品代码**（借了就等于用产品
    自己的映射去验产品自己），映射在本文件里独立写一遍。
    """

    grouped: dict[tuple[str, int], dict[str, list[dict[str, Any]]]] = {}

    def _bucket(inpatient_no: str, times: int) -> dict[str, list[dict[str, Any]]]:
        key = (inpatient_no, times)
        if key not in grouped:
            grouped[key] = {"诊断": [], "手术": [], "抗菌药物": [], "体温": []}
        return grouped[key]

    for row in read_snapshot_csv(CONTEXT_CSV["diagnosis"]):
        bucket = _bucket(row["住院号"], int(row["住院次数"]))
        bucket["诊断"].append(
            {
                "name": row["诊断名称"],
                "code": _opt(row["诊断编码"]),
                "time": _opt(row["诊断时间"]),
                "dept": row["科室编码"],
            }
        )
    for row in read_snapshot_csv(CONTEXT_CSV["operation"]):
        bucket = _bucket(row["住院号"], int(row["住院次数"]))
        bucket["手术"].append(
            {
                "name": row["手术名称"],
                "code": _opt(row["手术编码"]),
                "time": _opt(row["手术时间"]),
                "incision_type": _opt(row["切口类型"]),
                "dept": row["科室编码"],
            }
        )
    for row in read_snapshot_csv(CONTEXT_CSV["antibiotic"]):
        bucket = _bucket(row["住院号"], int(row["住院次数"]))
        bucket["抗菌药物"].append(
            {
                "name": row["药品名称"],
                "start": _opt(row["开始时间"]),
                "stop": _opt(row["停嘱时间"]),
                "status": row["医嘱状态"],
                "dept": row["科室编码"],
            }
        )
    for row in read_snapshot_csv(CONTEXT_CSV["temperature"]):
        bucket = _bucket(row["住院号"], int(row["住院次数"]))
        bucket["体温"].append(
            {
                "time": row["测量时间"],
                "value": float(row["体温值"]),
                "dept": row["科室编码"],
            }
        )
    return grouped


def api_items() -> list[dict[str, Any]]:
    """物化集成平台报文项（一条病原学回报 = 一个 item）。"""

    contexts = _context_entries()
    items: list[dict[str, Any]] = []
    for index, row in enumerate(read_snapshot_csv(CULTURE_CSV), start=1):
        key = (row["住院号"], int(row["住院次数"]))
        context = contexts.get(key, {"诊断": [], "手术": [], "抗菌药物": [], "体温": []})
        drug = (row.get("药物名称") or "").strip()
        result = (row.get("敏感结果") or "").strip()
        items.append(
            {
                "msg_control_id": f"MSG-CONF-{index:04d}",
                "标本号": row["标本号"],
                "标本类型": row["标本类型"],
                "病原体名称": row["病原体名称"],
                "送检日期": row["送检日期"],
                "回报时间": row["回报时间"],
                "住院号": row["住院号"],
                "住院次数": int(row["住院次数"]),
                "科室编码": row["科室编码"],
                "科室名称": row["科室名称"],
                "susceptibility": [{"drug": drug, "result": result}] if drug else [],
                "诊断": context["诊断"],
                "手术": context["手术"],
                "抗菌药物": context["抗菌药物"],
                "体温": context["体温"],
            }
        )
    return items


# ---------------------------------------------------------------------------
# 对拍用的小工具
# ---------------------------------------------------------------------------


def record_key(record: Any) -> tuple[str, str, str]:
    """记录的跨载体唯一键：病例 + 标本 + 病原体。

    不用列表下标当键：三路读出来的**顺序**可以不同（读的是不同载体），
    对拍要比的是「同一条事实长得一不一样」，不是「排在第几个」。
    """

    return (record.case_key, record.specimen_no, record.pathogen_name)


def index_records(records: Sequence[Any]) -> dict[tuple[str, str, str], Any]:
    """按唯一键建索引（重复键直接暴露成 KeyError，不静默覆盖）。"""

    indexed: dict[tuple[str, str, str], Any] = {}
    for record in records:
        key = record_key(record)
        if key in indexed:
            raise AssertionError(f"同一批次里出现重复记录：{key}")
        indexed[key] = record
    return indexed
