"""稳定错误码总表：含义 · 触发条件 · 院方可执行的处理动作。

**这一层是唯一真源**：界面告警文案、``docs/error-codes.md`` 与运行时
``hint_for()`` 都从这里取，因此不会出现「文档写一套、界面写另一套」。

三条纪律：

1. **码稳定** —— 错误码是院内的沟通用语（信息科拿它找厂商、院感科拿它贴工单），
   不随实现改名；
2. **动作可执行** —— 每条都要给院方**当场能做**的一步，不写「请联系管理员」；
3. **判不出的也是码** —— 证据不足时照样给码（``*_UNDETERMINED`` 一族），
   绝不静默当齐备。

**动作文案的来源**：本表只写「含义」与「触发条件」；「院方可执行的处理动作」
优先取各 adapter 既有的 ``HINTS``（避免两处漂移），仅本表新增的码
（doctor / config / normalize）在此自带动作文案。

**口径与判定层的码**（沙箱 / 判定链 / 步骤账 / 规则表 / 复算 / 聚集 / 台账 …）
含义由各模块自己的 ``*_ERROR_CODES`` 字典给出，本表按**分组**汇总，
共用一条触发条件与一条处理动作 —— 它们不是部署问题，是「为什么判不出」。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Mapping

__all__ = [
    "CodeGroup",
    "ErrorCodeSpec",
    "LAYER_JUDGMENT",
    "LAYER_OPS",
    "action_for",
    "code_groups",
    "hint_for",
    "meaning_for",
    "registry",
    "spec_for",
    "trigger_for",
]


#: 分层：运维与取数（部署 / 连通性 / 数据质量）
LAYER_OPS = "运维与取数"

#: 分层：口径与判定（为什么判不出，不是部署问题）
LAYER_JUDGMENT = "口径与判定"


@dataclass(frozen=True)
class ErrorCodeSpec:
    """一个稳定错误码的完整说明。"""

    code: str
    meaning: str
    trigger: str
    action: str
    layer: str
    owner: str

    def as_row(self) -> dict[str, str]:
        return {
            "错误码": self.code,
            "含义": self.meaning,
            "触发条件": self.trigger,
            "院方可执行的处理动作": self.action,
            "分层": self.layer,
            "归属": self.owner,
        }


@dataclass(frozen=True)
class CodeGroup:
    """一组同层的错误码（口径与判定层按前缀归组）。"""

    group_id: str
    title: str
    layer: str
    trigger: str
    action: str
    codes: tuple[str, ...]


# ---------------------------------------------------------------------------
# 一、运维与取数层：逐条写清含义与触发条件
# ---------------------------------------------------------------------------

#: (错误码, 含义, 触发条件) —— 「院方可执行的处理动作」取各模块的 HINTS。
_OPS_CURATED: tuple[tuple[str, str, str, str], ...] = (
    # -- 配置 ---------------------------------------------------------------
    (
        "CONFIG_MISSING",
        "必需配置项缺失",
        "取配置时该环境变量为空或未设置（凭据一律从环境变量读，不落盘）",
        "运维与取数",
        "在部署环境的 .env 中补齐该环境变量后重启服务",
    ),
    (
        "CONFIG_INVALID_PORT",
        "服务端口取值非法",
        "环境变量 INFECTION_SCAN_PORT 不是 1–65535 之间的整数",
        "运维与取数",
        "把 INFECTION_SCAN_PORT 改成 1–65535 之间的整数端口后重启服务",
    ),
    # -- 只读 SQL 视图 ------------------------------------------------------
    (
        "LIS_DB_CREDENTIAL_MISSING",
        "只读库连接串或账号未配置",
        "DSN / 账号 / 口令任一为空（凭据只从环境变量读）",
        "运维与取数",
        "在部署环境的 .env 中补齐该只读账号配置后重启服务",
    ),
    (
        "LIS_DB_UNREACHABLE",
        "连不上只读库",
        "建立连接时抛异常（网络不通 / 端口未开 / DSN 写错 / 库已下线）",
        "运维与取数",
        "核对 LIS/HIS 只读连接串与网络策略；确认后重跑本批（可重投）",
    ),
    (
        "LIS_DB_PERMISSION_DENIED",
        "只读账号无权限",
        "数据库返回权限类错误（含「对象不存在」——无授权时同样报这个）",
        "运维与取数",
        "请信息科给只读账号授予该视图的 SELECT 权限（不要给写权限）",
    ),
    (
        "LIS_DB_DRIVER_UNAVAILABLE",
        "缺少数据库驱动",
        "DSN 的 scheme 对应驱动包没装（如 DSN 是 oracle 但没装 oracledb）",
        "运维与取数",
        "在部署环境安装对应数据库驱动后重启服务",
    ),
    (
        "LIS_DB_TIMEOUT",
        "只读查询超时",
        "单张视图的查询超过 INFECTION_SCAN_DB_TIMEOUT_S",
        "运维与取数",
        "调大 INFECTION_SCAN_DB_TIMEOUT_S，或联系信息科确认视图是否被长事务锁住",
    ),
    (
        "LIS_DB_ENCODING_MISMATCH",
        "取回的数据不是合法 UTF-8",
        "客户端编码不是 UTF-8，或视图里存了脏字节（不静默替换字符）",
        "运维与取数",
        "确认数据库客户端编码为 UTF-8；不要用替换字符兜底掩盖脏数据",
    ),
    (
        "LIS_VIEW_COLUMN_RENAMED",
        "视图列名与期望不一致",
        "视图被改了列名或删了列（按列序猜会把「送检日期」读成「回报时间」）",
        "运维与取数",
        "请信息科按「期望字段名」核对视图列名，或在视图侧加回别名列",
    ),
    (
        "LIS_DB_QUERY_FAILED",
        "只读查询执行失败",
        "SQL 或视图本身出错（语法、对象、字段不存在等）",
        "运维与取数",
        "按错误摘要核对视图名与查询语句；修正后重跑本批",
    ),
    (
        "LIS_DB_CASE_UNBOUND",
        "病例上下文绑定不上",
        "只给了住院号，且按「当前在院」匹配不到住院次数（不猜、不并到别的住院次）",
        "运维与取数",
        "请信息科在住院视图里补上住院次数列，或确认该病例确已出院",
    ),
    (
        "LIS_DB_DUPLICATE_ROW",
        "视图里出现重复行",
        "同一标本号 + 病原体 + 送检日期 + 药物的组合重复",
        "运维与取数",
        "确认视图是否按行重复导出；重复行已按业务键去重，不会产生第二条候选",
    ),
    # -- 文件投递 -----------------------------------------------------------
    (
        "FILE_INBOX_NOT_FOUND",
        "投递目录不存在",
        "INFECTION_SCAN_INBOX 指向的目录找不到（目录是检验科投递文件的地方）",
        "运维与取数",
        "确认 INFECTION_SCAN_INBOX 指向的投递目录存在且可读；确认后重投本批",
    ),
    (
        "FILE_NOT_FOUND",
        "投递文件不存在",
        "指定的投递文件路径读不到",
        "运维与取数",
        "确认检验科投递的文件名与路径；确认后重投",
    ),
    (
        "FILE_UNREADABLE",
        "投递文件读不出来",
        "文件损坏或无读取权限（不做损坏文件的部分读取）",
        "运维与取数",
        "让检验科重新导出该文件；本产品不做损坏文件的部分读取",
    ),
    (
        "FILE_ENCODING_ERROR",
        "文件编码解不开",
        "utf-8-sig / gbk / gb18030 依次探测都失败（生僻字、编码混杂）",
        "运维与取数",
        "让检验科另存为 UTF-8 或 GB18030 的 xlsx / csv 后重新投递",
    ),
    (
        "FILE_MISSING_COLUMN",
        "表头缺列（整批拒收）",
        "期望列集合缺任一列；按位置猜列会把别的字段读成我们的口径",
        "运维与取数",
        "让检验科按「期望列」补齐表头后重新导出（不要改列名，本产品不按位置猜列）",
    ),
    (
        "FILE_EMPTY_ROW",
        "空行",
        "整行没有任何取值",
        "运维与取数",
        "删除该空行后重新投递",
    ),
    (
        "FILE_MISSING_VALUE",
        "单元格缺值",
        "该行的该列没有取值（行会进待人工处理清单，不静默当空）",
        "运维与取数",
        "在源文件的该行该列补上取值后重新投递",
    ),
    (
        "FILE_DUPLICATE_ROW",
        "重复行",
        "按业务键（标本号 + 病原体 + 送检日期）判定为重复",
        "运维与取数",
        "删除重复行后重新投递；本产品已按业务键去重，不会重复入库",
    ),
    (
        "FILE_BAD_DATE",
        "日期值非法",
        "日期序列号换算后落在 1900-01-01 ~ 2100-12-31 之外",
        "运维与取数",
        "核对源文件的日期列；日期须落在 1900-01-01 ~ 2100-12-31 之间",
    ),
    (
        "FILE_UNSUPPORTED_FORMAT",
        "文件形态不支持",
        "不是 xlsx / csv / xls 三种形态之一",
        "运维与取数",
        "让检验科把该文件另存为 xlsx 或 csv 后投递",
    ),
    (
        "FILE_LEGACY_XLS_READER_MISSING",
        "旧格式 xls 缺读取器",
        "读到 .xls 旧格式但环境里没装 xlrd",
        "运维与取数",
        "在部署环境安装 xlrd（pip install xlrd），或让检验科另存为 xlsx",
    ),
    # -- 集成平台 REST / HL7 ------------------------------------------------
    (
        "LIS_API_CREDENTIAL_MISSING",
        "集成平台凭据未配置",
        "LIS_BASE_URL 或 LIS_TOKEN 为空（不落到任何默认地址）",
        "运维与取数",
        "在部署环境的 .env 中补齐 LIS_BASE_URL 与 LIS_TOKEN 后重启服务",
    ),
    (
        "LIS_API_TOKEN_EXPIRED",
        "集成平台 token 过期或无权限",
        "接口返回 401 / 403（不拿旧 token 静默重试）",
        "运维与取数",
        "向集成平台重新申请 token 并更新 LIS_TOKEN；本产品不会拿旧 token 静默重试",
    ),
    (
        "LIS_API_TIMEOUT",
        "集成平台请求超时",
        "单次请求超过 INFECTION_SCAN_API_TIMEOUT_S（详情带页码）",
        "运维与取数",
        "调大 INFECTION_SCAN_API_TIMEOUT_S，或联系信息科确认集成平台是否被长事务拖住",
    ),
    (
        "LIS_API_UNREACHABLE",
        "连不上集成平台",
        "请求抛连接异常（网络不通 / 地址写错 / 平台停机）",
        "运维与取数",
        "核对 LIS_BASE_URL 与院内网络策略；确认后重跑本批（可重投）",
    ),
    (
        "LIS_API_SERVER_ERROR",
        "集成平台返回服务端错误",
        "某页返回 5xx（已取到的页照常入库，缺失页可重投）",
        "运维与取数",
        "把出错页码与时间点报给集成平台厂商；本批已取到的页照常入库，缺失页可重投",
    ),
    (
        "LIS_API_BAD_STATUS",
        "接口返回了未定义的状态码",
        "状态码不在本产品认定的取值域内（不猜未定义的状态码语义）",
        "运维与取数",
        "按状态码核对接口路径与账号权限；本产品不猜测未定义的状态码语义",
    ),
    (
        "LIS_API_BAD_RESPONSE",
        "响应体结构不符",
        "响应不是合法 JSON，或结构与接口规范不符（不按位置猜字段）",
        "运维与取数",
        "按接口字段规范核对响应体；本产品不按位置猜字段",
    ),
    (
        "LIS_API_PAGE_MISSING",
        "分页有缺口",
        "分页中断时缺失的页号（不把半批当全批）",
        "运维与取数",
        "按页码重投缺失页；已取到的页不会重复入库",
    ),
    (
        "LIS_API_DUPLICATE_MESSAGE",
        "报文重复投递",
        "同一条 msg_control_id 再次到达（已按消息控制号去重）",
        "运维与取数",
        "无需处理：同一条消息控制号已入库，本产品已按 msg_control_id 去重",
    ),
    (
        "LIS_API_ITEM_INVALID",
        "单条记录字段不合法",
        "该条缺必填字段或字段类型不对（其余条目不受影响）",
        "运维与取数",
        "按提示补齐该条记录的必填字段后重投该条；其余条目不受影响",
    ),
    (
        "LIS_API_DUPLICATE_ROW",
        "记录重复",
        "按业务键判定为重复行",
        "运维与取数",
        "确认该条是否重复投递；重复行已按业务键去重，不会产生第二条候选",
    ),
    (
        "LIS_API_SNAPSHOT_FAILED",
        "原始报文快照落盘失败",
        "快照目录不可写（快照只用于复现，不影响入库）",
        "运维与取数",
        "检查快照目录的可写权限；快照仅用于复现，不影响入库",
    ),
    (
        "HL7_MISSING_SEGMENT",
        "HL7 报文缺段",
        "报文里没有该有的段（如缺 OBX 段则取不到病原体与药敏）",
        "运维与取数",
        "让前置机补齐该报文缺失的段（OBX 段带病原体与药敏结果）后重投",
    ),
    (
        "HL7_BAD_MESSAGE_TYPE",
        "报文类型不对",
        "送来的不是 ORU^R01 检验结果报文（不解析医嘱与计费类报文）",
        "运维与取数",
        "确认前置机送的是 ORU^R01 检验结果报文；本产品不解析医嘱与计费类报文",
    ),
    (
        "HL7_MALFORMED",
        "报文格式非法",
        "分隔符或段结束符不合法（段结束符应为 CR）",
        "运维与取数",
        "让前置机检查报文分隔符与段结束符（段结束符应为 CR），修正后重投",
    ),
    (
        "HL7_MISSING_FIELD",
        "报文缺字段",
        "该报的字段为空（不猜缺失字段的值）",
        "运维与取数",
        "让前置机补齐该字段后重投；本产品不猜缺失字段的值",
    ),
    # -- 归一化与实体绑定 ---------------------------------------------------
    (
        "NORMALIZE_MISSING_INPATIENT_NO",
        "缺住院号",
        "回报里没有住院号（病例主键派生不出来）",
        "运维与取数",
        "让检验科在回报里补上住院号列后重新投递",
    ),
    (
        "NORMALIZE_MISSING_INPATIENT_TIMES",
        "缺住院次数",
        "有住院号但没有住院次数，且按「当前在院」匹配不到",
        "运维与取数",
        "请信息科在住院视图里补上住院次数列，或确认该病例确已出院",
    ),
    (
        "NORMALIZE_AMBIGUOUS_INPATIENT_TIMES",
        "住院次数有歧义",
        "同一住院号在「当前在院」里匹配到多条住院次（不猜）",
        "运维与取数",
        "请信息科确认该住院号当前是否在院；本产品不会替院方猜是哪一次住院",
    ),
    (
        "NORMALIZE_DUPLICATE_ROW",
        "回报重复行",
        "按业务键（标本号 + 病原体 + 送检日期）判定为重复",
        "运维与取数",
        "删除重复行后重新投递；本产品已按业务键去重，不会重复入库",
    ),
    # -- 出站写回 -----------------------------------------------------------
    (
        "REPORT_CREDENTIAL_MISSING",
        "上报凭据未配置",
        "INFECTION_REPORT_BASE_URL 或 INFECTION_REPORT_TOKEN 为空（拒绝外发）",
        "运维与取数",
        "在部署环境的 .env 中补齐 INFECTION_REPORT_BASE_URL 与 INFECTION_REPORT_TOKEN 后重启服务",
    ),
    (
        "REPORT_STATUS_NOT_CONFIRMED",
        "候选未经确认就发起了写回",
        "候选状态不是 confirmed（未经医师确认不得写回）",
        "运维与取数",
        "先由院感医师在界面上确认该候选；未经确认的候选不会写回",
    ),
    (
        "REPORT_FIELD_MISSING",
        "上报字段缺失",
        "必填字段没有取值（不替院感科填默认值，一个字节都不发）",
        "运维与取数",
        "按提示补齐该字段后重投；本产品不替院感科填默认值",
    ),
    (
        "REPORT_FIELD_UNDETERMINED",
        "上报字段不可判定",
        "该字段来源不可判定（如风险因素分不清「无」与「未记录」）",
        "运维与取数",
        "该字段来源不可判定（如风险因素分不清「无」与「未记录」），请信息科调整视图口径后重投",
    ),
    (
        "REPORT_FIELD_TYPE_INVALID",
        "上报字段类型不对",
        "取值类型与字段契约不符（字段名 / 类型 / 必填见 outbound/field_contract.json）",
        "运维与取数",
        "按字段契约核对取值类型（字段名 / 类型 / 必填见 outbound/field_contract.json）",
    ),
    (
        "REPORT_FIELD_ENUM_OUT_OF_DOMAIN",
        "上报字段取值越界",
        "取值越出 WS/T 312—2023 附录 A.2 的值域",
        "运维与取数",
        "取值越出 WS/T 312—2023 附录 A.2 的值域，请核对源端数据",
    ),
    (
        "REPORT_POLICY_INVALID",
        "脱敏口径配置非法",
        "床号脱敏口径不是 omit / raw / masked 三者之一",
        "运维与取数",
        "床号脱敏口径只接受 omit / raw / masked",
    ),
    (
        "REPORT_IDEMPOTENCY_KEY_MISMATCH",
        "幂等键对不上",
        "候选记的幂等键与 (case_key, period, rule_version) 实算值不一致",
        "运维与取数",
        "候选的幂等键与 (case_key, period, rule_version) 不一致，请重跑判定链生成候选",
    ),
    (
        "REPORT_PERIOD_INVALID",
        "监测月份格式非法",
        "监测月份不是 YYYY-MM",
        "运维与取数",
        "监测月份格式应为 YYYY-MM",
    ),
    (
        "REPORT_CONTRACT_UNREADABLE",
        "上报字段契约读不出来",
        "契约文件 field_contract.json 缺失或损坏",
        "运维与取数",
        "契约文件 field_contract.json 缺失或损坏，请重新部署本产品",
    ),
    (
        "REPORT_TOKEN_EXPIRED",
        "上报 token 过期或无权限",
        "上报接口返回 401 / 403（不拿旧 token 静默重试）",
        "运维与取数",
        "向院感监测系统重新申请 token 并更新 INFECTION_REPORT_TOKEN；本产品不会拿旧 token 静默重试",
    ),
    (
        "REPORT_RATE_LIMITED",
        "对端限流",
        "上报接口返回 429（按可重试处理）",
        "运维与取数",
        "对端限流，稍后重投；本产品按可重试处理",
    ),
    (
        "REPORT_TIMEOUT",
        "上报请求超时",
        "单次写回超过 INFECTION_SCAN_REPORT_TIMEOUT_S",
        "运维与取数",
        "调大 INFECTION_SCAN_REPORT_TIMEOUT_S，或联系信息科确认院感监测系统是否被长事务拖住",
    ),
    (
        "REPORT_UNREACHABLE",
        "连不上院感监测系统",
        "写回请求抛连接异常",
        "运维与取数",
        "核对 INFECTION_REPORT_BASE_URL 与院内网络策略；确认后重投（可重投）",
    ),
    (
        "REPORT_SERVER_ERROR",
        "上报接口返回服务端错误",
        "上报接口返回 5xx（候选仍为已确认未上报，可重投）",
        "运维与取数",
        "把出错时间点报给院感监测系统厂商；候选仍为已确认未上报，可重投",
    ),
    (
        "REPORT_BAD_STATUS",
        "上报接口返回了未定义的状态码",
        "状态码不在本产品认定的取值域内",
        "运维与取数",
        "按状态码核对上报接口路径与账号权限；本产品不猜测未定义的状态码语义",
    ),
    (
        "REPORT_BAD_RESPONSE",
        "上报响应体结构不符",
        "响应不是合法 JSON，或取不到回执结构",
        "运维与取数",
        "按上报接口规范核对响应体；本产品不按位置猜字段",
    ),
    (
        "REPORT_RECEIPT_MISSING",
        "响应里没有回执号",
        "对端返回 2xx 但没有回执号（没回执号就不算已上报）",
        "运维与取数",
        "响应里没有回执号，不算已上报；请院感监测系统侧确认返回结构",
    ),
    (
        "REPORT_PEER_ERROR",
        "对端回了业务错误码",
        "对端响应体带业务码（原码已留档在回执台账的 peer_error_code 列）",
        "运维与取数",
        "对端回了业务错误码（原码已留档在回执台账的 peer_error_code 列）；请拿原码找院感监测系统厂商核对",
    ),
    # -- 周报导出（台账视图 + 周报导出页）---------------------------------
    (
        "REPORT_EXPORT_PII_BLOCKED",
        "导出件命中 PII 黑名单，已拦截",
        "周报导出内容（CSV / HTML）里出现姓名 / 床号 / 身份证等可识别明细，导出未发出",
        "运维与取数",
        "导出件已拦下没有发出；请信息科核对台账来源字段（去掉可识别明细）后重新出稿",
    ),
    (
        "REPORT_EXPORT_DENYLIST_MISSING",
        "PII 黑名单读不出来",
        "导出前扫描要用到的黑名单文件不存在或读不出，导出无法确认是否脱敏",
        "运维与取数",
        "请确认 INFECTION_SCAN_PII_DENYLIST 指向的文件存在可读；黑名单缺失时本产品拒绝导出",
    ),
    (
        "REPORT_RENDER_FAILED",
        "周报数据取到了，但界面画不出来",
        "界面渲染周报时抛了异常（前端渲染期错误，不是服务端故障）",
        "运维与取数",
        "周报数据本身没问题，导出 CSV / HTML 仍可用；请按浏览器 F12 看控制台定位这次渲染异常",
    ),
    # -- 退避重试 -----------------------------------------------------------
    (
        "OUTBOUND_RETRY_EXHAUSTED",
        "退避重试用尽",
        "已按指数退避自动重试仍失败",
        "运维与取数",
        "已按指数退避自动重试仍失败；请院感科核对院感监测系统状态后，在候选列表里对这条执行「重投」",
    ),
    (
        "OUTBOUND_NOT_RETRYABLE",
        "这笔不该重试",
        "对端拒绝了这笔上报（业务错误，重试无意义）",
        "运维与取数",
        "对端拒绝了这笔上报（业务错误，重试无意义）；请按错误码找院感监测系统厂商核对，修正后再重投",
    ),
    (
        "OUTBOUND_PEER_ERROR",
        "重试时对端回了业务错误码",
        "重试过程中对端返回业务错误码（原码已留档在回执台账）",
        "运维与取数",
        "对端回了业务错误码（原码已留档在回执台账）；请拿原码找院感监测系统厂商核对",
    ),
    (
        "OUTBOUND_POLICY_INVALID",
        "重试策略配置非法",
        "重试次数 / 退避起始秒数 / 退避上限取到了非法值",
        "运维与取数",
        "重试策略配置非法；请核对 INFECTION_SCAN_REPORT_MAX_ATTEMPTS / INFECTION_SCAN_REPORT_RETRY_BASE_S / INFECTION_SCAN_REPORT_RETRY_MAX_S",
    ),
    # -- 部署自检（doctor）--------------------------------------------------
    (
        "DOCTOR_INBOX_NOT_READABLE",
        "投递目录不可读",
        "投递目录存在但没有读权限（检验科投不进来文件）",
        "运维与取数",
        "给运行账号加上该投递目录的读权限；确认后重投本批",
    ),
    (
        "DOCTOR_LOCAL_DB_NOT_WRITABLE",
        "本地状态库不可写",
        "状态库所在目录或文件没有写权限（候选台账落不下去）",
        "运维与取数",
        "给运行账号加上状态库目录的写权限；候选台账与确认账都落在这里",
    ),
    (
        "DOCTOR_CASE_KEY_SECRET_DEFAULT",
        "病例主键密钥仍是开发默认值",
        "未配置 CASE_KEY_SECRET，用的是开发期默认串（多套环境会算出同一个病例键）",
        "运维与取数",
        "在部署环境配置 CASE_KEY_SECRET（足够长的随机串）后重启服务；换密钥会让历史病例键对不上",
    ),
    (
        "DOCTOR_OUTBOUND_WRITE_DETECTED",
        "自检过程中检测到外发写请求",
        "自检本应只做只读探测，却产生了写回请求（内部不变量被破坏）",
        "运维与取数",
        "这是本产品的内部缺陷，请把本次自检日志与代码版本报给产品维护方",
    ),
    # -- 产出件安全审计 ------------------------------------------------------
    (
        "PII_FIELD_NAME",
        "产出件里出现可识别字段名",
        "台账导出 / 步骤账 / 周报 / CSV / 日志的键名或表头命中「姓名 / 床号 / 身份证 / 门诊号」等",
        "运维与取数",
        "核对该列的导出来源，确认导出的是脱敏件后重新生成；不要手工删列（删了列名不等于删了值）",
    ),
    (
        "PII_FIELD_NAME_IN_VALUE",
        "产出件的取值位置出现可识别字段名",
        "字段改名了，但取值位置仍写着「姓名 / 床号 / 身份证」等（表头口径漏掉了这一路）",
        "运维与取数",
        "核对该取值的来源字段，改成不含可识别字段名的说法后重新生成",
    ),
    (
        "PII_LABEL_VALUE",
        "产出件里出现「字段名：值」形式的可识别明细",
        "正文里出现「姓名：张三」这类标签-值写法（Markdown / HTML / 日志正文）",
        "运维与取数",
        "把该处改成脱敏主键或要素结论；确认后重新导出该件",
    ),
    (
        "PII_VALUE_SHAPE",
        "产出件里出现可识别值形态",
        "值长得像 18 位身份证号或 11 位手机号（字段名口径查不到的那一路）",
        "运维与取数",
        "核对该值的来源字段，确认导出的是脱敏件后重新生成",
    ),
    (
        "PII_VALUE_ID_CARD_18",
        "产出件里出现 18 位身份证号样式",
        "值匹配 18 位身份证样式（末位可为 X）",
        "运维与取数",
        "核对该值的来源字段，确认导出的是脱敏件后重新生成",
    ),
    (
        "PII_VALUE_PHONE_11",
        "产出件里出现 11 位手机号样式",
        "值匹配 11 位中国大陆手机号样式",
        "运维与取数",
        "核对该值的来源字段，确认导出的是脱敏件后重新生成",
    ),
    (
        "CASE_KEY_NOT_DESENSITIZED",
        "病例主键不是脱敏形态",
        "产出件里出现「像 case_key 但不是 HMAC 派生值」的主键（手写占位串 / 长度不对）",
        "运维与取数",
        "该主键多半来自手写夹具或旁路脚本，请改用 HMAC 派生的 <16 位十六进制>#<住院次数> 形态",
    ),
    # -- 常驻服务接口 ------------------------------------------------------
    (
        "SERVER_INVALID_REQUEST",
        "服务接口参数不合法",
        "请求缺少必填参数（如病例主键为空）或参数类型不对",
        "运维与取数",
        "按接口说明补齐参数后重试；页面上的筛选与操作都走同一套参数名",
    ),
    (
        "CANDIDATE_NOT_FOUND",
        "台账里没有这条候选",
        "按病例主键在候选台账里查不到（可能是监测月份不对，或这条还没判定）",
        "运维与取数",
        "确认病例主键与监测月份是否对得上；先刷新候选列表，确认这条已入台账再操作",
    ),
    (
        "OUTBOUND_CLIENT_NOT_CONFIGURED",
        "出站写回客户端尚未接入",
        "服务已起但没配 INFECTION_REPORT_BASE_URL / INFECTION_REPORT_TOKEN（不假装能上报）",
        "运维与取数",
        "在部署环境配置 INFECTION_REPORT_BASE_URL / INFECTION_REPORT_TOKEN 后重试",
    ),
    (
        "OUTBOUND_NOTHING_TO_RETRY",
        "没有待重投的上报",
        "该候选没登记过上报，或已经拿到回执号报成功了（重投只对「登记过但没报成」生效）",
        "运维与取数",
        "这条候选没有待重投的上报（还没登记过上报，或已经报成功了）；要上报请先执行「确认并上报」",
    ),
    (
        "SERVER_UNREACHABLE",
        "连不上常驻服务",
        "浏览器请求常驻服务失败（服务没起 / 端口不对 / 反向代理中断）",
        "运维与取数",
        "确认常驻服务进程还在（python -m infection_scan.server），确认端口与院内网络策略后刷新页面",
    ),
)


#: 服务层（常驻服务接口）**逐码**的处理动作覆盖表。
#:
#: 这些码已由 ``confirm.state_machine`` 等模块登记，但**组级**动作太笼统
#: （「确认与推进只由院感医师在界面上做」），界面错态要的是
#: 「院方当场能做的一步」，因此在这里逐码写细。
#:
#: **为什么要在这里而不是留在服务端**：界面的错态提示与
#: ``docs/error-codes.md`` 必须同源。两处各写一份必然漂移 —— 文档里写的
#: 建议动作和界面上弹出来的建议动作对不上，院感科会照着文档去找信息科，
#: 而界面上给的是另一句。
_SERVER_CODE_ACTIONS: Mapping[str, str] = {
    "CONFIRM_TRANSITION_ILLEGAL": "该候选当前状态不允许这个动作；先刷新候选列表看它现在是什么状态",
    "CONFIRM_OPERATOR_REQUIRED": "补上操作人（院感监测人员姓名或工号）后重试",
    "CONFIRM_REASON_REQUIRED": "驳回 / 退回 / 撤回都要写理由，补上后重试",
    "CONFIRM_MISSING_ELEMENTS_REQUIRED": "退回补录要写明「需补哪些要素」，责任科室才知道补什么",
    "CONFIRM_SUPPLEMENTED_ELEMENTS_REQUIRED": "重新判定要写明「已补齐哪些要素」，没有这份留痕不予放行",
    "CONFIRM_RETURN_ELEMENTS_UNRESOLVED": "退回需补的要素还没补齐，先让责任科室补录再重新判定",
    "CONFIRM_NO_PENDING_RETURN": "这条候选没有待补录的退回记录，不需要重新判定",
    "CONFIRM_RECEIPT_REQUIRED": "已上报必须有回执号为凭；请核对上报接口返回的回执号",
    "CONFIRM_DETAIL_REQUIRED": "写回失败要留错误摘要，补上后再重投",
    "CONFIRM_GATE_NOT_CONFIRMED": "先由院感医师执行「确认」，确认之后才能写回上报",
    "CONFIRM_ACTION_UNKNOWN": "动作名只能是 confirm / reject / return / withdraw",
    "CONFIRM_STATE_INVALID": "候选状态取值不在七态词表内；请刷新列表，状态由服务端判定",
    "CANDIDATE_NOT_FOUND": "这条候选不在台账里；确认病例主键与监测月份，或重新拉一次候选列表",
    "SERVER_INVALID_REQUEST": "按接口说明补齐参数后重试",
    "OUTBOUND_CLIENT_NOT_CONFIGURED": (
        "在部署环境配置 INFECTION_REPORT_BASE_URL / INFECTION_REPORT_TOKEN 后重试"
    ),
    "OUTBOUND_NOTHING_TO_RETRY": (
        "这条候选没有待重投的上报（还没登记过上报，或已经报成功了）；"
        "要上报请先执行「确认并上报」"
    ),
}


# ---------------------------------------------------------------------------
# 二、口径与判定层：按前缀归组（含义由各模块的 *_ERROR_CODES 给出）
# ---------------------------------------------------------------------------

#: (组标识, 标题, 触发条件, 处理动作, 模块属性路径)
_JUDGMENT_GROUPS: tuple[tuple[str, str, str, str, str], ...] = (
    (
        "SANDBOX",
        "口径表达式受限求值沙箱",
        "院内口径表达式在 AST 白名单沙箱里被拒（越权 import / 未定义名 / 超限 / 非法 AST）",
        "该条口径表达式由院感科在 docs/rules.md 里改写后重新发布口径版本；本产品不会绕过沙箱执行",
        "checkers.sandbox:SANDBOX_ERROR_CODES",
    ),
    (
        "CHECKER",
        "要素检查器注册表",
        "检查器声明的入参 schema 非法（类型不在白名单 / 缺必填 / 值域为空 / 重复注册）",
        "这是开发期缺陷（检查器注册即校验，注册期就会报错），请把报错原文报给产品维护方",
        "checkers.registry:SCHEMA_ERROR_CODES",
    ),
    (
        "RULE_TABLE",
        "版本化院内口径规则表",
        "规则表规格非法（版本为空 / 规则重复 / 生效期非法 / 结论映射越界 / 表达式被拒）",
        "口径表由院感科在 docs/rules.md 里修正后重新发布；本产品不会替院方定口径",
        "checkers.rule_table:RULE_TABLE_ERROR_CODES",
    ),
    (
        "CHAIN",
        "有界多步判定链",
        "判定链策略非法、步数用尽、单步超时或抛异常、要素结论与本链版本 / 病例键对不上",
        "单步失败只降级该步、其余步照常；持续出现请把步骤账（data/steps_ledger.jsonl）报给产品维护方",
        "chain.runner:CHAIN_ERROR_CODES",
    ),
    (
        "CHAIN_STORE",
        "判定链本地状态落库",
        "本地状态库路径非法 / 建表失败 / 写入失败 / 载荷格式非法",
        "检查状态库目录权限与磁盘空间；确认后重跑本批",
        "chain.persist:CHAIN_STORE_ERROR_CODES",
    ),
    (
        "SINGLEFLIGHT",
        "单飞并发与入站幂等",
        "单飞键为空或不可哈希 / 等待前一条判定链超时 / 幂等键某段为空或含分隔符",
        "同一条回报被重复投递时属正常：幂等键会去重；持续超时请报给产品维护方",
        "chain.singleflight:SINGLEFLIGHT_ERROR_CODES",
    ),
    (
        "PIPELINE",
        "判定链 → 候选台账落库",
        "判定链没有产出结论，或候选落库 / 上报意向登记失败",
        "候选没落库等于没筛查出来，请把本批日志报给产品维护方",
        "chain.pipeline:PIPELINE_ERROR_CODES",
    ),
    (
        "REPLAY",
        "判定链回放与重投",
        "步骤账里没有该病例 / 该口径版本的留痕，或重投缺少病例事实",
        "回放只读；重投需带病例事实文件。查不到留痕请确认步骤账路径是否正确",
        "chain.replay:REPLAY_ERROR_CODES",
    ),
    (
        "STEP",
        "步骤账（只增不改）",
        "结论的病例主键 / 要素 / 结论值 / 依据条款号 / 来源清单 / 口径版本 / 耗时任一不合规",
        "半条结论不落账；请把该条步骤报给产品维护方（步骤账是审计件，不允许补写）",
        "chain.steps:STEP_ERROR_CODES",
    ),
    (
        "CONFIRM",
        "人工确认门状态机",
        "状态或动作不在词表内、迁移非法、缺操作人 / 理由 / 回执，未经确认不得触发上报",
        "确认与推进只由院感医师在界面上做；系统不自动推进，报错请按提示补齐操作人与理由",
        "confirm.state_machine:CONFIRM_ERROR_CODES",
    ),
    (
        "RECONCILE",
        "幂等差异比对（漏报候选）",
        "幂等键某段为空、台账行不可解析、候选级结论取值非法",
        "比对口径错了会算错漏报率，请把台账文件与报错报给产品维护方",
        "diff.reconcile:RECONCILE_ERROR_CODES",
    ),
    (
        "METRICS",
        "漏报率与发病例次率复算",
        "跨口径版本混算、分母（同期住院患者总数）取不到或非法、已上报记录没有回执号",
        "复算不出来就不出数（宁可不出稿，也不要一个算错的百分比）；请按提示补齐分母或口径版本",
        "diff.metrics:METRICS_ERROR_CODES",
    ),
    (
        "REPORT",
        "周报出稿与分区查询",
        "周报必备字段缺失（R9）、监测月份或分区窗口非法、台账行非法、住院视图没覆盖该月",
        "不出稿就是不出稿；请按提示补齐字段或换监测月份重出稿",
        "diff.report:REPORT_ERROR_CODES",
    ),
    (
        "CLUSTER",
        "科室 × 病原体聚集检测",
        "跨版本混算、观测缺科室 / 病原体 / 观测日期、聚集口径（窗口 / 阈值）非法",
        "聚集信号不是暴发结论；口径待院感科确认前不出正式信号",
        "diff.cluster:CLUSTER_ERROR_CODES",
    ),
    (
        "CENSUS",
        "同期住院患者总数（分母）",
        "计数基准取值非法、住院视图日期解析失败、住院视图未取到",
        "分母取不到就不出率；请信息科确认住院视图可用",
        "ingest.census:CENSUS_ERROR_CODES",
    ),
    (
        "STORE",
        "SQLite 本地状态层",
        "状态库路径非法 / 连接或写入失败 / 载荷格式非法 / 迁移失败 / 查无此记录",
        "候选台账、确认账与回执台账都在这里；持续失败请把日志与磁盘状态报给产品维护方",
        "store:STORE_ERROR_CODES",
    ),
    (
        "MIGRATION",
        "状态库迁移",
        "迁移脚本目录 / 文件缺失、文件名不合法、SQL 为空、迁移执行失败、已发迁移被改动",
        "已发布的迁移不许改历史；请重新部署或联系产品维护方",
        "migrations:MIGRATION_ERROR_CODES",
    ),
    (
        "IMPACT",
        "口径升版影响分析",
        "新旧口径版本相同、受影响候选缺病例事实、落库时缺操作人或落点",
        "影响分析默认只算不落库；落库须记录操作人",
        "checkers.impact:IMPACT_ERROR_CODES",
    ),
)


# ---------------------------------------------------------------------------
# 三、注册表
# ---------------------------------------------------------------------------

#: 各 adapter 已有的「院方可执行的处理动作」表（避免本表与它们两处漂移）。
def _hint_tables() -> tuple[Mapping[str, str], ...]:
    from .ingest.api_adapter import HINTS as API_HINTS
    from .ingest.db_adapter import HINTS as DB_HINTS
    from .ingest.file_adapter import HINTS as FILE_HINTS
    from .ingest.hl7 import HINTS as HL7_HINTS
    from .outbound.client import HINTS as REPORT_HINTS
    from .outbound.retry import HINTS as RETRY_HINTS

    return (
        DB_HINTS,
        FILE_HINTS,
        API_HINTS,
        HL7_HINTS,
        REPORT_HINTS,
        RETRY_HINTS,
    )


def _meaning_tables() -> tuple[Mapping[str, str], ...]:
    """各判定层模块自己写的「含义」表。"""

    from .chain.pipeline import PIPELINE_ERROR_CODES
    from .chain.persist import CHAIN_STORE_ERROR_CODES
    from .chain.replay import REPLAY_ERROR_CODES
    from .chain.runner import CHAIN_ERROR_CODES
    from .chain.singleflight import SINGLEFLIGHT_ERROR_CODES
    from .chain.steps import STEP_ERROR_CODES
    from .checkers.impact import IMPACT_ERROR_CODES
    from .checkers.registry import SCHEMA_ERROR_CODES
    from .checkers.rule_table import RULE_TABLE_ERROR_CODES
    from .checkers.sandbox import SANDBOX_ERROR_CODES
    from .confirm.state_machine import CONFIRM_ERROR_CODES
    from .diff.cluster import CLUSTER_ERROR_CODES
    from .diff.metrics import METRICS_ERROR_CODES
    from .diff.reconcile import RECONCILE_ERROR_CODES
    from .diff.report import REPORT_ERROR_CODES
    from .ingest.census import CENSUS_ERROR_CODES
    from .migrations import MIGRATION_ERROR_CODES
    from .store import STORE_ERROR_CODES

    return (
        SANDBOX_ERROR_CODES,
        SCHEMA_ERROR_CODES,
        RULE_TABLE_ERROR_CODES,
        CHAIN_ERROR_CODES,
        CHAIN_STORE_ERROR_CODES,
        SINGLEFLIGHT_ERROR_CODES,
        PIPELINE_ERROR_CODES,
        REPLAY_ERROR_CODES,
        STEP_ERROR_CODES,
        CONFIRM_ERROR_CODES,
        RECONCILE_ERROR_CODES,
        METRICS_ERROR_CODES,
        REPORT_ERROR_CODES,
        CLUSTER_ERROR_CODES,
        CENSUS_ERROR_CODES,
        STORE_ERROR_CODES,
        MIGRATION_ERROR_CODES,
        IMPACT_ERROR_CODES,
    )


#: 归一化层自己的含义表（模块内没有单独的字典，集中在��里）
_NORMALIZE_MEANINGS: Mapping[str, str] = {
    "NORMALIZE_MISSING_INPATIENT_NO": "回报里没有住院号（病例主键派生不出来）",
    "NORMALIZE_MISSING_INPATIENT_TIMES": "有住院号但没有住院次数，且按「当前在院」匹配不到",
    "NORMALIZE_AMBIGUOUS_INPATIENT_TIMES": "同一住院号在「当前在院」里匹配到多条住院次（不猜）",
    "NORMALIZE_DUPLICATE_ROW": "按业务键（标本号 + 病原体 + 送检日期）判定为重复",
}


def _ops_specs() -> tuple[ErrorCodeSpec, ...]:
    specs: list[ErrorCodeSpec] = []
    for code, meaning, trigger, layer, action in _OPS_CURATED:
        specs.append(
            ErrorCodeSpec(
                code=code,
                meaning=meaning,
                trigger=trigger,
                action=action,
                layer=layer,
                owner=_owner_of(code),
            )
        )
    return tuple(specs)


def _owner_of(code: str) -> str:
    """错误码归属模块（按命名空间前缀）。"""

    if code.startswith("LIS_DB_") or code.startswith("LIS_VIEW_"):
        return "ingest/db_adapter.py"
    if code.startswith("FILE_"):
        return "ingest/file_adapter.py"
    if code.startswith("LIS_API_"):
        return "ingest/api_adapter.py"
    if code.startswith("HL7_"):
        return "ingest/hl7.py"
    if code.startswith("REPORT_"):
        return "outbound/client.py"
    if code.startswith("OUTBOUND_"):
        return "outbound/retry.py"
    if code.startswith("NORMALIZE_"):
        return "ingest/normalize.py"
    if code.startswith("CONFIG_"):
        return "config.py"
    if code.startswith("DOCTOR_"):
        return "doctor.py"
    if code.startswith("PII_") or code.startswith("CASE_KEY_NOT_DESENSITIZED"):
        return "audit.py"
    return "error_codes.py"


_REGISTRY: dict[str, ErrorCodeSpec] | None = None
_GROUPS: tuple[CodeGroup, ...] | None = None


def registry() -> dict[str, ErrorCodeSpec]:
    """全量错误码注册表（构建一次后缓存）。"""

    global _REGISTRY
    if _REGISTRY is not None:
        return _REGISTRY

    hints: dict[str, str] = {}
    for table in _hint_tables():
        for code, text in table.items():
            hints.setdefault(code, text)

    specs: dict[str, ErrorCodeSpec] = {}
    for spec in _ops_specs():
        specs[spec.code] = spec

    # 口径与判定层：含义取各模块自己的表；触发条件与动作按组共用。
    group_of: dict[str, CodeGroup] = {}
    for group in code_groups():
        for code in group.codes:
            group_of[code] = group

    meanings: dict[str, str] = dict(_NORMALIZE_MEANINGS)
    for table in _meaning_tables():
        for code, text in table.items():
            meanings.setdefault(code, text)

    for code, meaning in meanings.items():
        if code in specs:
            continue
        group = group_of.get(code)
        specs[code] = ErrorCodeSpec(
            code=code,
            meaning=meaning,
            trigger=group.trigger if group else "该层判定被拒时",
            action=group.action if group else "按提示核对后重跑",
            layer=LAYER_JUDGMENT,
            owner=_owner_of(code),
        )

    # 服务层逐码覆盖：组级动作太笼统，界面错态要的是「院方当场能做的一步」。
    for code, action in _SERVER_CODE_ACTIONS.items():
        spec = specs.get(code)
        if spec is None:
            continue
        specs[code] = replace(spec, action=action)

    _REGISTRY = specs
    return _REGISTRY


def code_groups() -> tuple[CodeGroup, ...]:
    """口径与判定层的分组（含义取各模块自己的 ``*_ERROR_CODES``）。"""

    global _GROUPS
    if _GROUPS is not None:
        return _GROUPS

    groups: list[CodeGroup] = []
    for group_id, title, trigger, action, path in _JUDGMENT_GROUPS:
        module_name, _, attr = path.partition(":")
        module = __import__(f"infection_scan.{module_name}", fromlist=[attr])
        table = getattr(module, attr)
        groups.append(
            CodeGroup(
                group_id=group_id,
                title=title,
                layer=LAYER_JUDGMENT,
                trigger=trigger,
                action=action,
                codes=tuple(table.keys()),
            )
        )
    _GROUPS = tuple(groups)
    return _GROUPS


def spec_for(code: str) -> ErrorCodeSpec | None:
    """取一个错误码的完整说明（未知码返回 ``None``）。"""

    return registry().get(code)


def hint_for(code: str) -> str:
    """取「院方可执行的处理动作」（未知码返回空串）。"""

    spec = registry().get(code)
    return spec.action if spec else ""


def meaning_for(code: str) -> str:
    """取「含义」（未知码返回空串）。"""

    spec = registry().get(code)
    return spec.meaning if spec else ""


def trigger_for(code: str) -> str:
    """取「触发条件」（未知码返回空串）。"""

    spec = registry().get(code)
    return spec.trigger if spec else ""


def action_for(code: str) -> str:
    """``hint_for`` 的别名（界面告警文案按此取，与错误码表同源）。"""

    return hint_for(code)
