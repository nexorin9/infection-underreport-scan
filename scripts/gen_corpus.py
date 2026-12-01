#!/usr/bin/env python3
"""确定性病例语料生成器 —— 只产「输入」，不产任何判定标签。

为什么需要它
------------
本轮构建环境拿不到院内真实脱敏导出（无 HIS/LIS 生产库访问权，也不允许把生产
明细搬进仓库）。但「金标准必须由人读条款标注、不得由判定规则生成器自产」这条
纪律不能破，因此把样本拆成两半分别取得：

* **输入（本脚本）**：病例事实 + 数据质量噪声，**不含任何判定标签**；
* **标签（任务 id 18 / id 19）**：由 2 名院感专职监测人员读条款逐例判定 + 第三人
  仲裁。

本脚本与判定内核互不可见（不 import ``infection_scan.checkers`` / ``diff``，
连 ``infection_scan`` 整包都不 import），由 ``tests/test_corpus_independence.py``
以 AST 静态分析断言这一独立性 —— 这是「不构成自证循环」的结构性保证，而不是
口头承诺。

产出清单
--------
``tests/samples/``
  * ``语料_主集_真实形态.xlsx``    单行表头 + 标题行 + 全套数据质量噪声
  * ``语料_主集_合并表头.xlsx``    两级分组表头（合并单元格）形态
  * ``语料_主集.csv``              UTF-8-BOM 纯 CSV 形态
  * ``语料_主集_GB18030.csv``      GB18030 编码，含 GBK 编不出的字符
  * ``语料_主集_缺列.xlsx``        缺期望列 → 整批拒收路径
  * ``语料_主集_旧格式.xls``       旧版 .xls（实为 HTML 表格编码，须按内容嗅探）
  * ``语料_病例事实.jsonl``        病例事实（供人工标注取用），每行带噪声标签
  * ``语料_噪声清单.json``         噪声类型 → 落点坐标的机读清单
  * ``视图导出快照/``              只读视图导出的 CSV 快照 + 同批清洁回报单
``tests/stress/``
  * ``压力集_200例_不参与通过判定.jsonl`` / ``压力集_200例_不参与通过判定.xlsx``
    规模集 —— **文件名与本 README 都带「不参与通过判定」标记**，避免有人当成「测试集」

可复现与断网
------------
* 固定 ``--seed`` → 输出**逐字节一致**（xlsx 的 zip 时间戳与文档属性也被归一化）。
* **零外网依赖**：脚本不下载任何东西，并默认安装断网守卫（任何 socket 连接直接
  抛错）。``--offline`` 用于在 CI 中显式声明断网意图。
* 不产生「跑一次就退出」的时间戳、机器名、绝对路径等内容 → 同 seed 同产物。

运行：``python scripts/gen_corpus.py``（工作目录为项目根）
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import hmac
import json
import random
import re
import socket
import sys
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font

# --------------------------------------------------------------------------
# 语料级常量
# --------------------------------------------------------------------------

GENERATOR_VERSION = "1.0.0"
DEFAULT_SEED = 20260101

#: 语料侧固定派生密钥（**仅用于本仓库的脱敏占位号**，与生产 $CASE_KEY_SECRET 无关）
CORPUS_CASE_KEY_SECRET = "corpus-dev-only-case-key-secret"

#: Excel 1900 日期系统基准
EXCEL_EPOCH = dt.date(1899, 12, 30)

#: xlsx 归一化用固定时间戳（保证同 seed 输出逐字节一致）
FIXED_DOC_TIME = dt.datetime(2026, 1, 1, 0, 0, 0)
FIXED_DOC_TIME_STR = "2026-01-01T00:00:00Z"
FIXED_ZIP_TIME = (1980, 1, 1, 0, 0, 0)

#: GBK 编不出的字符（GB18030 四个字节可编码）→ 用于逼出适配器的 gb18030 分支
GB18030_ONLY_CHAR = "\U0002b740"

# ---- 期望列（与检验科回报单一致；缺任一列 → 整批拒收）----
LIS_COLUMNS: tuple[str, ...] = (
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
)

#: 分组表头（合并单元格形态用）：(起始列, 结束列, 名称)，1 起算
GROUP_HEADERS: tuple[tuple[int, int, str], ...] = (
    (1, 2, "标本信息"),
    (3, 3, "病原体"),
    (4, 5, "药敏"),
    (6, 7, "时间信息"),
    (8, 11, "病例信息"),
)

TITLE_TEXT = "病原学培养回报单（脱敏合成语料 · 非真实患者数据）"

# ---- 科室分布（编码, 名称, 权重）----
DEPARTMENTS: tuple[tuple[str, str, int], ...] = (
    ("0301", "呼吸内科", 16),
    ("0302", "呼吸与危重症医学科", 9),
    ("0401", "心血管内科", 11),
    ("0402", "神经内科", 10),
    ("0501", "消化内科", 9),
    ("0502", "内分泌科", 7),
    ("0601", "普通外科", 12),
    ("0602", "骨科", 9),
    ("0603", "泌尿外科", 6),
    ("0701", "神经外科", 5),
    ("0702", "心脏大血管外科", 4),
    ("0801", "妇产科", 8),
    ("0802", "儿科", 9),
    ("0901", "重症医学科", 6),
    ("0902", "血液净化中心", 4),
    ("0903", "肿瘤科", 7),
    ("1001", "急诊医学科", 8),
    ("1101", "检验科门诊", 3),
)

# ---- 病原体培养标本名称（WS/T 312—2023 附录 A.2.2「病原体培养标本名称」字段类目）----
SPECIMEN_TYPES: tuple[str, ...] = (
    "痰液",
    "尿液",
    "血液",
    "脓液",
    "导管尖端",
    "咽拭子",
    "伤口分泌物",
    "脑脊液",
    "胸腔积液",
    "腹腔冲洗液",
    "胆汁",
    "分泌物",
)

# ---- 病原体名称类目（同上，「病原体名称」字段类目）----
PATHOGENS: tuple[str, ...] = (
    "铜绿假单胞菌",
    "大肠埃希菌",
    "肺炎克雷伯菌",
    "鲍氏不动杆菌",
    "嗜麦芽窄食单胞菌",
    "金黄色葡萄球菌",
    "凝固酶阴性葡萄球菌",
    "粪肠球菌",
    "屎肠球菌",
    "阴沟肠杆菌",
    "阪崎肠杆菌",
    "奇异变形杆菌",
    "蜡样芽孢杆菌",
    "结核分枝杆菌",
    "白色念珠菌",
    "热带念珠菌",
    "烟曲霉",
    "流感病毒",
)

#: 含生僻字的病原体（GB18030 专有，GBK 读者可能丢字）
RARE_PATHOGENS: tuple[str, ...] = (
    "嗜麦芽窄食单胞菌",
    "解脲脲原体",
    "阪崎肠杆菌",
    "蜡样芽孢杆菌",
    "洋葱伯克霍尔德菌",
)

# ---- 药敏药物与结果值域（结果三值来自 WS/T 312—2023 附录 A.2.2 语境）----
DRUGS: tuple[str, ...] = (
    "头孢曲松",
    "头孢他啶",
    "美罗培南",
    "亚胺培南",
    "哌拉西林他唑巴坦",
    "阿米卡星",
    "庆大霉素",
    "左氧氟沙星",
    "环丙沙星",
    "替加环素",
    "磷霉素",
    "万古霉素",
    "利奈唑胺",
    "甲硝唑",
)
SUSCEPTIBILITY_RESULTS: tuple[str, ...] = ("敏感", "中介", "耐药")

# ---- 枚举值域（附录 A.2.1 / A.2.2 摘录逐字取值）----
INCISION_TYPES: tuple[str, ...] = ("清洁切口", "清洁－污染切口", "污染切口", "感染切口")
DISEASE_OUTCOMES: tuple[str, ...] = ("治愈", "好转", "未愈", "死亡", "其他")
#: 附录 A.2.2「感染与原发疾病的关系」——本项目所依据的条款摘录列出 4 个取值
INFECTION_RELATIONS: tuple[str, ...] = ("无影响", "加重病情", "直接死亡", "间接死亡")
#: 附录 A.2.2 医院感染风险因素 9 值
RISK_FACTORS: tuple[str, ...] = (
    "动静脉插管",
    "泌尿道插管",
    "使用有创呼吸机",
    "气管插管",
    "气管切开",
    "使用肾上腺皮质激素",
    "放射治疗",
    "抗肿瘤化学治疗",
    "免疫抑制剂",
)

# ---- 疾病诊断（名称 + ICD-10 编码）----
DIAGNOSIS_POOL: tuple[tuple[str, str], ...] = (
    ("肺炎", "J18.9"),
    ("慢性阻塞性肺疾病伴急性加重", "J44.1"),
    ("2型糖尿病", "E11.9"),
    ("脑梗死", "I63.9"),
    ("急性心肌梗死", "I21.9"),
    ("急性阑尾炎", "K35.9"),
    ("急性胆囊炎", "K81.9"),
    ("腹股沟疝", "K40.9"),
    ("肺部感染", "J15.9"),
    ("呼吸衰竭", "J96.0"),
    ("脓毒症", "A41.9"),
    ("尿路感染", "N39.0"),
    ("慢性肾衰竭", "N18.9"),
    ("脑出血", "I61.9"),
    ("高血压3级", "I10.x05"),
    ("冠状动脉粥样硬化性心脏病", "I25.1"),
    ("恶性肿瘤", "C80.0"),
    ("重度贫血", "D64.0"),
)

# ---- 手术（名称 + ICD-9-CM 编码 + 切口类型）----
OPERATION_POOL: tuple[tuple[str, str, str], ...] = (
    ("腹腔镜下胆囊切除术", "51.23", "清洁－污染切口"),
    ("冠状动脉旁路移植术", "36.10", "清洁切口"),
    ("全髋关节置换术", "81.54", "清洁切口"),
    ("剖宫产术", "73.59", "清洁－污染切口"),
    ("经皮冠状动脉介入治疗", "36.07", "清洁切口"),
    ("气管切开术", "31.32", "污染切口"),
    ("剖腹探查术", "54.25", "污染切口"),
    ("创面清创术", "86.22", "污染切口"),
    ("胸腔闭式引流术", "34.11", "清洁切口"),
    ("经皮肾镜取石术", "55.03", "清洁－污染切口"),
)

# ---- 抗菌药物医嘱状态（视图须能区分停嘱与未开；无状态位 → 不可判定）----
ANTIBIOTIC_STATUS: tuple[str, ...] = ("已开未停", "已停", "未开具")


class NoiseType:
    """稳定噪声类型码（供测试断言；不含任何判定语义）。"""

    MISSING_CELL = "MISSING_CELL"
    EMPTY_ROW = "EMPTY_ROW"
    DUPLICATE_ROW = "DUPLICATE_ROW"
    EXCEL_SERIAL = "EXCEL_SERIAL"
    RARE_CHAR = "RARE_CHAR"
    BAD_DATE_TEXT = "BAD_DATE_TEXT"
    TIME_ORDER = "TIME_ORDER"
    MISSING_SUSPECTIBILITY = "MISSING_SUSPECTIBILITY"
    ENUM_OUT_OF_DOMAIN = "ENUM_OUT_OF_DOMAIN"
    SAME_INPATIENT_DIFF_TIMES = "SAME_INPATIENT_DIFF_TIMES"
    MULTI_SPECIMEN = "MULTI_SPECIMEN"
    NO_STATUS_BIT = "NO_STATUS_BIT"
    TEMPERATURE_GAP = "TEMPERATURE_GAP"
    MISSING_FILE_COLUMN = "MISSING_FILE_COLUMN"
    OLD_XLS_FORMAT = "OLD_XLS_FORMAT"
    GB18030_ENCODING = "GB18030_ENCODING"
    MERGED_HEADER = "MERGED_HEADER"
    MULTI_DRUG_ROWS = "MULTI_DRUG_ROWS"


NOISE_DESCRIPTIONS: dict[str, str] = {
    NoiseType.MISSING_CELL: "必填单元格为空（缺列行）→ 摄入期 FILE_MISSING_VALUE",
    NoiseType.EMPTY_ROW: "全空行 → 摄入期 FILE_EMPTY_ROW",
    NoiseType.DUPLICATE_ROW: "完全重复行 → 摄入期 FILE_DUPLICATE_ROW",
    NoiseType.EXCEL_SERIAL: "送检日期以 Excel 1900 日期序列号存放",
    NoiseType.RARE_CHAR: "病原体名称含生僻字（GB18030 专有）",
    NoiseType.BAD_DATE_TEXT: "送检日期为不可解析文本 → 摄入期 FILE_BAD_DATE",
    NoiseType.TIME_ORDER: "送检日期晚于回报时间（时间序矛盾）",
    NoiseType.MISSING_SUSPECTIBILITY: "药敏整段为空（≠ 药敏阴性）",
    NoiseType.ENUM_OUT_OF_DOMAIN: "感染与原发疾病的关系取值不在附录 A.2.2 枚举内",
    NoiseType.SAME_INPATIENT_DIFF_TIMES: "同住院号不同住院次数（应判两例，不合并）",
    NoiseType.MULTI_SPECIMEN: "同一病例两个标本（同次住院多次培养）",
    NoiseType.NO_STATUS_BIT: "抗菌药物视图无状态位（停嘱与未开不可区分）",
    NoiseType.TEMPERATURE_GAP: "体温记录存在但送检日期 ±1 日采样窗内无记录",
    NoiseType.MISSING_FILE_COLUMN: "文件缺期望列 → 整批拒收 FILE_MISSING_COLUMN",
    NoiseType.OLD_XLS_FORMAT: "旧版 .xls（实为 HTML 表格编码，须按内容嗅探判型）",
    NoiseType.GB18030_ENCODING: "文件为 GB18030 编码（GBK 编不出的字符在内）",
    NoiseType.MERGED_HEADER: "多表头 + 合并单元格表头",
    NoiseType.MULTI_DRUG_ROWS: "同一标本同一病原体多行药敏（展开为一条病例事实）",
}


class OfflineViolation(RuntimeError):
    """语料生成器不允许任何网络访问。"""


def install_offline_guard() -> None:
    """安装断网守卫：任何 socket 连接 / DNS 解析直接抛错。

    语料生成器**零外网依赖**，因此守卫默认常驻；``--offline`` 只用于在 CI 中
    显式声明断网意图（不改变产物字节）。
    """

    def _blocked(*_args: object, **_kwargs: object) -> None:
        raise OfflineViolation("语料生成器不允许任何网络访问（断网守卫已启用）")

    socket.socket.connect = _blocked  # type: ignore[assignment]
    socket.create_connection = _blocked  # type: ignore[assignment]
    socket.getaddrinfo = _blocked  # type: ignore[assignment]


# --------------------------------------------------------------------------
# 病例事实
# --------------------------------------------------------------------------


@dataclass
class CaseFact:
    """一例住院事实（**不含任何判定标签**）。

    字段与内部结构 CaseRecord 对齐，另加 ``inpatient_no``（原始占位住院号）
    与 ``sex`` / ``age`` 等仅供视图导出使用的字段。
    """

    inpatient_no: str
    inpatient_times: int
    dept_code: str
    dept_name: str
    specimen_no: str
    specimen_type: str
    pathogen_name: str
    susceptibility: list[dict[str, str]] = field(default_factory=list)
    culture_send_date: dt.date | None = None
    culture_report_time: dt.datetime | None = None
    diagnosis: list[dict[str, object]] = field(default_factory=list)
    operation: list[dict[str, object]] = field(default_factory=list)
    antibiotic_order: list[dict[str, object]] = field(default_factory=list)
    temperature: list[dict[str, object]] = field(default_factory=list)
    sex: str = "男"
    age: int = 60
    admission_date: dt.date | None = None
    discharge_date: dt.date | None = None
    inpatient_days: int = 0
    infection_date: dt.date | None = None
    infection_diagnosis: list[str] = field(default_factory=list)
    infection_relation: str = "无影响"
    risk_factors: list[str] = field(default_factory=list)
    disease_outcome: str = "好转"
    incision_type: str = "清洁切口"
    noise_types: list[str] = field(default_factory=list)

    @property
    def case_key(self) -> str:
        return derive_case_key(self.inpatient_no, self.inpatient_times, CORPUS_CASE_KEY_SECRET)

    def as_input(self) -> dict[str, object]:
        """只输出金标准 schema 允许的事实键（供 id 18 标注取用）。"""

        return {
            "inpatient_no": self.inpatient_no,
            "inpatient_times": self.inpatient_times,
            "dept_code": self.dept_code,
            "dept_name": self.dept_name,
            "specimen_no": self.specimen_no,
            "specimen_type": self.specimen_type,
            "pathogen_name": self.pathogen_name,
            "susceptibility": [dict(d) for d in self.susceptibility],
            "culture_send_date": self.culture_send_date.isoformat() if self.culture_send_date else None,
            "culture_report_time": (
                self.culture_report_time.isoformat() if self.culture_report_time else None
            ),
            "diagnosis": [dict(d) for d in self.diagnosis],
            "operation": [dict(o) for o in self.operation],
            "antibiotic_order": [dict(a) for a in self.antibiotic_order],
            "temperature": [dict(t) for t in self.temperature],
        }


def derive_case_key(inpatient_no: str, inpatient_times: int, secret: str) -> str:
    """病例主键 = HMAC-SHA256(住院号) 前 16 位 + '#' + 住院次数。

    公式与产品侧 ``infection_scan.normalize.derive_case_key`` 一致，
    由 ``tests/test_corpus_reproducible.py`` 交叉对拍（生成器不 import 产品包）。
    """

    normalized = "".join(str(inpatient_no).split()).casefold()
    digest = hmac.new(secret.encode("utf-8"), normalized.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{digest[:16]}#{int(inpatient_times)}"


def _weighted_pick(rng: random.Random, items: tuple[tuple[str, str, int], ...]) -> tuple[str, str]:
    total = sum(item[2] for item in items)
    pick = rng.randint(1, total)
    cursor = 0
    for code, name, weight in items:
        cursor += weight
        if pick <= cursor:
            return code, name
    return items[-1][0], items[-1][1]


def _date(rng: random.Random, start: dt.date, days: int) -> dt.date:
    return start + dt.timedelta(days=rng.randint(0, days))


def sample_case(rng: random.Random, index: int, *, noisy: bool) -> CaseFact:
    """采样一例住院事实。``noisy=True`` 时按固定周期注入数据质量噪声。"""

    dept_code, dept_name = _weighted_pick(rng, DEPARTMENTS)
    inpatient_no = f"<INPATIENT_NO_{index:04d}>"
    inpatient_times = rng.choice([1, 1, 1, 2, 3])
    specimen_no = f"<SPECIMEN_NO_{index:04d}>"
    specimen_type = rng.choice(SPECIMEN_TYPES)
    pathogen = rng.choice(PATHOGENS)

    send_date = _date(rng, dt.date(2026, 1, 6), 150)
    report_time = dt.datetime.combine(send_date, dt.time(0, 0)) + dt.timedelta(
        days=rng.randint(2, 5), hours=rng.randint(1, 12), minutes=rng.choice([0, 15, 30, 45])
    )
    admission = send_date - dt.timedelta(days=rng.randint(1, 12))
    discharge = report_time.date() + dt.timedelta(days=rng.randint(0, 10))

    # 药敏：0~3 种药物
    drug_count = rng.choice([0, 1, 2, 2, 3])
    drugs = rng.sample(DRUGS, drug_count) if drug_count else []
    susceptibility = [
        {"drug": drug, "result": rng.choice(SUSCEPTIBILITY_RESULTS)} for drug in drugs
    ]

    # 诊断
    diag_count = rng.choice([1, 1, 2, 3])
    diagnosis = []
    for name, code in rng.sample(DIAGNOSIS_POOL, diag_count):
        diagnosis.append(
            {"name": name, "code": code, "time": (admission + dt.timedelta(days=rng.randint(0, 3))).isoformat()}
        )

    # 手术（约四成病例有手术）
    operation: list[dict[str, object]] = []
    incision_type = rng.choice(INCISION_TYPES)
    if rng.random() < 0.42:
        op_name, op_code, op_incision = rng.choice(OPERATION_POOL)
        operation.append(
            {
                "name": op_name,
                "code": op_code,
                "time": (admission + dt.timedelta(days=rng.randint(0, 5))).isoformat(),
                "incision_type": op_incision,
            }
        )
        incision_type = op_incision

    # 抗菌药物医嘱
    antibiotic_order: list[dict[str, object]] = []
    ab_count = rng.choice([0, 1, 1, 2, 3])
    for drug in rng.sample(DRUGS, ab_count):
        start = admission + dt.timedelta(days=rng.randint(0, 6))
        stopped = rng.random() < 0.6
        antibiotic_order.append(
            {
                "name": drug,
                "start": start.isoformat(),
                "stop": (start + dt.timedelta(days=rng.randint(1, 8))).isoformat() if stopped else None,
                "status": "已停" if stopped else "已开未停",
            }
        )

    # 体温：送检日期当日 ±1 日采样窗内 1~3 条
    temperature: list[dict[str, object]] = []
    for _ in range(rng.randint(1, 3)):
        offset = rng.choice([-1, 0, 0, 1])
        moment = dt.datetime.combine(send_date + dt.timedelta(days=offset), dt.time(0, 0)) + dt.timedelta(
            hours=rng.randint(4, 20)
        )
        temperature.append({"time": moment.isoformat(), "value": round(rng.uniform(36.3, 39.4), 1)})

    case = CaseFact(
        inpatient_no=inpatient_no,
        inpatient_times=inpatient_times,
        dept_code=dept_code,
        dept_name=dept_name,
        specimen_no=specimen_no,
        specimen_type=specimen_type,
        pathogen_name=pathogen,
        susceptibility=susceptibility,
        culture_send_date=send_date,
        culture_report_time=report_time,
        diagnosis=diagnosis,
        operation=operation,
        antibiotic_order=antibiotic_order,
        temperature=temperature,
        sex=rng.choice(["男", "女"]),
        age=rng.choice([18, 22, 35, 41, 47, 52, 58, 63, 67, 71, 76, 82, 88]),
        admission_date=admission,
        discharge_date=discharge,
        inpatient_days=max((discharge - admission).days, 1),
        infection_date=send_date,
        infection_diagnosis=[rng.choice([n for n, _ in DIAGNOSIS_POOL])],
        infection_relation=rng.choice(INFECTION_RELATIONS),
        risk_factors=rng.sample(RISK_FACTORS, rng.randint(0, 3)),
        disease_outcome=rng.choice(DISEASE_OUTCOMES),
        incision_type=incision_type,
    )

    if noisy:
        _inject_noise(case, index)
    return case


def _inject_noise(case: CaseFact, index: int) -> None:
    """按固定周期注入数据质量噪声（周期取素数 → 各噪声类型互不重叠地覆盖全量样本）。"""

    noise = case.noise_types

    if index % 7 == 3:
        noise.append(NoiseType.MISSING_CELL)
    if index % 11 == 5:
        noise.append(NoiseType.EMPTY_ROW)
    if index % 13 == 7:
        noise.append(NoiseType.DUPLICATE_ROW)
    if index % 17 == 9:
        noise.append(NoiseType.EXCEL_SERIAL)
    if index % 19 == 11:
        noise.append(NoiseType.RARE_CHAR)
        case.pathogen_name = rng_pick(RARE_PATHOGENS, index)
    if index % 23 == 13:
        noise.append(NoiseType.MISSING_SUSPECTIBILITY)
        case.susceptibility = []
    if index % 29 == 17:
        noise.append(NoiseType.TIME_ORDER)
    if index % 31 == 19:
        noise.append(NoiseType.ENUM_OUT_OF_DOMAIN)
        case.infection_relation = "无感染症状"
    if index % 37 == 21:
        noise.append(NoiseType.SAME_INPATIENT_DIFF_TIMES)
    if index % 41 == 23:
        noise.append(NoiseType.NO_STATUS_BIT)
        for order in case.antibiotic_order:
            order.pop("status", None)
    if index % 43 == 25:
        noise.append(NoiseType.TEMPERATURE_GAP)
        for record in case.temperature:
            record["time"] = (
                dt.datetime.fromisoformat(str(record["time"])) + dt.timedelta(days=4)
            ).isoformat()
    if index % 47 == 29:
        noise.append(NoiseType.MULTI_SPECIMEN)
    if len(case.susceptibility) >= 2:
        noise.append(NoiseType.MULTI_DRUG_ROWS)


def rng_pick(items: tuple[str, ...], index: int) -> str:
    """按索引确定性取样（避免为一次取值再抽随机数，破坏可复现顺序）。"""

    return items[index % len(items)]


# --------------------------------------------------------------------------
# 投递单行（回报单形态）
# --------------------------------------------------------------------------


@dataclass
class DeliveryRow:
    """回报单的一行（= 一条 标本 × 病原体 × 药物 事实）。"""

    values: list[object]
    noise_types: list[str] = field(default_factory=list)
    dropped_column: str = ""


def _case_to_rows(case: CaseFact, row_index: int) -> list[DeliveryRow]:
    """把一例事实展开成回报单的行（多药敏 → 多行）。"""

    rows: list[DeliveryRow] = []
    drugs = case.susceptibility or [{"drug": "", "result": ""}]
    is_rare = NoiseType.RARE_CHAR in case.noise_types
    blank_cell = NoiseType.MISSING_CELL in case.noise_types
    serial = NoiseType.EXCEL_SERIAL in case.noise_types

    for drug_index, drug in enumerate(drugs):
        values: list[object] = [
            case.specimen_no,
            case.specimen_type,
            case.pathogen_name,
            drug.get("drug", ""),
            drug.get("result", ""),
            case.culture_send_date,
            case.culture_report_time,
            case.inpatient_no,
            case.inpatient_times,
            case.dept_code,
            case.dept_name,
        ]
        noise: list[str] = []
        if len(drugs) >= 2:
            noise.append(NoiseType.MULTI_DRUG_ROWS)
        if serial:
            values[5] = (case.culture_send_date - EXCEL_EPOCH).days
            noise.append(NoiseType.EXCEL_SERIAL)
        if NoiseType.TIME_ORDER in case.noise_types:
            values[5] = (case.culture_report_time.date() + dt.timedelta(days=3))
            noise.append(NoiseType.TIME_ORDER)
        if blank_cell and drug_index == 0:
            values[2] = None  # 病原体名称缺失
            noise.append(NoiseType.MISSING_CELL)
        if is_rare:
            noise.append(NoiseType.RARE_CHAR)
        if NoiseType.MISSING_SUSPECTIBILITY in case.noise_types:
            noise.append(NoiseType.MISSING_SUSPECTIBILITY)
        rows.append(DeliveryRow(values=values, noise_types=noise))

    if NoiseType.EMPTY_ROW in case.noise_types:
        rows.append(DeliveryRow(values=[None] * len(LIS_COLUMNS), noise_types=[NoiseType.EMPTY_ROW]))
    if NoiseType.DUPLICATE_ROW in case.noise_types and rows:
        duplicated = DeliveryRow(values=list(rows[0].values), noise_types=[NoiseType.DUPLICATE_ROW])
        rows.append(duplicated)
    if NoiseType.MULTI_SPECIMEN in case.noise_types:
        second = list(rows[0].values)
        second[0] = f"{case.specimen_no}-B"
        rows.append(DeliveryRow(values=second, noise_types=[NoiseType.MULTI_SPECIMEN]))
    return rows


# --------------------------------------------------------------------------
# 确定性写出
# --------------------------------------------------------------------------


def _normalize_zip(source: Path, target: Path) -> None:
    """重写 zip：固定成员时间戳与压缩参数 → 同 seed 输出逐字节一致。

    openpyxl 在 ``save()`` 里会把 ``docProps/core.xml`` 的 ``dcterms:modified``
    改成保存时刻，因此这里连同该字段一并归一化。
    """

    with zipfile.ZipFile(source) as zin:
        members = sorted(zin.namelist())
        payload = {name: zin.read(name) for name in members}
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as zout:
        for name in members:
            data = payload[name]
            if name == "docProps/core.xml":
                data = _patch_core_times(data)
            info = zipfile.ZipInfo(name, date_time=FIXED_ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zout.writestr(info, data)


def _patch_core_times(data: bytes) -> bytes:
    """把 core.xml 里的 created / modified 换成固定时刻。"""

    for tag in (b"created", b"modified"):
        data = re.sub(
            rb"(<dcterms:" + tag + rb"[^>]*>)[^<]*(</dcterms:" + tag + rb">)",
            rb"\g<1>" + FIXED_DOC_TIME_STR.encode("ascii") + rb"\g<2>",
            data,
        )
    return data


def save_workbook(workbook: Workbook, path: Path) -> None:
    """确定性保存 xlsx（文档属性与 zip 时间戳一并归一化）。"""

    workbook.properties.creator = "infection-underreport-scan corpus generator"
    workbook.properties.lastModifiedBy = "corpus"
    workbook.properties.created = FIXED_DOC_TIME
    workbook.properties.modified = FIXED_DOC_TIME
    tmp = path.with_name(path.name + ".tmp")
    workbook.save(tmp)
    _normalize_zip(tmp, path)
    tmp.unlink()


def _build_workbook(
    rows: list[DeliveryRow],
    *,
    merged_header: bool,
    extra_note_column: str = "",
) -> Workbook:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "培养回报"
    columns = list(LIS_COLUMNS) + ([extra_note_column] if extra_note_column else [])

    sheet.cell(row=1, column=1, value=TITLE_TEXT)
    sheet.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(columns))
    sheet.cell(row=1, column=1).font = Font(bold=True, size=13)
    sheet.cell(row=1, column=1).alignment = Alignment(horizontal="center")

    header_row = 2
    if merged_header:
        for start, end, name in GROUP_HEADERS:
            sheet.cell(row=2, column=start, value=name)
            if end > start:
                sheet.merge_cells(start_row=2, start_column=start, end_row=2, end_column=end)
            sheet.cell(row=2, column=start).font = Font(bold=True)
            sheet.cell(row=2, column=start).alignment = Alignment(horizontal="center")
        header_row = 3

    for col, name in enumerate(columns, start=1):
        cell = sheet.cell(row=header_row, column=col, value=name)
        cell.font = Font(bold=True)
        cell.alignment = Alignment(horizontal="center")

    for offset, row in enumerate(rows):
        target = header_row + 1 + offset
        for col, value in enumerate(row.values, start=1):
            sheet.cell(row=target, column=col, value=value)
        if extra_note_column:
            note = "需人工复核（备注含 GB18030 专有字符）"
            if row.noise_types:
                note = f"{note}｜{row.noise_types[0]}"
            sheet.cell(row=target, column=len(columns), value=f"{note} {GB18030_ONLY_CHAR}")

    widths = [22, 10, 22, 14, 10, 14, 18, 22, 10, 10, 16, 40]
    for col, width in enumerate(widths[: len(columns)], start=1):
        sheet.column_dimensions[chr(64 + col)].width = width
    return workbook


def _format_cell(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, dt.datetime):
        return value.strftime("%Y-%m-%d %H:%M")
    if isinstance(value, dt.date):
        return value.isoformat()
    return str(value)


def write_csv_rows(path: Path, rows: list[DeliveryRow], *, encoding: str, note_column: str = "") -> None:
    """写出 CSV（utf-8-sig / gb18030 两种形态）。"""

    columns = list(LIS_COLUMNS) + ([note_column] if note_column else [])
    with path.open("w", encoding=encoding, newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(columns)
        for row in rows:
            cells = [_format_cell(value) for value in row.values]
            if note_column:
                cells.append(f"备注 {GB18030_ONLY_CHAR}")
            writer.writerow(cells)


def write_old_xls(path: Path, rows: list[DeliveryRow]) -> None:
    """写出旧版 .xls（实为 HTML 表格编码）。

    院内老系统导出的「Excel 97-2003」文件有相当一部分其实是 HTML 表格，
    扩展名是 .xls 而内容是文本 —— 适配器必须**按内容嗅探判型**，不能只看扩展名。
    """

    head = (
        "<html xmlns:o='urn:schemas-microsoft-com:office:office' "
        "xmlns:x='urn:schemas-microsoft-com:office:excel'>\n"
        "<head><meta http-equiv=\"Content-Type\" content=\"text/html; charset=gbk\">\n"
        f"<title>{TITLE_TEXT}</title></head>\n<body><table border=1>\n"
    )
    body = ["<tr>" + "".join(f"<td>{name}</td>" for name in LIS_COLUMNS) + "</tr>"]
    for row in rows:
        body.append(
            "<tr>" + "".join(f"<td>{_format_cell(v)}</td>" for v in row.values) + "</tr>"
        )
    path.write_bytes((head + "\n".join(body) + "\n</table></body></html>\n").encode("gbk"))


def write_dropped_column_workbook(path: Path, rows: list[DeliveryRow]) -> None:
    """写出缺期望列的工作簿 → 整批拒收（FILE_MISSING_COLUMN）。"""

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "培养回报"
    keep = [(index, name) for index, name in enumerate(LIS_COLUMNS) if name != "敏感结果"]
    sheet.cell(row=1, column=1, value=TITLE_TEXT)
    sheet.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(keep))
    for col, (_index, name) in enumerate(keep, start=1):
        sheet.cell(row=2, column=col, value=name).font = Font(bold=True)
    for offset, row in enumerate(rows):
        for col, (index, _name) in enumerate(keep, start=1):
            sheet.cell(row=3 + offset, column=col, value=row.values[index])
    save_workbook(workbook, path)


# --------------------------------------------------------------------------
# 只读视图导出快照
# --------------------------------------------------------------------------


def write_view_snapshots(directory: Path, cases: list[CaseFact]) -> None:
    """写出六张只读视图的 CSV 快照（供只读 SQL adapter 复现取数）。"""

    directory.mkdir(parents=True, exist_ok=True)

    def dump(name: str, header: list[str], rows: list[list[object]]) -> None:
        with (directory / name).open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(header)
            writer.writerows(rows)

    dump(
        "LIS_培养视图.csv",
        ["标本号", "标本类型", "病原体名称", "药物名称", "敏感结果", "送检日期", "回报时间",
         "住院号", "住院次数", "科室编码", "科室名称"],
        [
            [c.specimen_no, c.specimen_type, c.pathogen_name, s.get("drug", ""), s.get("result", ""),
             _format_cell(c.culture_send_date), _format_cell(c.culture_report_time),
             c.inpatient_no, c.inpatient_times, c.dept_code, c.dept_name]
            for c in cases
            for s in (c.susceptibility or [{"drug": "", "result": ""}])
        ],
    )
    dump(
        "HIS_诊断视图.csv",
        ["住院号", "住院次数", "诊断名称", "诊断编码", "诊断时间", "科室编码", "科室名称"],
        [
            [c.inpatient_no, c.inpatient_times, d["name"], d["code"], d["time"], c.dept_code, c.dept_name]
            for c in cases
            for d in c.diagnosis
        ],
    )
    dump(
        "HIS_手术视图.csv",
        ["住院号", "住院次数", "手术名称", "手术编码", "手术时间", "切口类型", "科室编码", "科室名称"],
        [
            [c.inpatient_no, c.inpatient_times, o["name"], o["code"], o["time"], o.get("incision_type", ""),
             c.dept_code, c.dept_name]
            for c in cases
            for o in c.operation
        ],
    )
    dump(
        "HIS_抗菌药物医嘱视图.csv",
        ["住院号", "住院次数", "药品名称", "开始时间", "停嘱时间", "医嘱状态", "科室编码", "科室名称"],
        [
            [c.inpatient_no, c.inpatient_times, a["name"], a["start"], a.get("stop") or "",
             a.get("status", ""), c.dept_code, c.dept_name]
            for c in cases
            for a in c.antibiotic_order
        ],
    )
    dump(
        "护理_体温视图.csv",
        ["住院号", "住院次数", "测量时间", "体温值", "科室编码", "科室名称"],
        [
            [c.inpatient_no, c.inpatient_times, t["time"], t["value"], c.dept_code, c.dept_name]
            for c in cases
            for t in c.temperature
        ],
    )
    dump(
        "HIS_病例基础视图.csv",
        ["住院号", "住院次数", "性别", "年龄", "入院日期", "出院日期", "住院天数",
         "疾病转归", "感染日期", "感染诊断", "感染与原发疾病的关系", "科室编码", "科室名称"],
        [
            [c.inpatient_no, c.inpatient_times, c.sex, c.age, _format_cell(c.admission_date),
             _format_cell(c.discharge_date), c.inpatient_days, c.disease_outcome,
             _format_cell(c.infection_date), "|".join(c.infection_diagnosis),
             c.infection_relation, c.dept_code, c.dept_name]
            for c in cases
        ],
    )


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------


def build_corpus(root: Path, *, seed: int, main_count: int, clean_count: int, stress_count: int) -> dict:
    """生成全部语料，返回机读摘要（同时写进噪声清单）。"""

    rng = random.Random(seed)
    samples_dir = root / "tests" / "samples"
    stress_dir = root / "tests" / "stress"
    samples_dir.mkdir(parents=True, exist_ok=True)
    stress_dir.mkdir(parents=True, exist_ok=True)

    clean_cases = [sample_case(rng, i, noisy=False) for i in range(1, clean_count + 1)]
    noisy_cases = [
        sample_case(rng, i, noisy=True) for i in range(clean_count + 1, main_count + 1)
    ]
    main_cases = clean_cases + noisy_cases
    stress_cases = [
        sample_case(rng, 900000 + i, noisy=False) for i in range(1, stress_count + 1)
    ]

    # 同住院号不同住院次数（转科再入院形态）：与相邻病例共用住院号、住院次数 +1
    readmit = [
        i
        for i, c in enumerate(noisy_cases)
        if NoiseType.SAME_INPATIENT_DIFF_TIMES in c.noise_types
    ]
    readmit_set = set(readmit)
    for i in readmit:
        left_index = (i + 1) % len(noisy_cases)
        while left_index in readmit_set:
            left_index = (left_index + 1) % len(noisy_cases)
        left = noisy_cases[left_index]
        right = noisy_cases[i]
        right.inpatient_no = left.inpatient_no
        right.inpatient_times = left.inpatient_times + 1

    main_rows: list[DeliveryRow] = []
    for case in main_cases:
        main_rows.extend(_case_to_rows(case, 0))

    files: list[dict[str, object]] = []

    # 1) 主集：真实形态 xlsx（单行表头）
    main_xlsx = samples_dir / "语料_主集_真实形态.xlsx"
    save_workbook(_build_workbook(main_rows, merged_header=False), main_xlsx)
    files.append(_file_entry(main_xlsx, root, "lis_delivery", "xlsx", 2, main_rows))

    # 2) 主集：合并表头 xlsx
    merged_xlsx = samples_dir / "语料_主集_合并表头.xlsx"
    save_workbook(_build_workbook(main_rows, merged_header=True), merged_xlsx)
    files.append(_file_entry(merged_xlsx, root, "lis_delivery_merged_header", "xlsx", 3, main_rows))

    # 3) 主集：UTF-8-BOM CSV
    utf8_csv = samples_dir / "语料_主集.csv"
    write_csv_rows(utf8_csv, main_rows, encoding="utf-8-sig")
    files.append(_file_entry(utf8_csv, root, "lis_delivery", "csv:utf-8-sig", 1, main_rows))

    # 4) 主集：GB18030 CSV（含 GBK 编不出的字符 → 逼出 gb18030 分支）
    gb_csv = samples_dir / "语料_主集_GB18030.csv"
    write_csv_rows(gb_csv, main_rows, encoding="gb18030", note_column="备注")
    files.append(_file_entry(gb_csv, root, "lis_delivery", "csv:gb18030", 1, main_rows))

    # 5) 主集：缺期望列 → 整批拒收
    dropped_xlsx = samples_dir / "语料_主集_缺列.xlsx"
    write_dropped_column_workbook(dropped_xlsx, main_rows)
    files.append(_file_entry(dropped_xlsx, root, "lis_delivery_dropped_column", "xlsx", 2, main_rows))

    # 6) 主集：旧版 .xls（HTML 表格编码）
    old_xls = samples_dir / "语料_主集_旧格式.xls"
    write_old_xls(old_xls, main_rows)
    files.append(_file_entry(old_xls, root, "lis_delivery_old_xls", "xls:html-table", 1, main_rows))

    # 7) 清洁批（供三路 adapter 一致性对拍）
    clean_rows: list[DeliveryRow] = []
    for case in clean_cases:
        clean_rows.extend(_case_to_rows(case, 0))
    snapshot_dir = samples_dir / "视图导出快照"
    clean_xlsx = snapshot_dir / "回报单_清洁版.xlsx"
    clean_xlsx.parent.mkdir(parents=True, exist_ok=True)
    save_workbook(_build_workbook(clean_rows, merged_header=False), clean_xlsx)
    files.append(_file_entry(clean_xlsx, root, "lis_delivery_clean", "xlsx", 2, clean_rows))
    write_view_snapshots(snapshot_dir, clean_cases)
    for view_name in (
        "LIS_培养视图.csv",
        "HIS_诊断视图.csv",
        "HIS_手术视图.csv",
        "HIS_抗菌药物医嘱视图.csv",
        "护理_体温视图.csv",
        "HIS_病例基础视图.csv",
    ):
        files.append(
            {
                "path": str((snapshot_dir / view_name).relative_to(root)),
                "role": "view_snapshot",
                "encoding": "csv:utf-8-sig",
                "cases": len(clean_cases),
            }
        )

    # 8) 病例事实 JSONL（供人工标注取用；只含事实 + 噪声标签）
    facts_path = samples_dir / "语料_病例事实.jsonl"
    with facts_path.open("w", encoding="utf-8", newline="\n") as handle:
        for position, case in enumerate(main_cases, start=1):
            handle.write(
                json.dumps(
                    {
                        "corpus_case_id": f"CORPUS-{position:04d}",
                        "case_key": case.case_key,
                        "noise_types": list(case.noise_types),
                        "source_ref": f"corpus://语料_主集_真实形态.xlsx#CORPUS-{position:04d}",
                        "input": case.as_input(),
                    },
                    ensure_ascii=False,
                    sort_keys=False,
                )
                + "\n"
            )
    files.append({"path": str(facts_path.relative_to(root)), "role": "case_facts", "cases": len(main_cases)})

    # 9) 压力集（只做鲁棒性与性能，不参与通过判定）
    stress_jsonl = stress_dir / "压力集_200例_不参与通过判定.jsonl"
    with stress_jsonl.open("w", encoding="utf-8", newline="\n") as handle:
        for position, case in enumerate(stress_cases, start=1):
            handle.write(
                json.dumps(
                    {
                        "corpus_case_id": f"STRESS-{position:04d}",
                        "case_key": case.case_key,
                        "noise_types": list(case.noise_types),
                        "source_ref": f"corpus://压力集_200例_不参与通过判定.jsonl#STRESS-{position:04d}",
                        "input": case.as_input(),
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
    stress_xlsx = stress_dir / "压力集_200例_不参与通过判定.xlsx"
    stress_rows: list[DeliveryRow] = []
    for case in stress_cases:
        stress_rows.extend(_case_to_rows(case, 0))
    save_workbook(_build_workbook(stress_rows, merged_header=False), stress_xlsx)
    files.append({"path": str(stress_jsonl.relative_to(root)), "role": "stress_facts", "cases": len(stress_cases)})
    files.append({"path": str(stress_xlsx.relative_to(root)), "role": "stress_delivery", "encoding": "xlsx",
                   "rows": len(stress_rows)})

    dirty_records = sum(1 for case in main_cases if case.noise_types)
    summary = {
        "generator_version": GENERATOR_VERSION,
        "seed": seed,
        "counts": {
            "main_case_facts": len(main_cases),
            "main_rows": len(main_rows),
            "dirty_records": dirty_records,
            "clean_case_facts": len(clean_cases),
            "stress_case_facts": len(stress_cases),
            "stress_field_decisions": len(stress_cases) * 5,
            "stress_rows": len(stress_rows),
        },
        "case_key_formula": "HMAC-SHA256(住院号)[:16] + '#' + 住院次数（密钥为语料侧固定开发密钥）",
        "noise_types": NOISE_DESCRIPTIONS,
        "files": files,
        "case_noise": {
            case.case_key: list(case.noise_types) for case in main_cases if case.noise_types
        },
    }

    manifest_path = samples_dir / "语料_噪声清单.json"
    manifest_path.write_text(
        json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=False) + "\n", encoding="utf-8"
    )
    return summary


def _file_entry(
    path: Path,
    root: Path,
    role: str,
    encoding: str,
    header_row: int,
    rows: list[DeliveryRow],
) -> dict[str, object]:
    """登记一个产出文件及其行级噪声坐标（供测试逐条断言）。"""

    noisy_rows: dict[str, list[str]] = {}
    for offset, row in enumerate(rows):
        if row.noise_types:
            noisy_rows[str(header_row + 1 + offset)] = list(row.noise_types)
    return {
        "path": str(path.relative_to(root)),
        "role": role,
        "encoding": encoding,
        "header_row": header_row,
        "rows": len(rows),
        "noisy_rows": noisy_rows,
    }


def write_readmes(root: Path, summary: dict[str, object]) -> None:
    """写出两个目录的说明文件（数据集隔离声明在 stress README 里）。"""

    counts = summary["counts"]  # type: ignore[index]
    snapshot_dir = root / "tests" / "samples" / "视图导出快照"
    (snapshot_dir / "README.md").write_text(
        """# 只读视图导出快照

本目录内三种取数形态描述**同一批 60 例**脱敏病例，供任务 id 5 / 21 / 22 / 23 的
三路一致性对拍使用：

| 形态 | 文件 | 对应 adapter |
|---|---|---|
| 文件投递（xlsx） | `回报单_清洁版.xlsx` | `ingest/file_adapter.py` |
| 只读 SQL 视图 | `LIS_培养视图.csv` + `HIS_*.csv` + `护理_体温视图.csv` | `ingest/db_adapter.py` |
| 正式接口 | 由 id 23 的协议替身按同一批数据生成 | `ingest/api_adapter.py` |

**本目录内数据为清洁批**（无数据质量噪声），用于逐字段相等对拍；带噪声的主集在
上一级目录（`语料_主集_*`）。

数据为**脱敏合成**语料，不含姓名 / 床号 / 身份证等可识别明细；住院号为不可逆
占位串（`<INPATIENT_NO_0001>`），病例主键由 HMAC 派生。
""",
        encoding="utf-8",
    )

    stress_dir = root / "tests" / "stress"
    (stress_dir / "README.md").write_text(
        f"""# 压力集 —— **不参与通过判定**

> 本目录内的语料**只用于鲁棒性与性能压测**，**不得**用其结果声称准确率、
> 召回率或拒判率。判定回归只读取 `tests/gold/`（人工标注夹具）。

> **文件名也带标记**：`压力集_200例_不参与通过判定.jsonl` / `.xlsx`。
> 目录里不存在「看起来像测试集」的文件名 —— 想拿它算准确率的人，
> 在敲命令前就会先看到这行字。

| 项 | 值 |
|---|---|
| 病例数 | {counts['stress_case_facts']} 例 |
| 字段判定规模 | {counts['stress_field_decisions']} 次（{counts['stress_case_facts']} 例 × 5 要素） |
| 投递行数 | {counts['stress_rows']} 行 |
| 生成方式 | `python scripts/gen_corpus.py`（确定性合成，零外网依赖） |

物理隔离由 `tests/test_dataset_isolation.py` 断言：判定回归只读取 `tests/gold/`
路径；测试代码中出现引用 `tests/stress/` 参与准确率断言即失败。
""",
        encoding="utf-8",
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="确定性病例语料生成器：只产输入与数据质量噪声，不产任何判定标签。",
    )
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help="随机种子（同 seed 输出逐字节一致）")
    parser.add_argument("--out-root", type=Path, default=Path(__file__).resolve().parents[1],
                        help="项目根目录（默认脚本上级目录）")
    parser.add_argument("--main-count", type=int, default=420, help="主集病例数（≥400）")
    parser.add_argument("--clean-count", type=int, default=60, help="清洁批病例数（一致性对拍用）")
    parser.add_argument("--stress-count", type=int, default=200, help="压力集病例数（≥200）")
    parser.add_argument("--offline", action="store_true", help="显式声明断网模式（守卫默认已启用）")
    parser.add_argument("--quiet", action="store_true", help="只输出错误")
    args = parser.parse_args(argv)

    install_offline_guard()

    root = args.out_root.resolve()
    summary = build_corpus(
        root,
        seed=args.seed,
        main_count=args.main_count,
        clean_count=args.clean_count,
        stress_count=args.stress_count,
    )
    write_readmes(root, summary)

    counts = summary["counts"]  # type: ignore[index]
    problems: list[str] = []
    if counts["main_case_facts"] < 400:  # type: ignore[index]
        problems.append(f"主集病例数不足 400：{counts['main_case_facts']}")  # type: ignore[index]
    if counts["dirty_records"] < 60:  # type: ignore[index]
        problems.append(f"脏记录不足 60：{counts['dirty_records']}")  # type: ignore[index]
    if counts["stress_field_decisions"] < 1000:  # type: ignore[index]
        problems.append(f"压力集字段判定不足 1000：{counts['stress_field_decisions']}")  # type: ignore[index]

    if not args.quiet:
        print(f"语料已生成（seed={args.seed}，断网守卫已启用）")
        print(f"  主集病例 {counts['main_case_facts']} 例 / 投递 {counts['main_rows']} 行 / "  # type: ignore[index]
              f"脏记录 {counts['dirty_records']} 例")  # type: ignore[index]
        print(f"  清洁批 {counts['clean_case_facts']} 例（视图导出快照）")  # type: ignore[index]
        print(f"  压力集 {counts['stress_case_facts']} 例 → {counts['stress_field_decisions']} 次字段判定")  # type: ignore[index]
        print("  噪声清单 tests/samples/语料_噪声清单.json")
    for problem in problems:
        print(f"[规模不达标] {problem}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
