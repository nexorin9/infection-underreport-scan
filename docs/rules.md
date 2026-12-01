# 院内口径规则表（版本化）

> 医院感染监测里，**WS/T 312—2023 给的是最小数据量清单**，「哪几个要素算齐备」
> 「送检后第几天还算本次感染」「再入院算不算本院感染」这些是**院内细则**。
> 本表把细则写成**可维护的数据**：改细则改数据不改代码，升一次口径版本，
> 旧结论自动失效、同一病例在新口径下重新出候选。

---

## 1. 为什么要有这张表

细则写在代码里会出三件事：

| 做法 | 出了什么事 |
|------|-----------|
| 细则写在 `if` 里 | 改一条口径要动判定逻辑 → 改完要全院重跑，且说不清哪批结论是旧口径 |
| 细则写在配置文件里，但**不带版本** | 改了配置，旧的候选还挂着「已上报」的键 → 新口径下的漏报被当成「上次报过了」 |
| 细则写在表里，但**不带确认标记** | 院内还没定的事，系统替院方认领了事实 → 漏报率算出来没人敢认 |

这张表的三条纪律就是对着这三件事：**条目化**、**版本化**、**确认标记**。

---

## 2. 条目字段

| 字段 | 含义 | 取值 / 格式 | 谁来定 |
|------|------|-------------|--------|
| `rule_id` | 规则标识 | kebab-case，大写前缀 + 连字符（如 `R13-CULTURE-CORE-EXPR`） | 产品维护，进步骤账与幂等键上下文 |
| `element` | 服务的要素 | 诊断 / 培养 / 手术 / 抗菌药物 / 体温 / 候选 | 产品维护 |
| `operator` | 判定算子（人读） | 一句话说明这条管什么 | 产品维护 |
| `basis_ref` | **依据条款号** | `WS/T 312—2023 附录 A.2.1` / `§6.3.5` 等 | **必须来自标准原文或院内文件** |
| `rule_version` | 口径版本 | `v1` / `v2` / `v3`… | 随表升版自动改 |
| `title` | 一句话说明 | 中文 | 产品维护 |
| `confirmed` | **是否已由院方确认** | `True` / `False` | **院感科** |
| `effective_from` | 生效期 | `YYYY-MM-DD`，留空 = 不设下界 | 院感科（换年度口径时改） |
| `effective_to` | 失效期 | `YYYY-MM-DD`，留空 = 现行有效 | 院感科 |
| `expression` | 齐备口径表达式 | 受限表达式（见 §4），留空 = 判定算子在要素检查器代码里 | **院感科**（写细则） |
| `true_verdict` | 表达式**成立**时落的结论值 | `complete` / `missing` / `conflict` / `undetermined` | 产品维护（默认 `complete`） |
| `false_verdict` | 表达式**不成立**时落的结论值 | 同上 | **院感科**（默认 `missing`） |
| `priority` | 候选级结论的**归并顺序**（只归并口径条目 R12 用） | `>` 连接，须是结论四值的一个排列，如 `conflict>missing>undetermined>complete`；留空 = 用代码里的默认顺序 | **院感科**（改它 = 每条候选的结论都跟着变） |

> **`basis_ref` 严禁臆造**：只写标准原文里真实存在的条款。WS 670 的上报字段全表
> 不在资产层，本产品只按「外部规范引用」对待，字段名一律不猜。

---

## 3. 三类条目

| 条目类型 | 判定算子在哪 | 参与正式判定 | 例子 |
|---------|------------|------------|------|
| **代码口径条目** | 要素检查器的代码（`expression` 为空） | 是 | `R1-BASIC-CASE`、`R2-CULTURE-CORE` |
| **表达式口径条目** | 受限表达式（`expression` 非空） | 是（且 `confirmed=True`） | `R13-CULTURE-CORE-EXPR` |
| **待确认条目** | —— | **否**（只在界面提示） | `R19-HOUSE-TEMPERATURE-WINDOW` |

**代码口径条目**对应的是标准里写死的最小数据量与值域（附录 A.2.1 / A.2.2 的字段
清单、4 值切口类型、3 值药敏结果），这些不该由医院改，所以判定算子在代码里。

**表达式口径条目**对应的是标准只给了清单、没给口径的那部分。写在表达式里，
院感科自己看得懂、自己能改，改完不用动代码。

**待确认条目**是 WS/T 312 没规定、院内也还没定的细则（如「再入院算不算」），
一律 `confirmed=False`。

---

## 4. 口径表达式怎么写

表达式在**受限求值器**（`src/infection_scan/checkers/sandbox.py`）里求值：

* **禁 import**（`SANDBOX_IMPORT_FORBIDDEN`）
* **禁未定义变量**（`SANDBOX_NAME_UNDEFINED`）
* **禁未注册函数**（`SANDBOX_FUNCTION_NOT_REGISTERED`）
* **有界执行**：步数 / 操作数 / 超时 / 递归深度都有上限
* 结果必须是**布尔值**（`SANDBOX_RESULT_NOT_BOOL`）

可引用的变量就是病例统一结构的字段名：

```
case_key  inpatient_times  dept_code  dept_name
specimen_no  specimen_type  pathogen_name  susceptibility
culture_send_date  culture_report_time
diagnosis  operation  antibiotic_order  temperature
risk_factors  infection_relation
```

常用函数：`present(v)`（取到了没）、`size(v)`（条目数）、`field(item, "key")`
（取列表项里的某个键）、`contains(items, v)`、`in_set(v, opts)`、
`any_of([...])`、`all_of([...])`、`within(v, low, high)`、`days_between(a, b)`。

**示例**：

```
present(specimen_type) and present(culture_send_date) and present(pathogen_name)
present(susceptibility) and size(susceptibility) > 0
any_of([present(field(t, "value")) and field(t, "value") >= 38.5 for t in temperature])
```

### 结论映射（`true_verdict` / `false_verdict`）

| 表达式结果 | 落的结论值 | 什么时候这么设 |
|-----------|-----------|--------------|
| 成立 | `complete` | 口径成立 = 该要素最小数据量齐备（默认） |
| 不成立 | `missing` | 不成立 = 明确缺了必需要素（默认） |
| 不成立 | `undetermined` | 「没成立」但**不能**当成「缺了」——例如药敏未回报 ≠ 阴性、手术记录未取到 ≠ 无手术、体温单在但缺 38.5℃ 采样时点 |

> **口径写在数据里，不藏在代码的 `if` 里。** 现行口径 v2 里，这四种「为假」都
> 判 `undetermined`，所以 `R14` / `R15` / `R16` / `R17` 的 `false_verdict`
> 显式写成 `undetermined`。

### 表达式求值失败怎么办

**判不可判定（`undetermined`），不静默当齐备。** 失败时该条目的结论带稳定错误码
`RULE_EXPRESSION_REJECTED`，详情里带沙箱的具体错误码；其余条目照常求值，
一条坏表达式不会带塌整批。

---

## 5. 「经验推断 · 待院方确认」标记规则

**什么时候标 `confirmed=False`**：

1. 依据**不是**标准原文明文（WS/T 312 只给清单、没给归并顺序或细则）；
2. 是本产品的经验推断，需要院感科点头才算数；
3. 是**待填写**的条目模板（首批四条即此类）。

**标了之后会怎样**：

* **不参与正式判定** —— 正式判定路径直接跳过这些条目，它们既不会让候选变成
  「齐备」，也不会把候选变成「缺失」；
* **只在界面提示「口径待确认」** —— `RuleTable.pending_rules()` 列出它们，
  `apply_rule_table(...).notices()` 给出提示文案，界面上打一个「口径待确认」
  的标签；
* 命令行 `python -m infection_scan.cli rules --pending-only` 单独列出。

**为什么不是「按经验值先判着」**：细则没定就替院方认领事实，比晚报一天更糟。
候选只是线索，没定细则就不该由系统替科室认领。

**怎么转正**：把 `expression` 填成口径表达式（§4）、把 `basis_ref` 写成院方文件
依据、把 `confirmed` 改成 `True`，然后**升一次口径版本**（§6）。

---

## 6. 升版操作说明

口径升版 = 「细则变了，旧结论作废，同一批病例按新口径重筛」。

```python
from infection_scan.checkers.rule_table import RULE_TABLE

new_table = RULE_TABLE.with_version(
    "v3",
    replace_rules=[已填好的新条目],   # 同 rule_id 覆盖旧条目；新 rule_id 直接新增
)
```

升版后：

| 变化 | 后果 |
|------|------|
| 表版本 `v2 → v3` | 各条目 `rule_version` 同步改，依据条款号随之变成 `…@v3` |
| 幂等键 `case\|period\|v2 → case\|period\|v3` | **旧键不再命中** → 同一病例在新口径下重新产出候选 |
| 旧表仍在手里 | 新旧两版做差集 → 算出「哪些历史候选结论会变」（升版影响分析） |

**幂等键为什么必须带版本**：幂等键 = `case_key|period|rule_version`。台账里存着
`case|2026-02|v2`，当前口径是 v3 时按 `case|2026-02|v3` 精确匹配 → 不命中 →
这条病例重新进候选。**不做宽松匹配** —— 否则新口径下的漏报会被当成「上次报过了」。

### 6.1 升版前先看影响分析（别上来就重跑全院）

改一条口径之前，先跑**影响分析**：它按「候选结论依赖的规则 id 是否落在规则差集
内」定位**受影响的那些历史候选**，逐条给出旧结论 / 新结论 / 变化原因（哪条规则、
哪个字段、期望依据条款号）。**落在差集外的候选不受影响，也不会被重算** —— 不会
出现「全量重跑一遍，然后把结果全当新的」这种没有信号的做法。

```bash
# 影响分析（预演：只算不落库，台账一条不动）
python -m infection_scan.cli impact \
    --candidates tests/fixtures/impact/candidates_sample.jsonl \
    --new-table tests/fixtures/impact/new_table_v3.json \
    --recompute
```

输出两份产物：

| 产物 | 内容 |
|------|------|
| `reports/rule-impact.md` | 报告：规则差集（三类：新增 / 修改 / 失效）+ 受影响候选清单 |
| `reports/rule-impact.csv` | 受影响候选逐条一行：旧结论 / 新结论 / 结论是否真变 / 命中规则 / 变化原因 |

**三个要点**：

1. **版本号变化本身不算口径变化**。升版时每条规则的 `rule_version` 都变
   （`…@v2 → …@v3`），比对时显式排除该字段 —— 否则每条规则都会显示「被修改」，
   差集信号直接作废。
2. **受影响 ≠ 结论变了**。规则改了但这条候选的结论没变，报告写「结论未变」；
   还没重算的写「待重算」，**不拿旧结论冒充新结论**。
3. **默认预演，不落库**。落库须经台账落点显式开关，并记录操作人
   （`analyze_impact(..., persist=True, operator="院感组长")`）；没给操作人直接
   拒绝（`IMPACT_COMMIT_OPERATOR_REQUIRED`）。

**归并顺序也在规则表里**（`R12-SUMMARY-PRIORITY` 的 `priority` 字段，形如
`conflict>missing>undetermined>complete`）—— 改它会让**每一条候选**的结论都跟着
变，所以它进差异集、进依赖集，报告里会逐条点出来。

---

## 7. 首批待院感科共同填写的条目

| 规则 | 要定的事 | 依据 |
|------|---------|------|
| `R19-HOUSE-TEMPERATURE-WINDOW` | 体温采样窗宽度（送检日期 ±N 日）与是否要求 38.5℃ 采样时点 | WS/T 312—2023 附录 A.2.2 |
| `R20-HOUSE-SUS-MATCH` | 药敏回报与抗菌药物使用的匹配口径（哪几类药必须配） | WS/T 312—2023 §6.3.5 |
| `R21-HOUSE-READMIT-SCOPE` | 同一住院号再次入院是否纳入本次漏报筛查范围 | WS/T 312—2023 附录 A.1 |
| `R22-HOUSE-REPORT-SCOPE` | 哪些科室纳入漏报筛查范围（其余科室只入库不产出候选） | WS/T 312—2023 §5.6 |

**填写步骤**：

1. 在 `src/infection_scan/checkers/rule_spec.py` 里找到该条目常量，填 `expression`
   与 `basis_ref`，把 `confirmed` 改成 `True`；
2. 用 `python -m infection_scan.cli expr --expr "<表达式>" --check-only` 做静态体检；
3. 在 `tests/test_rules_version.py` 里补一条用例（成立 / 不成立 / 失败三条路径）；
4. `RULE_TABLE.with_version("v3", replace_rules=[...])` 升版。

---

## 8. 怎么看现在的口径

```bash
# 看现行口径规则表（含待确认条目）
python -m infection_scan.cli rules

# 只看待院感科确认的条目
python -m infection_scan.cli rules --pending-only

# 机读导出（界面「口径表」页用这份）
python -m infection_scan.cli rules --json

# 按某一天看生效期
python -m infection_scan.cli rules --as-of 2026-02-01
```

---

## 9. 相关文件

| 文件 | 作用 |
|------|------|
| `src/infection_scan/checkers/rule_spec.py` | 规则条目的数据结构与全部条目常量 |
| `src/infection_scan/checkers/rule_table.py` | 版本化规则表、生效期、幂等键、表达式求值 |
| `src/infection_scan/checkers/impact.py` | 口径变更影响分析（规则差集 → 受影响历史候选） |
| `src/infection_scan/checkers/sandbox.py` | 受限求值器（表达式能写什么、不能写什么） |
| `src/infection_scan/checkers/verdict.py` | 结论四值语义与口径版本真源 |
| `docs/CHECKERS.md` | 五个要素检查器的判定算子 |
| `docs/SANDBOX.md` | 沙箱边界声明（本层**不是**安全边界） |
| `tests/test_rules_version.py` | 幂等键升版、待确认条目、表达式失败的判定断言 |
| `tests/test_impact.py` | 规则差集、受影响定位、预演 / 落库纪律的判定断言 |
| `reports/rule-impact-example.md` | 影响分析输出样例（升版后哪些历史候选结论会变） |
