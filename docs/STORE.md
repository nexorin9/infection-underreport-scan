# 状态库（SQLite 存储层）

> 位置：`src/infection_scan/store.py`（存储）+ `src/infection_scan/migrations.py`（迁移器）
> 迁移脚本：`src/infection_scan/migrations/*.sql`
> 库路径：环境变量 **`INFECTION_SCAN_DB`**（默认 `data/infection_scan.sqlite3`）

常驻服务的状态全落这一层。**不引 ORM**——六张窄表 + 两条唯一索引，
通用 CRUD 层会把主路径预算挤掉。

## 六张表

| 表 | 管什么 | 唯一性 | 写入方式 |
|---|---|---|---|
| `candidates` | 候选台账：一条漏报候选的当前状态与责任痕迹 | 幂等键唯一 | 登记（幂等）+ 状态更新（白名单列） |
| `verdict_steps` | 步骤账：**只增不改**的判定留痕 | 无（追加语义） | 只追加 |
| `idempotency_keys` | 幂等键：同一份标本只算一次 | 幂等键唯一 | 认领 / 完成 / 标失败 |
| `rule_versions` | 口径版本：版本进幂等键，升版后旧结论失效 | 版本号唯一 | 登记（幂等）+ 置生效 |
| `reports` | 回执：写回请求 / 回执号 / 重试次数 / 错误码 | 幂等键唯一 | 登记（幂）+ 更新状态 |
| `audit_log` | 审计：谁在什么时候对哪条候选做了什么 | 无（追加语义） | 只追加 |

每张表都带 `created_at` / `updated_at`（`YYYY-MM-DD HH:MM:SS`）。
步骤账与审计表是追加语义，`updated_at` 恒等于 `created_at`。

## 状态词表

状态值**只收确认门那一套词表**，本模块不另立一份：

| 列 | 词表 | 取值 |
|---|---|---|
| `candidates.status` | `CANDIDATE_STATUSES` | `draft` / `confirmed` / `reported` / `rejected` / `returned` / `withdrawn` |
| `reports.status` | `REPORT_STATUSES` | `pending` / `reported` / `withdrawn` / `failed` |

越界取值直接拒收（`STORE_STATUS_INVALID`），**不静默归到别的状态**。
注意 `pending` 不在候选词表里 —— 它是**上报意向**的状态（写回还没成功），
不是候选的状态；把两者混在一张表的状态列里，漏报率的分母就会算错。

## 分区

候选与步骤账都带两列分区键：

* `period` —— 监测月份 `YYYY-MM`；
* `period_key` —— `年*100 + 月`（`2026-01` → `202601`）。

**为什么两个**：跨年的 12 个月窗口（`2025-07` … `2026-06`）用字符串比较会漏，
必须用数值区间。SQLite 没有原生分区表，所以分区 = 分区列 + 索引：

* `ix_candidates_period_status (period_key, status)`
* `ix_candidates_dept_period (dept_code, period_key)`
* `ix_verdict_steps_period (period_key, case_key)`

窗口查询：`store.candidates_in_window("2025-07", 12)` / `store.verdict_steps_in_window(...)`。
窗口内某月没有记录时**不补空行**——补了会让「该月一条都没有」和「该月没查过」
在报表上长得一样。

## 迁移

迁移脚本放在 `src/infection_scan/migrations/`，文件名即版本号：

```
001_init.sql                  六张表 + 全部索引
002_ledger_scan_index.sql     台账视图与回执扫描索引
```

迁移器 `migrations.py` 的三条纪律：

1. **每个版本只执行一次** —— 执行记录写进 `schema_migrations` 表，
   连跑两次第二次什么都不做（表结构逐字不变）；
2. **中途失败可续** —— 已执行的版本留在表里，重跑从失败那版继续；
3. **历史不可改** —— 已执行版本的脚本内容被改过（sha256 对不上）直接报
   `MIGRATION_CHECKSUM_MISMATCH`。要改就发新版本。

脚本本身尽量写成 `IF NOT EXISTS`，即便有人手工重放某个 `.sql` 也不炸。

## 并发

常驻服务与 CLI 运维通道会同时写同一个库文件，所以：

* `PRAGMA journal_mode=WAL` —— 读写不互相阻塞；
* `PRAGMA busy_timeout=5000`（默认 5 秒）—— 撞上写锁时**等**，而不是抛
  `database is locked`；
* `PRAGMA foreign_keys=ON` —— 没登记过幂等键的回执行**写不进来**
  （`reports.idempotency_key → idempotency_keys.idempotency_key`）；
* 写操作一律 `BEGIN IMMEDIATE` —— 避免「先读后写」的事务升级死锁，
  这是 SQLite 并发最常见的 `database is locked` 来源。

## 脱敏

病例主键只接受**脱敏形态**：`<16 位十六进制>#<住院次数>`（HMAC 派生）。
形态不对直接拒收（`STORE_CASE_KEY_INVALID`）——库里躺着的
「原始住院号 + 姓名」是事后没法补救的泄漏。校验复用
`infection_scan.chain.steps.assert_desensitized_case_key`，不另写一套正则。

## 用法

```python
from infection_scan.config import Config
from infection_scan.store import store_from_config

config = Config.from_env()
with store_from_config(config) as store:
    store.migrate()                      # 幂等
    store.save_candidate(record)         # 登记候选（同一幂等键只留一条）
    store.append_verdict_step(step)      # 追加一行步骤账（只增不改）
    store.claim_idempotency(key, scope="scan", case_key=..., period=...)
    store.candidates_in_window("2025-07", 12)   # 12 个月分区查询
```

## 验收

`tests/test_store.py`（41 例）：迁移幂等 / 手工重放脚本不炸 / 版本化补齐 /
历史改动检测 / 迁移目录缺失报错 / WAL 生效 / 外键生效 / 幂等键并发唯一 /
多连接并发写不炸库 / 并发登记同一候选只留一条 / 12 个月跨年分区查询 /
步骤账只增不改 / 脱敏主键拒收 / 状态越界拒收 / 月份格式非法拒收 /
**库路径取自 `$INFECTION_SCAN_DB` 的配置链路**（`Config.from_env` →
`store_from_config` → 落盘后重开同一路径仍在）/ 落库件无 PII。
