# 稳定错误码表

> 面向信息科与院感科：**出什么事了（错误码）· 在哪（载体）· 院方当场能做的一步（处理动作）**。错误码是院内沟通用语，不随实现改名。

本文件由 `scripts/gen_error_codes_doc.py` 从 `src/infection_scan/error_codes.py` 生成 —— 界面告警文案取的是同一份注册表（`error_codes.hint_for()`），因此**文档与界面不会各写一套**。

## 分层说明

| 分层 | 管什么 | 出问题时找谁 |
|---|---|---|
| **运维与取数** | 部署、配置、连通性、数据质量 | 信息科（改配置 / 改视图 / 改导出） |
| **口径与判定** | 口径与判定（为什么这条候选判成那样） | 院感科（定口径）+ 产品维护方（修实现） |

「判不出」也是码：证据不足时给 `*_UNDETERMINED` 一族的码，**绝不静默当成齐备**。

## 一、运维与取数错误码

逐条列出。**处理动作一列是院方当场能做的一步**，不是「请联系管理员」。

| 错误码 | 含义 | 触发条件 | 院方可执行的处理动作 |
|---|---|---|---|
| `CANDIDATE_NOT_FOUND` | 台账里没有这条候选 | 按病例主键在候选台账里查不到（可能是监测月份不对，或这条还没判定） | 这条候选不在台账里；确认病例主键与监测月份，或重新拉一次候选列表 |
| `CASE_KEY_NOT_DESENSITIZED` | 病例主键不是脱敏形态 | 产出件里出现「像 case_key 但不是 HMAC 派生值」的主键（手写占位串 / 长度不对） | 该主键多半来自手写夹具或旁路脚本，请改用 HMAC 派生的 <16 位十六进制>#<住院次数> 形态 |
| `CONFIG_INVALID_PORT` | 服务端口取值非法 | 环境变量 INFECTION_SCAN_PORT 不是 1–65535 之间的整数 | 把 INFECTION_SCAN_PORT 改成 1–65535 之间的整数端口后重启服务 |
| `CONFIG_MISSING` | 必需配置项缺失 | 取配置时该环境变量为空或未设置（凭据一律从环境变量读，不落盘） | 在部署环境的 .env 中补齐该环境变量后重启服务 |
| `DOCTOR_CASE_KEY_SECRET_DEFAULT` | 病例主键密钥仍是开发默认值 | 未配置 CASE_KEY_SECRET，用的是开发期默认串（多套环境会算出同一个病例键） | 在部署环境配置 CASE_KEY_SECRET（足够长的随机串）后重启服务；换密钥会让历史病例键对不上 |
| `DOCTOR_INBOX_NOT_READABLE` | 投递目录不可读 | 投递目录存在但没有读权限（检验科投不进来文件） | 给运行账号加上该投递目录的读权限；确认后重投本批 |
| `DOCTOR_LOCAL_DB_NOT_WRITABLE` | 本地状态库不可写 | 状态库所在目录或文件没有写权限（候选台账落不下去） | 给运行账号加上状态库目录的写权限；候选台账与确认账都落在这里 |
| `DOCTOR_OUTBOUND_WRITE_DETECTED` | 自检过程中检测到外发写请求 | 自检本应只做只读探测，却产生了写回请求（内部不变量被破坏） | 这是本产品的内部缺陷，请把本次自检日志与代码版本报给产品维护方 |
| `FILE_BAD_DATE` | 日期值非法 | 日期序列号换算后落在 1900-01-01 ~ 2100-12-31 之外 | 核对源文件的日期列；日期须落在 1900-01-01 ~ 2100-12-31 之间 |
| `FILE_DUPLICATE_ROW` | 重复行 | 按业务键（标本号 + 病原体 + 送检日期）判定为重复 | 删除重复行后重新投递；本产品已按业务键去重，不会重复入库 |
| `FILE_EMPTY_ROW` | 空行 | 整行没有任何取值 | 删除该空行后重新投递 |
| `FILE_ENCODING_ERROR` | 文件编码解不开 | utf-8-sig / gbk / gb18030 依次探测都失败（生僻字、编码混杂） | 让检验科另存为 UTF-8 或 GB18030 的 xlsx / csv 后重新投递 |
| `FILE_INBOX_NOT_FOUND` | 投递目录不存在 | INFECTION_SCAN_INBOX 指向的目录找不到（目录是检验科投递文件的地方） | 确认 INFECTION_SCAN_INBOX 指向的投递目录存在且可读；确认后重投本批 |
| `FILE_LEGACY_XLS_READER_MISSING` | 旧格式 xls 缺读取器 | 读到 .xls 旧格式但环境里没装 xlrd | 在部署环境安装 xlrd（pip install xlrd），或让检验科另存为 xlsx |
| `FILE_MISSING_COLUMN` | 表头缺列（整批拒收） | 期望列集合缺任一列；按位置猜列会把别的字段读成我们的口径 | 让检验科按「期望列」补齐表头后重新导出（不要改列名，本产品不按位置猜列） |
| `FILE_MISSING_VALUE` | 单元格缺值 | 该行的该列没有取值（行会进待人工处理清单，不静默当空） | 在源文件的该行该列补上取值后重新投递 |
| `FILE_NOT_FOUND` | 投递文件不存在 | 指定的投递文件路径读不到 | 确认检验科投递的文件名与路径；确认后重投 |
| `FILE_UNREADABLE` | 投递文件读不出来 | 文件损坏或无读取权限（不做损坏文件的部分读取） | 让检验科重新导出该文件；本产品不做损坏文件的部分读取 |
| `FILE_UNSUPPORTED_FORMAT` | 文件形态不支持 | 不是 xlsx / csv / xls 三种形态之一 | 让检验科把该文件另存为 xlsx 或 csv 后投递 |
| `HL7_BAD_MESSAGE_TYPE` | 报文类型不对 | 送来的不是 ORU^R01 检验结果报文（不解析医嘱与计费类报文） | 确认前置机送的是 ORU^R01 检验结果报文；本产品不解析医嘱与计费类报文 |
| `HL7_MALFORMED` | 报文格式非法 | 分隔符或段结束符不合法（段结束符应为 CR） | 让前置机检查报文分隔符与段结束符（段结束符应为 CR），修正后重投 |
| `HL7_MISSING_FIELD` | 报文缺字段 | 该报的字段为空（不猜缺失字段的值） | 让前置机补齐该字段后重投；本产品不猜缺失字段的值 |
| `HL7_MISSING_SEGMENT` | HL7 报文缺段 | 报文里没有该有的段（如缺 OBX 段则取不到病原体与药敏） | 让前置机补齐该报文缺失的段（OBX 段带病原体与药敏结果）后重投 |
| `LIS_API_BAD_RESPONSE` | 响应体结构不符 | 响应不是合法 JSON，或结构与接口规范不符（不按位置猜字段） | 按接口字段规范核对响应体；本产品不按位置猜字段 |
| `LIS_API_BAD_STATUS` | 接口返回了未定义的状态码 | 状态码不在本产品认定的取值域内（不猜未定义的状态码语义） | 按状态码核对接口路径与账号权限；本产品不猜测未定义的状态码语义 |
| `LIS_API_CREDENTIAL_MISSING` | 集成平台凭据未配置 | LIS_BASE_URL 或 LIS_TOKEN 为空（不落到任何默认地址） | 在部署环境的 .env 中补齐 LIS_BASE_URL 与 LIS_TOKEN 后重启服务 |
| `LIS_API_DUPLICATE_MESSAGE` | 报文重复投递 | 同一条 msg_control_id 再次到达（已按消息控制号去重） | 无需处理：同一条消息控制号已入库，本产品已按 msg_control_id 去重 |
| `LIS_API_DUPLICATE_ROW` | 记录重复 | 按业务键判定为重复行 | 确认该条是否重复投递；重复行已按业务键去重，不会产生第二条候选 |
| `LIS_API_ITEM_INVALID` | 单条记录字段不合法 | 该条缺必填字段或字段类型不对（其余条目不受影响） | 按提示补齐该条记录的必填字段后重投该条；其余条目不受影响 |
| `LIS_API_PAGE_MISSING` | 分页有缺口 | 分页中断时缺失的页号（不把半批当全批） | 按页码重投缺失页；已取到的页不会重复入库 |
| `LIS_API_SERVER_ERROR` | 集成平台返回服务端错误 | 某页返回 5xx（已取到的页照常入库，缺失页可重投） | 把出错页码与时间点报给集成平台厂商；本批已取到的页照常入库，缺失页可重投 |
| `LIS_API_SNAPSHOT_FAILED` | 原始报文快照落盘失败 | 快照目录不可写（快照只用于复现，不影响入库） | 检查快照目录的可写权限；快照仅用于复现，不影响入库 |
| `LIS_API_TIMEOUT` | 集成平台请求超时 | 单次请求超过 INFECTION_SCAN_API_TIMEOUT_S（详情带页码） | 调大 INFECTION_SCAN_API_TIMEOUT_S，或联系信息科确认集成平台是否被长事务拖住 |
| `LIS_API_TOKEN_EXPIRED` | 集成平台 token 过期或无权限 | 接口返回 401 / 403（不拿旧 token 静默重试） | 向集成平台重新申请 token 并更新 LIS_TOKEN；本产品不会拿旧 token 静默重试 |
| `LIS_API_UNREACHABLE` | 连不上集成平台 | 请求抛连接异常（网络不通 / 地址写错 / 平台停机） | 核对 LIS_BASE_URL 与院内网络策略；确认后重跑本批（可重投） |
| `LIS_DB_CASE_UNBOUND` | 病例上下文绑定不上 | 只给了住院号，且按「当前在院」匹配不到住院次数（不猜、不并到别的住院次） | 请信息科在住院视图里补上住院次数列，或确认该病例确已出院 |
| `LIS_DB_CREDENTIAL_MISSING` | 只读库连接串或账号未配置 | DSN / 账号 / 口令任一为空（凭据只从环境变量读） | 在部署环境的 .env 中补齐该只读账号配置后重启服务 |
| `LIS_DB_DRIVER_UNAVAILABLE` | 缺少数据库驱动 | DSN 的 scheme 对应驱动包没装（如 DSN 是 oracle 但没装 oracledb） | 在部署环境安装对应数据库驱动后重启服务 |
| `LIS_DB_DUPLICATE_ROW` | 视图里出现重复行 | 同一标本号 + 病原体 + 送检日期 + 药物的组合重复 | 确认视图是否按行重复导出；重复行已按业务键去重，不会产生第二条候选 |
| `LIS_DB_ENCODING_MISMATCH` | 取回的数据不是合法 UTF-8 | 客户端编码不是 UTF-8，或视图里存了脏字节（不静默替换字符） | 确认数据库客户端编码为 UTF-8；不要用替换字符兜底掩盖脏数据 |
| `LIS_DB_PERMISSION_DENIED` | 只读账号无权限 | 数据库返回权限类错误（含「对象不存在」——无授权时同样报这个） | 请信息科给只读账号授予该视图的 SELECT 权限（不要给写权限） |
| `LIS_DB_QUERY_FAILED` | 只读查询执行失败 | SQL 或视图本身出错（语法、对象、字段不存在等） | 按错误摘要核对视图名与查询语句；修正后重跑本批 |
| `LIS_DB_TIMEOUT` | 只读查询超时 | 单张视图的查询超过 INFECTION_SCAN_DB_TIMEOUT_S | 调大 INFECTION_SCAN_DB_TIMEOUT_S，或联系信息科确认视图是否被长事务锁住 |
| `LIS_DB_UNREACHABLE` | 连不上只读库 | 建立连接时抛异常（网络不通 / 端口未开 / DSN 写错 / 库已下线） | 核对 LIS/HIS 只读连接串与网络策略；确认后重跑本批（可重投） |
| `LIS_VIEW_COLUMN_RENAMED` | 视图列名与期望不一致 | 视图被改了列名或删了列（按列序猜会把「送检日期」读成「回报时间」） | 请信息科按「期望字段名」核对视图列名，或在视图侧加回别名列 |
| `NORMALIZE_AMBIGUOUS_INPATIENT_TIMES` | 住院次数有歧义 | 同一住院号在「当前在院」里匹配到多条住院次（不猜） | 请信息科确认该住院号当前是否在院；本产品不会替院方猜是哪一次住院 |
| `NORMALIZE_DUPLICATE_ROW` | 回报重复行 | 按业务键（标本号 + 病原体 + 送检日期）判定为重复 | 删除重复行后重新投递；本产品已按业务键去重，不会重复入库 |
| `NORMALIZE_MISSING_INPATIENT_NO` | 缺住院号 | 回报里没有住院号（病例主键派生不出来） | 让检验科在回报里补上住院号列后重新投递 |
| `NORMALIZE_MISSING_INPATIENT_TIMES` | 缺住院次数 | 有住院号但没有住院次数，且按「当前在院」匹配不到 | 请信息科在住院视图里补上住院次数列，或确认该病例确已出院 |
| `OUTBOUND_CLIENT_NOT_CONFIGURED` | 出站写回客户端尚未接入 | 服务已起但没配 INFECTION_REPORT_BASE_URL / INFECTION_REPORT_TOKEN（不假装能上报） | 在部署环境配置 INFECTION_REPORT_BASE_URL / INFECTION_REPORT_TOKEN 后重试 |
| `OUTBOUND_NOTHING_TO_RETRY` | 没有待重投的上报 | 该候选没登记过上报，或已经拿到回执号报成功了（重投只对「登记过但没报成」生效） | 这条候选没有待重投的上报（还没登记过上报，或已经报成功了）；要上报请先执行「确认并上报」 |
| `OUTBOUND_NOT_RETRYABLE` | 这笔不该重试 | 对端拒绝了这笔上报（业务错误，重试无意义） | 对端拒绝了这笔上报（业务错误，重试无意义）；请按错误码找院感监测系统厂商核对，修正后再重投 |
| `OUTBOUND_PEER_ERROR` | 重试时对端回了业务错误码 | 重试过程中对端返回业务错误码（原码已留档在回执台账） | 对端回了业务错误码（原码已留档在回执台账）；请拿原码找院感监测系统厂商核对 |
| `OUTBOUND_POLICY_INVALID` | 重试策略配置非法 | 重试次数 / 退避起始秒数 / 退避上限取到了非法值 | 重试策略配置非法；请核对 INFECTION_SCAN_REPORT_MAX_ATTEMPTS / INFECTION_SCAN_REPORT_RETRY_BASE_S / INFECTION_SCAN_REPORT_RETRY_MAX_S |
| `OUTBOUND_RETRY_EXHAUSTED` | 退避重试用尽 | 已按指数退避自动重试仍失败 | 已按指数退避自动重试仍失败；请院感科核对院感监测系统状态后，在候选列表里对这条执行「重投」 |
| `PII_FIELD_NAME` | 产出件里出现可识别字段名 | 台账导出 / 步骤账 / 周报 / CSV / 日志的键名或表头命中「姓名 / 床号 / 身份证 / 门诊号」等 | 核对该列的导出来源，确认导出的是脱敏件后重新生成；不要手工删列（删了列名不等于删了值） |
| `PII_FIELD_NAME_IN_VALUE` | 产出件的取值位置出现可识别字段名 | 字段改名了，但取值位置仍写着「姓名 / 床号 / 身份证」等（表头口径漏掉了这一路） | 核对该取值的来源字段，改成不含可识别字段名的说法后重新生成 |
| `PII_LABEL_VALUE` | 产出件里出现「字段名：值」形式的可识别明细 | 正文里出现「姓名：张三」这类标签-值写法（Markdown / HTML / 日志正文） | 把该处改成脱敏主键或要素结论；确认后重新导出该件 |
| `PII_VALUE_ID_CARD_18` | 产出件里出现 18 位身份证号样式 | 值匹配 18 位身份证样式（末位可为 X） | 核对该值的来源字段，确认导出的是脱敏件后重新生成 |
| `PII_VALUE_PHONE_11` | 产出件里出现 11 位手机号样式 | 值匹配 11 位中国大陆手机号样式 | 核对该值的来源字段，确认导出的是脱敏件后重新生成 |
| `PII_VALUE_SHAPE` | 产出件里出现可识别值形态 | 值长得像 18 位身份证号或 11 位手机号（字段名口径查不到的那一路） | 核对该值的来源字段，确认导出的是脱敏件后重新生成 |
| `REPORT_BAD_RESPONSE` | 上报响应体结构不符 | 响应不是合法 JSON，或取不到回执结构 | 按上报接口规范核对响应体；本产品不按位置猜字段 |
| `REPORT_BAD_STATUS` | 上报接口返回了未定义的状态码 | 状态码不在本产品认定的取值域内 | 按状态码核对上报接口路径与账号权限；本产品不猜测未定义的状态码语义 |
| `REPORT_CONTRACT_UNREADABLE` | 上报字段契约读不出来 | 契约文件 field_contract.json 缺失或损坏 | 契约文件 field_contract.json 缺失或损坏，请重新部署本产品 |
| `REPORT_CREDENTIAL_MISSING` | 上报凭据未配置 | INFECTION_REPORT_BASE_URL 或 INFECTION_REPORT_TOKEN 为空（拒绝外发） | 在部署环境的 .env 中补齐 INFECTION_REPORT_BASE_URL 与 INFECTION_REPORT_TOKEN 后重启服务 |
| `REPORT_EXPORT_DENYLIST_MISSING` | PII 黑名单读不出来 | 导出前扫描要用到的黑名单文件不存在或读不出，导出无法确认是否脱敏 | 请确认 INFECTION_SCAN_PII_DENYLIST 指向的文件存在可读；黑名单缺失时本产品拒绝导出 |
| `REPORT_EXPORT_PII_BLOCKED` | 导出件命中 PII 黑名单，已拦截 | 周报导出内容（CSV / HTML）里出现姓名 / 床号 / 身份证等可识别明细，导出未发出 | 导出件已拦下没有发出；请信息科核对台账来源字段（去掉可识别明细）后重新出稿 |
| `REPORT_FIELD_ENUM_OUT_OF_DOMAIN` | 上报字段取值越界 | 取值越出 WS/T 312—2023 附录 A.2 的值域 | 取值越出 WS/T 312—2023 附录 A.2 的值域，请核对源端数据 |
| `REPORT_FIELD_MISSING` | 上报字段缺失 | 必填字段没有取值（不替院感科填默认值，一个字节都不发） | 按提示补齐该字段后重投；本产品不替院感科填默认值 |
| `REPORT_FIELD_TYPE_INVALID` | 上报字段类型不对 | 取值类型与字段契约不符（字段名 / 类型 / 必填见 outbound/field_contract.json） | 按字段契约核对取值类型（字段名 / 类型 / 必填见 outbound/field_contract.json） |
| `REPORT_FIELD_UNDETERMINED` | 上报字段不可判定 | 该字段来源不可判定（如风险因素分不清「无」与「未记录」） | 该字段来源不可判定（如风险因素分不清「无」与「未记录」），请信息科调整视图口径后重投 |
| `REPORT_IDEMPOTENCY_KEY_MISMATCH` | 幂等键对不上 | 候选记的幂等键与 (case_key, period, rule_version) 实算值不一致 | 候选的幂等键与 (case_key, period, rule_version) 不一致，请重跑判定链生成候选 |
| `REPORT_PEER_ERROR` | 对端回了业务错误码 | 对端响应体带业务码（原码已留档在回执台账的 peer_error_code 列） | 对端回了业务错误码（原码已留档在回执台账的 peer_error_code 列）；请拿原码找院感监测系统厂商核对 |
| `REPORT_PERIOD_INVALID` | 监测月份格式非法 | 监测月份不是 YYYY-MM | 监测月份格式应为 YYYY-MM |
| `REPORT_POLICY_INVALID` | 脱敏口径配置非法 | 床号脱敏口径不是 omit / raw / masked 三者之一 | 床号脱敏口径只接受 omit / raw / masked |
| `REPORT_RATE_LIMITED` | 对端限流 | 上报接口返回 429（按可重试处理） | 对端限流，稍后重投；本产品按可重试处理 |
| `REPORT_RECEIPT_MISSING` | 响应里没有回执号 | 对端返回 2xx 但没有回执号（没回执号就不算已上报） | 响应里没有回执号，不算已上报；请院感监测系统侧确认返回结构 |
| `REPORT_RENDER_FAILED` | 周报数据取到了，但界面画不出来 | 界面渲染周报时抛了异常（前端渲染期错误，不是服务端故障） | 周报数据本身没问题，导出 CSV / HTML 仍可用；请按浏览器 F12 看控制台定位这次渲染异常 |
| `REPORT_SERVER_ERROR` | 上报接口返回服务端错误 | 上报接口返回 5xx（候选仍为已确认未上报，可重投） | 把出错时间点报给院感监测系统厂商；候选仍为已确认未上报，可重投 |
| `REPORT_STATUS_NOT_CONFIRMED` | 候选未经确认就发起了写回 | 候选状态不是 confirmed（未经医师确认不得写回） | 先由院感医师在界面上确认该候选；未经确认的候选不会写回 |
| `REPORT_TIMEOUT` | 上报请求超时 | 单次写回超过 INFECTION_SCAN_REPORT_TIMEOUT_S | 调大 INFECTION_SCAN_REPORT_TIMEOUT_S，或联系信息科确认院感监测系统是否被长事务拖住 |
| `REPORT_TOKEN_EXPIRED` | 上报 token 过期或无权限 | 上报接口返回 401 / 403（不拿旧 token 静默重试） | 向院感监测系统重新申请 token 并更新 INFECTION_REPORT_TOKEN；本产品不会拿旧 token 静默重试 |
| `REPORT_UNREACHABLE` | 连不上院感监测系统 | 写回请求抛连接异常 | 核对 INFECTION_REPORT_BASE_URL 与院内网络策略；确认后重投（可重投） |
| `SERVER_INVALID_REQUEST` | 服务接口参数不合法 | 请求缺少必填参数（如病例主键为空）或参数类型不对 | 按接口说明补齐参数后重试 |
| `SERVER_UNREACHABLE` | 连不上常驻服务 | 浏览器请求常驻服务失败（服务没起 / 端口不对 / 反向代理中断） | 确认常驻服务进程还在（python -m infection_scan.server），确认端口与院内网络策略后刷新页面 |

## 二、口径与判定错误码

这一层**不是部署问题**，是「为什么这条候选没被判成齐备」。同一组共用一条触发条件与一条处理动作，逐码只给含义。

### 口径表达式受限求值沙箱

- **触发条件**：院内口径表达式在 AST 白名单沙箱里被拒（越权 import / 未定义名 / 超限 / 非法 AST）
- **处理动作**：该条口径表达式由院感科在 docs/rules.md 里改写后重新发布口径版本；本产品不会绕过沙箱执行

| 错误码 | 含义 |
|---|---|
| `SANDBOX_IMPORT_FORBIDDEN` | 表达式里出现 import（本地导入一律禁止） |
| `SANDBOX_NAME_UNDEFINED` | 表达式引用了上下文里没有的变量 |
| `SANDBOX_FUNCTION_NOT_REGISTERED` | 表达式调用了未注册的函数 |
| `SANDBOX_SYNTAX_ERROR` | 表达式语法不合法 |
| `SANDBOX_EXPRESSION_TYPE_INVALID` | 表达式不是文本 |
| `SANDBOX_INPUT_TOO_LONG` | 表达式源码超长 |
| `SANDBOX_DEPTH_EXCEEDED` | 表达式嵌套层级超过上限 |
| `SANDBOX_NODE_NOT_ALLOWED` | 表达式节点类型不在白名单内 |
| `SANDBOX_ATTRIBUTE_FORBIDDEN` | 表达式里出现属性访问 |
| `SANDBOX_LAMBDA_FORBIDDEN` | 表达式里出现 lambda |
| `SANDBOX_ASSIGNMENT_FORBIDDEN` | 表达式里出现赋值 |
| `SANDBOX_FSTRING_FORBIDDEN` | 表达式里出现 f-string |
| `SANDBOX_ASYNC_FORBIDDEN` | 表达式里出现异步语法 |
| `SANDBOX_STARRED_FORBIDDEN` | 表达式里出现解包 |
| `SANDBOX_STEPS_EXCEEDED` | 求值步数超过上限 |
| `SANDBOX_TIMEOUT` | 求值耗时超过上限 |
| `SANDBOX_OPERAND_LIMIT_EXCEEDED` | 求值操作数超过上限 |
| `SANDBOX_RECURSION_EXCEEDED` | 求值递归层级过深 |
| `SANDBOX_FUNCTION_ARITY_UNDECLARED` | 注册函数未声明参数个数 |
| `SANDBOX_FUNCTION_ARITY_MISMATCH` | 调用实参与函数声明的参数个数不符 |
| `SANDBOX_FUNCTION_DUPLICATE` | 同名函数重复注册 |
| `SANDBOX_FUNCTION_NAME_INVALID` | 函数标识不合法 |
| `SANDBOX_FUNCTION_PURITY_UNDECLARED` | 注册函数未声明是否为纯函数 |
| `SANDBOX_FUNCTION_IMPURE` | 只接受纯函数（有副作用的函数不得进沙箱） |
| `SANDBOX_TYPE_ERROR` | 表达式里的运算或比较不成立 |
| `SANDBOX_DIVISION_BY_ZERO` | 表达式里出现除零 |
| `SANDBOX_SUBSCRIPT_ERROR` | 表达式里取下标失败 |
| `SANDBOX_RESULT_NOT_BOOL` | 口径表达式的结果不是布尔值 |

### 要素检查器注册表

- **触发条件**：检查器声明的入参 schema 非法（类型不在白名单 / 缺必填 / 值域为空 / 重复注册）
- **处理动作**：这是开发期缺陷（检查器注册即校验，注册期就会报错），请把报错原文报给产品维护方

| 错误码 | 含义 |
|---|---|
| `CHECKER_SCHEMA_INVALID` | 检查器类声明缺失或形态不符 |
| `CHECKER_NAME_INVALID` | 检查器标识不是合法的 kebab-case |
| `CHECKER_ELEMENT_UNKNOWN` | 要素不在五要素内 |
| `CHECKER_INPUTS_EMPTY` | 未声明入参 schema 或 schema 为空 |
| `CHECKER_INPUT_TYPE_UNKNOWN` | 入参类型不在白名单内 |
| `CHECKER_INPUT_DESCRIPTION_MISSING` | 入参未写明说明（缺了谁也不知道缺的是什么） |
| `CHECKER_REQUIRED_FIELD_MISSING` | 声明的入参不存在于统一结构 CaseRecord |
| `CHECKER_ENUM_EMPTY` | 声明了值域但取值为空（等于没约束） |
| `CHECKER_ENUM_SINGLE` | 值域只有一个取值（等于没约束） |
| `CHECKER_ENUM_TYPE_INVALID` | 值域取值不是字符串 |
| `CHECKER_SOURCE_VIEWS_EMPTY` | 未声明来源视图（结论说不清读了哪几张表） |
| `CHECKER_DUPLICATE_ELEMENT` | 同名要素重复注册 |
| `CHECKER_DUPLICATE_NAME` | 检查器标识重复注册 |

### 版本化院内口径规则表

- **触发条件**：规则表规格非法（版本为空 / 规则重复 / 生效期非法 / 结论映射越界 / 表达式被拒）
- **处理动作**：口径表由院感科在 docs/rules.md 里修正后重新发布；本产品不会替院方定口径

| 错误码 | 含义 |
|---|---|
| `RULE_TABLE_VERSION_EMPTY` | 规则表口径版本为空 |
| `RULE_TABLE_DUPLICATE_RULE_ID` | 规则表里出现重复的规则标识 |
| `RULE_TABLE_INVALID_WINDOW` | 规则生效期/失效期格式非法（须为 YYYY-MM-DD） |
| `RULE_TABLE_WINDOW_REVERSED` | 规则失效期早于生效期 |
| `RULE_TABLE_INVALID_VERDICT_MAPPING` | 规则的表达式结论映射取值非法 |
| `RULE_TABLE_INVALID_PRIORITY` | 规则的归并优先级不是结论四值的一个排列 |
| `RULE_EXPRESSION_EMPTY` | 规则声明走表达式口径，但表达式为空 |
| `RULE_EXPRESSION_REJECTED` | 口径表达式在受限求值器里被拒（判不出，不当齐备） |
| `RULE_EXPRESSION_RESULT_NOT_BOOL` | 口径表达式的结果不是布尔值 |
| `RULE_NOT_CONFIRMED` | 该口径为「经验推断 · 待院方确认」，不参与正式判定 |
| `RULE_NOT_ACTIVE` | 该规则不在生效期内 |
| `IDEMPOTENCY_KEY_INVALID` | 幂等键三段之一为空，或段内含分隔符 |
| `IDEMPOTENCY_KEY_MALFORMED` | 幂等键不是「case_key\|period\|rule_version」三段 |

### 有界多步判定链

- **触发条件**：判定链策略非法、步数用尽、单步超时或抛异常、要素结论与本链版本 / 病例键对不上
- **处理动作**：单步失败只降级该步、其余步照常；持续出现请把步骤账（data/steps_ledger.jsonl）报给产品维护方

| 错误码 | 含义 |
|---|---|
| `CHAIN_MAX_STEPS_EXCEEDED` | 步数上限用尽，剩余要素未判定 |
| `CHAIN_STEP_TIMEOUT` | 单步判定耗时超过上限，该步结论作废并降级 |
| `CHAIN_STEP_FAILED` | 单步判定抛异常，该步结论降级并继续其余步骤 |
| `CHAIN_OPERAND_LIMIT_EXCEEDED` | 本次判定链读取的病例事实条目数超过上限 |
| `CHAIN_ELEMENT_UNKNOWN` | 要素未注册检查器 |
| `CHAIN_ELEMENT_ORDER_INVALID` | 要素顺序含重复项或非五要素 |
| `CHAIN_RULE_VERSION_MISMATCH` | 要素结论的口径版本与本链口径版本不一致 |
| `CHAIN_CASE_KEY_MISMATCH` | 要素结论的病例主键与本链病例主键不一致 |
| `CHAIN_POLICY_INVALID` | 判定链策略参数非法 |

### 判定链本地状态落库

- **触发条件**：本地状态库路径非法 / 建表失败 / 写入失败 / 载荷格式非法
- **处理动作**：检查状态库目录权限与磁盘空间；确认后重跑本批

| 错误码 | 含义 |
|---|---|
| `CHAIN_STORE_PATH_INVALID` | 本地状态库路径非法 |
| `CHAIN_STORE_SCHEMA_FAILED` | 本地状态库建表失败 |
| `CHAIN_STORE_WRITE_FAILED` | 本地状态库写入失败 |
| `CHAIN_STORE_READ_FAILED` | 本地状态库读取失败 |
| `CHAIN_STORE_PAYLOAD_INVALID` | 存取的结论载荷格式非法 |

### 单飞并发与入站幂等

- **触发条件**：单飞键为空或不可哈希 / 等待前一条判定链超时 / 幂等键某段为空或含分隔符
- **处理动作**：同一条回报被重复投递时属正常：幂等键会去重；持续超时请报给产品维护方

| 错误码 | 含义 |
|---|---|
| `SINGLEFLIGHT_KEY_INVALID` | 单飞键为空或不可哈希 |
| `SINGLEFLIGHT_WAIT_TIMEOUT` | 等待前一条判定链完成超时 |
| `INGEST_IDEMPOTENCY_KEY_INVALID` | 入站幂等键的某一段为空或含分隔符 |

### 判定链 → 候选台账落库

- **触发条件**：判定链没有产出结论，或候选落库 / 上报意向登记失败
- **处理动作**：候选没落库等于没筛查出来，请把本批日志报给产品维护方

| 错误码 | 含义 |
|---|---|
| `PIPELINE_RESULT_MISSING` | 判定链没有产出结论，无法落候选 |
| `PIPELINE_SINK_FAILED` | 候选落库或上报意向登记失败 |

### 判定链回放与重投

- **触发条件**：步骤账里没有该病例 / 该口径版本的留痕，或重投缺少病例事实
- **处理动作**：回放只读；重投需带病例事实文件。查不到留痕请确认步骤账路径是否正确

| 错误码 | 含义 |
|---|---|
| `REPLAY_CASE_KEY_INVALID` | 病例主键不是脱敏形态（HMAC 派生 + 住院次数），无法回放 |
| `REPLAY_CASE_NOT_FOUND` | 步骤账里没有这条病例的任何留痕 |
| `REPLAY_RULE_VERSION_NOT_FOUND` | 步骤账里没有这条病例在该口径版本下的留痕 |
| `REPLAY_RECORD_MISSING` | 重投缺少病例事实，无法重跑判定链 |
| `REPLAY_RULE_VERSION_MISSING` | 重投缺少口径版本，无法定位是哪一版口径判的 |
| `REPLAY_RERUN_FAILED` | 重投判定链失败 |

### 步骤账（只增不改）

- **触发条件**：结论的病例主键 / 要素 / 结论值 / 依据条款号 / 来源清单 / 口径版本 / 耗时任一不合规
- **处理动作**：半条结论不落账；请把该条步骤报给产品维护方（步骤账是审计件，不允许补写）

| 错误码 | 含义 |
|---|---|
| `STEP_CASE_KEY_INVALID` | 病例主键不是脱敏形态（HMAC 派生 + 住院次数），拒绝落账 |
| `STEP_ELEMENT_INVALID` | 要素名不在五要素取值域内 |
| `STEP_VERDICT_INVALID` | 结论值不在四值取值域内 |
| `STEP_BASIS_REF_MISSING` | 缺少依据条款号，不落半条结论 |
| `STEP_SOURCE_VIEWS_MISSING` | 缺少来源清单，不落半条结论 |
| `STEP_RULE_VERSION_MISSING` | 缺少口径版本，无法定位是哪一版口径判的 |
| `STEP_DURATION_INVALID` | 耗时非法（不得为负） |
| `STEP_LEDGER_READ_FAILED` | 步骤账文件读不出（格式非法或编码异常） |

### 人工确认门状态机

- **触发条件**：状态或动作不在词表内、迁移非法、缺操作人 / 理由 / 回执，未经确认不得触发上报
- **处理动作**：确认与推进只由院感医师在界面上做；系统不自动推进，报错请按提示补齐操作人与理由

| 错误码 | 含义 |
|---|---|
| `CONFIRM_STATE_INVALID` | 状态取值不在七态词表内 |
| `CONFIRM_ACTION_UNKNOWN` | 动作名不在动作取值域内 |
| `CONFIRM_TRANSITION_ILLEGAL` | 非法状态迁移：该状态下的该动作不在迁移表内 |
| `CONFIRM_OPERATOR_REQUIRED` | 缺少操作人（唯一推进者是院感医师，系统不自动推进） |
| `CONFIRM_REASON_REQUIRED` | 缺少理由（驳回 / 退回 / 撤回都要写清理由） |
| `CONFIRM_MISSING_ELEMENTS_REQUIRED` | 退回补录必须带「需补哪些要素」 |
| `CONFIRM_SUPPLEMENTED_ELEMENTS_REQUIRED` | 补录后重新判定必须带「补齐了哪些要素」 |
| `CONFIRM_RETURN_ELEMENTS_UNRESOLVED` | 退回需补要素尚未补齐，不放行重新判定 |
| `CONFIRM_NO_PENDING_RETURN` | 当前没有待补录的退回记录，不能重新判定 |
| `CONFIRM_RECEIPT_REQUIRED` | 已上报必须有回执号为凭 |
| `CONFIRM_DETAIL_REQUIRED` | 写回失败必须留错误摘要 |
| `CONFIRM_CASE_KEY_INVALID` | 病例主键不是脱敏形态，拒绝落账 |
| `CONFIRM_RECORD_MISSING` | 台账里没有这条候选 |
| `CONFIRM_RECORD_EXISTS` | 这条候选已存在，不覆盖既有记录 |
| `CONFIRM_GATE_NOT_CONFIRMED` | 未经医师确认，不得触发上报（零外发） |
| `CONFIRM_REPORT_FAILED` | 写回失败：候选仍为已确认未上报，上报意向转待重投 |
| `CONFIRM_LEDGER_READ_FAILED` | 确认账读不出（格式非法或编码异常） |

### 幂等差异比对（漏报候选）

- **触发条件**：幂等键某段为空、台账行不可解析、候选级结论取值非法
- **处理动作**：比对口径错了会算错漏报率，请把台账文件与报错报给产品维护方

| 错误码 | 含义 |
|---|---|
| `RECONCILE_PERIOD_INVALID` | 监测月份（period）为空，不能算幂等键 |
| `RECONCILE_RULE_VERSION_INVALID` | 口径版本为空，不能算幂等键 |
| `RECONCILE_ITEM_INVALID` | 待比对条目缺病例主键或候选级结论 |
| `RECONCILE_VERDICT_INVALID` | 候选级结论取值不在结论四值内 |
| `RECONCILE_LEDGER_KEY_INVALID` | 已上报台账条目的幂等键格式非法 |
| `RECONCILE_LEDGER_ROW_INVALID` | 已上报台账文件的一行不可解析 |
| `RECONCILE_SINK_FAILED` | 漏报候选落库失败 |

### 漏报率与发病例次率复算

- **触发条件**：跨口径版本混算、分母（同期住院患者总数）取不到或非法、已上报记录没有回执号
- **处理动作**：复算不出来就不出数（宁可不出稿，也不要一个算错的百分比）；请按提示补齐分母或口径版本

| 错误码 | 含义 |
|---|---|
| `MIXED_RULE_VERSION` | 一次复算只用一个口径版本；跨版本混算已拒绝，不出数 |
| `METRICS_RULE_VERSION_MISSING` | 口径版本为空，不能复算 |
| `METRICS_PERIOD_INVALID` | 监测月份格式非法（应为 YYYY-MM） |
| `METRICS_RECORD_INVALID` | 记录缺病例主键或例次数非法 |
| `METRICS_STATUS_UNKNOWN` | 记录状态取值不在生命周期词表内 |
| `METRICS_RECEIPT_MISSING` | 状态为已上报但没有回执号（已上报以回执号为凭） |
| `METRICS_INPATIENT_TOTAL_MISSING` | 同期住院患者总数取不到（住院视图未取到） |
| `METRICS_INPATIENT_TOTAL_INVALID` | 同期住院患者总数非法（负数或非整数） |
| `METRICS_CENSUS_BASIS_UNKNOWN` | 住院患者总数的计数基准取值不在允许值域内 |

### 周报出稿与分区查询

- **触发条件**：周报必备字段缺失（R9）、监测月份或分区窗口非法、台账行非法、住院视图没覆盖该月
- **处理动作**：不出稿就是不出稿；请按提示补齐字段或换监测月份重出稿

| 错误码 | 含义 |
|---|---|
| `REPORT_FIELD_MISSING` | 上报字段缺失 |
| `REPORT_PERIOD_INVALID` | 监测月份格式非法 |
| `REPORT_WINDOW_INVALID` | 分区查询窗口非法（窗口月数须为正整数） |
| `REPORT_LEDGER_INVALID` | 候选台账行非法（不是合法 JSON 对象或缺病例主键） |
| `REPORT_CENSUS_MISSING` | 住院视图未覆盖该监测月份，同期住院患者总数取不到 |
| `REPORT_MIXED_RULE_VERSION` | 同一分区内的记录口径版本不一致，本月不复算 |
| `REPORT_STYLESHEET_MISSING` | 包内周报样式表缺失（src/infection_scan/report_tokens.css）；在源码树里跑 `python scripts/sync_tokens.py` 重新生成 |

### 科室 × 病原体聚集检测

- **触发条件**：跨版本混算、观测缺科室 / 病原体 / 观测日期、聚集口径（窗口 / 阈值）非法
- **处理动作**：聚集信号不是暴发结论；口径待院感科确认前不出正式信号

| 错误码 | 含义 |
|---|---|
| `CLUSTER_MIXED_RULE_VERSION` | 一次聚集检测只用一个口径版本；跨版本混算已拒绝，不出信号 |
| `CLUSTER_RULE_VERSION_MISSING` | 口径版本为空，不能做聚集检测 |
| `CLUSTER_PERIOD_INVALID` | 监测月份格式非法（应为 YYYY-MM） |
| `CLUSTER_OBSERVATION_INVALID` | 观测缺科室 / 病原体 / 状态越界 / 例次数非法 |
| `CLUSTER_OBSERVATION_DATE_MISSING` | 观测缺观测日期（聚集检测需要时间轴，不拿监测月份凑） |
| `CLUSTER_STATUS_UNKNOWN` | 观测状态取值不在生命周期词表内 |
| `CLUSTER_POLICY_INVALID` | 聚集口径非法（窗口天数或阈值非正） |
| `CLUSTER_LEDGER_INVALID` | 台账文件不可读（行号已点名） |

### 同期住院患者总数（分母）

- **触发条件**：计数基准取值非法、住院视图日期解析失败、住院视图未取到
- **处理动作**：分母取不到就不出率；请信息科确认住院视图可用

| 错误码 | 含义 |
|---|---|
| `CENSUS_BASIS_UNKNOWN` | 住院患者总数的计数基准取值不在允许值域内 |
| `CENSUS_DATE_INVALID` | 住院视图的日期无法解析，该行未计入分母 |
| `CENSUS_VIEW_UNAVAILABLE` | 住院视图未取到，同期住院患者总数无法统计 |

### SQLite 本地状态层

- **触发条件**：状态库路径非法 / 连接或写入失败 / 载荷格式非法 / 迁移失败 / 查无此记录
- **处理动作**：候选台账、确认账与回执台账都在这里；持续失败请把日志与磁盘状态报给产品维护方

| 错误码 | 含义 |
|---|---|
| `STORE_DB_PATH_INVALID` | 状态库路径非法 |
| `STORE_DB_CONNECT_FAILED` | 状态库连接失败 |
| `STORE_DB_OPEN_FAILED` | 状态库打开失败 |
| `STORE_WRITE_FAILED` | 状态库写入失败 |
| `STORE_READ_FAILED` | 状态库读取失败 |
| `STORE_CONSTRAINT_VIOLATION` | 违反状态库约束 |
| `STORE_PAYLOAD_INVALID` | 状态库载荷格式非法 |
| `STORE_PERIOD_INVALID` | 监测月份格式非法 |
| `STORE_CASE_KEY_INVALID` | 病例主键不是脱敏形态 |
| `STORE_STATUS_INVALID` | 状态值不在确认门词表内 |
| `STORE_MIGRATION_FAILED` | 状态库迁移失败 |
| `STORE_NOT_FOUND` | 状态库中查无此记录 |

### 状态库迁移

- **触发条件**：迁移脚本目录 / 文件缺失、文件名不合法、SQL 为空、迁移执行失败、已发迁移被改动
- **处理动作**：已发布的迁移不许改历史；请重新部署或联系产品维护方

| 错误码 | 含义 |
|---|---|
| `MIGRATION_DIR_MISSING` | 迁移脚本目录不存在 |
| `MIGRATION_FILE_MISSING` | 迁移脚本文件不存在 |
| `MIGRATION_FILENAME_INVALID` | 迁移脚本文件名不合法 |
| `MIGRATION_SQL_EMPTY` | 迁移脚本内容为空 |
| `MIGRATION_APPLY_FAILED` | 迁移执行失败 |
| `MIGRATION_CHECKSUM_MISMATCH` | 已执行的迁移脚本被改动过 |
| `MIGRATION_TABLE_FAILED` | 版本登记表建表失败 |

### 口径升版影响分析

- **触发条件**：新旧口径版本相同、受影响候选缺病例事实、落库时缺操作人或落点
- **处理动作**：影响分析默认只算不落库；落库须记录操作人

| 错误码 | 含义 |
|---|---|
| `IMPACT_DIFF_VERSION_SAME` | 新旧口径版本相同，算不出升版影响 |
| `IMPACT_COMMIT_OPERATOR_REQUIRED` | 落库影响分析结果必须记录操作人 |
| `IMPACT_SINK_MISSING` | 落库模式必须给出台账落点 |
| `IMPACT_RECORD_MISSING` | 受影响候选缺少病例事实，无法按新口径重算 |
| `IMPACT_RECOMPUTE_FAILED` | 按新口径重算失败 |
| `IMPACT_SPEC_INVALID` | 口径规则表规格文件不合法 |

## 三、维护约定

| 约定 | 说明 |
|---|---|
| 码不复用 | 一个码只表示一件事；含义变了就**加新码**，不要改老码的含义（老码可能被院方记在本子上） |
| 动作要可执行 | 每条都要给院方当场能做的一步；写不出动作的码，多半说明这条失败还没想清楚 |
| 判不出也给码 | 证据不足、来源不可区分、口径未声明 —— 一律给码，不静默落成「齐备」 |
| 加码的流程 | 在对应模块加错误码 → 在 `error_codes.py` 的 `_OPS_CURATED` 补「含义 / 触发条件」（处理动作优先复用该模块的 `HINTS`）→ 重跑 `python scripts/gen_error_codes_doc.py` |
| 口径与判定层 | 各模块自己的 `*_ERROR_CODES` 字典写「含义」；`error_codes.py` 的 `_JUDGMENT_GROUPS` 写分组级的触发条件与处理动作 |

