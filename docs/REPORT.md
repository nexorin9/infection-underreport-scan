# 周报层（`diff/report.py`）

> 院感科每周交出去的那份东西，在这里成型。**周报上的每个数都必须能按公式复算出来**，
> 缺必备字段就不出稿。

## 1. 这一层解决什么问题

判定链（`chain/`）判的是「这条病例的监测最小数据量齐不齐」；差异比对
（`diff/reconcile.py`）判的是「这一批里哪些还没报」；复算（`diff/metrics.py`）
算出漏报率与发病(例次)率。但院感科每周要交出去的是**一份周报**：

- 漏报率与发病例次率（**复算层算出来的，本层不另算一套**）；
- 已确认例次数 / 已上报例次数；
- 科室感染谱（哪个科室、哪些病原体、负担多重）；
- 逐例回放入口（这一例当时是怎么判的、依据哪一条款）。

本层做三件前面没做的事：**拼装**（把上面这些合成一份稿）、**闸门**
（R9 必备字段缺任一 → 不出稿）、**分区查询**（一次拉取覆盖连续 12 个月）。

## 2. R9 · 周报必备字段（WS/T 312—2023 §5.6）

标准 §5.6（漏报率调查所在章的章前条款）要求「医院应使用漏报率指标来评估
医院感染发病率监测的质量」。院内的落法写进口径条目
`RULE_R9_WEEKLY_REPORT_FIELDS`（`checkers/rule_spec.py`）：

| 规则 | 依据 | 判定算子 |
|---|---|---|
| R9 周报必备字段 | WS/T 312—2023 §5.6 | 周报必备**漏报率** + **已确认例次数**；缺任一项 → `REPORT_FIELD_MISSING`，**不出稿** |

**为什么缺了就不出**：缺漏报率的周报会被当成「本期没有漏报」—— 那比不出稿
更坏。`WeeklyReport.validate_required_fields()` 是出稿前的最后一道闸门。

**与 R25 的分工**：R25（§6.2.2）管漏报率**怎么算**（分子分母只取已确认记录）；
R9 管周报**必须报这个数**。改一个不必改另一个。

## 3. 分区查询：连续 12 个月，按 (年, 月) 排序

台账按**监测月份**分区。查询按**连续 12 个月**的窗口取（跨年也取满 12 个月：
`2025-12` → `2026-11`）。

**排序按 `(年, 月)`，不按字符串月份**。理由很实在：字符串排序在月份不补零时
会把 `2026-9` 排到 `2026-10` **前面**（`"2026-9" > "2026-10"`），周报的月份
顺序一错，漏报率的趋势就读反了。`period_sort_key()` 是唯一的排序入口。

**空月份也占一格**：周报上要能看出「这个月没有已确认病例」，少一格会让人
以为漏了。

### 各月按各自当时的口径版本复算

口径升版后，跨年窗口里前后两个月的记录可能带不同口径版本。本层**不把两版
混着算**（混算 → 复算层拒绝，`MIXED_RULE_VERSION`）：

- 每个分区用**该分区记录自己的口径版本**复算；
- 同一分区内版本不一致 → 该分区标 `mixed_rule_version` +「本月不复算」，
  **不猜、不静默挑一版用**；
- 本期（周报主段）记录版本混用 → 复算层直接拒绝，**整份周报不出**。

## 4. 字段清单

| 字段 | 含义 | 来源 |
|---|---|---|
| `period` / `period_start` / `period_end` | 监测区间（监测月份 + 首末日） | 本层 |
| `rule_version` | 所用口径版本 | 复算层 |
| `underreport_rate` | 漏报率（§6.2.2） | 复算层（**本层不重算**） |
| `incidence_rate` | 发病(例次)率（附录 A.4.1） | 复算层 |
| `confirmed_case_count` / `confirmed_episode_count` | 已确认感染病例数 / 例次数 | 复算层 |
| `reported_case_count` / `reported_episode_count` | 已上报病例数 / 例次数 | 本层 |
| `unconfirmed_count` | 未确认候选数（**不进分母**） | 复算层 |
| `dept_spectrum` | 科室感染谱（科室 × 病原体分布） | 本层 |
| `case_rows` | 逐例回放入口（`case_key` + 可复制命令） | 本层 |
| `partitions` | 12 个月分区（各月记录数 / 例次数 / 两个比率） | 本层 |
| `census_basis` / `census_source` | 分母的计数基准与来源视图 | 住院视图统计 |

**分母为 0 → 写「不适用」，不写 0**。0% 与「本期没有已确认病例」在周报上是
两件完全不同的事。取不到分母时同理（`status=undetermined_rate` + 明确文案）。

## 5. 逐例回放入口

周报里每个已确认例次带 `case_key` 与一条可复制的命令：

```bash
python3 -m infection_scan.cli replay --case-key 0002a1b2c3d4e5f6202602#1
```

回放走任务 id 11 的回放链路（只读：不写台账、不改候选状态、不触发上报）。

**不暴露姓名 / 床号 / 身份证** —— `case_key` 是 HMAC 派生的。

**与源产品的对应**：源产品（`smolagents`）的 `AgentMemory` 提供
`get_succinct_steps()`（结构化步骤导出）与 `replay()`（只读回放），`ActionStep.dict()`
里每步都带 `timing`。源产品**没有**周报 / 指标复算 / 按月份分区这三件事。本层
把源侧的「步骤结构化导出 + 只读回放」改写成**周报里的逐例回放入口**（周报不塞
步骤全文，只给入口与键）。

## 6. 命令

```bash
# 出周报（终端可读 + Markdown / CSV / HTML 三份产物）
python3 -m infection_scan.cli report \
    --records tests/fixtures/台账样例_12个月.jsonl \
    --period 2026-02 --rule-version v2 \
    --census tests/fixtures/住院患者数样例_12个月.json \
    --window-start 2025-12 \
    --out out/weekly-report-2026-02.md

# 机读输出
python3 -m infection_scan.cli report --records <台账.jsonl> --period 2026-02 \
    --census-from-view --json
```

| 参数 | 含义 |
|---|---|
| `--records` | 候选台账 JSONL（每行一条监测记录） |
| `--period` | 本期监测月份（`YYYY-MM`） |
| `--rule-version` | 口径版本（默认取当前口径版本） |
| `--census` / `--census-from-view` | 住院患者总数来源（分母**绝不**从候选表反推） |
| `--window-months` / `--window-start` | 分区窗口（默认 12 个月，起点默认本期） |
| `--out` / `--csv-out` / `--html-out` | 三份产物落盘路径 |
| `--json` | 机读输出 |

退出码：`0` 正常；`2` 输入或复算失败（错误信息带稳定错误码）。

## 7. 稳定错误码

| 错误码 | 含义 |
|---|---|
| `REPORT_FIELD_MISSING` | 周报必备字段缺失（R9：漏报率 + 已确认例次数），**不出稿** |
| `REPORT_PERIOD_INVALID` | 监测月份格式非法（应为 `YYYY-MM`） |
| `REPORT_WINDOW_INVALID` | 分区查询窗口非法（窗口月数须为正整数） |
| `REPORT_LEDGER_INVALID` | 候选台账行非法（不是合法 JSON 对象或缺病例主键） |
| `REPORT_CENSUS_MISSING` | 住院视图未覆盖该监测月份，同期住院患者总数取不到 |
| `REPORT_MIXED_RULE_VERSION` | 同一分区内的记录口径版本不一致，本月不复算 |

复算层自己的错误码（`MIXED_RULE_VERSION` / `METRICS_*`）照原样透出，本层
**不兜底、不换算**。

## 8. 台账行格式

每行一个 JSON 对象；缺字段按「空」处理（不猜）：

```json
{"case_key": "0002a1b2c3d4e5f6202602#1", "period": "2026-02", "rule_version": "v2",
 "status": "reported", "episode_count": 1, "receipt": "上报回执-2026-02-02",
 "dept_code": "0503", "dept_name": "血液科", "pathogen_names": ["肺炎克雷伯菌"]}
```

| 字段 | 必填 | 说明 |
|---|---|---|
| `case_key` | ✔ | 病例主键（HMAC 派生，不含姓名 / 床号 / 身份证） |
| `period` | ✔ | 监测月份（`YYYY-MM`；不补零的 `YYYY-M` 会被归一，不会静默掉出分母） |
| `rule_version` | ✔ | 这条结论是按哪版口径判的 |
| `status` | ✔ | 生命周期状态（`draft` / `confirmed` / `reported` / …） |
| `episode_count` | | 例次数（默认 1） |
| `receipt` | | 回执号（`reported` 时必填） |
| `dept_code` / `dept_name` | | 科室（周报的科室感染谱按它归并） |
| `pathogen_names` | | 病原体（列表或分号分隔字符串都认） |

## 9. 验收

```bash
python3 -m pytest tests/test_report.py -q
```

覆盖：R9 闸门（缺漏报率 / 缺已确认例次数 / 无台账 → 不出稿）、按公式复算对拍、
未确认候选不进分母、分母为 0 → 不适用、12 个月分区顺序与条数、跨年边界、
排序不靠字符串、分区各自口径版本与混版本不复算、逐例回放入口、科室感染谱、
Markdown / HTML / CSV 渲染、产出件脱敏、CLI 端到端（Markdown / JSON / 失败
退出码 2）、≥200 例已确认记录规模验收、两次出稿逐位相等。
