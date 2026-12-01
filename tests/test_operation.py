"""手术要素检查器（``checkers/operation.py``）的测试。

**这一层要守住什么**：手术要素同时管三件事——切口类型的**存在性**、切口类型的
**4 值域**、以及手术要素**在本次住院没有手术时是否适用**。院感科最怕的是
「没做手术」被当成「缺手术记录」推去补录（白跑一轮），以及回报单上的
「Ⅱ类切口」被本产品悄悄归成某一类（归错了就是错报）。

本文件把五条路径各钉住：

* **齐备**：切口类型在附录 A.2.1 的 4 值域内 → 齐备（4 个取值逐个判）；
* **缺失**：有手术记录但切口类型为空 → 报「缺切口类型」（退回补录）；
* **冲突**：切口类型越出 4 值域 → 报冲突并列出实际取值与允许值域；
* **不可判定**：来源未取到 / 主键不可派生 / 要素跨科室 / 空集合但适用性口径
  未声明 / 时间窗未声明 → 一律拒判，**不猜**；
* **不适用**：空集合且院内口径已声明「空集合 = 该次住院无手术」→ 判齐备
  （该要素无缺口），**绝不判 missing**。

另外钉住三条纪律：

1. 每条结论的 ``basis_ref`` 必须指向附录 A.2.1、``source_views`` 非空、
   ``duration_ms`` 存在（**半条结论不算结论**）；
2. 附录 A.2.1 的 4 值是**全角减号** ``－``（U+FF0D）——写成半角连字符会把
   院内回报单上的合法取值判成冲突（值域抄写最容易踩的坑）；
3. 端到端：**文件投递路**里 HIS 侧丢的手术导出，切口类型必须能进到结论里
   （三路取数口径一致，不是只有某一路生效）。
"""

from __future__ import annotations

import datetime as dt

import pytest

from infection_scan.checkers.operation import (
    INFECTION_DATE_BASIS_FIELDS,
    INCISION_TYPE_MISSING_LABEL,
    INCISION_TYPE_VALUES,
    OPERATION_APPLICABILITY_POLICY,
    OPERATION_TIME_WINDOW_POLICY,
    OperationApplicabilityPolicy,
    OperationChecker,
    OperationTimeWindowPolicy,
    check_operation,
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

VIEWS = ("HIS_手术视图",)
SECRET = "operation-test-secret"


def _record(**overrides):
    """一条最小病例记录（默认：有手术记录、切口类型合法、时间序正常）。"""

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
        "operation": [
            {
                "name": "剖腹探查术",
                "code": "54.25",
                "time": "2026-01-20",
                "incision_type": "污染切口",
            }
        ],
    }
    base.update(overrides)
    return CaseRecord(**base)


def _check(record, **kwargs):
    return check_operation(record, source_views=VIEWS, **kwargs)


# ---------------------------------------------------------------------------
# 值域抄写纪律（附录 A.2.1 原文 4 值）
# ---------------------------------------------------------------------------


def test_incision_type_domain_is_verbatim_from_appendix_a21() -> None:
    """附录 A.2.1 原文是 4 值，中间那个用**全角减号**。"""

    assert INCISION_TYPE_VALUES == ("清洁切口", "清洁－污染切口", "污染切口", "感染切口")
    assert "－" in INCISION_TYPE_VALUES[1], "清洁－污染切口 里的分隔符必须是全角减号 U+FF0D"
    assert "-" not in INCISION_TYPE_VALUES[1], "半角连字符不是附录 A.2.1 的写法"


def test_hyphen_variant_is_out_of_domain() -> None:
    """院内回报单写成半角连字符时算越界（口径没声明归一化，不替检验科改写）。"""

    verdict = _check(
        _record(
            operation=[
                {
                    "name": "剖腹探查术",
                    "code": "54.25",
                    "time": "2026-01-20",
                    "incision_type": "清洁-污染切口",
                }
            ]
        )
    )
    assert verdict.verdict == VERDICT_CONFLICT, verdict.detail
    assert "清洁-污染切口" in "｜".join(verdict.conflict_detail)


# ---------------------------------------------------------------------------
# 路径一：齐备
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("incision_type", INCISION_TYPE_VALUES)
def test_complete_when_incision_type_in_domain(incision_type: str) -> None:
    """附录 A.2.1 的 4 个取值逐个都判齐备。"""

    verdict = _check(
        _record(
            operation=[
                {
                    "name": "剖腹探查术",
                    "code": "54.25",
                    "time": "2026-01-20",
                    "incision_type": incision_type,
                }
            ]
        )
    )
    assert verdict.verdict == VERDICT_COMPLETE, verdict.detail
    assert verdict.element == "手术"
    assert "附录 A.2.1" in verdict.basis_ref
    assert verdict.source_views == VIEWS
    assert verdict.duration_ms >= 0
    assert verdict.verdict in VERDICT_VALUES


# ---------------------------------------------------------------------------
# 路径二：缺失
# ---------------------------------------------------------------------------


def test_missing_when_operation_present_but_incision_type_empty() -> None:
    """有手术记录但切口类型为空 → 报缺「切口类型」（可执行动作是退回补录）。"""

    verdict = _check(
        _record(
            operation=[
                {
                    "name": "全髋关节置换术",
                    "code": "81.54",
                    "time": "2026-01-20",
                    "incision_type": "",
                }
            ]
        )
    )
    assert verdict.verdict == VERDICT_MISSING, verdict.detail
    assert verdict.expected_missing_elements == (INCISION_TYPE_MISSING_LABEL,)
    assert "附录 A.2.1" in verdict.basis_ref


def test_missing_reports_all_entries_without_incision_type() -> None:
    """多条手术里有一条缺切口类型 → 仍判缺失（不静默忽略那一条）。"""

    verdict = _check(
        _record(
            operation=[
                {
                    "name": "剖腹探查术",
                    "code": "54.25",
                    "time": "2026-01-20",
                    "incision_type": "污染切口",
                },
                {
                    "name": "剖腹探查术",
                    "code": "54.25",
                    "time": "2026-01-22",
                    "incision_type": "",
                },
            ]
        )
    )
    assert verdict.verdict == VERDICT_MISSING, verdict.detail
    assert verdict.expected_missing_elements == (INCISION_TYPE_MISSING_LABEL,)


# ---------------------------------------------------------------------------
# 路径三：冲突（取值越界）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["Ⅱ类切口", "Ⅲ类切口", "深部切口", "其他"])
def test_conflict_when_incision_type_out_of_domain(value: str) -> None:
    """越出 4 值域 → 冲突，并列出实际取值与允许值域（不替院感科归类）。"""

    verdict = _check(
        _record(
            operation=[
                {
                    "name": "剖腹探查术",
                    "code": "54.25",
                    "time": "2026-01-20",
                    "incision_type": value,
                }
            ]
        )
    )
    assert verdict.verdict == VERDICT_CONFLICT, verdict.detail
    joined = "｜".join(verdict.conflict_detail)
    assert f"切口类型实际取值: {value}" in joined
    assert "附录 A.2.1 允许值域" in joined
    for allowed in INCISION_TYPE_VALUES:
        assert allowed in joined
    assert "附录 A.2.1" in verdict.basis_ref


def test_conflict_lists_every_out_of_domain_value() -> None:
    """多条手术都越界时逐条列出，不只报第一条。"""

    verdict = _check(
        _record(
            operation=[
                {"name": "甲", "time": "2026-01-20", "incision_type": "Ⅱ类切口"},
                {"name": "乙", "time": "2026-01-21", "incision_type": "深部切口"},
            ]
        )
    )
    assert verdict.verdict == VERDICT_CONFLICT, verdict.detail
    joined = "｜".join(verdict.conflict_detail)
    assert "Ⅱ类切口" in joined
    assert "深部切口" in joined


# ---------------------------------------------------------------------------
# 路径四：不可判定（来源 / 主键 / 跨科室）
# ---------------------------------------------------------------------------


def test_undetermined_when_source_not_retrieved() -> None:
    """手术来源未取到（``None``）→ 不可判定，**不判缺失**。"""

    verdict = _check(_record(operation=None))
    assert verdict.verdict == VERDICT_UNDETERMINED, verdict.detail
    assert "未取到" in verdict.detail
    assert verdict.expected_missing_elements == ()


def test_undetermined_when_inpatient_times_invalid() -> None:
    """住院次数非法 → 主键派生不出来 → 拒判挂起（附录 A.1）。"""

    verdict = _check(_record(inpatient_times=0, inpatient_times_raw="0"))
    assert verdict.verdict == VERDICT_UNDETERMINED, verdict.detail
    assert "附录 A.1" in verdict.basis_ref


def test_undetermined_when_operation_entries_are_cross_dept() -> None:
    """要素分散跨科室 → 不可判（不跨科室借用，附录 A.3.5）。"""

    verdict = _check(
        _record(
            operation=[
                {
                    "name": "剖腹探查术",
                    "time": "2026-01-20",
                    "incision_type": "污染切口",
                    "dept": "0901",
                }
            ]
        )
    )
    assert verdict.verdict == VERDICT_UNDETERMINED, verdict.detail
    assert "跨科室" in verdict.detail


# ---------------------------------------------------------------------------
# 路径五：适用性（无手术 ≠ 缺手术）
# ---------------------------------------------------------------------------


def test_empty_operation_is_undetermined_when_policy_undeclared() -> None:
    """口径未声明 → 空集合判不可判定（**不是** missing）。"""

    assert OPERATION_APPLICABILITY_POLICY is None, "本轮院内口径尚未声明手术要素适用性"
    verdict = _check(_record(operation=[]))
    assert verdict.verdict == VERDICT_UNDETERMINED, verdict.detail
    assert verdict.verdict != VERDICT_MISSING
    assert verdict.expected_missing_elements == ()
    assert "适用" in verdict.detail


def test_empty_operation_is_complete_when_policy_declares_no_operation() -> None:
    """口径声明「空集合 = 该次住院无手术」→ 要素不适用，判齐备（不判缺失）。"""

    policy = OperationApplicabilityPolicy(
        policy_id="R1-OPERATION-APPLICABILITY-HOSPITAL",
        empty_view_means_no_operation=True,
        note="（院内口径已确认）",
    )
    verdict = _check(_record(operation=[]), applicability_policy=policy)
    assert verdict.verdict == VERDICT_COMPLETE, verdict.detail
    assert verdict.verdict != VERDICT_MISSING
    assert verdict.expected_missing_elements == ()
    assert policy.policy_id in verdict.rule_id


def test_empty_operation_is_undetermined_when_policy_declares_not_equal() -> None:
    """口径声明「空集合不等于无手术」→ 仍然不可判读。"""

    policy = OperationApplicabilityPolicy(
        policy_id="R1-OPERATION-APPLICABILITY-PARTIAL",
        empty_view_means_no_operation=False,
    )
    verdict = _check(_record(operation=[]), applicability_policy=policy)
    assert verdict.verdict == VERDICT_UNDETERMINED, verdict.detail
    assert verdict.verdict != VERDICT_MISSING


# ---------------------------------------------------------------------------
# 路径六：手术时间与感染日期的先后关系
# ---------------------------------------------------------------------------


def test_time_order_not_checked_when_policy_undeclared() -> None:
    """口径未声明 → 时间序算子不触发（基准都定不下来，不猜）。"""

    assert OPERATION_TIME_WINDOW_POLICY is None, "本轮院内口径尚未声明感染日期基准与允许窗"
    verdict = _check(
        _record(
            culture_send_date=dt.date(2026, 1, 10),
            operation=[
                {
                    "name": "剖腹探查术",
                    "time": "2026-03-04",
                    "incision_type": "污染切口",
                }
            ],
        )
    )
    assert verdict.verdict == VERDICT_COMPLETE, verdict.detail


def test_time_order_conflict_when_surgery_after_infection_date() -> None:
    """口径声明后：手术时间晚于感染日期 → 冲突（方向矛盾）。"""

    policy = OperationTimeWindowPolicy(
        policy_id="R1-OPERATION-TIME-ORDER-HOSPITAL",
        infection_date_basis="送检日期",
        max_days_before_infection=30,
    )
    verdict = _check(
        _record(
            culture_send_date=dt.date(2026, 1, 10),
            operation=[
                {
                    "name": "剖腹探查术",
                    "time": "2026-03-04",
                    "incision_type": "污染切口",
                }
            ],
        ),
        time_window_policy=policy,
    )
    assert verdict.verdict == VERDICT_CONFLICT, verdict.detail
    joined = "｜".join(verdict.conflict_detail)
    assert "2026-03-04" in joined and "2026-01-10" in joined


def test_time_order_conflict_when_surgery_too_long_before_infection_date() -> None:
    """手术时间早于感染日期超过允许天数 → 冲突。"""

    policy = OperationTimeWindowPolicy(
        policy_id="R1-OPERATION-TIME-ORDER-HOSPITAL",
        infection_date_basis="送检日期",
        max_days_before_infection=30,
    )
    verdict = _check(
        _record(
            culture_send_date=dt.date(2026, 3, 1),
            operation=[
                {
                    "name": "剖腹探查术",
                    "time": "2026-01-02",
                    "incision_type": "污染切口",
                }
            ],
        ),
        time_window_policy=policy,
    )
    assert verdict.verdict == VERDICT_CONFLICT, verdict.detail
    assert "超出口径允许的 30 日" in "｜".join(verdict.conflict_detail)


def test_time_order_complete_when_inside_declared_window() -> None:
    """手术时间落在允许窗内 → 不判（齐备）。"""

    policy = OperationTimeWindowPolicy(
        policy_id="R1-OPERATION-TIME-ORDER-HOSPITAL",
        infection_date_basis="送检日期",
        max_days_before_infection=30,
    )
    verdict = _check(
        _record(
            culture_send_date=dt.date(2026, 2, 1),
            operation=[
                {
                    "name": "剖腹探查术",
                    "time": "2026-01-20",
                    "incision_type": "污染切口",
                }
            ],
        ),
        time_window_policy=policy,
    )
    assert verdict.verdict == VERDICT_COMPLETE, verdict.detail


def test_time_order_undetermined_when_window_not_declared() -> None:
    """只声明了基准、允许窗未声明 → 越窗方向不明时判不可判定（不猜一个窗）。"""

    policy = OperationTimeWindowPolicy(
        policy_id="R1-OPERATION-TIME-ORDER-BASIS-ONLY",
        infection_date_basis="送检日期",
        max_days_before_infection=None,
    )
    verdict = _check(
        _record(
            culture_send_date=dt.date(2026, 1, 10),
            operation=[
                {
                    "name": "剖腹探查术",
                    "time": "2026-03-04",
                    "incision_type": "污染切口",
                }
            ],
        ),
        time_window_policy=policy,
    )
    assert verdict.verdict == VERDICT_UNDETERMINED, verdict.detail
    assert "尚未声明允许的提前天数" in verdict.detail


def test_time_order_undetermined_when_surgery_time_unparsable() -> None:
    """手术时间无法解析 → 时间序核不了 → 不可判定（口径已声明时）。"""

    policy = OperationTimeWindowPolicy(
        policy_id="R1-OPERATION-TIME-ORDER-HOSPITAL",
        infection_date_basis="送检日期",
        max_days_before_infection=30,
    )
    verdict = _check(
        _record(
            culture_send_date=dt.date(2026, 2, 1),
            operation=[
                {
                    "name": "剖腹探查术",
                    "time": "2026年02月",
                    "incision_type": "污染切口",
                }
            ],
        ),
        time_window_policy=policy,
    )
    assert verdict.verdict == VERDICT_UNDETERMINED, verdict.detail
    assert "无法解析" in verdict.detail


def test_time_order_basis_must_be_known() -> None:
    """感染日期基准必须是已登记的基准（声明非法直接报错，不静默生效）。"""

    with pytest.raises(ValueError):
        OperationTimeWindowPolicy(
            policy_id="R1-OPERATION-TIME-ORDER-BAD",
            infection_date_basis="采集日",
        )
    assert "送检日期" in INFECTION_DATE_BASIS_FIELDS
    assert "回报时间" in INFECTION_DATE_BASIS_FIELDS


def test_time_order_uses_report_time_basis_when_declared() -> None:
    """口径可以把「回报时间」声明为感染日期基准（换基准不改代码）。"""

    policy = OperationTimeWindowPolicy(
        policy_id="R1-OPERATION-TIME-ORDER-REPORT",
        infection_date_basis="回报时间",
        max_days_before_infection=30,
    )
    record = _record(
        culture_send_date=dt.date(2026, 2, 1),
        culture_report_time=dt.datetime(2026, 2, 5, 10, 15),
        operation=[
            {
                "name": "剖腹探查术",
                "time": "2026-02-01",
                "incision_type": "污染切口",
            }
        ],
    )
    verdict = _check(record, time_window_policy=policy)
    assert verdict.verdict == VERDICT_COMPLETE, verdict.detail


# ---------------------------------------------------------------------------
# 纪律：结论三字段 + 脱敏 + 注册表一致
# ---------------------------------------------------------------------------


def test_every_verdict_carries_the_three_mandatory_fields() -> None:
    """每条结论都带依据条款号 / 来源清单 / 耗时——半条结论不算结论。"""

    cases = [
        _record(),
        _record(operation=[]),
        _record(operation=None),
        _record(
            operation=[{"name": "甲", "time": "2026-01-20", "incision_type": "Ⅱ类切口"}]
        ),
        _record(
            operation=[{"name": "甲", "time": "2026-01-20", "incision_type": ""}]
        ),
    ]
    for record in cases:
        verdict = _check(record)
        assert verdict.basis_ref, verdict
        assert "@" in verdict.basis_ref, "依据条款号必须带口径版本"
        assert verdict.source_views, verdict
        assert verdict.duration_ms >= 0, verdict
        assert verdict.element == "手术"
        assert verdict.verdict in VERDICT_VALUES


def test_verdicts_do_not_leak_pii() -> None:
    """结论里不得出现姓名 / 床号 / 身份证。"""

    verdict = _check(_record())
    blob = "｜".join(
        [verdict.detail, verdict.case_key, "｜".join(verdict.conflict_detail)]
    )
    for token in ("姓名", "床号", "身份证"):
        assert token not in blob


def test_registry_path_matches_direct_call() -> None:
    """经注册表跑与直接调用结果一致（同一口径只有一处实现）。"""

    from infection_scan.checkers.registry import REGISTRY

    checker = REGISTRY.get("手术")
    assert isinstance(checker, OperationChecker)
    assert checker.name == "operation-element"
    assert set(checker.inputs) == {"operation"}
    assert checker.source_views == ("HIS_手术视图",)
    assert "附录 A.2.1" in checker.basis_ref

    record = _record()
    direct = _check(record)
    via_registry = checker.check(record)
    assert via_registry.verdict == direct.verdict
    assert via_registry.basis_ref == direct.basis_ref


# ---------------------------------------------------------------------------
# 端到端：文件投递路 → 手术导出进到结论里
# ---------------------------------------------------------------------------


def test_file_delivery_route_carries_incision_type_into_the_verdict(tmp_path) -> None:
    """HIS 侧丢的手术导出（文件投递路）→ 切口类型必须进到结论里。

    这条用例守的是**三路口径一致**：切口类型这条判定算子不能只在只读视图路
    生效——检验科 / HIS 侧走文件投递时也得判得出来。
    """

    from fixtures.conformance_sample import build_file_delivery
    from infection_scan.config import Config
    from infection_scan.ingest.file_adapter import FileAdapter

    inbox = build_file_delivery(tmp_path / "inbox")
    result = FileAdapter(Config(case_key_secret=SECRET), inbox_dir=inbox).read()
    assert result.issues == [], result.issues

    judged = 0
    for record in result.records:
        operations = record.operation or []
        if not operations:
            continue
        verdict = _check(record)
        judged += 1
        assert verdict.basis_ref, verdict
        assert verdict.source_views, verdict
        assert verdict.verdict in VERDICT_VALUES
        if verdict.verdict == VERDICT_MISSING:
            assert verdict.expected_missing_elements == (INCISION_TYPE_MISSING_LABEL,)
    assert judged > 0, "投递目录里应至少有一条带手术记录的病例"
