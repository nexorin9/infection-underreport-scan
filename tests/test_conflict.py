"""同要素多来源比对（``checkers/conflict.py``）的测试。

**这一层要守住什么**：同一个监测要素在院内常有处登记（诊断在 HIS 与病历
文书、体温在护理体温单与病历体温单、药敏在 LIS 与手工登记本）。两处不一致时
程序**不替院感科选边**，只把差异显式报出来——差集非空即 ``conflict``，
并把差集内容与各来源取值一并交出去。

四条边界同样要钉死：来源组合未声明 → 不可判定；语义不可比 → 不可判定；
时间窗不重叠 → **不算冲突**（按口径声明改判）；时间窗声明不全 → 不可判定。
"""

from __future__ import annotations

import datetime as dt

import pytest

from infection_scan.checkers.conflict import (
    CONFLICT_BASIS_REF,
    SOURCE_COMPARISON_POLICIES,
    WINDOW_MISSING_LABEL,
    SourceComparisonPolicy,
    SourceSample,
    compare_sources,
    find_policy,
    normalize_value,
    normalized_value_set,
    outcome_to_verdict,
    value_difference,
)
from infection_scan.checkers.verdict import (
    VERDICT_COMPLETE,
    VERDICT_CONFLICT,
    VERDICT_MISSING,
    VERDICT_UNDETERMINED,
)

_DIAGNOSIS_VIEWS = ("HIS_诊断视图", "病历文书_诊断记录")
_TEMPERATURE_VIEWS = ("护理_体温视图", "病历文书_体温单")

_W1 = (dt.datetime(2026, 4, 1, 0, 0), dt.datetime(2026, 4, 2, 23, 59))
_W2 = (dt.datetime(2026, 4, 5, 0, 0), dt.datetime(2026, 4, 6, 23, 59))


def _record():
    from infection_scan.normalize import CaseRecord

    return CaseRecord(
        case_key="04e0a31d4d408a55#1",
        inpatient_times=1,
        dept_code="0501",
        dept_name="消化内科",
        specimen_no="<SPECIMEN_NO_0001>",
        specimen_type="痰液",
        pathogen_name="肺炎链球菌",
    )


# ---------------------------------------------------------------------------
# 取值规范化与差集
# ---------------------------------------------------------------------------


def test_normalize_value_folds_fullwidth_case_and_whitespace() -> None:
    """写法差异不得被当成取值冲突。"""

    assert normalize_value(" 肺炎 ") == "肺炎"
    assert normalize_value("ＰＮＥＵＭＯＮＩＡ") == "pneumonia"
    assert normalize_value("pneumonia") == "pneumonia"
    assert normalize_value("A  B") == "a b"
    assert normalize_value(None) == ""


def test_normalized_value_set_drops_empty_values() -> None:
    """空值不进集合（空集与「没有这条记录」同义）。"""

    assert normalized_value_set(["肺炎", "", "  ", None]) == frozenset({"肺炎"})


def test_value_difference_is_union_minus_intersection() -> None:
    """差集 = 并集 − 交集：只要有一个取值不是所有来源都认，就算差集。"""

    per_source = {
        "A": frozenset({"肺炎"}),
        "B": frozenset({"肺炎", "胸腔积液"}),
    }
    assert value_difference(per_source) == ("胸腔积液",)
    assert value_difference({"A": frozenset({"肺炎"}), "B": frozenset({"肺炎"})}) == ()
    assert value_difference({"A": frozenset({"肺炎"}), "B": frozenset()}) == ("肺炎",)
    assert value_difference({}) == ()


# ---------------------------------------------------------------------------
# 比对：四值路径
# ---------------------------------------------------------------------------


def test_value_mismatch_yields_conflict_with_exact_difference() -> None:
    """值域不一致 → conflict，且差集内容正确。"""

    outcome = compare_sources(
        "诊断",
        [
            SourceSample(source="HIS_诊断视图", values=("肺炎",)),
            SourceSample(source="病历文书_诊断记录", values=("肺炎", "胸腔积液")),
        ],
    )
    assert outcome.verdict == VERDICT_CONFLICT
    assert outcome.difference == ("胸腔积液",)
    assert outcome.declared is True
    assert outcome.policy_id == "CMP-DIAGNOSIS-VS-EMR"
    assert dict(outcome.per_source) == {
        "HIS_诊断视图": ("肺炎",),
        "病历文书_诊断记录": ("肺炎", "胸腔积液"),
    }
    assert "胸腔积液" in outcome.reason


def test_value_mismatch_after_normalization_is_not_a_conflict() -> None:
    """仅写法不同（全角/空白/大小写）不算冲突。"""

    outcome = compare_sources(
        "诊断",
        [
            SourceSample(source="HIS_诊断视图", values=(" 肺炎 ",)),
            SourceSample(source="病历文书_诊断记录", values=("肺炎",)),
        ],
    )
    assert outcome.verdict == VERDICT_COMPLETE
    assert outcome.difference == ()


def test_value_agreement_yields_complete() -> None:
    """值域一致 → complete（跨来源无差异）。"""

    outcome = compare_sources(
        "诊断",
        [
            SourceSample(source="HIS_诊断视图", values=("肺炎",)),
            SourceSample(source="病历文书_诊断记录", values=("肺炎",)),
        ],
    )
    assert outcome.verdict == VERDICT_COMPLETE
    assert outcome.difference == ()
    assert "一致" in outcome.reason


def test_incomparable_sources_yield_undetermined() -> None:
    """来源语义不可比 → 不可判定（不猜）。"""

    outcome = compare_sources(
        "诊断",
        [
            SourceSample(source="HIS_诊断视图", values=("肺炎",)),
            SourceSample(
                source="病历文书_诊断记录",
                values=("肺炎",),
                comparable=False,
                note="只登记出院诊断，与入院诊断不同口径",
            ),
        ],
    )
    assert outcome.verdict == VERDICT_UNDETERMINED
    assert "不可比" in outcome.reason
    assert outcome.difference == ()


def test_undeclared_source_combination_yields_undetermined() -> None:
    """口径规则表未声明的来源组合 → 不可判定（不猜）。"""

    outcome = compare_sources(
        "诊断",
        [
            SourceSample(source="HIS_诊断视图", values=("肺炎",)),
            SourceSample(source="体检系统_结论", values=("肺炎",)),
        ],
    )
    assert outcome.verdict == VERDICT_UNDETERMINED
    assert outcome.declared is False
    assert "未声明" in outcome.reason


def test_non_overlapping_windows_do_not_count_as_conflict() -> None:
    """时间窗不重叠 → 不判冲突，按口径声明改判（体温：改判缺失）。"""

    outcome = compare_sources(
        "体温",
        [
            SourceSample(source="护理_体温视图", values=("38.2",), window=_W1),
            SourceSample(source="病历文书_体温单", values=("36.8",), window=_W2),
        ],
    )
    assert outcome.verdict != VERDICT_CONFLICT
    assert outcome.verdict == VERDICT_MISSING
    assert outcome.difference == ()
    assert "时间窗不重叠" in outcome.reason


def test_non_overlapping_windows_follow_declared_verdict_per_policy() -> None:
    """不同要素按各自口径声明改判：诊断改判齐备（入院/出院诊断本就分窗登记）。"""

    outcome = compare_sources(
        "诊断",
        [
            SourceSample(source="HIS_诊断视图", values=("肺炎",), window=_W1),
            SourceSample(source="病历文书_诊断记录", values=("肺炎性肺炎",), window=_W2),
        ],
    )
    assert outcome.verdict == VERDICT_COMPLETE
    assert outcome.difference == ()
    assert outcome.policy_id == "CMP-DIAGNOSIS-VS-EMR"


def test_partially_declared_windows_yield_undetermined() -> None:
    """时间窗声明不全 → 无法判断是否重叠 → 不可判定。"""

    outcome = compare_sources(
        "体温",
        [
            SourceSample(source="护理_体温视图", values=("38.2",), window=_W1),
            SourceSample(source="病历文书_体温单", values=("38.2",)),
        ],
    )
    assert outcome.verdict == VERDICT_UNDETERMINED
    assert "时间窗声明不全" in outcome.reason


def test_overlapping_windows_still_compare_values() -> None:
    """窗口有交集 → 照常做集合差。"""

    outcome = compare_sources(
        "体温",
        [
            SourceSample(source="护理_体温视图", values=("38.2",), window=_W1),
            SourceSample(
                source="病历文书_体温单",
                values=("36.8",),
                window=(dt.datetime(2026, 4, 2), dt.datetime(2026, 4, 3)),
            ),
        ],
    )
    assert outcome.verdict == VERDICT_CONFLICT
    assert set(outcome.difference) == {"36.8", "38.2"}


def test_single_source_has_no_cross_source_difference() -> None:
    """只有一个来源 → 跨来源无差异可比（**不代表**要素齐备）。"""

    outcome = compare_sources(
        "诊断",
        [SourceSample(source="HIS_诊断视图", values=("肺炎",))],
    )
    assert outcome.verdict == VERDICT_COMPLETE
    assert "只有一个来源" in outcome.reason


def test_no_samples_yield_undetermined() -> None:
    """没有样本 → 不可判定。"""

    outcome = compare_sources("诊断", [])
    assert outcome.verdict == VERDICT_UNDETERMINED
    assert "没有可比的来源样本" in outcome.reason


# ---------------------------------------------------------------------------
# 口径声明表
# ---------------------------------------------------------------------------


def test_policy_table_entries_are_self_consistent() -> None:
    """每条声明都要写全：可比来源 ≥2、改判落点合法、依据非空、标识唯一。"""

    seen: set[str] = set()
    for policy in SOURCE_COMPARISON_POLICIES:
        assert policy.policy_id not in seen, f"声明标识重复：{policy.policy_id}"
        seen.add(policy.policy_id)
        assert len(policy.comparable_sources) >= 2
        assert policy.window_mismatch_verdict in (VERDICT_MISSING, VERDICT_COMPLETE)
        assert policy.window_mismatch_note.strip()
        assert policy.basis_ref.strip()
        assert policy.reason.strip()


def test_find_policy_picks_the_closest_declared_combination() -> None:
    """查声明：命中返回该条，未命中返回 None（调用方据此拒判）。"""

    assert find_policy("诊断", _DIAGNOSIS_VIEWS).policy_id == "CMP-DIAGNOSIS-VS-EMR"
    assert find_policy("体温", _TEMPERATURE_VIEWS).policy_id == "CMP-TEMPERATURE-VS-CHART"
    assert find_policy("诊断", ("HIS_诊断视图", "体检系统_结论")) is None
    assert find_policy("不存在的要素", _DIAGNOSIS_VIEWS) is None


def test_undeclared_combination_yields_undetermined_even_with_custom_policies() -> None:
    """口径规则表是唯一依据：换一张表声明，覆盖不到就是不可判定。"""

    policy = SourceComparisonPolicy(
        policy_id="CMP-CUSTOM",
        element="诊断",
        comparable_sources=("体检系统_结论",),
        window_mismatch_verdict=VERDICT_COMPLETE,
        window_mismatch_note="仅本院试点的体检系统结论可比",
    )
    outcome = compare_sources(
        "诊断",
        [
            SourceSample(source="HIS_诊断视图", values=("肺炎",)),
            SourceSample(source="体检系统_结论", values=("肺炎",)),
        ],
        policies=(policy,),
    )
    assert outcome.verdict == VERDICT_UNDETERMINED
    assert outcome.declared is False


# ---------------------------------------------------------------------------
# 结果落成结论
# ---------------------------------------------------------------------------


def test_conflict_outcome_becomes_a_verdict_with_evidence() -> None:
    """冲突结果落成结论：带依据条款号、来源清单与差集明细。"""

    outcome = compare_sources(
        "诊断",
        [
            SourceSample(source="HIS_诊断视图", values=("肺炎",)),
            SourceSample(source="病历文书_诊断记录", values=("肺炎", "胸腔积液")),
        ],
    )
    verdict = outcome_to_verdict(_record(), outcome)
    assert verdict.verdict == VERDICT_CONFLICT
    assert verdict.basis_ref.startswith(CONFLICT_BASIS_REF)
    assert "@v2" in verdict.basis_ref
    assert verdict.source_views == _DIAGNOSIS_VIEWS
    assert "胸腔积液" in verdict.conflict_detail
    assert any(entry.startswith("HIS_诊断视图") for entry in verdict.conflict_detail)
    assert any(entry.startswith("病历文书_诊断记录") for entry in verdict.conflict_detail)
    assert verdict.rule_id == "CMP-DIAGNOSIS-VS-EMR"


def test_complete_outcome_stays_complete_without_conflict_detail() -> None:
    """取值一致的结果不得因带了来源取值而被降级成冲突。"""

    outcome = compare_sources(
        "诊断",
        [
            SourceSample(source="HIS_诊断视图", values=("肺炎",)),
            SourceSample(source="病历文书_诊断记录", values=("肺炎",)),
        ],
    )
    verdict = outcome_to_verdict(_record(), outcome)
    assert verdict.verdict == VERDICT_COMPLETE
    assert verdict.conflict_detail == ()
    assert verdict.expected_missing_elements == ()


def test_window_mismatch_outcome_becomes_missing_with_named_element() -> None:
    """时间窗不重叠改判缺失 → 结论必须列明缺的是什么。"""

    outcome = compare_sources(
        "体温",
        [
            SourceSample(source="护理_体温视图", values=("38.2",), window=_W1),
            SourceSample(source="病历文书_体温单", values=("36.8",), window=_W2),
        ],
    )
    verdict = outcome_to_verdict(_record(), outcome)
    assert verdict.verdict == VERDICT_MISSING
    assert verdict.expected_missing_elements == (WINDOW_MISSING_LABEL,)


def test_undetermined_outcome_becomes_refusal_verdict() -> None:
    """不可判定 → 拒判，不推进业务状态。"""

    outcome = compare_sources(
        "诊断",
        [
            SourceSample(source="HIS_诊断视图", values=("肺炎",)),
            SourceSample(source="体检系统_结论", values=("肺炎",)),
        ],
    )
    verdict = outcome_to_verdict(_record(), outcome)
    assert verdict.verdict == VERDICT_UNDETERMINED
    assert "未声明" in verdict.detail
