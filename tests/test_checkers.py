"""五个要素检查器的**分组断言**：结论四值与依据条款号格式。

**为什么要有这一层**：``tests/test_diagnosis.py`` 之类逐要素文件钉的是**该要素
的判定算子**；本文件钉的是**跨要素的一致性**——同一套四值语义、同一套依据
条款号格式、同一套「半条结论不许出现」的契约，五个要素都一样。少了这一层，
某个要素哪天悄悄用了自己的一套写法，没人会发现，直到界面上两条结论互相矛盾。

**分组结构**：一个要素一个分组（``class Test诊断要素`` 这种），每组至少覆盖
四个结论值里在本要素上可达的那些，并断言：

* 结论取值落在四值取值域内；
* ``basis_ref`` 符合 ``WS/T 312—2023 (附录 A.x.x | §x.x.x)(@vN)`` 的格式，
  且条款号取自该要素的依据范围；
* ``source_views`` 非空、``duration_ms`` 存在；
* 结论里的要素名就是该要素（**不串味**）。

后续任务（手术 / 抗菌药物 / 体温三组）在本文件追加同构分组。
"""

from __future__ import annotations

import datetime as dt
import re

import pytest

from infection_scan.checkers.verdict import (
    VERDICT_COMPLETE,
    VERDICT_CONFLICT,
    VERDICT_MISSING,
    VERDICT_UNDETERMINED,
    VERDICT_VALUES,
)

#: 依据条款号的格式（与金标准夹具 schema 的 ``expected_basis`` 同一口径）
BASIS_PATTERN = re.compile(
    r"^WS/T 312—2023 (附录 A\.[0-9]+(\.[0-9]+)?|§[0-9]+(\.[0-9]+)*)(@v[0-9]+(\.[0-9]+)?)?$"
)

VIEWS = ("HIS_诊断视图",)

#: 培养要素读的视图（与 ``checkers/culture.py`` 的 ``source_views`` 声明一致）
CULTURE_VIEWS = ("LIS_培养视图",)

#: 抗菌药物要素读的视图（与 ``checkers/antibiotic.py`` 的 ``source_views`` 声明一致）
ANTIBIOTIC_VIEWS = ("HIS_抗菌药物医嘱视图",)

#: 体温要素读的视图（与 ``checkers/temperature.py`` 的 ``source_views`` 声明一致）
TEMPERATURE_VIEWS = ("护理_体温视图",)


def _record(**overrides):
    """一条最小病例记录（各要素分组按需覆盖字段）。"""

    from infection_scan.normalize import CaseRecord

    base = {
        "case_key": "04e0a31d4d408a55#1",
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


def _assert_contract(verdict, *, element: str, allowed_clauses: tuple[str, ...]) -> None:
    """结论契约：四值取值域 + 依据格式 + 三字段齐备 + 要素名不串味。"""

    assert verdict.verdict in VERDICT_VALUES
    assert verdict.element == element, f"结论的要素名串味了：{verdict.element}"
    assert BASIS_PATTERN.match(verdict.basis_ref), verdict.basis_ref
    assert any(clause in verdict.basis_ref for clause in allowed_clauses), verdict.basis_ref
    assert verdict.source_views
    assert verdict.duration_ms >= 0


# ---------------------------------------------------------------------------
# 诊断要素（附录 A.2.1 疾病诊断 / A.2.2 感染诊断）
# ---------------------------------------------------------------------------


class Test诊断要素:
    """诊断要素：四个结论值各自的落点与依据条款号。"""

    ALLOWED = ("附录 A.2.1", "附录 A.2.2")

    def test_齐备(self) -> None:
        from infection_scan.checkers.diagnosis import check_diagnosis

        verdict = check_diagnosis(_record(), source_views=VIEWS)
        assert verdict.verdict == VERDICT_COMPLETE
        _assert_contract(verdict, element="诊断", allowed_clauses=self.ALLOWED)

    def test_缺失(self) -> None:
        from infection_scan.checkers.diagnosis import check_diagnosis

        verdict = check_diagnosis(_record(diagnosis=[]), source_views=VIEWS)
        assert verdict.verdict == VERDICT_MISSING
        assert verdict.expected_missing_elements == ("疾病诊断",)
        _assert_contract(verdict, element="诊断", allowed_clauses=self.ALLOWED)

    def test_冲突(self) -> None:
        from infection_scan.checkers.diagnosis import check_diagnosis

        verdict = check_diagnosis(
            _record(infection_relation="无感染症状"), source_views=VIEWS
        )
        assert verdict.verdict == VERDICT_CONFLICT
        assert verdict.conflict_detail
        _assert_contract(verdict, element="诊断", allowed_clauses=self.ALLOWED)

    def test_不可判定(self) -> None:
        from infection_scan.checkers.diagnosis import check_diagnosis

        verdict = check_diagnosis(_record(diagnosis=None), source_views=VIEWS)
        assert verdict.verdict == VERDICT_UNDETERMINED
        _assert_contract(verdict, element="诊断", allowed_clauses=self.ALLOWED)

    def test_经注册表跑的结论与直接调用一致(self) -> None:
        """注册表里的检查器与模块内的判定函数是同一条代码路径。"""

        from infection_scan.checkers.diagnosis import check_diagnosis
        from infection_scan.checkers.rules import judge

        record = _record(infection_relation="无感染症状")
        direct = check_diagnosis(record, source_views=VIEWS)
        registered = judge(record, "诊断")
        assert registered.verdict == direct.verdict
        assert registered.basis_ref == direct.basis_ref
        assert registered.element == "诊断"


# ---------------------------------------------------------------------------
# 培养要素（附录 A.2.2 病原学四项）
# ---------------------------------------------------------------------------


class Test培养要素:
    """培养要素：四个结论值各自的落点与依据条款号。

    本组的核心是那条**否定式**断言：药敏整段为空必须判 ``undetermined``，
    不是 ``missing``——「药敏未回报 ≠ 药敏阴性」，判成缺失等于替检验科
    认领了「没做药敏」这个事实。
    """

    ALLOWED = ("附录 A.2.2",)

    def test_齐备(self) -> None:
        from infection_scan.checkers.culture import check_culture

        verdict = check_culture(_record(), source_views=CULTURE_VIEWS)
        assert verdict.verdict == VERDICT_COMPLETE
        _assert_contract(verdict, element="培养", allowed_clauses=self.ALLOWED)

    def test_缺失(self) -> None:
        from infection_scan.checkers.culture import check_culture

        verdict = check_culture(
            _record(culture_send_date=None), source_views=CULTURE_VIEWS
        )
        assert verdict.verdict == VERDICT_MISSING
        assert verdict.expected_missing_elements == ("送检日期",)
        _assert_contract(verdict, element="培养", allowed_clauses=self.ALLOWED)

    def test_冲突(self) -> None:
        from infection_scan.checkers.culture import check_culture

        verdict = check_culture(
            _record(susceptibility=[{"drug": "头孢曲松", "result": "S"}]),
            source_views=CULTURE_VIEWS,
        )
        assert verdict.verdict == VERDICT_CONFLICT
        assert verdict.conflict_detail
        _assert_contract(verdict, element="培养", allowed_clauses=self.ALLOWED)

    def test_不可判定(self) -> None:
        from infection_scan.checkers.culture import check_culture

        verdict = check_culture(
            _record(susceptibility=[]), source_views=CULTURE_VIEWS
        )
        assert verdict.verdict == VERDICT_UNDETERMINED
        _assert_contract(verdict, element="培养", allowed_clauses=self.ALLOWED)

    def test_药敏整段为空判不可判定而非缺失(self) -> None:
        """本组最关键的一条否定式断言：药敏整段为空 → 不可判定，不是缺失。"""

        from infection_scan.checkers.culture import check_culture

        verdict = check_culture(
            _record(susceptibility=[]), source_views=CULTURE_VIEWS
        )
        assert verdict.verdict == VERDICT_UNDETERMINED
        assert verdict.verdict != VERDICT_MISSING
        assert "未回报" in verdict.detail
        _assert_contract(verdict, element="培养", allowed_clauses=self.ALLOWED)

    def test_经注册表跑的结论与直接调用一致(self) -> None:
        from infection_scan.checkers.culture import check_culture
        from infection_scan.checkers.rules import judge

        record = _record(susceptibility=[])
        direct = check_culture(record, source_views=CULTURE_VIEWS)
        registered = judge(record, "培养")
        assert registered.verdict == direct.verdict
        assert registered.basis_ref == direct.basis_ref
        assert registered.element == "培养"


# ---------------------------------------------------------------------------
# 抗菌药物要素（§6.3.5 抗菌药物使用情况）
# ---------------------------------------------------------------------------


class Test抗菌药物要素:
    """抗菌药物要素：可达结论值的落点与依据条款号。

    本组的核心是那条**否定式**断言：**视图没有状态位时，「停嘱」与「未开具」
    不可区分**，必须判 ``undetermined``——既不判齐备（那是替院感科认领了「用药
    情况已核清」），也不判缺失（那是凭空造出一个不存在的缺口）。

    说明：抗菌药物要素**不产出** ``missing``。§6.3.5 收的是「抗菌药物的使用
    情况」，医嘱列表为空时无法区分「该次住院没开过药」与「医嘱视图没取到」，
    按标注口径一律落 ``undetermined``（见金标准 GOLD-0061~0064 / GOLD-0082）；
    状态位与起止时间互相矛盾时落 ``conflict``。因此本组覆盖**齐备 / 冲突 /
    不可判定**三个可达值。
    """

    ALLOWED = ("§6.3.5", "附录 A.1", "附录 A.3.5")

    @staticmethod
    def _orders():
        """一条带状态位、起止自洽的医嘱（默认齐备路径）。"""

        return [
            {"name": "哌拉西林他唑巴坦", "start": "2026-01-30", "stop": None, "status": "已开未停"},
        ]

    def test_齐备(self) -> None:
        from infection_scan.checkers.antibiotic import check_antibiotic

        verdict = check_antibiotic(
            _record(antibiotic_order=self._orders()), source_views=ANTIBIOTIC_VIEWS
        )
        assert verdict.verdict == VERDICT_COMPLETE
        _assert_contract(verdict, element="抗菌药物", allowed_clauses=self.ALLOWED)

    def test_冲突(self) -> None:
        """状态位与起止时间互相矛盾 → 冲突（两处打架，先定以哪边为准）。"""

        from infection_scan.checkers.antibiotic import check_antibiotic

        verdict = check_antibiotic(
            _record(
                antibiotic_order=[
                    {"name": "头孢他啶", "start": "2026-01-30", "stop": None, "status": "已停"}
                ]
            ),
            source_views=ANTIBIOTIC_VIEWS,
        )
        assert verdict.verdict == VERDICT_CONFLICT
        assert verdict.conflict_detail
        _assert_contract(verdict, element="抗菌药物", allowed_clauses=self.ALLOWED)

    def test_不可判定(self) -> None:
        """医嘱列表为空且视图语义未声明 → 不可判定（不判缺失、不判齐备）。"""

        from infection_scan.checkers.antibiotic import check_antibiotic

        verdict = check_antibiotic(
            _record(antibiotic_order=[]), source_views=ANTIBIOTIC_VIEWS
        )
        assert verdict.verdict == VERDICT_UNDETERMINED
        _assert_contract(verdict, element="抗菌药物", allowed_clauses=self.ALLOWED)

    def test_停嘱与未开不可区分判不可判定而非齐备(self) -> None:
        """本组最关键的一条否定式断言：无状态位 → 不可判定，不是齐备。"""

        from infection_scan.checkers.antibiotic import check_antibiotic

        verdict = check_antibiotic(
            _record(
                antibiotic_order=[
                    {"name": "美罗培南", "start": "2026-01-30", "stop": None},
                ]
            ),
            source_views=ANTIBIOTIC_VIEWS,
        )
        assert verdict.verdict == VERDICT_UNDETERMINED
        assert verdict.verdict != VERDICT_COMPLETE
        assert "停嘱" in verdict.detail
        assert "未开具" in verdict.detail
        _assert_contract(verdict, element="抗菌药物", allowed_clauses=self.ALLOWED)

    def test_经注册表跑的结论与直接调用一致(self) -> None:
        from infection_scan.checkers.antibiotic import check_antibiotic
        from infection_scan.checkers.rules import judge

        record = _record(
            antibiotic_order=[{"name": "美罗培南", "start": "2026-01-30", "stop": None}]
        )
        direct = check_antibiotic(record, source_views=ANTIBIOTIC_VIEWS)
        registered = judge(record, "抗菌药物")
        assert registered.verdict == direct.verdict
        assert registered.basis_ref == direct.basis_ref
        assert registered.element == "抗菌药物"


# ---------------------------------------------------------------------------
# 体温要素（附录 A.2.2 风险因素采集来源 + A.3.5 多来源比对）
# ---------------------------------------------------------------------------


class Test体温要素:
    """体温要素：可达结论值的落点与依据条款号。

    本组的核心是那条**否定式**断言：**缺 38.5℃ 采样时点报的是「时点缺口」，
    不是「体温要素缺失」**。体温单本身在，缺的是「送检那天附近有没有一次采样」；
    判成 ``missing`` 会让「有体温但缺关键采样」被当成缺件推进补录队列。

    说明：体温要素**不产出** ``missing``。体温单为空时无法区分「这次住院没测
    体温」与「体温视图没取到」，按标注口径落 ``undetermined``；采样窗内无记录
    是**时点缺口**，同样落 ``undetermined``（缺口写进缺失清单，供界面证据卡与
    退回补录动作使用）。因此本组覆盖**齐备 / 冲突 / 不可判定**三个可达值。
    """

    ALLOWED = ("附录 A.2.2", "附录 A.3.5", "附录 A.1")

    @staticmethod
    def _samples(moment: str = "2026-02-01T15:00:00", value: float = 38.2):
        """一条采样窗内的体温记录（默认送检日期当日）。"""

        return [{"time": moment, "value": value}]

    def test_齐备(self) -> None:
        from infection_scan.checkers.temperature import check_temperature

        verdict = check_temperature(
            _record(temperature=self._samples()), source_views=TEMPERATURE_VIEWS
        )
        assert verdict.verdict == VERDICT_COMPLETE
        _assert_contract(verdict, element="体温", allowed_clauses=self.ALLOWED)

    def test_冲突(self) -> None:
        """取值越界 → 冲突（并列实际取值与允许值域，不替护理科归一）。"""

        from infection_scan.checkers.temperature import check_temperature

        verdict = check_temperature(
            _record(temperature=self._samples(value=45.6)), source_views=TEMPERATURE_VIEWS
        )
        assert verdict.verdict == VERDICT_CONFLICT
        assert verdict.conflict_detail
        _assert_contract(verdict, element="体温", allowed_clauses=self.ALLOWED)

    def test_不可判定(self) -> None:
        """体温单为空 → 不可判定（分不清「没测」与「没取到」）。"""

        from infection_scan.checkers.temperature import check_temperature

        verdict = check_temperature(_record(temperature=[]), source_views=TEMPERATURE_VIEWS)
        assert verdict.verdict == VERDICT_UNDETERMINED
        _assert_contract(verdict, element="体温", allowed_clauses=self.ALLOWED)

    def test_缺采样时点报时点缺口而不是要素缺失(self) -> None:
        """本组最关键的一条否定式断言：采样时点缺口 → 不可判定 + 缺口清单。"""

        from infection_scan.checkers.temperature import (
            TEMPERATURE_SAMPLING_MISSING_LABEL,
            check_temperature,
        )

        verdict = check_temperature(
            _record(temperature=self._samples(moment="2026-02-05T09:00:00", value=37.1)),
            source_views=TEMPERATURE_VIEWS,
        )
        assert verdict.verdict == VERDICT_UNDETERMINED
        assert verdict.verdict != VERDICT_MISSING
        assert verdict.expected_missing_elements == (TEMPERATURE_SAMPLING_MISSING_LABEL,)
        _assert_contract(verdict, element="体温", allowed_clauses=self.ALLOWED)

    def test_经注册表跑的结论与直接调用一致(self) -> None:
        from infection_scan.checkers.rules import judge
        from infection_scan.checkers.temperature import check_temperature

        record = _record(temperature=self._samples(moment="2026-02-05T09:00:00", value=37.1))
        direct = check_temperature(record, source_views=TEMPERATURE_VIEWS)
        registered = judge(record, "体温")
        assert registered.verdict == direct.verdict
        assert registered.basis_ref == direct.basis_ref
        assert registered.element == "体温"


# ---------------------------------------------------------------------------
# 候选级汇总（五要素结论 → 一条可核对的候选结论）
# ---------------------------------------------------------------------------


class Test候选级汇总:
    """五要素结论归并成候选结论的全路径断言。

    逐要素的判定算子由各自的测试文件钉；本组钉的是**跨要素**的那一层：
    五个要素结论汇成一条候选结论后，结论值、依据条款号、三字段与脱敏纪律
    都得站得住 —— 界面主屏表格每行就是这条候选结论。
    """

    ALLOWED = ("附录 A.2",)

    @staticmethod
    def _element_verdicts(record):
        """跑五要素检查器，取回五条要素结论。"""

        from infection_scan.checkers.rules import judge

        return [judge(record, element) for element in ("诊断", "培养", "手术", "抗菌药物", "体温")]

    def _assert_candidate_contract(self, summary) -> None:
        """候选结论的契约：四值取值域 + 依据格式 + 三字段齐备 + 要素名。"""

        assert summary.verdict.verdict in VERDICT_VALUES
        assert summary.verdict.element == "候选"
        assert BASIS_PATTERN.match(summary.verdict.basis_ref), summary.verdict.basis_ref
        assert any(clause in summary.verdict.basis_ref for clause in self.ALLOWED)
        assert summary.verdict.source_views
        assert summary.verdict.duration_ms >= 0

    def test_五要素结论汇总为候选结论(self) -> None:
        from infection_scan.checkers.summary import summarize

        record = _record(
            diagnosis=[{"name": "肺部感染", "code": "J15.9", "time": "2026-01-31"}],
            operation=[],
            antibiotic_order=[
                {"name": "哌拉西林他唑巴坦", "start": "2026-01-30", "stop": None, "status": "已开未停"}
            ],
            temperature=[{"time": "2026-02-01T15:00:00", "value": 38.2}],
        )
        summary = summarize(record, self._element_verdicts(record))
        assert len(summary.element_verdicts) == 5
        self._assert_candidate_contract(summary)

    def test_候选结论的结论值随要素结论变化(self) -> None:
        """要素结论变了，候选结论必须跟着变（不许各写各的）。"""

        from infection_scan.checkers.summary import summarize

        record = _record(susceptibility=[])  # 药敏整段为空 → 培养要素不可判定
        summary = summarize(record, self._element_verdicts(record))
        assert summary.verdict.verdict in VERDICT_VALUES
        assert summary.verdict.verdict != VERDICT_COMPLETE

    def test_候选结论不含姓名床号身份证(self) -> None:
        """脱敏纪律同样适用于候选级结论。"""

        from infection_scan.checkers.summary import summarize

        record = _record(
            diagnosis=[{"name": "肺部感染", "code": "J15.9", "time": "2026-01-31"}],
            temperature=[{"time": "2026-02-05T09:00:00", "value": 37.1}],  # 采样时点缺口
        )
        summary = summarize(record, self._element_verdicts(record))
        blob = " ".join(
            [
                summary.verdict.detail,
                summary.verdict.basis_ref,
                "；".join(summary.verdict.expected_missing_elements),
                "；".join(summary.verdict.conflict_detail),
                "；".join(summary.conflict_items),
            ]
        )
        for forbidden in ("姓名", "床号", "身份证", "住院号"):
            assert forbidden not in blob

    def test_判定链入口与手工归并一致(self) -> None:
        """判定链（任务 id 10）要走同一入口，不允许出现第二条归并路径。"""

        from infection_scan.checkers.summary import summarize, summarize_record

        record = _record(susceptibility=[])
        manual = summarize(record, self._element_verdicts(record))
        auto = summarize_record(record)
        assert auto.verdict.verdict == manual.verdict.verdict
        assert auto.verdict.basis_ref == manual.verdict.basis_ref
        assert auto.verdict.source_views == manual.verdict.source_views
