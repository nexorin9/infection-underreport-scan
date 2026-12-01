"""诊断要素检查器（``checkers/diagnosis.py``）的测试。

**这一层要守住什么**：诊断要素同时管三样东西（附录 A.2.1 的疾病诊断、
附录 A.2.2 的感染诊断与感染与原发疾病的关系），院感科最怕的是「两处登记
对不上」被当成齐备——那等于把一条对不上的记录直接推给医师确认。

本文件把四条路径各钉住：

* **齐备**：疾病诊断在、关系取值合法、时间序正常；
* **缺失**：疾病诊断为空 → 报「缺疾病诊断」（可执行动作是退回补录）；
* **冲突**：关系取值越界 / 感染诊断与疾病诊断对不上 → 报冲突并列出两侧取值；
* **不可判定**：来源未取到 / 主键不可派生 / 要素跨科室 / 时间序越窗而口径
  未声明 → 一律拒判，**不猜**。

另外钉住三条纪律：

1. 每条结论的 ``basis_ref`` 必须指向附录 A.2.1 或 A.2.2、``source_views``
   非空、``duration_ms`` 存在（**半条结论不算结论**）；
2. 「感染与原发疾病的关系」是附录 A.2.2 原文的**四值**（无影响 / 加重病情 /
   直接死亡 / 间接死亡）——不是五值，值域写错一个取值就会把合法记录判成冲突；
3. 端到端：**文件投递路**里带「诊断类别」列的诊断导出，感染诊断必须能被
   分出来并判出冲突（三路取数口径一致，不是只有某一路生效）。
"""

from __future__ import annotations

import csv
import datetime as dt
from pathlib import Path

import pytest

from infection_scan.checkers.diagnosis import (
    DIAGNOSIS_CATEGORY_DISEASE,
    DIAGNOSIS_CATEGORY_INFECTION,
    DIAGNOSIS_TIME_WINDOW_POLICY,
    DiagnosisChecker,
    DiagnosisTimeWindowPolicy,
    INFECTION_RELATION_VALUES,
    check_diagnosis,
    split_diagnosis,
)
from infection_scan.checkers.verdict import (
    VERDICT_COMPLETE,
    VERDICT_CONFLICT,
    VERDICT_MISSING,
    VERDICT_UNDETERMINED,
    VERDICT_VALUES,
)

# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------

VIEWS = ("HIS_诊断视图",)
SECRET = "diagnosis-test-secret"


def _record(**overrides):
    """一条最小病例记录（默认：疾病诊断齐备、关系合法、时间序正常）。"""

    from infection_scan.normalize import CaseRecord

    base = {
        "case_key": "04e0a31d4d408a55#1",
        "inpatient_times": 1,
        "dept_code": "0301",
        "dept_name": "呼吸内科",
        "specimen_no": "<SPECIMEN_NO_0001>",
        "specimen_type": "痰液",
        "pathogen_name": "铜绿假单胞菌",
        "culture_send_date": dt.date(2026, 2, 1),
        "diagnosis": [{"name": "肺部感染", "code": "J15.9", "time": "2026-01-31"}],
    }
    base.update(overrides)
    return CaseRecord(**base)


def _check(record, **kwargs):
    return check_diagnosis(record, source_views=VIEWS, **kwargs)


# ---------------------------------------------------------------------------
# 路径一：齐备
# ---------------------------------------------------------------------------


def test_complete_when_diagnosis_present_and_relation_legal() -> None:
    """疾病诊断在、关系取值合法、时间序正常 → 齐备。"""

    verdict = _check(_record(infection_relation="无影响"))
    assert verdict.verdict == VERDICT_COMPLETE
    assert verdict.element == "诊断"
    assert verdict.expected_missing_elements == ()
    assert verdict.conflict_detail == ()
    assert "附录 A.2.1" in verdict.basis_ref


@pytest.mark.parametrize("relation", INFECTION_RELATION_VALUES)
def test_all_four_relation_values_are_legal(relation: str) -> None:
    """附录 A.2.2 的四个取值逐个判齐备（值域写错一个就会在这里红）。"""

    verdict = _check(_record(infection_relation=relation))
    assert verdict.verdict == VERDICT_COMPLETE, verdict.detail


def test_relation_value_domain_is_four_values_from_the_standard() -> None:
    """关系值域 = 附录 A.2.2 原文的四个取值（**不是五值**）。"""

    assert INFECTION_RELATION_VALUES == ("无影响", "加重病情", "直接死亡", "间接死亡")


def test_relation_may_be_absent_without_blocking_completeness() -> None:
    """关系没登记不阻断诊断要素的齐备性（它是附加字段，不是必填）。"""

    verdict = _check(_record(infection_relation=None))
    assert verdict.verdict == VERDICT_COMPLETE


# ---------------------------------------------------------------------------
# 路径二：缺失
# ---------------------------------------------------------------------------


def test_missing_when_diagnosis_list_is_empty() -> None:
    """疾病诊断为空 → 报缺失，并列明缺的是「疾病诊断」。"""

    verdict = _check(_record(diagnosis=[]))
    assert verdict.verdict == VERDICT_MISSING
    assert verdict.expected_missing_elements == ("疾病诊断",)
    assert "附录 A.2.1" in verdict.basis_ref


def test_empty_disease_diagnosis_with_infection_diagnosis_is_missing_not_conflict() -> None:
    """疾病诊断为空 + 有感染诊断 → 仍报缺失。

    空集合**不参与**跨集合比对：「没记」不是「记了不一样的值」。报冲突会
    把可执行的动作（退回补录疾病诊断）换成「定以哪边为准」，反而更难办。
    """

    record = _record(
        diagnosis=[{"name": "中心静脉导管相关血流感染", "time": "2026-01-30",
                    "category": DIAGNOSIS_CATEGORY_INFECTION}]
    )
    verdict = _check(record)
    assert verdict.verdict == VERDICT_MISSING
    assert verdict.expected_missing_elements == ("疾病诊断",)


# ---------------------------------------------------------------------------
# 路径三：冲突
# ---------------------------------------------------------------------------


def test_conflict_when_relation_value_out_of_domain() -> None:
    """关系取值不在附录 A.2.2 的 4 值域内 → 冲突，并列出实际取值与允许值域。"""

    verdict = _check(_record(infection_relation="无感染症状"))
    assert verdict.verdict == VERDICT_CONFLICT
    assert verdict.conflict_detail
    joined = "｜".join(verdict.conflict_detail)
    assert "无感染症状" in joined
    assert "附录 A.2.2 允许值域" in joined
    assert "附录 A.2.2" in verdict.basis_ref


def test_conflict_when_infection_diagnosis_and_disease_diagnosis_do_not_overlap() -> None:
    """感染诊断与疾病诊断无交集 → 冲突，并列出两侧取值。"""

    record = _record(
        diagnosis=[
            {"name": "肺部感染", "code": "J15.9", "time": "2026-01-31"},
            {"name": "中心静脉导管相关血流感染", "time": "2026-01-30",
             "category": DIAGNOSIS_CATEGORY_INFECTION},
        ]
    )
    verdict = _check(record)
    assert verdict.verdict == VERDICT_CONFLICT
    joined = "｜".join(verdict.conflict_detail)
    assert "中心静脉导管相关血流感染" in joined
    assert "肺部感染" in joined
    assert "附录 A.2.2" in verdict.basis_ref


def test_infection_diagnosis_overlapping_disease_diagnosis_is_not_a_conflict() -> None:
    """感染诊断与疾病诊断能对上 → 不判冲突（交集非空即不冲突）。"""

    record = _record(
        diagnosis=[
            {"name": "肺部感染", "code": "J15.9", "time": "2026-01-31"},
            {"name": "肺部感染", "time": "2026-01-31",
             "category": DIAGNOSIS_CATEGORY_INFECTION},
        ]
    )
    verdict = _check(record)
    assert verdict.verdict == VERDICT_COMPLETE


def test_conflict_detail_lists_both_sides() -> None:
    """冲突明细必须同时给出「感染诊断实际取值」与「疾病诊断实际取值」。"""

    record = _record(
        diagnosis=[
            {"name": "肺炎", "time": "2026-01-31"},
            {"name": "尿路感染", "time": "2026-01-30",
             "category": DIAGNOSIS_CATEGORY_INFECTION},
        ]
    )
    verdict = _check(record)
    labels = [item.split(":", 1)[0] for item in verdict.conflict_detail]
    assert "感染诊断实际取值" in labels
    assert "疾病诊断实际取值" in labels


# ---------------------------------------------------------------------------
# 路径四：不可判定（拒判，不猜）
# ---------------------------------------------------------------------------


def test_undetermined_when_source_not_retrieved() -> None:
    """来源未取到（None）→ 不可判定，不是「要素缺失」。"""

    verdict = _check(_record(diagnosis=None))
    assert verdict.verdict == VERDICT_UNDETERMINED
    assert "未取到" in verdict.detail
    assert verdict.expected_missing_elements == ()


def test_undetermined_when_primary_key_not_derivable() -> None:
    """住院次数非法 → 主键派生不出来 → 拒判挂起，不猜也不合并。"""

    verdict = _check(_record(inpatient_times=0, inpatient_times_raw="第一次"))
    assert verdict.verdict == VERDICT_UNDETERMINED
    assert "住院次数" in verdict.detail


def test_undetermined_when_element_crosses_departments() -> None:
    """要素分散跨科室 → 不可判（不跨科室借用，也不判缺失）。"""

    record = _record(
        diagnosis=[{"name": "肺炎", "time": "2026-01-31", "dept": "0501"}],
    )
    verdict = _check(record)
    assert verdict.verdict == VERDICT_UNDETERMINED
    assert "跨科室" in verdict.detail


def test_undetermined_when_diagnosis_time_after_send_date_and_policy_undeclared() -> None:
    """诊断时间晚于送检日期，而院内口径**未声明**允许窗 → 拒判，不猜一个窗。"""

    assert DIAGNOSIS_TIME_WINDOW_POLICY is None, (
        "本轮口径规则表尚未声明该允许窗；一旦声明，这条用例的落点会变，"
        "须同步改测试与文档"
    )
    record = _record(
        diagnosis=[{"name": "肺部感染", "time": "2026-02-05"}],
    )
    verdict = _check(record)
    assert verdict.verdict == VERDICT_UNDETERMINED
    assert "送检日期" in verdict.detail


def test_undetermined_when_diagnosis_time_unparsable() -> None:
    """诊断时间非空但不是合法日期 → 连时间序都核不了 → 拒判。"""

    record = _record(diagnosis=[{"name": "肺部感染", "time": "去年某天"}])
    verdict = _check(record)
    assert verdict.verdict == VERDICT_UNDETERMINED
    assert "无法解析" in verdict.detail


def test_conflict_when_declared_time_window_is_exceeded() -> None:
    """口径**已声明**允许窗且超出 → 按声明改判冲突（改的是口径，不是代码）。"""

    policy = DiagnosisTimeWindowPolicy(
        policy_id="R1-DIAGNOSIS-TIME-ORDER",
        max_days_after_send=2,
        verdict=VERDICT_CONFLICT,
        basis_ref="WS/T 312—2023 附录 A.2.1",
        note="院内只容忍 2 日补录滞后。",
    )
    record = _record(diagnosis=[{"name": "肺部感染", "time": "2026-02-05"}])
    verdict = _check(record, time_window_policy=policy)
    assert verdict.verdict == VERDICT_CONFLICT
    assert "允许窗" in "｜".join(verdict.conflict_detail) + verdict.detail


def test_complete_when_declared_time_window_is_respected() -> None:
    """口径已声明、诊断时间在允许窗内 → 不判（正常补录滞后不算问题）。"""

    policy = DiagnosisTimeWindowPolicy(
        policy_id="R1-DIAGNOSIS-TIME-ORDER",
        max_days_after_send=2,
        verdict=VERDICT_CONFLICT,
        basis_ref="WS/T 312—2023 附录 A.2.1",
    )
    record = _record(diagnosis=[{"name": "肺部感染", "time": "2026-02-02"}])
    verdict = _check(record, time_window_policy=policy)
    assert verdict.verdict == VERDICT_COMPLETE


# ---------------------------------------------------------------------------
# 结论契约（三字段齐备 + 不含可识别字段）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "overrides",
    [
        {},
        {"diagnosis": []},
        {"diagnosis": None},
        {"infection_relation": "无感染症状"},
        {"diagnosis": [{"name": "肺炎", "time": "2026-02-05"}]},
    ],
)
def test_every_verdict_carries_the_three_mandatory_fields(overrides) -> None:
    """每条结论必带 basis_ref / source_views / duration_ms。"""

    verdict = _check(_record(**overrides))
    assert verdict.basis_ref.strip()
    assert verdict.source_views
    assert verdict.duration_ms >= 0
    assert verdict.verdict in VERDICT_VALUES
    assert verdict.element == "诊断"


def test_basis_ref_points_at_appendix_a21_or_a22() -> None:
    """依据条款号必须落在附录 A.2.1 / A.2.2 上（带口径版本后缀）。"""

    for overrides in (
        {},
        {"diagnosis": []},
        {"infection_relation": "无感染症状"},
    ):
        verdict = _check(_record(**overrides))
        assert "WS/T 312—2023 附录 A.2.1" in verdict.basis_ref or (
            "WS/T 312—2023 附录 A.2.2" in verdict.basis_ref
        ), verdict.basis_ref
        assert "@v" in verdict.basis_ref


def test_verdict_carries_no_patient_identifiable_fields() -> None:
    """结论里不出现姓名 / 床号 / 身份证等可识别明细。"""

    verdict = _check(_record(infection_relation="无感染症状"))
    payload = verdict.as_row()
    for token in ("姓名", "床号", "身份证"):
        assert token not in str(payload)


# ---------------------------------------------------------------------------
# 诊断条目拆分口径
# ---------------------------------------------------------------------------


def test_split_diagnosis_separates_infection_from_disease_entries() -> None:
    """按「诊断类别」拆分：感染诊断 vs 疾病诊断。"""

    entries = [
        {"name": "肺炎"},
        {"name": "尿路感染", "category": DIAGNOSIS_CATEGORY_INFECTION},
        {"name": "高血压", "category": DIAGNOSIS_CATEGORY_DISEASE},
    ]
    disease, infection = split_diagnosis(entries)
    assert [item["name"] for item in disease] == ["肺炎", "高血压"]
    assert [item["name"] for item in infection] == ["尿路感染"]


def test_entries_without_category_are_all_disease_diagnosis() -> None:
    """视图没登记「诊断类别」时全部算疾病诊断（不猜感染诊断是谁）。"""

    disease, infection = split_diagnosis([{"name": "肺炎"}, {"name": "高血压"}])
    assert len(disease) == 2
    assert infection == []


# ---------------------------------------------------------------------------
# 注册表：诊断检查器已注册且声明齐备
# ---------------------------------------------------------------------------


def test_diagnosis_checker_is_registered_with_declared_inputs() -> None:
    """注册表里能取到诊断检查器，入参声明落在统一结构字段内。"""

    from infection_scan.checkers.registry import REGISTRY

    checker = REGISTRY.get("诊断")
    assert isinstance(checker, DiagnosisChecker)
    assert checker.name == "diagnosis-element"
    assert set(checker.inputs) == {"diagnosis", "infection_relation", "culture_send_date"}
    assert checker.source_views == ("HIS_诊断视图",)
    assert "附录 A.2.1" in checker.basis_ref


# ---------------------------------------------------------------------------
# 端到端：文件投递路带「诊断类别」列 → 感染诊断分得出来
# ---------------------------------------------------------------------------


def test_file_delivery_route_carries_diagnosis_category_into_the_verdict(tmp_path) -> None:
    """检验科 / HIS 侧导出的诊断 CSV 带「诊断类别」列 → 感染诊断被分出来并判冲突。

    这条用例守的是**三路口径一致**：感染诊断这条判定算子不能只在某一路生效。
    """

    from fixtures.conformance_sample import build_file_delivery
    from infection_scan.config import Config
    from infection_scan.ingest.file_adapter import FileAdapter

    inbox = build_file_delivery(tmp_path / "inbox")
    diagnosis_csv = inbox / "HIS_诊断视图.csv"
    rows = list(csv.DictReader(diagnosis_csv.open("r", encoding="utf-8-sig", newline="")))
    fields = list(rows[0].keys()) + ["诊断类别"]
    for row in rows:
        # 原有诊断条目都是疾病诊断（附录 A.2.1）
        row["诊断类别"] = DIAGNOSIS_CATEGORY_DISEASE
    with diagnosis_csv.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    extra = {
        "住院号": "<INPATIENT_NO_0001>",
        "住院次数": "1",
        "诊断名称": "中心静脉导管相关血流感染",
        "诊断编码": "",
        "诊断时间": "2026-01-30",
        "科室编码": "0301",
        "科室名称": "呼吸内科",
        "诊断类别": DIAGNOSIS_CATEGORY_INFECTION,
    }
    with diagnosis_csv.open("a", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writerow(extra)

    result = FileAdapter(Config(case_key_secret=SECRET), inbox_dir=inbox).read()
    assert result.issues == [], result.issues
    target = next(
        record for record in result.records if record.specimen_no == "<SPECIMEN_NO_0001>"
    )
    categories = {entry.get("category") for entry in target.diagnosis or []}
    assert DIAGNOSIS_CATEGORY_INFECTION in categories, target.diagnosis

    verdict = _check(target)
    assert verdict.verdict == VERDICT_CONFLICT, verdict.detail
    assert "中心静脉导管相关血流感染" in "｜".join(verdict.conflict_detail)
