"""结构化运行日志：JSON 行 · 字段齐备 · 脱敏。

**这一层在钉什么**：日志会被长期留存、会被贴进工单、会被截图。因此每一行
都必须同时满足两件事：

1. **机器可读** —— 一行一个 JSON 对象，固定字段（时间 / 级别 / 稳定错误码 /
   载体 / 脱敏病例键 / 耗时），信息科能直接按错误码筛；
2. **写出去就干净** —— 不含姓名 / 床号 / 身份证 / 连接串明文。

**脱敏必须在写盘之前做完**：不能靠调用方自觉，也不能指望「日志不给别人
看」。因此本文件钉的是**输出件本身**——落盘的文件里逐行扫，命中即失败。
"""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from infection_scan.logging import (
    JsonLineLogger,
    LogEvent,
    build_logger,
    redact_case_key,
    scrub_mapping,
    scrub_text,
)


# ---------------------------------------------------------------------------
# 一、JSON 行与固定字段
# ---------------------------------------------------------------------------


def test_each_line_is_valid_json_with_fixed_fields(tmp_path):
    """每行一个合法 JSON 对象，且固定字段齐备。"""

    log_path = tmp_path / "run.log"
    logger = JsonLineLogger(path=log_path, to_stderr=False)
    logger.info(
        "chain.step",
        code="CHAIN_STEP_FAILED",
        carrier="HIS_诊断视图",
        case_key="9ae5a776899a8ffa#1",
        duration_ms=12.5,
        message="单步判定抛异常，该步结论降级并继续其余步骤",
    )

    lines = log_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    for field in (
        "ts",
        "level",
        "event",
        "code",
        "carrier",
        "case_key",
        "duration_ms",
        "message",
    ):
        assert field in record, f"日志缺字段 {field}"
    assert record["level"] == "INFO"
    assert record["code"] == "CHAIN_STEP_FAILED"
    assert record["carrier"] == "HIS_诊断视图"
    assert record["case_key"] == "9ae5a776899a8ffa#1"
    assert record["duration_ms"] == 12.5


def test_logger_writes_to_both_stderr_and_file(tmp_path):
    """日志同时落 stderr 与日志文件（文件是运行时产物，不是产品代码）。"""

    stream = io.StringIO()
    log_path = tmp_path / "both.log"
    logger = JsonLineLogger(path=log_path, stream=stream, to_stderr=True)
    logger.warning("doctor.check", code="FILE_INBOX_NOT_FOUND", message="目录不存在")

    assert stream.getvalue().strip()
    assert log_path.is_file()
    assert json.loads(log_path.read_text(encoding="utf-8").strip())["level"] == "WARNING"


def test_log_appends_rather_than_overwrites(tmp_path):
    """日志是追加的：重启服务不该把上一轮的记录抹掉。"""

    log_path = tmp_path / "append.log"
    for index in range(3):
        JsonLineLogger(path=log_path, to_stderr=False).info(
            "run", message=f"第 {index} 次"
        )
    lines = log_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 3


def test_level_filter_drops_debug(tmp_path):
    """级别过滤：默认 INFO，DEBUG 不落盘（但不报错）。"""

    log_path = tmp_path / "level.log"
    logger = JsonLineLogger(path=log_path, to_stderr=False, level="INFO")
    logger.debug("noisy", message="不该落盘")
    logger.error("boom", message="该落盘")
    lines = log_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["level"] == "ERROR"


def test_unwritable_log_path_does_not_crash(tmp_path):
    """日志写不进去**不能**让主流程失败（只标记，交由调用方提示）。"""

    # 用一个普通文件占住父目录的位置 → 建目录必然失败（不依赖权限位，
    # 免得在 root / 管理员账号下测不出来）
    blocker = tmp_path / "占位文件"
    blocker.write_text("不是目录", encoding="utf-8")
    logger = JsonLineLogger(path=blocker / "子目录" / "run.log", to_stderr=False)
    logger.info("run", message="写不进去也得继续")
    assert logger.file_broken is True


def test_build_logger_uses_config_log_path(tmp_path):
    """按配置面装配：日志落在 $infection_scan_log 指定的位置。"""

    from infection_scan.config import Config

    target = tmp_path / "logs" / "infection_scan.log"
    config = Config.from_env({"INFECTION_SCAN_LOG": str(target)})
    logger = build_logger(config, to_stderr=False)
    logger.info("run", message="落到配置指定的路径")
    assert target.is_file()
    assert json.loads(target.read_text(encoding="utf-8").strip())["message"] == "落到配置指定的路径"


# ---------------------------------------------------------------------------
# 二、脱敏：写出去的每一行都干净
# ---------------------------------------------------------------------------


def test_log_line_contains_no_pii_or_credentials(tmp_path):
    """一行里同时塞姓名 / 床号 / 身份证 / 连接串口令，落盘后必须都不见。"""

    log_path = tmp_path / "clean.log"
    logger = JsonLineLogger(path=log_path, to_stderr=False)
    logger.error(
        "ingest.failed",
        code="LIS_DB_UNREACHABLE",
        carrier="LIS_培养视图",
        message=(
            "连不上只读库：postgresql://lis_user:sup3rSecret@lis-host:5432/infx；"
            "患者姓名: 张三；床号: 12；身份证: 110101199003074567；"
            "token=abcd1234efgh5678；手机 13800138000"
        ),
    )
    text = log_path.read_text(encoding="utf-8")
    for leaked in (
        "张三",
        "110101199003074567",
        "sup3rSecret",
        "abcd1234efgh5678",
        "13800138000",
    ):
        assert leaked not in text, f"日志里漏出了 {leaked}"
    # 载体与错误码照常保留（信息科排障靠它们）
    record = json.loads(text.strip())
    assert record["carrier"] == "LIS_培养视图"
    assert record["code"] == "LIS_DB_UNREACHABLE"


def test_pii_named_fields_are_dropped_entirely(tmp_path):
    """字段名命中 PII 黑名单 → 整个键丢掉（连键名都不落）。"""

    log_path = tmp_path / "fields.log"
    logger = JsonLineLogger(path=log_path, to_stderr=False)
    logger.info(
        "run",
        message="正常消息",
        patient_name="张三",
        bed_no="12",
        id_card="110101199003074567",
        住院号="ZY000123",
        view="LIS_培养视图",
    )
    record = json.loads(log_path.read_text(encoding="utf-8").strip())
    for key in ("patient_name", "bed_no", "id_card", "住院号"):
        assert key not in record, f"PII 字段 {key} 不该落盘"
    assert record["view"] == "LIS_培养视图"


def test_case_key_must_be_redacted_form(tmp_path):
    """病例键只落脱敏形态：形态不符一律丢空，不落原始住院号。"""

    log_path = tmp_path / "casekey.log"
    logger = JsonLineLogger(path=log_path, to_stderr=False)
    logger.info("run", message="原始住院号不许落盘", case_key="ZY20260101001")
    record = json.loads(log_path.read_text(encoding="utf-8").strip())
    assert record["case_key"] == ""
    assert "ZY20260101001" not in log_path.read_text(encoding="utf-8")


def test_unknown_extra_fields_are_dropped(tmp_path):
    """字段白名单：不在表内的扩展字段一律丢弃。"""

    log_path = tmp_path / "extra.log"
    logger = JsonLineLogger(path=log_path, to_stderr=False)
    logger.info("run", message="消息", 随便一个字段="不该落盘", view="视图")
    record = json.loads(log_path.read_text(encoding="utf-8").strip())
    assert "随便一个字段" not in record
    assert record["view"] == "视图"


# ---------------------------------------------------------------------------
# 三、清洗函数本身
# ---------------------------------------------------------------------------


def test_redact_case_key_accepts_only_hmac_form():
    assert redact_case_key("9ae5a776899a8ffa#1") == "9ae5a776899a8ffa#1"
    assert redact_case_key("ZY20260101001") == ""
    assert redact_case_key("9AE5A776899A8FFA#1") == "", "大写不是脱敏形态"
    assert redact_case_key("") == ""
    assert redact_case_key(None) == ""


def test_scrub_text_masks_credentials_and_pii():
    scrubbed = scrub_text(
        "postgresql://u:pw@h:5432/d password=abc token=xyz Bearer abc123 "
        "身份证: 110101199003074567 姓名: 李四"
    )
    for leaked in ("pw@h", "abc", "xyz", "110101199003074567", "李四"):
        assert leaked not in scrubbed
    assert "***" in scrubbed


def test_scrub_mapping_drops_pii_keys_and_keeps_others():
    cleaned = scrub_mapping(
        {"case_key": "9ae5a776899a8ffa#1", "患者姓名": "王五", "床号": "03", "view": "视图"}
    )
    assert cleaned == {"case_key": "9ae5a776899a8ffa#1", "view": "视图"}


def test_log_event_to_json_is_stable():
    """事件对象本身的序列化稳定（字段顺序固定，便于 diff 日志）。"""

    event = LogEvent(
        ts="2026-12-01T00:00:00.000+00:00",
        level="INFO",
        event="run",
        code="X",
        carrier="c",
        case_key="9ae5a776899a8ffa#1",
        duration_ms=1.0,
        message="m",
    )
    assert event.to_json() == json.dumps(event.as_dict(), ensure_ascii=False)
    assert list(event.as_dict())[:8] == [
        "ts",
        "level",
        "event",
        "code",
        "carrier",
        "case_key",
        "duration_ms",
        "message",
    ]
