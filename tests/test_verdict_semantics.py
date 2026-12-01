"""结论四值语义层（``checkers/verdict.py``）的测试。

**这一层要守住什么**：五个要素检查器各判各的要素，但结论只有四种，且
「什么算齐备 / 什么算缺失 / 什么算冲突 / 什么算判不出」必须是同一套口径。
本文件把两件事钉死：

1. **四值各自的判定算子**各有 ≥2 个用例，算子行为唯一、可复现。
2. **「判不出」永远落 ``undetermined``**，绝不静默落 ``complete``——
   证据不足时宁可拒判，不猜。这是院感科敢把结论直接交给医师复核的前提：
   宁可看到「不可判定」去补数据，也不能看到「齐备」其实是没查到。
"""

from __future__ import annotations

import pytest

from infection_scan.checkers.verdict import (
    DECIDABLE_VERDICTS,
    REFUSAL_VERDICT,
    RULE_VERSION,
    VERDICT_COMPLETE,
    VERDICT_CONFLICT,
    VERDICT_MISSING,
    VERDICT_PRIORITY,
    VERDICT_UNDETERMINED,
    VERDICT_VALUES,
    VERDICT_SEMANTICS,
    EvidenceTriple,
    Verdict,
    build_verdict,
    evidence_triples,
    judge_complete,
    judge_conflict,
    judge_missing,
    judge_undetermined,
    resolve_verdict,
    verdict_semantics,
)

# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------

_BASIS = "WS/T 312—2023 附录 A.2.2"
_VIEWS = ("LIS_培养视图",)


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
# 取值域与语义
# ---------------------------------------------------------------------------


def test_verdict_values_are_exhaustive_and_mutually_exclusive() -> None:
    """四值取值域穷尽且互斥——界面徽标与评测分组都从这一份取值域取。"""

    assert VERDICT_VALUES == ("complete", "missing", "conflict", "undetermined")
    assert len(set(VERDICT_VALUES)) == 4
    assert REFUSAL_VERDICT == VERDICT_UNDETERMINED
    assert set(DECIDABLE_VERDICTS) == {VERDICT_COMPLETE, VERDICT_MISSING, VERDICT_CONFLICT}
    assert VERDICT_UNDETERMINED not in DECIDABLE_VERDICTS


def test_verdict_semantics_are_machine_readable_for_all_four() -> None:
    """四值语义是机读真源：每值都要有定义、判定算子与人工动作。"""

    assert set(VERDICT_SEMANTICS) == set(VERDICT_VALUES)
    for value in VERDICT_VALUES:
        semantics = VERDICT_SEMANTICS[value]
        assert semantics["definition"].strip()
        assert semantics["operator"].strip()
        assert semantics["human_action"].strip()
        assert verdict_semantics(value) == semantics
    assert verdict_semantics("不存在的结论") == {}


def test_verdict_priority_is_conflict_missing_undetermined_complete() -> None:
    """判定算子优先级写死：冲突 > 缺失 > 不可判 > 齐备。"""

    assert VERDICT_PRIORITY == (
        VERDICT_CONFLICT,
        VERDICT_MISSING,
        VERDICT_UNDETERMINED,
        VERDICT_COMPLETE,
    )


# ---------------------------------------------------------------------------
# 判定算子：四值各 ≥2 例
# ---------------------------------------------------------------------------


def test_operator_complete_case_1_resolve() -> None:
    """complete 算子（例 1）：纯算子判定。"""

    assert resolve_verdict(complete=True) == VERDICT_COMPLETE


def test_operator_complete_case_2_constructor() -> None:
    """complete 算子（例 2）：统一构造器产出带三字段的结论。"""

    verdict = judge_complete(
        case_key="04e0a31d4d408a55#1",
        element="培养",
        basis_ref=_BASIS,
        source_views=_VIEWS,
        detail="培养要素齐备",
        rule_id="R2-CULTURE-CORE",
    )
    assert verdict.verdict == VERDICT_COMPLETE
    assert verdict.basis_ref == _BASIS
    assert verdict.source_views == _VIEWS
    assert verdict.duration_ms >= 0.0
    assert verdict.rule_id == "R2-CULTURE-CORE"


def test_operator_missing_case_1_resolve() -> None:
    """missing 算子（例 1）：纯算子判定。"""

    assert resolve_verdict(missing=True) == VERDICT_MISSING


def test_operator_missing_case_2_constructor() -> None:
    """missing 算子（例 2）：必须列明缺哪个字段。"""

    verdict = judge_missing(
        case_key="04e0a31d4d408a55#1",
        element="培养",
        basis_ref=_BASIS,
        source_views=_VIEWS,
        missing=["送检日期"],
        detail="缺少必需要素：送检日期",
    )
    assert verdict.verdict == VERDICT_MISSING
    assert verdict.expected_missing_elements == ("送检日期",)


def test_operator_conflict_case_1_resolve() -> None:
    """conflict 算子（例 1）：纯算子判定。"""

    assert resolve_verdict(conflict=True) == VERDICT_CONFLICT


def test_operator_conflict_case_2_constructor() -> None:
    """conflict 算子（例 2）：必须列出差集内容。"""

    verdict = judge_conflict(
        case_key="04e0a31d4d408a55#1",
        element="诊断",
        basis_ref="WS/T 312—2023 附录 A.3.5",
        source_views=("HIS_诊断视图", "病历文书_诊断记录"),
        conflict=["胸腔积液", "HIS_诊断视图: 肺炎", "病历文书_诊断记录: 肺炎、胸腔积液"],
        detail="同要素多来源取值不一致",
    )
    assert verdict.verdict == VERDICT_CONFLICT
    assert "胸腔积液" in verdict.conflict_detail


def test_operator_undetermined_case_1_resolve() -> None:
    """undetermined 算子（例 1）：证据不足 → 拒判。"""

    assert resolve_verdict(insufficient="视图未取到") == VERDICT_UNDETERMINED


def test_operator_undetermined_case_2_constructor() -> None:
    """undetermined 算子（例 2）：必须写清为什么判不出。"""

    verdict = judge_undetermined(
        case_key="04e0a31d4d408a55#1",
        element="手术",
        basis_ref="WS/T 312—2023 附录 A.2.1",
        source_views=("HIS_手术视图",),
        detail="要素分散跨科室，该要素不可判",
    )
    assert verdict.verdict == VERDICT_UNDETERMINED
    assert "跨科室" in verdict.detail


# ---------------------------------------------------------------------------
# 「判不出」永远落 undetermined
# ---------------------------------------------------------------------------


def test_resolve_without_any_condition_is_undetermined_not_complete() -> None:
    """一个条件都不给 → 不可判定，**不是**齐备。"""

    assert resolve_verdict() == VERDICT_UNDETERMINED


def test_insufficient_evidence_beats_complete() -> None:
    """证据不足优先于齐备：有缺口就不许报齐备。"""

    assert resolve_verdict(complete=True, insufficient="来源未取到") == VERDICT_UNDETERMINED


def test_conflict_beats_missing_and_missing_beats_complete() -> None:
    """冲突优先于缺失，缺失优先于齐备。"""

    assert (
        resolve_verdict(conflict=True, missing=True, complete=True) == VERDICT_CONFLICT
    )
    assert resolve_verdict(missing=True, complete=True) == VERDICT_MISSING


def test_build_verdict_downgrades_to_undetermined_when_basis_missing() -> None:
    """没有依据条款号的结论没法复核 → 降级为不可判定。"""

    verdict = build_verdict(
        case_key="04e0a31d4d408a55#1",
        element="培养",
        verdict=VERDICT_COMPLETE,
        basis_ref="",
        source_views=_VIEWS,
    )
    assert verdict.verdict == VERDICT_UNDETERMINED
    assert "依据条款号" in verdict.detail


def test_build_verdict_downgrades_to_undetermined_when_source_views_missing() -> None:
    """说不清读了哪几张表的结论没法复核 → 降级为不可判定。"""

    verdict = build_verdict(
        case_key="04e0a31d4d408a55#1",
        element="培养",
        verdict=VERDICT_COMPLETE,
        basis_ref=_BASIS,
        source_views=(),
    )
    assert verdict.verdict == VERDICT_UNDETERMINED
    assert "来源视图" in verdict.detail


def test_build_verdict_downgrades_complete_with_missing_fields_to_missing() -> None:
    """判齐备却带缺失字段 → 降级为缺失（不静默吞掉缺口）。"""

    verdict = build_verdict(
        case_key="04e0a31d4d408a55#1",
        element="培养",
        verdict=VERDICT_COMPLETE,
        basis_ref=_BASIS,
        source_views=_VIEWS,
        missing=["送检日期"],
    )
    assert verdict.verdict == VERDICT_MISSING
    assert verdict.expected_missing_elements == ("送检日期",)


def test_build_verdict_downgrades_complete_with_conflict_detail_to_conflict() -> None:
    """判齐备却带冲突明细 → 降级为冲突。"""

    verdict = build_verdict(
        case_key="04e0a31d4d408a55#1",
        element="诊断",
        verdict=VERDICT_COMPLETE,
        basis_ref=_BASIS,
        source_views=_VIEWS,
        conflict=["胸腔积液"],
    )
    assert verdict.verdict == VERDICT_CONFLICT
    assert verdict.conflict_detail == ("胸腔积液",)


def test_build_verdict_downgrades_missing_without_field_list_to_undetermined() -> None:
    """判缺失却没列缺失字段 = 半条结论 → 降级为不可判定。"""

    verdict = build_verdict(
        case_key="04e0a31d4d408a55#1",
        element="培养",
        verdict=VERDICT_MISSING,
        basis_ref=_BASIS,
        source_views=_VIEWS,
    )
    assert verdict.verdict == VERDICT_UNDETERMINED
    assert "缺失字段" in verdict.detail


def test_build_verdict_rejects_unknown_verdict_value() -> None:
    """取值域外的结论是编码错误，直接报错（不是业务结论）。"""

    with pytest.raises(ValueError, match="结论取值非法"):
        build_verdict(
            case_key="04e0a31d4d408a55#1",
            element="培养",
            verdict="probably_fine",
            basis_ref=_BASIS,
            source_views=_VIEWS,
        )


def test_element_checkers_report_undetermined_when_source_not_retrieved() -> None:
    """端到端守住「判不出 → undetermined」：来源未取到的要素不得报齐备。"""

    import dataclasses

    from infection_scan.checkers.rules import check_diagnosis, check_temperature

    record = dataclasses.replace(_record(), diagnosis=None, temperature=None)
    diagnosis = check_diagnosis(record, source_views=("HIS_诊断视图",))
    temperature = check_temperature(record, source_views=("护理_体温视图",))

    assert diagnosis.verdict == VERDICT_UNDETERMINED
    assert temperature.verdict == VERDICT_UNDETERMINED
    assert "未取到" in diagnosis.detail
    assert "未取到" in temperature.detail


# ---------------------------------------------------------------------------
# 结论结构与证据三元组
# ---------------------------------------------------------------------------


def test_verdict_row_carries_the_three_mandatory_fields() -> None:
    """每条结论必带 basis_ref / source_views / duration_ms 三字段。"""

    verdict = judge_complete(
        case_key="04e0a31d4d408a55#1",
        element="培养",
        basis_ref=_BASIS,
        source_views=_VIEWS,
        duration_ms=1.25,
        rule_id="R2-CULTURE-CORE",
    )
    row = verdict.as_row()
    assert row["basis_ref"] == _BASIS
    assert row["source_views"] == "LIS_培养视图"
    assert row["duration_ms"] == "1.250"
    assert row["rule_version"] == RULE_VERSION
    assert row["verdict"] == VERDICT_COMPLETE


def test_evidence_triples_carry_missing_and_conflict_evidence() -> None:
    """「缺哪个要素 / 缺在哪张表 / 依据哪一条款」三元组逐条可核对。"""

    verdict = judge_missing(
        case_key="04e0a31d4d408a55#1",
        element="培养",
        basis_ref=_BASIS,
        source_views=("LIS_培养视图",),
        missing=["送检日期"],
    )
    triples = evidence_triples(verdict)
    assert len(triples) == 1
    triple = triples[0]
    assert isinstance(triple, EvidenceTriple)
    assert triple.element == "培养"
    assert triple.field == "送检日期"
    assert triple.source_view == "LIS_培养视图"
    assert triple.basis_ref == _BASIS
    assert triple.kind == "missing"
    assert triple.as_row()["field"] == "送检日期"


def test_evidence_triples_of_complete_verdict_is_empty() -> None:
    """齐备且无冲突的结论没有可指认的缺口 → 不产出三元组。"""

    verdict = judge_complete(
        case_key="04e0a31d4d408a55#1",
        element="培养",
        basis_ref=_BASIS,
        source_views=_VIEWS,
    )
    assert evidence_triples(verdict) == ()


def test_evidence_triples_include_conflict_entries() -> None:
    """冲突明细逐条落成三元组，供界面证据卡与退回补录使用。"""

    verdict = judge_conflict(
        case_key="04e0a31d4d408a55#1",
        element="诊断",
        basis_ref="WS/T 312—2023 附录 A.3.5",
        source_views=("HIS_诊断视图", "病历文书_诊断记录"),
        conflict=["胸腔积液", "HIS_诊断视图: 肺炎"],
    )
    triples = evidence_triples(verdict)
    assert [t.kind for t in triples] == ["conflict", "conflict"]
    assert [t.field for t in triples] == ["胸腔积液", "HIS_诊断视图: 肺炎"]
    assert triples[0].source_view == "HIS_诊断视图;病历文书_诊断记录"
