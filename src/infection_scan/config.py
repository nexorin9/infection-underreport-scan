"""运行配置面：所有凭据只从环境变量读取，不硬编码、不落盘、不进代码库。

本模块是三路入站与一路出站共用的配置面：

* 入站①数据库视图：``LIS_DB_*`` / ``HIS_DB_*``
* 入站②文件投递：``INFECTION_SCAN_INBOX``
* 入站③正式接口：``LIS_BASE_URL`` / ``LIS_TOKEN``
* 出站写回：``INFECTION_REPORT_BASE_URL`` / ``INFECTION_REPORT_TOKEN``
* 本地状态：``INFECTION_SCAN_DB`` / ``INFECTION_SCAN_PORT`` / ``INFECTION_SCAN_LOG``
* 病例主键派生：``CASE_KEY_SECRET``

缺失凭据时**不静默降级**：``Config.require`` 抛 ``ConfigError``，由 doctor 子命令
（运维通道）转成稳定错误码与一句可操作的修复建议。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Mapping

# 开发期默认密钥：仅用于本地跑通流程，doctor 自检会显式告警
DEVELOPMENT_CASE_KEY_SECRET = "dev-only-insecure-case-key-secret"

DEFAULT_DB_PATH = "data/infection_scan.sqlite3"
DEFAULT_INBOX_DIR = "inbox"
DEFAULT_PORT = 8770
DEFAULT_LOG_PATH = "logs/infection_scan.log"

#: 步骤账落盘位置（只增不改的 JSONL；回放子命令按此路径读）
DEFAULT_STEPS_LEDGER_PATH = "data/steps_ledger.jsonl"

#: 确认账落盘位置（只增不改的 JSONL；常驻服务每次状态推进追加一行）
DEFAULT_CONFIRM_LEDGER_PATH = "data/confirm_ledger.jsonl"

#: 只读视图查询超时上限（秒）
DEFAULT_DB_TIMEOUT_S = 15.0

#: 集成平台接口请求超时上限（秒）
DEFAULT_API_TIMEOUT_S = 20.0

#: 单批最多拉取的页数（防御：接口不返回 total_pages 时防死循环）
DEFAULT_API_MAX_PAGES = 100

#: 集成平台分页大小
DEFAULT_API_PAGE_SIZE = 200

#: HL7 前置机落盘目录
DEFAULT_HL7_INBOX_DIR = "hl7_inbox"

#: 出站上报请求超时上限（秒）
DEFAULT_REPORT_TIMEOUT_S = 20.0

#: 出站写回的退避重试总尝试次数（1 = 只首发不重试；3 = 首发 + ≤2 次退避重试）
DEFAULT_REPORT_MAX_ATTEMPTS = 3

#: 出站写回：退避起始等待秒数（之后按指数底数增长）
DEFAULT_REPORT_RETRY_BASE_S = 0.5

#: 出站写回：退避指数底数（2 = 0.5s → 1s → 2s）
DEFAULT_REPORT_RETRY_BASE = 2.0

#: 出站写回：单次退避的最长等待秒数（封顶，防退避越等越久）
DEFAULT_REPORT_RETRY_MAX_S = 30.0

#: 床号随上报带出的脱敏口径（omit / raw / masked）
DEFAULT_REPORT_BED_NO_POLICY = "omit"

#: 床号脱敏口径取值域（与 ingest/normalize.py 的 bed_no_for_report 同一组取值；
#: 这里独立列一份，避免配置面反向依赖摄入层）
REPORT_BED_NO_POLICIES: tuple[str, ...] = ("omit", "raw", "masked")

#: 五张只读视图的默认物理表名（院内可用环境变量覆盖）
DEFAULT_VIEW_TABLES: Mapping[str, str] = {
    "lis_culture_view": "lis_culture_view",
    "his_diagnosis_view": "his_diagnosis_view",
    "his_operation_view": "his_operation_view",
    "his_antibiotic_order_view": "his_antibiotic_order_view",
    "nurse_temperature_view": "nurse_temperature_view",
    # 住院视图：只用于统计「同期住院患者总数」（发病例次率的分母）
    "his_case_base_view": "his_case_base_view",
}


class ConfigError(RuntimeError):
    """配置缺失或非法。``code`` 为稳定错误码，供 doctor 与界面告警复用。"""

    def __init__(self, code: str, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint

    def __str__(self) -> str:  # pragma: no cover - 仅用于日志展示
        if self.hint:
            return f"[{self.code}] {self.message}（{self.hint}）"
        return f"[{self.code}] {self.message}"


@dataclass(frozen=True)
class Config:
    """一次性从环境变量装载的只读配置快照。"""

    # 入站①：只读 SQL 视图
    lis_db_dsn: str | None = None
    lis_db_user: str | None = None
    lis_db_password: str | None = None
    his_db_dsn: str | None = None
    his_db_user: str | None = None
    his_db_password: str | None = None
    # 入站①：五张只读视图的物理表名（院内可按实际改名，用环境变量覆盖）
    lis_culture_table: str = DEFAULT_VIEW_TABLES["lis_culture_view"]
    his_diagnosis_table: str = DEFAULT_VIEW_TABLES["his_diagnosis_view"]
    his_operation_table: str = DEFAULT_VIEW_TABLES["his_operation_view"]
    his_antibiotic_table: str = DEFAULT_VIEW_TABLES["his_antibiotic_order_view"]
    nurse_temperature_table: str = DEFAULT_VIEW_TABLES["nurse_temperature_view"]
    #: 病例基础视图物理表名（只用于统计同期住院患者总数，不产出病例记录）
    his_case_base_table: str = DEFAULT_VIEW_TABLES["his_case_base_view"]
    # 入站①：查询超时上限（秒）
    infection_scan_db_timeout_s: float = DEFAULT_DB_TIMEOUT_S
    # 入站②：文件投递
    infection_scan_inbox: str = DEFAULT_INBOX_DIR
    # 入站③：正式接口 / 前置机
    lis_base_url: str | None = None
    lis_token: str | None = None
    #: 入站③：接口请求超时上限（秒）
    infection_scan_api_timeout_s: float = DEFAULT_API_TIMEOUT_S
    #: 入站③：单批最多拉取页数
    infection_scan_api_max_pages: int = DEFAULT_API_MAX_PAGES
    #: 入站③：分页大小
    infection_scan_api_page_size: int = DEFAULT_API_PAGE_SIZE
    #: 入站③：HL7 前置机落盘目录
    infection_scan_hl7_inbox: str = DEFAULT_HL7_INBOX_DIR
    # 出站：院感监测系统上报接口
    infection_report_base_url: str | None = None
    infection_report_token: str | None = None
    #: 出站：上报请求超时上限（秒）
    infection_scan_report_timeout_s: float = DEFAULT_REPORT_TIMEOUT_S
    #: 出站：上报写回的退避重试总尝试次数（1 = 不重试；默认 3 = 首发 + ≤2 次退避）
    infection_scan_report_max_attempts: int = DEFAULT_REPORT_MAX_ATTEMPTS
    #: 出站：退避起始等待秒数（之后按指数底数增长）
    infection_scan_report_retry_base_s: float = DEFAULT_REPORT_RETRY_BASE_S
    #: 出站：退避指数底数（2 = 0.5s → 1s → 2s）
    infection_scan_report_retry_exponential_base: float = DEFAULT_REPORT_RETRY_BASE
    #: 出站：退避是否加随机抖动（避免多个候选同时重投撞在同一个点上）
    infection_scan_report_retry_jitter: bool = True
    #: 出站：单次退避的最长等待秒数（封顶）
    infection_scan_report_retry_max_s: float = DEFAULT_REPORT_RETRY_MAX_S
    #: 出站：床号随上报带出的脱敏口径（omit / raw / masked）
    infection_report_bed_no_policy: str = "omit"
    # 本地状态
    infection_scan_db: str = DEFAULT_DB_PATH
    infection_scan_port: int = DEFAULT_PORT
    infection_scan_log: str = DEFAULT_LOG_PATH
    #: 步骤账落盘位置（只增不改的 JSONL；回放按此路径读）
    infection_scan_steps_ledger: str = DEFAULT_STEPS_LEDGER_PATH
    #: 确认账落盘位置（只增不改的 JSONL；常驻服务每次状态推进追加一行）
    infection_scan_confirm_ledger: str = DEFAULT_CONFIRM_LEDGER_PATH
    # 病例主键派生
    case_key_secret: str = DEVELOPMENT_CASE_KEY_SECRET
    case_key_secret_is_default: bool = True
    # 额外透传（未在 dataclass 显式声明的环境变量）
    extra: Mapping[str, str] = field(default_factory=dict)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Config":
        env = os.environ if env is None else env

        def opt(name: str) -> str | None:
            value = env.get(name)
            if value is None:
                return None
            value = value.strip()
            return value or None

        secret = opt("CASE_KEY_SECRET")
        raw_port = opt("INFECTION_SCAN_PORT")
        try:
            port = int(raw_port) if raw_port else DEFAULT_PORT
        except ValueError as exc:
            raise ConfigError(
                "CONFIG_INVALID_PORT",
                f"环境变量 INFECTION_SCAN_PORT 取值非法：{raw_port!r}",
                "改为 1–65535 之间的整数端口",
            ) from exc

        known = {
            "LIS_DB_DSN",
            "LIS_DB_USER",
            "LIS_DB_PASSWORD",
            "HIS_DB_DSN",
            "HIS_DB_USER",
            "HIS_DB_PASSWORD",
            "LIS_CULTURE_TABLE",
            "HIS_DIAGNOSIS_TABLE",
            "HIS_OPERATION_TABLE",
            "HIS_ANTIBIOTIC_TABLE",
            "NURSE_TEMPERATURE_TABLE",
            "HIS_CASE_BASE_TABLE",
            "INFECTION_SCAN_DB_TIMEOUT_S",
            "INFECTION_SCAN_INBOX",
            "LIS_BASE_URL",
            "LIS_TOKEN",
            "INFECTION_SCAN_API_TIMEOUT_S",
            "INFECTION_SCAN_API_MAX_PAGES",
            "INFECTION_SCAN_API_PAGE_SIZE",
            "INFECTION_SCAN_HL7_INBOX",
            "INFECTION_REPORT_BASE_URL",
            "INFECTION_REPORT_TOKEN",
            "INFECTION_SCAN_REPORT_TIMEOUT_S",
            "INFECTION_SCAN_REPORT_MAX_ATTEMPTS",
            "INFECTION_SCAN_REPORT_RETRY_BASE_S",
            "INFECTION_SCAN_REPORT_RETRY_EXPONENTIAL_BASE",
            "INFECTION_SCAN_REPORT_RETRY_JITTER",
            "INFECTION_SCAN_REPORT_RETRY_MAX_S",
            "INFECTION_REPORT_BED_NO_POLICY",
            "INFECTION_SCAN_DB",
            "INFECTION_SCAN_PORT",
            "INFECTION_SCAN_LOG",
            "INFECTION_SCAN_STEPS_LEDGER",
            "INFECTION_SCAN_CONFIRM_LEDGER",
            "INFECTION_SCAN_STREAM_POLL_S",
            "INFECTION_SCAN_STREAM_IDLE_S",
            "CASE_KEY_SECRET",
        }
        return cls(
            lis_db_dsn=opt("LIS_DB_DSN"),
            lis_db_user=opt("LIS_DB_USER"),
            lis_db_password=opt("LIS_DB_PASSWORD"),
            his_db_dsn=opt("HIS_DB_DSN"),
            his_db_user=opt("HIS_DB_USER"),
            his_db_password=opt("HIS_DB_PASSWORD"),
            lis_culture_table=opt("LIS_CULTURE_TABLE") or DEFAULT_VIEW_TABLES["lis_culture_view"],
            his_diagnosis_table=opt("HIS_DIAGNOSIS_TABLE")
            or DEFAULT_VIEW_TABLES["his_diagnosis_view"],
            his_operation_table=opt("HIS_OPERATION_TABLE")
            or DEFAULT_VIEW_TABLES["his_operation_view"],
            his_antibiotic_table=opt("HIS_ANTIBIOTIC_TABLE")
            or DEFAULT_VIEW_TABLES["his_antibiotic_order_view"],
            nurse_temperature_table=opt("NURSE_TEMPERATURE_TABLE")
            or DEFAULT_VIEW_TABLES["nurse_temperature_view"],
            his_case_base_table=opt("HIS_CASE_BASE_TABLE")
            or DEFAULT_VIEW_TABLES["his_case_base_view"],
            infection_scan_db_timeout_s=_resolve_timeout(env),
            infection_scan_inbox=opt("INFECTION_SCAN_INBOX") or DEFAULT_INBOX_DIR,
            lis_base_url=opt("LIS_BASE_URL"),
            lis_token=opt("LIS_TOKEN"),
            infection_scan_api_timeout_s=_resolve_api_timeout(env),
            infection_scan_api_max_pages=_resolve_int(env, "INFECTION_SCAN_API_MAX_PAGES", DEFAULT_API_MAX_PAGES),
            infection_scan_api_page_size=_resolve_int(env, "INFECTION_SCAN_API_PAGE_SIZE", DEFAULT_API_PAGE_SIZE),
            infection_scan_hl7_inbox=opt("INFECTION_SCAN_HL7_INBOX") or DEFAULT_HL7_INBOX_DIR,
            infection_report_base_url=opt("INFECTION_REPORT_BASE_URL"),
            infection_report_token=opt("INFECTION_REPORT_TOKEN"),
            infection_scan_report_timeout_s=_resolve_report_timeout(env),
            infection_scan_report_max_attempts=_resolve_int(
                env, "INFECTION_SCAN_REPORT_MAX_ATTEMPTS", DEFAULT_REPORT_MAX_ATTEMPTS
            ),
            infection_scan_report_retry_base_s=_resolve_nonneg_float(
                env, "INFECTION_SCAN_REPORT_RETRY_BASE_S", DEFAULT_REPORT_RETRY_BASE_S
            ),
            infection_scan_report_retry_exponential_base=_resolve_nonneg_float(
                env,
                "INFECTION_SCAN_REPORT_RETRY_EXPONENTIAL_BASE",
                DEFAULT_REPORT_RETRY_BASE,
            ),
            infection_scan_report_retry_jitter=_resolve_bool(
                env, "INFECTION_SCAN_REPORT_RETRY_JITTER", True
            ),
            infection_scan_report_retry_max_s=_resolve_nonneg_float(
                env, "INFECTION_SCAN_REPORT_RETRY_MAX_S", DEFAULT_REPORT_RETRY_MAX_S
            ),
            infection_report_bed_no_policy=_resolve_bed_no_policy(env),
            infection_scan_db=opt("INFECTION_SCAN_DB") or DEFAULT_DB_PATH,
            infection_scan_port=port,
            infection_scan_log=opt("INFECTION_SCAN_LOG") or DEFAULT_LOG_PATH,
            infection_scan_steps_ledger=opt("INFECTION_SCAN_STEPS_LEDGER")
            or DEFAULT_STEPS_LEDGER_PATH,
            infection_scan_confirm_ledger=opt("INFECTION_SCAN_CONFIRM_LEDGER")
            or DEFAULT_CONFIRM_LEDGER_PATH,
            case_key_secret=secret or DEVELOPMENT_CASE_KEY_SECRET,
            case_key_secret_is_default=secret is None,
            extra={k: v for k, v in env.items() if k not in known},
        )

    def require(self, name: str) -> str:
        """取一个必需配置；缺失时抛带稳定错误码与修复建议的 ``ConfigError``。"""

        value = getattr(self, _ENV_ATTR_MAP.get(name, name.lower()), None)
        if not value:
            raise ConfigError(
                "CONFIG_MISSING",
                f"环境变量 {name} 未配置",
                f"在部署环境的 .env 中补上 {name} 后重启服务",
            )
        return str(value)

    def missing_required(self) -> list[str]:
        """列出当前缺失的必需环境变量名（doctor 自检用）。"""

        missing: list[str] = []
        for env_name in (
            "LIS_DB_DSN",
            "LIS_DB_USER",
            "LIS_DB_PASSWORD",
            "HIS_DB_DSN",
            "HIS_DB_USER",
            "HIS_DB_PASSWORD",
            "LIS_BASE_URL",
            "LIS_TOKEN",
            "INFECTION_REPORT_BASE_URL",
            "INFECTION_REPORT_TOKEN",
        ):
            if not getattr(self, _ENV_ATTR_MAP[env_name]):
                missing.append(env_name)
        return missing


# 环境变量名 → Config 属性名
_ENV_ATTR_MAP = {
    "LIS_DB_DSN": "lis_db_dsn",
    "LIS_DB_USER": "lis_db_user",
    "LIS_DB_PASSWORD": "lis_db_password",
    "HIS_DB_DSN": "his_db_dsn",
    "HIS_DB_USER": "his_db_user",
    "HIS_DB_PASSWORD": "his_db_password",
    "LIS_CULTURE_TABLE": "lis_culture_table",
    "HIS_DIAGNOSIS_TABLE": "his_diagnosis_table",
    "HIS_OPERATION_TABLE": "his_operation_table",
    "HIS_ANTIBIOTIC_TABLE": "his_antibiotic_table",
    "NURSE_TEMPERATURE_TABLE": "nurse_temperature_table",
    "HIS_CASE_BASE_TABLE": "his_case_base_table",
    "INFECTION_SCAN_DB_TIMEOUT_S": "infection_scan_db_timeout_s",
    "INFECTION_SCAN_INBOX": "infection_scan_inbox",
    "LIS_BASE_URL": "lis_base_url",
    "LIS_TOKEN": "lis_token",
    "INFECTION_SCAN_API_TIMEOUT_S": "infection_scan_api_timeout_s",
    "INFECTION_SCAN_API_MAX_PAGES": "infection_scan_api_max_pages",
    "INFECTION_SCAN_API_PAGE_SIZE": "infection_scan_api_page_size",
    "INFECTION_SCAN_HL7_INBOX": "infection_scan_hl7_inbox",
    "INFECTION_REPORT_BASE_URL": "infection_report_base_url",
    "INFECTION_REPORT_TOKEN": "infection_report_token",
    "INFECTION_SCAN_REPORT_TIMEOUT_S": "infection_scan_report_timeout_s",
    "INFECTION_SCAN_REPORT_MAX_ATTEMPTS": "infection_scan_report_max_attempts",
    "INFECTION_SCAN_REPORT_RETRY_BASE_S": "infection_scan_report_retry_base_s",
    "INFECTION_SCAN_REPORT_RETRY_EXPONENTIAL_BASE": (
        "infection_scan_report_retry_exponential_base"
    ),
    "INFECTION_SCAN_REPORT_RETRY_JITTER": "infection_scan_report_retry_jitter",
    "INFECTION_SCAN_REPORT_RETRY_MAX_S": "infection_scan_report_retry_max_s",
    "INFECTION_REPORT_BED_NO_POLICY": "infection_report_bed_no_policy",
    "INFECTION_SCAN_DB": "infection_scan_db",
    "INFECTION_SCAN_PORT": "infection_scan_port",
    "INFECTION_SCAN_LOG": "infection_scan_log",
    "INFECTION_SCAN_STEPS_LEDGER": "infection_scan_steps_ledger",
    "INFECTION_SCAN_CONFIRM_LEDGER": "infection_scan_confirm_ledger",
    "CASE_KEY_SECRET": "case_key_secret",
}


def _resolve_timeout(env: Mapping[str, str]) -> float:
    """查询超时上限：环境变量非法时回落到默认，不让一个错值把取数拖死。"""

    raw = (env.get("INFECTION_SCAN_DB_TIMEOUT_S") or "").strip()
    if not raw:
        return DEFAULT_DB_TIMEOUT_S
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_DB_TIMEOUT_S
    return value if value > 0 else DEFAULT_DB_TIMEOUT_S


def _resolve_api_timeout(env: Mapping[str, str]) -> float:
    """集成平台接口请求超时上限（非法值回落到默认）。"""

    raw = (env.get("INFECTION_SCAN_API_TIMEOUT_S") or "").strip()
    if not raw:
        return DEFAULT_API_TIMEOUT_S
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_API_TIMEOUT_S
    return value if value > 0 else DEFAULT_API_TIMEOUT_S


def _resolve_int(env: Mapping[str, str], name: str, default: int) -> int:
    """整数型配置：非法值回落到默认，不让一个错值把取数拖死。"""

    raw = (env.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def _resolve_report_timeout(env: Mapping[str, str]) -> float:
    """出站上报请求超时上限（非法值回落到默认）。"""

    raw = (env.get("INFECTION_SCAN_REPORT_TIMEOUT_S") or "").strip()
    if not raw:
        return DEFAULT_REPORT_TIMEOUT_S
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_REPORT_TIMEOUT_S
    return value if value > 0 else DEFAULT_REPORT_TIMEOUT_S


def _resolve_bed_no_policy(env: Mapping[str, str]) -> str:
    """床号随上报带出的脱敏口径（非法值回落到默认 ``omit``）。"""

    raw = (env.get("INFECTION_REPORT_BED_NO_POLICY") or "").strip()
    if raw in REPORT_BED_NO_POLICIES:
        return raw
    return DEFAULT_REPORT_BED_NO_POLICY


def _resolve_nonneg_float(env: Mapping[str, str], name: str, default: float) -> float:
    """非负浮点型配置（非法值回落到默认）。"""

    raw = (env.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value >= 0 else default


def _resolve_bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    """布尔型配置（``1/true/yes/on`` 为真，其余非法值回落到默认）。"""

    raw = (env.get(name) or "").strip().lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return default
