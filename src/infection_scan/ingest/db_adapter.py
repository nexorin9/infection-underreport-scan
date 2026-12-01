"""入站①：LIS / HIS 只读 SQL 视图 adapter。

院感筛查的数据来自院内两套系统的只读视图：LIS 的病原学培养回报视图，以及
HIS 的诊断 / 手术 / 抗菌药物医嘱视图与护理体温视图。本模块把这**五个视图
各自独立查询**，归一成与其他两路入站形态（文件投递、集成平台接口）**同一个**
内部结构 ``CaseRecord``，供一致性对拍（id 5）与判定链使用。

**只读**：全部 SQL 都是 ``SELECT``；连接用只读账号；本模块不写 HIS / LIS。
**凭据**：连接串、账号、口令只从环境变量读（:class:`infection_scan.config.Config`），
代码里不出现任何连接串字面量；测试只连 ``tests/`` 数据层的本地替身库。

**五条失败路径**（各有稳定错误码；出问题不静默、不猜）：

============================  ==============================  ==========================
失败                          错误码                           处理
============================  ==============================  ==========================
连不上                        ``LIS_DB_UNREACHABLE``           整批挂起，可重投
视图字段改名                  ``LIS_VIEW_COLUMN_RENAMED``      该视图标「未取到」→ 要素不可判
只读账号无权限                ``LIS_DB_PERMISSION_DENIED``     该视图标「未取到」+ 修复建议
客户端编码非 UTF-8            ``LIS_DB_ENCODING_MISMATCH``     该视图标「未取到」，不替换字符
查询超时                      ``LIS_DB_TIMEOUT``               该视图标「未取到」+ 标出视图名
============================  ==============================  ==========================

另有两条工程性错误码：``LIS_DB_DRIVER_UNAVAILABLE``（驱动未安装）、
``LIS_DB_CREDENTIAL_MISSING``（环境变量没配）、``LIS_DB_QUERY_FAILED``（其他查询错误）。

**「未取到」与「没有记录」是两回事**：视图查询成功但零行 → 状态 ``empty``；
视图查询失败 → 状态 ``unavailable``。下游判定层据此区分「该次住院确实没有手术」
与「手术视图没取到」——后者只能判 ``undetermined``（拒判，不猜），见
:func:`element_undecidable`。
"""

from __future__ import annotations

import importlib
import re
import sqlite3
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import urlparse

from ..config import DEFAULT_DB_TIMEOUT_S, Config
from ..normalize import (
    CaseRecord,
    IngestIssue,
    parse_date_value,
    parse_datetime_value,
)
from .normalize import (
    ANTIBIOTIC_VIEW,
    DIAGNOSIS_VIEW,
    OPERATION_VIEW,
    TEMPERATURE_VIEW,
    NormalizeErrorCode,
    NormalizeResult,
    RawCaseContext,
    RawCultureRow,
    normalize_records,
)

# ---------------------------------------------------------------------------
# 错误码与异常
# ---------------------------------------------------------------------------


class DbErrorCode:
    """只读视图取数的稳定错误码（界面告警文案与 docs/error-codes.md 同源）。"""

    LIS_DB_UNREACHABLE = "LIS_DB_UNREACHABLE"
    LIS_VIEW_COLUMN_RENAMED = "LIS_VIEW_COLUMN_RENAMED"
    LIS_DB_PERMISSION_DENIED = "LIS_DB_PERMISSION_DENIED"
    LIS_DB_ENCODING_MISMATCH = "LIS_DB_ENCODING_MISMATCH"
    LIS_DB_TIMEOUT = "LIS_DB_TIMEOUT"
    LIS_DB_DRIVER_UNAVAILABLE = "LIS_DB_DRIVER_UNAVAILABLE"
    LIS_DB_CREDENTIAL_MISSING = "LIS_DB_CREDENTIAL_MISSING"
    LIS_DB_QUERY_FAILED = "LIS_DB_QUERY_FAILED"
    #: 病例绑定不上（住院号缺失 / 住院次数缺失且按当前在院匹配不到）
    LIS_DB_CASE_UNBOUND = "LIS_DB_CASE_UNBOUND"
    #: 视图行级重复（标本号 + 病原体 + 送检日期 + 药物 全同）
    LIS_DB_DUPLICATE_ROW = "LIS_DB_DUPLICATE_ROW"


class DbAdapterError(RuntimeError):
    """一条取数失败：稳定错误码 + 载体（视图名）+ 原因摘要 + 可重投标记。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        view: str = "",
        hint: str = "",
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.view = view
        self.hint = hint
        self.retryable = retryable

    def as_issue(self) -> IngestIssue:
        """转成统一的摄入问题登记结构（供待人工处理清单落地）。"""

        parts = [self.code, self.view or "只读视图", self.message]
        if self.hint:
            parts.append(f"建议：{self.hint}")
        return IngestIssue(
            error_code=self.code,
            source=self.view or "只读视图",
            row=None,
            column=None,
            detail="｜".join(part for part in parts if part),
            retryable=self.retryable,
        )


#: 权限语义特征：命中即判「只读账号无权限」，而不是笼统的「连不上」
_PERMISSION_MARKERS: tuple[str, ...] = (
    "ora-01031",  # insufficient privileges
    "ora-00942",  # table or view does not exist（无授权时同样报这个）
    "ora-01017",  # insufficient privilege
    "insufficient privileges",
    "insufficient privilege",
    "permission denied",
    "access denied",
    "not authorized",
    "no such grant",
    "权限不足",
    "未授权",
    "拒绝访问",
)

#: 各类失败的院方可执行建议（doctor 自检与界面告警共用）
HINTS: Mapping[str, str] = {
    DbErrorCode.LIS_DB_UNREACHABLE: "核对 LIS/HIS 只读连接串与网络策略；确认后重跑本批（可重投）",
    DbErrorCode.LIS_DB_PERMISSION_DENIED: "请信息科给只读账号授予该视图的 SELECT 权限（不要给写权限）",
    DbErrorCode.LIS_VIEW_COLUMN_RENAMED: "请信息科按「期望字段名」核对视图列名，或在视图侧加回别名列",
    DbErrorCode.LIS_DB_ENCODING_MISMATCH: "确认数据库客户端编码为 UTF-8；不要用替换字符兜底掩盖脏数据",
    DbErrorCode.LIS_DB_TIMEOUT: "调大 INFECTION_SCAN_DB_TIMEOUT_S，或联系信息科确认视图是否被长事务锁住",
    DbErrorCode.LIS_DB_DRIVER_UNAVAILABLE: "在部署环境安装对应数据库驱动后重启服务",
    DbErrorCode.LIS_DB_CREDENTIAL_MISSING: "在部署环境的 .env 中补齐该只读账号配置后重启服务",
    DbErrorCode.LIS_DB_QUERY_FAILED: "按错误摘要核对视图名与查询语句；修正后重跑本批",
}

#: 异常摘要截断长度（防止把长堆栈写进台账与日志）
SUMMARY_MAX_LEN = 200

#: 默认查询超时上限（秒），可用环境变量 ``INFECTION_SCAN_DB_TIMEOUT_S`` 覆盖
DEFAULT_TIMEOUT_S = DEFAULT_DB_TIMEOUT_S


# ---------------------------------------------------------------------------
# 视图规格：五张只读视图各自独立查询
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ViewSpec:
    """一张只读视图的规格：逻辑名、所属系统、期望列、物理表名来源。"""

    name: str
    source: str  # "lis" / "his"
    config_attr: str  # 物理表名在 :class:`Config` 上的属性名
    env_name: str  # 对应的环境变量名（配置表与 doctor 用）
    default_table: str
    expected_columns: tuple[str, ...]
    purpose: str


LIS_CULTURE_VIEW = ViewSpec(
    name="LIS_培养视图",
    source="lis",
    config_attr="lis_culture_table",
    env_name="LIS_CULTURE_TABLE",
    default_table="lis_culture_view",
    expected_columns=(
        "标本号",
        "标本类型",
        "病原体名称",
        "药物名称",
        "敏感结果",
        "送检日期",
        "回报时间",
        "住院号",
        "住院次数",
        "科室编码",
        "科室名称",
    ),
    purpose="病原学培养回报（培养要素主来源）",
)

HIS_DIAGNOSIS_VIEW = ViewSpec(
    name="HIS_诊断视图",
    source="his",
    config_attr="his_diagnosis_table",
    env_name="HIS_DIAGNOSIS_TABLE",
    default_table="his_diagnosis_view",
    expected_columns=(
        "住院号",
        "住院次数",
        "诊断名称",
        "诊断编码",
        "诊断时间",
        "科室编码",
        "科室名称",
    ),
    purpose="疾病诊断（诊断要素）",
)

HIS_OPERATION_VIEW = ViewSpec(
    name="HIS_手术视图",
    source="his",
    config_attr="his_operation_table",
    env_name="HIS_OPERATION_TABLE",
    default_table="his_operation_view",
    expected_columns=(
        "住院号",
        "住院次数",
        "手术名称",
        "手术编码",
        "手术时间",
        "切口类型",
        "科室编码",
        "科室名称",
    ),
    purpose="手术记录与切口类型（手术要素）",
)

HIS_ANTIBIOTIC_VIEW = ViewSpec(
    name="HIS_抗菌药物医嘱视图",
    source="his",
    config_attr="his_antibiotic_table",
    env_name="HIS_ANTIBIOTIC_TABLE",
    default_table="his_antibiotic_order_view",
    expected_columns=(
        "住院号",
        "住院次数",
        "药品名称",
        "开始时间",
        "停嘱时间",
        "医嘱状态",
        "科室编码",
        "科室名称",
    ),
    purpose="抗菌药物医嘱与状态位（抗菌药物要素；停嘱与未开须由状态位区分）",
)

NURSE_TEMPERATURE_VIEW = ViewSpec(
    name="护理_体温视图",
    source="his",
    config_attr="nurse_temperature_table",
    env_name="NURSE_TEMPERATURE_TABLE",
    default_table="nurse_temperature_view",
    expected_columns=(
        "住院号",
        "住院次数",
        "测量时间",
        "体温值",
        "科室编码",
        "科室名称",
    ),
    purpose="护理体温单（体温要素与 38.5℃ 采样时点）",
)

#: 住院视图 —— 只用于统计「同期住院患者总数」（发病例次率的分母，附录 A.4.1）
#:
#: **它不产出病例记录**：住院视图里没有病原学回报，不会进判定链，也不进候选。
#: 它只回答一个问题：「这个监测月份同期有多少住院患者」。分母只能从这里来 ——
#: 从候选表反推等于把分母缩成感染面，算出来的率恒等于 100%。
#:
#: 因此本视图**不进** :data:`VIEW_SPECS`（那五张是判定链的要素来源），
#: 由 :meth:`DbAdapter.read_inpatient_view` 单独读。
HIS_INPATIENT_VIEW = ViewSpec(
    name="HIS_病例基础视图",
    source="his",
    config_attr="his_case_base_table",
    env_name="HIS_CASE_BASE_TABLE",
    default_table="his_case_base_view",
    expected_columns=(
        "住院号",
        "住院次数",
        "入院日期",
        "出院日期",
        "科室编码",
        "科室名称",
    ),
    purpose="同期住院患者总数（发病例次率的分母，不产出病例记录）",
)


#: 本轮取数的五张视图（顺序 = 判定链的要素顺序：诊断 → 培养 → 手术 → 抗菌药物 → 体温）
VIEW_SPECS: tuple[ViewSpec, ...] = (
    HIS_DIAGNOSIS_VIEW,
    LIS_CULTURE_VIEW,
    HIS_OPERATION_VIEW,
    HIS_ANTIBIOTIC_VIEW,
    NURSE_TEMPERATURE_VIEW,
)

#: 视图的**可选列**（视图里有才查；没有不算故障）。
#:
#: 诊断视图的「诊断类别」是唯一的可选列：附录 A.2.1 的疾病诊断与附录 A.2.2 的
#: 感染诊断在院内视图里是两条登记，靠这一列才分得开。院内视图没登记这一列时，
#: 诊断条目全部算疾病诊断，「感染诊断与疾病诊断是否对得上」这条判定不适用
#: （判定层 ``checkers/diagnosis.py`` 负责这个口径）。
OPTIONAL_VIEW_COLUMNS: Mapping[str, tuple[str, ...]] = {
    HIS_DIAGNOSIS_VIEW.name: ("诊断类别",),
}

#: 要素 → 主来源视图（用于「视图未取到 → 该要素不可判」的映射）
ELEMENT_VIEW_MAP: Mapping[str, str] = {
    "诊断": HIS_DIAGNOSIS_VIEW.name,
    "培养": LIS_CULTURE_VIEW.name,
    "手术": HIS_OPERATION_VIEW.name,
    "抗菌药物": HIS_ANTIBIOTIC_VIEW.name,
    "体温": NURSE_TEMPERATURE_VIEW.name,
}

#: 物理表名只允许字母、数字、下划线（防注入；表名来自环境变量）
_TABLE_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")


# ---------------------------------------------------------------------------
# 连接
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DbTarget:
    """一个只读数据源（凭据来自环境变量，代码里不落连接串）。"""

    label: str
    dsn: str
    user: str
    password: str
    timeout_s: float


#: DSN scheme → (驱动模块名, 安装建议)。``None`` 表示标准库自带。
_DRIVERS: Mapping[str, tuple[str | None, str]] = {
    "oracle": ("oracledb", "pip install oracledb"),
    "mysql": ("pymysql", "pip install PyMySQL"),
    "postgres": ("psycopg", "pip install 'psycopg[binary]'"),
    "postgresql": ("psycopg", "pip install 'psycopg[binary]'"),
    "sqlite": (None, "标准库 sqlite3，无需额外安装"),
}


def _parse_dsn(dsn: str) -> tuple[str, str]:
    """拆出 scheme 与 remainder（sqlite 走 remainder，其余交给 urlparse）。"""

    scheme, _, rest = dsn.partition("://")
    scheme = scheme.lower().strip()
    if scheme == "sqlite":
        return scheme, rest
    return scheme, dsn


def _connect_sqlite(path: str, timeout_s: float) -> sqlite3.Connection:
    """sqlite 连接（本地替身库与院内 sqlite 试点库）。

    * ``check_same_thread=False``：查询跑在带超时的看门狗线程里；
    * ``text_factory = bytes``：取值统一由本模块**严格**按 UTF-8 解码，
      脏字节走 ``LIS_DB_ENCODING_MISMATCH``，不用 sqlite 默认行为吞掉；
    * ``PRAGMA query_only = ON``：只读护栏，误写直接报错。
    """

    conn = sqlite3.connect(path, timeout=timeout_s, check_same_thread=False)
    conn.text_factory = bytes
    conn.execute("PRAGMA query_only = ON")
    return conn


def default_connector_factory(target: DbTarget) -> Any:
    """按 DSN scheme 建只读连接。

    院内常见组合：Oracle（cx_Oracle / python-oracledb）、MySQL（PyMySQL）、
    PostgreSQL（psycopg）。驱动缺失 → ``LIS_DB_DRIVER_UNAVAILABLE``（附安装建议）；
    连接被拒 → ``LIS_DB_UNREACHABLE``；连接报权限错 → ``LIS_DB_PERMISSION_DENIED``。
    """

    scheme, remainder = _parse_dsn(target.dsn)
    if scheme not in _DRIVERS:
        raise DbAdapterError(
            DbErrorCode.LIS_DB_DRIVER_UNAVAILABLE,
            f"不支持的连接串 scheme {scheme!r}（支持：{'、'.join(sorted(_DRIVERS))}）",
            view=target.label,
            hint=HINTS[DbErrorCode.LIS_DB_DRIVER_UNAVAILABLE],
        )

    if scheme == "sqlite":
        try:
            return _connect_sqlite(remainder, target.timeout_s)
        except Exception as exc:  # noqa: BLE001 - 统一转成稳定错误码
            raise _classify_connection_error(exc, target.label) from exc

    module_name, install_hint = _DRIVERS[scheme]
    assert module_name is not None
    try:
        module = importlib.import_module(module_name)
    except ImportError as exc:
        raise DbAdapterError(
            DbErrorCode.LIS_DB_DRIVER_UNAVAILABLE,
            f"未安装 {module_name} 驱动，无法连接 {target.label} 只读库",
            view=target.label,
            hint=f"{HINTS[DbErrorCode.LIS_DB_DRIVER_UNAVAILABLE]}（{install_hint}）",
        ) from exc

    parsed = urlparse(target.dsn)
    try:
        if scheme == "oracle":
            dsn = parsed.netloc + (parsed.path or "")
            conn = module.connect(user=target.user, password=target.password, dsn=dsn)
        elif scheme == "mysql":
            conn = module.connect(
                host=parsed.hostname or "127.0.0.1",
                port=parsed.port or 3306,
                user=target.user,
                password=target.password,
                database=(parsed.path or "/").lstrip("/") or None,
                connect_timeout=int(target.timeout_s),
                charset="utf8mb4",
            )
        else:  # postgres / postgresql
            conn = module.connect(
                target.dsn,
                user=target.user,
                password=target.password,
                connect_timeout=int(target.timeout_s),
            )
    except Exception as exc:  # noqa: BLE001 - 统一转成稳定错误码
        raise _classify_connection_error(exc, target.label) from exc
    return conn


def _classify_connection_error(exc: BaseException, label: str) -> DbAdapterError:
    """把连接期异常分类成稳定错误码。"""

    text = f"{type(exc).__name__}: {exc}"
    summary = text[:SUMMARY_MAX_LEN]
    lowered = text.lower()
    if any(marker in lowered for marker in _PERMISSION_MARKERS):
        return DbAdapterError(
            DbErrorCode.LIS_DB_PERMISSION_DENIED,
            f"{label} 只读账号无权限：{summary}",
            view=label,
            hint=HINTS[DbErrorCode.LIS_DB_PERMISSION_DENIED],
        )
    if isinstance(exc, UnicodeDecodeError):
        return DbAdapterError(
            DbErrorCode.LIS_DB_ENCODING_MISMATCH,
            f"{label} 返回的字节不是合法 UTF-8：{summary}",
            view=label,
            hint=HINTS[DbErrorCode.LIS_DB_ENCODING_MISMATCH],
        )
    return DbAdapterError(
        DbErrorCode.LIS_DB_UNREACHABLE,
        f"{label} 连不上：{summary}",
        view=label,
        hint=HINTS[DbErrorCode.LIS_DB_UNREACHABLE],
        retryable=True,
    )


def _set_client_encoding(conn: Any, scheme: str) -> None:
    """显式设置客户端编码为 UTF-8（不做这件事，脏字节会静默变成替换字符）。"""

    cursor = conn.cursor()
    try:
        if scheme == "mysql":
            cursor.execute("SET NAMES utf8mb4")
        elif scheme == "oracle":
            cursor.execute("ALTER SESSION SET NLS_LANG='AMERICAN.AL32UTF8'")
        elif scheme in ("postgres", "postgresql"):
            cursor.execute("SET client_encoding TO 'UTF8'")
        else:  # sqlite：客户端编码由库文件决定，这里只做一次只读确认
            cursor.execute("PRAGMA encoding")
    finally:
        cursor.close()


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------


def _run_query(
    conn: Any,
    sql: str,
    timeout_s: float,
    *,
    view: str,
) -> tuple[list[str], list[tuple[Any, ...]]]:
    """执行一条只读查询，带看门狗超时。

    DB-API 没有统一的超时语义（本模块不替驱动猜），因此把查询放到一个
    看门狗线程里跑：超过上限仍未返回就报 ``LIS_DB_TIMEOUT`` 并标出是哪个视图。
    """

    outcome: dict[str, Any] = {}

    def _work() -> None:
        try:
            cursor = conn.cursor()
            try:
                cursor.execute(sql)
                columns = [str(desc[0]) for desc in (cursor.description or [])]
                rows = cursor.fetchall()
            finally:
                cursor.close()
            outcome["result"] = (columns, rows)
        except BaseException as exc:  # noqa: BLE001 - 统一转成稳定错误码
            outcome["error"] = exc

    worker = threading.Thread(target=_work, name="infection-scan-db-query", daemon=True)
    worker.start()
    worker.join(timeout_s)
    if worker.is_alive():
        raise DbAdapterError(
            DbErrorCode.LIS_DB_TIMEOUT,
            f"视图 {view} 的查询超过 {timeout_s:g} 秒未返回",
            view=view,
            hint=HINTS[DbErrorCode.LIS_DB_TIMEOUT],
            retryable=True,
        )
    if "error" in outcome:
        raise _classify_query_error(outcome["error"], view=view)
    return outcome["result"]


def _classify_query_error(exc: BaseException, *, view: str) -> DbAdapterError:
    """把查询期异常分类成稳定错误码。"""

    text = f"{type(exc).__name__}: {exc}"
    summary = text[:SUMMARY_MAX_LEN]
    lowered = text.lower()
    if isinstance(exc, UnicodeDecodeError):
        return DbAdapterError(
            DbErrorCode.LIS_DB_ENCODING_MISMATCH,
            f"视图 {view} 返回的字节不是合法 UTF-8：{summary}",
            view=view,
            hint=HINTS[DbErrorCode.LIS_DB_ENCODING_MISMATCH],
        )
    if any(marker in lowered for marker in _PERMISSION_MARKERS):
        return DbAdapterError(
            DbErrorCode.LIS_DB_PERMISSION_DENIED,
            f"视图 {view} 只读账号无权限：{summary}",
            view=view,
            hint=HINTS[DbErrorCode.LIS_DB_PERMISSION_DENIED],
        )
    return DbAdapterError(
        DbErrorCode.LIS_DB_QUERY_FAILED,
        f"视图 {view} 查询失败：{summary}",
        view=view,
        hint=HINTS[DbErrorCode.LIS_DB_QUERY_FAILED],
        retryable=True,
    )


def _decode_cell(value: Any, *, view: str, column: str, row_index: int) -> Any:
    """把字节严格按 UTF-8 解码；解不出就报错，**不**用替换字符兜底。"""

    if isinstance(value, bytes):
        try:
            return value.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise DbAdapterError(
                DbErrorCode.LIS_DB_ENCODING_MISMATCH,
                f"视图 {view} 第 {row_index} 行「{column}」列的字节不是合法 UTF-8",
                view=view,
                hint=HINTS[DbErrorCode.LIS_DB_ENCODING_MISMATCH],
            ) from exc
    return value


def _validate_columns(spec: ViewSpec, actual: Sequence[str]) -> None:
    """列名与期望集合不匹配 → ``LIS_VIEW_COLUMN_RENAMED``。

    **不按位置猜列**：字段改名后按列序取数会把「送检日期」读成「回报时间」，
    那是把别人的数据改成我们的口径。因此宁可整张视图标为未取到。
    """

    actual_set = {name for name in actual}
    missing = [name for name in spec.expected_columns if name not in actual_set]
    if not missing:
        return
    raise _renamed_column_error(spec, actual, f"缺少 {len(missing)} 列")


def _resolve_table(spec: ViewSpec, config: Config) -> str:
    """物理表名：配置面优先（环境变量覆盖），默认值兜底；只允许标识符形态。"""

    table = str(getattr(config, spec.config_attr, "") or spec.default_table).strip()
    if not _TABLE_NAME_RE.match(table):
        raise DbAdapterError(
            DbErrorCode.LIS_DB_QUERY_FAILED,
            f"视图 {spec.name} 的物理表名非法：{table!r}（只允许字母、数字、下划线）",
            view=spec.name,
            hint=HINTS[DbErrorCode.LIS_DB_QUERY_FAILED],
        )
    return table


def _build_sql(
    spec: ViewSpec,
    config: Config,
    *,
    extra_columns: Sequence[str] = (),
) -> str:
    table = _resolve_table(spec, config)
    columns = ", ".join([*spec.expected_columns, *extra_columns])
    return f"SELECT {columns} FROM {table}"


def _probe_actual_columns(
    conn: Any,
    spec: ViewSpec,
    config: Config,
    timeout_s: float,
) -> list[str]:
    """探测视图的**实际**列名。

    用 ``SELECT * … WHERE 1 = 0`` 只取列元数据、不取任何数据行：既能拿到
    「实际列名」用于给信息科对照，又不会把姓名 / 床号之类字段读进内存。
    """

    table = _resolve_table(spec, config)
    try:
        columns, _rows = _run_query(
            conn, f"SELECT * FROM {table} WHERE 1 = 0", timeout_s, view=spec.name
        )
    except DbAdapterError:
        return []
    return list(columns)


def _renamed_column_error(spec: ViewSpec, actual: Sequence[str], reason: str) -> DbAdapterError:
    """字段改名错误：给出「期望字段名 vs 实际列名」对照。"""

    actual_set = set(actual)
    mapping = "；".join(
        f"{name}={'同名' if name in actual_set else '未命中'}" for name in spec.expected_columns
    )
    actual_text = "、".join(actual) if actual else "(未能取得实际列名)"
    return DbAdapterError(
        DbErrorCode.LIS_VIEW_COLUMN_RENAMED,
        (
            f"视图 {spec.name} 字段与期望不一致。期望字段对照：{mapping}。"
            f"实际列名：{actual_text}。数据库原始报错：{reason[:SUMMARY_MAX_LEN]}"
        ),
        view=spec.name,
        hint=HINTS[DbErrorCode.LIS_VIEW_COLUMN_RENAMED],
    )


def _looks_like_identifier_error(message: str) -> bool:
    """报错是否像「字段/标识符不存在」——即信息科改了字段名。"""

    lowered = message.lower()
    return any(
        marker in lowered
        for marker in (
            "ora-00904",
            "invalid identifier",
            "unknown column",
            "no such column",
            "column not found",
            "unknown object name",
            "ora-00942",
        )
    )


# ---------------------------------------------------------------------------
# 结果结构
# ---------------------------------------------------------------------------


@dataclass
class ViewState:
    """一张视图的取数状态。

    * ``ok`` —— 查询成功且有数据
    * ``empty`` —— 查询成功但零行（**该次住院确实没有**，与「未取到」不同）
    * ``unavailable`` —— 查询失败 / 列改名 / 权限 / 超时 / 编码（该要素不可判）
    """

    view: str
    status: str
    error_code: str = ""
    detail: str = ""
    row_count: int = 0

    @property
    def unavailable(self) -> bool:
        return self.status == "unavailable"


@dataclass
class DbIngestResult:
    """一次只读视图取数的结果。"""

    records: list[CaseRecord] = field(default_factory=list)
    issues: list[IngestIssue] = field(default_factory=list)
    view_states: dict[str, ViewState] = field(default_factory=dict)
    #: 整批是否挂起（连接级失败）：挂起的批次不得入库，等重投
    batch_suspended: bool = False

    def view_state(self, view: str) -> ViewState:
        return self.view_states.get(
            view, ViewState(view=view, status="unavailable", error_code=DbErrorCode.LIS_DB_QUERY_FAILED)
        )

    def element_state(self, element: str) -> str:
        """要素对应的视图状态：``ok`` / ``empty`` / ``unavailable``。"""

        view = ELEMENT_VIEW_MAP.get(element)
        if view is None:
            return "unavailable"
        return self.view_state(view).status

    def source_views(self) -> tuple[str, ...]:
        """本批**实际读到**的视图清单（按规格顺序），供结论的 ``source_views`` 用。"""

        return tuple(
            spec.name for spec in VIEW_SPECS if self.view_state(spec.name).status in ("ok", "empty")
        )


def element_undecidable(result: DbIngestResult, element: str) -> bool:
    """视图未取到 → 该要素**不可判**（undetermined），不得按「要素缺失」处理。

    「该次住院没有手术记录」与「手术视图没取到」在数据上都是空列表，
    只有把视图状态带上才分得开。判定层（id 25/27/30）据此落四值结论。
    """

    return result.element_state(element) == "unavailable"


# ---------------------------------------------------------------------------
# 体检探针（doctor 自检用）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ViewProbe:
    """一张只读视图的体检结果（**不读任何数据行**，只取列元数据）。"""

    view: str
    table: str
    status: str  # "ok" / "renamed" / "unavailable"
    error_code: str = ""
    detail: str = ""
    #: 期望存在但实际没有的列名
    missing_columns: tuple[str, ...] = ()
    #: 视图实际返回的列名
    actual_columns: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return self.status == "ok"


def probe_views(
    target: DbTarget,
    specs: Sequence[ViewSpec],
    config: Config,
    *,
    timeout_s: float | None = None,
    connector_factory: Callable[[DbTarget], Any] | None = None,
) -> list[ViewProbe]:
    """只读体检：连一次库，逐视图核对**列名**是否与期望一致。

    探针只发 ``SELECT * … WHERE 1 = 0``：拿得到列元数据、读不到任何数据行，
    因此既能给信息科「期望字段 vs 实际列名」的对照，又不会把患者明细读进
    内存。**只做只读探测**，不写、不建表、不改视图。
    """

    limit = float(timeout_s if timeout_s is not None else config.infection_scan_db_timeout_s)
    factory = connector_factory or default_connector_factory

    if not target.dsn or not target.user:
        return [
            ViewProbe(
                view=spec.name,
                table=str(getattr(config, spec.config_attr, "") or spec.default_table),
                status="unavailable",
                error_code=DbErrorCode.LIS_DB_CREDENTIAL_MISSING,
                detail=f"{target.label} 只读连接串或账号未配置",
            )
            for spec in specs
        ]

    try:
        conn = factory(target)
    except DbAdapterError as exc:
        return [
            ViewProbe(
                view=spec.name,
                table=str(getattr(config, spec.config_attr, "") or spec.default_table),
                status="unavailable",
                error_code=exc.code,
                detail=exc.message,
            )
            for spec in specs
        ]
    except Exception as exc:  # noqa: BLE001 - 注入的连接器抛的原始异常
        failure = _classify_connection_error(exc, target.label)
        return [
            ViewProbe(
                view=spec.name,
                table=str(getattr(config, spec.config_attr, "") or spec.default_table),
                status="unavailable",
                error_code=failure.code,
                detail=failure.message,
            )
            for spec in specs
        ]

    scheme, _remainder = _parse_dsn(target.dsn)
    try:
        _set_client_encoding(conn, scheme)
    except Exception as exc:  # noqa: BLE001 - 编码设置失败按编码问题记
        failure = _classify_query_error(exc, view=target.label)
        return [
            ViewProbe(
                view=spec.name,
                table=str(getattr(config, spec.config_attr, "") or spec.default_table),
                status="unavailable",
                error_code=failure.code,
                detail=failure.message,
            )
            for spec in specs
        ]

    probes: list[ViewProbe] = []
    for spec in specs:
        table = str(getattr(config, spec.config_attr, "") or spec.default_table)
        try:
            actual = _probe_actual_columns(conn, spec, config, limit)
        except DbAdapterError as exc:
            probes.append(
                ViewProbe(
                    view=spec.name,
                    table=table,
                    status="unavailable",
                    error_code=exc.code,
                    detail=exc.message,
                )
            )
            continue
        if not actual:
            probes.append(
                ViewProbe(
                    view=spec.name,
                    table=table,
                    status="unavailable",
                    error_code=DbErrorCode.LIS_DB_QUERY_FAILED,
                    detail=f"视图 {spec.name} 取不到列元数据",
                )
            )
            continue
        actual_set = set(actual)
        missing = tuple(name for name in spec.expected_columns if name not in actual_set)
        if missing:
            failure = _renamed_column_error(spec, actual, f"缺少 {len(missing)} 列")
            probes.append(
                ViewProbe(
                    view=spec.name,
                    table=table,
                    status="renamed",
                    error_code=DbErrorCode.LIS_VIEW_COLUMN_RENAMED,
                    detail=failure.message,
                    missing_columns=missing,
                    actual_columns=tuple(actual),
                )
            )
            continue
        probes.append(
            ViewProbe(
                view=spec.name,
                table=table,
                status="ok",
                actual_columns=tuple(actual),
            )
        )
    return probes


# ---------------------------------------------------------------------------
# 装配
# ---------------------------------------------------------------------------


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _opt_text(value: Any) -> str | None:
    """可选文本列：空值统一成 ``None``（与文件投递路的行内字段同形）。"""

    text = _text(value)
    return text or None


def _int_or_none(value: Any) -> int | None:
    """住院次数只认整数类型；字符串不硬转（避免替别人改口径）。"""

    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def _index_by_case(
    rows: Sequence[Mapping[str, Any]],
) -> dict[tuple[str, int], list[Mapping[str, Any]]]:
    """按 (住院号, 住院次数) 给视图行建索引。"""

    index: dict[tuple[str, int], list[Mapping[str, Any]]] = {}
    for row in rows:
        inpatient_no = _text(row.get("住院号"))
        times = _int_or_none(row.get("住院次数"))
        if not inpatient_no or times is None:
            continue
        index.setdefault((inpatient_no, times), []).append(row)
    return index


def _diagnosis_entry(row: Mapping[str, Any]) -> dict[str, Any]:
    """一条诊断记录 → 上下文条目。

    ``诊断类别`` 是**可选列**（视图里有才有）：院内视图登记了这一列，
    疾病诊断（附录 A.2.1）与感染诊断（附录 A.2.2）才分得开；没有这一列时
    条目里就不带类别，判定层按「全部算疾病诊断」处理（不猜）。
    """

    entry: dict[str, Any] = {
        "name": _text(row.get("诊断名称")),
        "code": _opt_text(row.get("诊断编码")),
        "time": _opt_text(row.get("诊断时间")),
        "dept": _text(row.get("科室编码")),
    }
    category = _text(row.get("诊断类别"))
    if category:
        entry["category"] = category
    return entry


def _build_records(
    culture_rows: Sequence[Mapping[str, Any]],
    diagnosis_rows: Sequence[Mapping[str, Any]],
    operation_rows: Sequence[Mapping[str, Any]],
    antibiotic_rows: Sequence[Mapping[str, Any]],
    temperature_rows: Sequence[Mapping[str, Any]],
    *,
    case_key_secret: str,
    unavailable_sources: Sequence[str] = (),
) -> NormalizeResult:
    """把五张视图的行装配成统一 ``CaseRecord``。

    分组口径与文件投递路保持一致：培养视图按 (标本号, 病原体名称) 分组
    （一个标本多行药敏 → 一条记录、多条药敏），其余四张视图按
    (住院号, 住院次数) 挂到病例上。归一化与实体绑定由共享层
    ``ingest/normalize.py`` 完成，三路入站走同一段代码。
    """

    diagnosis_index = _index_by_case(diagnosis_rows)
    operation_index = _index_by_case(operation_rows)
    antibiotic_index = _index_by_case(antibiotic_rows)
    temperature_index = _index_by_case(temperature_rows)

    raw_rows: list[RawCultureRow] = []
    for row in culture_rows:
        send_date, _error = parse_date_value(_text(row.get("送检日期")))
        report_time, _time_error = parse_datetime_value(_text(row.get("回报时间")))
        raw_rows.append(
            RawCultureRow(
                specimen_no=_text(row.get("标本号")),
                pathogen_name=_text(row.get("病原体名称")),
                specimen_type=_text(row.get("标本类型")),
                drug_name=_text(row.get("药物名称")),
                susceptibility_result=_text(row.get("敏感结果")),
                culture_send_date=send_date,
                culture_report_time=report_time,
                inpatient_no=_text(row.get("住院号")),
                inpatient_times=_int_or_none(row.get("住院次数")),
                dept_code=_text(row.get("科室编码")),
                dept_name=_text(row.get("科室名称")),
                source=LIS_CULTURE_VIEW.name,
            )
        )

    # 上下文四组事实：视图**取到了但该病例没有行** → 空集合（[]）；
    # 视图**不可用** → 未取到（None）。两者不能混。
    diagnosis_entries: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for key, rows in diagnosis_index.items():
        diagnosis_entries[key] = [_diagnosis_entry(row) for row in rows]
    operation_entries: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for key, rows in operation_index.items():
        operation_entries[key] = [
            {
                "name": _text(row.get("手术名称")),
                "code": _opt_text(row.get("手术编码")),
                "time": _opt_text(row.get("手术时间")),
                "incision_type": _opt_text(row.get("切口类型")),
                "dept": _text(row.get("科室编码")),
            }
            for row in rows
        ]
    antibiotic_entries: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for key, rows in antibiotic_index.items():
        antibiotic_entries[key] = [
            {
                "name": _text(row.get("药品名称")),
                "start": _opt_text(row.get("开始时间")),
                "stop": _opt_text(row.get("停嘱时间")),
                "status": _text(row.get("医嘱状态")),
                "dept": _text(row.get("科室编码")),
            }
            for row in rows
        ]
    temperature_entries: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for key, rows in temperature_index.items():
        temperature_entries[key] = [
            {
                "time": _text(row.get("测量时间")),
                "value": row.get("体温值"),
                "dept": _text(row.get("科室编码")),
            }
            for row in rows
        ]

    unavailable = set(unavailable_sources)
    view_fields: tuple[tuple[str, str, dict[tuple[str, int], list[dict[str, Any]]]], ...] = (
        (DIAGNOSIS_VIEW, "diagnosis", diagnosis_entries),
        (OPERATION_VIEW, "operation", operation_entries),
        (ANTIBIOTIC_VIEW, "antibiotic_order", antibiotic_entries),
        (TEMPERATURE_VIEW, "temperature", temperature_entries),
    )

    all_keys: set[tuple[str, int]] = set()
    for _view, _field_name, entries in view_fields:
        all_keys.update(entries.keys())

    contexts: dict[tuple[str, int], RawCaseContext] = {}
    for key in all_keys:
        context = RawCaseContext()
        read_views: list[str] = []
        missing_views: list[str] = []
        for view, field_name, entries in view_fields:
            if view in unavailable:
                missing_views.append(view)
                continue
            read_views.append(view)
            setattr(context, field_name, list(entries.get(key, [])))
        context.source_views = tuple(read_views)
        context.missing_sources = tuple(missing_views)
        contexts[key] = context

    normalized = normalize_records(
        raw_rows,
        case_key_secret=case_key_secret,
        contexts=contexts,
        culture_source=LIS_CULTURE_VIEW.name,
        unavailable_sources=unavailable_sources,
        keep_unbound=True,
        issue_codes={
            NormalizeErrorCode.MISSING_INPATIENT_NO: DbErrorCode.LIS_DB_CASE_UNBOUND,
            NormalizeErrorCode.MISSING_INPATIENT_TIMES: DbErrorCode.LIS_DB_CASE_UNBOUND,
            NormalizeErrorCode.AMBIGUOUS_INPATIENT_TIMES: DbErrorCode.LIS_DB_CASE_UNBOUND,
            NormalizeErrorCode.DUPLICATE_ROW: DbErrorCode.LIS_DB_DUPLICATE_ROW,
        },
    )
    return normalized


# ---------------------------------------------------------------------------
# Adapter
# ---------------------------------------------------------------------------


class DbAdapter:
    """LIS / HIS 只读 SQL 视图 adapter。

    典型用法::

        result = DbAdapter(Config.from_env()).read()
        for record in result.records:
            ...  # 与文件投递路、接口路产出同一个 CaseRecord

    测试通过 ``connector_factory`` 注入本地替身库连接（``tests/`` 数据层）。
    """

    def __init__(
        self,
        config: Config | None = None,
        *,
        connector_factory: Callable[[DbTarget], Any] | None = None,
        timeout_s: float | None = None,
    ) -> None:
        self._config = config or Config.from_env()
        self._timeout_s = (
            timeout_s if timeout_s is not None else float(self._config.infection_scan_db_timeout_s)
        )
        self._connector_factory = connector_factory or default_connector_factory

    # -- 配置 ---------------------------------------------------------------

    @property
    def timeout_s(self) -> float:
        return self._timeout_s

    def _targets(self) -> dict[str, DbTarget]:
        cfg = self._config
        return {
            "lis": DbTarget(
                label="LIS",
                dsn=cfg.lis_db_dsn or "",
                user=cfg.lis_db_user or "",
                password=cfg.lis_db_password or "",
                timeout_s=self._timeout_s,
            ),
            "his": DbTarget(
                label="HIS",
                dsn=cfg.his_db_dsn or "",
                user=cfg.his_db_user or "",
                password=cfg.his_db_password or "",
                timeout_s=self._timeout_s,
            ),
        }

    # -- 主流程 -------------------------------------------------------------

    def read(self) -> DbIngestResult:
        """读五张只读视图，产出统一 ``CaseRecord`` 与取数问题清单。"""

        result = DbIngestResult()
        rows_by_view: dict[str, list[dict[str, Any]]] = {}

        for source, target in self._targets().items():
            specs = [spec for spec in VIEW_SPECS if spec.source == source]
            if not target.dsn or not target.user:
                for spec in specs:
                    self._mark_unavailable(
                        result,
                        spec,
                        DbAdapterError(
                            DbErrorCode.LIS_DB_CREDENTIAL_MISSING,
                            f"{target.label} 只读连接串或账号未配置",
                            view=spec.name,
                            hint=HINTS[DbErrorCode.LIS_DB_CREDENTIAL_MISSING],
                        ),
                    )
                continue

            try:
                conn = self._connector_factory(target)
            except DbAdapterError as exc:
                for spec in specs:
                    self._mark_unavailable(result, spec, exc)
                if exc.code == DbErrorCode.LIS_DB_UNREACHABLE:
                    result.batch_suspended = True
                continue
            except Exception as exc:  # noqa: BLE001 - 注入的连接器抛的原始异常
                failure = _classify_connection_error(exc, target.label)
                for spec in specs:
                    self._mark_unavailable(result, spec, failure)
                if failure.code == DbErrorCode.LIS_DB_UNREACHABLE:
                    result.batch_suspended = True
                continue

            scheme, _remainder = _parse_dsn(target.dsn)
            try:
                _set_client_encoding(conn, scheme)
            except Exception as exc:  # noqa: BLE001 - 编码设置失败按编码问题记
                for spec in specs:
                    self._mark_unavailable(
                        result,
                        spec,
                        _classify_query_error(exc, view=spec.name),
                    )
                continue

            for spec in specs:
                try:
                    rows = self._read_view(conn, spec)
                except DbAdapterError as exc:
                    self._mark_unavailable(result, spec, exc)
                    if exc.code in (DbErrorCode.LIS_DB_UNREACHABLE, DbErrorCode.LIS_DB_TIMEOUT):
                        result.batch_suspended = True
                    continue
                rows_by_view[spec.name] = rows
                result.view_states[spec.name] = ViewState(
                    view=spec.name,
                    status="ok" if rows else "empty",
                    row_count=len(rows),
                )

        unavailable = [
            spec.name
            for spec in VIEW_SPECS
            if getattr(result.view_states.get(spec.name), "status", "") == "unavailable"
        ]
        normalized = _build_records(
            rows_by_view.get(LIS_CULTURE_VIEW.name, []),
            rows_by_view.get(HIS_DIAGNOSIS_VIEW.name, []),
            rows_by_view.get(HIS_OPERATION_VIEW.name, []),
            rows_by_view.get(HIS_ANTIBIOTIC_VIEW.name, []),
            rows_by_view.get(NURSE_TEMPERATURE_VIEW.name, []),
            case_key_secret=self._config.case_key_secret,
            unavailable_sources=unavailable,
        )
        result.records = normalized.records
        result.issues.extend(normalized.issues)
        return result

    # -- 单视图 -------------------------------------------------------------

    def _optional_columns(self, conn: Any, spec: ViewSpec) -> tuple[str, ...]:
        """这张视图**实际存在**的可选列（视图里有才查，没有就不查）。

        可选列与必需列的区别：必需列缺了 = 字段被改名 → 整张视图不可用
        （``LIS_VIEW_COLUMN_RENAMED``）；可选列缺了 = 院内视图还没登记这一列
        → 该字段按「未取到」处理，不算故障。

        目前只有一处可选列：诊断视图的「诊断类别」——附录 A.2.1 的疾病诊断与
        附录 A.2.2 的感染诊断在院内视图里是两条登记，靠这一列才分得开。
        没有这一列时全部条目算疾病诊断，交集核对不适用（判定层负责）。
        """

        optional = OPTIONAL_VIEW_COLUMNS.get(spec.name, ())
        if not optional:
            return ()
        try:
            actual = set(_probe_actual_columns(conn, spec, self._config, self._timeout_s))
        except DbAdapterError:
            # 探测失败不阻断主查询：可选列拿不到就当没有这张列。
            return ()
        return tuple(column for column in optional if column in actual)

    def _read_view(self, conn: Any, spec: ViewSpec) -> list[dict[str, Any]]:
        sql = _build_sql(spec, self._config, extra_columns=self._optional_columns(conn, spec))
        try:
            columns, rows = _run_query(conn, sql, self._timeout_s, view=spec.name)
        except DbAdapterError as exc:
            # 字段被改名时，数据库会直接报「标识符无效」；这时要给出
            # 「期望字段名 vs 实际列名」对照，而不是一句笼统的查询失败。
            if exc.code == DbErrorCode.LIS_DB_QUERY_FAILED and _looks_like_identifier_error(
                exc.message
            ):
                actual = _probe_actual_columns(conn, spec, self._config, self._timeout_s)
                if set(actual) != set(spec.expected_columns):
                    raise _renamed_column_error(spec, actual, exc.message) from exc
            raise
        _validate_columns(spec, columns)
        decoded: list[dict[str, Any]] = []
        for row_index, row in enumerate(rows, start=1):
            record: dict[str, Any] = {}
            for column_name, value in zip(columns, row):
                record[column_name] = _decode_cell(
                    value, view=spec.name, column=column_name, row_index=row_index
                )
            decoded.append(record)
        return decoded

    def read_inpatient_view(self) -> tuple[list[dict[str, Any]], DbAdapterError | None]:
        """读住院视图（只读），返回 ``(行, 失败原因)``。

        **这张视图不产出病例记录** —— 它只用于统计「同期住院患者总数」
        （发病例次率的分母，附录 A.4.1），因此单独读、单独返回，不混进
        :meth:`read` 的五视图判定链取数。

        失败路径与五视图一致（凭据缺失 / 连不上 / 权限不足 / 超时 / 字段改名 /
        客户端编码不是 UTF-8），各带稳定错误码；失败时行数为 0 且**不猜列位置**。
        """

        target = self._targets().get(HIS_INPATIENT_VIEW.source)
        if target is None or not target.dsn or not target.user:
            return [], DbAdapterError(
                DbErrorCode.LIS_DB_CREDENTIAL_MISSING,
                f"{target.label if target else 'HIS'} 只读连接串或账号未配置",
                view=HIS_INPATIENT_VIEW.name,
                hint=HINTS[DbErrorCode.LIS_DB_CREDENTIAL_MISSING],
            )

        try:
            conn = self._connector_factory(target)
        except DbAdapterError as exc:
            return [], exc
        except Exception as exc:  # noqa: BLE001 - 注入的连接器抛的原始异常
            return [], _classify_connection_error(exc, target.label)

        scheme, _remainder = _parse_dsn(target.dsn)
        try:
            _set_client_encoding(conn, scheme)
        except Exception as exc:  # noqa: BLE001 - 编码设置失败按编码问题记
            return [], _classify_query_error(exc, view=HIS_INPATIENT_VIEW.name)

        try:
            rows = self._read_view(conn, HIS_INPATIENT_VIEW)
        except DbAdapterError as exc:
            return [], exc
        return rows, None

    def _mark_unavailable(
        self,
        result: DbIngestResult,
        spec: ViewSpec,
        error: DbAdapterError,
    ) -> None:
        """把一张视图标为「未取到」，并登记失败原因。"""

        result.view_states[spec.name] = ViewState(
            view=spec.name,
            status="unavailable",
            error_code=error.code,
            detail=error.message,
        )
        result.issues.append(error.as_issue())
