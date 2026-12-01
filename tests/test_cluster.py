"""科室 × 病原体滑动窗聚集信号：窗口边界、去重纪律、只认已确认、错误路径。

**这一层在验什么**：聚集信号是给院感科看的**分布信号** —— 「呼吸内科这一周冒出
4 例铜绿假单胞菌」。它**不是**暴发结论，也**不外发**（不外发由
``tests/test_cluster_no_outbound.py`` 单独钉死）。

验的是四条纪律：

1. **只统计已确认记录** —— 未经医师确认的候选**不是感染事实**，进聚集计数
   就成了「疑似病例扎堆」，那是替院感科下结论；
2. **同一病例多标本去重** —— 一次住院查了痰液 + 血培养是**一例**；
3. **跨窗样本只计一次** —— 滑动窗会在同一个病例上滑过多次，合并成一段聚集期
   时该病例只计一次；
4. **阈值恰好等于时按规则表声明的包含关系处理** —— ≥ 还是 > 必须写死，不能含糊。
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pytest

from infection_scan.checkers.rule_spec import (
    RULES,
    RULE_R28_CLUSTER_SIGNAL,
    RuleSpec,
)
from infection_scan.diff.cluster import (
    CLUSTER_ERROR_CODES,
    CLUSTER_OUTBOUND_POLICY,
    CLUSTER_SIGNAL_LABEL,
    ClusterError,
    ClusterObservation,
    ClusterPolicy,
    ClusterResult,
    detect_clusters,
    load_observations,
    observation_from_row,
    observations_from_rows,
    render_cluster_markdown,
)

PERIOD = "2026-02"
RULE = "v2"

DEPT_CODE = "0301"
DEPT_NAME = "呼吸内科"
OTHER_DEPT_CODE = "0402"
OTHER_DEPT_NAME = "神经内科"
PATHOGEN = "铜绿假单胞菌"
OTHER_PATHOGEN = "金黄色葡萄球菌"


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


def make_observation(
    case_key: str,
    day: int,
    *,
    month: int = 2,
    year: int = 2026,
    dept_code: str = DEPT_CODE,
    dept_name: str = DEPT_NAME,
    pathogen: str = PATHOGEN,
    status: str = "confirmed",
    rule_version: str = RULE,
    period: str = PERIOD,
    specimen_no: str = "",
    episode_count: int = 1,
) -> ClusterObservation:
    """构造一条观测（默认已确认、2026-02、呼吸内科、铜绿假单胞菌）。"""

    return ClusterObservation(
        case_key=case_key,
        period=period,
        rule_version=rule_version,
        status=status,
        dept_code=dept_code,
        dept_name=dept_name,
        pathogen_name=pathogen,
        observed_on=dt.date(year, month, day),
        specimen_no=specimen_no,
        episode_count=episode_count,
    )


@pytest.fixture()
def policy_ge3() -> ClusterPolicy:
    """窗口 7 天 / 阈值 ≥3 例（口径规则表里的默认值）。"""

    return ClusterPolicy.from_rule()


# ---------------------------------------------------------------------------
# 一、口径：窗口与阈值来自口径规则表，且版本化
# ---------------------------------------------------------------------------


def test_窗口与阈值来自口径规则表且已版本化():
    """窗口、阈值、包含关系三项都在规则表条目里声明，不是写死在代码里。"""

    assert RULE_R28_CLUSTER_SIGNAL.rule_id == "R28-CLUSTER-SIGNAL"
    assert RULE_R28_CLUSTER_SIGNAL.window_days >= 1
    assert RULE_R28_CLUSTER_SIGNAL.threshold >= 1
    assert RULE_R28_CLUSTER_SIGNAL.rule_version  # 带口径版本
    assert RULE_R28_CLUSTER_SIGNAL.basis_ref  # 带依据条款号

    policy = ClusterPolicy.from_rule()
    assert policy.window_days == RULE_R28_CLUSTER_SIGNAL.window_days
    assert policy.threshold == RULE_R28_CLUSTER_SIGNAL.threshold
    assert policy.threshold_inclusive == RULE_R28_CLUSTER_SIGNAL.threshold_inclusive
    assert policy.rule_version == RULE_R28_CLUSTER_SIGNAL.rule_version
    assert policy.basis_ref == RULE_R28_CLUSTER_SIGNAL.basis_ref


def test_R28已登记进口径规则表():
    """口径条目进表 ⇒ 升版时能被差异集看见（口径变更影响分析）。"""

    ids = [rule.rule_id for rule in RULES]
    assert "R28-CLUSTER-SIGNAL" in ids
    assert len(ids) == len(set(ids))


def test_窗口与阈值属院内细则_标待院方确认():
    """标准未规定「多长算集中」，故 R28 标「经验推断 · 待院感科确认」。"""

    assert RULE_R28_CLUSTER_SIGNAL.confirmed is False
    assert "WS/T 524" in RULE_R28_CLUSTER_SIGNAL.basis_ref


def test_口径非法时报稳定错误码():
    with pytest.raises(ClusterError) as excinfo:
        ClusterPolicy(window_days=0, threshold=3).validate()
    assert excinfo.value.code == "CLUSTER_POLICY_INVALID"

    with pytest.raises(ClusterError) as excinfo:
        ClusterPolicy(window_days=7, threshold=0).validate()
    assert excinfo.value.code == "CLUSTER_POLICY_INVALID"


# ---------------------------------------------------------------------------
# 二、阈值恰好等于时的行为（包含关系写死，不含糊）
# ---------------------------------------------------------------------------


def test_例次数恰好等于阈值_含等号则触发(policy_ge3):
    """默认口径是「≥」：恰好 3 例即触发。"""

    rows = [
        make_observation("c1#1", 1),
        make_observation("c2#1", 2),
        make_observation("c3#1", 3),
    ]
    result = detect_clusters(rows, period=PERIOD, rule_version=RULE, policy=policy_ge3)

    assert result.signal_count == 1
    signal = result.signals[0]
    assert signal.window_count == 3
    assert signal.episode_count == 3
    assert signal.case_count == 3
    assert signal.threshold == 3
    assert signal.threshold_inclusive is True
    assert signal.threshold_text == "≥ 3 例"


def test_例次数恰好等于阈值_不含等号则不触发():
    """改成「>」：恰好 3 例**不**触发（边界由规则表声明，不含糊）。"""

    exclusive = ClusterPolicy(window_days=7, threshold=3, threshold_inclusive=False)
    rows = [
        make_observation("c1#1", 1),
        make_observation("c2#1", 2),
        make_observation("c3#1", 3),
    ]
    result = detect_clusters(rows, period=PERIOD, rule_version=RULE, policy=exclusive)
    assert result.signal_count == 0

    # 多一例即触发 —— 证明差异只在包含关系上
    rows.append(make_observation("c4#1", 4))
    result2 = detect_clusters(rows, period=PERIOD, rule_version=RULE, policy=exclusive)
    assert result2.signal_count == 1
    assert result2.signals[0].window_count == 4
    assert result2.signals[0].threshold_text == "> 3 例"


def test_低于阈值不出信号(policy_ge3):
    rows = [make_observation("c1#1", 1), make_observation("c2#1", 2)]
    result = detect_clusters(rows, period=PERIOD, rule_version=RULE, policy=policy_ge3)
    assert result.signal_count == 0


# ---------------------------------------------------------------------------
# 三、窗口边界：跨窗样本只计一次 / 窗口滑过不同时段
# ---------------------------------------------------------------------------


def test_跨窗样本只计一次_同一病例滑过多个窗口只贡献一次():
    """5 天里 4 例、窗口 7 天：滑动窗滑了 4 次，合并后这 4 例**只计一次**。"""

    rows = [
        make_observation("c1#1", 1),
        make_observation("c2#1", 2),
        make_observation("c3#1", 3),
        make_observation("c4#1", 4),
    ]
    result = detect_clusters(rows, period=PERIOD, rule_version=RULE)

    assert result.signal_count == 1
    signal = result.signals[0]
    assert signal.case_count == 4  # 4 个病例，不是 4+3+2+1 = 10
    assert signal.episode_count == 4
    assert len(signal.case_keys) == len(set(signal.case_keys)) == 4


def test_相隔超过窗口长度的两批不并成一段():
    """两批各 3 例但相隔 30 天：窗口滑不到一起 → 两条独立信号。"""

    rows = [
        make_observation("c1#1", 1),
        make_observation("c2#1", 2),
        make_observation("c3#1", 3),
        make_observation("c4#1", 20),
        make_observation("c5#1", 21),
        make_observation("c6#1", 22),
    ]
    result = detect_clusters(rows, period=PERIOD, rule_version=RULE)

    assert result.signal_count == 2
    starts = sorted(signal.start_date for signal in result.signals)
    ends = sorted(signal.end_date for signal in result.signals)
    assert starts == [dt.date(2026, 2, 1), dt.date(2026, 2, 20)]
    assert ends == [dt.date(2026, 2, 3), dt.date(2026, 2, 22)]
    # 跨信号去重：涉及病例 6 例（两段之间没有重叠病例）
    assert result.involved_case_count == 6


def test_窗口边界_首日与超出窗口的那天不落在同一窗():
    """窗口 7 天：第 1 天与第 8 天相距 7 天，**不**在同一窗口内。"""

    policy = ClusterPolicy(window_days=7, threshold=2)
    rows = [
        make_observation("c1#1", 1),
        make_observation("c2#1", 8),
    ]
    result = detect_clusters(rows, period=PERIOD, rule_version=RULE, policy=policy)
    assert result.signal_count == 0

    # 第 7 天（相距 6 天）在同一窗内 → 触发
    rows2 = [
        make_observation("c1#1", 1),
        make_observation("c2#1", 7),
    ]
    result2 = detect_clusters(rows2, period=PERIOD, rule_version=RULE, policy=policy)
    assert result2.signal_count == 1


def test_命中区间取参与例次的实际日期跨度():
    rows = [
        make_observation("c1#1", 5),
        make_observation("c2#1", 6),
        make_observation("c3#1", 9),
    ]
    result = detect_clusters(rows, period=PERIOD, rule_version=RULE)
    signal = result.signals[0]
    assert signal.start_date == dt.date(2026, 2, 5)
    assert signal.end_date == dt.date(2026, 2, 9)
    assert signal.span_days == 5


# ---------------------------------------------------------------------------
# 四、同一病例多标本去重
# ---------------------------------------------------------------------------


def test_同一病例多标本只计一次():
    """一次住院查了痰液 + 血培养（同病原体）→ **一例**，不是两例。"""

    rows = [
        make_observation("c1#1", 1, specimen_no="SP-001"),
        make_observation("c1#1", 1, specimen_no="SP-002"),
        make_observation("c2#1", 2, specimen_no="SP-003"),
        make_observation("c3#1", 3, specimen_no="SP-004"),
    ]
    result = detect_clusters(rows, period=PERIOD, rule_version=RULE)

    assert result.signal_count == 1
    signal = result.signals[0]
    assert signal.case_count == 3  # 3 例，不是 4 条标本行
    assert signal.episode_count == 3
    assert signal.window_count == 3
    # 标本号留痕（可核对是哪几张回报单）
    assert set(signal.specimen_nos) == {"SP-001", "SP-002", "SP-003", "SP-004"}
    assert len(signal.case_keys) == len(set(signal.case_keys)) == 3


def test_同一病例多标本但例次数为二_按例次计():
    """一次住院里两次感染（例次数 2）→ 窗口里计 2 例次，病例数仍是 1。"""

    rows = [
        make_observation("c1#1", 1, specimen_no="SP-001", episode_count=2),
        make_observation("c2#1", 2),
        make_observation("c3#1", 3),
    ]
    result = detect_clusters(rows, period=PERIOD, rule_version=RULE)
    signal = result.signals[0]
    assert signal.case_count == 3
    assert signal.episode_count == 4  # 2 + 1 + 1
    assert signal.window_count == 4


def test_同一病例不同病原体各成一条():
    """分组键是 (科室, 病原体)：同一病例的两个病原体各进各的组。"""

    rows = [
        make_observation("c1#1", 1, pathogen=PATHOGEN),
        make_observation("c1#1", 1, pathogen=OTHER_PATHOGEN),
        make_observation("c2#1", 2, pathogen=PATHOGEN),
        make_observation("c3#1", 3, pathogen=PATHOGEN),
        make_observation("c4#1", 2, pathogen=OTHER_PATHOGEN),
        make_observation("c5#1", 3, pathogen=OTHER_PATHOGEN),
    ]
    result = detect_clusters(rows, period=PERIOD, rule_version=RULE)

    assert result.signal_count == 2
    by_pathogen = {signal.pathogen_name: signal for signal in result.signals}
    assert set(by_pathogen) == {PATHOGEN, OTHER_PATHOGEN}
    assert by_pathogen[PATHOGEN].case_count == 3
    assert by_pathogen[OTHER_PATHOGEN].case_count == 3


def test_不同科室分开成组():
    rows = [
        make_observation("c1#1", 1, dept_code=DEPT_CODE, dept_name=DEPT_NAME),
        make_observation("c2#1", 2, dept_code=DEPT_CODE, dept_name=DEPT_NAME),
        make_observation("c3#1", 3, dept_code=DEPT_CODE, dept_name=DEPT_NAME),
        make_observation("c4#1", 1, dept_code=OTHER_DEPT_CODE, dept_name=OTHER_DEPT_NAME),
    ]
    result = detect_clusters(rows, period=PERIOD, rule_version=RULE)

    assert result.signal_count == 1
    signal = result.signals[0]
    assert signal.dept_code == DEPT_CODE
    assert signal.dept_name == DEPT_NAME
    assert signal.case_count == 3


# ---------------------------------------------------------------------------
# 五、只统计已确认记录
# ---------------------------------------------------------------------------


def test_候选记录不计入聚集():
    """未确认候选**不是感染事实**：3 条 draft 不出信号。"""

    rows = [
        make_observation("c1#1", 1, status="draft"),
        make_observation("c2#1", 2, status="draft"),
        make_observation("c3#1", 3, status="draft"),
    ]
    result = detect_clusters(rows, period=PERIOD, rule_version=RULE)

    assert result.signal_count == 0
    assert result.observed_case_count == 3
    assert result.confirmed_case_count == 0
    assert result.excluded_status_counts == {"draft": 3}


def test_已确认与已上报都计入_候选不计入():
    """``confirmed`` / ``reported`` 进计数；``returned`` / ``rejected`` / ``withdrawn`` 不进。"""

    rows = [
        make_observation("c1#1", 1, status="confirmed"),
        make_observation("c2#1", 2, status="reported"),
        make_observation("c3#1", 3, status="returned"),
    ]
    result = detect_clusters(rows, period=PERIOD, rule_version=RULE)

    assert result.signal_count == 0  # 2 例未达阈值 3
    assert result.confirmed_case_count == 2
    assert result.excluded_status_counts == {"returned": 1}


def test_已确认病例数达标即出信号():
    rows = [
        make_observation("c1#1", 1, status="confirmed"),
        make_observation("c2#1", 2, status="reported"),
        make_observation("c3#1", 3, status="confirmed"),
        make_observation("c4#1", 3, status="draft"),
    ]
    result = detect_clusters(rows, period=PERIOD, rule_version=RULE)

    assert result.signal_count == 1
    assert result.signals[0].case_count == 3
    assert result.excluded_status_counts == {"draft": 1}


def test_别的监测月份不计入():
    rows = [
        make_observation("c1#1", 1),
        make_observation("c2#1", 2),
        make_observation("c3#1", 3),
        make_observation("c4#1", 1, period="2026-03"),
        make_observation("c5#1", 2, period="2026-03"),
        make_observation("c6#1", 3, period="2026-03"),
    ]
    result = detect_clusters(rows, period=PERIOD, rule_version=RULE)

    assert result.signal_count == 1
    assert result.signals[0].case_count == 3
    assert result.excluded_other_period == 3


# ---------------------------------------------------------------------------
# 六、错误路径（稳定错误码）
# ---------------------------------------------------------------------------


def test_跨口径版本混算被拒():
    rows = [
        make_observation("c1#1", 1, rule_version="v2"),
        make_observation("c2#1", 2, rule_version="v3"),
    ]
    with pytest.raises(ClusterError) as excinfo:
        detect_clusters(rows, period=PERIOD, rule_version="v2")
    assert excinfo.value.code == "CLUSTER_MIXED_RULE_VERSION"
    assert "v3" in str(excinfo.value)


def test_口径版本为空被拒():
    with pytest.raises(ClusterError) as excinfo:
        detect_clusters([], period=PERIOD, rule_version="")
    assert excinfo.value.code == "CLUSTER_RULE_VERSION_MISSING"


def test_监测月份格式非法被拒():
    with pytest.raises(ClusterError) as excinfo:
        detect_clusters([], period="2026-13", rule_version=RULE)
    assert excinfo.value.code == "CLUSTER_PERIOD_INVALID"

    with pytest.raises(ClusterError) as excinfo:
        detect_clusters([], period="202602", rule_version=RULE)
    assert excinfo.value.code == "CLUSTER_PERIOD_INVALID"


def test_状态取值越界被拒():
    row = make_observation("c1#1", 1, status="approved")
    with pytest.raises(ClusterError) as excinfo:
        detect_clusters([row], period=PERIOD, rule_version=RULE)
    assert excinfo.value.code == "CLUSTER_STATUS_UNKNOWN"


def test_缺科室或缺病原体被拒():
    with pytest.raises(ClusterError) as excinfo:
        detect_clusters(
            [make_observation("c1#1", 1, dept_code="")], period=PERIOD, rule_version=RULE
        )
    assert excinfo.value.code == "CLUSTER_OBSERVATION_INVALID"

    with pytest.raises(ClusterError) as excinfo:
        detect_clusters(
            [make_observation("c1#1", 1, pathogen="")], period=PERIOD, rule_version=RULE
        )
    assert excinfo.value.code == "CLUSTER_OBSERVATION_INVALID"


def test_缺病例主键被拒():
    with pytest.raises(ClusterError) as excinfo:
        detect_clusters(
            [make_observation("", 1)], period=PERIOD, rule_version=RULE
        )
    assert excinfo.value.code == "CLUSTER_OBSERVATION_INVALID"


def test_例次数非法被拒():
    with pytest.raises(ClusterError) as excinfo:
        detect_clusters(
            [make_observation("c1#1", 1, episode_count=0)], period=PERIOD, rule_version=RULE
        )
    assert excinfo.value.code == "CLUSTER_OBSERVATION_INVALID"


def test_错误码表齐备():
    """每个错误码都有一句人话说明（运维看得到怎么办）。"""

    assert set(CLUSTER_ERROR_CODES) >= {
        "CLUSTER_MIXED_RULE_VERSION",
        "CLUSTER_RULE_VERSION_MISSING",
        "CLUSTER_PERIOD_INVALID",
        "CLUSTER_OBSERVATION_INVALID",
        "CLUSTER_OBSERVATION_DATE_MISSING",
        "CLUSTER_STATUS_UNKNOWN",
        "CLUSTER_POLICY_INVALID",
        "CLUSTER_LEDGER_INVALID",
    }
    assert all(text.strip() for text in CLUSTER_ERROR_CODES.values())


# ---------------------------------------------------------------------------
# 七、台账 → 观测
# ---------------------------------------------------------------------------


def test_台账行按病原体展开成多条观测():
    row = {
        "case_key": "c1#1",
        "period": PERIOD,
        "rule_version": RULE,
        "status": "confirmed",
        "dept_code": DEPT_CODE,
        "dept_name": DEPT_NAME,
        "pathogen_names": [PATHOGEN, OTHER_PATHOGEN],
        "observed_on": "2026-02-05",
        "episode_count": 1,
    }
    rows = observation_from_row(row)
    assert len(rows) == 2
    assert {item.pathogen_name for item in rows} == {PATHOGEN, OTHER_PATHOGEN}
    assert all(item.observed_on == dt.date(2026, 2, 5) for item in rows)


def test_台账行分号分隔的病原体也认():
    row = {
        "case_key": "c1#1",
        "period": PERIOD,
        "rule_version": RULE,
        "status": "confirmed",
        "dept_code": DEPT_CODE,
        "pathogen_names": f"{PATHOGEN};{OTHER_PATHOGEN}",
        "observed_on": "2026-02-05",
    }
    assert len(observation_from_row(row)) == 2


def test_台账行缺观测日期被拒_不拿监测月份凑():
    row = {
        "case_key": "c1#1",
        "period": PERIOD,
        "rule_version": RULE,
        "status": "confirmed",
        "dept_code": DEPT_CODE,
        "pathogen_names": [PATHOGEN],
    }
    with pytest.raises(ClusterError) as excinfo:
        observation_from_row(row)
    assert excinfo.value.code == "CLUSTER_OBSERVATION_DATE_MISSING"


def test_台账行观测日期无法解析被拒():
    row = {
        "case_key": "c1#1",
        "period": PERIOD,
        "rule_version": RULE,
        "status": "confirmed",
        "dept_code": DEPT_CODE,
        "pathogen_names": [PATHOGEN],
        "observed_on": "上个月某天",
    }
    with pytest.raises(ClusterError) as excinfo:
        observation_from_row(row)
    assert excinfo.value.code == "CLUSTER_OBSERVATION_DATE_MISSING"


def test_台账行缺病原体被拒():
    row = {
        "case_key": "c1#1",
        "period": PERIOD,
        "rule_version": RULE,
        "status": "confirmed",
        "dept_code": DEPT_CODE,
        "observed_on": "2026-02-05",
    }
    with pytest.raises(ClusterError) as excinfo:
        observation_from_row(row)
    assert excinfo.value.code == "CLUSTER_OBSERVATION_INVALID"


def test_读台账JSONL_非法行点名行号(tmp_path: Path):
    path = tmp_path / "台账.jsonl"
    path.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "case_key": "c1#1",
                        "period": PERIOD,
                        "rule_version": RULE,
                        "status": "confirmed",
                        "dept_code": DEPT_CODE,
                        "pathogen_names": [PATHOGEN],
                        "observed_on": "2026-02-01",
                    },
                    ensure_ascii=False,
                ),
                "{ 这不是 JSON",
            ]
        ),
        encoding="utf-8",
    )
    with pytest.raises(ClusterError) as excinfo:
        load_observations(path)
    assert excinfo.value.code == "CLUSTER_LEDGER_INVALID"
    assert "第 2 行" in str(excinfo.value)


def test_读台账JSONL_文件不存在被拒(tmp_path: Path):
    with pytest.raises(ClusterError) as excinfo:
        load_observations(tmp_path / "不存在.jsonl")
    assert excinfo.value.code == "CLUSTER_LEDGER_INVALID"


def test_多行台账展开后可直接检测():
    rows = [
        {
            "case_key": f"c{index}#1",
            "period": PERIOD,
            "rule_version": RULE,
            "status": "confirmed",
            "dept_code": DEPT_CODE,
            "dept_name": DEPT_NAME,
            "pathogen_names": [PATHOGEN],
            "observed_on": f"2026-02-0{index}",
        }
        for index in (1, 2, 3)
    ]
    observations = observations_from_rows(rows)
    result = detect_clusters(observations, period=PERIOD, rule_version=RULE)
    assert result.signal_count == 1
    assert result.signals[0].case_count == 3


# ---------------------------------------------------------------------------
# 八、信号本身：标注、依据、脱敏、确定性
# ---------------------------------------------------------------------------


def test_信号明确标注聚集信号非暴发结论且声明不外发():
    rows = [
        make_observation("c1#1", 1),
        make_observation("c2#1", 2),
        make_observation("c3#1", 3),
    ]
    result = detect_clusters(rows, period=PERIOD, rule_version=RULE)
    signal = result.signals[0]

    assert signal.label == CLUSTER_SIGNAL_LABEL == "聚集信号，非暴发结论"
    assert signal.outbound_policy == CLUSTER_OUTBOUND_POLICY
    assert "不外发" in signal.outbound_policy

    text = render_cluster_markdown(result)
    assert CLUSTER_SIGNAL_LABEL in text
    assert "不外发" in text


def test_信号带依据条款号与口径版本():
    rows = [
        make_observation("c1#1", 1),
        make_observation("c2#1", 2),
        make_observation("c3#1", 3),
    ]
    result = detect_clusters(rows, period=PERIOD, rule_version=RULE)
    signal = result.signals[0]

    assert signal.basis_ref == RULE_R28_CLUSTER_SIGNAL.basis_ref
    assert signal.rule_id == "R28-CLUSTER-SIGNAL"
    assert signal.rule_version == RULE
    assert signal.basis_ref in render_cluster_markdown(result)


def test_信号产出件无姓名床号身份证():
    rows = [
        make_observation("c1#1", 1),
        make_observation("c2#1", 2),
        make_observation("c3#1", 3),
    ]
    result = detect_clusters(rows, period=PERIOD, rule_version=RULE)
    text = render_cluster_markdown(result)
    payload = json.dumps(result.as_json(), ensure_ascii=False)

    for token in ("姓名", "床号", "身份证", "inpatient_no", "bed_no"):
        assert token not in text
        assert token not in payload


def test_两次检测结果逐位相等():
    rows = [
        make_observation("c1#1", 1),
        make_observation("c2#1", 2),
        make_observation("c3#1", 3),
    ]
    first = detect_clusters(rows, period=PERIOD, rule_version=RULE)
    second = detect_clusters(rows, period=PERIOD, rule_version=RULE)

    assert first.as_rows() == second.as_rows()
    assert first.involved_case_count == second.involved_case_count
    assert first.involved_episode_count == second.involved_episode_count


def test_信号按例次降序排列():
    rows = [
        make_observation("c1#1", 1),
        make_observation("c2#1", 2),
        make_observation("c3#1", 3),
        make_observation("c4#1", 1, dept_code=OTHER_DEPT_CODE, dept_name=OTHER_DEPT_NAME),
        make_observation("c5#1", 2, dept_code=OTHER_DEPT_CODE, dept_name=OTHER_DEPT_NAME),
        make_observation("c6#1", 3, dept_code=OTHER_DEPT_CODE, dept_name=OTHER_DEPT_NAME),
        make_observation("c7#1", 4, dept_code=OTHER_DEPT_CODE, dept_name=OTHER_DEPT_NAME),
    ]
    result = detect_clusters(rows, period=PERIOD, rule_version=RULE)

    assert result.signal_count == 2
    counts = [signal.episode_count for signal in result.signals]
    assert counts == sorted(counts, reverse=True)


def test_结果可落CSV标量行():
    rows = [
        make_observation("c1#1", 1),
        make_observation("c2#1", 2),
        make_observation("c3#1", 3),
    ]
    result = detect_clusters(rows, period=PERIOD, rule_version=RULE)
    table = result.as_rows()

    assert len(table) == 1
    row = table[0]
    for key in (
        "dept_code",
        "pathogen_name",
        "window_count",
        "episode_count",
        "case_count",
        "threshold_text",
        "start_date",
        "end_date",
        "basis_ref",
        "label",
        "outbound_policy",
    ):
        assert key in row
        assert row[key] != ""


def test_无信号时的Markdown说明本期无聚集():
    result = detect_clusters([], period=PERIOD, rule_version=RULE)
    text = render_cluster_markdown(result)
    assert "未发现达到阈值的聚集信号" in text
    assert CLUSTER_SIGNAL_LABEL in text


def test_结果对象类型与字段齐备():
    rows = [
        make_observation("c1#1", 1),
        make_observation("c2#1", 2),
        make_observation("c3#1", 3),
    ]
    result = detect_clusters(rows, period=PERIOD, rule_version=RULE)

    assert isinstance(result, ClusterResult)
    assert result.period == PERIOD
    assert result.rule_version == RULE
    assert result.policy.window_days == RULE_R28_CLUSTER_SIGNAL.window_days
    assert result.duration_ms >= 0
    assert result.observed_case_count == 3
    assert result.confirmed_case_count == 3


def test_规则条目可被替换_窗口变更只改数据():
    """口径升版：换一条规则条目即可，统计代码不动。"""

    widened = replace_rule = RuleSpec(
        rule_id=RULE_R28_CLUSTER_SIGNAL.rule_id,
        element=RULE_R28_CLUSTER_SIGNAL.element,
        operator=RULE_R28_CLUSTER_SIGNAL.operator,
        basis_ref=RULE_R28_CLUSTER_SIGNAL.basis_ref,
        rule_version="v3",
        title=RULE_R28_CLUSTER_SIGNAL.title,
        confirmed=False,
        window_days=30,
        threshold=2,
        threshold_inclusive=True,
    )
    assert replace_rule is widened

    policy = ClusterPolicy.from_rule(widened)
    rows = [
        make_observation("c1#1", 1, rule_version="v3"),
        make_observation("c2#1", 20, rule_version="v3"),
    ]
    result = detect_clusters(rows, period=PERIOD, rule_version="v3", policy=policy)

    # 窗口 30 天 → 相隔 19 天的两例落进同一窗
    assert result.signal_count == 1
    assert result.signals[0].window_days == 30
    assert result.signals[0].threshold == 2


# ---------------------------------------------------------------------------
# 九、信号只进界面与周报：周报里带上聚集信号
# ---------------------------------------------------------------------------


def test_周报里带上聚集信号():
    """聚集信号进周报（不外发的那一头就是界面与周报）。"""

    from infection_scan.diff.metrics import ConfirmedCase
    from infection_scan.diff.report import build_weekly_report

    records = [
        ConfirmedCase(
            case_key=f"c{index}#1",
            period=PERIOD,
            rule_version=RULE,
            status="confirmed",
            dept_code=DEPT_CODE,
            dept_name=DEPT_NAME,
            pathogen_names=(PATHOGEN,),
        )
        for index in (1, 2, 3)
    ]
    result = detect_clusters(
        [
            make_observation(f"c{index}#1", index)
            for index in (1, 2, 3)
        ],
        period=PERIOD,
        rule_version=RULE,
    )
    report = build_weekly_report(
        records, period=PERIOD, rule_version=RULE, cluster_signals=result.signals
    )

    assert len(report.cluster_signals) == 1
    text = report.as_markdown()
    assert "聚集信号" in text
    assert CLUSTER_SIGNAL_LABEL in text
    assert "不外发" in text
    assert PATHOGEN in text

    payload = report.as_json()
    assert len(payload["cluster_signals"]) == 1
    assert payload["cluster_signals"][0]["pathogen_name"] == PATHOGEN
    assert "聚集信号，非暴发结论" in report.as_html()


def test_周报不带信号时不受影响():
    """没给信号时周报与从前一样（不凭空多一节）。"""

    from infection_scan.diff.metrics import ConfirmedCase
    from infection_scan.diff.report import build_weekly_report

    records = [
        ConfirmedCase(
            case_key="c1#1",
            period=PERIOD,
            rule_version=RULE,
            status="confirmed",
            dept_code=DEPT_CODE,
            dept_name=DEPT_NAME,
            pathogen_names=(PATHOGEN,),
        )
    ]
    report = build_weekly_report(records, period=PERIOD, rule_version=RULE)

    assert report.cluster_signals == ()
    assert "聚集信号" not in report.as_markdown()


# ---------------------------------------------------------------------------
# 十、运维通道：CLI 端到端
# ---------------------------------------------------------------------------


def test_cli_cluster端到端_终端摘要与落盘(tmp_path: Path, capsys):
    """运维通道跑一次：终端摘要 + Markdown 落盘。"""

    from infection_scan.cli import main

    ledger = tmp_path / "台账.jsonl"
    ledger.write_text(
        "\n".join(
            json.dumps(
                {
                    "case_key": f"c{index}#1",
                    "period": PERIOD,
                    "rule_version": RULE,
                    "status": "confirmed",
                    "dept_code": DEPT_CODE,
                    "dept_name": DEPT_NAME,
                    "pathogen_names": [PATHOGEN],
                    "observed_on": f"2026-02-0{index}",
                },
                ensure_ascii=False,
            )
            for index in (1, 2, 3)
        ),
        encoding="utf-8",
    )
    out = tmp_path / "聚集信号.md"

    code = main(
        [
            "cluster",
            "--records",
            str(ledger),
            "--period",
            PERIOD,
            "--rule-version",
            RULE,
            "--out",
            str(out),
        ]
    )
    captured = capsys.readouterr()

    assert code == 0
    assert "聚集信号，非暴发结论" in captured.out
    assert "不外发" in captured.out
    assert out.exists()
    text = out.read_text(encoding="utf-8")
    assert PATHOGEN in text
    assert "不外发" in text


def test_cli_cluster_json输出(tmp_path: Path, capsys):
    """机读输出（界面与归档用这份）。"""

    from infection_scan.cli import main

    ledger = tmp_path / "台账.jsonl"
    ledger.write_text(
        "\n".join(
            json.dumps(
                {
                    "case_key": f"c{index}#1",
                    "period": PERIOD,
                    "rule_version": RULE,
                    "status": "confirmed",
                    "dept_code": DEPT_CODE,
                    "dept_name": DEPT_NAME,
                    "pathogen_names": [PATHOGEN],
                    "observed_on": f"2026-02-0{index}",
                },
                ensure_ascii=False,
            )
            for index in (1, 2, 3)
        ),
        encoding="utf-8",
    )
    out = tmp_path / "聚集信号.md"

    code = main(
        [
            "cluster",
            "--records",
            str(ledger),
            "--period",
            PERIOD,
            "--rule-version",
            RULE,
            "--out",
            str(out),
            "--json",
        ]
    )
    captured = capsys.readouterr()

    assert code == 0
    payload = json.loads(captured.out)
    assert payload["signal_count"] == 1
    assert payload["label"] == CLUSTER_SIGNAL_LABEL
    assert "不外发" in payload["outbound_policy"]


def test_cli_cluster输入非法时退出码2(tmp_path: Path, capsys):
    """台账坏掉 → 报错带稳定错误码，退出码 2。"""

    from infection_scan.cli import main

    ledger = tmp_path / "台账.jsonl"
    ledger.write_text("{ 这不是 JSON\n", encoding="utf-8")

    code = main(
        ["cluster", "--records", str(ledger), "--period", PERIOD, "--rule-version", RULE]
    )
    captured = capsys.readouterr()

    assert code == 2
    assert "CLUSTER_LEDGER_INVALID" in captured.err
    assert "第 1 行" in captured.err


def test_cli_cluster阈值含等号可切(tmp_path: Path, capsys):
    """``--exclusive`` 把「≥」切成「>」，边界行为随之改变。"""

    from infection_scan.cli import main

    ledger = tmp_path / "台账.jsonl"
    ledger.write_text(
        "\n".join(
            json.dumps(
                {
                    "case_key": f"c{index}#1",
                    "period": PERIOD,
                    "rule_version": RULE,
                    "status": "confirmed",
                    "dept_code": DEPT_CODE,
                    "dept_name": DEPT_NAME,
                    "pathogen_names": [PATHOGEN],
                    "observed_on": f"2026-02-0{index}",
                },
                ensure_ascii=False,
            )
            for index in (1, 2, 3)
        ),
        encoding="utf-8",
    )
    out = tmp_path / "聚集信号.md"

    code = main(
        [
            "cluster",
            "--records",
            str(ledger),
            "--period",
            PERIOD,
            "--rule-version",
            RULE,
            "--out",
            str(out),
            "--exclusive",
            "--json",
        ]
    )
    captured = capsys.readouterr()

    assert code == 0
    payload = json.loads(captured.out)
    assert payload["signal_count"] == 0  # 恰好 3 例，「>3」不触发
