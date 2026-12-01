"""本地替身只读库（tests/ 数据层）。

把 ``tests/samples/视图导出快照/`` 下的五张只读视图导出 CSV 装进一个 sqlite
文件，充当院内 LIS / HIS 只读视图的**本地替身**。

**替身只在本测试目录内使用**：它验证的是取数形态①的失败路径与字段契约，
不是产品的最终对接方式；院内真正的对接是 Oracle / MySQL / PostgreSQL 只读
账号（凭据从环境变量读）。

用法::

    from fixtures.stub_db import build_stub_db, stub_dsn

    path = build_stub_db(tmp_path / "stub.sqlite3")
    dsn = stub_dsn(path)
"""

from __future__ import annotations

import csv
import sqlite3
from pathlib import Path
from typing import Mapping, Sequence

#: 视图导出快照目录
SNAPSHOT_DIR = Path(__file__).resolve().parents[1] / "samples" / "视图导出快照"

#: 物理表名 → 导出快照 CSV 文件名
VIEW_FILES: Mapping[str, str] = {
    "lis_culture_view": "LIS_培养视图.csv",
    "his_diagnosis_view": "HIS_诊断视图.csv",
    "his_operation_view": "HIS_手术视图.csv",
    "his_antibiotic_order_view": "HIS_抗菌药物医嘱视图.csv",
    "nurse_temperature_view": "护理_体温视图.csv",
    # 病例基础视图：只用于统计同期住院患者总数（发病例次率的分母）
    "his_case_base_view": "HIS_病例基础视图.csv",
}

#: 需要按数值类型落库的列
_INTEGER_COLUMNS = frozenset({"住院次数"})
_FLOAT_COLUMNS = frozenset({"体温值"})


def read_view_rows(table: str) -> tuple[list[str], list[list[str]]]:
    """读一张视图导出快照，返回 (列名, 行)。"""

    csv_path = SNAPSHOT_DIR / VIEW_FILES[table]
    with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle)
        rows = list(reader)
    header = [name.strip() for name in rows[0]]
    return header, rows[1:]


def build_stub_db(
    out_path: Path,
    *,
    table_names: Mapping[str, str] | None = None,
    column_renames: Mapping[str, Mapping[str, str]] | None = None,
    gbk_columns: Mapping[str, Sequence[str]] | None = None,
) -> Path:
    """建一个本地替身 sqlite 库，返回库文件路径。

    :param table_names: 物理表名覆盖（默认与 :data:`VIEW_FILES` 一致）
    :param column_renames: ``{表名: {原列名: 新列名}}``，模拟信息科改字段名
    :param gbk_columns: ``{表名: [列名]}``，把这些列的值换成 GB18030 字节，
        用来复现「客户端编码非 UTF-8」这条失败路径
    """

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if out_path.exists():
        out_path.unlink()

    conn = sqlite3.connect(out_path)
    try:
        for table, csv_name in VIEW_FILES.items():
            physical = (table_names or {}).get(table, table)
            header, rows = read_view_rows(table)
            renames = (column_renames or {}).get(table, {})
            columns = [renames.get(name, name) for name in header]
            column_sql = []
            for name in columns:
                if name in _INTEGER_COLUMNS:
                    column_sql.append(f'"{name}" INTEGER')
                elif name in _FLOAT_COLUMNS:
                    column_sql.append(f'"{name}" REAL')
                else:
                    column_sql.append(f'"{name}" TEXT')
            conn.execute(f'CREATE TABLE "{physical}" ({", ".join(column_sql)})')

            placeholders = ", ".join("?" for _ in header)
            column_list = ", ".join(f'"{name}"' for name in columns)
            insert_sql = f'INSERT INTO "{physical}" ({column_list}) VALUES ({placeholders})'
            for row in rows:
                values = [_coerce(name, value) for name, value in zip(header, row)]
                conn.execute(insert_sql, values)

            for column in (gbk_columns or {}).get(table, ()):  # 模拟非 UTF-8 字节
                target = renames.get(column, column)
                sample = "铜绿假单胞菌".encode("gb18030")
                conn.execute(
                    f'UPDATE "{physical}" SET "{target}" = ? WHERE "{target}" IS NOT NULL',
                    (sample,),
                )
        conn.commit()
    finally:
        conn.close()
    return out_path


def _coerce(column: str, value: str):
    """按列类型转换 CSV 文本值。"""

    text = (value or "").strip()
    if column in _INTEGER_COLUMNS:
        return int(text) if text else None
    if column in _FLOAT_COLUMNS:
        return float(text) if text else None
    return text or None


def stub_dsn(db_path: Path) -> str:
    """本地替身库的连接串（scheme 之后的 remainder 即库文件路径）。"""

    return f"sqlite://{Path(db_path).resolve()}"
