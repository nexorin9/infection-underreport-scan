# 漏报候选的幂等差异比对（`diff/reconcile.py`）

> 这一层是本产品的主价值所在：判定链判的是「这条病例的监测最小数据量齐不齐」，
> 而**漏不漏报**要跟**本院已上报台账**对账才知道 —— 有病原学回报、没上报，
> 就是漏报候选。

## 1. 它接在哪条主路径上

```
检验科 xlsx / LIS·HIS 只读视图 / 集成平台 REST·HL7
        │
        ▼  ingest/ 三路 → 同一个 CaseRecord
   判定链 chain/  五要素 → 候选级结论（带依据条款号 + 来源视图 + 耗时）
        │
        ▼  diff/reconcile.py  ← 本层：与已上报台账按幂等键差异比对
   漏报候选（带要素级证据）+ 科室感染谱 → 人工确认门 → 上报写回
```

本层**不重算判定**。它复用判定链产出的候选级结论（`checkers/summary.py` 的
`CandidateSummary`），只做两件事：

1. **比对**：这条病例在当前口径下报过没有？
2. **归并成候选**：把同一病例的多个标本行归成一条带证据的候选。

## 2. 幂等键：口径版本必须进键

幂等键 = `case_key|period|rule_version`（真源在 `checkers/rule_table.py` 的
`idempotency_key()`）。三段任一为空、或段内含 `|` → 报稳定错误码
`IDEMPOTENCY_KEY_INVALID`，**不静默拼一个坏键**。

| 台账里存着的键 | 当前口径 | 比对结果 |
|---|---|---|
| `case\|2026-02\|v2` | `v2` | **命中** → 已上报 → 不产候选 |
| `case\|2026-02\|v2` | `v3` | **不命中** → 重新产候选，标注「口径变更后重筛」 |
| `case\|2026-01\|v2` | `v2`，period=2026-02 | **不命中** → 产候选（不同监测月份） |

**不做宽松匹配**：若按「同病例同月份就算报过」匹配，口径一升版就再也不产候选
—— 升版等于白升。精确匹配由 `find_matching_idempotency_key()` 实现，本层直接
复用，不另写一套。

口径升版后哪些历史候选会跟着变，是另一件事 —— 走 `checkers/impact.py` 的规则
差集影响分析（任务 id 31），本层只负责「当前口径下这条报过没有」。

## 3. 四条硬纪律

### 3.1 已上报的不重复产出候选

台账精确命中当前口径版本的幂等键 → 该病例**跳过**，记进
`ReconcileResult.already_reported`。台账为空或未命中 → 产候选。

### 3.2 口径变更后重筛

台账里有同 `(case_key, period)` 但**别的**口径版本 → 产候选，并置
`rescreened=True`、记 `previous_rule_versions`、`detail` 里写明「口径变更后重筛
（台账里按 v2 报过）」。

### 3.3 冲突优先于缺失：一条候选只挂一个标签

候选结论按判定链的归并口径合并（冲突 > 缺失 > 不可判定 > 齐备），**证据只取
与归并结论同值的那几条**：

| 归并结论 | `missing_elements` | `conflict_items` | 标签 |
|---|---|---|---|
| `conflict` | **空**（不叠加缺失标签） | 非空 | `conflict` |
| `missing` | 非空 | 空 | `missing` |
| `undetermined` | 可含（如体温采样时点缺口） | 空 | `undetermined` |
| `complete` | 空 | 空 | `complete` |

一条候选挂两个标签，「漏报候选数」与「待补录数」各算一遍，同一例被数两次。
冲突明细与缺失清单仍分别留在证据字段里 —— **不丢信息**，只是标签只有一个。
依据：WS/T 312—2023 附录 A.3.5（来源不一致时须先确定以哪张表为准）。

### 3.4 候选去重：多标本同病例只计一次

同一次住院可能送检多个标本（痰液 + 血培养）。去重分两层：

* **病例级**：同 `(case_key, period, rule_version)` 归成**一条**候选，多标本以
  `specimen_rows` 并列（界面一行一个标本，候选级只计一次）。
* **标本级**：同一 `(case_key, specimen_no, pathogen_name)` 重复投递 → 就地去重，
  重复的标本号记进 `duplicate_specimens` / `ReconcileResult.duplicates_dropped`。
  同一标本**不同病原体**是多病原体标本，不是重复，照样各占一行。

## 4. 候选必带证据

每条候选随结论一起落库的证据字段（界面点回用）：

| 字段 | 回答的问题 | 取值来源 |
|---|---|---|
| `missing_elements` | 缺哪个要素 | 候选级结论的 `expected_missing_elements` |
| `conflict_items` | 跟哪条口径冲突 | 候选级结论的 `conflict_detail` |
| `basis_ref` | 依据 WS/T 312 哪一节 | 归并胜出那条结论的 `basis_ref`（含口径版本） |
| `source_views` | 读了哪几张表 | 各标本行来源清单合并去重（顺序稳定） |
| `specimen_rows[]` | 这条候选由哪几个标本支撑 | 每个标本一行的结论 + 依据 + 来源 |

产出件**不含**姓名 / 床号 / 身份证 / 原始住院号（病例主键是 HMAC 派生串）。

## 5. 已上报台账从哪来

* **首次对账**：院感科从院感监测系统导出「已上报清单」，按 JSONL 导入 ——
  `load_reported_ledger(path)`，每行至少一个 `idempotency_key`，可选
  `receipt` / `reported_at` / `dept_code`。某行不可解析 → 报
  `RECONCILE_LEDGER_ROW_INVALID` 并**点名行号**，**不静默跳过**（跳一行就可能
  漏掉一条已上报记录，漏报率立刻偏了）。
* **日常运行**：台账由本产品的上报写回层维护（任务 id 41 的回执台账）。本层
  只依赖 `ReportedLedger` 协议（`entries` / `keys` / `find` /
  `versions_for`），换实现不改比对逻辑。

内存实现 `InMemoryReportedLedger` 对重复幂等键**不抛错**（院内一批回报里一条
重复不该让整批崩掉），但把重复的键逐个记进 `duplicate_keys` 留痕。

## 6. 落库

`save_candidates(store, result)` 把候选落进候选表，幂等键用**上报口径**的三段
`case_key|period|rule_version`。候选表上的唯一索引兜底：同一病例同一监测月份
同一口径版本只可能有一条候选，重复投递 / 重复比对都不会多出一条。

> 落库层的表结构与迁移由任务 id 39 统一收口；本层只依赖「候选落点」协议
> （有 `save_candidate(...)` 即可），不绑定具体表。

## 7. 与源产品的对应关系

| 源产品（`smolagents`） | 本轮 |
|---|---|
| `agents.py:405-413` `_validate_tools_and_managed_agents()` —— 登记工具时**拒绝重名**，并把重复的名字**逐个点名**报出来 | **保留（改写对象）**：候选登记前按幂等键做差异比对，重复投递只落一条候选，重复的幂等键逐个点名记进 `duplicate_keys` |
| 源产品遇重复名直接**抛错**（整个 agent 起不来） | **有意改写**：院内一批回报里有一条重复，不该让整批崩掉 —— 本轮是**去重后继续**，重复项记名留痕 |
| 源产品**无**「与已上报台账比对」的能力（它的 `final_answer` 是给模型看的自然语言答案） | **新建**：这是院内场景才有的问题 —— 漏报与否取决于本院报过什么 |

对照测试见 `tests/test_reconcile.py::Test与源产品对照`：共享语义（重复项逐个
点名）逐条一致，差异项（源抛错 / 本轮去重后继续）单列不混进一致。

## 8. 稳定错误码

| 错误码 | 含义 |
|---|---|
| `RECONCILE_PERIOD_INVALID` | 监测月份为空，算不出幂等键 |
| `RECONCILE_RULE_VERSION_INVALID` | 口径版本为空，算不出幂等键 |
| `RECONCILE_ITEM_INVALID` | 待比对条目缺病例主键 |
| `RECONCILE_VERDICT_INVALID` | 候选级结论取值不在结论四值内 |
| `RECONCILE_LEDGER_KEY_INVALID` | 已上报台账条目的幂等键格式非法 |
| `RECONCILE_LEDGER_ROW_INVALID` | 已上报台账文件的一行不可解析（点名行号） |
| `RECONCILE_SINK_FAILED` | 漏报候选落库失败（**不静默丢候选**） |

上游的幂等键错误码（`IDEMPOTENCY_KEY_INVALID` / `IDEMPOTENCY_KEY_MALFORMED`）
由 `checkers/rule_table.py` 抛出，本层不重复定义。
