# 出站写回（上报院感监测系统）

> 对应模块：`src/infection_scan/outbound/`（任务 id 14）
> 字段契约真源：`src/infection_scan/outbound/field_contract.json`
> 协议：`POST {INFECTION_REPORT_BASE_URL}/api/v1/infection-cases`

## 一句话

**只有医师确认过的候选才发得出去**；发出去的报文逐字段对齐上报字段契约，
带幂等键与 Bearer 凭据，**拿不到回执号就不算已上报**。

## 请求长什么样

```
POST /api/v1/infection-cases HTTP/1.1
Authorization: Bearer {INFECTION_REPORT_TOKEN}
Idempotency-Key: {case_key}|{period}|{rule_version}
Content-Type: application/json
```

body 的 25 个字段（附录 A.2 最小数据量）按契约固定顺序排列，因此
**同一份确认动作重放一次，报文逐字节相同**（`tests/test_replay_writeback.py`）。

| 字段 | 依据 | 说明 |
|---|---|---|
| `monitor_month` / `inpatient_no` / `inpatient_times` | A.2.1 / 病例主键 | 监测月份与住院号由院内视图给；`case_key` 是 HMAC 派生物，不可反解，写回时须回原始住院号 |
| `dept_code` / `dept_name` / `bed_no` | A.2.1 | 床号按院内脱敏口径取（默认 `omit` 不带） |
| `sex` / `age` / `admission_date` / `discharge_date` / `inpatient_days` / `cost_total` | A.2.1 | 基本情况 |
| `diagnosis` / `disease_outcome` / `incision_type` | A.2.1 | 疾病转归 5 值、切口类型 4 值 |
| `infection_date` / `infection_diagnosis` / `infection_relation` / `risk_factors` | A.2.2 | 关系 4 值、风险因素 ⊆ 9 值 |
| `culture_specimen` / `culture_send_date` / `pathogen_name` / `susceptibility_result` | A.2.2 | 病原学四项 |
| `antibiotic_usage` | §6.3.5 | 抗菌药物使用情况（药名 / 起止 / 状态） |
| `temperature_record` | §6.3.5 | 体温记录（**经验推断 · 待院方确认**） |

**不随报文带出的**：`patient_name`（姓名，可识别明细 —— 产出件脱敏纪律，
院感监测系统侧按住院号回填）、WS 670 扩展字段（**正文不在 `domain/` 资产层**，
字段名待院方核版本号后补齐，**严禁臆造**）。

## 三道闸门（都在发请求**之前**）

| 闸门 | 触发条件 | 错误码 | 出站请求数 |
|---|---|---|---|
| 凭据 | `INFECTION_REPORT_BASE_URL` / `INFECTION_REPORT_TOKEN` 缺失 | `REPORT_CREDENTIAL_MISSING` | 0（**不落到任何默认地址**） |
| 状态 | 候选不是 `confirmed` | `REPORT_STATUS_NOT_CONFIRMED` | 0 |
| 字段 | 必填缺项 / 类型不对 / 取值越界 / 来源不可判定 | `REPORT_FIELD_MISSING` / `REPORT_FIELD_TYPE_INVALID` / `REPORT_FIELD_ENUM_OUT_OF_DOMAIN` / `REPORT_FIELD_UNDETERMINED` | 0 |

> 「来源不可判定」与「取到了但为空」是两回事：风险因素分不清「无」与「未记录」时
> **拒绝写回**（`REPORT_FIELD_UNDETERMINED`），不按「无」采信。

## 失败分类（`retryable` 标记）

| 情形 | 错误码 | 可重试 |
|---|---|---|
| token 过期 / 无权限（401 / 403） | `REPORT_TOKEN_EXPIRED` | ✗（重试只会拿到同样的错误） |
| 被限流（429） | `REPORT_RATE_LIMITED` | ✓ |
| 服务端 5xx | `REPORT_SERVER_ERROR` | ✓ |
| 请求超时 | `REPORT_TIMEOUT` | ✓ |
| 连不上 | `REPORT_UNREACHABLE` | ✓ |
| 其他 4xx | `REPORT_BAD_STATUS` | ✗ |
| 响应体不是 JSON / 结构不符 | `REPORT_BAD_RESPONSE` | ✗ |
| 响应里没有 `receipt_no` | `REPORT_RECEIPT_MISSING` | ✗ |

退避重试循环（指数退避 ≤2 次 → `pending` + 界面告警）见下一节。

## 失败恢复：指数退避 → `pending` → 顶部告警（任务 id 41）

> 对应模块：`src/infection_scan/outbound/retry.py` + `store.py` 的 `reports` 回执表

### 三条纪律

1. **该重试的才重试**：超时 / 5xx / 429 走指数退避；401 / 403 与 4xx
   **一次都不试**（重试只会拿到同样的错，还白占对端配额）；
2. **失败不静默改数据**：重试用尽后**候选仍是 `confirmed`**（它仍是漏报率
   分子里的一条：已确认但没报出去，正是漏报率要抓的），转 `pending` 的是
   **上报意向**与**回执行**；
3. **对端业务错误码原样留档**：对端回什么码就记什么码（`peer_error_code`），
   本地稳定错误码另记一栏，**不把对端的码翻译掉**（院方要拿原码找厂商追查）。

### 退避序列

```
delay(n) = min( base_delay_s × exponential_base^(n-1) × (1 + jitter × random()), max_delay_s )
```

默认 `base_delay_s=0.5` / `exponential_base=2` / `jitter=开` / `max_delay_s=30`
→ 典型序列 `0.5s → 1s`。全部走环境变量（见 `.env.example`），代码里不写死值。

### 稳定错误码

| 错误码 | 含义 | 重试 |
|---|---|---|
| `OUTBOUND_RETRY_EXHAUSTED` | 退避重试用尽 → 转 `pending`、进顶部告警区 | — |
| `OUTBOUND_NOT_RETRYABLE` | 业务错误，重试无意义 | ✗ |
| `OUTBOUND_PEER_ERROR` | 对端回了业务错误码（原码另存 `peer_error_code`） | ✗ |
| `OUTBOUND_POLICY_INVALID` | 重试策略配置非法 | — |

### 回执台账（`reports` 表）

写回之前先登记一行（同幂等键**只留一条**：唯一索引 + 写前检查双保险），
成功补回执号与上报时刻，失败补错误码 / 对端原码 / 重试次数 / 退避序列。

| 列 | 含义 |
|---|---|
| `receipt` | 回执号（**「已上报」的凭**；没有它就不算报出去） |
| `reported_at` | 上报时刻（拿到回执号的那一瞬间） |
| `request_summary` | 请求体摘要：字段名 + 字段数 + 报文 sha256（**不含明文**） |
| `response_summary` | 响应体摘要：HTTP 状态 + 对端错误码 |
| `error_code` | 本地稳定错误码 |
| `peer_error_code` | 对端业务错误码（原样留档） |
| `attempts` | **累计**尝试次数（同幂等键重投时往上加） |
| `retry_delays` | 退避序列（逗号分隔的秒数） |

### 顶部告警区

写回失败没报出去的候选出现在界面**顶部告警区**（`GET /api/alerts`）：
每条带**色**（`severity`）+ **图标**（本地 Lucide 精灵）+ **文字**
（错误码 + 建议动作）—— **颜色不单独承载信息**。
已上报成功的候选不进告警区。

### 重投

告警文案里那句「在候选列表里对这条执行『重投』」要**兑现** ——
`POST /api/candidates/{case_key}/retry` 就是那个动作：

| 场景 | 行为 |
|------|------|
| 回执台账里那一行还没拿到回执号（`receipt = ''`，状态 `pending` / `failed`） | 走**同一条**写回主路径：退避重试 / 幂等键 / 回执台账全部复用 |
| 重投成功 | 把**原来那一行**补上回执号与上报时刻（**不新增行**），候选转 `reported`，告警区不再响 |
| 重投仍失败 | 候选**仍是 `confirmed`**（不静默改数据），回执行留 `failed`，告警继续挂着 |
| 没有待重投的对象（还没上报过 / 已报成功） | **409** `OUTBOUND_NOTHING_TO_RETRY`，出站请求数 0 |

重投与首次上报共用同一个幂等键，因此**同幂等键重投不产生第二条上报记录**
（唯一索引 + 写前检查双保险）。

## 幂等

* 键 = `case_key|period|rule_version`（唯一真源 `checkers/rule_table.idempotency_key`）；
* 口径升版 → 键换新 → 同一病例在新口径下重新出候选，**不会被当成「上次报过了」**；
* 重放同一份确认动作 → 键不变、报文不变 → 对端应返回同一个回执号。

## 怎么用

```python
from infection_scan.config import Config
from infection_scan.outbound.client import ReportClient, make_reporter, report_case_from_rows

client = ReportClient.from_config(Config.from_env())
reporter = make_reporter(client, lambda candidate: report_case_from_rows(
    period=candidate.period,
    base_row=cases_base_view_row,   # 住院号 / 性别 / 年龄 / 床号 / 费用 …
    facts=culture_facts,             # 标本 / 病原体 / 药敏 / 诊断 / 用药 / 体温 …
))
receipt = gate.submit(case_key, reporter)   # 确认门 → 出站 → 回执号
```

## 自检

```bash
python3 -m pytest tests/test_outbound_contract.py tests/test_replay_writeback.py -q
python3 -m pytest tests/test_outbound_retry.py tests/test_pending_alert.py tests/test_retry_endpoint.py -q
```

出站侧的本地协议替身在 `tests/fixtures/stub_report_server.py`：真 HTTP、真 Bearer
头、真幂等键（同一个键回同一个回执号），替身**只出现在 tests/ 数据层**。
