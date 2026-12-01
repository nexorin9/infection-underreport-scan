"""部署自检（doctor）：一条命令看清配置与连通性是否正常。

**给谁用**：信息科接口岗。半夜服务没起来、周一取数一片红，院方要能**自己
查**，而不是每次找开发。本模块把「配置齐不齐、连得通不通、视图还对不对」
一次性问完，并给出**当场能做**的一步。

**八个检查项**：

======================  ==========================================
检查项                   问什么
======================  ==========================================
``lis_db``              LIS 只读视图连得上吗？列名还对吗？
``his_db``              HIS 只读视图连得上吗？列名还对吗？
``lis_api``             集成平台接口的地址与 token 可用吗？
``inbox``               检验科的投递目录在不在、读不读得动？
``report_api``          院感监测系统的上报地址与 token 齐吗？
``local_db``            本地状态库（候选台账）写得下吗？
``case_key_secret``     病例主键密钥还是不是开发默认值？
``outbound_guard``      **体检过程自己有没有产生外发写请求？**
======================  ==========================================

**三态**：每项给 ``ok`` / ``warn`` / ``fail`` 之一，外加**稳定错误码**与
**一句可操作建议**（错误码与建议取自 :mod:`infection_scan.error_codes`，
与 ``docs/error-codes.md``、界面告警文案同源）。任一项 ``fail`` → 退出码非零，
巡检脚本据此判读。

**本模块不发任何写请求**：数据库只发 ``SELECT … WHERE 1 = 0`` 取列元数据，
接口只发 ``GET``，本地文件只查权限位。出站写回客户端的调用计数在体检前后
取差值，必须为 0 —— 这一条本身也是一项检查（``outbound_guard``）。
"""

from __future__ import annotations

import datetime as dt
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .config import Config
from .error_codes import hint_for
from .ingest.api_adapter import CULTURE_RESULTS_PATH, HttpResponse, UrllibTransport
from .ingest.db_adapter import (
    DbTarget,
    ViewSpec,
    probe_views,
)
from .ingest.db_adapter import (
    HIS_ANTIBIOTIC_VIEW,
    HIS_DIAGNOSIS_VIEW,
    HIS_INPATIENT_VIEW,
    HIS_OPERATION_VIEW,
    LIS_CULTURE_VIEW,
    NURSE_TEMPERATURE_VIEW,
)
from .outbound.client import outbound_write_attempt_count

__all__ = [
    "DOCTOR_CHECKS",
    "DoctorCheck",
    "DoctorReport",
    "DoctorStatus",
    "run_doctor",
]


class DoctorStatus:
    """体检三态。"""

    OK = "ok"
    WARN = "warn"
    FAIL = "fail"

    #: 展示顺序（严重在前，便于一眼看到问题）
    ORDER: tuple[str, ...] = (FAIL, WARN, OK)


#: 检查项清单（顺序即终端展示顺序）
DOCTOR_CHECKS: tuple[str, ...] = (
    "lis_db",
    "his_db",
    "lis_api",
    "inbox",
    "report_api",
    "local_db",
    "case_key_secret",
    "outbound_guard",
)

#: HIS 侧要体检的视图（住院视图只用于统计分母，同样要能读）
_HIS_VIEWS: tuple[ViewSpec, ...] = (
    HIS_DIAGNOSIS_VIEW,
    HIS_OPERATION_VIEW,
    HIS_ANTIBIOTIC_VIEW,
    NURSE_TEMPERATURE_VIEW,
    HIS_INPATIENT_VIEW,
)

#: LIS 侧要体检的视图
_LIS_VIEWS: tuple[ViewSpec, ...] = (LIS_CULTURE_VIEW,)


@dataclass(frozen=True)
class DoctorCheck:
    """一项体检结果。"""

    check_id: str
    title: str
    status: str
    code: str = ""
    detail: str = ""
    hint: str = ""
    duration_ms: float = 0.0
    carrier: str = ""

    @property
    def failed(self) -> bool:
        return self.status == DoctorStatus.FAIL

    @property
    def warned(self) -> bool:
        return self.status == DoctorStatus.WARN

    def as_row(self) -> dict[str, str]:
        return {
            "检查项": self.check_id,
            "名称": self.title,
            "状态": self.status,
            "错误码": self.code,
            "说明": self.detail,
            "处理建议": self.hint,
            "耗时ms": f"{self.duration_ms:.1f}",
        }

    def as_json(self) -> dict[str, Any]:
        return {
            "check": self.check_id,
            "title": self.title,
            "status": self.status,
            "code": self.code,
            "detail": self.detail,
            "hint": self.hint,
            "duration_ms": round(self.duration_ms, 3),
            "carrier": self.carrier,
        }


@dataclass
class DoctorReport:
    """一次体检的完整结果。"""

    checks: list[DoctorCheck] = field(default_factory=list)
    started_at: str = ""
    duration_ms: float = 0.0

    # -- 统计 ---------------------------------------------------------------

    def counts(self) -> dict[str, int]:
        counts = {status: 0 for status in DoctorStatus.ORDER}
        for check in self.checks:
            counts[check.status] = counts.get(check.status, 0) + 1
        return counts

    @property
    def failed(self) -> list[DoctorCheck]:
        return [check for check in self.checks if check.failed]

    @property
    def warned(self) -> list[DoctorCheck]:
        return [check for check in self.checks if check.warned]

    def exit_code(self, *, strict: bool = False) -> int:
        """退出码：有 fail → 1；``--strict`` 时 warn 也算 1。"""

        if self.failed:
            return 1
        if strict and self.warned:
            return 1
        return 0

    # -- 输出 ---------------------------------------------------------------

    def as_json(self) -> dict[str, Any]:
        counts = self.counts()
        return {
            "started_at": self.started_at,
            "duration_ms": round(self.duration_ms, 3),
            "counts": counts,
            "exit_code": self.exit_code(),
            "checks": [check.as_json() for check in self.checks],
        }

    def render(self) -> str:
        """终端可读的体检报告（信息科直接看的那一屏）。"""

        counts = self.counts()
        lines: list[str] = []
        lines.append("医院感染监测漏报筛查系统 · 部署自检")
        lines.append(f"  体检时刻：{self.started_at}")
        lines.append("")
        for check in self.checks:
            mark = {"ok": "ok  ", "warn": "warn", "fail": "fail"}[check.status]
            lines.append(f"  [{mark}] {check.title}")
            if check.detail:
                lines.append(f"         说明：{check.detail}")
            if check.code:
                lines.append(f"         错误码：{check.code}")
            if check.hint:
                lines.append(f"         建议：{check.hint}")
        lines.append("")
        lines.append(
            f"  自检结论：{len(self.checks)} 项检查，"
            f"{counts.get(DoctorStatus.OK, 0)} 项正常、"
            f"{counts.get(DoctorStatus.WARN, 0)} 项告警、"
            f"{counts.get(DoctorStatus.FAIL, 0)} 项失败"
        )
        if self.failed:
            lines.append(
                f"  失败项 {len(self.failed)} 个："
                + "、".join(check.title for check in self.failed)
                + "（按上面「建议」逐项处理后重跑 doctor）"
            )
        else:
            lines.append("  没有失败项：配置与连通性正常，可以起服务。")
        lines.append("  本次体检只做只读探测，出站写请求 0 次。")
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# 单项检查
# ---------------------------------------------------------------------------


def _timed(check_id: str, title: str, func: Callable[[], DoctorCheck]) -> DoctorCheck:
    """跑一项检查并记耗时。"""

    start = dt.datetime.now()
    check = func()
    check = DoctorCheck(
        check_id=check.check_id or check_id,
        title=check.title or title,
        status=check.status,
        code=check.code,
        detail=check.detail,
        hint=check.hint,
        duration_ms=(dt.datetime.now() - start).total_seconds() * 1000.0,
        carrier=check.carrier,
    )
    return check


def _ok(check_id: str, title: str, detail: str = "") -> DoctorCheck:
    return DoctorCheck(check_id=check_id, title=title, status=DoctorStatus.OK, detail=detail)


def _problem(
    check_id: str,
    title: str,
    status: str,
    code: str,
    detail: str,
    *,
    carrier: str = "",
) -> DoctorCheck:
    return DoctorCheck(
        check_id=check_id,
        title=title,
        status=status,
        code=code,
        detail=detail,
        hint=hint_for(code),
        carrier=carrier,
    )


def _check_db_source(
    config: Config,
    *,
    source: str,
    label: str,
    views: Sequence[ViewSpec],
    connector_factory: Callable[[DbTarget], Any] | None,
) -> DoctorCheck:
    """体检一个数据库侧的只读视图组（连得上 + 列名对得上）。"""

    title = f"{label} 只读视图"
    dsn = config.lis_db_dsn if source == "lis" else config.his_db_dsn
    user = config.lis_db_user if source == "lis" else config.his_db_user
    password = config.lis_db_password if source == "lis" else config.his_db_password

    target = DbTarget(
        label=label,
        dsn=dsn or "",
        user=user or "",
        password=password or "",
        timeout_s=float(config.infection_scan_db_timeout_s),
    )
    probes = probe_views(
        target,
        views,
        config,
        timeout_s=float(config.infection_scan_db_timeout_s),
        connector_factory=connector_factory,
    )

    bad = [probe for probe in probes if probe.status != "ok"]
    if not bad:
        names = "、".join(probe.view for probe in probes)
        return _ok(check_id="lis_db" if source == "lis" else "his_db", title=title,
                   detail=f"{len(probes)} 张视图列名齐备：{names}")

    probe = bad[0]
    check_id = "lis_db" if source == "lis" else "his_db"
    if probe.status == "renamed":
        detail = (
            f"视图 {probe.view} 字段与期望不一致："
            f"缺少 {'、'.join(probe.missing_columns)}；"
            f"实际列名：{'、'.join(probe.actual_columns) or '(未能取得实际列名)'}"
        )
    else:
        detail = f"视图 {probe.view} 不可用：{probe.detail}"
    return _problem(
        check_id,
        title,
        DoctorStatus.FAIL,
        probe.error_code,
        detail,
        carrier=probe.view,
    )


def _check_lis_api(config: Config, transport: Any | None) -> DoctorCheck:
    """体检集成平台 REST 接口（**只发 GET**）。"""

    title = "集成平台 REST 接口"
    base_url = (config.lis_base_url or "").rstrip("/")
    token = config.lis_token or ""
    if not base_url or not token:
        missing = "LIS_BASE_URL" if not base_url else "LIS_TOKEN"
        return _problem(
            "lis_api",
            title,
            DoctorStatus.FAIL,
            "LIS_API_CREDENTIAL_MISSING",
            f"环境变量 {missing} 未配置",
        )

    client = transport if transport is not None else UrllibTransport()
    url = f"{base_url}{CULTURE_RESULTS_PATH}"
    try:
        response = client.request(
            "GET",
            url,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            params={"page": "1", "page_size": "1"},
            timeout_s=float(config.infection_scan_api_timeout_s),
        )
    except TimeoutError as exc:
        return _problem(
            "lis_api", title, DoctorStatus.FAIL, "LIS_API_TIMEOUT",
            f"请求超时：{str(exc)[:200]}",
        )
    except ConnectionError as exc:
        return _problem(
            "lis_api", title, DoctorStatus.FAIL, "LIS_API_UNREACHABLE",
            f"连不上集成平台：{str(exc)[:200]}",
        )
    except Exception as exc:  # noqa: BLE001 - 运维入口：任何失败都带上下文返回
        return _problem(
            "lis_api", title, DoctorStatus.FAIL, "LIS_API_UNREACHABLE",
            f"探测请求异常：{type(exc).__name__}: {str(exc)[:200]}",
        )

    status = int(getattr(response, "status", 0))
    if status in (401, 403):
        return _problem(
            "lis_api", title, DoctorStatus.FAIL, "LIS_API_TOKEN_EXPIRED",
            f"接口返回 HTTP {status}：token 过期或无权限",
        )
    if status >= 500:
        return _problem(
            "lis_api", title, DoctorStatus.FAIL, "LIS_API_SERVER_ERROR",
            f"接口返回 HTTP {status}",
        )
    if status >= 400:
        return _problem(
            "lis_api", title, DoctorStatus.FAIL, "LIS_API_BAD_STATUS",
            f"接口返回 HTTP {status}：路径或账号权限需核对",
        )
    return _ok(
        "lis_api",
        title,
        f"地址与 token 可用（HTTP {status}，只读探测取 1 条）",
    )


def _check_inbox(config: Config) -> DoctorCheck:
    """体检检验科的投递目录。"""

    title = "检验科投递目录"
    path = Path(config.infection_scan_inbox)
    if not path.exists():
        return _problem(
            "inbox", title, DoctorStatus.FAIL, "FILE_INBOX_NOT_FOUND",
            f"目录不存在：{path}",
            carrier=str(path),
        )
    if not path.is_dir():
        return _problem(
            "inbox", title, DoctorStatus.FAIL, "FILE_INBOX_NOT_FOUND",
            f"不是目录：{path}",
            carrier=str(path),
        )
    if not os.access(path, os.R_OK | os.X_OK):
        return _problem(
            "inbox", title, DoctorStatus.FAIL, "DOCTOR_INBOX_NOT_READABLE",
            f"目录不可读：{path}",
            carrier=str(path),
        )
    try:
        entries = sum(1 for _ in path.iterdir())
    except OSError as exc:
        return _problem(
            "inbox", title, DoctorStatus.FAIL, "DOCTOR_INBOX_NOT_READABLE",
            f"目录读不出来：{path}（{exc.strerror or exc}）",
            carrier=str(path),
        )
    return _ok("inbox", title, f"目录可读：{path}（现有 {entries} 个文件）")


def _check_report_api(config: Config, transport: Any | None) -> DoctorCheck:
    """体检院感监测系统的上报接口（**只发 GET，绝不 POST**）。

    上报接口只有写语义，用 GET 探它拿不到业务结果 —— 但能确认两件事：
    **地址可达** 与 **token 是不是被拒**。这两条正是信息科排障时最常问的。
    """

    title = "院感监测系统上报接口"
    base_url = (config.infection_report_base_url or "").rstrip("/")
    token = config.infection_report_token or ""
    if not base_url or not token:
        missing = "INFECTION_REPORT_BASE_URL" if not base_url else "INFECTION_REPORT_TOKEN"
        return _problem(
            "report_api", title, DoctorStatus.FAIL, "REPORT_CREDENTIAL_MISSING",
            f"环境变量 {missing} 未配置",
        )

    client = transport if transport is not None else UrllibTransport()
    try:
        response = client.request(
            "GET",
            base_url,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            params={},
            timeout_s=float(config.infection_scan_report_timeout_s),
        )
    except TimeoutError as exc:
        return _problem(
            "report_api", title, DoctorStatus.FAIL, "REPORT_TIMEOUT",
            f"请求超时：{str(exc)[:200]}",
        )
    except ConnectionError as exc:
        return _problem(
            "report_api", title, DoctorStatus.FAIL, "REPORT_UNREACHABLE",
            f"连不上院感监测系统：{str(exc)[:200]}",
        )
    except Exception as exc:  # noqa: BLE001 - 运维入口：任何失败都带上下文返回
        return _problem(
            "report_api", title, DoctorStatus.FAIL, "REPORT_UNREACHABLE",
            f"探测请求异常：{type(exc).__name__}: {str(exc)[:200]}",
        )

    status = int(getattr(response, "status", 0))
    if status in (401, 403):
        return _problem(
            "report_api", title, DoctorStatus.FAIL, "REPORT_TOKEN_EXPIRED",
            f"接口返回 HTTP {status}：token 过期或无权限",
        )
    return _ok(
        "report_api",
        title,
        f"地址可达（HTTP {status}）、token 已配置；token 有效性在首次上报时再确认",
    )


def _check_local_db(config: Config) -> DoctorCheck:
    """体检本地状态库（候选台账 / 确认账 / 回执台账的落点）。"""

    title = "本地状态库"
    path = Path(config.infection_scan_db)
    if path.exists():
        if not path.is_file():
            return _problem(
                "local_db", title, DoctorStatus.FAIL, "DOCTOR_LOCAL_DB_NOT_WRITABLE",
                f"状态库路径不是文件：{path}",
                carrier=str(path),
            )
        if not os.access(path, os.W_OK):
            return _problem(
                "local_db", title, DoctorStatus.FAIL, "DOCTOR_LOCAL_DB_NOT_WRITABLE",
                f"状态库文件不可写：{path}",
                carrier=str(path),
            )
        return _ok("local_db", title, f"状态库可写：{path}")

    parent = path.parent if str(path.parent) else Path(".")
    probe = parent
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    if not probe.exists():
        return _problem(
            "local_db", title, DoctorStatus.FAIL, "DOCTOR_LOCAL_DB_NOT_WRITABLE",
            f"状态库所在目录不存在且无法创建：{parent}",
            carrier=str(path),
        )
    if not os.access(probe, os.W_OK):
        return _problem(
            "local_db", title, DoctorStatus.FAIL, "DOCTOR_LOCAL_DB_NOT_WRITABLE",
            f"状态库目录不可写：{probe}",
            carrier=str(path),
        )
    return _ok(
        "local_db",
        title,
        f"状态库可写（目录 {probe} 可写；{path} 尚未创建，服务首次启动时建库）",
    )


def _check_case_key_secret(config: Config) -> DoctorCheck:
    """体检病例主键密钥（多套环境用同一个默认串 = 病例键会撞）。"""

    title = "病例主键密钥"
    if config.case_key_secret_is_default:
        return _problem(
            "case_key_secret", title, DoctorStatus.WARN, "DOCTOR_CASE_KEY_SECRET_DEFAULT",
            "CASE_KEY_SECRET 未配置，用的是开发期默认串",
        )
    if len(config.case_key_secret) < 16:
        return _problem(
            "case_key_secret", title, DoctorStatus.WARN, "DOCTOR_CASE_KEY_SECRET_DEFAULT",
            f"CASE_KEY_SECRET 只有 {len(config.case_key_secret)} 位，太短",
        )
    return _ok("case_key_secret", title, "CASE_KEY_SECRET 已按环境配置")


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------


def run_doctor(
    config: Config,
    *,
    connector_factory: Callable[[DbTarget], Any] | None = None,
    transport: Any | None = None,
    logger: Any | None = None,
) -> DoctorReport:
    """跑一遍体检，产出报告。

    **不产生任何外发写请求**：数据库只取列元数据、接口只发 ``GET``、
    本地文件只查权限位；出站写回客户端的调用计数在体检前后取差值，
    差值不为 0 即判 ``fail``（内部不变量被破坏）。
    """

    started = dt.datetime.now()
    before_writes = outbound_write_attempt_count()
    checks: list[DoctorCheck] = []

    checks.append(
        _timed(
            "lis_db",
            "LIS 只读视图",
            lambda: _check_db_source(
                config,
                source="lis",
                label="LIS",
                views=_LIS_VIEWS,
                connector_factory=connector_factory,
            ),
        )
    )
    checks.append(
        _timed(
            "his_db",
            "HIS 只读视图",
            lambda: _check_db_source(
                config,
                source="his",
                label="HIS",
                views=_HIS_VIEWS,
                connector_factory=connector_factory,
            ),
        )
    )
    checks.append(_timed("lis_api", "集成平台 REST 接口", lambda: _check_lis_api(config, transport)))
    checks.append(_timed("inbox", "检验科投递目录", lambda: _check_inbox(config)))
    checks.append(
        _timed("report_api", "院感监测系统上报接口", lambda: _check_report_api(config, transport))
    )
    checks.append(_timed("local_db", "本地状态库", lambda: _check_local_db(config)))
    checks.append(
        _timed("case_key_secret", "病例主键密钥", lambda: _check_case_key_secret(config))
    )

    after_writes = outbound_write_attempt_count()
    if after_writes != before_writes:
        checks.append(
            _problem(
                "outbound_guard",
                "体检过程未产生写请求",
                DoctorStatus.FAIL,
                "DOCTOR_OUTBOUND_WRITE_DETECTED",
                f"体检期间出站写请求计数从 {before_writes} 变成 {after_writes}",
            )
        )
    else:
        checks.append(
            _ok(
                "outbound_guard",
                "体检过程未产生写请求",
                f"出站写请求计数保持 {before_writes}（体检只做只读探测）",
            )
        )

    report = DoctorReport(
        checks=checks,
        started_at=started.strftime("%Y-%m-%d %H:%M:%S"),
        duration_ms=(dt.datetime.now() - started).total_seconds() * 1000.0,
    )

    if logger is not None:
        _log_report(report, logger)
    return report


def _log_report(report: DoctorReport, logger: Any) -> None:
    """把体检结果逐项落成 JSON 行日志。"""

    for check in report.checks:
        level = {
            DoctorStatus.OK: "INFO",
            DoctorStatus.WARN: "WARNING",
            DoctorStatus.FAIL: "ERROR",
        }[check.status]
        logger.log(
            level,
            "doctor.check",
            code=check.code,
            carrier=check.carrier,
            duration_ms=check.duration_ms,
            message=check.detail,
            check=check.check_id,
            status=check.status,
        )
    logger.log(
        "INFO" if not report.failed else "ERROR",
        "doctor.summary",
        duration_ms=report.duration_ms,
        message=(
            f"{len(report.checks)} 项检查，"
            f"{report.counts().get(DoctorStatus.OK, 0)} 正常 / "
            f"{report.counts().get(DoctorStatus.WARN, 0)} 告警 / "
            f"{report.counts().get(DoctorStatus.FAIL, 0)} 失败"
        ),
        exit_code=report.exit_code(),
    )
