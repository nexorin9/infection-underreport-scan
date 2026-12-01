"""抗菌药物要素检查器（``checkers/antibiotic.py``）的测试。

**这一层要守住什么**：抗菌药物要素同时管三件事——医嘱**取到没有**、视图能不能
**区分「已停」与「未开具」**、以及状态位与起止时间**是不是自相矛盾**。院感科
最怕的是两种错报：

1. **停嘱与未开不可区分时替院感科认领了「用药情况已核清」**——视图只给一张药名
   列表（无状态位）时，本产品分不清「这条医嘱停了」与「这条根本就没开」，判
   齐备等于替人认账，判缺失等于凭空造缺口，只能拒判；
2. **把「状态位与起止时间打架」当成没问题**——视图说「已停」却没停嘱时间、
   说「已开未停」却填了停嘱时间，这是「两处打架」，必须显式报出来交人工定
   以哪边为准。

本文件把六条路径各钉住：

* **可取且有状态位** → 齐备（三个状态取值逐个判；「要素齐备」指的是**信息取到
  了**，不是「用过药」）；
* **无状态位** → 不可判定（**停嘱与未开不可区分**）；
* **空医嘱列表** → 口径已声明「该次住院未开具」→ 齐备；口径未声明 → 不可判定
  （**不猜是不是没开过药**）；
* **时间倒挂**（停嘱早于开嘱）→ 冲突；
* **起止时间缺失**（状态位与时间字段互相印证不符）→ 冲突；
* **状态位取值不在院内词表内** → 不可判定（口径未定义该取值的语义，不猜）。

另外钉住三条纪律：

1. 每条结论的 ``basis_ref`` 必须指向 §6.3.5、``source_views`` 非空、
   ``duration_ms`` 存在（**半条结论不算结论**）；
2. **「已开未停」且停嘱时间为空是正常的**——不得判成缺失或冲突（这是最容易
   写错的一条：未停嘱本来就没有停嘱时间）；
3. 端到端：**文件投递路**里 HIS 侧丢的抗菌药物医嘱导出，状态位必须能进到
   结论里（三路取数口径一致，不是只有某一路生效）。
"""

from __future__ import annotations

import datetime as dt

import pytest

from infection_scan.checkers.antibiotic import (
    ANTIBIOTIC_APPLICABILITY_POLICY,
    ANTIBIOTIC_BASIS_REF,
    ANTIBIOTIC_STATUS_ACTIVE,
    ANTIBIOTIC_STATUS_NOT_ORDERED,
    ANTIBIOTIC_STATUS_POLICY,
    ANTIBIOTIC_STATUS_STOPPED,
    ANTIBIOTIC_STATUS_VALUES,
    ANTIBIOTIC_TIME_WINDOW_POLICY,
    AntibioticApplicabilityPolicy,
    AntibioticChecker,
    AntibioticStatusPolicy,
    AntibioticTimeWindowPolicy,
    check_antibiotic,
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

VIEWS = ("HIS_抗菌药物医嘱视图",)


def _record(**overrides):
    """一条最小病例记录（默认：医嘱可取、带状态位、起止时间自洽）。"""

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
        "culture_report_time": dt.datetime(2026, 2, 3, 9, 0),
        "antibiotic_order": [
            {"name": "哌拉西林他唑巴坦", "start": "2026-01-30", "stop": None, "status": "已开未停"},
        ],
    }
    base.update(overrides)
    return CaseRecord(**base)


def _check(record, **kwargs):
    return check_antibiotic(record, source_views=VIEWS, **kwargs)


def _assert_contract(verdict, *, element: str = "抗菌药物") -> None:
    """结论契约：四值取值域 + 依据条款号 + 三字段齐备 + 要素名不串味。

    依据条款号允许落在三条公共规则上——本要素自有规则 §6.3.5，以及三要素共用的
    两条守卫规则：主键守卫（附录 A.1）与跨科室 / 来源未取到（附录 A.3.5）。
    """

    assert verdict.verdict in VERDICT_VALUES
    assert verdict.element == element, f"结论的要素名串味了：{verdict.element}"
    assert any(
        clause in verdict.basis_ref
        for clause in ("§6.3.5", "附录 A.1", "附录 A.3.5")
    ), verdict.basis_ref
    assert "@v" in verdict.basis_ref, verdict.basis_ref
    assert verdict.source_views
    assert verdict.duration_ms >= 0


# ---------------------------------------------------------------------------
# 路径一：可取且有状态位 → 齐备
# ---------------------------------------------------------------------------


class Test可取且有状态位:
    """「要素齐备」指的是**信息取到了**，不是「用过药」。"""

    def test_已开未停判齐备(self) -> None:
        verdict = _check(_record())
        assert verdict.verdict == VERDICT_COMPLETE
        _assert_contract(verdict)

    def test_已停判齐备(self) -> None:
        record = _record(
            antibiotic_order=[
                {"name": "环丙沙星", "start": "2026-01-30", "stop": "2026-02-04", "status": "已停"},
            ]
        )
        verdict = _check(record)
        assert verdict.verdict == VERDICT_COMPLETE
        _assert_contract(verdict)

    def test_三个状态取值逐个判齐备(self) -> None:
        """状态位词表里的三个取值逐个判，各自带自洽的起止时间。"""

        for status, start, stop in (
            (ANTIBIOTIC_STATUS_ACTIVE, "2026-01-30", None),
            (ANTIBIOTIC_STATUS_STOPPED, "2026-01-30", "2026-02-04"),
            (ANTIBIOTIC_STATUS_NOT_ORDERED, None, None),
        ):
            record = _record(
                antibiotic_order=[
                    {"name": "美罗培南", "start": start, "stop": stop, "status": status},
                ]
            )
            verdict = _check(record)
            assert verdict.verdict == VERDICT_COMPLETE, f"{status} 判成了 {verdict.verdict}"
            _assert_contract(verdict)

    def test_多条医嘱带状态位判齐备(self) -> None:
        record = _record(
            antibiotic_order=[
                {"name": "甲硝唑", "start": "2026-01-30", "stop": None, "status": "已开未停"},
                {"name": "头孢他啶", "start": "2026-01-31", "stop": "2026-02-05", "status": "已停"},
            ]
        )
        verdict = _check(record)
        assert verdict.verdict == VERDICT_COMPLETE
        _assert_contract(verdict)

    def test_已开未停且停嘱时间为空是正常的(self) -> None:
        """最容易写错的一条：未停嘱本来就没有停嘱时间，不得判冲突或缺失。"""

        record = _record(
            antibiotic_order=[
                {"name": "左氧氟沙星", "start": "2026-01-30", "stop": None, "status": "已开未停"},
            ]
        )
        verdict = _check(record)
        assert verdict.verdict == VERDICT_COMPLETE
        assert verdict.verdict != VERDICT_CONFLICT
        assert verdict.verdict != VERDICT_MISSING
        _assert_contract(verdict)


# ---------------------------------------------------------------------------
# 路径二：没有状态位 → 不可判定（停嘱与未开不可区分）
# ---------------------------------------------------------------------------


class Test无状态位:
    """视图只给一张药名列表时，停嘱与未开分不清，只能拒判。"""

    def test_单条医嘱无状态位判不可判定(self) -> None:
        record = _record(
            antibiotic_order=[{"name": "美罗培南", "start": "2026-01-30", "stop": None}]
        )
        verdict = _check(record)
        assert verdict.verdict == VERDICT_UNDETERMINED
        assert verdict.verdict != VERDICT_COMPLETE
        assert "停嘱" in verdict.detail and "未开具" in verdict.detail
        assert "美罗培南" in verdict.detail
        _assert_contract(verdict)

    def test_多条医嘱中有一条无状态位即不可判定(self) -> None:
        record = _record(
            antibiotic_order=[
                {"name": "利奈唑胺", "start": "2026-01-30", "stop": None, "status": "已开未停"},
                {"name": "头孢他啶", "start": "2026-01-31", "stop": "2026-02-05"},
            ]
        )
        verdict = _check(record)
        assert verdict.verdict == VERDICT_UNDETERMINED
        assert "头孢他啶" in verdict.detail
        _assert_contract(verdict)

    def test_状态位为空串等同于无状态位(self) -> None:
        """视图导出里状态位单元格为空时，读出来是空串——与「没有这一列」同义。"""

        record = _record(
            antibiotic_order=[{"name": "替加环素", "start": "2026-01-30", "stop": None, "status": ""}]
        )
        verdict = _check(record)
        assert verdict.verdict == VERDICT_UNDETERMINED
        _assert_contract(verdict)

    def test_视图分不清停嘱与未开时即便有状态位也拒判(self) -> None:
        """院内口径声明该视图分不清「已停」与「未开具」→ 与没有状态位等价。"""

        policy = AntibioticStatusPolicy(
            policy_id="R4-ANTIBIOTIC-STATUS-NO-DISTINCT",
            distinguishes_stopped_from_unordered=False,
            note="该视图状态位只有「有医嘱 / 无医嘱」两态",
        )
        verdict = _check(_record(), status_policy=policy)
        assert verdict.verdict == VERDICT_UNDETERMINED
        assert "已停" in verdict.detail
        _assert_contract(verdict)


# ---------------------------------------------------------------------------
# 路径三：空医嘱列表 → 口径声明说了算
# ---------------------------------------------------------------------------


class Test空医嘱列表:
    """空列表 ≠ 「该次住院没开过药」——得由院内口径声明。"""

    def test_口径未声明判不可判定(self) -> None:
        record = _record(antibiotic_order=[])
        verdict = _check(record)
        assert verdict.verdict == VERDICT_UNDETERMINED
        assert verdict.verdict != VERDICT_COMPLETE
        assert verdict.verdict != VERDICT_MISSING
        assert "未开具" in verdict.detail
        _assert_contract(verdict)

    def test_口径声明空列表等于未开具判齐备(self) -> None:
        policy = AntibioticApplicabilityPolicy(
            policy_id="R4-ANTIBIOTIC-APPLICABILITY-NO-ORDER",
            empty_view_means_no_order=True,
            note="院内已确认：该次住院未开具抗菌药物",
        )
        verdict = _check(_record(antibiotic_order=[]), applicability_policy=policy)
        assert verdict.verdict == VERDICT_COMPLETE
        assert "未开具" in verdict.detail
        _assert_contract(verdict)

    def test_口径声明空列表不等于未开具判不可判定(self) -> None:
        policy = AntibioticApplicabilityPolicy(
            policy_id="R4-ANTIBIOTIC-APPLICABILITY-UNKNOWN",
            empty_view_means_no_order=False,
            note="该视图只收录部分科室医嘱",
        )
        verdict = _check(_record(antibiotic_order=[]), applicability_policy=policy)
        assert verdict.verdict == VERDICT_UNDETERMINED
        _assert_contract(verdict)

    def test_默认口径声明尚未填写(self) -> None:
        """本轮院内口径规则表里这一条还没填 → 默认未声明 → 判不可判定。"""

        assert ANTIBIOTIC_APPLICABILITY_POLICY is None
        assert ANTIBIOTIC_TIME_WINDOW_POLICY is None


# ---------------------------------------------------------------------------
# 路径四：起止时间与状态位互相矛盾 → 冲突
# ---------------------------------------------------------------------------


class Test状态位与时间互相矛盾:
    """「两处打架」必须显式报出来，交人工定以哪边为准。"""

    def test_已停却没有停嘱时间判冲突(self) -> None:
        record = _record(
            antibiotic_order=[
                {"name": "头孢他啶", "start": "2026-01-30", "stop": None, "status": "已停"},
            ]
        )
        verdict = _check(record)
        assert verdict.verdict == VERDICT_CONFLICT
        assert verdict.conflict_detail
        assert "头孢他啶" in " ".join(verdict.conflict_detail)
        _assert_contract(verdict)

    def test_已开未停却填了停嘱时间判冲突(self) -> None:
        record = _record(
            antibiotic_order=[
                {"name": "甲硝唑", "start": "2026-01-30", "stop": "2026-02-04", "status": "已开未停"},
            ]
        )
        verdict = _check(record)
        assert verdict.verdict == VERDICT_CONFLICT
        assert "甲硝唑" in " ".join(verdict.conflict_detail)
        _assert_contract(verdict)

    def test_已开却没有开嘱时间判冲突(self) -> None:
        record = _record(
            antibiotic_order=[
                {"name": "美罗培南", "start": None, "stop": None, "status": "已开未停"},
            ]
        )
        verdict = _check(record)
        assert verdict.verdict == VERDICT_CONFLICT
        assert "开嘱时间" in " ".join(verdict.conflict_detail)
        _assert_contract(verdict)

    def test_未开具却给了起止时间判冲突(self) -> None:
        record = _record(
            antibiotic_order=[
                {"name": "替加环素", "start": "2026-01-30", "stop": "2026-02-04", "status": "未开具"},
            ]
        )
        verdict = _check(record)
        assert verdict.verdict == VERDICT_CONFLICT
        _assert_contract(verdict)

    def test_停嘱早于开嘱判冲突(self) -> None:
        record = _record(
            antibiotic_order=[
                {"name": "环丙沙星", "start": "2026-02-04", "stop": "2026-01-30", "status": "已停"},
            ]
        )
        verdict = _check(record)
        assert verdict.verdict == VERDICT_CONFLICT
        assert "倒挂" in verdict.detail
        assert "环丙沙星" in " ".join(verdict.conflict_detail)
        _assert_contract(verdict)

    def test_冲突优先于缺失(self) -> None:
        """状态位与时间打架时先报冲突（两处打架要先定以哪边为准）。"""

        record = _record(
            antibiotic_order=[
                {"name": "利奈唑胺", "start": "2026-02-04", "stop": "2026-01-30", "status": "已停"},
            ]
        )
        verdict = _check(record)
        assert verdict.verdict == VERDICT_CONFLICT
        assert verdict.verdict != VERDICT_MISSING


# ---------------------------------------------------------------------------
# 路径五：状态位取值不在院内词表内 → 不可判定
# ---------------------------------------------------------------------------


class Test状态位词表:
    """状态位词表是院内口径，不是标准原文；词表外取值不猜。"""

    def test_词表外取值判不可判定(self) -> None:
        record = _record(
            antibiotic_order=[
                {"name": "万古霉素", "start": "2026-01-30", "stop": None, "status": "已开具"},
            ]
        )
        verdict = _check(record)
        assert verdict.verdict == VERDICT_UNDETERMINED
        assert "已开具" in verdict.detail
        _assert_contract(verdict)

    def test_词表外取值不判冲突(self) -> None:
        """词表外属于「口径未定义该取值的语义」，不是「两处打架」。"""

        record = _record(
            antibiotic_order=[
                {"name": "万古霉素", "start": "2026-01-30", "stop": None, "status": "已开具"},
            ]
        )
        verdict = _check(record)
        assert verdict.verdict != VERDICT_CONFLICT

    def test_词表可由院内口径改写(self) -> None:
        policy = AntibioticStatusPolicy(
            policy_id="R4-ANTIBIOTIC-STATUS-CUSTOM",
            known_status_values=("已开具", "已停"),
        )
        record = _record(
            antibiotic_order=[
                {"name": "万古霉素", "start": "2026-01-30", "stop": None, "status": "已开具"},
            ]
        )
        verdict = _check(record, status_policy=policy)
        assert verdict.verdict == VERDICT_COMPLETE
        _assert_contract(verdict)

    def test_默认词表是三个状态取值(self) -> None:
        assert ANTIBIOTIC_STATUS_VALUES == ("已开未停", "已停", "未开具")
        assert ANTIBIOTIC_STATUS_POLICY is not None
        assert ANTIBIOTIC_STATUS_POLICY.known_status_values == ANTIBIOTIC_STATUS_VALUES


# ---------------------------------------------------------------------------
# 路径六：共享守卫（主键 / 跨科室 / 来源未取到）
# ---------------------------------------------------------------------------


class Test共享守卫:
    """与要素无关的三条公共判定：主键不可派生 / 跨科室 / 来源未取到。"""

    def test_住院次数非法判不可判定(self) -> None:
        verdict = _check(_record(inpatient_times=0))
        assert verdict.verdict == VERDICT_UNDETERMINED
        _assert_contract(verdict)

    def test_跨科室判不可判定(self) -> None:
        record = _record(
            antibiotic_order=[
                {
                    "name": "美罗培南",
                    "start": "2026-01-30",
                    "stop": None,
                    "status": "已开未停",
                    "dept": "0901",
                },
            ]
        )
        verdict = _check(record)
        assert verdict.verdict == VERDICT_UNDETERMINED
        assert "跨科室" in verdict.detail
        _assert_contract(verdict)

    def test_来源未取到判不可判定(self) -> None:
        verdict = _check(_record(antibiotic_order=None))
        assert verdict.verdict == VERDICT_UNDETERMINED
        assert verdict.verdict != VERDICT_MISSING
        _assert_contract(verdict)


# ---------------------------------------------------------------------------
# 路径七：用药时间 vs 感染日期（口径声明才触发）
# ---------------------------------------------------------------------------


class Test用药时间允许窗:
    """口径未声明就不核对——把每条医嘱降级成不可判定会让该要素失去筛选能力。"""

    def test_口径未声明不触发(self) -> None:
        record = _record(
            antibiotic_order=[
                {"name": "甲硝唑", "start": "2025-12-01", "stop": "2025-12-10", "status": "已停"},
            ]
        )
        verdict = _check(record)
        assert verdict.verdict == VERDICT_COMPLETE
        _assert_contract(verdict)

    def test_口径声明后越窗判冲突(self) -> None:
        policy = AntibioticTimeWindowPolicy(
            policy_id="R4-ANTIBIOTIC-TIME-WINDOW",
            infection_date_basis="送检日期",
            max_days_before_infection=3,
        )
        record = _record(
            antibiotic_order=[
                {"name": "甲硝唑", "start": "2025-12-01", "stop": "2025-12-10", "status": "已停"},
            ]
        )
        verdict = _check(record, time_window_policy=policy)
        assert verdict.verdict == VERDICT_CONFLICT
        assert "甲硝唑" in " ".join(verdict.conflict_detail)
        _assert_contract(verdict)

    def test_口径声明后窗内判齐备(self) -> None:
        policy = AntibioticTimeWindowPolicy(
            policy_id="R4-ANTIBIOTIC-TIME-WINDOW",
            infection_date_basis="送检日期",
            max_days_before_infection=30,
        )
        record = _record(
            antibiotic_order=[
                {"name": "甲硝唑", "start": "2026-01-30", "stop": "2026-02-04", "status": "已停"},
            ]
        )
        verdict = _check(record, time_window_policy=policy)
        assert verdict.verdict == VERDICT_COMPLETE
        _assert_contract(verdict)

    def test_只声明基准未声明允许窗判不可判定(self) -> None:
        policy = AntibioticTimeWindowPolicy(
            policy_id="R4-ANTIBIOTIC-TIME-BASIS-ONLY",
            infection_date_basis="送检日期",
            max_days_before_infection=None,
        )
        record = _record(
            antibiotic_order=[
                {"name": "甲硝唑", "start": "2025-12-01", "stop": "2026-02-04", "status": "已停"},
            ]
        )
        verdict = _check(record, time_window_policy=policy)
        assert verdict.verdict == VERDICT_UNDETERMINED
        assert "不猜一个窗" in verdict.detail
        _assert_contract(verdict)

    def test_疗程整体早于感染日期判冲突(self) -> None:
        """疗程在感染之前就结束了 → 与本次感染对不上（方向矛盾，与窗无关）。"""

        policy = AntibioticTimeWindowPolicy(
            policy_id="R4-ANTIBIOTIC-TIME-WINDOW",
            infection_date_basis="送检日期",
            max_days_before_infection=30,
        )
        record = _record(
            antibiotic_order=[
                {"name": "甲硝唑", "start": "2025-12-01", "stop": "2025-12-10", "status": "已停"},
            ]
        )
        verdict = _check(record, time_window_policy=policy)
        assert verdict.verdict == VERDICT_CONFLICT
        assert "整体早于" in " ".join(verdict.conflict_detail)
        _assert_contract(verdict)

    def test_非法感染日期基准直接报错(self) -> None:
        with pytest.raises(ValueError):
            AntibioticTimeWindowPolicy(
                policy_id="R4-ANTIBIOTIC-TIME-WINDOW",
                infection_date_basis="采集日期",
            )


# ---------------------------------------------------------------------------
# 注册表与端到端
# ---------------------------------------------------------------------------


class Test注册与端到端:
    """注册表路径与直接调用是同一条代码路径；文件投递路的状态位要进到结论里。"""

    def test_注册表枚举出抗菌药物检查器(self) -> None:
        from infection_scan.checkers.registry import REGISTRY

        checker = REGISTRY.get("抗菌药物")
        assert isinstance(checker, AntibioticChecker)
        assert checker.element == "抗菌药物"
        assert checker.basis_ref == ANTIBIOTIC_BASIS_REF
        assert checker.source_views == VIEWS

    def test_注册表路径与直接调用一致(self) -> None:
        from infection_scan.checkers.rules import judge

        record = _record(
            antibiotic_order=[{"name": "美罗培南", "start": "2026-01-30", "stop": None}]
        )
        direct = check_antibiotic(record, source_views=VIEWS)
        registered = judge(record, "抗菌药物")
        assert registered.verdict == direct.verdict
        assert registered.basis_ref == direct.basis_ref
        assert registered.element == "抗菌药物"

    def test_结论不带可识别明细(self) -> None:
        """产出件不得出现姓名 / 床号 / 身份证。"""

        verdict = _check(_record())
        blob = f"{verdict.detail} {' '.join(verdict.conflict_detail)}"
        for forbidden in ("姓名", "床号", "身份证"):
            assert forbidden not in blob

    def test_文件投递路的状态位进到结论(self, tmp_path) -> None:
        """端到端：HIS 侧丢的抗菌药物医嘱导出（CSV）要能被读成同一结构。

        三路取数口径一致——文件投递路读出来的状态位与只读视图路同义，抗菌药物
        要素因此能判齐备，而不是因为「上下文没读到」全部落不可判定。
        """

        from fixtures import conformance_sample as cs

        from infection_scan.config import Config
        from infection_scan.ingest.file_adapter import FileAdapter

        inbox = cs.build_file_delivery(tmp_path / "inbox")
        result = FileAdapter(
            Config(case_key_secret="antibiotic-e2e-secret"), inbox_dir=inbox
        ).read()

        with_orders = [
            record for record in result.records if record.antibiotic_order
        ]
        assert with_orders, "文件投递路必须读出抗菌药物医嘱"
        for record in with_orders:
            for entry in record.antibiotic_order or []:
                assert entry.get("status"), "医嘱导出必须带状态位"
                assert entry["status"] in ANTIBIOTIC_STATUS_VALUES

        for record in with_orders:
            verdict = check_antibiotic(record, source_views=result.source_views())
            assert verdict.verdict == VERDICT_COMPLETE, verdict.detail
            _assert_contract(verdict)

    def test_文件投递路缺该上下文文件时该要素不可判定(self, tmp_path) -> None:
        """上下文文件缺失 → 该来源标「未取到」→ 要素不可判（不判缺失）。"""

        from fixtures import conformance_sample as cs

        from infection_scan.config import Config
        from infection_scan.ingest.file_adapter import FileAdapter

        inbox = cs.build_file_delivery(tmp_path / "inbox")
        for path in inbox.glob("*抗菌药物*"):
            path.unlink()

        result = FileAdapter(
            Config(case_key_secret="antibiotic-e2e-secret"), inbox_dir=inbox
        ).read()
        assert result.records, "培养回报仍在，读得出病例"
        for record in result.records:
            verdict = check_antibiotic(record, source_views=result.source_views())
            assert verdict.verdict == VERDICT_UNDETERMINED
            assert verdict.verdict != VERDICT_MISSING
