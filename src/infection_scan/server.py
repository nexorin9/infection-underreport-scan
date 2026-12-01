"""常驻服务：REST（确认门）+ SSE（判定链逐步推送）。

**这一层对应源产品什么**（溯源见 round 根 ``spec.md`` → ``## 开源对照``）：

源产品把「跑多步」做成**生成器**：``agents.py:540-611`` ``_run_stream()``
每完成一步就 ``yield`` 一次；界面（``gradio_ui.py:82-163``）消费这个生成器
逐条画步骤 —— **每步完成即可见**。源产品还叠了一层**步骤回调注册表**
（``agents.py:416-434`` ``_setup_step_callbacks()`` /
``agents.py:620-623`` ``_finalize_step()``），观察者
（``monitoring.py:81-117`` ``Monitor.update_metrics()``）按步累计耗时。

本轮把这条主路径搬进院内形态，但**换载体、不换主路径**：

    判定链 on_step 回调 ──► 事件总线 publish ──► 事件缓冲（保留最近 N 条）
                                          └──► SSE 逐条推给界面

生成器被换成**事件总线 + SSE**：生成器只能消费一次，而院感科中途断网重连后
要能**补齐**漏掉的判定步骤（否则会以为「没判过」）。载体从 Gradio 换成
FastAPI + SSE —— 源 README 明说默认 UI 皮肤是负担，本轮不引重型 UI 框架。

**三条纪律**（本模块的硬要求）：

1. **系统不自动推进**：候选状态只能由院感医师的显式动作推进（确认门）；
2. **未经确认不得写回**：候选不是 ``confirmed`` 时，写回入口在**调用出站
   客户端之前**就被拒（403，出站请求数保持 0）；
3. **失败不静默改数据**：非法状态迁移返回 409 + 稳定错误码，不「就地处决」。

启动：``python -m infection_scan.server``（端口取自 ``$INFECTION_SCAN_PORT``）。
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from fastapi import FastAPI, Request

from .chain.runner import ChainStep, run_chain
from .checkers.verdict import (
    RULE_VERSION,
    VERDICT_SEMANTICS,
    VERDICT_VALUES,
    evidence_triples,
)
from .confirm.gate import (
    CandidateRecord,
    CandidateStore,
    ConfirmGate,
    ConfirmGateError,
    Reporter,
)
from .confirm.state_machine import (
    ACTION_CONFIRM,
    ACTION_REJECT,
    ACTION_RETURN,
    ACTION_WITHDRAW,
    CONFIRMED_STATUSES,
    LIFECYCLE_STATUSES,
    STATUS_CONFIRMED,
    SUBJECT_CANDIDATE,
    StateMachineError,
    TransitionLedger,
)
from .config import Config
from .audit import load_denylist, scan_text
from .diff.metrics import MetricsError, case_from_row
from .diff.report import (
    DEFAULT_WINDOW_MONTHS,
    ReportError,
    WeeklyReport,
    build_weekly_report,
    canonical_period,
)
from .events import (
    BUSINESS_EVENT_TYPES,
    EVENT_CANDIDATE_CHANGED,
    EVENT_INGEST_FAILED,
    EVENT_OUTBOUND_RESULT,
    EVENT_STEP_DONE,
    EventHub,
    StreamEvent,
)
from .outbound.client import ReportClientError, ReportErrorCode
from .outbound.retry import (
    OutboundErrorCode,
    RetryExhaustedError,
    RetryPolicy,
    build_pending_alerts,
    submit_with_retry,
)
from .store import Store, StoreError, open_store

__all__ = [
    "ACTION_ROUTES",
    "ERROR_HTTP_STATUS",
    "InfectionScanService",
    "LEDGER_STATUSES",
    "ServiceError",
    "create_app",
    "main",
]


#: 上报台账只列这两态（**漏报率与发病例次率的分子分母只取它们**）。
#:
#: 草稿 / 退回补录 / 已驳回 / 已撤回都还不是监测事实 —— 列进台账会让人
#: 误以为它们也进了分母。口径与复算层（``diff/metrics.py``）用的是同一份
#: 词表（``confirm/state_machine.py`` 的 ``CONFIRMED_STATUSES``），两处不
#: 各写一份。
LEDGER_STATUSES: tuple[str, ...] = CONFIRMED_STATUSES


#: 界面上的四个确认动作 → 确认门里的动作名。
#:
#: ``return`` 是 URL 里的保留词不合适时的写法，这里直接用 ``return``
#: （REST 路径里 ``return`` 只是路径段，不是 Python 关键字，无歧义）。
ACTION_ROUTES: tuple[str, ...] = (
    ACTION_CONFIRM,
    ACTION_REJECT,
    ACTION_RETURN,
    ACTION_WITHDRAW,
)

#: 稳定错误码 → HTTP 状态码。
#:
#: **非法状态迁移是 409**（请求本身合法，但与当前状态冲突）；
#: **未经确认就上报是 403**（权限 / 责任边界问题，不是参数问题）；
#: 缺操作人 / 缺理由 / 缺需补要素是 400（参数不全）。
ERROR_HTTP_STATUS: Mapping[str, int] = {
    "CONFIRM_TRANSITION_ILLEGAL": 409,
    "CONFIRM_STATE_INVALID": 400,
    "CONFIRM_ACTION_UNKNOWN": 400,
    "CONFIRM_OPERATOR_REQUIRED": 400,
    "CONFIRM_REASON_REQUIRED": 400,
    "CONFIRM_MISSING_ELEMENTS_REQUIRED": 400,
    "CONFIRM_SUPPLEMENTED_ELEMENTS_REQUIRED": 400,
    "CONFIRM_RETURN_ELEMENTS_UNRESOLVED": 409,
    "CONFIRM_NO_PENDING_RETURN": 409,
    "CONFIRM_RECEIPT_REQUIRED": 409,
    "CONFIRM_DETAIL_REQUIRED": 400,
    "CONFIRM_GATE_NOT_CONFIRMED": 403,
    "CONFIRM_REPORT_FAILED": 502,
    "CONFIRM_RECORD_MISSING": 404,
    "CONFIRM_RECORD_EXISTS": 409,
    "CONFIRM_LEDGER_READ_FAILED": 500,
    "OUTBOUND_CLIENT_NOT_CONFIGURED": 503,
    "OUTBOUND_RETRY_EXHAUSTED": 502,
    "OUTBOUND_NOT_RETRYABLE": 502,
    "OUTBOUND_PEER_ERROR": 502,
    "OUTBOUND_POLICY_INVALID": 500,
    # 没有待重投的东西 → 409（请求合法，但没有可重投的对象）
    "OUTBOUND_NOTHING_TO_RETRY": 409,
    ReportErrorCode.REPORT_PEER_ERROR: 502,
    "CANDIDATE_NOT_FOUND": 404,
    "SERVER_INVALID_REQUEST": 400,
}

#: 界面轮询事件总线的间隔（秒）。取值小一点，重连补齐更快；生产可调。
DEFAULT_STREAM_POLL_S = 0.25

#: SSE 连接的空闲断开上限（秒）——多久没有新事件就主动断开，让代理回收连接。
#: 0 = 不主动断开（一直挂着）。
DEFAULT_STREAM_IDLE_TIMEOUT_S = 300.0

#: SSE 单次连接最多推送多少条事件（0 = 不限）。给冒烟测试与巡检脚本一个出口。
DEFAULT_STREAM_MAX_EVENTS = 0

#: 候选列表每页条数。**超过 200 行就分页**（一行 36px，一屏放不下 200 行
#: 还看得清就不错了）—— 分页而不是虚拟滚动：院感科要按页核对与打印，
#: 虚拟滚动会把「第 1 条到第 50 条」这种可复核的边界搞丢。
DEFAULT_PAGE_SIZE = 50

#: 候选状态词表 → 界面中文标签。
#:
#: **界面与文档同一套说法**：状态是院内沟通用语（院感科在科务会上说
#: 「这批还有 3 条退回补录」），标签一旦两处各写一份，信息科和院感科
#: 对不上说的是同一件事。
STATUS_LABELS: Mapping[str, str] = {
    "draft": "候选草稿",
    "confirmed": "已确认",
    "reported": "已上报",
    "returned": "退回补录",
    "rejected": "已驳回",
    "pending": "待重投",
    "withdrawn": "已撤回",
}

#: 判定结论 → 界面中文标签（取判定层的语义真源，不另写一份）。
VERDICT_LABELS: Mapping[str, str] = {
    value: str(VERDICT_SEMANTICS.get(value, {}).get("label") or value)
    for value in VERDICT_VALUES
}

#: 界面可能自己抛出的错误码（取数失败、写回被拒等）。
#:
#: 这些码的处理动作由 ``/api/meta`` 一起下发给界面 —— 界面上弹出来的建议
#: 与 ``docs/error-codes.md`` 是同一份注册表渲染出来的，不会各写一套。
FRONTEND_ERROR_CODES: tuple[str, ...] = (
    "SERVER_UNREACHABLE",
    "SERVER_INVALID_REQUEST",
    "CANDIDATE_NOT_FOUND",
    "CONFIRM_GATE_NOT_CONFIRMED",
    "OUTBOUND_CLIENT_NOT_CONFIGURED",
    "OUTBOUND_NOTHING_TO_RETRY",
    "OUTBOUND_RETRY_EXHAUSTED",
    # 判定链单步降级 —— 进度带上的「降级」方块要能显示稳定错误码与
    # 院方可执行的处理动作（文案取自 error_codes 注册表，与
    # docs/error-codes.md 同源）。
    "CHAIN_STEP_TIMEOUT",
    "CHAIN_STEP_FAILED",
    "CHAIN_CASE_KEY_MISMATCH",
    "CHAIN_RULE_VERSION_MISMATCH",
)


class ServiceError(RuntimeError):
    """服务层错误（带稳定错误码 ``code`` 与 HTTP 状态 ``status``）。"""

    def __init__(self, message: str, code: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


@dataclass(frozen=True)
class _ActionOutcome:
    """一次确认动作的结果。"""

    case_key: str
    action: str
    from_status: str
    to_status: str
    operator: str
    record: Mapping[str, Any]


class InfectionScanService:
    """把**台账（SQLite）**、**确认门（状态机）**与**事件总线**接起来的业务层。

    * 台账（``store.py`` 的六张表）是**读**的真源：候选列表、要素级证据、
      步骤序列都从那里出；
    * 确认门（``confirm/gate.py``）是**状态推进**的唯一权威：非法迁移在这里
      被拒，服务层只负责把错误码翻译成 HTTP 状态；
    * 事件总线（``events.py``）只负责**把发生过的事推给界面**，自己不推进
      任何业务状态。

    写回路径（``reporter``）是**注入**的：真正的出站 HTTP 客户端由任务
    id 14 落地。未注入时写回请求返回 503 并说明原因 —— **不假装能上报**。
    """

    def __init__(
        self,
        store: Store,
        *,
        hub: EventHub | None = None,
        reporter: Reporter | None = None,
        confirm_ledger_path: str | Path | None = None,
        retry_policy: RetryPolicy | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        inbox_dir: str = "",
        census: Any | None = None,
    ) -> None:
        self.store = store
        self.hub = hub or EventHub()
        self.reporter = reporter
        self.confirm_ledger_path = Path(confirm_ledger_path) if confirm_ledger_path else None
        self.gate = ConfirmGate(CandidateStore(), self._load_ledger())
        #: 同期住院患者总数（发病例次率的分母）。**取不到就不取** ——
        #: 没有它，周报里的发病例次率写「不适用」，不用候选表反推分母
        #: （拿感染病例当分母，算出来的率恒等于 100%）。
        self.census = census
        #: 出站写回**提交**次数（供自检与测试断言「未经确认不外发」）。
        self.outbound_calls = 0
        #: 出站写回**实际尝试**次数（含退避重试；与 ``outbound_calls`` 不同口径）。
        self.outbound_attempts = 0
        #: 写回失败恢复的退避重试策略（超时 / 5xx / 429 才重试，≤2 次）。
        self.retry_policy = retry_policy or RetryPolicy()
        #: 退避等待函数（测试注入假 sleep，不真等）。
        self.sleep_fn = sleep_fn
        #: 检验科投递目录（界面空态要告诉检验科「把文件放进哪」）。
        self.inbox_dir = str(inbox_dir or "")

    # -- 确认账 -------------------------------------------------------------

    def _load_ledger(self) -> TransitionLedger:
        """读回确认账（文件不存在 = 还没记过账，不是错误）。"""

        if self.confirm_ledger_path is None or not self.confirm_ledger_path.exists():
            return TransitionLedger()
        return TransitionLedger.load_jsonl(self.confirm_ledger_path)

    def _persist_ledger(self) -> None:
        """确认账落盘（**追加写**：既有行一个字节都不改）。"""

        if self.confirm_ledger_path is None:
            return
        self.gate.ledger.append_jsonl(self.confirm_ledger_path)

    # -- 读取 ---------------------------------------------------------------

    def meta(self) -> dict[str, Any]:
        """界面取值面：筛选项 / 状态词表 / 投递目录 / 口径版本。

        **为什么要有这一层**：界面上的「科室」「监测月份」「状态」下拉
        **不能写死**。写死的清单一旦与院内科室设置对不上，筛选就会把候选
        藏起来 —— 看起来像「这个月没有漏报」，其实是被筛掉了。这里从台账
        里读实际出现过的取值，读不到就返回空列表（界面显示「全部」）。
        """

        try:
            facets = self.store.candidate_facets()
            rule_version = self.store.active_rule_version()
        except StoreError as exc:
            raise ServiceError(str(exc), exc.code, 500) from exc

        return {
            "depts": [
                {"dept_code": code, "dept_name": name or code}
                for code, name in facets["depts"]
            ],
            "periods": list(facets["periods"]),
            "statuses": [
                {"value": status, "label": STATUS_LABELS.get(status, status)}
                for status in LIFECYCLE_STATUSES
            ],
            "verdicts": [
                {"value": verdict, "label": VERDICT_LABELS.get(verdict, verdict)}
                for verdict in VERDICT_VALUES
            ],
            "inbox_dir": self.inbox_dir,
            "rule_version": rule_version,
            "page_size": DEFAULT_PAGE_SIZE,
            "outbound_configured": self.reporter is not None,
            "error_hints": {
                code: _hint_for(code) for code in FRONTEND_ERROR_CODES
            },
        }

    def list_candidates(
        self,
        *,
        period: str | None = None,
        dept_code: str | None = None,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        """候选列表（按月份 / 科室 / 状态过滤 + 分页）。

        **上游数据缺失 → 局部空集**：台账里没有候选时返回空列表 + 一条
        ``warnings``，不报 500（界面据此显示空态，而不是「服务坏了」）。
        """

        try:
            rows = self.store.list_candidates(
                period=period,
                dept_code=dept_code,
                status=status,
                limit=limit,
                offset=offset,
            )
            total = self.store.count_candidates(
                period=period, dept_code=dept_code, status=status
            )
        except StoreError as exc:
            raise ServiceError(str(exc), exc.code, 500) from exc

        warnings: list[str] = []
        if not rows:
            warnings.append("台账里没有符合条件的候选")
        pending = self._pending_write_back_keys()
        return {
            "items": [
                self._candidate_view(row, pending.get(str(row.get("idempotency_key") or ""), ""))
                for row in rows
            ],
            "total": int(total),
            "limit": int(limit),
            "offset": int(offset),
            "warnings": warnings,
        }

    def get_candidate(self, case_key: str) -> dict[str, Any]:
        """单个候选的详情：要素级结论 + 步骤序列 + 确认留痕。

        **局部空集**：候选在、但步骤账还没有 → 200 + 空步骤列表 + 一条
        ``warnings``（界面显示「尚未判定」，不是「查不到」）。
        """

        key = str(case_key or "").strip()
        if not key:
            raise ServiceError("缺病例主键", "SERVER_INVALID_REQUEST", 400)
        row = self.store.get_candidate(key)
        if row is None:
            raise ServiceError(f"台账里没有这条候选：{key}", "CANDIDATE_NOT_FOUND", 404)

        warnings: list[str] = []
        steps = self.store.verdict_steps_for(key)
        if not steps:
            warnings.append("该候选尚无步骤记录（还没判定或步骤账被清）")
        history = self.gate.history(key)
        if not history:
            warnings.append("该候选尚无确认留痕")

        return {
            "candidate": self._candidate_view(
                row,
                self._pending_write_back_keys().get(
                    str(row.get("idempotency_key") or ""), ""
                ),
            ),
            "elements": self._element_views(steps),
            "steps": [dict(step) for step in steps],
            "history": [entry.to_json() for entry in history],
            "legal_actions": list(self._legal_actions(row)),
            "warnings": warnings,
        }

    # -- 上报台账（已确认 / 已上报）------------------------------------------

    def list_ledger(
        self,
        *,
        period: str | None = None,
        dept_code: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        """上报台账：按监测月份分区列出**已确认 / 已上报**记录。

        **为什么台账只列这两态**：漏报率与发病例次率的分子分母都只取
        「已确认」与「已上报」（``diff/metrics.py`` 的 ``CONFIRMED_STATUSES``）。
        草稿 / 退回补录 / 已驳回 / 已撤回还不是监测事实 —— 列进台账会让人
        误以为它们也进了分母。

        **分区切换**：``period`` 为空 = 全部月份；界面上的月份下拉取的是
        ``periods``（台账里实际出现过的月份），不是写死的清单 ——
        写死的清单会把没查过的月份藏起来。
        """

        try:
            rows = self.store.list_candidates(
                period=period,
                dept_code=dept_code,
                statuses=LEDGER_STATUSES,
                limit=limit,
                offset=offset,
            )
            total = self.store.count_candidates(
                period=period,
                dept_code=dept_code,
                statuses=LEDGER_STATUSES,
            )
            facets = self.store.candidate_facets()
        except StoreError as exc:
            raise ServiceError(str(exc), exc.code, 500) from exc

        warnings: list[str] = []
        if not rows:
            warnings.append("台账里没有符合条件的已确认 / 已上报记录")
        return {
            "items": [self._ledger_view(row) for row in rows],
            "total": int(total),
            "limit": int(limit),
            "offset": int(offset),
            "periods": list(facets["periods"]),
            "statuses": list(LEDGER_STATUSES),
            "warnings": warnings,
        }

    @staticmethod
    def _ledger_view(row: Mapping[str, Any]) -> dict[str, Any]:
        """台账行 → 界面用的台账视图（字段名直白，不带内部细节）。"""

        return {
            "case_key": str(row.get("case_key") or ""),
            "period": str(row.get("period") or ""),
            "dept_code": str(row.get("dept_code") or ""),
            "dept_name": str(row.get("dept_name") or ""),
            "verdict": str(row.get("verdict") or ""),
            "basis_ref": str(row.get("basis_ref") or ""),
            "missing_elements": list(row.get("missing_elements") or ()),
            "pathogen_names": list(row.get("pathogen_names") or ()),
            "status": str(row.get("status") or ""),
            "confirmed_by": str(row.get("confirmed_by") or ""),
            "confirmed_at": str(row.get("confirmed_at") or ""),
            "reported_at": str(row.get("reported_at") or ""),
            "receipt": str(row.get("receipt") or ""),
            "rule_version": str(row.get("rule_version") or ""),
            "updated_at": str(row.get("updated_at") or ""),
        }

    # -- 周报 ---------------------------------------------------------------

    def weekly_report(self, *, period: str | None = None) -> dict[str, Any]:
        """周报结构（漏报率 + 发病例次率 + 已确认例次数 + 科室感染谱 + 逐例回放入口 + 口径版本）。

        **不出半份周报**：必备字段缺任一（R9 · WS/T 312—2023 §5.6）→
        抛 ``REPORT_FIELD_MISSING``，界面据此显示「本期不出稿」，而不是
        给一份缺漏报率的周报（那会被当成「本期没有漏报」）。

        **口径版本混用 → 拒绝**：本月记录按两版口径判过时，分子分母没有
        意义（口径升版会改变「哪些要素算齐备」，也就改变「哪些病例算已确认」）。
        此时报 ``REPORT_MIXED_RULE_VERSION``，**不挑一版凑数**。
        """

        report = self._build_report(period)
        return report.as_json()

    def export_report(self, *, period: str | None = None, fmt: str = "csv") -> tuple[str, str, str]:
        """导出周报（``csv`` 逐例清单 / ``html`` 完整周报）。

        **导出前先过 PII 扫描**：导出件是要**交出去**的（贴进周报、发给科室），
        带着姓名 / 床号 / 身份证交出去就是泄漏。命中 → 报
        ``REPORT_EXPORT_PII_BLOCKED`` 并**不发出**。

        返回 ``(内容, media_type, 文件名)``：内容与落盘件
        （``WeeklyReport.write_csv`` / ``write_html``）**逐字节一致** ——
        两条路交出同一份东西，院感科对不上账的时候不会怀疑导出坏了。
        """

        report = self._build_report(period)
        style = str(fmt or "csv").strip().lower()
        if style == "csv":
            content = report.as_case_csv()
            suffix = ".csv"
            media_type = "text/csv; charset=utf-8"
        elif style == "html":
            content = report.as_html()
            suffix = ".html"
            media_type = "text/html; charset=utf-8"
        else:
            raise ServiceError(
                f"导出格式非法：{fmt!r}（支持 csv / html）",
                "SERVER_INVALID_REQUEST",
                400,
            )

        try:
            denylist = load_denylist()
        except (OSError, ValueError) as exc:
            raise ServiceError(
                f"PII 黑名单读不出来，导出无法确认是否脱敏：{exc}",
                "REPORT_EXPORT_DENYLIST_MISSING",
                500,
            ) from exc

        findings = scan_text(
            content,
            denylist,
            file=f"weekly-report-{report.period}{suffix}",
            suffix=suffix,
        )
        if findings:
            raise ServiceError(
                "导出件命中 PII 黑名单，已拦截（未发出）："
                + "；".join(finding.message for finding in findings[:3]),
                "REPORT_EXPORT_PII_BLOCKED",
                409,
            )
        return content, media_type, f"weekly-report-{report.period}{suffix}"

    def _build_report(self, period: str | None = None) -> WeeklyReport:
        """按监测月份出周报（台账 → 复算层 → 周报结构）。"""

        period_text = self._resolve_period(period)
        try:
            window_rows = self.store.candidates_in_window(
                period_text, DEFAULT_WINDOW_MONTHS
            )
            active_version = self.store.active_rule_version()
        except StoreError as exc:
            raise ServiceError(str(exc), exc.code, 500) from exc

        records = [case_from_row(row) for row in window_rows]
        period_records = [
            record for record in records if _same_period(record.period, period_text)
        ]
        rule_version = self._resolve_rule_version(period_records, active_version)

        try:
            return build_weekly_report(
                records,
                period=period_text,
                rule_version=rule_version,
                census=self.census,
                window_months=DEFAULT_WINDOW_MONTHS,
            )
        except ReportError as exc:
            raise ServiceError(str(exc), exc.code, 400) from exc
        except MetricsError as exc:
            raise ServiceError(str(exc), exc.code, 409) from exc

    def _resolve_period(self, period: str | None) -> str:
        """监测月份：给了就用；没给就取台账里**最新有记录**的那个月。

        **为什么不给就报错**：界面上一定会带月份（分区切换有下拉），
        但运维通道（curl）可能只打 ``/api/report`` —— 这时取最新有数据的
        那个月，比回一句「缺参数」有用。台账一条都没有时用当前月，
        周报照出，只是两个率都「不适用」。
        """

        text = str(period or "").strip()
        if text:
            try:
                return canonical_period(text)
            except ReportError as exc:
                raise ServiceError(str(exc), exc.code, 400) from exc
        try:
            periods = list(self.store.candidate_facets()["periods"])
        except StoreError as exc:
            raise ServiceError(str(exc), exc.code, 500) from exc
        if periods:
            try:
                return canonical_period(periods[-1])
            except ReportError:
                return periods[-1]
        import datetime as dt

        return dt.datetime.now().strftime("%Y-%m")

    @staticmethod
    def _resolve_rule_version(
        records: Sequence[Any], active_version: str
    ) -> str:
        """本月记录的口径版本（**混用就拒绝，不挑一版**）。

        * 本月一条记录都没有 → 用当前生效版本（复算出来两个率都是「不适用」，
          但周报结构仍齐备）；
        * 本月记录口径版本一致 → 用那一版；
        * 本月记录口径版本不一致 → 报 ``REPORT_MIXED_RULE_VERSION``；
        * 有记录没写口径版本 → 也报混用（口径版本为空 = 说不清按哪版判的）。
        """

        versions = {str(record.rule_version or "") for record in records}
        if len(versions) > 1:
            listed = "、".join(sorted(versions))
            raise ServiceError(
                f"本月记录的口径版本不一致（{listed}），本月不复算："
                "两版口径算出来的分子分母不能混着比",
                "REPORT_MIXED_RULE_VERSION",
                409,
            )
        only = versions.pop() if versions else ""
        if not only:
            # 台账里还没有登记过口径版本（刚部署、台账是空的）→ 用代码里
            # 现行的那一版。空版本会让复算层拒绝出数（"口径版本为空，不能
            # 复算"），而台账空的时候两个率本来就都是「不适用」，不该报错。
            return str(active_version or RULE_VERSION)
        return only

    # -- 确认动作 -----------------------------------------------------------

    def apply_action(
        self,
        case_key: str,
        action: str,
        *,
        operator: str,
        reason: str = "",
        missing_elements: Sequence[str] = (),
    ) -> dict[str, Any]:
        """执行四个确认动作之一（确认 / 驳回 / 退回补录 / 撤回）。

        非法状态迁移 → 409 + 稳定错误码；缺操作人 / 缺理由 → 400。
        **系统不自动推进**：这里没有任何「默认确认」的分支。
        """

        key = str(case_key or "").strip()
        act = str(action or "").strip()
        if act not in ACTION_ROUTES:
            raise ServiceError(
                f"未知确认动作：{action!r}（可用：{list(ACTION_ROUTES)}）",
                "CONFIRM_ACTION_UNKNOWN",
                400,
            )
        if not str(operator or "").strip():
            raise ServiceError(
                "缺少操作人：确认门只认院感医师的显式动作，系统不自动推进",
                "CONFIRM_OPERATOR_REQUIRED",
                400,
            )

        row = self.store.get_candidate(key)
        if row is None:
            raise ServiceError(f"台账里没有这条候选：{key}", "CANDIDATE_NOT_FOUND", 404)

        record = self._ensure_loaded(row)
        before = record.status
        try:
            if act == ACTION_CONFIRM:
                updated = self.gate.confirm(key, operator, note=reason)
            elif act == ACTION_REJECT:
                updated = self.gate.reject(key, operator, reason)
            elif act == ACTION_RETURN:
                updated = self.gate.return_for_completion(
                    key, operator, missing_elements, reason
                )
            else:
                updated = self.gate.withdraw(key, operator, reason)
        except (ConfirmGateError, StateMachineError) as exc:
            raise ServiceError(str(exc), exc.code, ERROR_HTTP_STATUS.get(exc.code, 400)) from exc

        self._write_back(updated)
        self._persist_ledger()
        self._audit(
            action=act,
            case_key=key,
            operator=operator,
            from_status=before,
            to_status=updated.status,
            reason=reason,
            detail="；".join(missing_elements),
        )
        self._publish_candidate_changed(updated, action=act, operator=operator)

        return {
            "case_key": key,
            "action": act,
            "from_status": before,
            "to_status": updated.status,
            "operator": operator,
            "candidate": self._candidate_view(self.store.get_candidate(key) or {}),
            "history": [entry.to_json() for entry in self.gate.history(key)],
        }

    def submit_report(self, case_key: str, *, operator: str) -> dict[str, Any]:
        """写回院感监测系统（**唯一的外发入口**）。

        * 候选不是 ``confirmed`` → **403** + 明确文案，**出站请求数保持 0**；
        * 出站客户端尚未注入 → 503 + 明确文案（**不假装能上报**）；
        * 写回失败 → 按指数退避重试（超时 / 5xx / 429 才重试，≤2 次），
          重试用尽 → 上报意向转 ``pending``、回执台账记
          ``OUTBOUND_RETRY_EXHAUSTED``，界面顶部告警区出现这条待重投的候选。

        **失败不静默改数据**：候选仍是 ``confirmed``（它仍是漏报率分子里的一条），
        转 ``pending`` 的是上报意向与回执行。
        """

        key = str(case_key or "").strip()
        row = self.store.get_candidate(key)
        if row is None:
            raise ServiceError(f"台账里没有这条候选：{key}", "CANDIDATE_NOT_FOUND", 404)
        if str(row.get("status") or "") != "confirmed":
            raise ServiceError(
                f"候选当前状态是 {row.get('status')!r}，尚未经院感医师确认，"
                "不得写回上报；请先在候选列表里执行「确认」",
                "CONFIRM_GATE_NOT_CONFIRMED",
                403,
            )
        if self.reporter is None:
            raise ServiceError(
                "出站写回客户端尚未接入（本轮只落了确认门与事件流），"
                "请在部署环境配置 INFECTION_REPORT_BASE_URL / INFECTION_REPORT_TOKEN 后重试",
                "OUTBOUND_CLIENT_NOT_CONFIGURED",
                503,
            )

        record = self._ensure_loaded(row)
        self.outbound_calls += 1
        try:
            receipt = self.gate.submit(key, self._ledger_reporter(record, row))
        except (ConfirmGateError, StateMachineError) as exc:
            # 只有**真的调了出站客户端**才记一条 outbound_result ——
            # 没外发过就不该出现「上报结果」事件（界面会误以为上报过）。
            payload: dict[str, Any] = {
                "ok": False,
                "error_code": exc.code,
                "detail": str(exc),
            }
            retry_exc = _find_cause(exc, RetryExhaustedError)
            client_exc = _find_cause(exc, ReportClientError)
            if retry_exc is not None:
                payload.update(
                    {
                        "error_code": retry_exc.code,
                        "last_error_code": retry_exc.last_code,
                        "peer_error_code": retry_exc.peer_error_code,
                        "attempts": retry_exc.attempts,
                        "retry_delays": list(retry_exc.delays),
                        "pending": True,
                    }
                )
            elif client_exc is not None:
                payload.update(
                    {
                        "error_code": client_exc.code,
                        "peer_error_code": client_exc.peer_error_code,
                        "pending": True,
                    }
                )
            self.hub.publish(EVENT_OUTBOUND_RESULT, case_key=key, data=payload)
            code = payload.get("error_code") or exc.code
            raise ServiceError(
                str(exc),
                str(code),
                ERROR_HTTP_STATUS.get(str(code), ERROR_HTTP_STATUS.get(exc.code, 502)),
            ) from exc
        # 写回成功 → 候选转「已上报」（以回执号为凭），落台账并推事件。
        updated = self.gate.store.get(key)
        if updated is not None:
            self._write_back(updated)
            self._persist_ledger()
            self._audit(
                action="report",
                case_key=key,
                operator=operator or updated.reported_by,
                from_status=STATUS_CONFIRMED,
                to_status=updated.status,
                reason="",
                detail=f"回执号 {receipt}",
            )
            self._publish_candidate_changed(updated, action="report", operator=operator)
        self.hub.publish(
            EVENT_OUTBOUND_RESULT,
            case_key=key,
            data={"ok": True, "receipt": receipt, "operator": operator},
        )
        return {"case_key": key, "receipt": receipt, "operator": operator}

    def retry_report(self, case_key: str, *, operator: str) -> dict[str, Any]:
        """**重投**：对一条「登记了要报、但没报成」的候选再发一次。

        与 :meth:`submit_report` 的差别是**前置判据不同**：

        * :meth:`submit_report` —— 首次写回；候选只要是 ``confirmed`` 就能发；
        * 本方法 —— **只对有待重投回执的候选发**：回执台账里那一行
          必须存在且**还没拿到回执号**（``receipt = ''`` 且状态落在
          ``pending`` / ``failed``），否则没有可重投的东西。

        **同幂等键不产生第二条上报记录** —— 回执台账的幂等键唯一索引 +
        写前检查双保险（见 :meth:`infection_scan.store.Store.ensure_report`）；
        重投成功则把**原来那一行**补上回执号，不新增一行。

        **失败不静默改数据**：重投仍失败 → 候选**仍是 ``confirmed``**
        （它仍是漏报率分子里的一条），回执行留 ``failed``，告警区继续挂着。
        """

        key = str(case_key or "").strip()
        row = self.store.get_candidate(key)
        if row is None:
            raise ServiceError(f"台账里没有这条候选：{key}", "CANDIDATE_NOT_FOUND", 404)

        pending = self._pending_report_row(row)
        if pending is None:
            raise ServiceError(
                f"候选 {key} 没有待重投的上报（要么还没登记过上报，"
                "要么已经拿到回执号上报成功了）；请先在候选列表里执行「确认并上报」",
                "OUTBOUND_NOTHING_TO_RETRY",
                409,
            )

        # 重投走的是**同一条**写回主路径 —— 退避重试、幂等键、回执台账、
        # 事件推送全部复用，不另开一条旁路。
        result = self.submit_report(key, operator=operator)
        result["retried"] = True
        result["attempts"] = int(pending.get("attempts") or 0)
        return result

    def _pending_report_row(self, row: Mapping[str, Any]) -> dict[str, Any] | None:
        """回执台账里这条候选「还没报成」的那一行（没有则 ``None``）。"""

        idem = str(row.get("idempotency_key") or "").strip()
        if not idem:
            return None
        try:
            report = self.store.report_row(idem)
        except StoreError:
            return None
        if not report:
            return None
        if str(report.get("receipt") or "").strip():
            return None  # 已经拿到回执号 —— 报成功了，没什么可重投
        if str(report.get("status") or "") not in ("pending", "failed"):
            return None
        return dict(report)

    # -- 写回失败恢复 --------------------------------------------------------

    def _ledger_reporter(
        self, record: CandidateRecord, row: Mapping[str, Any]
    ) -> Callable[[Any], str]:
        """把出站写回包成「退避重试 + 回执台账留痕」的一次性提交。

        * **回执台账**：发之前先登记一行（幂等键唯一索引 + 写前检查，
          同键重投**不会**产生第二条）；成功补回执号与上报时刻，
          失败补错误码 / 对端原码 / 重试次数 / 退避序列；
        * **退避重试**：超时 / 5xx / 429 才重试，4xx 一次都不试。
        """

        case_key = str(getattr(record, "case_key", "") or "")
        idem = str(getattr(record, "idempotency_key", "") or row.get("idempotency_key") or "")
        period = str(getattr(record, "period", "") or row.get("period") or "")
        rule_version = str(getattr(record, "rule_version", "") or row.get("rule_version") or "")

        def _submit(_candidate: Any = None) -> str:
            # 1) 登记回执行（同幂等键只留一条 —— 双保险）
            try:
                self.store.ensure_report(
                    idempotency_key=idem,
                    case_key=case_key,
                    period=period,
                    rule_version=rule_version,
                    status="pending",
                )
            except StoreError as exc:
                raise ServiceError(str(exc), exc.code, 500) from exc

            def _one_shot() -> str:
                self.outbound_attempts += 1
                return str(self.reporter(record))

            # 2) 退避重试
            try:
                outcome = submit_with_retry(
                    _one_shot,
                    policy=self.retry_policy,
                    sleep_fn=self.sleep_fn,
                )
            except RetryExhaustedError as exc:
                self._record_failed_write_back(
                    idem,
                    error_code=exc.code,
                    detail=exc.detail or str(exc),
                    attempts=exc.attempts,
                    peer_error_code=exc.peer_error_code,
                    retry_delays=",".join(f"{value:g}" for value in exc.delays),
                )
                raise
            except ReportClientError as exc:
                # 业务错误（不重试）：原样带出对端错误码，落台账。
                self._record_failed_write_back(
                    idem,
                    error_code=exc.code,
                    detail=str(exc.detail or exc.message)[:200],
                    attempts=1,
                    peer_error_code=str(getattr(exc, "peer_error_code", "") or ""),
                    retry_delays="",
                )
                raise
            # 3) 成功 → 补回执号与上报时刻
            self._record_successful_write_back(idem, outcome.receipt, outcome.attempts, outcome.delays_text)
            return outcome.receipt

        return _submit

    def _record_failed_write_back(
        self,
        idempotency_key: str,
        *,
        error_code: str,
        detail: str,
        attempts: int,
        peer_error_code: str,
        retry_delays: str,
    ) -> None:
        """写回失败 → 回执台账记一行（**不静默改数据**）。

        ``attempts`` 是**累计**的：同幂等键重投时往上加 —— 院方要看到的是
        「这一条已经试过几次了」，而不是「最近这一次试了几次」。
        """

        try:
            self.store.update_report(
                idempotency_key,
                status="failed",
                error_code=error_code,
                detail=detail[:200],
                attempts=self._prior_attempts(idempotency_key) + attempts,
                peer_error_code=peer_error_code,
                retry_delays=retry_delays,
                last_attempt_at=_now_text(),
                request_summary=self._request_summary(),
                response_summary=self._response_summary(),
            )
        except StoreError as exc:
            # 台账写不进去不能把上报结果吞掉：记成一条摄入失败事件，界面能看到。
            self.publish_ingest_failed(
                error_code=exc.code,
                carrier="reports",
                detail=f"回执台账写入失败：{idempotency_key}",
            )

    def _record_successful_write_back(
        self,
        idempotency_key: str,
        receipt: str,
        attempts: int,
        retry_delays: str,
    ) -> None:
        """写回成功 → 回执台账补回执号与上报时刻（**回执号是「已上报」的凭**）。"""

        try:
            self.store.update_report(
                idempotency_key,
                status="reported",
                receipt=receipt,
                reported_at=_now_text(),
                attempts=self._prior_attempts(idempotency_key) + attempts,
                retry_delays=retry_delays,
                last_attempt_at=_now_text(),
                request_summary=self._request_summary(),
                response_summary=self._response_summary(),
            )
        except StoreError as exc:
            self.publish_ingest_failed(
                error_code=exc.code,
                carrier="reports",
                detail=f"回执台账写入失败：{idempotency_key}",
            )

    def _prior_attempts(self, idempotency_key: str) -> int:
        """这一行此前累计的尝试次数（读不到就当 0）。"""

        try:
            row = self.store.report_row(idempotency_key)
        except StoreError:
            return 0
        if not row:
            return 0
        return int(row.get("attempts") or 0)

    def _request_summary(self) -> str:
        """出站请求摘要（**字段名 + sha256 + 字段数，不含明文**）。"""

        summary = getattr(self.reporter, "last_request_summary", None)
        if not isinstance(summary, Mapping) or not summary:
            return ""
        try:
            return json.dumps(dict(summary), ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError):
            return ""

    def _response_summary(self) -> str:
        """出站响应摘要（HTTP 状态 + 对端错误码）。"""

        return str(getattr(self.reporter, "last_response_summary", "") or "")

    def pending_alerts(self) -> dict[str, Any]:
        """界面顶部告警区：**待重投**的写回（色 + 图标 + 文字三重表达）。

        没有待重投时返回空列表 + 一条 ``warnings``（界面据此收起告警区，
        而不是显示「0 条」的空壳）。
        """

        try:
            rows = self.store.pending_write_backs()
        except StoreError as exc:
            raise ServiceError(str(exc), exc.code, 500) from exc
        alerts = build_pending_alerts(rows)
        warnings: list[str] = []
        if not alerts:
            warnings.append("当前没有待重投的上报")
        return {
            "items": [item.as_dict() for item in alerts],
            "total": len(alerts),
            "warnings": warnings,
        }

    # -- 判定链与事件 -------------------------------------------------------

    def run_chain_for(
        self, record: Any, *, period: str | None = None, register: bool = True
    ) -> dict[str, Any]:
        """跑一条判定链，每判完一个要素就往事件总线推一条 ``step_done``。

        候选级结论出来后落台账（``register=True``），并推一条
        ``candidate_changed``。**推送失败不影响判定**（回调抛错只记
        ``notices``，与判定链 runner 的纪律一致）。

        ``period``（监测月份）默认取**送检日期所在月** —— 监测以标本采集
        为准；调用方可以显式传入覆盖（院方口径另有规定时以院方为准）。
        """

        notices: list[str] = []
        period_text = str(period or "").strip() or _period_of(record)

        def _on_step(step: ChainStep) -> None:
            verdict = step.verdict
            try:
                self.hub.publish(
                    EVENT_STEP_DONE,
                    case_key=record.case_key,
                    element=step.element,
                    verdict=verdict.verdict,
                    basis_ref=verdict.basis_ref,
                    duration_ms=step.duration_ms,
                    data={
                        "step_number": step.step_number,
                        "status": step.status,
                        "source_views": list(verdict.source_views),
                        "rule_version": verdict.rule_version,
                        "error_code": step.error.error_code if step.error else "",
                    },
                )
            except Exception as exc:  # noqa: BLE001 - 推送失败不影响判定
                notices.append(f"第 {step.step_number} 步（{step.element}）推送失败：{exc}")

        result = run_chain(record, on_step=_on_step)
        self._persist_steps(record, result, period=period_text)

        candidate_ref = ""
        if register:
            candidate_ref = self._register_candidate(record, result, period=period_text)

        summary_verdict = getattr(result.summary, "verdict", None)
        return {
            "case_key": record.case_key,
            "period": period_text,
            "verdict": str(getattr(summary_verdict, "verdict", "") or ""),
            "basis_ref": str(getattr(summary_verdict, "basis_ref", "") or ""),
            "steps": [step.as_row() for step in result.steps],
            "status": result.status,
            "total_duration_ms": result.total_duration_ms,
            "candidate_ref": candidate_ref,
            "notices": notices + list(result.notices),
        }

    def publish_ingest_failed(
        self,
        *,
        error_code: str,
        carrier: str = "",
        detail: str = "",
        case_key: str = "",
        retryable: bool = False,
    ) -> StreamEvent:
        """一路摄入失败 → 推一条 ``ingest_failed``（界面顶部告警区用）。"""

        return self.hub.publish(
            EVENT_INGEST_FAILED,
            case_key=case_key,
            data={
                "error_code": str(error_code or ""),
                "carrier": str(carrier or ""),
                "detail": str(detail or ""),
                "retryable": bool(retryable),
            },
        )

    def publish_candidate_changed(
        self, record: Mapping[str, Any], *, action: str = "", operator: str = ""
    ) -> StreamEvent:
        """候选状态变了 → 推一条 ``candidate_changed``。"""

        return self._publish_candidate_changed(record, action=action, operator=operator)

    # -- 内部 ---------------------------------------------------------------

    def _publish_candidate_changed(
        self, record: Any, *, action: str = "", operator: str = ""
    ) -> StreamEvent:
        """候选状态变了 → 推一条 ``candidate_changed``（界面据此刷新列表与进度带）。"""

        payload = record.to_json() if hasattr(record, "to_json") else dict(record)
        return self.hub.publish(
            EVENT_CANDIDATE_CHANGED,
            case_key=str(payload.get("case_key") or ""),
            verdict=str(payload.get("verdict") or ""),
            basis_ref=str(payload.get("basis_ref") or ""),
            data={
                "action": action,
                "operator": operator,
                "status": payload.get("status", ""),
                "period": payload.get("period", ""),
                "dept_code": payload.get("dept_code", ""),
                "dept_name": payload.get("dept_name", ""),
                "missing_elements": list(payload.get("missing_elements") or ()),
            },
        )

    def _ensure_loaded(self, row: Mapping[str, Any]) -> CandidateRecord:
        """把台账行装进确认门（**按需**装载，不全表灌）。"""

        key = str(row.get("case_key") or "").strip()
        existing = self.gate.store.get(key)
        if existing is not None:
            return existing
        record = self._row_to_record(row)
        self.gate.store.put(record)
        return record

    @staticmethod
    def _row_to_record(row: Mapping[str, Any]) -> CandidateRecord:
        """台账行 → 确认门里的候选记录。"""

        def _tuple(name: str) -> tuple[str, ...]:
            raw = row.get(name) or ()
            if isinstance(raw, str):
                return tuple(x for x in raw.split(";") if x)
            return tuple(str(x) for x in raw)

        return CandidateRecord(
            case_key=str(row.get("case_key") or "").strip(),
            period=str(row.get("period") or "").strip(),
            rule_version=str(row.get("rule_version") or "").strip(),
            idempotency_key=str(row.get("idempotency_key") or "").strip(),
            verdict=str(row.get("verdict") or "").strip(),
            basis_ref=str(row.get("basis_ref") or "").strip(),
            missing_elements=_tuple("missing_elements"),
            status=str(row.get("status") or "draft").strip(),
            confirmed_by=str(row.get("confirmed_by") or ""),
            confirmed_at=str(row.get("confirmed_at") or ""),
            reported_by=str(row.get("reported_by") or ""),
            reported_at=str(row.get("reported_at") or ""),
            receipt=str(row.get("receipt") or ""),
            rejected_reason=str(row.get("rejected_reason") or ""),
            withdrawn_reason=str(row.get("withdrawn_reason") or ""),
            returned_elements=_tuple("returned_elements"),
            payload=str(row.get("payload") or ""),
            updated_at=str(row.get("updated_at") or ""),
        )

    def _write_back(self, record: CandidateRecord) -> None:
        """把状态推进的结果写回台账（状态类列，白名单内）。"""

        self.store.update_candidate(
            record.case_key,
            status=record.status,
            confirmed_by=record.confirmed_by,
            confirmed_at=record.confirmed_at,
            reported_by=record.reported_by,
            reported_at=record.reported_at,
            receipt=record.receipt,
            rejected_reason=record.rejected_reason,
            withdrawn_reason=record.withdrawn_reason,
            returned_elements=record.returned_elements,
            verdict=record.verdict,
            basis_ref=record.basis_ref,
        )

    def _audit(
        self,
        *,
        action: str,
        case_key: str,
        operator: str,
        from_status: str,
        to_status: str,
        reason: str = "",
        detail: str = "",
    ) -> None:
        """审计表追加一行（**只增不改**）。"""

        try:
            self.store.append_audit(
                action=action,
                case_key=case_key,
                actor=operator,
                subject=SUBJECT_CANDIDATE,
                from_status=from_status,
                to_status=to_status,
                reason=reason,
                detail=detail,
            )
        except StoreError:
            # 审计写不进去不能把业务动作回滚 —— 但也不能静默吞掉：
            # 记成一条摄入失败事件，界面告警区能看到。
            self.publish_ingest_failed(
                error_code="STORE_AUDIT_WRITE_FAILED",
                carrier="audit_log",
                detail=f"审计追加失败：{action} / {case_key}",
            )

    def _persist_steps(self, record: Any, result: Any, *, period: str = "") -> None:
        """判定链的每一步落进步骤账（**只增不改**）。

        同一 ``(case_key, 要素, 口径版本)`` 重判一次 → **追加**一行、
        ``revision`` 递增，旧行一个字都不改（口径升版后要能并排比两版结论）。
        """

        case_key = str(record.case_key)
        for step in result.steps:
            rule_version = step.verdict.rule_version
            existing = self.store.verdict_steps_for(case_key, rule_version=rule_version)
            revision = 1 + sum(1 for row in existing if row["element"] == step.element)
            try:
                self.store.append_verdict_step(
                    {
                        "case_key": case_key,
                        "period": period,
                        "element": step.element,
                        "verdict": step.verdict.verdict,
                        "basis_ref": step.verdict.basis_ref,
                        "source_views": list(step.verdict.source_views),
                        "duration_ms": step.duration_ms,
                        "error": step.error.message if step.error else "",
                        "rule_id": step.verdict.rule_id,
                        "rule_version": rule_version,
                        "step_number": step.step_number,
                        "status": step.status,
                        "revision": revision,
                        # **要素级缺口明细**：三元组（缺哪个要素 / 缺在哪张表 /
                        # 依据哪一条款）随步骤一起落账 —— 界面证据卡要能点回
                        # 「缺哪一个字段、哪张表没取到、依据哪一节」，只落要素名
                        # 是不够的。取自判定层的 evidence_triples（同一份语义）。
                        "payload": json.dumps(
                            {
                                "triples": [
                                    triple.as_row()
                                    for triple in evidence_triples(step.verdict)
                                ],
                                "detail": step.verdict.detail,
                            },
                            ensure_ascii=False,
                        ),
                    }
                )
            except StoreError as exc:
                self.publish_ingest_failed(
                    error_code=exc.code,
                    carrier="verdict_steps",
                    detail=str(exc),
                    case_key=case_key,
                )

    def _register_candidate(self, record: Any, result: Any, *, period: str = "") -> str:
        """判定链跑完 → 落候选台账（幂等：同一幂等键只留一条）。"""

        summary = getattr(result, "summary", None)
        verdict = getattr(summary, "verdict", None)
        verdict_value = str(getattr(verdict, "verdict", "") or "")
        basis_ref = str(getattr(verdict, "basis_ref", "") or "")
        missing = tuple(getattr(summary, "missing_elements", ()) or ())
        case_key = str(record.case_key)
        rule_version = str(getattr(result, "rule_version", "") or "")
        idempotency_key = f"{case_key}|{period}|{rule_version}"
        payload = {
            "case_key": case_key,
            "period": period,
            "dept_code": str(getattr(record, "dept_code", "") or ""),
            "dept_name": str(getattr(record, "dept_name", "") or ""),
            "rule_version": rule_version,
            "idempotency_key": idempotency_key,
            "verdict": verdict_value,
            "basis_ref": basis_ref,
            "missing_elements": list(missing),
            # 病原体名称：周报的「科室感染谱」按它统计分布（不是患者明细）
            "pathogen_names": _pathogen_names(record),
            "status": "draft",
        }
        try:
            created = self.store.save_candidate(payload)
        except StoreError as exc:
            self.publish_ingest_failed(
                error_code=exc.code,
                carrier="candidates",
                detail=str(exc),
                case_key=case_key,
            )
            return ""
        if created:
            row = self.store.get_candidate(case_key)
            if row is not None:
                self._publish_candidate_changed(row, action="register", operator="system")
        return idempotency_key

    def _legal_actions(self, row: Mapping[str, Any]) -> tuple[str, ...]:
        """当前状态下界面可点的动作（按钮可用性判断）。"""

        from .confirm.state_machine import legal_actions

        try:
            return tuple(legal_actions(str(row.get("status") or "")))
        except StateMachineError:
            return ()

    @staticmethod
    def _candidate_view(
        row: Mapping[str, Any], write_back_status: str = ""
    ) -> dict[str, Any]:
        """台账行 → 界面用的候选视图（字段名直白，不带内部细节）。

        ``write_back_status`` 是**写回状态**（与候选的生命周期状态分开）：
        ``pending`` = 已确认但上报没成功、待重投；空串 = 没有待重投的写回。
        """

        return {
            "case_key": str(row.get("case_key") or ""),
            "period": str(row.get("period") or ""),
            "dept_code": str(row.get("dept_code") or ""),
            "dept_name": str(row.get("dept_name") or ""),
            "rule_version": str(row.get("rule_version") or ""),
            "verdict": str(row.get("verdict") or ""),
            "basis_ref": str(row.get("basis_ref") or ""),
            "source_views": list(row.get("source_views") or ()),
            "missing_elements": list(row.get("missing_elements") or ()),
            "conflict_items": list(row.get("conflict_items") or ()),
            "pathogen_names": list(row.get("pathogen_names") or ()),
            "status": str(row.get("status") or ""),
            "confirmed_by": str(row.get("confirmed_by") or ""),
            "confirmed_at": str(row.get("confirmed_at") or ""),
            "receipt": str(row.get("receipt") or ""),
            "write_back_status": str(write_back_status or ""),
            "updated_at": str(row.get("updated_at") or ""),
        }

    def _pending_write_back_keys(self) -> dict[str, str]:
        """待重投的写回：``{幂等键: 'pending'}``（界面状态列与告警区共用）。"""

        try:
            rows = self.store.pending_write_backs()
        except StoreError:
            return {}
        return {
            str(row.get("idempotency_key") or ""): "pending"
            for row in rows
            if str(row.get("idempotency_key") or "")
        }

    @staticmethod
    def _element_views(steps: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """步骤账 → 要素级结论视图（每个要素取最新一条）。

        ``triples`` 是**要素级缺口明细**（「缺哪个要素 / 缺在哪张表 / 依据哪
        一条款」三元组），随步骤一起落账；读不出来的（早期落账的行没有
        payload）就返回空列表 —— **不猜、不补**。
        """

        latest: dict[str, dict[str, Any]] = {}
        for step in steps:
            element = str(step.get("element") or "")
            if not element:
                continue
            latest[element] = {
                "element": element,
                "verdict": str(step.get("verdict") or ""),
                "basis_ref": str(step.get("basis_ref") or ""),
                "source_views": list(step.get("source_views") or ()),
                "duration_ms": float(step.get("duration_ms") or 0.0),
                "status": str(step.get("status") or ""),
                "error": str(step.get("error") or ""),
                "rule_version": str(step.get("rule_version") or ""),
                "step_number": int(step.get("step_number") or 0),
                "triples": _step_triples(step),
                "detail": str(_step_payload(step).get("detail") or ""),
            }
        return list(latest.values())


# ---------------------------------------------------------------------------
# FastAPI 应用
# ---------------------------------------------------------------------------


def _now_text() -> str:
    """当前时刻（``YYYY-MM-DD HH:MM:SS``）—— 回执台账的上报时刻。"""

    import datetime as dt

    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _step_payload(step: Mapping[str, Any]) -> dict[str, Any]:
    """步骤行的 ``payload`` 列 → 字典（读不出就当空字典，不猜）。

    ``payload`` 是步骤账里的**附加说明位**（本轮存要素级缺口三元组）。
    早期落账的行没有这一列内容 —— 那就返回空字典，界面显示「无明细」，
    不用默认值伪造。
    """

    raw = step.get("payload")
    if not raw:
        return {}
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _step_triples(step: Mapping[str, Any]) -> list[dict[str, Any]]:
    """步骤行的缺口三元组列表（缺哪个要素 / 缺在哪张表 / 依据哪一条款）。"""

    triples = _step_payload(step).get("triples")
    if not isinstance(triples, list):
        return []
    return [dict(item) for item in triples if isinstance(item, dict)]


def _find_cause(exc: BaseException, kind: type) -> BaseException | None:
    """顺着 ``__cause__`` 链找**第一个**指定类型的异常（找不到返回 ``None``）。

    确认门会把出站异常包成 ``ConfirmGateError``（``from exc``），
    服务层要从这条链里把**重试耗尽**那个错捞出来（带 attempts / 对端原码）。
    注意不能只取链尾（根因）—— 根因是原始的传输错误，而「重试耗尽」才是
    本轮要对外表达的结论。
    """

    current: BaseException | None = exc
    seen = 0
    while current is not None and seen < 10:
        if isinstance(current, kind):
            return current
        current = current.__cause__
        seen += 1
    return None


def _error_response(exc: ServiceError) -> "tuple[int, dict[str, Any]]":
    """服务层错误 → 统一错误体（稳定错误码 + 一句人话 + 修复建议）。

    **修复建议与 ``docs/error-codes.md`` 同源**：建议文案取自
    ``error_codes.hint_for()``（错误码注册表），文档也是从同一份注册表
    生成的 —— 界面弹出来的建议动作与院感科手里那张表对得上。
    """

    return exc.status, {
        "ok": False,
        "error_code": exc.code,
        "message": str(exc),
        "hint": _hint_for(exc.code),
    }


def _hint_for(code: str) -> str:
    """错误码 → 院方可执行的处理动作（注册表真源；未知码给通用兜底）。"""

    from . import error_codes

    return error_codes.hint_for(code) or "按接口说明补齐参数后重试"


#: 稳定错误码 → 一句可操作的修复建议。
#:
#: **建议文案的真源在 ``error_codes`` 注册表**（``error_codes.hint_for()``），
#: ``docs/error-codes.md`` 由同一份注册表生成 —— 界面与文档不会各写一套。
#: 本模块不再自带一份文案表，避免两处漂移。


def create_app(
    *,
    service: InfectionScanService | None = None,
    config: Config | None = None,
    hub: EventHub | None = None,
    reporter: Reporter | None = None,
    static_dir: str | Path | None = None,
) -> Any:
    """建 FastAPI 应用（常驻服务的入口）。

    * ``service`` —— 已建好的业务层（测试直接注入现成的台账与服务）；
    * 都不给时按环境变量现建：状态库取 ``$INFECTION_SCAN_DB``、端口取
      ``$INFECTION_SCAN_PORT``。
    """

    from fastapi.responses import JSONResponse, StreamingResponse
    from fastapi.staticfiles import StaticFiles

    if service is None:
        cfg = config or Config.from_env()
        service = InfectionScanService(
            store_from_config(cfg),
            hub=hub,
            reporter=reporter,
            confirm_ledger_path=cfg.infection_scan_confirm_ledger,
            inbox_dir=cfg.infection_scan_inbox,
        )
    elif service.inbox_dir == "":
        # 测试直接注入服务层时，投递目录仍要从配置里取（空态要告诉检验科
        # 「把文件放进哪」—— 没有这个目录，检验科只能打电话问）。
        try:
            cfg = config or Config.from_env()
        except Exception:  # noqa: BLE001 - 配置读不到不阻断服务启动
            cfg = None
        if cfg is not None:
            service.inbox_dir = cfg.infection_scan_inbox

    app = FastAPI(
        title="医院感染监测漏报筛查系统",
        description="确认门（REST）+ 判定链逐步推送（SSE）",
        version="0.1.0",
    )
    app.state.service = service

    # -- REST：候选 --------------------------------------------------------

    @app.get("/api/meta")
    def read_meta() -> Any:
        """界面取值面：科室 / 监测月份 / 状态 / 结论词表、投递目录、口径版本。

        **放在 ``/api/candidates/{case_key}`` 之前注册**：路由按声明顺序
        匹配，写在后面会被 ``{case_key}`` 抢走（``facets`` 会被当成病例主键）。
        """

        try:
            payload = service.meta()
        except ServiceError as exc:
            status_code, body = _error_response(exc)
            return JSONResponse(status_code=status_code, content=body)
        return {"ok": True, **payload}

    @app.get("/api/candidates")
    def list_candidates(
        period: str | None = None,
        dept: str | None = None,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Any:
        """候选列表（按月份 / 科室 / 状态过滤 + 分页）。"""

        try:
            payload = service.list_candidates(
                period=period,
                dept_code=dept,
                status=status,
                limit=limit,
                offset=offset,
            )
        except ServiceError as exc:
            status_code, body = _error_response(exc)
            return JSONResponse(status_code=status_code, content=body)
        return {"ok": True, **payload}

    @app.get("/api/alerts")
    def list_alerts() -> Any:
        """顶部告警区：待重投的写回（色 + 图标 + 文字三重表达）。"""

        try:
            payload = service.pending_alerts()
        except ServiceError as exc:
            status_code, body = _error_response(exc)
            return JSONResponse(status_code=status_code, content=body)
        return {"ok": True, **payload}

    @app.get("/api/candidates/{case_key}")
    def get_candidate(case_key: str) -> Any:
        """单个候选：要素级证据 + 步骤序列 + 确认留痕。"""

        try:
            payload = service.get_candidate(case_key)
        except ServiceError as exc:
            status_code, body = _error_response(exc)
            return JSONResponse(status_code=status_code, content=body)
        return {"ok": True, **payload}

    # -- REST：上报台账（已确认 / 已上报）------------------------------------

    @app.get("/api/ledger")
    def list_ledger(
        period: str | None = None,
        dept: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Any:
        """上报台账：按监测月份分区列出已确认 / 已上报记录。

        **分区**：``period`` 为空 = 全部月份；``periods`` 里给的是台账里
        实际出现过的月份（界面的月份下拉直接用它）。
        """

        try:
            payload = service.list_ledger(
                period=period,
                dept_code=dept,
                limit=limit,
                offset=offset,
            )
        except ServiceError as exc:
            status_code, body = _error_response(exc)
            return JSONResponse(status_code=status_code, content=body)
        return {"ok": True, **payload}

    # -- REST：周报与导出 ----------------------------------------------------

    @app.get("/api/report")
    def weekly_report(period: str | None = None) -> Any:
        """周报结构：漏报率 + 发病例次率 + 已确认例次数 + 科室感染谱 + 逐例回放入口 + 口径版本。

        **不出半份周报**：必备字段缺任一 → 400 + ``REPORT_FIELD_MISSING``。
        """

        try:
            payload = service.weekly_report(period=period)
        except ServiceError as exc:
            status_code, body = _error_response(exc)
            return JSONResponse(status_code=status_code, content=body)
        return {"ok": True, "report": payload}

    def _export(fmt: str, period: str | None) -> Any:
        """导出周报（CSV / HTML）—— 命中 PII 黑名单则不发出。"""

        from fastapi.responses import Response

        try:
            content, media_type, filename = service.export_report(
                period=period, fmt=fmt
            )
        except ServiceError as exc:
            status_code, body = _error_response(exc)
            return JSONResponse(status_code=status_code, content=body)
        return Response(
            content=content.encode("utf-8"),
            media_type=media_type,
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.get("/api/report/export.csv")
    def export_report_csv(period: str | None = None) -> Any:
        """导出逐例清单 CSV（Excel 双击打开不乱码）。"""

        return _export("csv", period)

    @app.get("/api/report/export.html")
    def export_report_html(period: str | None = None) -> Any:
        """导出完整周报 HTML（单文件，可直接发科室）。"""

        return _export("html", period)

    # -- REST：四个确认动作 -------------------------------------------------

    def _action(case_key: str, action: str, body: Mapping[str, Any]) -> Any:
        operator = str(body.get("operator") or "").strip()
        reason = str(body.get("reason") or "").strip()
        missing = body.get("missing_elements") or []
        if isinstance(missing, str):
            missing = [missing]
        try:
            payload = service.apply_action(
                case_key,
                action,
                operator=operator,
                reason=reason,
                missing_elements=[str(x) for x in missing],
            )
        except ServiceError as exc:
            status_code, error_body = _error_response(exc)
            return JSONResponse(status_code=status_code, content=error_body)
        return {"ok": True, **payload}

    @app.post("/api/candidates/{case_key}/confirm")
    def confirm(case_key: str, body: Mapping[str, Any] | None = None) -> Any:
        """医师确认：草稿 → 院内事实（漏报率只认这一类）。"""

        return _action(case_key, ACTION_CONFIRM, body or {})

    @app.post("/api/candidates/{case_key}/reject")
    def reject(case_key: str, body: Mapping[str, Any] | None = None) -> Any:
        """医师驳回：不是感染病例（终态，必填理由）。"""

        return _action(case_key, ACTION_REJECT, body or {})

    @app.post("/api/candidates/{case_key}/return")
    def return_for_completion(case_key: str, body: Mapping[str, Any] | None = None) -> Any:
        """退回补录：写明「需补哪些要素」（必填）。"""

        return _action(case_key, ACTION_RETURN, body or {})

    @app.post("/api/candidates/{case_key}/withdraw")
    def withdraw(case_key: str, body: Mapping[str, Any] | None = None) -> Any:
        """撤回：保留原记录，不物理删除（必填理由）。"""

        return _action(case_key, ACTION_WITHDRAW, body or {})

    @app.post("/api/candidates/{case_key}/report")
    def report(case_key: str, body: Mapping[str, Any] | None = None) -> Any:
        """写回院感监测系统（未确认 → 403，出站请求数保持 0）。"""

        payload = body or {}
        operator = str(payload.get("operator") or "").strip()
        try:
            result = service.submit_report(case_key, operator=operator)
        except ServiceError as exc:
            status_code, error_body = _error_response(exc)
            return JSONResponse(status_code=status_code, content=error_body)
        return {"ok": True, **result}

    @app.post("/api/candidates/{case_key}/retry")
    def retry(case_key: str, body: Mapping[str, Any] | None = None) -> Any:
        """重投：对「登记了要报、但没报成」的候选再发一次。

        * 没有待重投的回执（还没登记过 / 已报成功）→ **409** + 明确文案；
        * 重投走的是**同一条**写回主路径（退避重试 / 幂等键 / 回执台账复用）；
        * 重投成功 → 拿到回执号，候选转 ``reported``，告警区不再响。
        """

        payload = body or {}
        operator = str(payload.get("operator") or "").strip()
        try:
            result = service.retry_report(case_key, operator=operator)
        except ServiceError as exc:
            status_code, error_body = _error_response(exc)
            return JSONResponse(status_code=status_code, content=error_body)
        return {"ok": True, **result}

    # -- SSE：事件流 --------------------------------------------------------

    @app.get("/api/stream")
    async def stream(
        request: Request,
        last_event_id: int | None = None,
        limit: int = DEFAULT_STREAM_MAX_EVENTS,
        idle_timeout_s: float | None = None,
    ) -> Any:
        """判定链步骤 / 候选变更事件流（SSE）。

        断线重连：客户端带 ``Last-Event-ID``（或 ``?last_event_id=``）回来，
        服务端把错过的事件**补齐**再继续推；缓冲区已滚动导致补不齐时，先推
        一条 ``stream_gap`` 控制事件说明缺了多少条。

        ``limit`` —— 本次连接最多推多少条事件（0 = 不限），给冒烟测试与
        巡检脚本一个确定的出口；``idle_timeout_s`` —— 多久没有新事件就断开
        （0 = 一直挂着），让反向代理能回收连接。
        """

        marker = _resolve_last_event_id(request, last_event_id)
        poll_s = _resolve_poll_seconds()
        max_events = max(0, int(limit or 0))
        idle_s = _resolve_idle_timeout(idle_timeout_s)

        async def _generator():
            cursor = marker
            sent = 0
            gap = service.hub.make_gap_event(cursor)
            if gap is not None:
                # 先把「补不齐」这件事说清楚，再推还能补上的事件。
                # cursor **不动** —— 缓冲区里剩下的事件照样要送到客户端。
                yield gap.to_sse()
                sent += 1
                if max_events and sent >= max_events:
                    return
            idle_deadline = time.monotonic() + idle_s if idle_s > 0 else None
            while True:
                if await request.is_disconnected():
                    return
                events = service.hub.events_after(cursor)
                if events:
                    for event in events:
                        yield event.to_sse()
                        cursor = event.id
                        sent += 1
                        if max_events and sent >= max_events:
                            return
                    if idle_deadline is not None:
                        idle_deadline = time.monotonic() + idle_s
                    continue
                if idle_deadline is not None:
                    remaining = idle_deadline - time.monotonic()
                    if remaining <= 0:
                        return
                    await asyncio.sleep(min(poll_s, remaining))
                else:
                    await asyncio.sleep(poll_s)

        return StreamingResponse(
            _generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    # -- 运维 ---------------------------------------------------------------

    @app.get("/api/health")
    def health() -> Any:
        """存活探针（不含任何业务明细）。"""

        return {
            "ok": True,
            "events": {
                "latest_id": service.hub.latest_id,
                "buffer_size": service.hub.buffer_size,
                "dropped": service.hub.dropped_count,
            },
            "event_types": list(BUSINESS_EVENT_TYPES),
        }

    # -- 静态页 -------------------------------------------------------------

    root = Path(static_dir) if static_dir else _default_static_dir()
    if root.is_dir():
        # 挂在最后：API 路由先匹配，剩下的路径（/、/tokens.css、/app.js…）
        # 交给静态目录。index.html 里的相对路径因此原样可用。
        app.mount("/", StaticFiles(directory=str(root), html=True), name="static")

    return app


def _default_static_dir() -> Path:
    """默认静态目录：包同级项目根下的 ``web/static``。"""

    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / "web" / "static"
        if candidate.is_dir():
            return candidate
    return here.parent / "web" / "static"


def _resolve_last_event_id(request: Any, explicit: int | None) -> int:
    """取断点位置：``Last-Event-ID`` 头优先，其次 ``?last_event_id=``。"""

    header = ""
    try:
        header = str(request.headers.get("last-event-id") or "").strip()
    except Exception:  # noqa: BLE001 - 请求对象异常时按「从头开始」处理
        header = ""
    raw = header or ("" if explicit is None else str(explicit))
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 0


def _resolve_poll_seconds() -> float:
    """事件轮询间隔（环境变量可调；非法值回落默认）。"""

    raw = str(os.environ.get("INFECTION_SCAN_STREAM_POLL_S") or "").strip()
    if not raw:
        return DEFAULT_STREAM_POLL_S
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_STREAM_POLL_S
    return value if value > 0 else DEFAULT_STREAM_POLL_S


def _resolve_idle_timeout(explicit: float | None) -> float:
    """空闲断开上限（参数优先，其次环境变量，最后默认；0 = 不主动断开）。"""

    if explicit is not None:
        try:
            value = float(explicit)
        except (TypeError, ValueError):
            value = DEFAULT_STREAM_IDLE_TIMEOUT_S
        return max(0.0, value)
    raw = str(os.environ.get("INFECTION_SCAN_STREAM_IDLE_S") or "").strip()
    if not raw:
        return DEFAULT_STREAM_IDLE_TIMEOUT_S
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_STREAM_IDLE_TIMEOUT_S
    return max(0.0, value)


def _period_of(record: Any) -> str:
    """监测月份默认取**送检日期所在月**（监测以标本采集为准）。

    取不到送检日期时返回空串 —— **不拿别的日期凑**：月份错了会让这条候选
    落进错误的分区（周报与漏报率都会跟着错）。
    """

    send_date = getattr(record, "culture_send_date", None)
    if send_date is None:
        return ""
    isoformat = getattr(send_date, "isoformat", None)
    if callable(isoformat):
        text = str(isoformat())
        return text[:7] if len(text) >= 7 else ""
    return ""


def _same_period(value: str, canonical: str) -> bool:
    """台账里的月份与本期是否同一个月。

    **月份要归一后比**：台账里可能写着 ``2026-9``（没补零），按字符串比
    会把本月记录当成「别的月份」而**静默掉出分母** —— 漏报率因此算错且
    看不出来。月份本身解析不出来 → 当作不是本月（不猜）。
    """

    text = str(value or "").strip()
    if not text:
        return False
    try:
        return canonical_period(text) == canonical
    except ReportError:
        return False


def _pathogen_names(record: Any) -> list[str]:
    """候选记录里的病原体名称（周报的科室感染谱按它统计分布）。

    **取不到就留空**：不拿别的字段顶替，也不从病原体名里猜属 / 合并 ——
    同名不同属各算各的（判定层已经这么判了，台账只是把它记下来）。
    """

    raw = getattr(record, "pathogen_name", "") or getattr(record, "pathogen_names", "")
    if isinstance(raw, (list, tuple)):
        values = [str(item).strip() for item in raw]
    else:
        values = [str(raw).strip()]
    return [value for value in values if value]


def store_from_config(config: Config) -> Store:
    """按配置开状态库（服务启动时用；测试可直接 :func:`open_store`）。"""

    return open_store(config.infection_scan_db)


def main() -> None:
    """常驻服务入口：``python -m infection_scan.server``。"""

    import uvicorn

    config = Config.from_env()
    app = create_app(config=config)
    uvicorn.run(app, host="127.0.0.1", port=config.infection_scan_port, log_level="info")


if __name__ == "__main__":  # pragma: no cover - 进程入口
    main()
