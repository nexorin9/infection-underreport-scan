#!/usr/bin/env python3
"""生成「真实形态」的检验科病原学回报样例（xlsx + GB18030 csv）。

样例是**脱敏合成**的，不是真实患者数据：住院号、标本号一律用不可逆占位串
（``<INPATIENT_NO_A>``、``<SPECIMEN_NO_0001>``），姓名 / 床号 / 身份证一类
可识别明细**根本不出现**。

样例里刻意保留的真实数据质量噪声（供解析器与判定逻辑测试）：

* 多表头 + 合并单元格（分组表头行 + 叶子表头行）
* GB18030 生僻字病原体名（脲 / 阪 / 孢 / 窄）
* Excel 日期序列号（送检日期列以数字存放，未套日期格式）
* 空值脏行、必填列缺失行
* 完全重复行（按 标本号 + 病原体 + 送检日期 去重）

运行：``python scripts/make_sample_xlsx.py``（工作目录为项目根）。
"""

from __future__ import annotations

import csv
import datetime as dt
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font

SAMPLES_DIR = Path(__file__).resolve().parents[1] / "tests" / "samples"
XLSX_PATH = SAMPLES_DIR / "培养回报_真实形态.xlsx"
CSV_PATH = SAMPLES_DIR / "培养回报_GB18030.csv"

LEAF_HEADERS = [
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

TITLE = "病原学培养回报单（脱敏样例 · 非真实患者数据）"

# 分组表头：(起始列, 结束列, 名称)，1 起算
GROUP_HEADERS = [
    (1, 2, "标本信息"),
    (3, 3, "病原体"),
    (4, 5, "药敏"),
    (6, 7, "时间信息"),
    (8, 11, "病例信息"),
]

# 数据行：None 表示该单元格留空
D = dt.date
DT = dt.datetime

#: Excel 1900 日期系统：序号 = (日期 - 1899-12-30).days
EXCEL_EPOCH = dt.date(1899, 12, 30)


def excel_serial(day: dt.date) -> int:
    return (day - EXCEL_EPOCH).days


ROWS: list[list[object]] = [
    # 标本1：同一标本两行药敏 → 聚成一条病例事实（药敏齐备 → complete）
    ["<SPECIMEN_NO_0001>", "痰液", "铜绿假单胞菌", "头孢曲松", "敏感", D(2026, 3, 2), DT(2026, 3, 5, 9, 12),
     "<INPATIENT_NO_A>", 1, "0301", "呼吸内科"],
    ["<SPECIMEN_NO_0001>", "痰液", "铜绿假单胞菌", "美罗培南", "耐药", D(2026, 3, 2), DT(2026, 3, 5, 9, 12),
     "<INPATIENT_NO_A>", 1, "0301", "呼吸内科"],
    # 标本2：中介值 + 住院次数 2（与别的住院号不同次）
    ["<SPECIMEN_NO_0002>", "尿液", "阪崎肠杆菌", "亚胺培南", "中介", D(2026, 3, 3), DT(2026, 3, 6, 8, 40),
     "<INPATIENT_NO_B>", 2, "0402", "泌尿外科"],
    # 标本3：药敏整段为空 → 判 undetermined（药敏未回报 ≠ 药敏阴性）
    ["<SPECIMEN_NO_0003>", "血液", "蜡样芽孢杆菌", None, None, D(2026, 3, 4), DT(2026, 3, 7, 10, 5),
     "<INPATIENT_NO_C>", 1, "0301", "呼吸内科"],
    # 标本4：送检日期缺失 → 判 missing
    ["<SPECIMEN_NO_0004>", "脓液", "解脲脲原体", "喹诺酮类", "敏感", None, DT(2026, 3, 8, 11, 0),
     "<INPATIENT_NO_D>", 1, "0503", "检验科门诊"],
    # 标本5：送检日期以 Excel 日期序列号存放（1900 日期系统）
    ["<SPECIMEN_NO_0005>", "痰液", "嗜麦芽窄食单胞菌", "替加环素", "敏感", excel_serial(D(2026, 3, 10)),
     DT(2026, 3, 10, 7, 30), "<INPATIENT_NO_F>", 1, "0604", "重症医学科"],
    # 标本6：齐备
    ["<SPECIMEN_NO_0006>", "导管尖端", "鲍氏不动杆菌", "磷霉素", "敏感", D(2026, 3, 6), DT(2026, 3, 11, 15, 20),
     "<INPATIENT_NO_G>", 1, "0301", "呼吸内科"],
    # 完全重复行（标本2 那一行的复制）→ 按 标本号+病原体+送检日期 去重
    ["<SPECIMEN_NO_0002>", "尿液", "阪崎肠杆菌", "亚胺培南", "中介", D(2026, 3, 3), DT(2026, 3, 6, 8, 40),
     "<INPATIENT_NO_B>", 2, "0402", "泌尿外科"],
    # 病原体名称缺失 → 进待人工处理清单
    ["<SPECIMEN_NO_0007>", "痰液", None, "头孢曲松", "敏感", D(2026, 3, 5), DT(2026, 3, 9, 9, 0),
     "<INPATIENT_NO_E>", 1, "0301", "呼吸内科"],
    # 住院号缺失 → 进待人工处理清单
    ["<SPECIMEN_NO_0008>", "尿液", "大肠埃希菌", "氨苄西林", "敏感", D(2026, 3, 5), DT(2026, 3, 9, 9, 30),
     None, 1, "0301", "呼吸内科"],
    # 全空行（只按了一个空格）→ 进待人工处理清单
    [" "] + [None] * 10,
]


def _format_cell(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, dt.datetime):
        return value.strftime("%Y-%m-%d %H:%M")
    if isinstance(value, dt.date):
        return value.isoformat()
    return str(value)


def build_workbook() -> Workbook:
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "培养回报"

    worksheet.cell(row=1, column=1, value=TITLE)
    worksheet.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(LEAF_HEADERS))
    worksheet.cell(row=1, column=1).font = Font(bold=True, size=13)
    worksheet.cell(row=1, column=1).alignment = Alignment(horizontal="center")

    for start, end, name in GROUP_HEADERS:
        worksheet.cell(row=2, column=start, value=name)
        if end > start:
            worksheet.merge_cells(start_row=2, start_column=start, end_row=2, end_column=end)
        worksheet.cell(row=2, column=start).font = Font(bold=True)
        worksheet.cell(row=2, column=start).alignment = Alignment(horizontal="center")

    for col, name in enumerate(LEAF_HEADERS, start=1):
        cell = worksheet.cell(row=3, column=col, value=name)
        cell.font = Font(bold=True)
        cell.alignment = Alignment(horizontal="center")

    for offset, row in enumerate(ROWS):
        for col, value in enumerate(row, start=1):
            worksheet.cell(row=4 + offset, column=col, value=value)

    widths = [20, 10, 20, 12, 10, 14, 18, 20, 10, 10, 14]
    for col, width in enumerate(widths, start=1):
        worksheet.column_dimensions[chr(64 + col)].width = width
    return workbook


def write_csv() -> None:
    """同一批数据的 CSV 形态：用 GB18030 编码（生僻字在 GBK 下会丢字）。"""

    with CSV_PATH.open("w", encoding="gb18030", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(LEAF_HEADERS)
        for row in ROWS:
            writer.writerow([_format_cell(value) for value in row])


def main() -> int:
    SAMPLES_DIR.mkdir(parents=True, exist_ok=True)
    build_workbook().save(XLSX_PATH)
    write_csv()
    print(f"已生成 {XLSX_PATH.relative_to(SAMPLES_DIR.parents[2])}")
    print(f"已生成 {CSV_PATH.relative_to(SAMPLES_DIR.parents[2])}（GB18030 编码）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
