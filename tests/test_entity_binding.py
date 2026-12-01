"""实体绑定与归一化验收：住院号 × 住院次数 → 病例主键。

本任务承诺的五类行为，各 ≥1 用例：

1. **住院次数缺失 → 拒判**：按「当前在院」匹配；匹配不到就挂起
   （``pending_binding``）判 ``undetermined``，不猜、不并到别的住院次上
2. **同住院号不同住院次数 → 两例**：绝不合并，``case_key`` 必须不同
3. **同一标本多行药敏按行展开**：行 → 药敏条目；展开前后 ``case_key`` 不变
4. **病原体不做模糊合并**：同名不同属各成一条
5. **脱敏字段不外泄**：姓名 / 床号 / 身份证不进 ``CaseRecord`` 与产出件

另附两条纪律：HMAC 输入的规范化（空白与大小写）、床号只在写回上报 body 时
按院内脱敏口径取值。
"""

from __future__ import annotations

import datetime as dt
import json

import pytest

from infection_scan.checkers.rules import (
    VERDICT_UNDETERMINED,
    check_culture_core,
    check_diagnosis,
)
from infection_scan.ingest.normalize import (
    ANTIBIOTIC_VIEW,
    CONTEXT_SOURCE_VIEWS,
    CULTURE_VIEW,
    DIAGNOSIS_VIEW,
    OPERATION_VIEW,
    TEMPERATURE_VIEW,
    BindingIndex,
    BindingStatus,
    NormalizeErrorCode,
    PiiLeakError,
    RawCaseContext,
    RawCultureRow,
    assert_no_pii,
    assert_report_body_allowed,
    bed_no_for_report,
    canonical_inpatient_no,
    find_pii,
    normalize_records,
    scrub_pii,
)
from infection_scan.normalize import derive_case_key

SECRET = "unit-test-case-key-secret"
SEND_DATE = dt.date(2026, 2, 1)


def _row(
    *,
    specimen_no: str = "<SPECIMEN_NO_0001>",
    pathogen: str = "铜绿假单胞菌",
    drug: str = "",
    result: str = "",
    inpatient_no: str = "<INPATIENT_NO_0001>",
    inpatient_times: int | None = 1,
    row_number: int = 2,
) -> RawCultureRow:
    return RawCultureRow(
        specimen_no=specimen_no,
        pathogen_name=pathogen,
        specimen_type="痰液",
        drug_name=drug,
        susceptibility_result=result,
        culture_send_date=SEND_DATE,
        culture_report_time=dt.datetime(2026, 2, 3, 7, 0),
        inpatient_no=inpatient_no,
        inpatient_times=inpatient_times,
        dept_code="0301",
        dept_name="呼吸内科",
        source="HIS_培养视图",
        row_number=row_number,
    )


# ---------------------------------------------------------------------------
# 1. 住院次数缺失 → 拒判
# ---------------------------------------------------------------------------


def test_missing_inpatient_times_is_pending_binding_and_undetermined():
    """住院次取不到且按当前在院也匹配不到 → 挂起待人工处理，判不可判定。"""

    result = normalize_records(
        [_row(inpatient_times=None)],
        case_key_secret=SECRET,
        keep_unbound=True,
    )

    assert len(result.records) == 1
    record = result.records[0]
    assert record.binding_status == BindingStatus.PENDING_BINDING
    assert record.case_key == "", "绑定不上时不得凭空造一个病例主键"
    assert record.inpatient_times == 0
    assert "不猜" in record.binding_note
    assert result.pending_binding == [record]

    # 判定层按附录 A.1 拒判：不可判定，不是「缺要素」
    verdict = check_culture_core(record, source_views=[CULTURE_VIEW])
    assert verdict.verdict == VERDICT_UNDETERMINED
    assert "住院次数" in verdict.detail

    codes = {issue.error_code for issue in result.issues}
    assert NormalizeErrorCode.MISSING_INPATIENT_TIMES in codes
    issue = next(
        i for i in result.issues if i.error_code == NormalizeErrorCode.MISSING_INPATIENT_TIMES
    )
    assert issue.column == "住院次数"
    assert issue.retryable is True


def test_missing_inpatient_times_is_bound_by_current_admission_index():
    """住院次缺失但能按「当前在院」匹配 → 绑定成功，不挂起。"""

    index = BindingIndex.from_base_case_rows(
        [
            {"住院号": "<INPATIENT_NO_0001>", "住院次数": 2, "出院日期": ""},
            {"住院号": "<INPATIENT_NO_0009>", "住院次数": 1, "出院日期": "2026-02-10"},
        ]
    )
    result = normalize_records(
        [_row(inpatient_times=None)],
        case_key_secret=SECRET,
        binding_index=index,
    )

    record = result.records[0]
    assert record.binding_status == BindingStatus.BOUND
    assert record.inpatient_times == 2
    assert record.case_key == derive_case_key("<INPATIENT_NO_0001>", 2, SECRET)
    assert "当前在院" in record.binding_note
    assert result.pending_binding == []


def test_discharged_patient_is_not_matched_as_current_admission():
    """已出院患者不是「当前在院」→ 匹配不到，挂起待人工处理。"""

    index = BindingIndex.from_base_case_rows(
        [{"住院号": "<INPATIENT_NO_0001>", "住院次数": 1, "出院日期": "2026-02-10"}]
    )
    result = normalize_records(
        [_row(inpatient_times=None)],
        case_key_secret=SECRET,
        binding_index=index,
    )

    assert result.records[0].binding_status == BindingStatus.PENDING_BINDING
    assert result.records[0].case_key == ""


def test_ambiguous_current_admissions_are_not_guessed():
    """同一住院号有多个在院住院次 → 不可唯一匹配，挂起不猜。"""

    index = BindingIndex.from_base_case_rows(
        [
            {"住院号": "<INPATIENT_NO_0001>", "住院次数": 1, "出院日期": ""},
            {"住院号": "<INPATIENT_NO_0001>", "住院次数": 2, "出院日期": ""},
        ]
    )
    assert index.is_ambiguous("<INPATIENT_NO_0001>") is True

    result = normalize_records(
        [_row(inpatient_times=None)],
        case_key_secret=SECRET,
        binding_index=index,
    )
    assert result.records[0].binding_status == BindingStatus.PENDING_BINDING
    codes = {issue.error_code for issue in result.issues}
    assert NormalizeErrorCode.AMBIGUOUS_INPATIENT_TIMES in codes


def test_missing_inpatient_no_is_pending_binding():
    """住院号取不到 → 挂起待人工处理，不与其他住院次合并。"""

    result = normalize_records(
        [_row(inpatient_no="")],
        case_key_secret=SECRET,
    )
    record = result.records[0]
    assert record.binding_status == BindingStatus.PENDING_BINDING
    assert record.case_key == ""
    codes = {issue.error_code for issue in result.issues}
    assert NormalizeErrorCode.MISSING_INPATIENT_NO in codes


# ---------------------------------------------------------------------------
# 2. 同住院号不同住院次数 → 两例
# ---------------------------------------------------------------------------


def test_same_inpatient_no_different_times_are_two_cases():
    """同住院号不同住院次判为两例，绝不合并。"""

    result = normalize_records(
        [
            _row(specimen_no="<SPECIMEN_NO_0001>", inpatient_times=1),
            _row(specimen_no="<SPECIMEN_NO_0002>", inpatient_times=2, row_number=3),
        ],
        case_key_secret=SECRET,
    )

    assert len(result.records) == 2, "同住院号不同住院次不得合并成一条"
    keys = {record.case_key for record in result.records}
    assert len(keys) == 2, "两例的 case_key 必须不同"
    assert result.records[0].case_key.endswith("#1")
    assert result.records[1].case_key.endswith("#2")
    assert all(record.binding_status == BindingStatus.BOUND for record in result.records)


def test_case_key_hmac_input_is_normalized():
    """HMAC 输入做规范化：空白与大小写差异不影响病例主键。"""

    assert canonical_inpatient_no("  <INPATIENT_NO_0001> ") == "<inpatient_no_0001>"
    a = derive_case_key("  <INPATIENT_NO_0001> ", 1, SECRET)
    b = derive_case_key("<inpatient_no_0001>", 1, SECRET)
    assert a == b, "去空白与忽略大小写后必须是同一个病例"

    result = normalize_records(
        [
            _row(inpatient_no="  <INPATIENT_NO_0001> "),
            _row(specimen_no="<SPECIMEN_NO_0002>", inpatient_no="<inpatient_no_0001>", row_number=3),
        ],
        case_key_secret=SECRET,
    )
    assert result.records[0].case_key == result.records[1].case_key
    assert "<INPATIENT_NO" not in result.records[0].case_key


# ---------------------------------------------------------------------------
# 3. 同一标本多行药敏按行展开
# ---------------------------------------------------------------------------


def test_multi_drug_rows_expand_into_susceptibility_entries_of_one_case():
    """一个标本 N 行药敏 → N 条药敏条目，case_key 不变。"""

    result = normalize_records(
        [
            _row(drug="头孢曲松", result="敏感"),
            _row(drug="美罗培南", result="耐药", row_number=3),
            _row(drug="阿米卡星", result="中介", row_number=4),
        ],
        case_key_secret=SECRET,
    )

    assert len(result.records) == 1, "同一标本同一病原体只产出一条病例事实"
    record = result.records[0]
    assert [(d["drug"], d["result"]) for d in record.susceptibility] == [
        ("头孢曲松", "敏感"),
        ("美罗培南", "耐药"),
        ("阿米卡星", "中介"),
    ]
    assert record.case_key == derive_case_key("<INPATIENT_NO_0001>", 1, SECRET)
    assert record.case_key.endswith("#1"), "展开前后 case_key 不变"


def test_true_duplicate_row_is_dropped_not_expanded():
    """完全同一行（标本 + 病原体 + 送检日期 + 药物）才算重复，去重不丢数据。"""

    result = normalize_records(
        [
            _row(drug="头孢曲松", result="敏感"),
            _row(drug="头孢曲松", result="敏感", row_number=3),
        ],
        case_key_secret=SECRET,
    )

    assert len(result.records) == 1
    assert len(result.records[0].susceptibility) == 1
    assert result.duplicate_rows == 1
    issue = next(
        i for i in result.issues if i.error_code == NormalizeErrorCode.DUPLICATE_ROW
    )
    assert issue.row == 3, "重复行必须定位到行号"


def test_specimen_without_drug_panel_has_empty_susceptibility():
    """只报病原体、没报药敏 → 药敏整段为空（不是塞一条空条目）。"""

    result = normalize_records([_row()], case_key_secret=SECRET)
    assert result.records[0].susceptibility == []


# ---------------------------------------------------------------------------
# 4. 病原体不做模糊合并
# ---------------------------------------------------------------------------


def test_pathogens_are_not_fuzzy_merged():
    """同名不同属各成一条记录，不归并。"""

    result = normalize_records(
        [
            _row(pathogen="流感病毒"),
            _row(pathogen="流感病毒A", specimen_no="<SPECIMEN_NO_0002>", row_number=3),
            _row(pathogen="流感病毒", specimen_no="<SPECIMEN_NO_0003>", row_number=4),
        ],
        case_key_secret=SECRET,
    )

    pathogens = [record.pathogen_name for record in result.records]
    assert pathogens == ["流感病毒", "流感病毒A", "流感病毒"]
    assert len(result.records) == 3, "不同取值不得被模糊合并成一条"
    # 同名不同标本 → 两条独立记录，但同属一个病例
    assert result.records[0].case_key == result.records[2].case_key


def test_pathogen_value_is_kept_verbatim():
    """病原体名称原样保留，不做同义词归一。"""

    result = normalize_records([_row(pathogen="  铜绿假单胞菌  ")], case_key_secret=SECRET)
    assert result.records[0].pathogen_name == "铜绿假单胞菌"


# ---------------------------------------------------------------------------
# 5. 脱敏字段不外泄
# ---------------------------------------------------------------------------


def test_pii_fields_never_enter_case_record():
    """上下文事实里的姓名 / 床号 / 身份证被剥掉，不进记录与产出件。"""

    context = RawCaseContext(
        diagnosis=[
            {"name": "肺部感染", "code": "J18.9", "dept": "0301", "姓名": "张三"},
            {"name": "肺部感染", "code": "J18.9", "dept": "0301", "床号": "12床"},
        ],
        source_views=(DIAGNOSIS_VIEW,),
    )
    result = normalize_records(
        [_row()],
        case_key_secret=SECRET,
        contexts={("<INPATIENT_NO_0001>", 1): context},
    )

    record = result.records[0]
    assert find_pii(record.as_row()) == []
    assert find_pii(record.diagnosis or []) == []
    assert record.diagnosis is not None
    assert record.diagnosis[0]["name"] == "肺部感染"
    assert result.redacted_fields == ["姓名", "床号"]


def test_case_record_and_derived_artifacts_carry_no_pii():
    """产出件（含 JSON 化后的记录）不得出现可识别字段。"""

    result = normalize_records([_row()], case_key_secret=SECRET)
    blob = json.dumps([record.as_row() for record in result.records], ensure_ascii=False)
    for token in ("姓名", "床号", "身份证", "门诊号"):
        assert token not in blob

    with pytest.raises(PiiLeakError):
        assert_no_pii({"住院号": "<INPATIENT_NO_0001>", "床号": "12床"})


def test_scrub_pii_keeps_business_values_untouched():
    """剥字段只剥键，不改业务值（静默改值比静默丢字段更危险）。"""

    cleaned, removed = scrub_pii(
        {"诊断名称": "肺部感染", "姓名": "张三", "体温": 38.2, "住院号": "<INPATIENT_NO_0001>"}
    )
    assert removed == ["姓名"]
    assert cleaned == {
        "诊断名称": "肺部感染",
        "体温": 38.2,
        "住院号": "<INPATIENT_NO_0001>",
    }


def test_bed_no_only_enters_report_body_by_policy():
    """床号只在写回上报 body 时按院内脱敏口径取值，其余产出件一律不含。"""

    assert bed_no_for_report("12床", policy="omit") is None
    assert bed_no_for_report("12床", policy="raw") == "12床"
    assert bed_no_for_report("12床", policy="masked") == "**床"
    assert bed_no_for_report(None, policy="raw") is None
    with pytest.raises(ValueError):
        bed_no_for_report("12床", policy="unknown-policy")

    # 上报 body 允许床号，但不许姓名 / 身份证
    assert_report_body_allowed({"住院号": "<INPATIENT_NO_0001>", "床号": "12床"})
    with pytest.raises(PiiLeakError):
        assert_report_body_allowed({"住院号": "<INPATIENT_NO_0001>", "姓名": "张三"})


# ---------------------------------------------------------------------------
# 6. 来源清单：「未取到」与「取到了但为空」是两回事
# ---------------------------------------------------------------------------


def test_missing_source_is_marked_in_source_views():
    """来源未取到 → 字段置 None，并在 source_views 记「（未取到）」。"""

    result = normalize_records([_row()], case_key_secret=SECRET)
    record = result.records[0]

    assert record.diagnosis is None, "未取到的来源，字段显式置 None"
    assert record.operation is None
    assert record.temperature is None
    assert record.antibiotic_order is None
    assert CULTURE_VIEW in record.source_views
    for view in CONTEXT_SOURCE_VIEWS:
        assert f"{view}（未取到）" in record.source_views


def test_source_obtained_but_empty_is_empty_list_not_none():
    """视图取到了但该病例没有行 → 空集合（[]），不是「未取到」。"""

    context = RawCaseContext(
        diagnosis=[],
        operation=[],
        antibiotic_order=[],
        temperature=[],
        source_views=CONTEXT_SOURCE_VIEWS,
    )
    result = normalize_records(
        [_row()],
        case_key_secret=SECRET,
        contexts={("<INPATIENT_NO_0001>", 1): context},
    )

    record = result.records[0]
    assert record.diagnosis == []
    assert record.operation == []
    assert all("（未取到）" not in view for view in record.source_views)
    assert all(view in record.source_views for view in CONTEXT_SOURCE_VIEWS)


def test_unretrieved_element_is_undetermined_not_missing():
    """来源未取到的要素 → 不可判定，不是「要素缺失」。"""

    result = normalize_records([_row()], case_key_secret=SECRET)
    record = result.records[0]

    verdict = check_diagnosis(record, source_views=[DIAGNOSIS_VIEW])
    assert verdict.verdict == VERDICT_UNDETERMINED
    assert "未取到" in verdict.detail
    assert verdict.expected_missing_elements == ()


def test_source_views_are_not_part_of_field_by_field_comparison():
    """来源清单各路载体不同，不参与逐字段对拍（单独核对）。"""

    row = _row()
    assert "source_views" not in row.__dict__
    result = normalize_records([row], case_key_secret=SECRET)
    assert "source_views" not in result.records[0].as_row()
    assert result.records[0].source_views  # 但记录上确实带着来源清单


def test_element_source_view_mapping_covers_five_elements():
    """五要素各有一个主来源视图。"""

    from infection_scan.ingest.normalize import ELEMENT_SOURCE_VIEW

    assert ELEMENT_SOURCE_VIEW["培养"] == CULTURE_VIEW
    assert ELEMENT_SOURCE_VIEW["诊断"] == DIAGNOSIS_VIEW
    assert ELEMENT_SOURCE_VIEW["手术"] == OPERATION_VIEW
    assert ELEMENT_SOURCE_VIEW["抗菌药物"] == ANTIBIOTIC_VIEW
    assert ELEMENT_SOURCE_VIEW["体温"] == TEMPERATURE_VIEW
