"""候选级结论汇总的判定断言（五要素结论 → 一条可核对的候选结论）。

**这一层钉的是什么**：五个要素检查器各判各的要素，但院感科看的是**一行一例
候选、一个结论值**。归并一旦写错，后果不是「界面难看」，而是**结论互相打架**
—— 比如把「体温缺 38.5℃ 采样时点」（不可判定 + 缺口）当成要素缺失，
候选就会被推进「退回补录」队列，而那条缺的是采样时点、不是体温单。

因此本文件钉住四件事：

1. **四值优先级**：冲突 > 缺失 > 不可判定 > 齐备（口径规则表声明，版本化）；
2. **三字段齐备**：每条要素结论与候选结论都必须带齐
   ``basis_ref`` / ``source_views`` / ``duration_ms``，缺任一即降级为不可判定；
3. **耗时口径**：判定耗时与取数耗时分列，取数慢不算判得慢；
4. **来源清单顺序稳定**：无论要素结论传进来什么顺序，候选结论的来源清单一样。

来源依据：WS/T 312—2023 附录 A.2（监测内容·最小数据量要求）——
候选级结论回答的就是「这条病例的监测最小数据量齐不齐」。
"""

from __future__ import annotations

import datetime as dt

import pytest

from infection_scan.checkers.rule_spec import (
    ELEMENT_CANDIDATE,
    RULE_R12_SUMMARY_PRIORITY,
    SUMMARY_PRIORITY,
    SUMMARY_PRIORITY_VERSION,
    basis_of,
)
from infection_scan.checkers.summary import (
    DEFAULT_SUMMARY_POLICY,
    SummaryPolicy,
    aggregate_value,
    merge_source_views,
    normalize_verdict,
    summarize,
    summarize_record,
    verify_fields,
)
from infection_scan.checkers.verdict import (
    RULE_VERSION,
    VERDICT_COMPLETE,
    VERDICT_CONFLICT,
    VERDICT_MISSING,
    VERDICT_UNDETERMINED,
    Verdict,
    build_verdict,
)

CASE_KEY = "04e0a31d4d408a55#1"

#: 候选级结论的依据条款号格式（附录 A.2 = 监测内容·最小数据量要求）
CANDIDATE_BASIS = "WS/T 312—2023 附录 A.2@v2"


def _record(**overrides):
    """一条最小病例记录（各用例按需覆盖字段）。"""

    from infection_scan.normalize import CaseRecord

    base = {
        "case_key": CASE_KEY,
        "inpatient_times": 1,
        "dept_code": "0301",
        "dept_name": "呼吸内科",
        "specimen_no": "<SPECIMEN_NO_0001>",
        "specimen_type": "痰液",
        "pathogen_name": "铜绿假单胞菌",
        "susceptibility": [{"drug": "头孢曲松", "result": "敏感"}],
        "culture_send_date": dt.date(2026, 2, 1),
        "culture_report_time": dt.datetime(2026, 2, 3, 9, 0),
        "diagnosis": [{"name": "肺部感染", "code": "J15.9", "time": "2026-01-31"}],
    }
    base.update(overrides)
    return CaseRecord(**base)


def _element(
    element: str,
    verdict: str,
    *,
    basis: str = "WS/T 312—2023 附录 A.2.2@v2",
    views: tuple[str, ...] = ("LIS_培养视图",),
    missing: tuple[str, ...] = (),
    conflict: tuple[str, ...] = (),
    duration: float = 1.0,
    detail: str = "",
) -> Verdict:
    """造一条要素结论（走 ``build_verdict``，即正常产出路径）。"""

    return build_verdict(
        case_key=CASE_KEY,
        element=element,
        verdict=verdict,
        basis_ref=basis,
        source_views=views,
        duration_ms=duration,
        detail=detail,
        missing=missing,
        conflict=conflict,
    )


def _five(**by_element) -> list[Verdict]:
    """默认五要素齐备的结论集；``by_element`` 可逐要素覆盖。"""

    defaults = {
        "诊断": _element(
            "诊断",
            VERDICT_COMPLETE,
            basis="WS/T 312—2023 附录 A.2.1@v2",
            views=("HIS_诊断视图",),
        ),
        "培养": _element("培养", VERDICT_COMPLETE, views=("LIS_培养视图",)),
        "手术": _element(
            "手术",
            VERDICT_COMPLETE,
            basis="WS/T 312—2023 附录 A.2.1@v2",
            views=("HIS_手术视图",),
        ),
        "抗菌药物": _element(
            "抗菌药物",
            VERDICT_COMPLETE,
            basis="WS/T 312—2023 §6.3.5@v2",
            views=("HIS_抗菌药物医嘱视图",),
        ),
        "体温": _element(
            "体温",
            VERDICT_COMPLETE,
            basis="WS/T 312—2023 附录 A.2.2@v2",
            views=("护理_体温视图",),
        ),
    }
    defaults.update(by_element)
    return list(defaults.values())


# ---------------------------------------------------------------------------
# 一、四值优先级
# ---------------------------------------------------------------------------


class Test归并优先级:
    """四值归并：冲突 > 缺失 > 不可判定 > 齐备。"""

    def test_全部齐备归并为齐备(self) -> None:
        summary = summarize(_record(), _five())
        assert summary.verdict.verdict == VERDICT_COMPLETE
        assert summary.verdict.element == ELEMENT_CANDIDATE
        assert summary.missing_elements == ()
        assert summary.conflict_items == ()

    def test_任一冲突归并为冲突(self) -> None:
        verdicts = _five(
            培养=_element(
                "培养",
                VERDICT_CONFLICT,
                views=("LIS_培养视图",),
                conflict=("药敏 头孢曲松: 敏感", "药敏 头孢曲松: 耐药"),
            )
        )
        summary = summarize(_record(), verdicts)
        assert summary.verdict.verdict == VERDICT_CONFLICT
        assert summary.conflict_items
        assert any("培养" in item for item in summary.conflict_items)
        assert any("耐药" in item for item in summary.conflict_items)

    def test_无冲突有缺失归并为缺失(self) -> None:
        verdicts = _five(
            培养=_element(
                "培养",
                VERDICT_MISSING,
                views=("LIS_培养视图",),
                missing=("送检日期",),
            )
        )
        summary = summarize(_record(), verdicts)
        assert summary.verdict.verdict == VERDICT_MISSING
        assert summary.missing_elements == ("培养",)
        assert summary.element_gaps() == (("培养", ("送检日期",)),)

    def test_含不可判定且无冲突无缺失归并为不可判定(self) -> None:
        verdicts = _five(
            体温=_element(
                "体温",
                VERDICT_UNDETERMINED,
                basis="WS/T 312—2023 附录 A.2.2@v2",
                views=("护理_体温视图",),
                missing=("38.5℃ 采样时点",),
            )
        )
        summary = summarize(_record(), verdicts)
        assert summary.verdict.verdict == VERDICT_UNDETERMINED
        # 采样时点缺口是「可补的缺口」，仍要报给临床科室，但不升级为要素缺失
        assert summary.missing_elements == ("体温",)
        assert summary.verdict.verdict != VERDICT_MISSING

    def test_冲突优先于缺失(self) -> None:
        verdicts = _five(
            培养=_element(
                "培养",
                VERDICT_CONFLICT,
                views=("LIS_培养视图",),
                conflict=("送检日期 2026-02-01 晚于回报时间 2026-02-03",),
            ),
            手术=_element(
                "手术",
                VERDICT_MISSING,
                basis="WS/T 312—2023 附录 A.2.1@v2",
                views=("HIS_手术视图",),
                missing=("切口类型",),
            ),
        )
        summary = summarize(_record(), verdicts)
        assert summary.verdict.verdict == VERDICT_CONFLICT
        assert summary.missing_elements == ("手术",)

    def test_缺失优先于不可判定(self) -> None:
        verdicts = _five(
            培养=_element(
                "培养",
                VERDICT_MISSING,
                views=("LIS_培养视图",),
                missing=("送检日期",),
            ),
            体温=_element(
                "体温",
                VERDICT_UNDETERMINED,
                basis="WS/T 312—2023 附录 A.2.2@v2",
                views=("护理_体温视图",),
            ),
        )
        summary = summarize(_record(), verdicts)
        assert summary.verdict.verdict == VERDICT_MISSING

    def test_一条要素结论都没有判不可判定(self) -> None:
        """没有证据就没有结论：拒判，不猜。"""

        summary = summarize(_record(), [])
        assert summary.verdict.verdict == VERDICT_UNDETERMINED
        assert summary.verdict.verdict != VERDICT_COMPLETE

    def test_归并优先级来自口径规则表且版本化(self) -> None:
        assert DEFAULT_SUMMARY_POLICY.priority == tuple(SUMMARY_PRIORITY)
        assert DEFAULT_SUMMARY_POLICY.priority == (
            VERDICT_CONFLICT,
            VERDICT_MISSING,
            VERDICT_UNDETERMINED,
            VERDICT_COMPLETE,
        )
        assert DEFAULT_SUMMARY_POLICY.version == SUMMARY_PRIORITY_VERSION
        assert DEFAULT_SUMMARY_POLICY.version == RULE_VERSION
        assert DEFAULT_SUMMARY_POLICY.rule_id == RULE_R12_SUMMARY_PRIORITY.rule_id
        # 依据条款号 = 附录 A.2（监测内容·最小数据量要求）+ 口径版本
        assert DEFAULT_SUMMARY_POLICY.basis_ref == basis_of(RULE_R12_SUMMARY_PRIORITY)
        assert DEFAULT_SUMMARY_POLICY.basis_ref == CANDIDATE_BASIS

    def test_换一套优先级口径归并结果随之改变(self) -> None:
        """归并顺序是口径（不是硬编码在判定逻辑里的），改一处即可。"""

        verdicts = _five(
            培养=_element(
                "培养",
                VERDICT_MISSING,
                views=("LIS_培养视图",),
                missing=("送检日期",),
            ),
            体温=_element(
                "体温",
                VERDICT_UNDETERMINED,
                basis="WS/T 312—2023 附录 A.2.2@v2",
                views=("护理_体温视图",),
            ),
        )
        swapped = SummaryPolicy(
            priority=(VERDICT_UNDETERMINED, VERDICT_MISSING, VERDICT_CONFLICT, VERDICT_COMPLETE),
            version=DEFAULT_SUMMARY_POLICY.version,
            confirmed=DEFAULT_SUMMARY_POLICY.confirmed,
            basis_ref=DEFAULT_SUMMARY_POLICY.basis_ref,
            rule_id=DEFAULT_SUMMARY_POLICY.rule_id,
        )
        summary = summarize(_record(), verdicts, policy=swapped)
        assert summary.verdict.verdict == VERDICT_UNDETERMINED

    def test_非法优先级取值抛错(self) -> None:
        broken = SummaryPolicy(
            priority=("齐备",),
            version=DEFAULT_SUMMARY_POLICY.version,
            confirmed=True,
            basis_ref=DEFAULT_SUMMARY_POLICY.basis_ref,
            rule_id=DEFAULT_SUMMARY_POLICY.rule_id,
        )
        with pytest.raises(ValueError):
            aggregate_value(_five(), broken)


# ---------------------------------------------------------------------------
# 二、三字段齐备（不允许半条结论）
# ---------------------------------------------------------------------------


class Test三字段兜底:
    """缺三字段任一 → 该结论判不可判定，不允许半条结论。"""

    @staticmethod
    def _raw(**overrides) -> Verdict:
        """直接构造结论（**绕过** ``build_verdict``，模拟别处拼出来的半条结论）。"""

        base = {
            "case_key": CASE_KEY,
            "element": "培养",
            "verdict": VERDICT_COMPLETE,
            "basis_ref": "WS/T 312—2023 附录 A.2.2@v2",
            "source_views": ("LIS_培养视图",),
            "duration_ms": 1.5,
        }
        base.update(overrides)
        return Verdict(**base)

    def test_三字段齐备的结论不被改写(self) -> None:
        verdict = self._raw()
        problems = verify_fields(verdict)
        assert problems == ()
        fixed, reason = normalize_verdict(verdict)
        assert reason == ""
        assert fixed is verdict

    def test_缺依据条款号降级为不可判定(self) -> None:
        fixed, reason = normalize_verdict(self._raw(basis_ref=""))
        assert fixed.verdict == VERDICT_UNDETERMINED
        assert "basis_ref" in reason
        assert "降级为不可判定" in fixed.detail

    def test_缺来源清单降级为不可判定(self) -> None:
        fixed, reason = normalize_verdict(self._raw(source_views=()))
        assert fixed.verdict == VERDICT_UNDETERMINED
        assert "source_views" in reason

    def test_缺本步耗时降级为不可判定(self) -> None:
        fixed, reason = normalize_verdict(self._raw(duration_ms=None))  # type: ignore[arg-type]
        assert fixed.verdict == VERDICT_UNDETERMINED
        assert "duration_ms" in reason

    def test_半条结论进归并时按不可判定参与(self) -> None:
        """半条结论**不许**把候选带成齐备。"""

        verdicts = _five()
        verdicts[1] = self._raw(basis_ref="")
        summary = summarize(_record(), verdicts)
        assert summary.verdict.verdict == VERDICT_UNDETERMINED
        assert summary.degraded_elements == ("培养",)
        assert "三字段不齐" in summary.verdict.detail

    def test_候选结论自身三字段不齐时判不可判定(self) -> None:
        """所有要素都没有来源清单 → 候选来源清单为空 → 候选判不可判定。"""

        verdicts = [
            self._raw(source_views=(), element=element)
            for element in ("诊断", "培养", "手术", "抗菌药物", "体温")
        ]
        summary = summarize(_record(), verdicts)
        assert summary.verdict.verdict == VERDICT_UNDETERMINED
        assert summary.verdict.source_views == ()

    def test_判缺失却没列缺失字段的结论进归并时降级(self) -> None:
        """半条缺失结论（没说缺哪条）不许把候选带成「可退回补录」的缺失。"""

        verdicts = _five()
        verdicts[1] = self._raw(verdict=VERDICT_MISSING)
        summary = summarize(_record(), verdicts)
        assert summary.verdict.verdict == VERDICT_UNDETERMINED

    def test_候选结论三字段齐全(self) -> None:
        summary = summarize(_record(), _five())
        assert summary.verdict.basis_ref == CANDIDATE_BASIS
        assert summary.verdict.source_views
        assert summary.verdict.duration_ms >= 0


# ---------------------------------------------------------------------------
# 三、耗时口径与来源清单
# ---------------------------------------------------------------------------


class Test耗时与来源清单:
    """判定耗时不含取数；来源清单顺序稳定。"""

    def test_判定耗时不含取数耗时(self) -> None:
        summary = summarize(_record(), _five(), source_duration_ms=250.0)
        assert summary.source_duration_ms == 250.0
        assert summary.verdict.duration_ms < 250.0
        assert summary.total_duration_ms == pytest.approx(
            summary.verdict.duration_ms + 250.0
        )
        assert summary.judgment_duration_ms == summary.verdict.duration_ms

    def test_取数耗时分列在候选行里(self) -> None:
        summary = summarize(_record(), _five(), source_duration_ms=12.5)
        row = summary.as_row()
        assert row["source_duration_ms"] == "12.500"
        assert row["element"] == ELEMENT_CANDIDATE

    def test_来源清单按固定要素序且去重(self) -> None:
        verdicts = _five()
        summary = summarize(_record(), verdicts)
        assert summary.verdict.source_views == (
            "HIS_诊断视图",
            "LIS_培养视图",
            "HIS_手术视图",
            "HIS_抗菌药物医嘱视图",
            "护理_体温视图",
        )

    def test_来源清单顺序与传入顺序无关(self) -> None:
        verdicts = _five()
        forward = summarize(_record(), verdicts)
        backward = summarize(_record(), list(reversed(verdicts)))
        assert forward.verdict.source_views == backward.verdict.source_views

    def test_合并来源清单去重且保留首次位置(self) -> None:
        merged = merge_source_views(
            [
                _element("培养", VERDICT_COMPLETE, views=("LIS_培养视图", "检验科回报单")),
                _element("诊断", VERDICT_COMPLETE, views=("HIS_诊断视图", "LIS_培养视图")),
            ]
        )
        assert merged == ("HIS_诊断视图", "LIS_培养视图", "检验科回报单")


# ---------------------------------------------------------------------------
# 四、脱敏纪律与端到端
# ---------------------------------------------------------------------------


class Test脱敏与端到端:
    """候选结论不得带出可识别明细；端到端跑一次真实判定。"""

    def test_候选结论不含姓名床号身份证(self) -> None:
        verdicts = _five(
            培养=_element(
                "培养",
                VERDICT_CONFLICT,
                views=("LIS_培养视图",),
                conflict=("药敏 头孢曲松: 敏感",),
            )
        )
        summary = summarize(_record(), verdicts)
        blob = " ".join(
            [
                summary.verdict.detail,
                summary.verdict.basis_ref,
                "；".join(summary.verdict.expected_missing_elements),
                "；".join(summary.verdict.conflict_detail),
                "；".join(summary.missing_elements),
                "；".join(summary.conflict_items),
            ]
        )
        for forbidden in ("姓名", "床号", "身份证", "住院号"):
            assert forbidden not in blob

    def test_端到端跑五要素得出候选结论(self) -> None:
        summary = summarize_record(_record())
        assert len(summary.element_verdicts) == 5
        assert summary.verdict.element == ELEMENT_CANDIDATE
        assert summary.verdict.basis_ref == CANDIDATE_BASIS
        assert summary.verdict.source_views
        assert summary.verdict.duration_ms >= 0
        assert summary.verdict.verdict in {
            VERDICT_COMPLETE,
            VERDICT_MISSING,
            VERDICT_CONFLICT,
            VERDICT_UNDETERMINED,
        }

    def test_端到端与手工归并结果一致(self) -> None:
        """判定链与评测脚本走同一入口，不允许出现两条归并路径。"""

        record = _record(susceptibility=[])
        from infection_scan.checkers.rules import judge

        manual = summarize(record, [judge(record, element) for element in ("诊断", "培养", "手术", "抗菌药物", "体温")])
        auto = summarize_record(record)
        assert auto.verdict.verdict == manual.verdict.verdict
        assert auto.verdict.source_views == manual.verdict.source_views
        assert auto.missing_elements == manual.missing_elements
