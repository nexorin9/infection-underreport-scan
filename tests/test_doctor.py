"""部署自检（doctor）：三态 · 稳定错误码 · 可操作建议 · 退出码 · 零外发。

**这一层在钉什么**：信息科半夜排障时，最怕的是「服务起不来，但不知道卡在
哪」。doctor 必须做到三件事：

1. **每项给三态**（``ok`` / ``warn`` / ``fail``）+ **稳定错误码** +
   **一句院方当场能做的一步**（不是「请联系管理员」）；
2. **失败项退出码非零** —— 巡检脚本据此判读，不靠人眼看输出；
3. **体检自己绝不外发写请求** —— 自检是「看看能不能用」，不是「顺手报一批」。

因此本文件除了逐条钉错误码，还要钉一件容易漏的事：**错误码与修复建议必须
与 ``docs/error-codes.md`` 同源**（同一份注册表），否则文档改了、界面没改，
信息科照着文档做还是对不上。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from fixtures.stub_db import build_stub_db, stub_dsn
from infection_scan.config import Config
from infection_scan.doctor import DoctorStatus, run_doctor
from infection_scan.error_codes import hint_for, registry
from infection_scan.ingest.api_adapter import HttpResponse
from infection_scan.outbound.client import (
    outbound_write_attempt_count,
    reset_outbound_write_counter,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SECRET = "doctor-case-key-secret"


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------


def _config(tmp_path: Path, **overrides: str) -> Config:
    """一份「院内已配好」的配置基线（各项都能过）。"""

    inbox = tmp_path / "inbox"
    inbox.mkdir(exist_ok=True)
    env = {
        "INFECTION_SCAN_INBOX": str(inbox),
        "INFECTION_SCAN_DB": str(tmp_path / "state" / "infection_scan.sqlite3"),
        "INFECTION_SCAN_LOG": str(tmp_path / "logs" / "infection_scan.log"),
        "CASE_KEY_SECRET": SECRET,
    }
    env.update(overrides)
    return Config.from_env(env)


def _check(report, check_id: str):
    for item in report.checks:
        if item.check_id == check_id:
            return item
    raise AssertionError(f"体检结果里没有 {check_id} 项")


class _FakeTransport:
    """按脚本回话的 HTTP 传输（只回话，不发请求）。"""

    def __init__(self, *, status: int = 200, exc: Exception | None = None) -> None:
        self.status = status
        self.exc = exc
        self.calls: list[dict] = []

    def request(self, method, url, *, headers, params, timeout_s):  # noqa: ANN001
        self.calls.append(
            {"method": method, "url": url, "headers": dict(headers), "params": dict(params)}
        )
        if self.exc is not None:
            raise self.exc
        return HttpResponse(status=self.status, body=b'{"status":"ok"}', headers={})


def _boom_connector(exc: Exception):
    def factory(_target):  # noqa: ANN001
        raise exc

    return factory


# ---------------------------------------------------------------------------
# 一、三态与错误码
# ---------------------------------------------------------------------------


def test_all_checks_present_and_tri_state(tmp_path):
    """八项检查齐备，每项落在 ok / warn / fail 之一。"""

    report = run_doctor(_config(tmp_path))
    ids = [check.check_id for check in report.checks]
    assert ids == [
        "lis_db",
        "his_db",
        "lis_api",
        "inbox",
        "report_api",
        "local_db",
        "case_key_secret",
        "outbound_guard",
    ]
    for check in report.checks:
        assert check.status in (DoctorStatus.OK, DoctorStatus.WARN, DoctorStatus.FAIL)


def test_missing_db_credential_is_reported_with_hint(tmp_path):
    """缺只读库凭据 → 稳定错误码 + 非空修复建议。"""

    report = run_doctor(_config(tmp_path))
    check = _check(report, "lis_db")
    assert check.status == DoctorStatus.FAIL
    assert check.code == "LIS_DB_CREDENTIAL_MISSING"
    assert check.hint
    assert check.hint == hint_for("LIS_DB_CREDENTIAL_MISSING")


def test_missing_api_credential_is_reported(tmp_path):
    """缺集成平台凭据 → LIS_API_CREDENTIAL_MISSING。"""

    report = run_doctor(_config(tmp_path))
    check = _check(report, "lis_api")
    assert check.status == DoctorStatus.FAIL
    assert check.code == "LIS_API_CREDENTIAL_MISSING"
    assert check.hint
    assert "LIS_BASE_URL" in check.detail or "LIS_TOKEN" in check.detail


def test_missing_report_credential_is_reported(tmp_path):
    """缺上报凭据 → REPORT_CREDENTIAL_MISSING。"""

    report = run_doctor(_config(tmp_path))
    check = _check(report, "report_api")
    assert check.status == DoctorStatus.FAIL
    assert check.code == "REPORT_CREDENTIAL_MISSING"
    assert check.hint


def test_missing_inbox_is_reported(tmp_path):
    """投递目录不存在 → FILE_INBOX_NOT_FOUND。"""

    config = _config(tmp_path, INFECTION_SCAN_INBOX=str(tmp_path / "不存在的目录"))
    report = run_doctor(config)
    check = _check(report, "inbox")
    assert check.status == DoctorStatus.FAIL
    assert check.code == "FILE_INBOX_NOT_FOUND"
    assert check.hint


def test_default_case_key_secret_is_warning_not_failure(tmp_path):
    """病例主键密钥用默认值 → 告警（不是失败）：能跑，但多套环境会撞键。"""

    config = Config.from_env(
        {
            "INFECTION_SCAN_INBOX": str(tmp_path),
            "INFECTION_SCAN_DB": str(tmp_path / "s.sqlite3"),
            "INFECTION_SCAN_LOG": str(tmp_path / "l.log"),
        }
    )
    report = run_doctor(config)
    check = _check(report, "case_key_secret")
    assert check.status == DoctorStatus.WARN
    assert check.code == "DOCTOR_CASE_KEY_SECRET_DEFAULT"
    assert check.hint


# ---------------------------------------------------------------------------
# 二、连不通
# ---------------------------------------------------------------------------


def test_unreachable_db_is_reported(tmp_path):
    """只读库连不上 → LIS_DB_UNREACHABLE，且标明是哪个视图。"""

    config = _config(
        tmp_path,
        LIS_DB_DSN="oracle://lis-host:1521/orcl",
        LIS_DB_USER="infection_readonly",
        LIS_DB_PASSWORD="not-a-real-password",
    )
    report = run_doctor(
        config,
        connector_factory=_boom_connector(ConnectionError("connection refused")),
    )
    check = _check(report, "lis_db")
    assert check.status == DoctorStatus.FAIL
    assert check.code == "LIS_DB_UNREACHABLE"
    assert check.hint
    assert "LIS_培养视图" in check.carrier


def test_unreachable_api_is_reported(tmp_path):
    """集成平台连不上 → LIS_API_UNREACHABLE。"""

    transport = _FakeTransport(exc=ConnectionError("无法连接集成平台"))
    config = _config(
        tmp_path, LIS_BASE_URL="http://127.0.0.1:9/lis", LIS_TOKEN="lis-token"
    )
    report = run_doctor(config, transport=transport)
    check = _check(report, "lis_api")
    assert check.status == DoctorStatus.FAIL
    assert check.code == "LIS_API_UNREACHABLE"
    assert check.hint


def test_api_timeout_is_reported(tmp_path):
    """集成平台超时 → LIS_API_TIMEOUT（与连不上分开）。"""

    transport = _FakeTransport(exc=TimeoutError("请求超时"))
    config = _config(
        tmp_path, LIS_BASE_URL="http://127.0.0.1:9/lis", LIS_TOKEN="lis-token"
    )
    report = run_doctor(config, transport=transport)
    check = _check(report, "lis_api")
    assert check.status == DoctorStatus.FAIL
    assert check.code == "LIS_API_TIMEOUT"


def test_api_token_rejected_is_reported(tmp_path):
    """集成平台回 401 → LIS_API_TOKEN_EXPIRED。"""

    transport = _FakeTransport(status=401)
    config = _config(
        tmp_path, LIS_BASE_URL="http://127.0.0.1:9/lis", LIS_TOKEN="lis-token"
    )
    report = run_doctor(config, transport=transport)
    check = _check(report, "lis_api")
    assert check.status == DoctorStatus.FAIL
    assert check.code == "LIS_API_TOKEN_EXPIRED"


def test_unreachable_report_endpoint_is_reported(tmp_path):
    """上报接口连不上 → REPORT_UNREACHABLE。"""

    transport = _FakeTransport(exc=ConnectionError("无法连接院感监测系统"))
    config = _config(
        tmp_path,
        INFECTION_REPORT_BASE_URL="http://127.0.0.1:9/report",
        INFECTION_REPORT_TOKEN="report-token",
    )
    report = run_doctor(config, transport=transport)
    check = _check(report, "report_api")
    assert check.status == DoctorStatus.FAIL
    assert check.code == "REPORT_UNREACHABLE"
    assert check.hint


# ---------------------------------------------------------------------------
# 三、视图字段改名
# ---------------------------------------------------------------------------


def test_renamed_view_column_is_reported_with_both_column_names(tmp_path):
    """视图字段改名 → LIS_VIEW_COLUMN_RENAMED，并给出期望字段 vs 实际列名。"""

    db = build_stub_db(
        tmp_path / "renamed.sqlite3",
        column_renames={"his_diagnosis_view": {"诊断名称": "DIAG_NAME"}},
    )
    config = _config(
        tmp_path,
        LIS_DB_DSN=stub_dsn(db),
        LIS_DB_USER="infection_readonly",
        LIS_DB_PASSWORD="not-a-real-password",
        HIS_DB_DSN=stub_dsn(db),
        HIS_DB_USER="infection_readonly",
        HIS_DB_PASSWORD="not-a-real-password",
    )
    report = run_doctor(config)
    check = _check(report, "his_db")
    assert check.status == DoctorStatus.FAIL
    assert check.code == "LIS_VIEW_COLUMN_RENAMED"
    assert "诊断名称" in check.detail, "错误信息必须点名期望字段名"
    assert "DIAG_NAME" in check.detail, "错误信息必须给出实际列名"
    assert check.hint


def test_healthy_views_pass(tmp_path):
    """五张视图列名齐备 → 该项判 ok。"""

    db = build_stub_db(tmp_path / "healthy.sqlite3")
    config = _config(
        tmp_path,
        LIS_DB_DSN=stub_dsn(db),
        LIS_DB_USER="infection_readonly",
        LIS_DB_PASSWORD="not-a-real-password",
        HIS_DB_DSN=stub_dsn(db),
        HIS_DB_USER="infection_readonly",
        HIS_DB_PASSWORD="not-a-real-password",
    )
    report = run_doctor(config)
    assert _check(report, "lis_db").status == DoctorStatus.OK
    assert _check(report, "his_db").status == DoctorStatus.OK


# ---------------------------------------------------------------------------
# 四、退出码
# ---------------------------------------------------------------------------


def test_exit_code_nonzero_on_failure(tmp_path):
    """有失败项 → 退出码非零（巡检脚本据此判读）。"""

    report = run_doctor(_config(tmp_path))
    assert report.exit_code() == 1
    assert report.exit_code(strict=True) == 1
    assert report.failed


def _all_ok_config(tmp_path: Path, *, secret: str | None = SECRET) -> Config:
    """一份「各项都正常」的配置（可选择让病例主键密钥留成默认值）。"""

    db = build_stub_db(tmp_path / "ok.sqlite3")
    inbox = tmp_path / "inbox-ok"
    inbox.mkdir(exist_ok=True)
    env = {
        "LIS_DB_DSN": stub_dsn(db),
        "LIS_DB_USER": "infection_readonly",
        "LIS_DB_PASSWORD": "not-a-real-password",
        "HIS_DB_DSN": stub_dsn(db),
        "HIS_DB_USER": "infection_readonly",
        "HIS_DB_PASSWORD": "not-a-real-password",
        "LIS_BASE_URL": "http://127.0.0.1:9/lis",
        "LIS_TOKEN": "lis-token",
        "INFECTION_REPORT_BASE_URL": "http://127.0.0.1:9/report",
        "INFECTION_REPORT_TOKEN": "report-token",
        "INFECTION_SCAN_INBOX": str(inbox),
        "INFECTION_SCAN_DB": str(tmp_path / "state-ok" / "infection_scan.sqlite3"),
        "INFECTION_SCAN_LOG": str(tmp_path / "logs-ok" / "infection_scan.log"),
    }
    if secret is not None:
        env["CASE_KEY_SECRET"] = secret
    return Config.from_env(env)


def test_exit_code_zero_when_only_warning(tmp_path):
    """只有告警 → 退出码 0（默认不把告警当失败）。"""

    report = run_doctor(_all_ok_config(tmp_path, secret=None), transport=_FakeTransport())
    assert not report.failed
    assert [check.check_id for check in report.warned] == ["case_key_secret"]
    assert report.exit_code() == 0


def test_strict_turns_warning_into_failure(tmp_path):
    """--strict：告警也算失败，退出码非零。"""

    report = run_doctor(_all_ok_config(tmp_path, secret=None), transport=_FakeTransport())
    assert report.warned
    assert report.exit_code() == 0
    assert report.exit_code(strict=True) == 1


def test_all_ok_config_has_no_failed_check(tmp_path):
    """配齐之后不该有失败项（否则体检成了摆设）。"""

    report = run_doctor(_all_ok_config(tmp_path), transport=_FakeTransport())
    assert not report.failed, [check.as_row() for check in report.failed]
    assert report.exit_code() == 0


# ---------------------------------------------------------------------------
# 五、零外发
# ---------------------------------------------------------------------------


def test_doctor_makes_no_outbound_write_request(tmp_path):
    """体检只做只读探测：出站写客户端调用计数保持 0。"""

    reset_outbound_write_counter()
    before = outbound_write_attempt_count()
    report = run_doctor(_config(tmp_path))
    after = outbound_write_attempt_count()
    assert after == before == 0
    assert _check(report, "outbound_guard").status == DoctorStatus.OK


def test_doctor_against_live_report_server_sends_no_post(tmp_path):
    """对着真的本地协议替身跑体检：只发 GET，一个 POST 都不发。"""

    from fixtures.stub_report_server import StubReportServer

    with StubReportServer() as stub:
        config = _config(
            tmp_path,
            INFECTION_REPORT_BASE_URL=stub.base_url,
            INFECTION_REPORT_TOKEN="test-report-token",
        )
        reset_outbound_write_counter()
        report = run_doctor(config)
        assert outbound_write_attempt_count() == 0
        assert stub.requests == [], "体检不允许产生任何写请求"
        assert stub.get_requests, "体检应当发只读探测请求"
        assert _check(report, "report_api").status == DoctorStatus.OK


def test_outbound_guard_flags_a_write(tmp_path, monkeypatch):
    """体检期间若真产生了写请求 → outbound_guard 判 fail（内部不变量被破坏）。"""

    import infection_scan.doctor as doctor_module

    calls = {"n": 0}

    def _fake_count() -> int:
        calls["n"] += 1
        return calls["n"]

    monkeypatch.setattr(doctor_module, "outbound_write_attempt_count", _fake_count)
    report = run_doctor(_config(tmp_path))
    check = _check(report, "outbound_guard")
    assert check.status == DoctorStatus.FAIL
    assert check.code == "DOCTOR_OUTBOUND_WRITE_DETECTED"
    assert check.hint


# ---------------------------------------------------------------------------
# 六、与错误码表同源
# ---------------------------------------------------------------------------


def test_every_non_ok_check_has_code_and_hint_from_registry(tmp_path):
    """每个非 ok 项都有稳定错误码，且建议取自错误码注册表（与文档同源）。"""

    report = run_doctor(_config(tmp_path))
    known = set(registry())
    for check in report.checks:
        if check.status == DoctorStatus.OK:
            continue
        assert check.code in known, f"{check.code} 不在错误码注册表里"
        assert check.hint, f"{check.code} 没有修复建议"
        assert check.hint == hint_for(check.code)


def test_error_codes_are_stable_across_runs(tmp_path):
    """同一份配置跑两次，错误码逐条相同（稳定，不随实现变）。"""

    first = run_doctor(_config(tmp_path))
    second = run_doctor(_config(tmp_path))
    assert [(c.check_id, c.code) for c in first.checks] == [
        (c.check_id, c.code) for c in second.checks
    ]


def test_error_code_doc_is_in_sync_with_registry():
    """docs/error-codes.md 与注册表同源（生成件不得漂移）。"""

    doc = PROJECT_ROOT / "docs" / "error-codes.md"
    assert doc.is_file(), "错误码表必须落盘"
    text = doc.read_text(encoding="utf-8")
    for code in registry():
        assert f"`{code}`" in text, f"错误码表里没有 {code}"

    # 生成脚本自带的 --check 逐字节比对（比上面的逐码包含更严）
    proc = subprocess.run(
        [sys.executable, "scripts/gen_error_codes_doc.py", "--check"],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr


# ---------------------------------------------------------------------------
# 七、CLI 端到端
# ---------------------------------------------------------------------------


def test_cli_doctor_json_output_and_exit_code(tmp_path):
    """CLI 端到端：--json 输出机读结果，失败时退出码非零。"""

    env = {
        "PATH": "/usr/bin:/bin",
        "INFECTION_SCAN_INBOX": str(tmp_path / "inbox"),
        "INFECTION_SCAN_DB": str(tmp_path / "state.sqlite3"),
        "INFECTION_SCAN_LOG": str(tmp_path / "doctor.log"),
        "PYTHONPATH": str(PROJECT_ROOT / "src"),
    }
    (tmp_path / "inbox").mkdir()
    proc = subprocess.run(
        [sys.executable, "-m", "infection_scan.cli", "doctor", "--json"],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 1, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["exit_code"] == 1
    assert len(payload["checks"]) == 8
    assert payload["counts"]["fail"] >= 1
    # 结构化日志确实落了盘，且每行都是合法 JSON
    log_lines = (tmp_path / "doctor.log").read_text(encoding="utf-8").strip().splitlines()
    assert log_lines
    for line in log_lines:
        record = json.loads(line)
        assert {"ts", "level", "event", "code", "carrier", "case_key", "duration_ms"} <= set(record)
