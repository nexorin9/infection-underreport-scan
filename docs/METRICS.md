# 复算层：漏报率（§6.2.2）与发病(例次)率（附录 A.4.1）

> 模块：`src/infection_scan/diff/metrics.py`（口径与算子）＋
> `src/infection_scan/ingest/census.py`（住院患者总数分母）
> 运维入口：`scripts/eval_metrics.py`
> 测试：`tests/test_metrics.py`、`tests/test_census.py`

周报上那两个百分比**必须能按公式复算出来** —— 不是另外算的数。这一层就是
把「已确认的记录」按标准公式算成两个比率，并把算的过程写清楚（分子、分母、
依据条款号、口径版本、统计区间）。

---

## 1. 两个公式（标准原文）

| 指标 | 依据 | 公式 |
|---|---|---|
| 漏报率 | WS/T 312—2023 §6.2.2 | （指定时间段内实际发生医院感染病例数 − 同期报告的医院感染病例数）/ 同期实际发生医院感染病例总数 × 100% |
| 医院感染发病(例次)率 | WS/T 312—2023 附录 A.4.1 | （指定时间段内医院感染新发病例(例次)数）/ 同期住院患者总数 × 100% |

## 2. 分子分母只取已确认记录

院内的「实际发生医院感染病例」= **医师已确认**的感染病例。候选台账里的状态
词表（与确认门状态机同一套，见 `diff/metrics.py` 的 `LIFECYCLE_STATUSES`）：

| 状态 | 含义 | 进漏报率分子分母？ | 进发病例次率分子？ |
|---|---|---|---|
| `confirmed` | 医师已确认是感染病例，尚未上报 | ✔ | ✔ |
| `reported` | 已上报（**以回执号为凭**） | ✔（不计分子） | ✔ |
| `draft` | 候选草稿，医师还没看过 | ✖ | ✖ |
| `returned` | 退回补录（带「需补哪些要素」） | ✖ | ✖ |
| `rejected` | 医师驳回（不是感染病例） | ✖ | ✖ |
| `withdrawn` | 撤回（保留原记录） | ✖ | ✖ |
| `pending` | 上报意向的状态（写回失败待重投），**不是候选的状态** | ✖ | ✖ |

> **为什么 `pending` 不计入**：候选在写入失败那一刻的状态仍是 `confirmed`
> —— 已确认但尚未上报，正是漏报率分子要抓的那一类。写回失败属于**上报意向**
> （`chain_report_intent`）的状态，不是候选台账的状态。

**同一病例只计一例**：多标本（痰液 + 血培养）、确认后又上报，都是同一例，
病例主键去重后再计数。

## 3. 分母为 0 → 「不适用」，不是 0

本期一条已确认病例都没有时，漏报率的分母是 0 —— **分母为零的百分比没有
意义**。本层返回：

```
status = "undetermined_rate"   # 而不是 value = 0
value  = None
note   = "本期无已确认病例，漏报率不适用"
```

周报上「0%」与「不适用」是两件完全不同的事：前者说「报了但没报全」，后者说
「本期没有可算的病例」。

## 4. 一次复算只用一个口径版本

口径升版会改变「哪些要素算齐备」，也就改变「哪些病例算已确认」——
把两版的记录混在一起算，分子分母来自不同口径，数字没有意义。

```python
compute_underreport_rate(records, period="2026-02", rule_version="v2")
# 记录里有按 v3 判的结论 → MetricsError(code="MIXED_RULE_VERSION")，不出数
```

## 5. 发病例次率的分母只来自住院视图

分母是「同期住院患者总数」，只能从**只读病例基础视图**按监测月份统计
（`ingest/census.py`）。**从候选表反推是错的**：候选表里只有感染病例，把它当
分母等于把分母缩成感染面，算出来的率恒等于 100%。

住院视图不可用（连不上 / 权限不足 / 字段改名 / 超时 / 客户端编码不是 UTF-8）时
→ 报 `CENSUS_VIEW_UNAVAILABLE`（消息里带底层稳定错误码），**不拿候选表反推一个
数字凑分母**。

### 计数基准是院内细则（口径条目 R27）

标准只写「同期住院患者总数」，**没规定**按入院日期落月还是出院日期落月、也没
规定按患者数还是住院人次。本轮默认：

* 落月基准 = **入院日期**（`CENSUS_BASIS_ADMISSION`），备选 `CENSUS_BASIS_DISCHARGE`；
* 统计对象 = **患者数**（住院号在监测月份内去重）。

这条标「经验推断 · 待院方确认」（`RULE_R27_INPATIENT_CENSUS`，`confirmed=False`），
院方确认后把 `confirmed` 改成 `True` 并升一次口径版本即可。

## 6. 报告里显式标注什么

每个比率都带齐四样东西（`RateResult`）：

| 字段 | 例值 | 用途 |
|---|---|---|
| `basis_ref` | `WS/T 312—2023 §6.2.2` | 依据条款号（周报上标在数字旁边） |
| `rule_id` | `R25-UNDERREPORT-RATE` | 口径规则条目（可被口径变更影响分析看见） |
| `rule_version` | `v2` | 本次复算所用的口径版本 |
| `period` | `2026-02` | 统计区间 |
| `note` | `（已确认感染病例数 4 − 已报告数 2）/ 已确认感染病例总数 4 × 100；未确认候选 6 条不进分母` | 分子分母各是多少，一眼可核 |

## 7. 运维入口

```bash
# 从导出的候选台账 + 住院患者数 JSON 复算
python scripts/eval_metrics.py \
    --records 台账.jsonl --period 2026-02 \
    --census 住院患者数.json --out reports/metrics.json

# 分母直接取只读病例基础视图（凭据从环境变量读）
python scripts/eval_metrics.py \
    --records 台账.jsonl --period 2026-02 --census-from-view
```

台账 JSONL 每行至少含 `case_key` / `period` / `rule_version` / `status`，
可选 `episode_count`（例次数，默认 1）与 `receipt`（回执号，`status=reported`
时必填）。退出码：`0` 正常；`2` 输入或复算失败（错误信息带稳定错误码）。

仓库内的可复现样例（清洁批 60 例 → 台账样例 + 住院患者数样例）：

```bash
python scripts/eval_metrics.py \
    --records tests/fixtures/台账样例_候选状态.jsonl --period 2026-02 \
    --census tests/fixtures/住院患者数样例.json
# → 漏报率：50.00%（§6.2.2 / v2 / 2026-02）；未确认候选 6 条不进分母
# → 医院感染发病(例次)率：28.57%（附录 A.4.1 / v2 / 2026-02）；分母 7 人
```

## 8. 错误码

| 错误码 | 什么时候 |
|---|---|
| `MIXED_RULE_VERSION` | 一次复算里出现两版口径 → 拒绝，不出数 |
| `METRICS_RULE_VERSION_MISSING` | 口径版本为空 |
| `METRICS_PERIOD_INVALID` | 监测月份不是 `YYYY-MM` |
| `METRICS_RECORD_INVALID` | 记录缺病例主键 / 例次数非法 |
| `METRICS_STATUS_UNKNOWN` | 状态取值不在生命周期词表内 |
| `METRICS_RECEIPT_MISSING` | 状态为已上报但没有回执号 |
| `METRICS_INPATIENT_TOTAL_MISSING` | 同期住院患者总数取不到（住院视图未取到） |
| `METRICS_INPATIENT_TOTAL_INVALID` | 住院患者总数为负或非整数 |
| `METRICS_CENSUS_BASIS_UNKNOWN` | 计数基准取值不在允许值域内 |
| `CENSUS_VIEW_UNAVAILABLE` | 病例基础视图未取到（消息带底层错误码） |
| `CENSUS_DATE_INVALID` | 住院视图日期无法解析（该行计入跳过条数） |
| `CENSUS_BASIS_UNKNOWN` | 计数基准非法 |

## 9. 与源产品的对应关系

源产品（`agents.py`）在最终答案落地前跑一组 `final_answer_checks`，**不通过
就抛错** —— 不合格的数字绝不静默通过。本层把这条纪律落到复算上：

| 源产品机制 | 本轮落法 |
|---|---|
| `final_answer_checks` 不通过即抛错（`:613-618`） | 跨口径版本混算 → 拒绝并报 `MIXED_RULE_VERSION`；已上报缺回执 → 拒绝并报 `METRICS_RECEIPT_MISSING`；状态越界 → 拒绝并报 `METRICS_STATUS_UNKNOWN` |
| 最终答案带**类型标记**（`serialization.py:44-120`，JSON 为默认、带显式类型标记） | 每个比率带 `basis_ref` / `rule_id` / `rule_version` / `period` / `status`，**类型与口径都在产物里** |
| 源产品**无**「与已上报台账比对」「分母从哪来」的能力（新建） | 分子分母只取已确认记录；发病例次率分母只从只读病例基础视图统计 |

**有意改写一处**：源产品是「不合格就抛错、整批崩掉」；本轮对**单条记录**的
问题也走「拒绝并说明」，但整批口径不一致时才中止复算 —— 院感科宁可看到
「这批数据不能算」这句话，也不要一个算错的百分比。
