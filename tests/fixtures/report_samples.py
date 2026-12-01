"""上报写回的样例数据（tests/ 数据层）。

出站路径的样例**只含脱敏占位**：住院号用不可逆占位串、床号用占位床位，
不含姓名 / 身份证。样例病例事实与判定内核共用同一套占位口径
（``<INPATIENT_NO_A>`` 之类），便于与金标准逐条对照。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

from infection_scan.outbound.client import ReportCase

#: 脱敏占位住院号
INPATIENT_NO = "<INPATIENT_NO_A>"

#: 监测月份
PERIOD = "2026-02"

#: 口径版本
RULE_VERSION = "v2"

#: 脱敏病例主键（HMAC 派生形态）
CASE_KEY = "9ae5a776899a8ffa#1"


@dataclass(frozen=True)
class FakeCandidate:
    """出站只认的那几个属性（与确认门那侧的 ``CandidateRecord`` 同形）。"""

    case_key: str = CASE_KEY
    period: str = PERIOD
    rule_version: str = RULE_VERSION
    status: str = "confirmed"
    idempotency_key: str = f"{CASE_KEY}|{PERIOD}|{RULE_VERSION}"


def sample_candidate(**overrides: Any) -> FakeCandidate:
    """一条已确认候选。

    改了 ``case_key`` / ``period`` / ``rule_version`` 里的任一段，幂等键会**跟着
    重算**（幂等键本来就是这三段拼出来的）；要构造「键与三段对不上」的坏候选，
    显式传 ``idempotency_key=...``。
    """

    base = FakeCandidate()
    candidate = replace(base, **overrides)
    if not {"case_key", "period", "rule_version"} & set(overrides):
        return candidate
    if "idempotency_key" in overrides:
        return candidate
    return replace(
        candidate,
        idempotency_key=(
            f"{candidate.case_key}|{candidate.period}|{candidate.rule_version}"
        ),
    )


def sample_case(**overrides: Any) -> ReportCase:
    """一份**字段齐备**的上报字段集（缺项测试时用 overrides 挖空）。"""

    base = ReportCase(
        monitor_month=PERIOD,
        inpatient_no=INPATIENT_NO,
        inpatient_times=1,
        dept_code="0301",
        dept_name="呼吸内科",
        bed_no="12床",
        sex="男",
        age=67,
        admission_date="2026-02-03",
        discharge_date="2026-02-11",
        inpatient_days=8,
        cost_total=12860.50,
        diagnosis=[{"name": "社区获得性肺炎", "code": "J18.900"}],
        disease_outcome="好转",
        incision_type="清洁切口",
        infection_date="2026-02-07",
        infection_diagnosis=["医院获得性肺炎"],
        infection_relation="加重病情",
        risk_factors=["使用有创呼吸机"],
        culture_specimen="痰液",
        culture_send_date="2026-02-05",
        pathogen_name="铜绿假单胞菌",
        susceptibility_result=[{"drug": "头孢曲松", "result": "耐药"}],
        antibiotic_usage=[
            {"name": "美罗培南", "start": "2026-02-06", "stop": "2026-02-11", "status": "已停"}
        ],
        temperature_record=[{"time": "2026-02-05T08:00:00", "value": 38.6}],
    )
    return replace(base, **overrides)
