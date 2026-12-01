"""上报台账视图 + 监测周报导出：接口字段齐全性、导出一致性、脱敏与响应式四档。

对应任务 id 46 的验收要求：

1. **台账只列已确认 / 已上报** —— 它们是漏报率与发病例次率的分子分母；
   草稿 / 退回补录 / 已驳回 / 已撤回列进去会让人误以为也进了分母；
2. **周报接口字段齐全** —— 漏报率 + 发病(例次)率 + 已确认例次数 +
   科室感染谱 + 逐例回放入口 + 所用口径版本（R9 · WS/T 312—2023 §5.6）；
3. **导出内容与接口一致** —— 下载到的 CSV / HTML 与接口返回逐条对得上，
   且与落盘件（``WeeklyReport.write_csv``）**逐字节一致**；
4. **导出件脱敏** —— 导出前过同一份 PII 黑名单（任务 id 43 的扫描器），
   命中就**不发出**；
5. **响应式四档** —— 1440 / 1024 / 768 / 390 的折叠规则落到真实内容上，
   窄屏折掉的列**值不丢**（折进行详情）；
6. **无障碍** —— 整页可键盘操作、表格行可聚焦、焦点态齐备、数字列等宽。

这些断言是**静态检查 + 接口对拍**，不依赖浏览器；真实渲染由
``scripts/capture_main_screen.py`` 采集到 ``docs/screenshots/``。
"""

from __future__ import annotations

import csv
import io
import re
import socket
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Sequence

import pytest
from fastapi.testclient import TestClient

from infection_scan.audit import load_denylist, scan_text
from infection_scan.checkers.verdict import RULE_VERSION
from infection_scan.events import EventHub
from infection_scan.server import InfectionScanService, create_app
from infection_scan.store import open_store

PROJECT_ROOT = Path(__file__).resolve().parents[1]
STATIC = PROJECT_ROOT / "web" / "static"
INDEX_HTML = STATIC / "index.html"
APP_CSS = STATIC / "app.css"
APP_JS = STATIC / "app.js"

PERIOD = "2026-02"

#: 脱敏形态的病例主键（HMAC 派生 + 住院次数）—— 台账只接受这种形态。
CONFIRMED_KEY = "9ae5a776899a8ffa#1"
REPORTED_KEY = "04e0a31d4d408a55#1"
DRAFT_KEY = "1f2e3d4c5b6a7988#2"

#: 候选表的列（表头顺序）—— 响应式折叠按这套列名算。
CANDIDATE_COLUMNS = (
    "col-key",
    "col-num",
    "col-dept",
    "col-gap",
    "col-verdict",
    "col-basis",
    "col-status",
    "col-action",
)

#: 台账表的列（表头顺序）。
LEDGER_COLUMNS = (
    "ledger-col-key",
    "ledger-col-dept",
    "ledger-col-verdict",
    "ledger-col-basis",
    "ledger-col-operator",
    "ledger-col-time",
    "ledger-col-receipt",
    "ledger-col-status",
)


def _media_blocks(css: str, breakpoint: int) -> list[str]:
    """某断点下的**全部**媒体查询块（同一断点可能写好几段）。"""

    blocks: list[str] = []
    pattern = re.compile(rf"@media\s*\(max-width:\s*{breakpoint}px\)\s*\{{")
    for match in pattern.finditer(css):
        depth = 1
        index = match.end()
        while index < len(css) and depth:
            if css[index] == "{":
                depth += 1
            elif css[index] == "}":
                depth -= 1
            index += 1
        blocks.append(css[match.end() : index - 1])
    return blocks


def _hidden_columns(css: str, columns: Sequence[str], width: int) -> set[str]:
    """某档宽度下**实际被折叠**的列。

    媒体查询是**逐级叠加**的：390 上生效的是 1200 / 1024 / 768 / 390
    四段规则的叠加结果。只看 390 那一段会漏掉在 768 段就已经折掉的列 ——
    那样断言出来的「390 只剩三列」是假的。
    """

    hidden: set[str] = set()
    for breakpoint in (1200, 1024, 768, 390):
        if width > breakpoint:
            continue
        for block in _media_blocks(css, breakpoint):
            for column in columns:
                if re.search(rf"\.{column}\b[^{{]*\{{[^}}]*display:\s*none", block):
                    hidden.add(column)
    return hidden


@pytest.fixture(scope="module")
def html() -> str:
    assert INDEX_HTML.is_file(), f"缺少主屏页：{INDEX_HTML}"
    return INDEX_HTML.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def css() -> str:
    assert APP_CSS.is_file(), f"缺少主屏样式：{APP_CSS}"
    return APP_CSS.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def js() -> str:
    assert APP_JS.is_file(), f"缺少主屏脚本：{APP_JS}"
    return APP_JS.read_text(encoding="utf-8")


@pytest.fixture()
def service(tmp_path) -> InfectionScanService:
    """带台账数据的业务层（已确认 1 条 + 已上报 1 条 + 草稿 1 条）。"""

    store = open_store(tmp_path / "report-view.sqlite3")
    store.save_candidate(
        {
            "case_key": CONFIRMED_KEY,
            "period": PERIOD,
            "dept_code": "0301",
            "dept_name": "呼吸内科",
            "rule_version": RULE_VERSION,
            "idempotency_key": f"{CONFIRMED_KEY}|{PERIOD}|{RULE_VERSION}",
            "verdict": "complete",
            "basis_ref": "WS/T 312—2023 附录 A.2.2@v2",
            "status": "confirmed",
            "confirmed_by": "院感监测员-A",
            "confirmed_at": "2026-02-10 09:20:00",
        }
    )
    store.save_candidate(
        {
            "case_key": REPORTED_KEY,
            "period": PERIOD,
            "dept_code": "0302",
            "dept_name": "重症医学科",
            "rule_version": RULE_VERSION,
            "idempotency_key": f"{REPORTED_KEY}|{PERIOD}|{RULE_VERSION}",
            "verdict": "missing",
            "basis_ref": "WS/T 312—2023 附录 A.2.1@v2",
            "status": "reported",
            "confirmed_by": "院感监测员-B",
            "confirmed_at": "2026-02-11 10:05:00",
            "reported_by": "院感监测员-B",
            "reported_at": "2026-02-11 10:06:00",
            "receipt": "RCPT-2026-0001",
        }
    )
    store.save_candidate(
        {
            "case_key": DRAFT_KEY,
            "period": PERIOD,
            "dept_code": "0303",
            "dept_name": "神经外科",
            "rule_version": RULE_VERSION,
            "idempotency_key": f"{DRAFT_KEY}|{PERIOD}|{RULE_VERSION}",
            "verdict": "undetermined",
            "basis_ref": "WS/T 312—2023 附录 A.2.2@v2",
            "status": "draft",
        }
    )
    return InfectionScanService(store, hub=EventHub(buffer_size=16))


@pytest.fixture()
def client(service: InfectionScanService) -> TestClient:
    app = create_app(service=service)
    with TestClient(app) as test_client:
        yield test_client


# ---------------------------------------------------------------------------
# 1. 台账：只列已确认 / 已上报
# ---------------------------------------------------------------------------


def test_ledger_lists_only_confirmed_and_reported(client: TestClient) -> None:
    """台账只列已确认 + 已上报（漏报率的分子分母只取这两态）。"""

    body = client.get("/api/ledger", params={"period": PERIOD}).json()
    assert body["ok"] is True
    keys = [item["case_key"] for item in body["items"]]
    assert keys == [CONFIRMED_KEY, REPORTED_KEY]
    assert DRAFT_KEY not in keys, "草稿不是监测事实，不该进台账"
    assert body["total"] == 2
    assert body["statuses"] == ["confirmed", "reported"]


def test_ledger_row_carries_every_required_column(client: TestClient) -> None:
    """台账一行要带齐任务要求的列：确认人 / 确认时刻 / 回执号 / 依据条款号。"""

    items = client.get("/api/ledger", params={"period": PERIOD}).json()["items"]
    confirmed = next(item for item in items if item["case_key"] == CONFIRMED_KEY)
    reported = next(item for item in items if item["case_key"] == REPORTED_KEY)
    for field in (
        "case_key",
        "dept_name",
        "dept_code",
        "verdict",
        "basis_ref",
        "confirmed_by",
        "confirmed_at",
        "receipt",
        "status",
        "rule_version",
        "period",
    ):
        assert field in confirmed, f"台账行缺 {field}"
    assert confirmed["confirmed_by"] == "院感监测员-A"
    assert confirmed["confirmed_at"] == "2026-02-10 09:20:00"
    assert reported["receipt"] == "RCPT-2026-0001"
    assert reported["status"] == "reported"


def test_ledger_filters_by_month(client: TestClient) -> None:
    """按监测月份分区切换：换一个月份就换一批记录。"""

    empty = client.get("/api/ledger", params={"period": "2026-03"}).json()
    assert empty["items"] == []
    assert empty["warnings"], "空分区要说明，别让界面显示成「查不到」"
    assert empty["periods"], "月份下拉要能拿到台账里实际出现过的月份"
    assert PERIOD in empty["periods"]


def test_ledger_never_leaks_pii(client: TestClient) -> None:
    """台账行里不得出现姓名 / 床号 / 身份证等可识别明细。"""

    body = client.get("/api/ledger").text
    for token in ("姓名", "床号", "身份证", "patient_name", "bed_no"):
        assert token not in body, f"台账接口泄出了 {token}"


# ---------------------------------------------------------------------------
# 2. 周报接口：字段齐全（R9 · WS/T 312—2023 §5.6）
# ---------------------------------------------------------------------------


def test_report_payload_has_all_required_sections(client: TestClient) -> None:
    """周报结构：漏报率 + 发病例次率 + 已确认例次数 + 科室感染谱 + 逐例入口 + 口径版本。"""

    body = client.get("/api/report", params={"period": PERIOD}).json()
    assert body["ok"] is True
    report = body["report"]
    for field in (
        "period",
        "rule_version",
        "underreport_rate",
        "incidence_rate",
        "confirmed_case_count",
        "confirmed_episode_count",
        "reported_case_count",
        "reported_episode_count",
        "dept_spectrum",
        "case_rows",
        "partitions",
        "basis_refs",
    ):
        assert field in report, f"周报缺 {field}"

    assert report["period"] == PERIOD
    assert report["rule_version"] == RULE_VERSION
    assert report["confirmed_episode_count"] == 2
    assert report["reported_episode_count"] == 1
    assert report["basis_refs"]["underreport_rate"], "漏报率要带依据条款号"


def test_report_rates_carry_basis_and_counts(client: TestClient) -> None:
    """两个比率都带依据条款号与分子分母；分母为 0 时写「不适用」而不是 0。"""

    report = client.get("/api/report", params={"period": PERIOD}).json()["report"]
    underreport = report["underreport_rate"]
    assert underreport["basis_ref"] == "WS/T 312—2023 §6.2.2"
    assert underreport["status"] == "ok"
    assert underreport["denominator"] == "2"
    assert underreport["numerator"] == "1"

    incidence = report["incidence_rate"]
    assert incidence["basis_ref"], "发病(例次)率也要带依据条款号"
    # 没接住院视图统计 → 分母取不到 → 判「不适用」，**不写成 0.00%**
    assert incidence["status"] == "undetermined_rate"
    assert incidence["value"] == ""


def test_report_dept_spectrum_and_case_rows(client: TestClient) -> None:
    """科室感染谱与逐例回放入口都要有，且逐例行带可复制的回放命令。"""

    report = client.get("/api/report", params={"period": PERIOD}).json()["report"]
    spectrum = report["dept_spectrum"]
    assert len(spectrum) == 2
    assert {row["dept_name"] for row in spectrum} == {"呼吸内科", "重症医学科"}

    case_rows = report["case_rows"]
    assert len(case_rows) == 2
    for row in case_rows:
        assert row["replay_command"].startswith("python -m infection_scan.cli replay")
        assert row["case_key"]
    # 逐例回放入口只收已确认例次
    assert DRAFT_KEY not in [row["case_key"] for row in case_rows]


def test_report_missing_required_field_refuses_to_publish(client: TestClient) -> None:
    """必备字段缺任一 → **不出稿**（缺漏报率的周报会被当成「本期没有漏报」）。"""

    from infection_scan.diff.report import ReportError, WeeklyReport

    report = WeeklyReport(period=PERIOD, confirmed_episode_count=1)
    assert report.missing_required_fields() == ("underreport_rate",)
    with pytest.raises(ReportError) as excinfo:
        report.validate_required_fields()
    assert excinfo.value.code == "REPORT_FIELD_MISSING"


def test_report_rejects_mixed_rule_version(client: TestClient) -> None:
    """本月口径版本混用 → 拒绝出稿（不挑一版凑数）。"""

    client.app.state.service.store.save_candidate(
        {
            "case_key": "aabbccddeeff0011#1",
            "period": PERIOD,
            "dept_code": "0301",
            "dept_name": "呼吸内科",
            "rule_version": "v1",
            "idempotency_key": f"aabbccddeeff0011#1|{PERIOD}|v1",
            "verdict": "complete",
            "basis_ref": "WS/T 312—2023 附录 A.2.2@v1",
            "status": "confirmed",
        }
    )
    response = client.get("/api/report", params={"period": PERIOD})
    assert response.status_code == 409
    body = response.json()
    assert body["error_code"] == "REPORT_MIXED_RULE_VERSION"
    assert body["hint"], "错态要给院方可执行的动作"


def test_report_rejects_invalid_period(client: TestClient) -> None:
    """监测月份格式非法 → 400 + 稳定错误码（不静默取当前月）。"""

    response = client.get("/api/report", params={"period": "2026年2月"})
    assert response.status_code == 400
    assert response.json()["error_code"] == "REPORT_PERIOD_INVALID"


# ---------------------------------------------------------------------------
# 3. 导出：内容与接口一致 + 与落盘件逐字节一致
# ---------------------------------------------------------------------------


def test_export_csv_matches_report_payload(client: TestClient) -> None:
    """导出的 CSV 逐行对得上接口里的逐例清单。"""

    report = client.get("/api/report", params={"period": PERIOD}).json()["report"]
    response = client.get("/api/report/export.csv", params={"period": PERIOD})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert "weekly-report-2026-02.csv" in response.headers["content-disposition"]

    text = response.content.decode("utf-8-sig")
    rows = list(csv.DictReader(io.StringIO(text)))
    assert len(rows) == len(report["case_rows"])
    for row, expected in zip(rows, report["case_rows"]):
        assert row["case_key"] == expected["case_key"]
        assert row["dept_name"] == expected["dept_name"]
        assert row["status"] == expected["status"]
        assert row["receipt"] == expected["receipt"]
        assert row["replay_command"] == expected["replay_command"]


def test_export_csv_is_byte_identical_to_the_file_on_disk(client: TestClient, tmp_path) -> None:
    """下载到的字节与落盘件**逐字节一致** —— 两条路交出同一份东西。"""

    from infection_scan.diff.report import build_weekly_report
    from infection_scan.diff.metrics import case_from_row

    service = client.app.state.service
    rows = service.store.list_candidates(period=PERIOD)
    report = build_weekly_report(
        [case_from_row(row) for row in rows],
        period=PERIOD,
        rule_version=RULE_VERSION,
    )
    on_disk = tmp_path / "weekly-report.csv"
    report.write_csv(on_disk)

    downloaded = client.get("/api/report/export.csv", params={"period": PERIOD}).content
    assert downloaded == on_disk.read_bytes(), "导出接口与落盘件的字节不一致"


def test_export_html_is_byte_identical_to_the_file_on_disk(client: TestClient, tmp_path) -> None:
    """HTML 导出同理：与落盘的周报 HTML 逐字节一致。"""

    from infection_scan.diff.metrics import case_from_row
    from infection_scan.diff.report import build_weekly_report

    service = client.app.state.service
    rows = service.store.list_candidates(period=PERIOD)
    report = build_weekly_report(
        [case_from_row(row) for row in rows],
        period=PERIOD,
        rule_version=RULE_VERSION,
    )
    on_disk = tmp_path / "weekly-report.html"
    report.write_html(on_disk)

    downloaded = client.get("/api/report/export.html", params={"period": PERIOD}).content
    assert downloaded == on_disk.read_bytes()
    assert b"2026-02" in downloaded


def test_export_html_carries_the_required_numbers(client: TestClient) -> None:
    """导出的周报 HTML 里带漏报率与已确认例次数（R9 必备字段）。"""

    text = client.get("/api/report/export.html", params={"period": PERIOD}).text
    assert "漏报率" in text
    assert "已确认例次数" in text
    assert "WS/T 312—2023" in text
    assert "§6.2.2" in text


# ---------------------------------------------------------------------------
# 4. 导出脱敏：与任务 id 43 的扫描器共用同一份黑名单
# ---------------------------------------------------------------------------


def test_exported_files_pass_the_shared_pii_scanner(client: TestClient) -> None:
    """导出件用同一份黑名单复扫 → 0 命中。"""

    denylist = load_denylist()
    csv_text = client.get("/api/report/export.csv", params={"period": PERIOD}).text
    html_text = client.get("/api/report/export.html", params={"period": PERIOD}).text

    findings = scan_text(csv_text, denylist, file="export.csv", suffix=".csv")
    findings += scan_text(html_text, denylist, file="export.html", suffix=".html")
    assert findings == [], f"导出件命中 PII：{[f.message for f in findings[:3]]}"


def test_export_is_blocked_when_pii_is_present(client: TestClient) -> None:
    """台账里混进可识别明细时，导出**不发出**（报稳定错误码）。"""

    service = client.app.state.service
    # 绕过脱敏纪律直接塞一条带姓名的载荷 —— 导出扫描必须把它拦下来
    service.store._write(
        lambda conn: conn.execute(
            "UPDATE candidates SET dept_name = ? WHERE case_key = ?",
            ("张三 110101199003078515", CONFIRMED_KEY),
        )
    )
    response = client.get("/api/report/export.csv", params={"period": PERIOD})
    assert response.status_code == 409
    body = response.json()
    assert body["error_code"] == "REPORT_EXPORT_PII_BLOCKED"
    assert "拦截" in body["message"]


def test_export_rejects_unknown_format(client: TestClient) -> None:
    """导出格式非法 → 400（不猜格式、不落一个自己发明的文件）。"""

    from infection_scan.server import ServiceError

    service = client.app.state.service
    with pytest.raises(ServiceError) as excinfo:
        service.export_report(period=PERIOD, fmt="pdf")
    assert excinfo.value.code == "SERVER_INVALID_REQUEST"


# ---------------------------------------------------------------------------
# 5. 响应式四档：折叠规则落到真实内容上
# ---------------------------------------------------------------------------


def test_responsive_four_tiers_are_declared(css: str) -> None:
    """四档断点齐备：1440（默认）/ 1024 / 768 / 390。"""

    for width in ("1200", "1024", "768", "390"):
        assert f"@media (max-width: {width}px)" in css, f"缺 {width} 档断点"


def test_narrow_tiers_fold_columns_into_the_row_detail(css: str, js: str) -> None:
    """窄屏折掉的列**值不丢**：折进行详情，行可展开。

    * 768 折掉候选表的科室 / 缺口要素、台账的依据条款号 / 确认人 / 回执号；
    * 390 只留 病例键 / 判定结论 / 状态 三列；
    * 详情行由脚本生成（``buildDetailRow``），行可展开。
    """

    assert ".ledger-col-basis" in css and ".ledger-col-operator" in css
    assert "function buildDetailRow(" in js, "缺详情行构造"
    assert "function buildExpandToggle(" in js, "缺展开按钮"
    assert 'row.setAttribute("aria-expanded"' in js, "行上没有 aria-expanded"
    assert "bindRowExpansion(row, detail)" in js, "详情行没绑上展开行为"


def test_candidate_table_keeps_three_columns_at_390(css: str) -> None:
    """390 档：候选表只留 病例键 / 判定结论 / 状态 三列。

    **算的是「实际效果」而不是「某个断点里写了什么」**：媒体查询逐级叠加，
    390 上生效的是 1200 / 1024 / 768 / 390 四段规则的叠加结果。
    """

    hidden = _hidden_columns(css, CANDIDATE_COLUMNS, 390)
    visible = [column for column in CANDIDATE_COLUMNS if column not in hidden]
    assert visible == ["col-key", "col-verdict", "col-status"], f"390 档可见列：{visible}"


def test_candidate_table_keeps_all_columns_at_1440(css: str) -> None:
    """1440 档：八列全在（核查类表格该有的信息一列不少）。"""

    hidden = _hidden_columns(css, CANDIDATE_COLUMNS, 1440)
    assert hidden == set(), f"1440 档不该折叠任何列，却折了 {sorted(hidden)}"


def test_ledger_table_keeps_three_columns_at_390(css: str) -> None:
    """390 档：台账表只留 病例键 / 要素结论 / 状态 三列。"""

    hidden = _hidden_columns(css, LEDGER_COLUMNS, 390)
    visible = [column for column in LEDGER_COLUMNS if column not in hidden]
    assert visible == ["ledger-col-key", "ledger-col-verdict", "ledger-col-status"], (
        f"390 档可见列：{visible}"
    )


def test_workbench_three_columns_then_folds_at_1024(css: str) -> None:
    """1440 三栏并排；1024 证据卡折到表格下方；768 单列。"""

    assert re.search(r'"table\s+chain\s+evidence"', css), "三栏区域名不符"
    block_1024 = "\n".join(_media_blocks(css, 1024))
    assert re.search(r'"table\s+chain"\s*"evidence\s+evidence"', block_1024), (
        "1024 档未把证据卡折到表格下方"
    )
    block_768 = "\n".join(_media_blocks(css, 768))
    assert re.search(r'"table"\s*"chain"\s*"evidence"', block_768), "768 档未改成单列"


def test_no_horizontal_scroll_guarantees_in_markup(html: str, css: str) -> None:
    """表格容器用 ``overflow: auto`` 且列宽用 rem 定档，不写死像素宽度。"""

    assert ".table-wrap {" in css and "overflow: auto;" in css
    assert "max-width" not in css.split(".table {")[1].split("}")[0]
    assert 'name="viewport"' in html, "缺 viewport，四档宽度会失效"


# ---------------------------------------------------------------------------
# 6. 无障碍
# ---------------------------------------------------------------------------


def test_ledger_and_report_tables_have_captions(html: str) -> None:
    """两张表都要有 caption（读屏用户先听到这张表是干什么的）。"""

    captions = re.findall(r'<caption class="sr-only">([^<]+)</caption>', html)
    assert len(captions) >= 3, "候选表 / 台账表 / 周报表都要有 caption"
    assert any("上报台账" in text for text in captions)
    assert any("感染谱" in text or "逐例" in text for text in captions)


def test_table_rows_are_focusable(js: str) -> None:
    """表格行可聚焦（键盘可达）。"""

    assert 'row.setAttribute("tabindex", "0")' in js
    assert js.count('row.setAttribute("tabindex", "0")') >= 2, "台账行也应可聚焦"


def test_focus_visible_covers_new_controls(css: str) -> None:
    """新增控件也要有焦点可见样式。"""

    assert ".table__expand:focus-visible" in css, "展开按钮缺焦点态"
    assert not re.search(r"outline\s*:\s*none", css), "出现 outline: none"


def test_numeric_columns_use_tabular_nums(css: str) -> None:
    """数字列等宽对齐（确认时刻 / 回执号 / 例次数）。"""

    assert ".table__cell--num {" in css
    assert "font-variant-numeric: var(--font-numeric)" in css
    assert "text-align: right" in css


def test_no_emoji_and_no_bare_colours_in_new_frontend(js: str, html: str) -> None:
    """纪律：不用 emoji 当图标、不出裸色值。"""

    # 只写转义序列，源码里不落**字面** emoji —— 字面 emoji 会被 UI 体检
    # 当成「拿 emoji 当图标」报错（这台检查器扫的是源码文本本身）。
    emoji = re.compile(
        "["
        "\U0001F300-\U0001FAFF"
        "\u2600-\u27BF"
        "\u2B00-\u2BFF"
        "\uFE0F"
        "]"
    )
    assert not emoji.search(js), "app.js 出现 emoji"
    assert not emoji.search(html), "index.html 出现 emoji"

    pattern = re.compile(r"#[0-9a-fA-F]{3,8}\b")
    for name, text in (("app.js", js), ("index.html", html)):
        hits = pattern.findall(text)
        assert not hits, f"{name} 出现裸色值：{hits[:5]}"


# ---------------------------------------------------------------------------
# 7. 界面：台账列名与导出动作
# ---------------------------------------------------------------------------


def test_ledger_table_has_the_required_headers(html: str) -> None:
    """台账表头：病例键 / 科室 / 要素结论 / 依据条款号 / 确认人 / 确认时刻 / 回执号 / 状态。"""

    block = html.split('class="table table--ledger"')[1].split("</thead>")[0]
    headers = re.findall(r'<th scope="col" class="ledger-col-[a-z]+">([^<]+)</th>', block)
    assert headers == [
        "病例键",
        "科室",
        "要素结论",
        "依据条款号",
        "确认人",
        "确认时刻",
        "回执号",
        "状态",
    ]


def test_export_actions_exist(html: str) -> None:
    """界面提供导出 CSV 与导出 HTML 两个动作。"""

    assert 'id="btn-report-export-csv"' in html
    assert 'id="btn-report-export-html"' in html
    assert "导出 CSV" in html and "导出 HTML" in html


def test_views_are_switchable_from_the_topnav(html: str, js: str) -> None:
    """三个视图各有顶栏入口，切换只换主区。"""

    for view in ("candidates", "ledger", "report"):
        assert f'data-view-target="{view}"' in html, f"缺 {view} 视图入口"
    assert 'data-view-panel="ledger"' in html
    assert 'data-view-panel="report"' in html
    assert "function switchView(" in js


def test_report_view_does_not_recompute_rates_in_the_frontend(js: str) -> None:
    """界面**不自己算比率** —— 复算在服务端，界面只显示。

    前端算一遍 = 两处各算一套，数字迟早对不上，而周报是要交出去的。
    """

    assert "underreport_rate" in js, "界面要读接口返回的复算结果"
    assert not re.search(r"confirmed_episode_count\s*/\s*", js), "界面不得自己算比率"


# ---------------------------------------------------------------------------
# 8. 字段形态契约：病原体名在接口与界面之间不许「猜形态」
# ---------------------------------------------------------------------------


def test_report_case_row_pathogen_names_shape_is_pinned(client: TestClient) -> None:
    """周报逐例行的 ``pathogen_names`` 是**分号串**（与周报 CSV 同形态）。

    锁住这个形态，界面那头才知道要按哪种形态接 —— 之前界面按「列表」接，
    拿到分号串就 ``.join is not a function``，整块周报渲染不出来。
    """

    report = client.get("/api/report", params={"period": PERIOD}).json()["report"]
    case_rows = report["case_rows"]
    assert case_rows, "本期应有逐例行"
    for row in case_rows:
        assert isinstance(row["pathogen_names"], str), "逐例行的 pathogen_names 应是字符串"
        assert ";" not in row["pathogen_names"].rstrip(";")


def test_frontend_normalises_list_or_string_pathogen_names(js: str) -> None:
    """界面用 ``asTextList`` 归一病原体名（列表 / 分号串两种都接）。"""

    assert "function asTextList(" in js, "缺 asTextList 归一函数"
    assert "asTextList(row.pathogen_names)" in js, "逐例行没走 asTextList"
    # 不许再出现「直接对可能是字符串的字段调 .join」
    assert not re.search(r"\(row\.pathogen_names\s*\|\|\s*\[\]\)\.join", js), (
        "pathogen_names 不能按列表硬接（接口给的是分号串）"
    )
    # 归一函数要能处理列表形态
    assert "Array.isArray(value)" in js


def test_report_spectrum_pathogen_counts_shape_is_pinned(client: TestClient) -> None:
    """科室感染谱的 ``pathogen_counts`` 是**分号串** ``"名=例次;名=例次"``。

    与周报 CSV / HTML 同形态。锁住它，界面那头才知道不能按 JSON 对象接 ——
    按对象接会拿到**字符下标**，把「嗜麦芽窄食单胞菌」显示成
    「0 嗜、1 麦、2 芽…」的乱码，而且不报错。
    """

    report = client.get("/api/report", params={"period": PERIOD}).json()["report"]
    spectrum = report["dept_spectrum"]
    assert spectrum, "本期应有科室感染谱"
    for row in spectrum:
        assert isinstance(row["pathogen_counts"], str), (
            "pathogen_counts 应是分号串（周报 CSV / HTML 同形态）"
        )
        for pair in [p for p in row["pathogen_counts"].split(";") if p]:
            name, _, count = pair.rpartition("=")
            assert name and count.isdigit(), f"病原体计数项形态非法：{pair!r}"


def test_frontend_normalises_pathogen_counts_map(js: str) -> None:
    """界面用 ``asCountMap`` 归一病原体计数（对象 / 分号串两种都接）。"""

    assert "function asCountMap(" in js, "缺 asCountMap 归一函数"
    assert "asCountMap(row.pathogen_counts)" in js, "感染谱没走 asCountMap"
    assert not re.search(r"Object\.keys\(row\.pathogen_counts", js), (
        "不能直接对 pathogen_counts 取键（接口给的是分号串，会拿到字符下标）"
    )


def test_render_failure_is_not_reported_as_server_unreachable(js: str) -> None:
    """渲染期异常**不能**报成 SERVER_UNREACHABLE。

    报成「连不上服务」会把排查方向带偏（让人去重启服务，而服务好好的）。
    """

    assert "REPORT_RENDER_FAILED" in js
    assert re.search(
        r"try\s*\{\s*renderReport\(", js
    ), "renderReport 调用点没有 try/catch 保护"


def test_two_report_tables_do_not_share_column_classes(html: str) -> None:
    """周报两张表（感染谱 / 逐例）的列类名**不许共用**。

    共用时窄屏折叠规则会串台：`.report-col-dept { display: none }` 本意是折
    逐例表的「科室」，结果把**感染谱的科室名也折掉了** —— 感染谱只剩两列
    没有主人的数字，那张表就没用了。
    """

    spectrum_block = html.split('id="report-spectrum-body"')[0].split("<thead>")[-1]
    cases_block = html.split('id="report-cases-body"')[0].split("<thead>")[-1]
    spectrum_classes = set(re.findall(r'class="([a-z0-9 _-]*report-col[a-z0-9 _-]*)"', spectrum_block))
    spectrum_classes |= set(re.findall(r'class="(spectrum-col[a-z-]*)"', spectrum_block))
    cases_classes = set(re.findall(r'class="(report-col[a-z-]*)"', cases_block))
    assert spectrum_classes, "感染谱表头没解析出来"
    assert cases_classes, "逐例表头没解析出来"
    assert not (spectrum_classes & cases_classes), (
        f"两张周报表共用了列类名 {sorted(spectrum_classes & cases_classes)}"
    )


def test_spectrum_keeps_its_department_and_pathogen_columns_at_390(css: str) -> None:
    """390 档感染谱仍要留 科室 与 病原体分布（这张表的主键与主内容）。"""

    block_390 = "\n".join(_media_blocks(css, 390))
    assert re.search(r"\.spectrum-col-dept\s*\{[^}]*display:\s*none", block_390) is None, (
        "390 档不该折掉感染谱的科室列"
    )
    assert re.search(r"\.spectrum-col-pathogen\s*\{[^}]*display:\s*none", block_390) is None, (
        "390 档不该折掉感染谱的病原体分布列"
    )
    # 逐例表的科室列则**该**折掉（它有回放入口可代替）
    assert re.search(r"\.report-col-dept[^{]*\{[^}]*display:\s*none", block_390), (
        "390 档应折掉逐例表的科室列"
    )


def test_ledger_columns_use_percentage_widths_at_390(css: str) -> None:
    """390 档台账三列按**百分比**分宽度。

    rem 是死值：11 + 7 + 7 = 25rem = 400px > 390 档可用的 356px，表格会在
    容器里横向滚动，右侧「状态」徽标被裁掉 —— 那恰恰是院感科最要看的一列。
    """

    block_390 = "\n".join(_media_blocks(css, 390))
    for column in ("ledger-col-key", "ledger-col-verdict", "ledger-col-status"):
        match = re.search(rf"\.{column}\s*\{{([^}}]*)\}}", block_390)
        assert match, f"390 档没给 {column} 定宽度"
        assert "%" in match.group(1), f"{column} 的 390 档宽度没用百分比：{match.group(1)}"


# ---------------------------------------------------------------------------
# 9. 真实渲染（Playwright + Chromium + 真 uvicorn 服务）
# ---------------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture(scope="module")
def report_server(tmp_path_factory):
    """起真的常驻服务，台账里放一条带病原体名的已确认记录。"""

    import uvicorn

    root = tmp_path_factory.mktemp("report-view")
    store = open_store(root / "report-view.sqlite3")
    store.save_candidate(
        {
            "case_key": CONFIRMED_KEY,
            "period": PERIOD,
            "dept_code": "0301",
            "dept_name": "呼吸内科",
            "rule_version": RULE_VERSION,
            "idempotency_key": f"{CONFIRMED_KEY}|{PERIOD}|{RULE_VERSION}",
            "verdict": "complete",
            "basis_ref": "WS/T 312—2023 附录 A.2.2@v2",
            "status": "confirmed",
            "confirmed_by": "院感监测员-A",
            "confirmed_at": "2026-02-10 09:20:00",
            "pathogen_names": ["铜绿假单胞菌", "金黄色葡萄球菌"],
        }
    )
    hub = EventHub(buffer_size=16)
    service = InfectionScanService(store, hub=hub)
    app = create_app(service=service)
    port = _free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 20
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                break
        except OSError:
            time.sleep(0.05)
    else:  # pragma: no cover - 起不来就是环境问题
        raise RuntimeError("常驻服务没起来")
    handle = SimpleNamespace(
        base_url=f"http://127.0.0.1:{port}",
        service=service,
        server=server,
        thread=thread,
    )
    yield handle
    handle.server.should_exit = True
    handle.thread.join(timeout=5)


@pytest.fixture(scope="module")
def browser():
    """真浏览器（Chromium）。"""

    pytest.importorskip(
        "playwright.sync_api",
        reason="缺 playwright：pip install playwright && playwright install chromium",
    )
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        instance = playwright.chromium.launch()
        yield instance
        instance.close()


def test_report_view_renders_case_rows_in_a_real_browser(
    browser, report_server
) -> None:
    """真浏览器里周报视图**真的渲染出逐例行**（不是错态）。

    这一条是任务 id 46 的关键验收：静态断言看不出「接口给的字段形态与界面
    假设的不一致」，只有真渲染才会炸 —— 之前就是这里炸的（逐例表整块不出，
    还被误报成「服务连不上」）。
    """

    page = browser.new_page(viewport={"width": 1440, "height": 900})
    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    try:
        page.goto(f"{report_server.base_url}/", wait_until="load")
        page.click('[data-view-target="report"]')
        page.wait_for_selector("#report-cases-body tr", timeout=15000)
        page.wait_for_timeout(400)

        panel = page.query_selector('[data-view-panel="report"]')
        assert panel.get_attribute("data-view-state") == "ready", (
            f"周报视图没进就绪态：{panel.get_attribute('data-view-state')}"
        )
        assert not errors, f"页面有 JS 异常：{errors}"

        rows = page.query_selector_all("#report-cases-body tr.table__row")
        assert rows, "逐例表没出行"
        body_text = page.inner_text("#report-cases-body")
        assert "铜绿假单胞菌" in body_text, "病原体名没渲染出来"
        assert "金黄色葡萄球菌" in body_text, "第二个病原体名没渲染出来"

        # 科室感染谱的病原体分布：必须是**完整病原体名**，
        # 不能是「0 嗜、1 麦」这种把名字拆成单字的乱码。
        spectrum_text = page.inner_text("#report-spectrum-body")
        assert "铜绿假单胞菌" in spectrum_text, (
            f"感染谱的病原体分布没渲染出来：{spectrum_text[:120]!r}"
        )
        assert not re.search(r"\b\d+\s[一-鿿]\b", spectrum_text), (
            f"感染谱把病原体名拆成单字显示了：{spectrum_text[:120]!r}"
        )

        # 错态块不得出现（真渲染成功时它是隐藏的）
        error_block = page.query_selector("#report-error")
        if error_block is not None:
            assert not error_block.is_visible(), "渲染成功了还显示错态"
    finally:
        page.close()


def test_report_view_shows_four_tiers_without_horizontal_scroll(
    browser, report_server
) -> None:
    """四档宽度下**页面级与容器级**都不出现横向滚动。

    页面不横向滚动**不等于**表格不横向滚动：表格在容器里照样能滑，右侧那
    一列（状态）就被裁掉了 —— 那恰恰是院感科最要看的一列。两级都断言。
    """

    for width in (1440, 1024, 768, 390):
        page = browser.new_page(viewport={"width": width, "height": 900})
        try:
            page.goto(f"{report_server.base_url}/", wait_until="load")
            page.click('[data-view-target="report"]')
            page.wait_for_selector("#report-cases-body tr", timeout=15000)
            page.wait_for_timeout(300)
            metrics = page.evaluate(
                """() => ({
                  docScroll: document.documentElement.scrollWidth,
                  inner: window.innerWidth,
                  wraps: Array.from(
                    document.querySelectorAll('[data-view-panel]:not([hidden]) .table-wrap')
                  ).map(function (el) {
                    return {sw: el.scrollWidth, cw: el.clientWidth};
                  }),
                  clipped: Array.from(
                    document.querySelectorAll('[data-view-panel]:not([hidden]) .table tbody td')
                  ).filter(function (td) {
                    /* 病例键列**设计上**就是省略号截断（完整值在 title 与
                       展开的详情行里），不算裁切；其余列（结论 / 状态）
                       被裁就是信息丢了。 */
                    if (td.offsetParent === null) { return false; }
                    if (td.className.indexOf('--key') >= 0) { return false; }
                    return td.scrollWidth > td.clientWidth + 1;
                  }).map(function (td) {
                    return {cls: td.className, title: td.getAttribute('title') || ''};
                  }),
                  keyTitles: Array.from(
                    document.querySelectorAll('[data-view-panel]:not([hidden]) .table tbody td.table__cell--key')
                  ).filter(function (td) { return td.offsetParent !== null; })
                    .map(function (td) { return td.getAttribute('title') || ''; })
                })"""
            )
            assert metrics["docScroll"] <= metrics["inner"], (
                f"{width} 档出现页面级横向滚动"
                f"（{metrics['docScroll']} > {metrics['inner']}）"
            )
            for wrap in metrics["wraps"]:
                assert wrap["sw"] <= wrap["cw"], (
                    f"{width} 档表格容器内横向滚动（{wrap['sw']} > {wrap['cw']}）"
                )
            # 单元格内容被裁：要么根本不许裁（结论 / 状态），要么**完整值
            # 挂在 title 上**（病例键 / 回放命令本来就长，悬停能照抄）。
            for clipped in metrics["clipped"]:
                assert clipped["title"], (
                    f"{width} 档单元格内容被裁且没挂完整值：{clipped['cls']}"
                )
        finally:
            page.close()


def test_ledger_view_shows_four_tiers_without_horizontal_scroll(
    browser, report_server
) -> None:
    """台账视图同样：四档宽度下页面级、容器级都不横向滚动，单元格不裁切。"""

    for width in (1440, 1024, 768, 390):
        page = browser.new_page(viewport={"width": width, "height": 900})
        try:
            page.goto(f"{report_server.base_url}/", wait_until="load")
            page.click('[data-view-target="ledger"]')
            page.wait_for_selector("#ledger-body tr.table__row", timeout=15000)
            page.wait_for_timeout(300)
            metrics = page.evaluate(
                """() => ({
                  docScroll: document.documentElement.scrollWidth,
                  inner: window.innerWidth,
                  wraps: Array.from(
                    document.querySelectorAll('[data-view-panel]:not([hidden]) .table-wrap')
                  ).map(function (el) {
                    return {sw: el.scrollWidth, cw: el.clientWidth};
                  }),
                  clipped: Array.from(
                    document.querySelectorAll('[data-view-panel]:not([hidden]) .table tbody td')
                  ).filter(function (td) {
                    /* 病例键列**设计上**就是省略号截断（完整值在 title 与
                       展开的详情行里），不算裁切；其余列（结论 / 状态）
                       被裁就是信息丢了。 */
                    if (td.offsetParent === null) { return false; }
                    if (td.className.indexOf('--key') >= 0) { return false; }
                    return td.scrollWidth > td.clientWidth + 1;
                  }).map(function (td) {
                    return {cls: td.className, title: td.getAttribute('title') || ''};
                  }),
                  keyTitles: Array.from(
                    document.querySelectorAll('[data-view-panel]:not([hidden]) .table tbody td.table__cell--key')
                  ).filter(function (td) { return td.offsetParent !== null; })
                    .map(function (td) { return td.getAttribute('title') || ''; })
                })"""
            )
            assert metrics["docScroll"] <= metrics["inner"], (
                f"{width} 档出现页面级横向滚动"
            )
            for wrap in metrics["wraps"]:
                assert wrap["sw"] <= wrap["cw"], (
                    f"{width} 档台账容器内横向滚动（{wrap['sw']} > {wrap['cw']}）"
                )
            for clipped in metrics["clipped"]:
                assert clipped["title"], (
                    f"{width} 档台账单元格内容被裁且没挂完整值：{clipped['cls']}"
                )
        finally:
            page.close()

