"""漏报候选的幂等差异比对（``diff/reconcile.py``）测试。

这一层是本产品的主价值所在：**本院有病原学回报、但没上报**的病例要被找出来，
而且每条候选都要能点回「缺哪个要素 / 跟哪条口径冲突 / 依据 WS/T 312 哪一节 /
读了哪几张表」。

本文件覆盖四条硬纪律：

1. **已上报的不重复产出候选**，新回报产出候选；
2. **幂等键含口径版本** —— 口径升版后旧键不误命中，按新口径重新产出候选并
   标注「口径变更后重筛」；
3. **冲突优先于缺失** —— 候选结论冲突时不叠加缺失标签（一候选只挂一个标签）；
4. **候选去重** —— 同 (病例主键, 监测月份, 口径版本) 只产一条候选，多标本按
   标本行并列、候选级只计一次。

另含：与源产品「登记工具时拒绝重名 + 逐个点名」的对照测试。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from infection_scan.checkers.verdict import (
    VERDICT_COMPLETE,
    VERDICT_CONFLICT,
    VERDICT_MISSING,
    VERDICT_UNDETERMINED,
    build_verdict,
)
from infection_scan.diff.reconcile import (
    RESCREEN_LABEL,
    InMemoryReportedLedger,
    ReconcileError,
    ReconcileItem,
    ReportedEntry,
    load_reported_ledger,
    reconcile,
    save_candidates,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SOURCE_SRC_DIR = PROJECT_ROOT.parent / "github_ref" / "smolagents" / "src"

CASE_KEY = "04e0a31d4d408a55#1"
OTHER_CASE_KEY = "9ae5a776899a8ffa#2"
PERIOD = "2026-02"
RULE_V2 = "v2"
RULE_V3 = "v3"

CANDIDATE_BASIS = "WS/T 312—2023 附录 A.2@v2"
CULTURE_BASIS = "WS/T 312—2023 附录 A.2.2@v2"
VIEWS = ("LIS_培养视图", "HIS_诊断视图", "护理_体温视图")


def _verdict(
    value: str,
    *,
    case_key: str = CASE_KEY,
    element: str = "候选",
    basis_ref: str = CANDIDATE_BASIS,
    views: tuple[str, ...] = VIEWS,
    missing: tuple[str, ...] = (),
    conflict: tuple[str, ...] = (),
    detail: str = "",
) -> object:
    """造一条候选级结论（走 ``build_verdict``，三字段齐备）。"""

    return build_verdict(
        case_key=case_key,
        element=element,
        verdict=value,
        basis_ref=basis_ref,
        source_views=views,
        duration_ms=1.5,
        detail=detail,
        missing=missing,
        conflict=conflict,
    )


def _item(
    *,
    case_key: str = CASE_KEY,
    specimen_no: str = "<SPECIMEN_NO_0001>",
    pathogen_name: str = "铜绿假单胞菌",
    value: str = VERDICT_COMPLETE,
    missing: tuple[str, ...] = (),
    conflict: tuple[str, ...] = (),
    basis_ref: str = CANDIDATE_BASIS,
    views: tuple[str, ...] = VIEWS,
    dept_code: str = "0301",
    dept_name: str = "呼吸内科",
) -> ReconcileItem:
    return ReconcileItem(
        case_key=case_key,
        specimen_no=specimen_no,
        pathogen_name=pathogen_name,
        verdict=_verdict(
            value,
            case_key=case_key,
            basis_ref=basis_ref,
            views=views,
            missing=missing,
            conflict=conflict,
        ),
        dept_code=dept_code,
        dept_name=dept_name,
    )


def _ledger(*entries: ReportedEntry) -> InMemoryReportedLedger:
    return InMemoryReportedLedger(entries)


def _reported(
    case_key: str = CASE_KEY,
    period: str = PERIOD,
    rule_version: str = RULE_V2,
    receipt: str = "RCPT-0001",
) -> ReportedEntry:
    return ReportedEntry.from_idempotency_key(
        f"{case_key}|{period}|{rule_version}", receipt=receipt, reported_at="2026-02-05 09:00"
    )


# ---------------------------------------------------------------------------
# 一、已上报不重复产出候选 / 新回报产出候选
# ---------------------------------------------------------------------------


class Test与已上报台账比对:
    def test_已上报样本不重复产出候选(self):
        ledger = _ledger(_reported())

        result = reconcile([_item()], ledger, period=PERIOD, rule_version=RULE_V2)

        assert result.candidate_count == 0
        assert result.already_reported == (f"{CASE_KEY}|{PERIOD}|{RULE_V2}",)
        assert result.candidates == ()

    def test_新回报产出候选(self):
        ledger = _ledger()  # 台账为空

        result = reconcile([_item()], ledger, period=PERIOD, rule_version=RULE_V2)

        assert result.candidate_count == 1
        candidate = result.candidates[0]
        assert candidate.case_key == CASE_KEY
        assert candidate.idempotency_key == f"{CASE_KEY}|{PERIOD}|{RULE_V2}"
        assert candidate.period == PERIOD
        assert candidate.rule_version == RULE_V2

    def test_已上报别例不影响本例(self):
        ledger = _ledger(_reported(case_key=OTHER_CASE_KEY))

        result = reconcile([_item()], ledger, period=PERIOD, rule_version=RULE_V2)

        assert result.candidate_count == 1
        assert result.already_reported == ()

    def test_已上报按精确幂等键匹配_不做宽松匹配(self):
        """台账里是另一个监测月份的同病例 → 本月这条仍要产候选。"""

        ledger = _ledger(_reported(period="2026-01"))

        result = reconcile([_item()], ledger, period=PERIOD, rule_version=RULE_V2)

        assert result.candidate_count == 1

    def test_候选标签只有一个(self):
        result = reconcile([_item()], _ledger(), period=PERIOD, rule_version=RULE_V2)

        candidate = result.candidates[0]
        assert candidate.labels == (candidate.verdict,)
        assert len(candidate.labels) == 1


# ---------------------------------------------------------------------------
# 二、幂等键含口径版本 → 口径变更后重筛
# ---------------------------------------------------------------------------


class Test口径变更后重筛:
    def test_口径升版后不误判为已上报(self):
        """台账里按 v2 报过，当前口径 v3 → 重新产出候选并标注重筛。"""

        ledger = _ledger(_reported(rule_version=RULE_V2))

        result = reconcile([_item()], ledger, period=PERIOD, rule_version=RULE_V3)

        assert result.candidate_count == 1
        candidate = result.candidates[0]
        assert candidate.rescreened is True
        assert candidate.previous_rule_versions == (RULE_V2,)
        assert RESCREEN_LABEL in candidate.detail
        assert result.rescreened == (candidate.idempotency_key,)
        assert result.already_reported == ()

    def test_同口径下仍然判为已上报(self):
        """对照组：口径没变 → 旧键照常命中，不产候选。"""

        ledger = _ledger(_reported(rule_version=RULE_V2))

        result = reconcile([_item()], ledger, period=PERIOD, rule_version=RULE_V2)

        assert result.candidate_count == 0
        assert result.rescreened == ()

    def test_重筛候选的幂等键是新口径(self):
        ledger = _ledger(_reported(rule_version=RULE_V2))

        result = reconcile([_item()], ledger, period=PERIOD, rule_version=RULE_V3)

        assert result.candidates[0].idempotency_key == f"{CASE_KEY}|{PERIOD}|{RULE_V3}"

    def test_台账里有多个历史口径版本都记下来(self):
        ledger = _ledger(_reported(rule_version=RULE_V2), _reported(rule_version="v1"))

        result = reconcile([_item()], ledger, period=PERIOD, rule_version=RULE_V3)

        assert set(result.candidates[0].previous_rule_versions) == {RULE_V2, "v1"}


# ---------------------------------------------------------------------------
# 三、冲突优先于缺失：候选只挂一个标签
# ---------------------------------------------------------------------------


class Test冲突优先于缺失:
    def test_冲突结论不叠加缺失标签(self):
        items = [
            _item(
                specimen_no="<SPECIMEN_NO_0001>",
                pathogen_name="铜绿假单胞菌",
                value=VERDICT_MISSING,
                missing=("送检日期",),
            ),
            _item(
                specimen_no="<SPECIMEN_NO_0002>",
                pathogen_name="肺炎克雷伯菌",
                value=VERDICT_CONFLICT,
                conflict=("体温值 38.4℃ 与 37.8℃ 不一致",),
            ),
        ]

        result = reconcile(items, _ledger(), period=PERIOD, rule_version=RULE_V2)

        candidate = result.candidates[0]
        assert candidate.verdict == VERDICT_CONFLICT
        assert candidate.missing_elements == ()
        assert candidate.conflict_items == ("体温值 38.4℃ 与 37.8℃ 不一致",)
        assert candidate.labels == (VERDICT_CONFLICT,)

    def test_只有缺失时标签是缺失且列明缺什么(self):
        items = [_item(value=VERDICT_MISSING, missing=("送检日期", "病原体名称"))]

        result = reconcile(items, _ledger(), period=PERIOD, rule_version=RULE_V2)

        candidate = result.candidates[0]
        assert candidate.verdict == VERDICT_MISSING
        assert candidate.missing_elements == ("送检日期", "病原体名称")
        assert candidate.conflict_items == ()
        assert candidate.labels == (VERDICT_MISSING,)

    def test_标签计数不重复(self):
        """一条候选挂一个标签 → 按标签分组统计时这一例只被数一次。"""

        items = [
            _item(value=VERDICT_MISSING, missing=("送检日期",)),
            _item(
                specimen_no="<SPECIMEN_NO_0002>",
                pathogen_name="肺炎克雷伯菌",
                value=VERDICT_CONFLICT,
                conflict=("取值越界",),
            ),
        ]

        result = reconcile(items, _ledger(), period=PERIOD, rule_version=RULE_V2)

        labels = result.labels()
        assert sum(labels.values()) == result.candidate_count
        assert labels == {VERDICT_CONFLICT: 1}


# ---------------------------------------------------------------------------
# 四、候选去重：多标本同病例只计一次
# ---------------------------------------------------------------------------


class Test候选去重:
    def test_多标本同病例候选级只计一次(self):
        items = [
            _item(specimen_no="<SPECIMEN_NO_0001>", pathogen_name="铜绿假单胞菌"),
            _item(specimen_no="<SPECIMEN_NO_0002>", pathogen_name="肺炎克雷伯菌"),
        ]

        result = reconcile(items, _ledger(), period=PERIOD, rule_version=RULE_V2)

        assert result.candidate_count == 1
        candidate = result.candidates[0]
        assert len(candidate.specimen_rows) == 2
        assert [row.specimen_no for row in candidate.specimen_rows] == [
            "<SPECIMEN_NO_0001>",
            "<SPECIMEN_NO_0002>",
        ]

    def test_同标本重复投递只留一条标本行并记名(self):
        items = [
            _item(specimen_no="<SPECIMEN_NO_0001>", pathogen_name="铜绿假单胞菌"),
            _item(specimen_no="<SPECIMEN_NO_0001>", pathogen_name="铜绿假单胞菌"),
        ]

        result = reconcile(items, _ledger(), period=PERIOD, rule_version=RULE_V2)

        assert result.candidate_count == 1
        candidate = result.candidates[0]
        assert len(candidate.specimen_rows) == 1
        assert candidate.duplicate_specimens == ("<SPECIMEN_NO_0001>",)
        assert result.duplicates_dropped == ("<SPECIMEN_NO_0001>",)

    def test_同标本不同病原体不算重复(self):
        items = [
            _item(specimen_no="<SPECIMEN_NO_0001>", pathogen_name="铜绿假单胞菌"),
            _item(specimen_no="<SPECIMEN_NO_0001>", pathogen_name="肺炎克雷伯菌"),
        ]

        result = reconcile(items, _ledger(), period=PERIOD, rule_version=RULE_V2)

        assert len(result.candidates[0].specimen_rows) == 2
        assert result.duplicates_dropped == ()

    def test_同病例不同监测月份是两条候选(self):
        ledger = _ledger()

        first = reconcile([_item()], ledger, period="2026-02", rule_version=RULE_V2)
        second = reconcile([_item()], ledger, period="2026-03", rule_version=RULE_V2)

        assert first.candidate_count == 1
        assert second.candidate_count == 1
        assert first.candidates[0].idempotency_key != second.candidates[0].idempotency_key


# ---------------------------------------------------------------------------
# 五、候选必带证据
# ---------------------------------------------------------------------------


class Test候选证据:
    def test_证据四件套齐备(self):
        items = [
            _item(
                value=VERDICT_MISSING,
                missing=("送检日期",),
                basis_ref=CULTURE_BASIS,
                views=("LIS_培养视图", "HIS_诊断视图"),
            )
        ]

        result = reconcile(items, _ledger(), period=PERIOD, rule_version=RULE_V2)

        candidate = result.candidates[0]
        # 缺哪个要素
        assert candidate.missing_elements == ("送检日期",)
        # 跟哪条口径冲突（本例无冲突 → 空清单，但字段在）
        assert candidate.conflict_items == ()
        # 依据 WS/T 312 哪一节
        assert candidate.basis_ref == CULTURE_BASIS
        assert "WS/T 312" in candidate.basis_ref
        # 读了哪几张表
        assert candidate.source_views == ("LIS_培养视图", "HIS_诊断视图")

    def test_冲突候选带差集内容(self):
        items = [_item(value=VERDICT_CONFLICT, conflict=("切口类型越界：Ⅱ类切口",))]

        result = reconcile(items, _ledger(), period=PERIOD, rule_version=RULE_V2)

        assert result.candidates[0].conflict_items == ("切口类型越界：Ⅱ类切口",)

    def test_候选载荷不含可识别明细(self):
        result = reconcile([_item()], _ledger(), period=PERIOD, rule_version=RULE_V2)

        payload = json.dumps(result.candidates[0].as_payload(), ensure_ascii=False)
        for banned in ("姓名", "床号", "身份证", "住院号"):
            assert banned not in payload
        # 病例主键是 HMAC 派生串，不是原始住院号
        assert result.candidates[0].case_key.startswith("04e0a31d4d408a55")

    def test_候选行可落盘(self):
        result = reconcile([_item()], _ledger(), period=PERIOD, rule_version=RULE_V2)

        row = result.candidates[0].as_row()

        assert row["case_key"] == CASE_KEY
        assert row["idempotency_key"] == f"{CASE_KEY}|{PERIOD}|{RULE_V2}"
        assert row["label"] == VERDICT_COMPLETE
        assert row["rescreened"] == "否"


# ---------------------------------------------------------------------------
# 六、错误路径
# ---------------------------------------------------------------------------


class Test错误路径:
    def test_监测月份为空(self):
        with pytest.raises(ReconcileError) as excinfo:
            reconcile([_item()], _ledger(), period="", rule_version=RULE_V2)
        assert excinfo.value.code == "RECONCILE_PERIOD_INVALID"

    def test_口径版本为空(self):
        with pytest.raises(ReconcileError) as excinfo:
            reconcile([_item()], _ledger(), period=PERIOD, rule_version="")
        assert excinfo.value.code == "RECONCILE_RULE_VERSION_INVALID"

    def test_条目缺病例主键(self):
        with pytest.raises(ReconcileError) as excinfo:
            reconcile(
                [_item(case_key="")], _ledger(), period=PERIOD, rule_version=RULE_V2
            )
        assert excinfo.value.code == "RECONCILE_ITEM_INVALID"

    def test_结论取值非法(self):
        item = ReconcileItem(
            case_key=CASE_KEY,
            specimen_no="<SPECIMEN_NO_0001>",
            pathogen_name="铜绿假单胞菌",
            verdict=_verdict(VERDICT_COMPLETE),
        )
        object.__setattr__(item.verdict, "verdict", "齐备")

        with pytest.raises(ReconcileError) as excinfo:
            reconcile([item], _ledger(), period=PERIOD, rule_version=RULE_V2)
        assert excinfo.value.code == "RECONCILE_VERDICT_INVALID"

    def test_台账幂等键格式非法(self):
        with pytest.raises(ReconcileError) as excinfo:
            ReportedEntry.from_idempotency_key("不是三段")
        assert excinfo.value.code == "RECONCILE_LEDGER_KEY_INVALID"

    def test_台账文件行不可解析时点名行号(self, tmp_path):
        path = tmp_path / "ledger.jsonl"
        path.write_text(
            json.dumps({"idempotency_key": f"{CASE_KEY}|{PERIOD}|{RULE_V2}"})
            + "\n"
            + "{不是合法 JSON}\n",
            encoding="utf-8",
        )

        with pytest.raises(ReconcileError) as excinfo:
            load_reported_ledger(path)
        assert excinfo.value.code == "RECONCILE_LEDGER_ROW_INVALID"
        assert "第 2 行" in str(excinfo.value)

    def test_台账文件缺幂等键(self, tmp_path):
        path = tmp_path / "ledger.jsonl"
        path.write_text(json.dumps({"receipt": "R1"}) + "\n", encoding="utf-8")

        with pytest.raises(ReconcileError) as excinfo:
            load_reported_ledger(path)
        assert excinfo.value.code == "RECONCILE_LEDGER_ROW_INVALID"

    def test_台账文件不存在(self, tmp_path):
        with pytest.raises(ReconcileError) as excinfo:
            load_reported_ledger(tmp_path / "没有这个文件.jsonl")
        assert excinfo.value.code == "RECONCILE_LEDGER_ROW_INVALID"


# ---------------------------------------------------------------------------
# 七、台账读取
# ---------------------------------------------------------------------------


class Test台账读取:
    def test_从文件读入台账(self, tmp_path):
        path = tmp_path / "ledger.jsonl"
        path.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "idempotency_key": f"{CASE_KEY}|{PERIOD}|{RULE_V2}",
                            "receipt": "RCPT-1",
                            "reported_at": "2026-02-05 09:00",
                        }
                    ),
                    "",
                    json.dumps(
                        {"idempotency_key": f"{OTHER_CASE_KEY}|{PERIOD}|{RULE_V2}"}
                    ),
                ]
            ),
            encoding="utf-8",
        )

        ledger = load_reported_ledger(path)

        assert len(ledger) == 2
        assert ledger.find(CASE_KEY, PERIOD, RULE_V2) is not None
        assert ledger.find(OTHER_CASE_KEY, PERIOD, RULE_V2).receipt == ""

    def test_台账重复投送只留一条并记名(self):
        ledger = InMemoryReportedLedger()
        assert ledger.add(_reported()) is True
        assert ledger.add(_reported()) is False

        assert len(ledger) == 1
        assert ledger.duplicate_keys == (f"{CASE_KEY}|{PERIOD}|{RULE_V2}",)

    def test_台账能列出同病例同月份的历史口径版本(self):
        ledger = _ledger(_reported(rule_version=RULE_V2), _reported(rule_version="v1"))

        assert set(ledger.versions_for(CASE_KEY, PERIOD)) == {RULE_V2, "v1"}


# ---------------------------------------------------------------------------
# 八、落库：幂等键唯一索引兜底
# ---------------------------------------------------------------------------


class Test落库:
    def test_候选落库后候选表条数正确(self, tmp_path):
        from infection_scan.chain.persist import ChainStore

        store = ChainStore(tmp_path / "state.db")
        try:
            result = reconcile([_item()], _ledger(), period=PERIOD, rule_version=RULE_V2)

            created, reused = save_candidates(store, result)

            assert (created, reused) == (1, 0)
            assert store.candidate_count() == 1
        finally:
            store.close()

    def test_重复落库不新增候选(self, tmp_path):
        from infection_scan.chain.persist import ChainStore

        store = ChainStore(tmp_path / "state.db")
        try:
            result = reconcile([_item()], _ledger(), period=PERIOD, rule_version=RULE_V2)
            save_candidates(store, result)
            created, reused = save_candidates(store, result)

            assert (created, reused) == (0, 1)
            assert store.candidate_count() == 1
        finally:
            store.close()


# ---------------------------------------------------------------------------
# 九、对照测试：源产品的「重名逐个点名」
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def source_agents():
    """载入源产品的多步执行模块（只读参考；不可用时跳过对照测试）。"""

    if str(SOURCE_SRC_DIR) not in sys.path:
        sys.path.insert(0, str(SOURCE_SRC_DIR))
    try:
        import smolagents.agents as module
    except Exception as exc:  # pragma: no cover - 参考代码不在场时跳过
        pytest.skip(f"源产品参考代码不可用（{exc}），跳过对照测试")
    return module


class _Probe:
    """源校验方法只用到 ``self.name``，给个占位即可。"""

    name = ""


class Test与源产品对照:
    def test_共享语义_重复项逐个点名(self, source_agents):
        """源产品登记工具遇重名 → 抛错并把重名逐个列出；本轮去重后逐个记名。

        共享语义：**重复项在进入下游前被挡下，且重复项被逐个点名**。
        """

        tool_a = type("Tool", (object,), {"name": "培养回报读取"})()
        tool_b = type("Tool", (object,), {"name": "培养回报读取"})()

        with pytest.raises(ValueError) as excinfo:
            source_agents.MultiStepAgent._validate_tools_and_managed_agents(
                _Probe(), [tool_a, tool_b], None
            )
        source_message = str(excinfo.value)
        assert "duplicate names" in source_message
        assert source_message.count("培养回报读取") == 2  # 逐个点名

        ledger = InMemoryReportedLedger()
        ledger.add(_reported())
        ledger.add(_reported())

        # 本轮：去重后继续，重复的键逐个记名
        assert len(ledger) == 1
        assert ledger.duplicate_keys == (f"{CASE_KEY}|{PERIOD}|{RULE_V2}",)

    def test_差异项_源抛错本轮去重后继续(self, source_agents):
        """有意改写：源产品遇重复名整个 agent 起不来；院内一批回报不该因此崩。"""

        tool_a = type("Tool", (object,), {"name": "重复名"})()
        tool_b = type("Tool", (object,), {"name": "重复名"})()

        with pytest.raises(ValueError):
            source_agents.MultiStepAgent._validate_tools_and_managed_agents(
                _Probe(), [tool_a, tool_b], None
            )

        # 本轮同一批里有重复投递 → 照样产出候选（去重后继续）
        items = [
            _item(specimen_no="<SPECIMEN_NO_0001>"),
            _item(specimen_no="<SPECIMEN_NO_0001>"),
        ]
        result = reconcile(items, _ledger(), period=PERIOD, rule_version=RULE_V2)

        assert result.candidate_count == 1
        assert result.duplicates_dropped == ("<SPECIMEN_NO_0001>",)
