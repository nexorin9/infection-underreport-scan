"""出站：上报写回（字段契约 · 幂等键 · Bearer · 回执 · 失败恢复）。

对外只暴露 :mod:`infection_scan.outbound.client` 与
:mod:`infection_scan.outbound.retry` 里的东西；契约文件
``field_contract.json`` 随包分发（``pyproject.toml`` 的 package-data 已登记）。
"""

from __future__ import annotations

from .client import (
    BuildResult,
    HttpxTransport,
    ReportCase,
    ReportCandidate,
    ReportClient,
    ReportClientError,
    ReportErrorCode,
    ReportSubmitter,
    Transport,
    TransportResponse,
    build_body,
    load_contract,
    make_reporter,
    report_case_from_rows,
    validate_body,
)
from .retry import (
    AttemptRecord,
    OutboundErrorCode,
    PendingAlert,
    RetryExhaustedError,
    RetryOutcome,
    RetryPolicy,
    build_pending_alerts,
    submit_with_retry,
)

__all__ = [
    "AttemptRecord",
    "BuildResult",
    "HttpxTransport",
    "OutboundErrorCode",
    "PendingAlert",
    "ReportCase",
    "ReportCandidate",
    "ReportClient",
    "ReportClientError",
    "ReportErrorCode",
    "ReportSubmitter",
    "RetryExhaustedError",
    "RetryOutcome",
    "RetryPolicy",
    "Transport",
    "TransportResponse",
    "build_body",
    "build_pending_alerts",
    "load_contract",
    "make_reporter",
    "report_case_from_rows",
    "submit_with_retry",
    "validate_body",
]
