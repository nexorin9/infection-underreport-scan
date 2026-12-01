"""三路原始记录 → 统一 ``CaseRecord`` 的归一化与实体绑定层。

这一层是主路径的**第二段**（第一段三路取数，第三段判定链）。三路入站拿到的
原始行形态各不相同（只读 SQL 视图的行 / 检验科投递文件的行 / 集成平台 JSON 项
与 HL7 报文），但**病例事实**的形状必须完全一样 —— 否则后面的口径判定、幂等
比对、周报复算都得各写一套，三路永远对不上。

本模块负责三件事：

1. **归一化**：任一路的原始行 → 统一 ``CaseRecord``（字段见 spec.md 最小数据
   格式表）。字段缺失显式置 ``None``，并在 ``source_views`` 里记「该来源未取到」
   —— 「没取到」与「取到了但为空」是两回事：前者**不可判**，后者才是要素缺失。
2. **实体绑定**：病例主键 ``case_key = HMAC(住院号) + '#' + 住院次数``。同住院号
   不同住院次数判为**两例**，绝不合并；住院次数取不到时按「当前在院」匹配，匹配不到
   就挂起（``pending_binding``）交人工，不猜、也不并到别的住院次数上。
3. **脱敏纪律**：姓名 / 床号 / 身份证不进入 ``CaseRecord`` 与其派生结构；床号
   只在写回上报 body 时按院内脱敏口径取值（见 :func:`bed_no_for_report`）。

**关于「同一标本多行药敏」的展开口径**：本层把每一行展开成**一条药敏条目**
（drug / result 成对保留），记录按 ``(标本号, 病原体名称)`` 归组 —— 一个标本的
N 行药敏落在**同一条**记录里（``susceptibility`` 有 N 项），展开前后 ``case_key``
不变；一个标本若查出多个病原体，则每个病原体各成一条记录（仍是同一个
``case_key``）。

之所以不把 N 行拆成 N 条记录：WS/T 312—2023 附录 A.2.2 把「药物敏感试验结果」
列在「病原体名称」之下（同一次培养报告的多个药物），金标准 93 例里也有
``susceptibility`` 长达 4 项的病例；拆成 N 条会为同一份标本生成 N 条重复候选，
反而把「一条标本一次报告」这个口径搅乱。病原体之间**不做模糊合并**：
「流感病毒」与「流感病毒 A」是两个取值就是两条记录，不归并。
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

from ..normalize import (
    CaseRecord,
    IngestIssue,
    derive_case_key,
    parse_date_value,
    parse_datetime_value,
)

# ---------------------------------------------------------------------------
# 规范来源标签（三路载体不同，逻辑来源相同）
# ---------------------------------------------------------------------------

CULTURE_VIEW = "LIS_培养视图"
DIAGNOSIS_VIEW = "HIS_诊断视图"
OPERATION_VIEW = "HIS_手术视图"
ANTIBIOTIC_VIEW = "HIS_抗菌药物医嘱视图"
TEMPERATURE_VIEW = "护理_体温视图"
BASE_CASE_VIEW = "HIS_病例基础视图"

#: 要素 → 主来源视图（判定链的要素顺序）
ELEMENT_SOURCE_VIEW: Mapping[str, str] = {
    "诊断": DIAGNOSIS_VIEW,
    "培养": CULTURE_VIEW,
    "手术": OPERATION_VIEW,
    "抗菌药物": ANTIBIOTIC_VIEW,
    "体温": TEMPERATURE_VIEW,
}

#: 上下文四要素视图（培养是主来源，单独处理）
CONTEXT_SOURCE_VIEWS: tuple[str, ...] = (
    DIAGNOSIS_VIEW,
    OPERATION_VIEW,
    ANTIBIOTIC_VIEW,
    TEMPERATURE_VIEW,
)

#: 「该来源未取到」的标记后缀（写在 ``source_views`` 里，界面与台账都读它）
SOURCE_MISSING_SUFFIX = "（未取到）"


def source_label(view: str, obtained: bool) -> str:
    """来源标签：取到的写原名，没取到的带「（未取到）」标记。"""

    return view if obtained else f"{view}{SOURCE_MISSING_SUFFIX}"


# ---------------------------------------------------------------------------
# 绑定状态
# ---------------------------------------------------------------------------


class BindingStatus:
    """病例绑定状态。"""

    #: 主键可派生（住院号 + 住院次数都拿到）
    BOUND = "bound"
    #: 绑定不上：住院号缺失，或住院次数缺失且「当前在院」也匹配不到
    PENDING_BINDING = "pending_binding"


class NormalizeErrorCode:
    """归一化与实体绑定的稳定错误码（路由无关，各 adapter 可映射成自己的码）。"""

    MISSING_INPATIENT_NO = "NORMALIZE_MISSING_INPATIENT_NO"
    MISSING_INPATIENT_TIMES = "NORMALIZE_MISSING_INPATIENT_TIMES"
    AMBIGUOUS_INPATIENT_TIMES = "NORMALIZE_AMBIGUOUS_INPATIENT_TIMES"
    DUPLICATE_ROW = "NORMALIZE_DUPLICATE_ROW"


# ---------------------------------------------------------------------------
# 脱敏纪律
# ---------------------------------------------------------------------------

#: 禁入 ``CaseRecord`` 与其派生结构的字段名（中文按「含即命中」判定）
PII_KEY_TOKENS: tuple[str, ...] = ("姓名", "床号", "身份证", "证件号", "门诊号")

#: 禁入的英文字段名（精确匹配）
PII_FIELD_NAMES: frozenset[str] = frozenset(
    {
        "patient_name",
        "bed_no",
        "bed_number",
        "id_card",
        "id_card_no",
        "id_number",
        "outpatient_no",
    }
)


class PiiLeakError(RuntimeError):
    """产出结构里出现了姓名 / 床号 / 身份证等可识别字段。"""


def find_pii(payload: Any, path: str = "$") -> list[str]:
    """扫出 ``payload`` 里所有可识别字段的路径（键名命中即算）。"""

    hits: list[str] = []
    if isinstance(payload, Mapping):
        for key, value in payload.items():
            key_text = str(key)
            if any(token in key_text for token in PII_KEY_TOKENS) or key_text in PII_FIELD_NAMES:
                hits.append(f"{path}.{key_text}")
            else:
                hits.extend(find_pii(value, f"{path}.{key_text}"))
    elif isinstance(payload, (list, tuple)):
        for index, item in enumerate(payload):
            hits.extend(find_pii(item, f"{path}[{index}]"))
    return hits


def assert_no_pii(payload: Any, path: str = "$") -> None:
    """产出件守卫：命中可识别字段直接抛错（不静默写出）。"""

    hits = find_pii(payload, path)
    if hits:
        raise PiiLeakError("产出结构出现可识别字段：" + "、".join(hits))


def scrub_pii(payload: Any) -> tuple[Any, list[str]]:
    """剥掉可识别字段，返回 ``(净化后的结构, 被剥掉的字段名)``。

    只剥**键**（字段名命中 PII 口径即整条丢弃），不改动业务值 —— 静默改值比
    静默丢字段更危险。
    """

    removed: list[str] = []

    def _walk(node: Any) -> Any:
        if isinstance(node, Mapping):
            cleaned: dict[str, Any] = {}
            for key, value in node.items():
                key_text = str(key)
                if (
                    any(token in key_text for token in PII_KEY_TOKENS)
                    or key_text in PII_FIELD_NAMES
                ):
                    removed.append(key_text)
                    continue
                cleaned[key_text] = _walk(value)
            return cleaned
        if isinstance(node, (list, tuple)):
            return [_walk(item) for item in node]
        return node

    return _walk(payload), removed


#: 上报 body 里的床号口径
REPORT_BED_NO_POLICIES: tuple[str, ...] = ("omit", "raw", "masked")


def bed_no_for_report(bed_no: str | None, policy: str = "omit") -> str | None:
    """床号**只在写回上报 body 时**按院内脱敏口径取值。

    * ``omit``（默认）—— 不随上报带出床号
    * ``raw`` —— 原样带出（仅当院内口径明确要求上报体含床号）
    * ``masked`` —— 掩码（保留床位段，如 ``12床`` → ``**床``）

    本函数是床号进入外发报文的**唯一**通道；其余产出件（判定行、步骤账、
    待人工处理清单、界面）一律不含床号。
    """

    text = (bed_no or "").strip()
    if not text:
        return None
    if policy == "omit":
        return None
    if policy == "raw":
        return text
    if policy == "masked":
        suffix = "床" if text.endswith("床") else ""
        return f"**{suffix}" if suffix else "**"
    raise ValueError(f"未知的床号脱敏口径：{policy!r}（可用：{'、'.join(REPORT_BED_NO_POLICIES)}）")


#: 上报 body 里**允许**出现的可识别字段键名（住院号与床号）。
#:
#: WS/T 312—2023 附录 A.2.1 的上报最小数据量含「住院号」与「床号」，
#: 且床号只能经 :func:`bed_no_for_report` 这一条通道进报文 —— 白名单放行的是
#: **键名**，值仍按院内脱敏口径取。其余可识别字段（姓名 / 身份证）一律拒收。
REPORT_BODY_ALLOWED_KEYS: frozenset[str] = frozenset(
    {
        "inpatient_no",
        "inpatient_number",
        "住院号",
        "bed_no",
        "bed_number",
        "床号",
    }
)


def assert_report_body_allowed(body: Mapping[str, Any]) -> None:
    """上报 body 白名单校验：允许住院号与床号，不允许姓名 / 身份证。"""

    forbidden = {"姓名", "患者姓名", "病人姓名", "身份证", "身份证号", "证件号码"}
    for key in body:
        key_text = str(key)
        if key_text in REPORT_BODY_ALLOWED_KEYS:
            continue
        if key_text in forbidden or key_text in PII_FIELD_NAMES:
            raise PiiLeakError(f"上报 body 不得带可识别字段：{key}")


# ---------------------------------------------------------------------------
# 住院次数绑定索引
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BindingIndex:
    """住院号 → 住院次数 的绑定索引。

    只收「当前在院」的记录（出院日期为空）：LIS 回报只给住院号时，用它按
    当前在院匹配住院次数。匹配不到就挂起，不猜、不并到别的住院次数上。
    """

    #: 住院号 → 当前在院的住院次数
    current: Mapping[str, int] = field(default_factory=dict)
    #: 住院号 → 该住院号出现过的全部住院次数（用于歧义检查）
    admissions: Mapping[str, tuple[int, ...]] = field(default_factory=dict)

    @classmethod
    def from_base_case_rows(
        cls,
        rows: Iterable[Mapping[str, Any]],
        *,
        inpatient_no_key: str = "住院号",
        inpatient_times_key: str = "住院次数",
        discharge_key: str = "出院日期",
    ) -> "BindingIndex":
        """从「病例基础视图」行建索引。

        出院日期为空 = 当前在院。住院次数非法（非整数或 < 1）的行直接跳过，
        不进索引 —— 索引里放不干净的值比没有索引更糟。
        """

        current: dict[str, int] = {}
        admissions: dict[str, list[int]] = {}
        for row in rows:
            inpatient_no = str(row.get(inpatient_no_key) or "").strip()
            times_raw = row.get(inpatient_times_key)
            if not inpatient_no or isinstance(times_raw, bool):
                continue
            if not isinstance(times_raw, int):
                try:
                    times_raw = int(str(times_raw).strip())
                except (TypeError, ValueError):
                    continue
            if times_raw < 1:
                continue
            admissions.setdefault(inpatient_no, [])
            if times_raw not in admissions[inpatient_no]:
                admissions[inpatient_no].append(times_raw)
            discharged = str(row.get(discharge_key) or "").strip()
            if not discharged:
                existing = current.get(inpatient_no)
                if existing is not None and existing != times_raw:
                    # 同一住院号有多个在院住院次数 → 不可判，标记为歧义
                    current[inpatient_no] = 0
                else:
                    current[inpatient_no] = times_raw
        return cls(
            current=current,
            admissions={key: tuple(sorted(value)) for key, value in admissions.items()},
        )

    def resolve(self, inpatient_no: str) -> int | None:
        """按「当前在院」匹配住院次数；匹配不到（含歧义）返回 ``None``。"""

        key = str(inpatient_no or "").strip()
        if not key:
            return None
        times = self.current.get(key)
        if times is None or times < 1:
            return None
        return times

    def is_ambiguous(self, inpatient_no: str) -> bool:
        """该住院号是否有多个在院住院次数（歧义，不可判）。"""

        key = str(inpatient_no or "").strip()
        return key in self.current and self.current[key] == 0

    def admission_times(self, inpatient_no: str) -> tuple[int, ...]:
        """该住院号出现过的全部住院次数。"""

        return self.admissions.get(str(inpatient_no or "").strip(), ())


# ---------------------------------------------------------------------------
# 路由中立的原始行
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RawCultureRow:
    """培养路原始行（三路共用的最小行结构）。

    三路各自把自己的行映射成这个结构，之后的归一化只有一条代码路径 ——
    这是「三路产出同一个 ``CaseRecord``」能成立的前提。
    """

    specimen_no: str
    pathogen_name: str
    specimen_type: str = ""
    drug_name: str = ""
    susceptibility_result: str = ""
    culture_send_date: dt.date | None = None
    culture_report_time: dt.datetime | None = None
    inpatient_no: str = ""
    inpatient_times: int | None = None
    dept_code: str = ""
    dept_name: str = ""
    #: 载体坐标（文件名 + 行号 / 视图名 / 接口路径），用于问题定位
    source: str = ""
    row_number: int | None = None
    #: 行级业务键的额外成分（接口路用消息控制号做幂等）
    extra_key: str = ""

    @property
    def dedupe_key(self) -> tuple[str, str, str, str]:
        """行级去重键：标本号 + 病原体 + 送检日期 + 药物名。

        同一标本的**不同药物**是药敏明细，不是重复行；四项全同才是重复。
        """

        return (
            self.specimen_no,
            self.pathogen_name,
            self.culture_send_date.isoformat() if self.culture_send_date else "",
            self.drug_name,
        )

    @property
    def group_key(self) -> tuple[str, str]:
        """记录归组键：标本号 + 病原体名称（标本主键 = 标本号）。"""

        return (self.specimen_no, self.pathogen_name)


@dataclass
class RawCaseContext:
    """一个病例的上下文事实（诊断 / 手术 / 抗菌药物 / 体温四组）。"""

    diagnosis: list[dict[str, Any]] | None = None
    operation: list[dict[str, Any]] | None = None
    antibiotic_order: list[dict[str, Any]] | None = None
    temperature: list[dict[str, Any]] | None = None
    risk_factors: list[str] | None = None
    infection_relation: str | None = None
    #: 实际读到的来源（视图名）
    source_views: tuple[str, ...] = ()
    #: 未取到的来源（视图名）
    missing_sources: tuple[str, ...] = ()


@dataclass
class NormalizeResult:
    """一次归一化的结果：可用记录 + 问题清单 + 绑定统计。"""

    records: list[CaseRecord] = field(default_factory=list)
    issues: list[IngestIssue] = field(default_factory=list)
    #: 绑定不上的记录（case_key 为空），交人工处理
    pending_binding: list[CaseRecord] = field(default_factory=list)
    #: 被剥掉的可识别字段名（只记字段名，不记值）
    redacted_fields: list[str] = field(default_factory=list)
    duplicate_rows: int = 0

    @property
    def bound_records(self) -> list[CaseRecord]:
        return [r for r in self.records if r.binding_status == BindingStatus.BOUND]


# ---------------------------------------------------------------------------
# 归一化
# ---------------------------------------------------------------------------


def canonical_inpatient_no(value: Any) -> str:
    """HMAC 输入的规范化：去首尾空格、去内部空白、忽略大小写差异。

    同一个住院号在不同系统里写成 ``" ZY0001 "`` / ``"zy0001"`` 必须是同
    一个病例；反过来说，规范化只动空白与大小写，**不动**其他字符。
    """

    return "".join(str(value or "").split()).casefold()


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _opt_date(value: Any) -> dt.date | None:
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    parsed, _error = parse_date_value(value)
    return parsed


def _opt_datetime(value: Any) -> dt.datetime | None:
    if isinstance(value, dt.datetime):
        return value
    if isinstance(value, dt.date):
        return dt.datetime.combine(value, dt.time.min)
    parsed, _error = parse_datetime_value(value)
    return parsed


def _as_int_or_none(value: Any) -> int | None:
    """住院次数只认整数；字符串不硬转（避免替别人改口径）。"""

    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


#: 需要跨载体规范化的上下文字段（数值）
_CANONICAL_NUMERIC_FIELDS: Mapping[str, str] = {"temperature": "value"}

#: 需要跨载体规范化的上下文字段（时刻）
_CANONICAL_TIME_FIELDS: Mapping[str, tuple[str, ...]] = {
    "diagnosis": ("time",),
    "operation": ("time",),
    "antibiotic_order": ("start", "stop"),
    "temperature": ("time",),
}


def _canonical_time_text(value: Any) -> str | None:
    """时刻字段统一成 ISO 文本。

    * 日期 / 时间对象 → ISO 文本；**整点零分零秒按日期写**（``2026-01-31``），
      带时分秒的按 ISO 写（``2026-02-01T15:00:00``）。
    * 文本 → 能解析就按上面规则重写；解析不出**原样保留**（不猜、不置空）。

    为什么统一：Excel 单元格里存的是日期**对象**，CSV 与视图导出里存的是**文本**，
    两边不统一成同一个字符串，逐字段对拍就会条条不等 —— 那时候人只会怀疑
    「对拍写错了」，不会想到是载体差异。
    """

    if value is None:
        return None
    if isinstance(value, dt.datetime):
        if (value.hour, value.minute, value.second, value.microsecond) == (0, 0, 0, 0):
            return value.date().isoformat()
        return value.isoformat()
    if isinstance(value, dt.date):
        return value.isoformat()
    text = str(value).strip()
    if not text:
        return None
    moment, _error = parse_datetime_value(text)
    if moment is None:
        return text
    if (moment.hour, moment.minute, moment.second, moment.microsecond) == (0, 0, 0, 0):
        return moment.date().isoformat()
    return moment.isoformat()


def _canonical_entry(field_name: str, entry: dict[str, Any]) -> dict[str, Any]:
    """把上下文条目规范化到**跨载体同一形态**。

    体温值三路给法不同：数据库 REAL 给 ``38.2``（float），CSV 给 ``"38.2"``
    （文本），JSON 给 ``38.2``。不统一成同一个数，三路逐字段对拍就会条条不
    等 —— 那时候人只会怀疑「对拍写错了」，不会想到是载体差异。

    非数值文本**原样保留**（不静默置空、不猜值）：真值异常由判定层按口径
    规则表处理，不是摄入层该替它决定的事。
    """

    numeric_key = _CANONICAL_NUMERIC_FIELDS.get(field_name)
    if numeric_key is not None:
        value = entry.get(numeric_key)
        if isinstance(value, str):
            text = value.strip()
            if text:
                try:
                    entry[numeric_key] = float(text)
                except ValueError:
                    pass

    if field_name == "diagnosis":
        _canonical_diagnosis_category(entry)

    for time_key in _CANONICAL_TIME_FIELDS.get(field_name, ()):
        if time_key in entry:
            entry[time_key] = _canonical_time_text(entry.get(time_key))
    return entry


#: 诊断类别（附录 A.2.1 疾病诊断 / 附录 A.2.2 感染诊断）在各载体里的键名
_DIAGNOSIS_CATEGORY_KEYS: tuple[str, ...] = ("诊断类别", "diagnosis_category", "category")

#: 诊断类别归一后的键名（三路统一用这一个）
DIAGNOSIS_CATEGORY_KEY = "category"


def _canonical_diagnosis_category(entry: dict[str, Any]) -> None:
    """把诊断条目的「诊断类别」归一成跨载体同一个键（``category``）。

    * 只读视图路 → ``诊断类别`` 列；
    * 文件投递路 → ``诊断类别`` 列；
    * 集成平台路 → 报文里原样带来的中文键。

    三路键名不统一的话，「感染诊断」这条判定算子只在某一路上生效——
    同一批病例换个取数形态结论就变了，这种事不能发生。

    **没有类别时不做任何事**：条目里既不留 ``category`` 也不留中文键，
    「全部算疾病诊断」这一口径由判定层（``checkers/diagnosis.py``）负责，
    摄入层不替判定层编类别。
    """

    category = ""
    for key in _DIAGNOSIS_CATEGORY_KEYS:
        value = entry.pop(key, None)
        if value is None:
            continue
        text = _text(value)
        if text:
            category = text
            break
    if category:
        entry[DIAGNOSIS_CATEGORY_KEY] = category


def normalize_records(
    rows: Sequence[RawCultureRow],
    *,
    case_key_secret: str,
    contexts: Mapping[tuple[str, int], RawCaseContext] | None = None,
    binding_index: BindingIndex | None = None,
    culture_source: str = CULTURE_VIEW,
    unavailable_sources: Sequence[str] = (),
    keep_unbound: bool = True,
    issue_codes: Mapping[str, str] | None = None,
) -> NormalizeResult:
    """把任一路的培养原始行归一成统一 ``CaseRecord``。

    :param rows: 培养路原始行（三路映射到同一结构）
    :param case_key_secret: HMAC 密钥（从 ``$CASE_KEY_SECRET`` 读）
    :param contexts: ``(住院号, 住院次数)`` → 上下文事实（只读视图路才有）
    :param binding_index: 「当前在院」绑定索引（住院次数缺失时用它兜底）
    :param culture_source: 培养事实的来源标签（文件路写投递文件名）
    :param unavailable_sources: 明确未取到的来源（视图不可用时传入）
    :param keep_unbound: 绑定不上的记录是否保留（接口路不保留，直接不入库）
    :param issue_codes: 把路由无关错误码映射成各路自己的稳定码
    """

    result = NormalizeResult()
    codes = dict(issue_codes or {})

    def _code(name: str) -> str:
        return codes.get(name, name)

    # --- 第一步：行级去重 + 归组 -------------------------------------------
    groups: dict[tuple[str, str], list[RawCultureRow]] = {}
    order: list[tuple[str, str]] = []
    seen: set[tuple[str, str, str, str]] = set()

    for row in rows:
        dedupe_key = row.dedupe_key
        if dedupe_key in seen:
            result.duplicate_rows += 1
            result.issues.append(
                IngestIssue(
                    _code(NormalizeErrorCode.DUPLICATE_ROW),
                    row.source,
                    row.row_number,
                    None,
                    (
                        "重复行（标本号+病原体+送检日期+药物）："
                        f"{row.specimen_no} / {row.pathogen_name} / "
                        f"{row.culture_send_date.isoformat() if row.culture_send_date else ''} / "
                        f"{row.drug_name}"
                    ),
                )
            )
            continue
        seen.add(dedupe_key)
        key = row.group_key
        if key not in groups:
            order.append(key)
            groups[key] = []
        groups[key].append(row)

    # --- 第二步：逐组装配 ---------------------------------------------------
    for group_key in order:
        group = groups[group_key]
        head = group[0]

        inpatient_no = _text(head.inpatient_no)
        inpatient_times = _as_int_or_none(head.inpatient_times)
        binding_note = ""
        binding_status = BindingStatus.BOUND

        if not inpatient_no:
            binding_status = BindingStatus.PENDING_BINDING
            binding_note = "住院号取不到，病例绑定不上；不猜、不并到别的病例上"
            result.issues.append(
                IngestIssue(
                    _code(NormalizeErrorCode.MISSING_INPATIENT_NO),
                    head.source,
                    head.row_number,
                    "住院号",
                    f"{binding_note}（标本号 {head.specimen_no or '（缺）'}），只能挂起待人工处理",
                    retryable=True,
                )
            )
        elif inpatient_times is None:
            # LIS 只给住院号 → 按「当前在院」匹配住院次数
            if binding_index is not None and binding_index.is_ambiguous(inpatient_no):
                binding_status = BindingStatus.PENDING_BINDING
                binding_note = "该住院号存在多个在院住院次数，无法唯一匹配；不猜"
                result.issues.append(
                    IngestIssue(
                        _code(NormalizeErrorCode.AMBIGUOUS_INPATIENT_TIMES),
                        head.source,
                        head.row_number,
                        "住院次数",
                        (
                            f"{binding_note}（住院号 {inpatient_no}，"
                            f"在院住院次数 {binding_index.admission_times(inpatient_no)}），"
                            "只能挂起待人工处理"
                        ),
                        retryable=True,
                    )
                )
            else:
                resolved = binding_index.resolve(inpatient_no) if binding_index else None
                if resolved is not None:
                    inpatient_times = resolved
                    binding_note = f"住院次数缺失，按当前在院匹配为第 {resolved} 次住院"
                else:
                    binding_status = BindingStatus.PENDING_BINDING
                    binding_note = "住院次数缺失，且按当前在院匹配不到；不猜、不并到别的住院次数上"
                    result.issues.append(
                        IngestIssue(
                            _code(NormalizeErrorCode.MISSING_INPATIENT_TIMES),
                            head.source,
                            head.row_number,
                            "住院次数",
                            (
                                f"{binding_note}（住院号 {inpatient_no}，标本号 "
                                f"{head.specimen_no or '（缺）'}），不猜、不并到别的住院次上，"
                                "只能挂起待人工处理"
                            ),
                            retryable=True,
                        )
                    )

        case_key = ""
        if inpatient_no and inpatient_times is not None and inpatient_times >= 1:
            case_key = derive_case_key(inpatient_no, inpatient_times, case_key_secret)

        # --- 上下文装配 -----------------------------------------------------
        context: RawCaseContext | None = None
        if case_key:
            context = (contexts or {}).get((inpatient_no, inpatient_times))

        read_context_views: list[str] = []
        missing_context_views: list[str] = []
        if context is not None:
            read_context_views = list(context.source_views)
            missing_context_views = list(context.missing_sources)
        else:
            missing_context_views = list(CONTEXT_SOURCE_VIEWS)
        for view in unavailable_sources:
            if view not in missing_context_views:
                missing_context_views.append(view)

        def _nested(field_name: str) -> list[dict[str, Any]] | None:
            if context is None:
                return None
            value = getattr(context, field_name)
            if value is None:
                return None
            return [_canonical_entry(field_name, dict(item)) for item in value]

        def _strip(values: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
            if values is None:
                return None
            cleaned, removed = scrub_pii(values)
            for name in removed:
                if name not in result.redacted_fields:
                    result.redacted_fields.append(name)
            return cleaned

        susceptibility: list[dict[str, str]] = []
        for row in group:
            drug = _text(row.drug_name)
            result_text = _text(row.susceptibility_result)
            if not drug and not result_text:
                # 整行没有药敏内容（培养回报只报了病原体）→ 不塞空条目，
                # 让「药敏整段为空」这件事在数据上就看得出来。
                continue
            susceptibility.append({"drug": drug, "result": result_text})

        source_views: list[str] = [culture_source]
        source_views.extend(source_label(view, True) for view in read_context_views)
        source_views.extend(source_label(view, False) for view in missing_context_views)

        record = CaseRecord(
            case_key=case_key,
            inpatient_times=inpatient_times if inpatient_times and inpatient_times >= 1 else 0,
            dept_code=_text(head.dept_code),
            dept_name=_text(head.dept_name),
            specimen_no=_text(head.specimen_no),
            specimen_type=_text(head.specimen_type),
            pathogen_name=_text(head.pathogen_name),
            susceptibility=susceptibility,
            culture_send_date=head.culture_send_date,
            culture_report_time=head.culture_report_time,
            diagnosis=_strip(_nested("diagnosis")),
            operation=_strip(_nested("operation")),
            antibiotic_order=_strip(_nested("antibiotic_order")),
            temperature=_strip(_nested("temperature")),
            risk_factors=context.risk_factors if context is not None else None,
            infection_relation=context.infection_relation if context is not None else None,
            inpatient_times_raw="" if inpatient_times else _text(head.inpatient_times or ""),
            source_views=tuple(source_views),
            binding_status=binding_status,
            binding_note=binding_note,
        )

        if binding_status != BindingStatus.BOUND:
            result.pending_binding.append(record)
            if not keep_unbound:
                continue

        result.records.append(record)

    return result


def records_from_facts(
    facts_rows: Sequence[Mapping[str, Any]],
    *,
    case_key_secret: str,
    contexts: Mapping[tuple[str, int], RawCaseContext] | None = None,
    binding_index: BindingIndex | None = None,
    culture_source: str = CULTURE_VIEW,
    unavailable_sources: Sequence[str] = (),
    keep_unbound: bool = True,
    issue_codes: Mapping[str, str] | None = None,
) -> NormalizeResult:
    """从「病例事实」字典直接归一（HL7 报文与接口 JSON 项走这条）。

    输入字典的键名与 ``tests/gold/schema.json`` 的 ``input_rules`` 一致：
    ``inpatient_no / inpatient_times / dept_code / dept_name / specimen_no /
    specimen_type / pathogen_name / susceptibility / culture_send_date /
    culture_report_time``。
    """

    rows: list[RawCultureRow] = []
    for facts in facts_rows:
        susceptibility = facts.get("susceptibility")
        entries = list(susceptibility) if isinstance(susceptibility, list) else []
        if not entries:
            rows.append(
                RawCultureRow(
                    specimen_no=_text(facts.get("specimen_no")),
                    pathogen_name=_text(facts.get("pathogen_name")),
                    specimen_type=_text(facts.get("specimen_type")),
                    drug_name="",
                    susceptibility_result="",
                    culture_send_date=_opt_date(facts.get("culture_send_date")),
                    culture_report_time=_opt_datetime(facts.get("culture_report_time")),
                    inpatient_no=_text(facts.get("inpatient_no")),
                    inpatient_times=_as_int_or_none(facts.get("inpatient_times")),
                    dept_code=_text(facts.get("dept_code")),
                    dept_name=_text(facts.get("dept_name")),
                    source=culture_source,
                )
            )
            continue
        for entry in entries:
            rows.append(
                RawCultureRow(
                    specimen_no=_text(facts.get("specimen_no")),
                    pathogen_name=_text(facts.get("pathogen_name")),
                    specimen_type=_text(facts.get("specimen_type")),
                    drug_name=_text(entry.get("drug")) if isinstance(entry, Mapping) else "",
                    susceptibility_result=(
                        _text(entry.get("result")) if isinstance(entry, Mapping) else ""
                    ),
                    culture_send_date=_opt_date(facts.get("culture_send_date")),
                    culture_report_time=_opt_datetime(facts.get("culture_report_time")),
                    inpatient_no=_text(facts.get("inpatient_no")),
                    inpatient_times=_as_int_or_none(facts.get("inpatient_times")),
                    dept_code=_text(facts.get("dept_code")),
                    dept_name=_text(facts.get("dept_name")),
                    source=culture_source,
                )
            )
    return normalize_records(
        rows,
        case_key_secret=case_key_secret,
        contexts=contexts,
        binding_index=binding_index,
        culture_source=culture_source,
        unavailable_sources=unavailable_sources,
        keep_unbound=keep_unbound,
        issue_codes=issue_codes,
    )
