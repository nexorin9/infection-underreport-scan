"""入站③：HL7 v2 ORU^R01 报文解析器。

院内前置机 / 集成平台把病原学回报按 **HL7 v2 ORU^R01** 投递过来（实时下发或
落盘成文件）。本模块只做「**报文 → 病例事实**」的解析，**不做任何判定**：
不读口径规则表、不产出 complete / missing / conflict / undetermined。

字段映射（HL7 v2 标准位次；分隔符从 MSH-1 / MSH-2 动态识别，兼容
``|`` ``^`` ``~`` ``&`` 与 ``\\``）：

============  ==========================================  ==========================
位次          含义                                        落到病例事实的字段
============  ==========================================  ==========================
MSH-9         消息类型（须为 ORU^R01）                    —（类型不符直接拒收）
MSH-10        消息控制号                                  幂等去重键
MSH-7         消息时间                                    —
PID-3         患者标识（只取第 1 分量作住院号）            inpatient_no
PV1-3         患者所在科室                                dept_name
PV1-19        住院次数（Visit Number）                     inpatient_times
OBR-3         检验号（标本号；缺则回退 OBR-2）              specimen_no
OBR-4         服务项目标识（标本类型）                     specimen_type
OBR-7         观察开始时间（送检日期）                     culture_send_date
OBR-8         观察结束时间（回报时间）                     culture_report_time
OBR-14        标本接收时间（送检日期的备选）               culture_send_date
OBX-3 / OBX-5 病原体与药敏结果                            pathogen_name / susceptibility
============  ==========================================  ==========================

**脱敏纪律**：PID-3 只取第 1 分量（住院号），其余分量（姓名 / 身份证等）
一律丢弃、不进任何产出件；PV1-7（主管医生）同样不取。

**失败路径**（稳定错误码，不静默丢弃报文）：

* 缺段（无 MSH / 无 OBR / 无 OBX）→ ``HL7_MISSING_SEGMENT``，**指明缺哪一段**
* 消息类型不是 ORU → ``HL7_BAD_MESSAGE_TYPE``
* 分隔符 / 段结束符不可解析 → ``HL7_MALFORMED``
* 段在但字段取不到（标本号 / 病原体名称）→ ``HL7_MISSING_FIELD``
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

from ..normalize import IngestIssue

# ---------------------------------------------------------------------------
# 错误码与异常
# ---------------------------------------------------------------------------


class Hl7ErrorCode:
    """HL7 报文路径的稳定错误码（界面告警文案与 docs/error-codes.md 同源）。"""

    HL7_MISSING_SEGMENT = "HL7_MISSING_SEGMENT"
    HL7_BAD_MESSAGE_TYPE = "HL7_BAD_MESSAGE_TYPE"
    HL7_MALFORMED = "HL7_MALFORMED"
    HL7_MISSING_FIELD = "HL7_MISSING_FIELD"


#: 各类失败的院方可执行建议（doctor 自检与界面告警共用）
HINTS: Mapping[str, str] = {
    Hl7ErrorCode.HL7_MISSING_SEGMENT: "让前置机补齐该报文缺失的段（OBX 段带病原体与药敏结果）后重投",
    Hl7ErrorCode.HL7_BAD_MESSAGE_TYPE: "确认前置机送的是 ORU^R01 检验结果报文；本产品不解析医嘱与计费类报文",
    Hl7ErrorCode.HL7_MALFORMED: "让前置机检查报文分隔符与段结束符（段结束符应为 CR），修正后重投",
    Hl7ErrorCode.HL7_MISSING_FIELD: "让前置机补齐该字段后重投；本产品不猜缺失字段的值",
}


class Hl7ParseError(RuntimeError):
    """一条 HL7 报文解析失败：稳定错误码 + 载体 + 缺失段 + 修复建议。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        source: str = "",
        segment: str = "",
        hint: str = "",
        retryable: bool = True,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.source = source
        self.segment = segment
        self.hint = hint or HINTS.get(code, "")
        self.retryable = retryable

    def as_issue(self) -> IngestIssue:
        """转成统一的摄入问题登记结构（供待人工处理清单落地）。"""

        parts = [self.code, self.source or "HL7 报文"]
        if self.segment:
            parts.append(f"缺失/异常段：{self.segment}")
        parts.append(self.message)
        if self.hint:
            parts.append(f"建议：{self.hint}")
        return IngestIssue(
            error_code=self.code,
            source=self.source or "HL7 报文",
            row=None,
            column=self.segment or None,
            detail="｜".join(part for part in parts if part),
            retryable=self.retryable,
        )


# ---------------------------------------------------------------------------
# 分隔符与段解析
# ---------------------------------------------------------------------------

#: 默认编码字符（MSH-2）：分量 ^ / 重复 ~ / 子分量 & / 转义 \
DEFAULT_ENCODING_CHARACTERS = "^~\\&"

_HL7_DT_RE = re.compile(
    r"^(?P<year>\d{4})(?P<month>\d{2})?(?P<day>\d{2})?"
    r"(?P<hour>\d{2})?(?P<minute>\d{2})?(?P<second>\d{2})?(?P<frac>\.\d+)?"
    r"(?P<offset>[+-]\d{4})?$"
)


@dataclass(frozen=True)
class Segment:
    """一个 HL7 段。``fields`` 按 HL7 标准位次存值（MSH-1 是分隔符本身）。"""

    name: str
    fields: Mapping[int, str]

    def get(self, index: int) -> str:
        """取第 ``index`` 个字段的文本（去首尾空白）；取不到返回空串。"""

        return (self.fields.get(index) or "").strip()


def split_segments(text: str) -> list[str]:
    """按段结束符切分报文（段结束符应为 CR；同时容忍 CRLF / LF）。"""

    cleaned = text.replace("\r\n", "\r").replace("\n", "\r")
    return [seg for seg in cleaned.split("\r") if seg.strip()]


def detect_separators(raw_segments: Sequence[str]) -> tuple[str, str]:
    """从 MSH 段识别字段分隔符与编码字符；找不到 MSH 时用 HL7 默认值。"""

    for raw in raw_segments:
        if raw.startswith("MSH"):
            sep = raw[3:4] or "|"
            encoding = DEFAULT_ENCODING_CHARACTERS
            if len(raw) > 4:
                encoding = raw[4:].split(sep)[0] or DEFAULT_ENCODING_CHARACTERS
            return sep, encoding
    return "|", DEFAULT_ENCODING_CHARACTERS


def parse_segments(text: str) -> list[Segment]:
    """把报文切成带位次的段列表。"""

    raws = split_segments(text)
    sep, _encoding = detect_separators(raws)
    segments: list[Segment] = []
    for raw in raws:
        name = raw[:3].strip().upper()
        parts = raw.split(sep)
        fields: dict[int, str] = {}
        if name == "MSH":
            # MSH-1 是分隔符本身（split 后已被吃掉），MSH-2 落在 parts[1]
            fields[1] = sep
            for index, value in enumerate(parts[1:], start=2):
                fields[index] = value
        else:
            for index, value in enumerate(parts[1:], start=1):
                fields[index] = value
        segments.append(Segment(name=name, fields=fields))
    return segments


def parse_hl7_datetime(value: str) -> dt.datetime | None:
    """解析 HL7 时间戳（``20260120103000`` / ``20260120`` / 带时区偏移）。

    解析不出来返回 ``None``（不猜、不用当前时间顶替）。
    """

    text = (value or "").strip()
    if not text:
        return None
    match = _HL7_DT_RE.match(text)
    if not match:
        return None
    groups = match.groupdict()
    try:
        year = int(groups["year"])
        month = int(groups["month"] or 1)
        day = int(groups["day"] or 1)
        hour = int(groups["hour"] or 0)
        minute = int(groups["minute"] or 0)
        second = int(groups["second"] or 0)
        micro = 0
        if groups["frac"]:
            micro = int(round(float(groups["frac"]) * 1_000_000))
        return dt.datetime(year, month, day, hour, minute, second, micro)
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# 报文 → 病例事实
# ---------------------------------------------------------------------------

#: OBX-3 第 1 分量为「病原体」时的标签集（此时取值取 OBX-5）
_ORGANISM_LABELS = {
    "病原体",
    "病原体名称",
    "细菌",
    "真菌",
    "培养结果",
    "organism",
    "organismname",
}

#: OBX-3 第 1 分量为「药物」时的标签集（此时 OBX-5 为敏感结果）
_DRUG_LABELS = {
    "抗菌药物",
    "药物名称",
    "药物",
    "抗生素",
    "susceptibility",
    "antibiotic",
    "drug",
}

#: 药敏结果取值域（敏感 / 中介 / 耐药）
_SUSCEPTIBILITY_RESULTS = {
    "敏感",
    "耐药",
    "中介",
    "s",
    "r",
    "i",
    "susceptible",
    "resistant",
    "intermediate",
}


def _components(value: str, encoding: str = DEFAULT_ENCODING_CHARACTERS) -> list[str]:
    """按编码字符的第 1 个（分量分隔符）拆 OBX-3 之类的复合字段。"""

    comp_sep = encoding[0] if encoding else "^"
    if not value:
        return []
    return [part.strip() for part in value.split(comp_sep)]


@dataclass
class Hl7Message:
    """一条 ORU^R01 报文解析出的病例事实（不含任何判定标签）。"""

    msg_control_id: str = ""
    message_type: str = ""
    message_datetime: dt.datetime | None = None
    inpatient_no: str = ""
    inpatient_times: int | None = None
    dept_code: str = ""
    dept_name: str = ""
    specimen_no: str = ""
    specimen_type: str = ""
    culture_send_date: dt.date | None = None
    culture_report_time: dt.datetime | None = None
    pathogen_name: str = ""
    susceptibility: list[dict[str, str]] = field(default_factory=list)
    source: str = ""
    #: 解析过程中取不到但报文里应当有的字段（标本号 / 病原体名称等）
    missing_fields: list[str] = field(default_factory=list)

    def to_facts(self) -> dict[str, Any]:
        """转成 :func:`infection_scan.normalize.case_record_from_facts` 的输入。"""

        return {
            "inpatient_no": self.inpatient_no,
            "inpatient_times": self.inpatient_times,
            "dept_code": self.dept_code,
            "dept_name": self.dept_name,
            "specimen_no": self.specimen_no,
            "specimen_type": self.specimen_type,
            "pathogen_name": self.pathogen_name,
            "susceptibility": list(self.susceptibility),
            "culture_send_date": self.culture_send_date.isoformat() if self.culture_send_date else None,
            "culture_report_time": (
                self.culture_report_time.isoformat() if self.culture_report_time else None
            ),
        }


def _pick_organism(obx_segments: Sequence[Segment], encoding: str) -> tuple[str, list[dict[str, str]]]:
    """从 OBX 段里分辨病原体与药敏结果。

    规则（院内常见前置机口径，先看结果值、再看标签）：

    1. OBX-5 取值落在「敏感 / 耐药 / 中介」域内 → 该 OBX 是**药敏**；
    2. OBX-3 第 1 分量是「病原体」标签 → 该 OBX 是**病原体**，取值取 OBX-5；
    3. 其余 OBX 的 OBX-3 取值本身作为病原体名（首个命中者）。
    """

    pathogen = ""
    susceptibility: list[dict[str, str]] = []
    for seg in obx_segments:
        name = seg.get(3)
        value = seg.get(5)
        comps = _components(name, encoding)
        label = comps[0].lower() if comps else ""
        raw_value = value.strip()
        normalized_value = raw_value.lower()

        if normalized_value in _SUSCEPTIBILITY_RESULTS and raw_value:
            drug = comps[1] if len(comps) > 1 and comps[1] else name
            susceptibility.append({"drug": drug, "result": raw_value})
            continue
        if label in _ORGANISM_LABELS:
            if not pathogen and raw_value:
                pathogen = raw_value
            continue
        if label in _DRUG_LABELS:
            if raw_value:
                drug = comps[1] if len(comps) > 1 and comps[1] else name
                susceptibility.append({"drug": drug, "result": raw_value})
            continue
        if not pathogen and name and raw_value:
            pathogen = name
    return pathogen, susceptibility


def parse_oru_r01(text: str, *, source: str = "") -> Hl7Message:
    """解析一条 ORU^R01 报文。

    失败时抛 :class:`Hl7ParseError`（带稳定错误码）；**不静默丢弃报文**，
    缺哪一段就明说缺哪一段。
    """

    if not text or not text.strip():
        raise Hl7ParseError(
            Hl7ErrorCode.HL7_MALFORMED,
            "报文内容为空",
            source=source,
        )

    segments = parse_segments(text)
    if not segments:
        raise Hl7ParseError(
            Hl7ErrorCode.HL7_MALFORMED,
            "报文里没有可解析的段",
            source=source,
        )

    by_name: dict[str, list[Segment]] = {}
    for seg in segments:
        by_name.setdefault(seg.name, []).append(seg)

    if "MSH" not in by_name:
        raise Hl7ParseError(
            Hl7ErrorCode.HL7_MISSING_SEGMENT,
            "报文缺少 MSH 段（报文头，承载消息类型与消息控制号）",
            source=source,
            segment="MSH",
        )

    msh = by_name["MSH"][0]
    message_type = msh.get(9)
    if not message_type.upper().startswith("ORU"):
        raise Hl7ParseError(
            Hl7ErrorCode.HL7_BAD_MESSAGE_TYPE,
            f"报文类型为 {message_type!r}，本产品只解析 ORU^R01 检验结果报文",
            source=source,
            segment="MSH",
        )

    if "OBR" not in by_name:
        raise Hl7ParseError(
            Hl7ErrorCode.HL7_MISSING_SEGMENT,
            "报文缺少 OBR 段（标本与送检信息所在段）",
            source=source,
            segment="OBR",
        )
    if "OBX" not in by_name:
        raise Hl7ParseError(
            Hl7ErrorCode.HL7_MISSING_SEGMENT,
            "报文缺少 OBX 段（病原体与药敏结果所在段）",
            source=source,
            segment="OBX",
        )

    _sep, encoding = detect_separators(split_segments(text))
    obr = by_name["OBR"][0]
    pid = by_name.get("PID", [None])[0]
    pv1 = by_name.get("PV1", [None])[0]

    # 住院号：只取 PID-3 第 1 分量；其余分量（姓名 / 身份证）一律丢弃
    inpatient_no = ""
    if pid is not None:
        comps = _components(pid.get(3), encoding)
        if comps:
            inpatient_no = comps[0]

    inpatient_times: int | None = None
    if pv1 is not None:
        raw_times = pv1.get(19)
        if raw_times:
            try:
                inpatient_times = int(raw_times)
            except ValueError:
                inpatient_times = None

    dept_name = ""
    dept_code = ""
    if pv1 is not None:
        # PV1-3 常是「科室名^科室编码」复合字段
        comps = _components(pv1.get(3), encoding)
        if comps:
            dept_name = comps[0]
            if len(comps) > 1:
                dept_code = comps[1]

    specimen_no = obr.get(3) or obr.get(2)
    specimen_type = obr.get(4)
    if specimen_type:
        comps = _components(specimen_type, encoding)
        # OBR-4 常是「服务^明细^系统」复合字段：系统标识（L / N / LN）要剔掉
        meaningful = [c for c in comps if c and c.upper() not in {"L", "N", "LN"}]
        specimen_type = meaningful[0] if meaningful else specimen_type

    send_dt = parse_hl7_datetime(obr.get(7))
    if send_dt is None:
        send_dt = parse_hl7_datetime(obr.get(14))
    report_dt = parse_hl7_datetime(obr.get(8))
    if report_dt is None:
        report_dt = parse_hl7_datetime(obr.get(14))

    pathogen, susceptibility = _pick_organism(by_name["OBX"], encoding)

    message = Hl7Message(
        msg_control_id=msh.get(10),
        message_type=message_type,
        message_datetime=parse_hl7_datetime(msh.get(7)),
        inpatient_no=inpatient_no,
        inpatient_times=inpatient_times,
        dept_code=dept_code,
        dept_name=dept_name,
        specimen_no=specimen_no,
        specimen_type=specimen_type,
        culture_send_date=send_dt.date() if send_dt else None,
        culture_report_time=report_dt,
        pathogen_name=pathogen,
        susceptibility=susceptibility,
        source=source,
    )

    if not message.msg_control_id:
        message.missing_fields.append("MSH-10 消息控制号")
    if not message.specimen_no:
        message.missing_fields.append("OBR-3 标本号")
    if not message.pathogen_name:
        message.missing_fields.append("OBX 病原体名称")

    return message


def parse_hl7_batch(
    texts: Iterable[tuple[str, str]],
) -> tuple[list[Hl7Message], list[IngestIssue]]:
    """批量解析报文：返回 (解析成功的报文, 解析失败的摄入问题)。

    单条报文解析失败**不阻断其余报文**（与判定链「单步失败降级」的纪律一致）。
    """

    messages: list[Hl7Message] = []
    issues: list[IngestIssue] = []
    for source, text in texts:
        try:
            messages.append(parse_oru_r01(text, source=source))
        except Hl7ParseError as exc:
            issues.append(exc.as_issue())
    return messages, issues
