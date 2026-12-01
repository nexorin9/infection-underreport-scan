# 常驻服务：确认 API + 判定链逐步推送（SSE）

> 判定链只回答「要素齐不齐」；**「是不是感染」是临床判断，只能由院感医师下**。
> 常驻服务把这两件事在**载体上**分开：判定链的结论**自动推送**（SSE），
> 候选的状态**只能由人推进**（REST + 确认门）。

对应任务：**id 40**。代码位置：`src/infection_scan/server.py`、
`src/infection_scan/events.py`。

---

## 1. 一条主路径，三段

```
病原学回报 ──► 判定链 on_step 回调 ──► 事件总线 publish ──► 事件缓冲（保留最近 N 条）
                                                              └──► SSE 逐条推给界面
院感医师点「确认」 ──► POST /api/candidates/{case_key}/confirm ──► 确认门状态迁移
                                                              └──► 落台账 + 审计 + candidate_changed 事件
```

**读**走台账（SQLite 六张表），**写状态**走确认门（`confirm/gate.py`），
**推事件**走事件总线（`events.py`）。三件事各归各的，不互相顶替。

## 2. 事件类型（四种业务事件 + 一种控制事件）

| 事件 | 什么时候发 | 界面拿它做什么 |
|---|---|---|
| `step_done` | 判定链每判完一个要素 | 点亮判定链进度带的一格 + 显示该要素结论 |
| `candidate_changed` | 候选登记 / 确认 / 驳回 / 退回 / 撤回 / 上报 | 刷新候选表格那一行 |
| `ingest_failed` | 一路摄入失败（视图不可用 / 文件缺列 / 接口 401 …） | 顶部告警区 |
| `outbound_result` | 出站写回有结果（成功拿回执 / 失败待重投） | 顶部告警区 + 回执号 |
| `stream_gap`（控制） | 断线重连时缓冲区已滚动，中间那段补不回来 | 提示重新拉一次候选列表 |

**每条事件都带五个字段**：`case_key` / `element` / `verdict` / `basis_ref` /
`duration_ms` —— 证据卡直接用这几个字段渲染，不必再回查接口。

## 3. 断线重连怎么补

服务端保留**最近 N 条**事件（N 可配，默认 512）。客户端重连时带
`Last-Event-ID`（或 `?last_event_id=`），服务端把序号大于它的事件**补齐**
再继续推。

补不齐时（缓冲已滚动）先推一条 `stream_gap`：

| 字段 | 含义 |
|---|---|
| `last_event_id` | 客户端上次拿到的序号 |
| `dropped` | 中间**丢了多少条** |
| `resume_from` | 客户端该从哪儿续（缓冲区最旧一条的前一条） |

**不装作「没发生」** —— 缺了一段就明说缺了多少，界面提示重新拉一次候选列表。

## 4. 错误语义（稳定错误码 → HTTP 状态）

| 场景 | 状态码 | 错误码 |
|---|---|---|
| 非法状态迁移（如重复确认） | **409** | `CONFIRM_TRANSITION_ILLEGAL` |
| 未经确认就要写回上报 | **403** | `CONFIRM_GATE_NOT_CONFIRMED` |
| 缺操作人 / 缺理由 / 缺「需补哪些要素」 | 400 | `CONFIRM_OPERATOR_REQUIRED` / `CONFIRM_REASON_REQUIRED` / `CONFIRM_MISSING_ELEMENTS_REQUIRED` |
| 查不到这条候选 | 404 | `CANDIDATE_NOT_FOUND` |
| 出站写回失败 | 502 | `CONFIRM_REPORT_FAILED` |
| 出站客户端尚未接入 | 503 | `OUTBOUND_CLIENT_NOT_CONFIGURED` |
| 上游数据缺失（台账空 / 步骤账空） | **200 + 局部空集** | — |

**局部空集**这一条要专门说：台账里没有候选 → `200` + 空列表 + 一条
`warnings`；候选在、步骤账空 → `200` + 空步骤 + 一条 `warnings`。
界面据此显示空态，而不是「服务坏了」。

## 5. 接口一览

| 方法与路径 | 用途 | 关键参数 |
|---|---|---|
| `GET /api/candidates` | 候选列表 | `period` / `dept` / `status` / `limit` / `offset` |
| `GET /api/meta` | 界面取值面：科室 / 月份 / 状态词表 / 结论标签 / 投递目录 / 口径版本 / 每页条数 / 写回客户端是否接入 / 错误码建议文案 | — |
| `GET /api/candidates/{case_key}` | 候选详情（要素级证据 + 步骤序列 + 确认留痕） | — |
| `GET /api/alerts` | 顶部告警区：待重投的上报清单 | — |
| `POST /api/candidates/{case_key}/retry` | 重投：把「登记了要报、没报成」的候选再发一次 | `operator` |
| `POST /api/candidates/{case_key}/confirm` | 医师确认 | `operator`（必填）/ `reason` |
| `POST /api/candidates/{case_key}/reject` | 医师驳回 | `operator`（必填）/ `reason`（必填） |
| `POST /api/candidates/{case_key}/return` | 退回补录 | `operator` / `reason` / `missing_elements`（后两项必填） |
| `POST /api/candidates/{case_key}/withdraw` | 撤回 | `operator` / `reason`（后两项必填） |
| `POST /api/candidates/{case_key}/report` | 写回上报（未确认 → 403） | `operator` |
| `GET /api/stream` | 事件流（SSE） | `last_event_id` / `limit` / `idle_timeout_s` |
| `GET /api/ledger` | 上报台账：按监测月份分区列出**已确认 / 已上报**记录 | `period` / `dept` / `limit` / `offset` |
| `GET /api/report` | 监测周报：漏报率 + 发病(例次)率 + 已确认例次数 + 科室感染谱 + 逐例回放入口 + 口径版本 | `period` |
| `GET /api/report/export.csv` | 导出逐例清单 CSV（Excel 双击打开不乱码） | `period` |
| `GET /api/report/export.html` | 导出完整周报 HTML（单文件，可直接发科室） | `period` |
| `GET /api/health` | 存活探针 | — |

> 病例主键里带 `#`（`…#1`），**进 URL 路径前要百分号编码**（`%23`）——
> 否则 `#` 后半段会被浏览器当成片段，路径就断了。

## 5.2 上报台账与周报（两个只读视图）

### 台账 `GET /api/ledger`

台账**只列已确认与已上报**：它们是漏报率与发病(例次)率的分子分母（见
`docs/METRICS.md` 的 `CONFIRMED_STATUSES`）。草稿 / 退回补录 / 已驳回 / 已撤回
**不列** —— 列进去会让人以为它们也进了分母。

| 字段 | 内容 |
|---|---|
| `items[]` | 台账行：`case_key` / `period` / `dept_code` / `dept_name` / `verdict` / `basis_ref` / `source_views` / `missing_elements` / `conflict_items` / `pathogen_names` / `status` / `confirmed_by` / `confirmed_at` / `receipt` / `rule_version` / `updated_at` |
| `total` / `limit` / `offset` | 分页信息 |
| `periods` | 台账里**实际出现过**的监测月份（界面的月份下拉直接用它，不用写死的清单） |
| `statuses` | 台账收录的状态（本轮恒为 `confirmed` / `reported`） |
| `warnings` | 该分区没有记录时给一句说明，界面显示空态而不是「服务坏了」 |

**点行展开**：界面把该行展开成完整的要素结论与确认留痕；数据仍取
`GET /api/candidates/{case_key}`（**同一份证据，不另算一遍**）。

### 周报 `GET /api/report`

| 字段 | 内容 |
|---|---|
| `underreport_rate` | 漏报率：`value` / `numerator` / `denominator` / `basis_ref`（§6.2.2）/ `rule_version` / `status` / `note` |
| `incidence_rate` | 发病(例次)率（附录 A.4.1）；住院视图未覆盖该月 → `status=undetermined_rate` + 「不适用」，**不写 0.00%** |
| `confirmed_case_count` / `confirmed_episode_count` | 已确认病例数 / 已确认例次数（§5.6 的必备字段） |
| `reported_case_count` / `reported_episode_count` | 已上报病例数 / 已上报例次数 |
| `dept_spectrum[]` | 科室感染谱：`dept_code` / `dept_name` / `confirmed_case_count` / `confirmed_episode_count` / `reported_case_count` / `pathogen_counts` |
| `case_rows[]` | 逐例回放入口：`case_key` / `dept_name` / `status` / `episode_count` / `receipt` / `pathogen_names` / `replay_command` |
| `partitions[]` | 连续 12 个月的分区（按 (年, 月) 排序，跨年不错序；每月按各自口径版本复算） |
| `rule_version` / `basis_refs` | 本期所用口径版本与两个比率各自的依据条款号 |

**字段形态纪律（界面那头要知道按哪种接）**：周报这一路的集合字段给的是
**分号串**，不是 JSON 数组或对象 —— 与周报 CSV / HTML 是同一份形态：

- `case_rows[].pathogen_names` = `"铜绿假单胞菌;金黄色葡萄球菌"`
- `dept_spectrum[].pathogen_counts` = `"铜绿假单胞菌=3;大肠埃希菌=1"`

界面用 `asTextList()` / `asCountMap()` 两种归一函数接（列表 / 字符串都接）。
**按错形态接的后果**：字符串当数组接 → 整块周报渲染不出来；字符串当对象接 →
拿到**字符下标**，把「嗜麦芽窄食单胞菌」显示成「0 嗜、1 麦、2 芽…」的乱码，
而且**不报错**，看着像数据本身坏了。

### 出稿闸门与导出

- 必备字段缺任一 → **400 且不出稿**（`REPORT_FIELD_MISSING`，§5.6）。
- 本月口径版本混用 → **409**（`REPORT_MIXED_RULE_VERSION`），**不挑一版凑数**。
- `period` 格式非法 → **400**（`REPORT_PERIOD_INVALID`）。
- 导出前过**同一份 PII 黑名单**（`cli audit` 用的是同一份），命中 → **409 且
  不发出**（`REPORT_EXPORT_PII_BLOCKED`）；黑名单读不出来 → **500 且不发出**
  （`REPORT_EXPORT_DENYLIST_MISSING`）—— 导不出去比导出去带姓名强。
- 导出内容与落盘件（`WeeklyReport.write_csv` / `write_html`）**逐字节一致**：
  两条路交出同一份东西，院感科对不上账的时候不会怀疑导出坏了。

## 5.1 候选详情返回结构（要素级证据卡的数据源）

`GET /api/candidates/{case_key}` 是右栏**要素级证据卡**的唯一数据源：

| 字段 | 内容 | 界面上的落点 |
|---|---|---|
| `candidate.verdict` / `basis_ref` | 候选级结论四值 + 依据条款号 | 卡顶的结论徽标与「候选级依据」 |
| `candidate.missing_elements` / `conflict_items` | 候选级缺要素清单与冲突明细 | 「缺口与冲突」列表（无三元组时的兜底） |
| `elements[]` | 逐要素结论：结论四值 / 依据条款号 / 来源视图 / 本步耗时 | 「五要素判定明细」 |
| `elements[].triples[]` | **缺口三元组**：`element`（哪个要素）/ `field`（缺哪个字段）/ `source_view`（缺在哪张表）/ `basis_ref`（依据哪一条款）/ `kind`（missing / conflict） | 「缺口与冲突」列表 + 「退回补录」的需补要素勾选清单 |
| `history[]` | 确认留痕（谁在什么时候把状态推到了哪一步） | 「确认留痕」列表 |
| `legal_actions` | **当前状态下合法的动作**（取确认门状态机的迁移表） | 四个动作按钮的启禁 —— 界面不自己另判一套 |
| `candidate.write_back_status` | `pending` = 已确认但写回没成功 | 卡顶的写回失败告警条 + 「重试写回」按钮 |

**三元组从哪来**：判定层的 `evidence_triples(verdict)`（`checkers/verdict.py`）
在每一步落账时随步骤的 `payload` 列一起存进步骤账（**只增不改**），
详情接口再读回来 —— 界面不自己推断「缺哪个字段」。

**用例侧纪律**：界面**不自己判**哪个动作可点（那会与服务端漂移），
但**必须**在动作之后**立即回读**这条候选核对状态，并与事件流推来的
`candidate_changed` 交叉核对；两边对不上就明说「状态不一致，请刷新」。

## 6. 三条纪律

1. **系统不自动推进** —— 候选登记后就是草稿，没人动它就一直是草稿；
   每个动作都要显式给操作人。
2. **未经确认不得写回** —— 候选不是 `confirmed` 时，写回在**调用出站客户端
   之前**就被拒（403），出站请求数保持 0；候选仍是「已确认未上报」，
   **不进漏报率分母之外**（口径见 `docs/METRICS.md`）。
3. **失败不静默改数据** —— 非法迁移 409、缺参数 400、上游缺失 200 +
   局部空集 + 一句说明；没有任何一条路是「就地处决」。

## 7. 与源产品的对应

源产品把「多步执行」做成**生成器**：每完成一步就 `yield` 一次，界面消费
生成器逐条画步骤；再叠一层**步骤回调注册表**，观察者按步跟进。

| 关注点 | 源产品 | 本轮常驻服务 |
|---|---|---|
| 逐步可见 | 生成器逐条 `yield` | `on_step` 回调 → 事件总线 → SSE 逐条推 |
| 断线后能不能补 | 生成器只能消费一次，漏了就漏了 | 事件缓冲保留最近 N 条，按 `Last-Event-ID` 补齐 |
| 谁推动状态 | 模型自己决定下一步 | **只有院感医师**（确认门），系统不自动推进 |
| 载体 | 重型 UI 框架（默认皮肤是负担） | FastAPI + SSE + 无构建步骤的原生静态页 |

**有意改写两处**：①生成器 → 事件总线（为了断线补齐）；②源产品「跑完就
给最终答案」→ 本轮「每步一条事件 + 候选状态由人推进」。

## 8. 验收

```bash
pytest tests/test_api.py tests/test_api_no_autopush.py -q
```

* `tests/test_api.py` —— 列表过滤与分页、详情（要素级证据 + 步骤序列）、
  四个确认动作的合法与非法路径、非法迁移 409、SSE 事件顺序与字段、
  SSE 断线重连补齐、缓冲区滚动的缺口说明、静态页挂载。
* `tests/test_api_no_autopush.py` —— 未经确认不外发（三条独立办法：运行期
  计数 / 事件面 / AST 静态扫描）+ 反向对照（确认之后确实能写回拿到回执）。
