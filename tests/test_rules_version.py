"""版本化院内口径规则表 + 口径版本进幂等键。

**这一层钉三件事**（都是「院内细则写在规则表里，而不是写在代码里」的必要条件）：

1. **口径升版后旧幂等键不得误命中** —— 幂等键 = ``case_key|period|rule_version``；
   口径从 v2 升到 v3，同一条病例在 v3 下**不算已上报**，会重新产出候选。
   这是「口径升版 → 历史结论重筛」能落地的前提（升版影响分析见 id 31）。
2. **带「待院方确认」标记的条目不参与正式判定** —— WS/T 312 没规定、院内还没定
   的细则，正式判定路径直接跳过，只在界面提示「口径待确认」，不替院方认领事实。
3. **表达式非法时判不可判定，而不是当齐备** —— 口径表达式走受限求值器；被拒
   （import / 未定义名 / 未注册函数 / 结果非布尔）时该规则落 ``undetermined``
   并记稳定错误码，**不静默当齐备**。

另附规则表**构造期校验**：版本为空 / 规则 id 重复 / 生效期格式非法 / 失效期早于
生效期 / 结论映射取值非法 —— 表建不起来就不让它进正式判定。
"""

from __future__ import annotations

import datetime as dt
import json

import pytest

from infection_scan.checkers.rule_spec import (
    RULE_R13_CULTURE_CORE_EXPR,
    RULE_R14_CULTURE_SUSCEPTIBILITY_EXPR,
    RULE_R17_OPERATION_RECORD_EXPR,
    RULE_R19_HOUSE_TEMPERATURE_WINDOW,
    RuleSpec,
    basis_of,
)
from infection_scan.checkers.rule_table import (
    IDEMPOTENCY_KEY_SEPARATOR,
    RULE_TABLE,
    RuleTable,
    RuleTableError,
    apply_rule_table,
    build_expression_context,
    evaluate_rule_expression,
    find_matching_idempotency_key,
    idempotency_key,
    is_already_reported,
    split_idempotency_key,
)
from infection_scan.checkers.verdict import (
    RULE_VERSION,
    VERDICT_COMPLETE,
    VERDICT_MISSING,
    VERDICT_UNDETERMINED,
)

PERIOD = "2026-02"
CASE_KEY = "04e0a31d4d408a55#1"
VIEWS = ("LIS_培养视图", "HIS_诊断视图", "HIS_手术视图", "HIS_抗菌药物医嘱视图", "护理_体温视图")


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
        "operation": [{"name": "胸腔穿刺", "code": "31.1", "time": "2026-02-02"}],
        "antibiotic_order": [
            {"name": "头孢曲松", "start": "2026-02-01", "stop": None, "status": "已开未停"}
        ],
        "temperature": [{"time": "2026-02-01T08:00:00", "value": 38.6}],
        "source_views": VIEWS,
    }
    base.update(overrides)
    return CaseRecord(**base)


# ---------------------------------------------------------------------------
# 一、幂等键：口径版本进键
# ---------------------------------------------------------------------------


class Test幂等键带口径版本:
    def test_键格式为三段(self):
        key = idempotency_key(CASE_KEY, PERIOD, "v2")
        assert key == f"{CASE_KEY}{IDEMPOTENCY_KEY_SEPARATOR}{PERIOD}{IDEMPOTENCY_KEY_SEPARATOR}v2"
        assert len(key.split(IDEMPOTENCY_KEY_SEPARATOR)) == 3

    def test_拆回三段(self):
        key = idempotency_key(CASE_KEY, PERIOD, "v2")
        assert split_idempotency_key(key) == (CASE_KEY, PERIOD, "v2")

    def test_拆分非三段报错(self):
        with pytest.raises(RuleTableError) as excinfo:
            split_idempotency_key("case|period")
        assert excinfo.value.code == "IDEMPOTENCY_KEY_MALFORMED"

    def test_段内含分隔符报错(self):
        with pytest.raises(RuleTableError) as excinfo:
            idempotency_key("case|with|sep", PERIOD, "v2")
        assert excinfo.value.code == "IDEMPOTENCY_KEY_INVALID"

    @pytest.mark.parametrize("field", ["case_key", "period", "rule_version"])
    def test_任一段为空报错(self, field):
        kwargs = {"case_key": CASE_KEY, "period": PERIOD, "rule_version": "v2"}
        kwargs[field] = ""
        with pytest.raises(RuleTableError) as excinfo:
            idempotency_key(**kwargs)
        assert excinfo.value.code == "IDEMPOTENCY_KEY_INVALID"

    def test_现行表的键带现行版本(self):
        assert RULE_TABLE.idempotency_key(CASE_KEY, PERIOD).endswith(f"|{RULE_VERSION}")


# ---------------------------------------------------------------------------
# 二、口径升版后旧幂等键不得误命中
# ---------------------------------------------------------------------------


class Test口径升版与幂等键:
    def test_升版后键变化(self):
        old_key = RULE_TABLE.idempotency_key(CASE_KEY, PERIOD)
        new_table = RULE_TABLE.with_version("v3")
        new_key = new_table.idempotency_key(CASE_KEY, PERIOD)
        assert old_key != new_key
        assert new_key.endswith("|v3")

    def test_升版后旧键不误命中(self):
        """台账里有 v2 的键，v3 口径下这条病例**不算已上报** → 会重新产出候选。"""

        old_key = RULE_TABLE.idempotency_key(CASE_KEY, PERIOD)
        new_table = RULE_TABLE.with_version("v3")
        assert new_table.is_already_reported(CASE_KEY, PERIOD, [old_key]) is False
        assert find_matching_idempotency_key(
            CASE_KEY, PERIOD, [old_key], rule_version="v3"
        ) is None

    def test_同口径旧键照常命中(self):
        key = RULE_TABLE.idempotency_key(CASE_KEY, PERIOD)
        assert RULE_TABLE.is_already_reported(CASE_KEY, PERIOD, [key]) is True
        assert is_already_reported(CASE_KEY, PERIOD, [key], rule_version=RULE_VERSION) is True

    def test_升版不动旧表(self):
        """升版不覆盖旧表 —— 影响分析要拿新旧两版做差集。"""

        new_table = RULE_TABLE.with_version("v3")
        assert RULE_TABLE.version == RULE_VERSION
        assert new_table.version == "v3"
        assert len(RULE_TABLE.rules) == len(new_table.rules)

    def test_升版后各条目口径版本同步(self):
        new_table = RULE_TABLE.with_version("v3")
        assert all(rule.rule_version == "v3" for rule in new_table.rules)
        assert basis_of(new_table.rule("R13-CULTURE-CORE-EXPR")).endswith("@v3")

    def test_升版可替换条目(self):
        replaced = RuleSpec(
            rule_id="R13-CULTURE-CORE-EXPR",
            element="培养",
            operator="替换后的算子",
            basis_ref="WS/T 312—2023 附录 A.2.2",
            rule_version="v3",
            title="替换后的条目",
        )
        new_table = RULE_TABLE.with_version("v3", replace_rules=[replaced])
        assert new_table.rule("R13-CULTURE-CORE-EXPR").operator == "替换后的算子"
        assert len(new_table.rules) == len(RULE_TABLE.rules)

    def test_升版可新增条目(self):
        added = RuleSpec(
            rule_id="R23-HOUSE-NEW",
            element="体温",
            operator="新增条目",
            basis_ref="WS/T 312—2023 附录 A.2.2",
            rule_version="v3",
            title="新增条目",
        )
        new_table = RULE_TABLE.with_version("v3", replace_rules=[added])
        assert len(new_table.rules) == len(RULE_TABLE.rules) + 1
        assert new_table.rule("R23-HOUSE-NEW").title == "新增条目"

    def test_升版到空版本报错(self):
        with pytest.raises(RuleTableError) as excinfo:
            RULE_TABLE.with_version("")
        assert excinfo.value.code == "RULE_TABLE_VERSION_EMPTY"


# ---------------------------------------------------------------------------
# 三、待院方确认的条目不参与正式判定
# ---------------------------------------------------------------------------


class Test待确认条目:
    def test_待确认条目被标出来(self):
        pending_ids = [rule.rule_id for rule in RULE_TABLE.pending_rules()]
        assert "R19-HOUSE-TEMPERATURE-WINDOW" in pending_ids
        assert "R22-HOUSE-REPORT-SCOPE" in pending_ids

    def test_待确认条目不参与正式判定(self):
        official_ids = [rule.rule_id for rule in RULE_TABLE.official_expression_rules()]
        pending_ids = [rule.rule_id for rule in RULE_TABLE.pending_rules()]
        assert not set(official_ids) & set(pending_ids)

    def test_正式判定不产出待确认条目(self):
        application = apply_rule_table(_record(), RULE_TABLE)
        evaluated_ids = [item.rule_id for item in application.evaluations]
        pending_ids = [rule.rule_id for rule in RULE_TABLE.pending_rules()]
        assert not set(evaluated_ids) & set(pending_ids)

    def test_待确认条目单独求值落不可判定(self):
        result = evaluate_rule_expression(RULE_R19_HOUSE_TEMPERATURE_WINDOW, _record())
        assert result.status == "skipped_pending"
        assert result.verdict == VERDICT_UNDETERMINED
        assert result.error_code == "RULE_NOT_CONFIRMED"
        assert "待院感科确认" in result.detail

    def test_待确认条目出现在界面提示里(self):
        application = apply_rule_table(_record(), RULE_TABLE)
        notices = application.notices()
        assert any("口径待院感科确认" in text for text in notices)
        assert any("R19-HOUSE-TEMPERATURE-WINDOW" in text for text in notices)

    def test_待确认条目表里标着状态(self):
        spec = RULE_TABLE.as_spec()
        statuses = {row["rule_id"]: row["status"] for row in spec["rules"]}
        assert statuses["R19-HOUSE-TEMPERATURE-WINDOW"] == "待院感科确认"
        assert statuses["R13-CULTURE-CORE-EXPR"] == "现行"
        assert "R19-HOUSE-TEMPERATURE-WINDOW" in spec["pending_rule_ids"]


# ---------------------------------------------------------------------------
# 四、表达式非法 → 判不可判定（不当齐备）
# ---------------------------------------------------------------------------


def _expr_rule(expression: str, rule_id: str = "R-TEST-EXPR"):
    return RuleSpec(
        rule_id=rule_id,
        element="培养",
        operator="测试用表达式口径",
        basis_ref="WS/T 312—2023 附录 A.2.2",
        rule_version=RULE_VERSION,
        title="测试用表达式口径",
        expression=expression,
    )


class Test表达式非法判不可判定:
    @pytest.mark.parametrize(
        "expression,expected_code",
        [
            ("import os", "SANDBOX_IMPORT_FORBIDDEN"),
            ("__import__('os')", "SANDBOX_FUNCTION_NOT_REGISTERED"),
            ("present(不存在的字段)", "SANDBOX_NAME_UNDEFINED"),
            ("open('/etc/passwd')", "SANDBOX_FUNCTION_NOT_REGISTERED"),
            ("present(specimen_type) + 1", "SANDBOX_RESULT_NOT_BOOL"),
        ],
    )
    def test_非法表达式落不可判定(self, expression, expected_code):
        result = evaluate_rule_expression(_expr_rule(expression), _record())
        assert result.status == "rejected"
        assert result.verdict == VERDICT_UNDETERMINED
        assert result.error_code == "RULE_EXPRESSION_REJECTED"
        assert expected_code in result.detail

    def test_空表达式报错码明确(self):
        result = evaluate_rule_expression(_expr_rule(""), _record())
        assert result.status == "rejected"
        assert result.verdict == VERDICT_UNDETERMINED
        assert result.error_code == "RULE_EXPRESSION_EMPTY"

    def test_被拒不静默落齐备(self):
        """被拒的表达式绝不能变成 complete —— 宁可拒判，不猜。"""

        result = evaluate_rule_expression(_expr_rule("import os"), _record())
        assert result.verdict != VERDICT_COMPLETE
        assert result.verdict == VERDICT_UNDETERMINED

    def test_一条被拒不拖累其余条目(self):
        table = RuleTable(
            version="v2",
            rules=(
                _expr_rule("import os", "R-BAD-EXPR"),
                _expr_rule("present(specimen_type)", "R-OK-EXPR"),
            ),
        )
        application = apply_rule_table(_record(), table)
        by_id = {item.rule_id: item for item in application.evaluations}
        assert by_id["R-BAD-EXPR"].verdict == VERDICT_UNDETERMINED
        assert by_id["R-OK-EXPR"].verdict == VERDICT_COMPLETE


# ---------------------------------------------------------------------------
# 五、表达式口径的结论落点（与现行口径 v2 一致）
# ---------------------------------------------------------------------------


class Test表达式口径落点:
    def test_培养核心齐备判齐备(self):
        result = evaluate_rule_expression(RULE_R13_CULTURE_CORE_EXPR, _record())
        assert result.status == "evaluated"
        assert result.verdict == VERDICT_COMPLETE
        assert result.basis_ref.endswith(f"@{RULE_VERSION}")
        assert result.source_views == VIEWS
        assert result.duration_ms >= 0

    def test_培养核心缺项判缺失(self):
        record = _record(specimen_type="")
        result = evaluate_rule_expression(RULE_R13_CULTURE_CORE_EXPR, record)
        assert result.verdict == VERDICT_MISSING
        assert result.missing_elements == ("培养",)

    def test_药敏未回报判不可判定而非缺失(self):
        """现行口径 v2：药敏未回报 ≠ 阴性 → 不可判定，不判要素缺失。"""

        record = _record(susceptibility=[])
        result = evaluate_rule_expression(RULE_R14_CULTURE_SUSCEPTIBILITY_EXPR, record)
        assert result.verdict == VERDICT_UNDETERMINED
        assert result.verdict != VERDICT_MISSING
        assert "不判要素缺失" in result.detail

    def test_手术记录未取到判不可判定(self):
        record = _record(operation=[])
        result = evaluate_rule_expression(RULE_R17_OPERATION_RECORD_EXPR, record)
        assert result.verdict == VERDICT_UNDETERMINED

    def test_六条表达式口径在真实语料上都能求值(self):
        """首批表达式口径不得有「一跑就报错」的条目。"""

        application = apply_rule_table(_record(), RULE_TABLE)
        assert len(application.evaluations) == 6
        for item in application.evaluations:
            assert item.status == "evaluated", item.rule_id
            assert item.verdict in (
                VERDICT_COMPLETE,
                VERDICT_MISSING,
                VERDICT_UNDETERMINED,
            )


# ---------------------------------------------------------------------------
# 六、生效期过滤
# ---------------------------------------------------------------------------


class Test生效期:
    def _windowed(self, start: str, end: str = ""):
        return RuleSpec(
            rule_id="R-WINDOWED",
            element="培养",
            operator="带生效期的条目",
            basis_ref="WS/T 312—2023 附录 A.2.2",
            rule_version="v2",
            title="带生效期的条目",
            effective_from=start,
            effective_to=end,
            expression="present(specimen_type)",
        )

    def test_生效期内条目生效(self):
        table = RuleTable(version="v2", rules=(self._windowed("2026-01-01"),))
        assert len(table.active_rules("2026-05-01")) == 1

    def test_未到生效期不生效(self):
        table = RuleTable(version="v2", rules=(self._windowed("2026-06-01"),))
        assert table.active_rules("2026-05-01") == ()

    def test_已过失效期不生效(self):
        table = RuleTable(version="v2", rules=(self._windowed("2026-01-01", "2026-03-31"),))
        assert table.active_rules("2026-05-01") == ()
        assert len(table.active_rules("2026-02-01")) == 1

    def test_未到生效期单独求值记跳过(self):
        result = evaluate_rule_expression(self._windowed("2026-06-01"), _record(), as_of="2026-05-01")
        assert result.status == "skipped_inactive"
        assert result.error_code == "RULE_NOT_ACTIVE"
        assert result.verdict == VERDICT_UNDETERMINED


# ---------------------------------------------------------------------------
# 七、规则表构造期校验（表建不起来就不让进正式判定）
# ---------------------------------------------------------------------------


class Test规则表构造期校验:
    def test_版本为空报错(self):
        with pytest.raises(RuleTableError) as excinfo:
            RuleTable(version="", rules=())
        assert excinfo.value.code == "RULE_TABLE_VERSION_EMPTY"

    def test_规则标识重复报错(self):
        rule = RuleSpec(
            rule_id="R-DUP",
            element="培养",
            operator="算子",
            basis_ref="WS/T 312—2023 附录 A.2.2",
            rule_version="v2",
            title="重复条目",
        )
        with pytest.raises(RuleTableError) as excinfo:
            RuleTable(version="v2", rules=(rule, rule))
        assert excinfo.value.code == "RULE_TABLE_DUPLICATE_RULE_ID"

    @pytest.mark.parametrize("field", ["effective_from", "effective_to"])
    def test_生效期格式非法报错(self, field):
        kwargs = {
            "rule_id": "R-BAD-DATE",
            "element": "培养",
            "operator": "算子",
            "basis_ref": "WS/T 312—2023 附录 A.2.2",
            "rule_version": "v2",
            "title": "日期非法条目",
            field: "2026/01/01",
        }
        with pytest.raises(RuleTableError) as excinfo:
            RuleTable(version="v2", rules=(RuleSpec(**kwargs),))
        assert excinfo.value.code == "RULE_TABLE_INVALID_WINDOW"

    def test_失效期早于生效期报错(self):
        with pytest.raises(RuleTableError) as excinfo:
            RuleTable(
                version="v2",
                rules=(
                    RuleSpec(
                        rule_id="R-REV",
                        element="培养",
                        operator="算子",
                        basis_ref="WS/T 312—2023 附录 A.2.2",
                        rule_version="v2",
                        title="窗口反了",
                        effective_from="2026-05-01",
                        effective_to="2026-01-01",
                    ),
                ),
            )
        assert excinfo.value.code == "RULE_TABLE_WINDOW_REVERSED"

    def test_结论映射取值非法报错(self):
        with pytest.raises(RuleTableError) as excinfo:
            RuleTable(
                version="v2",
                rules=(
                    RuleSpec(
                        rule_id="R-BAD-MAP",
                        element="培养",
                        operator="算子",
                        basis_ref="WS/T 312—2023 附录 A.2.2",
                        rule_version="v2",
                        title="映射非法",
                        expression="present(specimen_type)",
                        false_verdict="差不多",
                    ),
                ),
            )
        assert excinfo.value.code == "RULE_TABLE_INVALID_VERDICT_MAPPING"

    def test_取不存在的规则报错(self):
        with pytest.raises(RuleTableError):
            RULE_TABLE.rule("R-NOT-EXIST")


# ---------------------------------------------------------------------------
# 八、机读导出与上下文
# ---------------------------------------------------------------------------


class Test机读导出:
    def test_导出可落JSON(self):
        spec = RULE_TABLE.as_spec()
        text = json.dumps(spec, ensure_ascii=False)
        assert json.loads(text)["version"] == RULE_VERSION
        assert len(spec["rules"]) == len(RULE_TABLE.rules)

    def test_导出含幂等键口径版本(self):
        spec = RULE_TABLE.as_spec()
        assert spec["version"] == RULE_VERSION
        assert all("basis_with_version" in row for row in spec["rules"])

    def test_上下文变量名与统一结构字段一致(self):
        context = build_expression_context(_record())
        assert context["case_key"] == CASE_KEY
        assert context["specimen_type"] == "痰液"
        assert isinstance(context["susceptibility"], list)
        assert context["culture_send_date"] == dt.date(2026, 2, 1)

    def test_上下文不含可识别明细(self):
        context = build_expression_context(_record())
        for key in ("name", "bed_no", "id_card", "inpatient_no"):
            assert key not in context
