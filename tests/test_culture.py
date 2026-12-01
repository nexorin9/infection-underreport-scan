"""培养要素检查器（``checkers/culture.py``）的测试。

**这一层要守住什么**：附录 A.2.2 里与病原学有关的四项是**病原体培养标本名称、
送检日期、病原体名称、药物敏感试验结果**。院感科做漏报筛查时最怕两件事：

1. **回报单上没有药敏这一段，被当成「药敏阴性」往上报**——「没做药敏」与
   「做了没回报」在监测表上的填法完全不同（前者填「未做」，后者要补回报），
   分不清就不能替检验科填。判成「缺失」等于替检验科认领了「没做药敏」这个事实，
   所以本检查器判 ``undetermined``（拒判）。
2. **两处打架的记录被推给医师确认**——送检日期晚于回报时间、同一药物两个不同
   结果、药敏结果写出第四种词，这些都要显式报冲突并列出实际取值，不能默默取一个。

本文件把六条路径各钉住：

* **齐备**：四项齐备且药敏结果取值合法；
* **缺失**：标本名称 / 送检日期 / 病原体名称 缺任一 → 报缺失并列明缺哪几项；
* **药敏整段为空** → 判 ``undetermined``（**不是** ``missing``）；
* **药敏行不完整**（有药名无结果） → 判 ``undetermined`` 并列缺结果的药名；
* **药敏结果越界** → 判 ``conflict`` 并列实际取值 + 允许值域；
* **时间序矛盾**（送检日期晚于回报时间） → 判 ``conflict``。

另外钉住三条纪律：

1. 每条结论的 ``basis_ref`` 必须指向附录 A.2.2、``source_views`` 非空、
   ``duration_ms`` 存在（**半条结论不算结论**）；
2. 「药物敏感试验结果」的值域是附录 A.2.2 的**三值**（敏感 / 中介 / 耐药）——
   值域写错一个取值就会把合法记录判成冲突；
3. 端到端：**文件投递路**读出的培养记录，19 条药敏整段为空的必须判不可判定
   （不能只在单元测试里对，直接调用才判）。
"""

from __future__ import annotations

import datetime as dt
import sys

import pytest

from infection_scan.checkers.culture import (
    CULTURE_BASIS_REF,
    CULTURE_CORE_FIELDS,
    SUSCEPTIBILITY_MISSING_LABEL,
    SUSCEPTIBILITY_RESULT_VALUES,
    CultureChecker,
    check_culture,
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

VIEWS = ("LIS_培养视图",)
SECRET = "culture-test-secret"


def _record(**overrides):
    """一条最小病例记录（默认：病原学四项齐备、药敏取值合法、时间序正常）。"""

    from infection_scan.normalize import CaseRecord

    base = {
        "case_key": "04e0a31d4d408a55#1",
        "inpatient_times": 1,
        "dept_code": "0301",
        "dept_name": "呼吸内科",
        "specimen_no": "<SPECIMEN_NO_0001>",
        "specimen_type": "痰液",
        "pathogen_name": "铜绿假单胞菌",
        "susceptibility": [
            {"drug": "头孢曲松", "result": "敏感"},
            {"drug": "美罗培南", "result": "耐药"},
        ],
        "culture_send_date": dt.date(2026, 2, 1),
        "culture_report_time": dt.datetime(2026, 2, 3, 9, 0),
    }
    base.update(overrides)
    return CaseRecord(**base)


def _check(record, **kwargs):
    return check_culture(record, source_views=VIEWS, **kwargs)


# ---------------------------------------------------------------------------
# 路径一：齐备
# ---------------------------------------------------------------------------


def test_complete_when_four_pathogen_items_present() -> None:
    """标本名称 / 送检日期 / 病原体名称 / 药敏齐备且取值合法 → 齐备。"""

    verdict = _check(_record())
    assert verdict.verdict == VERDICT_COMPLETE
    assert verdict.element == "培养"
    assert verdict.expected_missing_elements == ()
    assert verdict.conflict_detail == ()
    assert "附录 A.2.2" in verdict.basis_ref


@pytest.mark.parametrize("result", SUSCEPTIBILITY_RESULT_VALUES)
def test_all_three_susceptibility_results_are_legal(result: str) -> None:
    """附录 A.2.2 的三个药敏取值逐个判齐备（值域写错一个就会在这里红）。"""

    verdict = _check(_record(susceptibility=[{"drug": "头孢曲松", "result": result}]))
    assert verdict.verdict == VERDICT_COMPLETE, verdict.detail


def test_susceptibility_result_domain_is_three_values() -> None:
    """药敏结果值域 = 附录 A.2.2 的三个取值（**不是四值**）。"""

    assert SUSCEPTIBILITY_RESULT_VALUES == ("敏感", "中介", "耐药")


def test_risk_factors_absent_does_not_block_completeness() -> None:
    """风险因素这一来源未取到（``None``）不阻断培养要素的齐备性。

    ``None`` = 该来源未取到，``[]`` = 取到了但为空——后者才分不清「无」与
    「未记录」。本路径只验前者不误伤齐备性。
    """

    verdict = _check(_record(risk_factors=None))
    assert verdict.verdict == VERDICT_COMPLETE


# ---------------------------------------------------------------------------
# 路径二：缺失（可执行动作是退回补录）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "label"),
    [
        ({"specimen_type": ""}, "病原体培养标本名称"),
        ({"culture_send_date": None}, "送检日期"),
        ({"pathogen_name": ""}, "病原体名称"),
    ],
)
def test_missing_when_core_item_absent(overrides: dict, label: str) -> None:
    """标本名称 / 送检日期 / 病原体名称 缺任一 → 报缺失并列明缺的是哪一项。"""

    verdict = _check(_record(**overrides))
    assert verdict.verdict == VERDICT_MISSING, verdict.detail
    assert verdict.expected_missing_elements == (label,)
    assert "附录 A.2.2" in verdict.basis_ref


def test_missing_lists_every_absent_core_item() -> None:
    """缺多项 → 一次列全，不让院感科来回退单。"""

    verdict = _check(_record(specimen_type="", pathogen_name=""))
    assert verdict.verdict == VERDICT_MISSING
    assert set(verdict.expected_missing_elements) == {
        "病原体培养标本名称",
        "病原体名称",
    }


def test_core_field_labels_match_the_standard_wording() -> None:
    """必需要素名与附录 A.2.2 的字段名逐字一致（界面证据卡按此显示）。"""

    assert CULTURE_CORE_FIELDS == (
        ("specimen_type", "病原体培养标本名称"),
        ("culture_send_date", "送检日期"),
        ("pathogen_name", "病原体名称"),
    )


# ---------------------------------------------------------------------------
# 路径三：药敏整段为空 → 不可判定（**不是**缺失）
# ---------------------------------------------------------------------------


def test_empty_susceptibility_is_undetermined_not_missing() -> None:
    """药敏整段为空 → 判不可判定，不判缺失。

    这是本要素最关键的一条：回报单上没有药敏这一段，既可能是**没做**药敏，
    也可能是**做了没回报**。判成缺失等于替检验科认领了「没做药敏」这个事实。
    """

    verdict = _check(_record(susceptibility=[]))
    assert verdict.verdict == VERDICT_UNDETERMINED, verdict.detail
    assert verdict.verdict != VERDICT_MISSING
    assert "未回报" in verdict.detail
    assert "阴性" in verdict.detail
    assert "附录 A.2.2" in verdict.basis_ref


def test_fully_blank_susceptibility_row_counts_as_no_row() -> None:
    """药名与结果都空的行是回报单的排版残留，按「没这行」处理。

    排版残留与「做了药敏但结果空」对监测表的意义不同：前者是压根没做，
    后者要退回检验科补回报。两者都落到不可判定，但不能把排版残留当成
    「有药名缺结果」去列药名。
    """

    verdict = _check(_record(susceptibility=[{"drug": "", "result": ""}]))
    assert verdict.verdict == VERDICT_UNDETERMINED
    assert "缺敏感结果" not in verdict.detail


# ---------------------------------------------------------------------------
# 路径四：药敏行不完整（有药名无结果）
# ---------------------------------------------------------------------------


def test_susceptibility_row_without_result_is_undetermined() -> None:
    """有药名没结果 → 判不可判定，并列明缺结果的是哪个药。"""

    verdict = _check(
        _record(
            susceptibility=[
                {"drug": "头孢曲松", "result": "敏感"},
                {"drug": "美罗培南", "result": ""},
            ]
        )
    )
    assert verdict.verdict == VERDICT_UNDETERMINED, verdict.detail
    assert "美罗培南" in verdict.detail
    assert verdict.expected_missing_elements == (SUSCEPTIBILITY_MISSING_LABEL,)


def test_susceptibility_row_without_drug_name_is_undetermined() -> None:
    """有结果没药名 → 同样不可判定（不知道是哪个药的结果，等于没法填）。"""

    verdict = _check(_record(susceptibility=[{"drug": "", "result": "敏感"}]))
    assert verdict.verdict == VERDICT_UNDETERMINED
    assert "缺药名" in verdict.detail


# ---------------------------------------------------------------------------
# 路径五：药敏结果越界 → 冲突
# ---------------------------------------------------------------------------


def test_susceptibility_result_out_of_domain_is_conflict() -> None:
    """药敏结果写出第四种词 → 判冲突，并列实际取值 + 允许值域。"""

    verdict = _check(_record(susceptibility=[{"drug": "头孢曲松", "result": "S"}]))
    assert verdict.verdict == VERDICT_CONFLICT, verdict.detail
    joined = "｜".join(verdict.conflict_detail)
    assert "头孢曲松" in joined
    assert "敏感 / 中介 / 耐药" in joined
    assert "附录 A.2.2" in verdict.basis_ref


def test_same_drug_two_different_results_is_conflict() -> None:
    """同一药物两个不同结果 → 判冲突（本产品不替院感科选边）。

    多来源登记（检验科回报单 ↔ 手工登记本）会出现这种情况，这时要说清
    「以哪张表为准」，不能默默取一个（依据附录 A.3.5 医院感染信息的来源）。
    """

    verdict = _check(
        _record(
            susceptibility=[
                {"drug": "头孢曲松", "result": "敏感"},
                {"drug": "头孢曲松", "result": "耐药"},
            ]
        )
    )
    assert verdict.verdict == VERDICT_CONFLICT, verdict.detail
    joined = "｜".join(verdict.conflict_detail)
    assert "头孢曲松: 敏感" in joined
    assert "头孢曲松: 耐药" in joined


def test_same_drug_same_result_is_not_conflict() -> None:
    """同一药物多次回报同一结果 → 不算冲突（不是取值不一致）。"""

    verdict = _check(
        _record(
            susceptibility=[
                {"drug": "头孢曲松", "result": "敏感"},
                {"drug": "头孢曲松", "result": "敏感"},
            ]
        )
    )
    assert verdict.verdict == VERDICT_COMPLETE, verdict.detail


# ---------------------------------------------------------------------------
# 路径六：时间序矛盾 → 冲突
# ---------------------------------------------------------------------------


def test_send_date_after_report_time_is_conflict() -> None:
    """送检日期晚于回报时间 → 判冲突（时间序矛盾，要核是哪一侧录错）。"""

    verdict = _check(
        _record(
            culture_send_date=dt.date(2026, 2, 5),
            culture_report_time=dt.datetime(2026, 2, 3, 9, 0),
        )
    )
    assert verdict.verdict == VERDICT_CONFLICT, verdict.detail
    joined = "｜".join(verdict.conflict_detail)
    assert "2026-02-05" in joined
    assert "2026-02-03" in joined


def test_send_date_same_day_as_report_time_is_not_conflict() -> None:
    """送检与回报同日 → 正常（回报当晚出结果很常见），不判冲突。"""

    verdict = _check(
        _record(
            culture_send_date=dt.date(2026, 2, 3),
            culture_report_time=dt.datetime(2026, 2, 3, 9, 0),
        )
    )
    assert verdict.verdict == VERDICT_COMPLETE, verdict.detail


# ---------------------------------------------------------------------------
# 优先级：冲突 > 缺失 > 不可判定 > 齐备
# ---------------------------------------------------------------------------


def test_conflict_wins_over_missing() -> None:
    """药敏越界 + 送检日期缺失 → 仍判冲突（先定以哪边为准，再补字段）。"""

    verdict = _check(
        _record(
            culture_send_date=None,
            susceptibility=[{"drug": "头孢曲松", "result": "S"}],
        )
    )
    assert verdict.verdict == VERDICT_CONFLICT, verdict.detail


def test_missing_wins_over_undetermined() -> None:
    """送检日期缺失 + 药敏整段为空 → 判缺失（退回补录送检日期是更前置的动作）。"""

    verdict = _check(_record(culture_send_date=None, susceptibility=[]))
    assert verdict.verdict == VERDICT_MISSING, verdict.detail
    assert verdict.expected_missing_elements == ("送检日期",)


# ---------------------------------------------------------------------------
# 风险因素空值语义（附录 A.2.2）
# ---------------------------------------------------------------------------


def test_empty_risk_factor_list_is_undetermined() -> None:
    """风险因素取到但为空数组 → 判不可判定（分不清「无」与「未记录」）。

    院内视图不区分「无风险因素」与「未记录风险因素」，两种情况都表现为空数组。
    按「无」采信就是替临床下了结论。
    """

    verdict = _check(_record(risk_factors=[]))
    assert verdict.verdict == VERDICT_UNDETERMINED, verdict.detail
    assert "风险因素" in verdict.detail


def test_non_empty_risk_factors_do_not_block_completeness() -> None:
    """风险因素取到且有值 → 不影响培养要素齐备性。"""

    verdict = _check(_record(risk_factors=["留置导尿"]))
    assert verdict.verdict == VERDICT_COMPLETE, verdict.detail


# ---------------------------------------------------------------------------
# 主键守卫（附录 A.1）
# ---------------------------------------------------------------------------


def test_unresolvable_primary_key_is_undetermined() -> None:
    """住院次数非法 → 拒判挂起，不猜、不与同住院号其他住院次合并。"""

    verdict = _check(_record(inpatient_times=0))
    assert verdict.verdict == VERDICT_UNDETERMINED
    assert "住院次数" in verdict.detail
    assert "附录 A.1" in verdict.basis_ref


# ---------------------------------------------------------------------------
# 结论契约（三字段齐备 / 无 PII）
# ---------------------------------------------------------------------------


def test_every_verdict_carries_the_three_mandatory_fields() -> None:
    """basis_ref / source_views / duration_ms 三字段齐全，半条结论不算结论。"""

    for overrides in (
        {},
        {"specimen_type": ""},
        {"susceptibility": []},
        {"susceptibility": [{"drug": "头孢曲松", "result": "S"}]},
        {"culture_send_date": dt.date(2026, 2, 5)},
    ):
        verdict = _check(_record(**overrides))
        assert verdict.verdict in VERDICT_VALUES
        assert verdict.basis_ref, verdict
        assert "@v" in verdict.basis_ref
        assert verdict.source_views == VIEWS
        assert verdict.duration_ms >= 0
        assert verdict.element == "培养"


def test_basis_ref_points_to_appendix_a22() -> None:
    """依据条款号逐条指向附录 A.2.2（依据可点回原文）。"""

    for overrides in ({}, {"susceptibility": []}, {"specimen_type": ""}):
        verdict = _check(_record(**overrides))
        assert "附录 A.2.2" in verdict.basis_ref, verdict.basis_ref


def test_verdict_carries_no_patient_identifiable_fields() -> None:
    """结论里不出现姓名 / 床号 / 身份证等可识别明细。"""

    verdict = _check(_record(susceptibility=[{"drug": "头孢曲松", "result": "S"}]))
    payload = verdict.as_row()
    for token in ("姓名", "床号", "身份证"):
        assert token not in str(payload)


# ---------------------------------------------------------------------------
# 注册表：培养检查器已注册且声明齐备
# ---------------------------------------------------------------------------


def test_culture_checker_is_registered_with_declared_inputs() -> None:
    """注册表里能取到培养检查器，入参声明落在统一结构字段内。"""

    from infection_scan.checkers.registry import REGISTRY

    checker = REGISTRY.get("培养")
    assert isinstance(checker, CultureChecker)
    assert checker.name == "culture-element"
    assert set(checker.inputs) == {
        "specimen_no",
        "specimen_type",
        "pathogen_name",
        "susceptibility",
        "culture_send_date",
        "culture_report_time",
    }
    assert checker.source_views == ("LIS_培养视图",)
    assert "附录 A.2.2" in checker.basis_ref
    assert checker.basis_ref == CULTURE_BASIS_REF


def test_registered_checker_and_direct_call_agree() -> None:
    """注册表路径与模块内的判定函数是同一条代码路径。"""

    from infection_scan.checkers.rules import judge

    record = _record(susceptibility=[])
    direct = check_culture(record, source_views=VIEWS)
    registered = judge(record, "培养")
    assert registered.verdict == direct.verdict
    assert registered.basis_ref == direct.basis_ref
    assert registered.element == "培养"


# ---------------------------------------------------------------------------
# 端到端：文件投递路（药敏整段为空必须在真实投递形态里也判不可判定）
# ---------------------------------------------------------------------------


def test_file_delivery_route_judges_empty_susceptibility_as_undetermined(tmp_path) -> None:
    """检验科投递的回报单里药敏整段为空的记录 → 判不可判定，不判缺失。

    这条用例守的是**三路口径一致**：「药敏未回报 ≠ 阴性」这条判定算子不能
    只在单元测试里成立，直接调用才判。
    """

    sys.path.insert(0, str(__import__("pathlib").Path(__file__).parent))
    from fixtures.conformance_sample import build_file_delivery
    from infection_scan.config import Config
    from infection_scan.ingest.file_adapter import FileAdapter

    inbox = build_file_delivery(tmp_path / "inbox")
    result = FileAdapter(Config(case_key_secret=SECRET), inbox_dir=inbox).read()
    assert result.issues == [], result.issues

    empty_sus = [record for record in result.records if not record.susceptibility]
    assert empty_sus, "投递样例里应当存在药敏整段为空的记录"

    for record in empty_sus:
        verdict = _check(record)
        assert verdict.verdict == VERDICT_UNDETERMINED, verdict.detail
        assert verdict.verdict != VERDICT_MISSING


def test_file_delivery_route_judges_complete_culture_records(tmp_path) -> None:
    """投递回报单里药敏齐备的记录 → 判齐备，依据指向附录 A.2.2。"""

    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).parent))
    from fixtures.conformance_sample import build_file_delivery
    from infection_scan.config import Config
    from infection_scan.ingest.file_adapter import FileAdapter

    inbox = build_file_delivery(tmp_path / "inbox")
    result = FileAdapter(Config(case_key_secret=SECRET), inbox_dir=inbox).read()

    with_sus = [record for record in result.records if record.susceptibility]
    assert with_sus, "投递样例里应当存在药敏齐备的记录"

    verdicts = [_check(record) for record in with_sus]
    assert all(v.verdict == VERDICT_COMPLETE for v in verdicts), [
        (v.detail, v.verdict) for v in verdicts if v.verdict != VERDICT_COMPLETE
    ]
    assert all("附录 A.2.2" in v.basis_ref for v in verdicts)
