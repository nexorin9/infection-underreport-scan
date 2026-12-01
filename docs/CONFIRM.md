# 确认门（人工确认状态机）

> 判定链只回答「要素齐不齐」；**「是不是感染」是临床判断，只能由院感医师下**。
> 确认门把这条责任边界写进代码：候选的生命周期由一张**状态迁移表**约束，
> 非法迁移一律被拒，每一次迁移都留下操作人、时刻与理由。

对应任务：**id 13**。代码位置：`src/infection_scan/confirm/`。

---

## 1. 七态词表

| 状态 | 含义 | 落在哪个对象上 |
|---|---|---|
| `draft` | 候选草稿：要素未齐，医师还没看过 | 候选行 |
| `confirmed` | 院内事实：医师已确认（要素齐备 + 确认是感染病例） | 候选行 |
| `reported` | 已上报：以**回执号**为凭 | 候选行 |
| `rejected` | 医师驳回：不是感染病例（终态） | 候选行 |
| `returned` | 退回补录：带「需补哪些要素」，补齐后回到 `draft` | 候选行 |
| `pending` | 写回失败待重投 | **上报意向**（不是候选行） |
| `withdrawn` | 撤回：保留原记录，不物理删除（终态） | 候选行 |

**为什么 `pending` 不落在候选行上**（这是本模块最容易被写错的一点）：
写回失败那一刻，**候选本身仍然是 `confirmed`** —— 它是「已确认未上报」的感染
病例，正是漏报率分子要抓的那一类。若把候选写成 `pending`，它就掉出了漏报率
的分母，等于把一次上报失败从账上抹掉了。`pending` 落在上报意向上，与
`diff/metrics.py` 的口径一致（意向行不进分子分母）。

七态词表的**真源**在 `confirm/state_machine.py`；`diff/metrics.py` 从那里
**转发**，两处不各抄一份。

## 2. 迁移矩阵

### 候选行（`CANDIDATE_TRANSITIONS`）

| 当前状态 | 动作 | 目标状态 | 附加要求 |
|---|---|---|---|
| `draft` | `confirm` | `confirmed` | 操作人 |
| `draft` | `reject` | `rejected` | 操作人 + 理由 |
| `draft` | `return_for_completion` | `returned` | 操作人 + 理由 + **需补要素清单** |
| `draft` | `withdraw` | `withdrawn` | 操作人 + 理由 |
| `confirmed` | `report` | `reported` | 操作人 + **回执号** |
| `confirmed` | `withdraw` | `withdrawn` | 操作人 + 理由 |
| `reported` | `withdraw` | `withdrawn` | 操作人 + 理由 |
| `returned` | `reopen` | `draft` | 操作人 + **补齐要素清单**（须覆盖需补要素） |

**表里没有的组合一律非法**，不靠散落的 `if` 判断：

* `draft → reported`（直跳上报）—— 非法；
* `reported → confirmed`（已上报回退成已确认）—— 非法；
* `confirmed → confirmed`（重复确认）—— 非法；
* `returned → confirmed`（没补录就确认）—— 非法；
* `confirmed → rejected`（已确认是院内事实，不能改判为驳回）—— 非法，
  要改判先撤回；
* `rejected` / `withdrawn` 是终态，无出边。

### 上报意向（`INTENT_TRANSITIONS`）

| 当前状态 | 动作 | 目标状态 | 说明 |
|---|---|---|---|
| （无） | `register` | `pending` | 医师确认后登记意向，**不外发** |
| `pending` | `report` | `reported` | 写回成功，拿到回执号 |
| `pending` | `report_failed` | `pending` | 重投仍失败（退避重试由任务 id 41 落地） |
| `pending` | `cancel` | `withdrawn` | 撤回上报意向 —— **候选不动**，仍是「已确认未上报」 |

## 3. 唯一推进者是院感医师

`ConfirmGate` 是**唯一**能推进候选状态的入口，每个动作都要显式给操作人：

* 没有操作人 → `CONFIRM_OPERATOR_REQUIRED`，**不落账**；
* 系统不自动推进：登记候选后它就是 `draft`，没人动它就一直是 `draft`。

## 4. 确认门闸住上报（零外发）

`ConfirmGate.submit(case_key, reporter)` 是本产品**唯一**的外发入口：

1. 候选不在 `confirmed` → **在调用出站客户端之前**抛
   `CONFIRM_GATE_NOT_CONFIRMED`，**出站请求数保持 0**；
2. 写回成功 → 候选转 `reported`（记回执号），上报意向转 `reported`；
3. 写回失败 → 上报意向转 `pending`（留错误摘要 + 尝试次数），**候选仍是
   `confirmed`**，异常照抛 `CONFIRM_REPORT_FAILED`，**不静默改数据**。

`reporter` 是出站客户端的调用形态（接收候选记录 → 返回回执号）；真正的 HTTP
客户端由**任务 id 14** 落地（字段契约 + Bearer + 幂等键）。

## 5. 确认账（只增不改）

每一次迁移追加一行 `TransitionEntry`（frozen dataclass，改不动）：

| 列 | 说明 |
|---|---|
| `seq` | 账内序号（追加顺序，排序的稳定依据） |
| `case_key` | 脱敏病例主键（HMAC 派生 + 住院次数；形态不对拒收） |
| `subject` | 记账主体：`candidate`（候选行）/ `intent`（上报意向） |
| `from_state` / `to_state` | 迁移的两端（意向首次登记时 `from_state` 为空串） |
| `action` | 触发的动作 |
| `operator` | **操作人**（责任落点） |
| `created_at` | 操作时刻 |
| `reason` | 理由（驳回 / 退回 / 撤回必填） |
| `missing_elements` | 退回时「需补哪些要素」 |
| `supplemented_elements` | 补录后「补齐了哪些要素」 |
| `receipt` | 回执号（`reported` 的凭） |
| `detail` | 错误摘要 / 出站说明 |
| `verdict` / `basis_ref` / `rule_version` | 迁移当时的结论与口径 |

落盘 JSONL，**追加写**（既有行不重写）；读回逐行校验，格式非法报
`CONFIRM_LEDGER_READ_FAILED`。

## 6. 错误码

| 错误码 | 触发场景 |
|---|---|
| `CONFIRM_TRANSITION_ILLEGAL` | 非法状态迁移（不在迁移表内） |
| `CONFIRM_STATE_INVALID` | 状态取值不在七态词表内 |
| `CONFIRM_ACTION_UNKNOWN` | 动作名不在动作取值域内 |
| `CONFIRM_OPERATOR_REQUIRED` | 缺操作人 |
| `CONFIRM_REASON_REQUIRED` | 驳回 / 退回 / 撤回缺理由 |
| `CONFIRM_MISSING_ELEMENTS_REQUIRED` | 退回补录缺「需补要素」 |
| `CONFIRM_SUPPLEMENTED_ELEMENTS_REQUIRED` | 重新判定缺「补齐要素」 |
| `CONFIRM_RETURN_ELEMENTS_UNRESOLVED` | 退回需补要素尚未补齐 |
| `CONFIRM_NO_PENDING_RETURN` | 没有待补录的退回记录 |
| `CONFIRM_RECEIPT_REQUIRED` | 已上报缺回执号 |
| `CONFIRM_DETAIL_REQUIRED` | 写回失败缺错误摘要 |
| `CONFIRM_GATE_NOT_CONFIRMED` | 未经医师确认就调上报（**零外发**） |
| `CONFIRM_REPORT_FAILED` | 写回失败（候选仍 `confirmed`，意向转 `pending`） |
| `CONFIRM_RECORD_MISSING` / `CONFIRM_RECORD_EXISTS` | 候选行不存在 / 已存在 |
| `CONFIRM_LEDGER_READ_FAILED` | 确认账读不出 |
| `STEP_CASE_KEY_INVALID` | 病例主键不是脱敏形态（沿用步骤账的校验） |

## 7. 与源产品的对应

源产品把「多步执行」做成**可回看的一等留痕对象**
（`github_ref/smolagents/src/smolagents/memory.py:51-90` `ActionStep` 带
`step_number` / `timing` / `error`；`:214-277` `AgentMemory` 用
`get_full_steps()`（`:242`）取回全量步骤、`reset()`（`:232`）清空步骤但保留
系统提示这一「身份」）。

本轮把这套「步骤一等留痕」的思路改写成**院内状态迁移留痕**：

| 关注点 | 源产品 | 本轮确认门 |
|---|---|---|
| 一条记录是什么 | 模型做的一次动作 | 院感医师把候选推到下一个状态 |
| 留痕容器 | `AgentMemory.steps`（可 `reset()`） | `TransitionLedger`（**只增不改**） |
| 写入语义 | 覆盖式赋值 | **追加**：旧行一字不改 |
| 谁做的 | 无这一维（步骤由模型产生） | **`operator` 强制必填** |
| 推进纪律 | 模型自己决定下一步 | **迁移表**：非法迁移被拒 |
| 外发闸门 | 无对应 | **未经确认不得外发**（请求数 0） |

`tests/test_state_machine.py` 直接 import 源 `smolagents.memory`（只读参考，
本轮产品代码不依赖它）做对照：共享语义（步骤可全量取回、旧行不被事后改写）
逐条一致，差异项（可覆盖 / 可 reset / 无操作人维）单列不混进一致。

## 8. 验收

```bash
pytest tests/test_state_machine.py tests/test_confirm_gate.py -q
```

* `tests/test_state_machine.py` —— 非法迁移 13 组逐条断言错误码；合法路径
  `draft→confirmed→reported` 每步留痕；退回→草稿（含「未补齐不放行」）；
  撤回后原行仍在；只增不改；落盘往返；源产品对照。
* `tests/test_confirm_gate.py` —— 未确认候选调用上报 → **出站客户端调用计数
  为 0**；写回失败 → 意向 `pending` 且候选仍 `confirmed`；重投成功转
  `reported`；重复上报不重复外发；系统不自动推进；产出件脱敏。
