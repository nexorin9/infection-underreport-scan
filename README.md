# 医院感染监测漏报筛查系统

> 检验科的病原学回报一到，服务逐张病例核五个监测要素，一分钟内给出带依据条款号的漏报候选；医师点确认后按上报字段写回院感监测系统并拿回执号，周报里的漏报率由这批已确认记录按标准公式复算出来。

检验科的病原学回报是院感监测唯一拿得到「阳性」事实的来源，但回报到了不等于报上去了：缺送检日期、缺药敏、药敏根本没回报、住院号对不上——这些都要靠人工一份一份翻回报单、医院系统、护理体温单才凑得出来。本系统把这一步接管过来：**只判「监测要素齐不齐」，不判「是不是感染」**，最后由院感医师确认。

## 适用场景 / 目标岗位

| 岗位 | 什么时候用 | 得到什么 |
|------|------------|----------|
| 院感科专职监测人员 | 检验科当天回报到货后，想知道哪些该报的还没报 | 一张漏报候选清单：每条写清缺哪个要素、缺在哪张表、依据哪一条款 |
| 院感科负责人 | 每周出稿、院感质量自查 | 按标准公式复算的漏报率 + 发病例次率 + 所用口径版本 + 逐例回放入口 |
| 院感科负责人 | 想核对「这个月到底报出去没有、报了几条」 | 上报台账：按监测月份分区的已确认 / 已上报记录（谁确认的、什么时候确认的、拿到哪个回执号），点一行看完整要素结论与确认留痕 |
| 检验科 | 每日导出阳性回报投递给服务 | 投递入口；解析失败时拿到「第 N 行第 M 列」的具体位置，不用整份重做 |
| 责任科室医师 | 收到「退回补录」的候选 | 明确要补哪个要素、从哪个来源补，补完重新走一遍判定 |
| 信息科接口岗 | 回报进不来、接口字段改名 | 稳定错误码 + 期望字段名与实际列名对照，不用每次找开发 |

## 能力要点

- **主屏就是漏报候选清单，一行一例、一行一个结论值**：按监测月份 / 科室 / 状态筛选，每页 50 条可翻页；结论四值与候选状态都用「颜色 + 图标 + 文字」三重表达（截图打印、色弱用户读到的是同一句话）；状态不允许的动作**禁用并写明为什么**（例如「尚未经院感医师确认，不能写回上报」）。
- **取数失败不装没事**：读不到数据时给**稳定错误码** + 院方当场能做的一步（例如「连不上常驻服务」→ 确认服务进程还在），建议文案与 `docs/error-codes.md` 同一份注册表，不会各写一套；筛不出候选时给出下一步动作与检验科投递目录。
- **五个监测要素逐个核，缺哪一个说哪一个**：诊断、培养、手术、抗菌药物、体温；结论分齐备 / 缺失 / 冲突 / 不可判定四值，缺哪个要素、缺在哪张表写在结论行上。
- **五要素结论自动归并成一条候选结论**：冲突优先于缺失，证据不足宁可挂起不猜；界面上一行一例候选、一行一个结论值，同时写清缺哪些要素、跟哪张表冲突、依据哪一节。
- **药敏没回报不等于药敏阴性**：回报单上药敏整段为空时判「不可判定」并显式说明，绝不按「没有异常」处理。
- **每条结论都带原文锚点**：依据条款号（WS/T 312—2023 附录 A.2.2 等）+ 读过的来源清单 + 本步耗时，院感科能当场核对，不用回头翻标准。
- **脏数据不静默丢弃**：合并表头、GB18030 生僻字、Excel 日期序列号、空值行、重复行、缺列行分别有稳定错误码，落到「待人工处理清单」，定位到行号列名。
- **三种取数来源读出来的结果长得一模一样**：只读视图 / 文件投递 / 集成接口，同一批病例读进来逐字段相等（含诊断、手术、抗菌药物、体温四组事实），对不上就红。
- **同一住院号不同住院次数判为两例**，绝不合并；病例键是脱敏派生值，任何产出件里都不出现姓名、床号、身份证。
- **人工确认门**：系统只出候选，确认 / 驳回 / 退回补录 / 撤回由医师做，确认后才按上报字段写回并拿回执号。**候选没被确认就调上报接口，请求发不出去（计数为 0）**；状态跳步（草稿直接上报、已上报倒回已确认、重复确认）一律被拒并写明理由；退回补录必须写清缺哪个要素、补齐了才放行重新判定；撤回只是把状态改成「已撤回」并留下撤回理由，原候选行不删。
- **证据卡把「为什么是这条结论」摊开给医师看**：点候选即见结论四值、缺哪个要素、缺在哪张表、跟哪条口径冲突（差集逐条列出）、依据 WS/T 312—2023 哪一节、每一步读了哪几张表与耗时；**确认 / 驳回 / 退回补录 / 撤回**四个动作就在同一栏里，按状态机启禁并写明为什么不可点，操作后**立即回读复核并与事件流交叉核对**，两边对不上就明说「状态不一致，请刷新」，不假装动作生效了。
- **改了院内口径，先看哪几条历史候选会变**：升版前跑口径变更影响分析，逐条给出旧结论 / 新结论 / 变化原因（哪条规则、哪个字段、依据哪一节）；没落在改动范围内的候选不受影响，也不会被拖着重跑一遍。
- **一个要素判不动，只挂起这一条，不拖累其他病例**：某个要素的口径算不出来时，那一个要素判「不可判定」并写明原因，同一例的其余要素照常判完，这一批的其他病例也照常出候选；界面上判定链逐要素点亮，看到哪一步卡住一目了然。
- **判得准不准不靠自说自话**：同一份人工标注的样例上，产品与「逐字段 if/else」的朴素做法逐条对拍 —— 两处登记取值打架的样本产品能查出冲突（朴素做法全漏），证据不足的样本产品一律拒判（朴素做法全猜）。对拍结论与误判清单都落盘可复核。
- **人工翻病历要多久，报告里写着**：同一批 30 例上对照人工逐病例凑齐五要素与产品跑完五要素 —— 人工基线中位 **35.0 分钟/例**（占位值·待实测，见下），产品中位 **0.05 毫秒/例**；人工给出明确三值的 21 例里产品复现 20 例，人工判「信息不全」的 8 例产品同样判不可判定。对照报告 `reports/bench-manual-baseline.md` 可复跑。**人工耗时那一列目前是占位值**（本构建环境拿不到院内真实计时记录），真实分段计时记录到位后按同一 schema 替换重跑即可。
- **周报上的漏报率能当场复算，不是另外算出来的数**：按 WS/T 312—2023 §6.2.2 与附录 A.4.1 两条公式复算，分子分母**只取已确认的病例**（还没人确认的候选不进分母），发病例次率的分母**只从住院视图按监测月份统计**（绝不从候选表反推）；口径版本混着算会被拒绝并报错，分母为 0 时给「本期不适用」的明确文案而不是 0。每个数都标着依据条款号、口径版本与统计区间。
- **台账里只有「已确认」和「已上报」**：草稿、退回补录、已驳回、已撤回不是监测事实，不进台账 —— 列进去会让人以为它们也进了漏报率的分母。台账按监测月份分区，点任意一行展开，看这条记录完整的要素结论与确认留痕（谁确认的、什么时候确认的、拿到哪个回执号）。
- **周报一键导出给科室**：逐例清单 CSV（Excel 双击打开不乱码）与单文件 HTML（可直接发科室）两个动作，导出件**过同一份 PII 黑名单**，命中就不发出；拿到文件后可用 `scan_pii.py` 再复扫一遍。
- **窄屏上表格也不塌**：1440 / 1024 / 768 / 390 四档逐档实测，页面级与表格容器级都**不出现横向滚动**，状态徽标不被裁切；窄屏折掉的列（依据条款号、确认人、回执号、回放入口）**值不丢**，折进行详情或挂 title 供悬停查看。
- **周报缺必备字段就不出稿**：按 §5.6「用漏报率评估监测质量」，周报必须同时带**漏报率**与**已确认例次数**，缺任一项直接拒绝出稿并说明缺哪一项 —— 缺漏报率的周报会被当成「本期没有漏报」，那比不出稿更坏。
- **一次拉齐 12 个月的分区，跨年也不乱序**：周报按监测月份分区，一次覆盖连续 12 个月（`2025-12` → `2026-11`），排序按（年，月）而不是字符串月份 —— 月份不补零时字符串排序会把 9 月排到 10 月前面，趋势就读反了。口径升版后每个月按**各自当时的口径版本**复算，不混算。
- **周报里每一例都能当场回放**：每个已确认例次带病例键与一条可复制的回放命令，点开就看清它当时判成什么、依据哪一条款；周报不暴露姓名、床号、身份证。
- **跟本院已上报台账对账，只把真没报的挑出来**：已报过的病例不再重复出现在候选单里；有回报、没上报的才进候选，并写清缺哪个要素、跟哪条口径冲突、依据哪一节、读了哪几张表。口径改了会重筛一批并标注「口径变更后重筛」——旧口径报过的不算报过。
- **同一科室同一病原体扎堆了，只出信号不下结论**：按滑动窗计数，达到阈值就提示「这段时间这个科室这个病原体集中出现」，写清命中区间、窗口内例次数与阈值。**只统计已确认的病例**（还没人确认的候选不是感染事实），**同一住院查了痰液又查血培养只算一例**。产品只报「聚集信号」并写明**不是暴发结论**，暴发判定与处置按院内流程走，**信号不外发**、只进界面与周报。

## 快速开始

### 依赖

- Python ≥ 3.10
- 运行期依赖：`openpyxl`（xlsx 解析）、`fastapi` + `uvicorn`（常驻服务：REST + SSE）、`httpx`（出站写回：POST 到院感监测系统上报接口）
- 自检依赖：`pytest`（`requirements-dev.txt`）
- 不依赖外网、GPU 或任何云服务

### 安装

```bash
cd infection-underreport-scan

# 建虚拟环境并安装（可编辑模式，安装后 python -m infection_scan.cli 可直接用）
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
pip install -e .
```

不想装包也可以直接跑（项目根目录下）：

```bash
PYTHONPATH=src python3 -m infection_scan.cli scan --sample "tests/samples/培养回报_真实形态.xlsx" --out out/verdicts.csv
```

### 配置

所有凭据只从环境变量读，不硬编码、不进代码库。**产品代码只读进程环境变量**
（`os.environ`），本身不解析 `.env` 文件 —— 请让部署环境把这些变量注入服务进程：

```bash
# 本地试跑：先把 .env.example 复制成 .env，按院内实际填好，再导入当前 shell 的环境变量
cp .env.example .env            # .env 已在 .gitignore 里，不会被提交
set -a; . ./.env; set +a
```

> `.env.example` 里凭据位用 `<...>` 写法占位，**不能直接 `source`** ——
> `<` 在 shell 里是重定向符，会报错或误建文件。请先把占位换成真实值再导入。

上线时用 systemd 的 `EnvironmentFile=/opt/infection-underreport-scan/.env`
（写在 `[Service]` 段内），或由运维平台注入同名环境变量；
**不要**把凭据写进代码，也不要把填好的 `.env` 随包分发。

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `INFECTION_SCAN_INBOX` | `inbox` | 检验科文件投递目录；服务常驻时会持续看这个目录 |
| `INFECTION_SCAN_DB` | `data/infection_scan.sqlite3` | 候选台账 / 步骤账 / 幂等键表落盘位置 |
| `INFECTION_SCAN_PORT` | `8770` | 常驻服务端口（`python -m infection_scan.server`） |
| `INFECTION_SCAN_LOG` | `logs/infection_scan.log` | 结构化运行日志落点（不在项目目录内长期留存） |
| `INFECTION_SCAN_CONFIRM_LEDGER` | `data/confirm_ledger.jsonl` | 确认账落点（只增不改；每次状态推进追加一行） |
| `INFECTION_SCAN_STREAM_POLL_S` | `0.25` | 事件流轮询间隔（秒）；界面拿到新事件的节奏 |
| `INFECTION_SCAN_STREAM_IDLE_S` | `300` | 事件流空闲断开上限（秒）；0 = 不主动断开 |
| `CASE_KEY_SECRET` | 开发默认值 | 病例键派生密钥；部署必须改成随机值，未改时 doctor 自检会告警 |
| `LIS_DB_DSN` / `LIS_DB_USER` / `LIS_DB_PASSWORD` | 无 | 入站①：LIS 只读视图连接（只读账号） |
| `HIS_DB_DSN` / `HIS_DB_USER` / `HIS_DB_PASSWORD` | 无 | 入站①：HIS 只读视图连接（只读账号） |
| `LIS_BASE_URL` / `LIS_TOKEN` | 无 | 入站③：集成平台 REST 与前置机（Bearer） |
| `INFECTION_REPORT_BASE_URL` / `INFECTION_REPORT_TOKEN` | 无 | 出站：院感监测系统上报接口（Bearer） |

### 构建与验证

```bash
# 1) 自检：竖切用例 + 摄入失败路径 + 脱敏纪律
python3 -m pytest tests/

# 2) 跑一份真实形态样例，确认能出带依据的判定行
python3 -m infection_scan.cli scan \
  --sample "tests/samples/培养回报_真实形态.xlsx" \
  --out out/verdicts.csv

# 3) 看一眼判定行与待人工处理清单
head -3 out/verdicts.csv
cat out/pending_ingest.csv

# 4) 重新生成样例数据（脱敏合成，可重复）
python3 scripts/make_sample_xlsx.py

# 5) 与朴素做法逐条对拍：验证「冲突能查出、证据不足能拒判」不是自说自话
python3 scripts/bench_checkers.py

# 6) 起常驻服务，浏览器打开 http://127.0.0.1:8770/ 就是实时筛查界面
python3 -m infection_scan.server

# 7) 服务起来之后自检两条接口（另开一个终端）
curl -sS http://127.0.0.1:8770/api/health
curl -sS "http://127.0.0.1:8770/api/candidates?period=2026-02&status=draft&limit=20"

# 8) 采集主屏真实渲染截图（起真服务 + 真语料 + 真判定链，落到 docs/screenshots/）
python3 scripts/capture_main_screen.py

# 9) 采集判定链进度带真实渲染截图（判定链在服务运行期间跑，事件经真 SSE 推到页面）
python3 scripts/capture_chain_band.py

# 10) 采集要素级证据卡与四操作真实渲染截图（真语料 → 真判定链 → 真台账 → 真 REST）
python3 scripts/capture_evidence_card.py

# 11) 采集上报台账与监测周报真实渲染截图（四档宽度逐档断言无横向滚动）
python3 scripts/capture_ledger_report.py
```

### 主命令速查

```bash
# 把检验科投递的病原学回报跑成带依据的判定行
python3 -m infection_scan.cli scan --sample <文件> --out out/verdicts.csv

# 体检并试算一条院内口径表达式（院感科自己写口径时用）
python3 -m infection_scan.cli expr --expr "present(susceptibility) and size(susceptibility) > 0"

# 部署自检：八项配置与连通性逐项体检（信息科巡检用；只做只读探测，不外发）
python3 -m infection_scan.cli doctor
python3 -m infection_scan.cli doctor --json    # 机读输出，给巡检脚本判读

# 产出件安全审计：交出去之前扫一遍台账导出 / 步骤账 / 周报（命中即非零退出码）
python3 -m infection_scan.cli audit
python3 scripts/scan_pii.py --quiet             # 只给退出码，CI 用

# 口径升版影响分析：改口径前先看哪几条历史候选结论会变（预演，不落库）
python3 -m infection_scan.cli impact --candidates <历史候选导出.jsonl> \
    --new-table <新口径表.json> --recompute

# 按病例键回放当时怎么判的（每一步的依据、来源视图、耗时）
python3 -m infection_scan.cli replay --case-key <病例键>

# 复算漏报率与发病例次率（周报上的数按公式算出来；分母可从只读住院视图取）
python3 scripts/eval_metrics.py --records <台账.jsonl> --period 2026-02 \
    --census <住院患者数.json> --out reports/metrics.json
python3 scripts/eval_metrics.py --records <台账.jsonl> --period 2026-02 --census-from-view

# 出周报：漏报率 + 科室感染谱 + 逐例回放入口（一次覆盖连续 12 个月分区）
python3 -m infection_scan.cli report --records <台账.jsonl> --period 2026-02 \
    --census <住院患者数.json> --window-start 2025-12 \
    --out out/weekly-report-2026-02.md

# 界面上的台账与周报导出（常驻服务起着的时候；导出件已过 PII 黑名单）
curl -sS "http://127.0.0.1:8770/api/ledger?period=2026-02" | head -c 300
curl -sS -o 逐例清单.csv "http://127.0.0.1:8770/api/report/export.csv?period=2026-02"

# 出聚集信号：同一科室同一病原体在滑动窗内扎堆（只计数 · 非暴发结论 · 不外发）
python3 -m infection_scan.cli cluster --records <台账.jsonl> --period 2026-02 \
    --rule-version v2 --out out/cluster-signals-2026-02.md

# 起常驻服务，打开浏览器进入实时筛查界面（判定链每判完一步就推一条事件）
python3 -m infection_scan.server
```

> 界面上看到的候选与判定结论，来源是台账（`$INFECTION_SCAN_DB`）与三路取数；
> 服务本身**不会自动推进任何候选状态** —— 确认、驳回、退回、撤回都要院感
> 医师在界面上点。

## 命令 / API / 配置说明

### 关键配置项

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `LIS_DB_DSN` / `LIS_DB_USER` / `LIS_DB_PASSWORD` | 无 | LIS 培养视图只读连接串与只读账号；连接串只出现在环境变量里，代码中无字面量 |
| `HIS_DB_DSN` / `HIS_DB_USER` / `HIS_DB_PASSWORD` | 无 | HIS 诊断 / 手术 / 医嘱视图只读连接串与只读账号 |
| `INFECTION_SCAN_INBOX` | `inbox` | 检验科每日 xlsx / csv 投递目录 |
| `LIS_BASE_URL` / `LIS_TOKEN` | 无 | 集成平台 `GET {LIS_BASE_URL}/api/v1/culture-results`，`Authorization: Bearer` |
| `INFECTION_SCAN_API_TIMEOUT_S` | `20` | 集成平台单页请求超时上限（秒）；超时报错码并标出页码 |
| `INFECTION_SCAN_API_MAX_PAGES` | `100` | 单批最多拉取页数（接口不返回总页数时防死循环） |
| `INFECTION_SCAN_API_PAGE_SIZE` | `200` | 集成平台分页大小 |
| `INFECTION_SCAN_HL7_INBOX` | `hl7_inbox` | 前置机落盘的 HL7 v2 报文目录 |
| `INFECTION_REPORT_BASE_URL` / `INFECTION_REPORT_TOKEN` | 无 | 院感监测系统上报地址与令牌（缺任一项 → 拒绝写回，不落到任何默认地址） |
| `INFECTION_SCAN_REPORT_TIMEOUT_S` | `20` | 上报写回请求超时上限（秒）；超时报 `REPORT_TIMEOUT`，可重投 |
| `INFECTION_SCAN_REPORT_MAX_ATTEMPTS` | `3` | 写回失败的总尝试次数（1 = 只首发不重试；3 = 首发 + ≤2 次退避重试）。**4xx 业务错误一次都不试** |
| `INFECTION_SCAN_REPORT_RETRY_BASE_S` | `0.5` | 退避起始等待秒数（之后按指数底数增长） |
| `INFECTION_SCAN_REPORT_RETRY_EXPONENTIAL_BASE` | `2` | 退避指数底数（2 = 0.5s → 1s → 2s） |
| `INFECTION_SCAN_REPORT_RETRY_JITTER` | `1` | 退避是否加随机抖动（避免多个候选同时重投撞在同一个点上） |
| `INFECTION_SCAN_REPORT_RETRY_MAX_S` | `30` | 单次退避的最长等待秒数（封顶） |
| `INFECTION_REPORT_BED_NO_POLICY` | `omit` | 床号随上报带出的脱敏口径：`omit` 不带 / `raw` 原样 / `masked` 掩码 |
| `INFECTION_SCAN_DB` | `data/infection_scan.sqlite3` | 本地状态库（候选台账 / 步骤账 / 幂等键） |
| `INFECTION_SCAN_PORT` | `8770` | 常驻服务监听端口 |
| `INFECTION_SCAN_LOG` | `logs/infection_scan.log` | 结构化日志落点（JSON 行） |
| `INFECTION_SCAN_CONFIRM_LEDGER` | `data/confirm_ledger.jsonl` | 确认账落点（只增不改；每次状态推进追加一行） |
| `INFECTION_SCAN_STREAM_POLL_S` | `0.25` | 事件流轮询间隔（秒）；界面拿到新事件的节奏 |
| `INFECTION_SCAN_STREAM_IDLE_S` | `300` | 事件流空闲断开上限（秒）；0 = 不主动断开 |
| `CASE_KEY_SECRET` | 开发默认值 | 病例键 HMAC 密钥；未设置时 doctor 自检报 `DOCTOR_CASE_KEY_SECRET_DEFAULT`（告警） |
| `HIS_CASE_BASE_TABLE` | `his_case_base_view` | 病例基础视图物理表名；只用于统计同期住院患者总数（发病例次率的分母），不产出病例记录 |
| `LIS_CULTURE_TABLE` / `HIS_DIAGNOSIS_TABLE` / `HIS_OPERATION_TABLE` / `HIS_ANTIBIOTIC_TABLE` / `NURSE_TEMPERATURE_TABLE` | `lis_culture_view` / `his_diagnosis_view` / `his_operation_view` / `his_antibiotic_order_view` / `nurse_temperature_view` | 五张来源视图的**物理表名**；各院命名不同，按院内实际改。只允许标识符形态，不接受任意 SQL 片段 |
| `INFECTION_SCAN_DB_TIMEOUT_S` | `15` | 只读视图单次查询超时上限（秒）；超时报 `LIS_DB_TIMEOUT` 并标出是哪张视图 |
| `INFECTION_SCAN_STEPS_LEDGER` | `data/steps_ledger.jsonl` | 判定链步骤账落点（只增不改）；`replay` 按病例键回放的依据来源 |

### CLI 子命令 / 接口端点

| 命令或路径 | 用途 | 关键参数 |
|------------|------|----------|
| `python3 -m infection_scan.cli scan` | 把一份病原学回报跑成判定行 | `--sample` 单份投递文件；`--inbox` 投递目录；`--api` 集成平台 REST；`--hl7-dir` HL7 落盘目录；`--out` 判定行输出；`--pending-out` 待人工处理清单输出；`--api-snapshot-dir` 原始报文快照目录 |
| `python3 -m infection_scan.cli expr` | 体检并试算一条院内口径表达式 | `--expr` 口径表达式；`--context` / `--context-file` / `--case-file` + `--case-id` 上下文；`--check-only` 只体检不求值；`--list-functions` / `--list-samples` 列出可用函数与示例口径。**口径被拒时退出码为 2**（不是「跑完了」） |
| `python3 -m infection_scan.cli rules` | 查看现行院内口径规则表 | `--as-of` 按某一天看生效期；`--pending-only` 只看待院感科确认的条目；`--json` 机读导出。**口径版本在表头，待确认条目单独标出** |
| `python3 -m infection_scan.cli impact` | 口径升版影响分析：哪些历史候选结论会变 | `--candidates` 历史候选导出（JSONL）；`--new-table` 新口径规则表规格（JSON）；`--recompute` 按新口径重算受影响候选；`--out` 报告路径；`--csv-out` 受影响清单路径。**默认预演，只算不落库** |
| `python3 -m infection_scan.cli doctor` | 部署自检：八项配置与连通性逐项体检（LIS / HIS 只读视图 · 集成平台接口 · 投递目录 · 上报接口 · 本地状态库 · 病例主键密钥 · 出站零写请求） | `--json` 机读输出（巡检脚本用）；`--strict` 告警项也算失败。**只做只读探测**（视图只取列元数据、接口只发 GET），失败项退出码为 1；每项给稳定错误码与一句可操作建议，错误码见 `docs/error-codes.md` |
| `python3 -m infection_scan.cli audit` | 产出件安全审计：交出去之前扫一遍台账导出 / 步骤账 / 周报 / 日志 | `--targets` 要扫的目录或文件（默认取黑名单登记的产出件目录）；`--denylist` 自定义 PII 黑名单路径；`--json` 机读输出。**命中即失败**（退出码 1），打印「文件名 + 行号 + 规则 + 掩码片段」；**只报告不改产出件**（修复是人的动作） |
| `python3 scripts/scan_pii.py` | 产出件 PII 扫描（与 `cli audit` 同一套实现） | `--targets` 要扫的目录或文件；`--denylist` 黑名单路径；`--json` 机读输出；`--quiet` 只给退出码（CI 用）。退出码：0 干净 / 1 有命中 / 2 黑名单或参数错误 |
| `python3 -m infection_scan.cli replay` | 按病例键回放判定链步骤与依据 | `--case-key` 病例主键（**必填**）；`--rule-version` 只回放该口径版本下的步骤；`--ledger` 步骤账 JSONL 路径；`--rerun-facts` 按病例事实 JSONL 重投一次（新结论追加进步骤账，不落候选、不上报）；`--json` 机读输出 |
| `GET /api/ledger` | 上报台账：按监测月份分区列出**已确认 / 已上报**记录 | `period` 监测月份（空 = 全部月份）；`dept` 科室编码；`limit` / `offset` 分页。返回 `items`（每条带 `case_key` / `dept_name` / `verdict` / `basis_ref` / `confirmed_by` / `confirmed_at` / `receipt` / `status` / `rule_version`）、`total`、`periods`（台账里实际出现过的月份）、`statuses`、`warnings`。**草稿 / 退回补录 / 已驳回 / 已撤回不在其中** —— 它们不是监测事实，列进去会让人误以为也进了漏报率的分母 |
| `GET /api/report` | 监测周报：漏报率 + 发病(例次)率 + 已确认例次数 + 科室感染谱 + 逐例回放入口 + 口径版本 | `period` 监测月份。**必备字段缺任一 → 400 且不出稿**（`REPORT_FIELD_MISSING`）；本月口径版本混用 → 409（`REPORT_MIXED_RULE_VERSION`）；`period` 格式非法 → 400 |
| `GET /api/report/export.csv` | 导出逐例清单 CSV（Excel 双击打开不乱码） | `period` 监测月份。`Content-Disposition: attachment`。**导出前过同一份 PII 黑名单，命中就不发出**（`REPORT_EXPORT_PII_BLOCKED`） |
| `GET /api/report/export.html` | 导出完整周报 HTML（单文件，可直接发科室） | `period` 监测月份。`Content-Disposition: attachment`。同样先过 PII 扫描 |
| `python3 -m infection_scan.cli report` | 按监测月份出周报（漏报率 + 发病例次率 + 已确认例次数 + 科室感染谱 + 逐例回放入口 + 12 个月分区） | `--records` 候选台账 JSONL；`--period` 本期监测月份；`--rule-version` 口径版本；`--census` 住院患者数 JSON 或 `--census-from-view`；`--window-months` / `--window-start` 分区窗口（默认连续 12 个月）；`--out` / `--csv-out` / `--html-out` 三份产物落盘；`--json` 机读输出。**必备字段缺任一 → 退出码 2 且不出稿**（`REPORT_FIELD_MISSING`） |
| `python3 scripts/eval_metrics.py` | 复算漏报率与发病例次率（周报数字的公式核对） | `--records` 候选台账 JSONL；`--period` 监测月份；`--census` 住院患者数 JSON 或 `--census-from-view`（从只读住院视图取）；`--rule-version` 口径版本；`--out` 复算结果落盘路径。**失败退出码为 2**（不是「算完了」） |
| `python3 -m infection_scan.cli cluster` | 出科室 × 病原体聚集信号（滑动窗计数；只统计已确认病例） | `--records` 候选台账 JSONL（行内需带观测日期：`observed_on` / `culture_send_date` / `infection_date` / `report_date`）；`--period` 本期监测月份；`--rule-version` 口径版本；`--window-days` / `--threshold` 覆盖口径表里的窗口与阈值；`--exclusive` 阈值按「严格大于」判定（默认「大于等于」）；`--out` Markdown 落盘；`--json` 机读输出。**输入不可用时退出码为 2**（`CLUSTER_*` 错误码） |
| `GET /api/candidates` | 候选列表（按月份 / 科室 / 状态过滤、分页） | `period` 监测月份（`YYYY-MM`）；`dept` 科室编码；`status` 候选状态；`limit` / `offset` 分页。返回 `items` / `total` / `limit` / `offset` / `warnings` |
| `GET /api/meta` | 界面取值面：筛选项与词表 | 返回 `depts`（台账里出现过的科室）、`periods`（出现过的监测月份）、`statuses`（七态词表 + 中文标签）、`verdicts`（结论四值标签）、`inbox_dir`（检验科投递目录）、`rule_version`（生效口径版本）、`page_size`（每页条数）、`outbound_configured`（写回客户端是否已接入）、`error_hints`（界面要用的错误码建议文案，与 `docs/error-codes.md` 同源） |
| `GET /api/candidates/{case_key}` | 单个候选的要素级证据与步骤序列 | 返回 `candidate`（台账行）、`elements`（逐要素结论：结论四值 / 依据条款号 / 来源视图 / 本步耗时 / `triples` 缺口三元组）、`steps`（步骤序列）、`history`（确认留痕）、`legal_actions`（当前可点的动作，界面的按钮启禁只认它）、`warnings` |
| `POST /api/candidates/{case_key}/confirm` | 医师确认：草稿 → 院内事实 | body：`operator`（**必填**）、`reason` |
| `POST /api/candidates/{case_key}/reject` | 医师驳回：不是感染病例（终态） | body：`operator`（**必填**）、`reason`（**必填**） |
| `POST /api/candidates/{case_key}/return` | 退回补录：写明需补哪些要素 | body：`operator`、`reason`、`missing_elements`（后两项**必填**） |
| `POST /api/candidates/{case_key}/withdraw` | 撤回：保留原记录不留行 | body：`operator`、`reason`（后两项**必填**） |
| `POST /api/candidates/{case_key}/report` | 写回院感监测系统 | body：`operator`。**未经确认 → 403 且出站请求数为 0**；出站客户端尚未接入 → 503；写回失败按指数退避重试，重试用尽 → 502 + `OUTBOUND_RETRY_EXHAUSTED`，该候选进顶部告警区待重投 |
| `POST /api/candidates/{case_key}/retry` | 重投：把「登记了要报、没报成」的候选再发一次 | body：`operator`。**没有待重投的回执（还没上报过 / 已报成功）→ 409 且出站请求数为 0**；重投走同一条写回主路径（退避重试 / 幂等键 / 回执台账全部复用），回执台账仍只有一行 |
| `GET /api/alerts` | 顶部告警区：待重投的上报清单 | 返回 `items`（每条带 `error_code` / `peer_error_code` / `attempts` / `severity` / `icon` / `message` / `action`）、`total`、`warnings` |
| `GET /api/stream` | 判定链步骤与候选变更事件流（SSE） | `last_event_id`（或 `Last-Event-ID` 头）断点续传；`limit` 本次最多推几条；`idle_timeout_s` 空闲多久断开。事件类型：`step_done` / `candidate_changed` / `ingest_failed` / `outbound_result`；缓冲区已滚动导致补不齐时先推一条**控制事件** `stream_gap`（写明缺了多少条），界面据此把拿不到结论的步骤标「状态未知，请点回放」 |
| `GET /api/health` | 存活探针（不含业务明细） | — |
| `POST {INFECTION_REPORT_BASE_URL}/api/v1/infection-cases` | 出站写回院感监测系统 | `Authorization: Bearer`；`Idempotency-Key: {case_key}\|{period}\|{rule_version}` |

> 病例主键形如 `04e0a31d4d408a55#1`，**进 URL 路径前要把 `#` 编码成 `%23`**，
> 否则后半段会被当成片段，路径就断了。

### 错误与降级

| 场景 | 表现 | 处理方式 |
|------|------|----------|
| 投递文件缺期望列 | 整批拒收，不入库任何一条 | 错误码 `FILE_MISSING_COLUMN`，信息里给「缺少的列」与「实际列」两份清单；按院内回报单模板补列后重投 |
| 必填列为空（病原体名称 / 住院号 / 住院次数） | 该行不判定 | 错误码 `FILE_MISSING_VALUE`，定位到行号与列名，进待人工处理清单 |
| 回报单里有完全重复的一行 | 自动去重，不产生第二条候选 | 错误码 `FILE_DUPLICATE_ROW`，记去重条数 |
| 空值行（整行只有空格） | 跳过，不静默吞掉 | 错误码 `FILE_EMPTY_ROW`，记行号 |
| 送检 / 回报时间不是合法日期或越界 | 该行不判定 | 错误码 `FILE_BAD_DATE`，记行号与列名 |
| 文件不在或打不开 | 整批拒收 | 错误码 `FILE_NOT_FOUND` / `FILE_UNREADABLE`，可重投 |
| 住院号或住院次数缺失，无法派生病例键 | 该行不判定、不合并到别的住院次 | 记 `FILE_MISSING_VALUE`，判不可判定；住院次数缺失但能按「当前在院」匹配时自动补上并在结论里留痕 |
| 某张来源表没取到（视图不可用 / 本路未接该来源） | 该要素判不可判定，**不按要素缺失报** | 结论里写明「该来源未取到」，来源清单里标「（未取到）」 |
| 投递目录里缺某类上下文文件（诊断 / 手术 / 抗菌药物 / 体温） | 该来源标「未取到」，对应要素判不可判定 | 不拿别的来源顶替、不按「没有」采信；把文件补进投递目录后重投 |
| 药敏整段为空 | 判**不可判定**而不是缺失 | 结论里写明「药敏未回报，不等于药敏阴性」 |
| 药敏结果取值不在 敏感 / 中介 / 耐药 内 | 判**冲突** | 冲突差集随结论落库，供人工核对 |
| 视图字段改名 / 只读账号无权限 / 连接超时 | 该要素判不可判定，不猜列位置 | 稳定错误码 + 期望字段名与实际列名对照；视图标「未取到」，对应要素判不可判定 |
| 集成平台 token 失效（401） | 整批挂起，不拿旧 token 静默重试 | 错误码 `LIS_API_TOKEN_EXPIRED`，提示重新申请 token 后重投 |
| 集成平台请求超时 / 返回 5xx | 已取到的页照常入库，缺失页记「待重取」 | 错误码 `LIS_API_TIMEOUT` / `LIS_API_SERVER_ERROR`，标出页码，可重投 |
| 集成平台响应结构不符 | 该页不采信，不猜字段位置 | 错误码 `LIS_API_BAD_RESPONSE`，该页进待重取页清单 |
| 同一条消息重复投递 | 不产生第二条候选 | 按消息控制号去重，错误码 `LIS_API_DUPLICATE_MESSAGE`，记去重条数 |
| HL7 报文缺段（如无 OBX） | 该报文不入库，其余报文照常 | 错误码 `HL7_MISSING_SEGMENT`，**指明缺哪一段**（病原体与药敏在 OBX 段） |
| HL7 报文不是检验结果类 | 该报文不入库 | 错误码 `HL7_BAD_MESSAGE_TYPE`（只解析 ORU^R01） |
| 模型或外部接口不可达 | 不静默推进任何业务状态 | 出站写回走指数退避重试，超限转 `pending` 并在界面顶部告警（色 + 图标 + 文字三重表达） |
| 上报字段不合契约（必填缺项 / 类型不对 / 取值越界） | **一个字节都不发**，候选仍为已确认未上报 | 错误码 `REPORT_FIELD_MISSING` / `REPORT_FIELD_TYPE_INVALID` / `REPORT_FIELD_ENUM_OUT_OF_DOMAIN`，信息点名字段名与实际取值；字段清单见 `outbound/field_contract.json` |
| 某字段来源不可判定（如风险因素分不清「无」与「未记录」） | 拒绝写回 | 错误码 `REPORT_FIELD_UNDETERMINED`；**不按「无」采信**，请信息科调整视图口径 |
| 未经医师确认就写回 | 出站请求数 0 | 错误码 `REPORT_STATUS_NOT_CONFIRMED`；确认门与出站客户端各一道闸 |
| 上报凭据没配 | 拒绝外发，不落到本地默认端点 | 错误码 `REPORT_CREDENTIAL_MISSING`；补齐 `INFECTION_REPORT_BASE_URL` / `INFECTION_REPORT_TOKEN` 后重启 |
| 上报 token 失效（401 / 403） | 不重试 | 错误码 `REPORT_TOKEN_EXPIRED`；重新申请 token 后重投 |
| 上报被限流（429）/ 服务端 5xx / 请求超时 | 可重投 | 错误码 `REPORT_RATE_LIMITED` / `REPORT_SERVER_ERROR` / `REPORT_TIMEOUT`；**已按指数退避自动重试**（≤2 次，间隔可配） |
| 上报连续失败、退避重试用尽 | 转 `pending`，进界面**顶部告警区** | 错误码 `OUTBOUND_RETRY_EXHAUSTED`；候选**仍是已确认未上报**（仍计入漏报率分子），上报意向待重投；回执台账记重试次数、退避序列与错误码 |
| 对端回了业务错误码（4xx） | **不重试**（重试只会拿到同样的错） | 错误码 `REPORT_PEER_ERROR`，**对端原码原样留档**在回执台账的 `peer_error_code` 列；拿原码找院感监测系统厂商核对 |
| 同幂等键重投上报 | 回执台账里**仍然只有一条**记录 | 幂等键唯一索引 + 写前检查双保险；重投次数往上加（`attempts`），不新增行 |
| 对一条没有待重投回执的候选执行「重投」 | 拒绝外发，出站请求数 0 | 错误码 `OUTBOUND_NOTHING_TO_RETRY`（409）；要上报请先执行「确认并上报」 |
| 上报响应结构不符 / 没有回执号 | **不算已上报** | 错误码 `REPORT_BAD_RESPONSE` / `REPORT_RECEIPT_MISSING`；候选仍为已确认未上报 |
| 口径升版影响分析：新旧口径版本相同 | 算不出升版影响，命令退出码 2 | 错误码 `IMPACT_DIFF_VERSION_SAME`；两张表版本不同再跑 |
| 口径升版影响分析：受影响候选缺病例事实 / 重算失败 | **不拿旧结论冒充新结论** | 错误码 `IMPACT_RECORD_MISSING` / `IMPACT_RECOMPUTE_FAILED`；该候选标「待重算」，补齐病例事实后重跑 |
| 口径升版影响分析：落库时没给操作人 / 没给台账落点 | 拒绝落库 | 错误码 `IMPACT_COMMIT_OPERATOR_REQUIRED` / `IMPACT_SINK_MISSING`；默认就是预演模式，台账一条不动 |
| 院感科自写的口径表达式里有 import / 未定义变量 / 未注册函数 | 该口径**不参与判定**，**不产出「否」的结论** | 稳定错误码（`SANDBOX_IMPORT_FORBIDDEN` / `SANDBOX_NAME_UNDEFINED` / `SANDBOX_FUNCTION_NOT_REGISTERED`）+ 拒绝原因；`expr` 子命令退出码 2；口径须挂在院内口径表里，改完再登记 |
| 周报必备字段缺任一（漏报率 / 已确认例次数） | **不出稿**，退出码 2 | 错误码 `REPORT_FIELD_MISSING`，信息写明缺哪一项与依据条款号（§5.6）；缺漏报率的周报会被当成「本期没有漏报」 |
| 周报本期一条已确认病例都没有 | 周报照出，那一栏写「不适用」 | 漏报率 `status=undetermined_rate` + 文案「本期无已确认病例，漏报率不适用」，**不写 0.00%** |
| 住院视图没覆盖某个监测月份 | 发病(例次)率写「不适用」，漏报率照算 | 该月那一栏写「不适用（住院视图未覆盖该月）」；**不拿候选表反推分母** |
| 同一月份内的记录口径版本不一致 | 该月分区标「本月不复算」，**不挑一版用** | 错误码 `REPORT_MIXED_RULE_VERSION`；本期（周报主段）版本混用则整份周报拒绝（`MIXED_RULE_VERSION`） |
| 候选台账行不是合法 JSON 或缺病例主键 | 整份周报不出 | 错误码 `REPORT_LEDGER_INVALID`，信息点名第几行；台账补齐后重跑 |
| 导出件里扫出可识别明细 | **不发出**，HTTP 409 | 错误码 `REPORT_EXPORT_PII_BLOCKED`；导出前过与 `cli audit` 同一份黑名单；清掉产出件里的可识别字段后重导 |
| 导出时 PII 黑名单读不出来 | **不发出**，HTTP 500 | 错误码 `REPORT_EXPORT_DENYLIST_MISSING`；导不出去比导出去带姓名强 —— 补回黑名单文件再导 |
| 界面渲染周报时炸了（数据取到了但画不出来） | 周报视图显示错态，**错误码与「服务连不上」分开** | 错误码 `REPORT_RENDER_FAILED`；提示「周报数据已取到，导出 CSV / HTML 仍可用」，按 F12 看控制台定位。**不报成 `SERVER_UNREACHABLE`** —— 那会把排查方向带偏（让人去重启服务，而服务好好的） |
| 聚集检测：台账行缺观测日期 | 整批不出信号 | 错误码 `CLUSTER_OBSERVATION_DATE_MISSING`；**不拿监测月份凑时间轴** —— 补上送检日期 / 感染日期后重跑 |
| 聚集检测：一次检测里混了两版口径 | 整批不出信号 | 错误码 `CLUSTER_MIXED_RULE_VERSION`；**不挑一版用**，按同一口径版本重跑 |
| 聚集检测：台账行不是合法 JSON / 文件不可读 | 整批不出信号 | 错误码 `CLUSTER_LEDGER_INVALID`，信息点名第几行 |
| 界面上点了不该点的动作（如重复确认、已确认再驳回） | 拒绝，不改数据 | HTTP **409** + 错误码 `CONFIRM_TRANSITION_ILLEGAL`，文案写清当前状态与允许的动作 |
| 确认动作缺操作人 / 缺理由 / 缺「需补哪些要素」 | 拒绝，不改数据 | HTTP **400** + 错误码 `CONFIRM_OPERATOR_REQUIRED` / `CONFIRM_REASON_REQUIRED` / `CONFIRM_MISSING_ELEMENTS_REQUIRED` |
| 没确认就想写回上报 | 拒绝，**出站请求数保持 0** | HTTP **403** + 错误码 `CONFIRM_GATE_NOT_CONFIRMED`，文案写明「先确认再上报」 |
| 出站写回客户端尚未接入 | 明确说没接上，不假装上报成功 | HTTP **503** + 错误码 `OUTBOUND_CLIENT_NOT_CONFIGURED`，提示配置上报地址与令牌 |
| 界面上查不到这条候选 | 404 + 稳定错误码 | 错误码 `CANDIDATE_NOT_FOUND`；核对病例主键与监测月份后重试 |
| 台账里没有候选 / 候选还没有步骤记录 | **200 + 局部空集** + 一句说明 | 返回 `warnings`；界面显示空态，而不是「服务坏了」 |
| 界面断线后重连 | 漏掉的判定步骤**补齐**再继续推 | 按 `Last-Event-ID` 续传；缓冲区已滚动导致补不齐时先推一条 `stream_gap`，写明缺了多少条 |
| 断线重连后仍补不齐（中间那段事件回不来） | 拿不到结论的那几步标**「状态未知，请点回放」** | **不显示「未开始」或「已判定」的假状态**；面板下方写明「这段事件补不回来」，点回放重跑该病例的判定链 |
| 判定链某一步降级（抛错 / 超时） | 该要素判不可判定，其余要素照常判完 | 错误码 `CHAIN_STEP_TIMEOUT` / `CHAIN_STEP_FAILED`（方块标「降级」并显示稳定错误码与院方可执行的动作）；**其余步骤不受拖累** |
| 部署自检：只读视图连不上 / 视图列名被改 | 该项判 **fail**，退出码 1 | 错误码 `LIS_DB_UNREACHABLE` / `LIS_VIEW_COLUMN_RENAMED`（后者点名期望字段与实际列名）；**只取列元数据、不读数据行** |
| 部署自检：集成平台或上报接口的 token 被拒 | 该项判 **fail**，退出码 1 | 错误码 `LIS_API_TOKEN_EXPIRED` / `REPORT_TOKEN_EXPIRED`；**不拿旧 token 静默重试** |
| 部署自检：投递目录不存在 / 不可读、本地状态库不可写 | 该项判 **fail**，退出码 1 | 错误码 `FILE_INBOX_NOT_FOUND` / `DOCTOR_INBOX_NOT_READABLE` / `DOCTOR_LOCAL_DB_NOT_WRITABLE`；给出可直接执行的一步 |
| 部署自检：病例主键密钥还是开发默认值 | 该项判 **warn**（默认不失败；`--strict` 下退出码 1） | 错误码 `DOCTOR_CASE_KEY_SECRET_DEFAULT`；部署时配 `CASE_KEY_SECRET` |
| 部署自检：体检过程中出现了外发写请求 | 该项判 **fail**（内部不变量被破坏） | 错误码 `DOCTOR_OUTBOUND_WRITE_DETECTED`；体检只发 `GET` 与列元数据探测，写请求计数差值必须为 0 |
| 产出件里出现可识别字段名（表头 / 键名 / 取值位置） | 审计**失败**，退出码 1 | 错误码 `PII_FIELD_NAME` / `PII_FIELD_NAME_IN_VALUE`；报告给「文件名 + 行号 + 列名」，**只报告不改产出件**（静默改值比静默丢字段更危险） |
| 产出件里出现「姓名：张三」这类标签-值写法 | 审计**失败**，退出码 1 | 错误码 `PII_LABEL_VALUE`；片段掩码（报告本身也是产出件，不能再抄一遍原值） |
| 产出件里出现 18 位身份证样式 / 11 位手机号样式 | 审计**失败**，退出码 1 | 错误码 `PII_VALUE_ID_CARD_18` / `PII_VALUE_PHONE_11`；值一律掩码 |
| 产出件里的病例主键不是脱敏形态（手写占位串 / 长度不对） | 审计**失败**，退出码 1 | 错误码 `CASE_KEY_NOT_DESENSITIZED`；期望形态 `<16 位十六进制>#<住院次数>` |

### 对接现有系统

**入站三路（产出同一套内部结构，逐字段一致）**

| 形态 | 取什么 | 凭据来源 | 现状 |
|---|---|---|---|
| 只读 SQL 视图 | LIS 培养 + HIS 诊断 / 手术 / 医嘱 + 护理体温 | `$LIS_DB_*` / `$HIS_DB_*` 环境变量，只读账号 | **已实现**：五视图各自独立查询，只读账号，字段改名 / 无权限 / 超时各有稳定错误码 |
| 文件投递 | 检验科每日 xlsx / csv / .xls 阳性回报，**同一投递目录里可同时放诊断 / 手术 / 抗菌药物 / 体温导出**（按表头列名自动认类型） | 无凭据，目录由 `$INFECTION_SCAN_INBOX` 指定 | **已实现**：合并表头、GB18030 生僻字、Excel 日期序列号、缺列整批拒收、脏行进待人工处理清单；上下文文件缺失时该来源标「未取到」（对应要素判不可判），不猜 |
| 正式接口 / 前置机 | `GET {LIS_BASE_URL}/api/v1/culture-results`；HL7 v2 `ORU^R01` 落盘 | `$LIS_BASE_URL` / `$LIS_TOKEN`（Bearer） | **已实现**：分页拉取（部分成功不把半批当全批）、按消息控制号幂等去重、HL7 段缺失指明缺哪一段 |

**三路逐字段一致**：同一批脱敏病例分别走三条路读进来，产出的内部结构**逐字段相等**（含诊断 / 手术 / 抗菌药物 / 体温四组事实的顺序与内容），由 `tests/test_conformance.py` 卡死；字段清单是机读契约 `src/infection_scan/ingest/case_record_schema.json`，三路共用同一份。

**出站一路（确认后写回院感监测系统）**

| 项 | 约定 |
|---|---|
| 方法与路径 | `POST {INFECTION_REPORT_BASE_URL}/api/v1/infection-cases` |
| 认证 | `Authorization: Bearer $INFECTION_REPORT_TOKEN`（只从环境变量读，代码中无字面量） |
| 幂等 | `Idempotency-Key: {case_key}\|{period}\|{rule_version}`；同一病例同一口径版本重投不产生第二条上报 |
| 请求体字段 | 监测月份 / 住院号 / 住院次数 / 科室 / 床号 / 性别 / 年龄 / 入院出院日期 / 住院天数 / 住院费用 / 疾病诊断 / 疾病转归 / 切口类型 / 感染日期 / 感染诊断 / 感染与原发疾病的关系 / 风险因素 / 标本名称 / 送检日期 / 病原体名称 / 药敏结果 / 抗菌药物使用 / 体温记录（字段规范逐条落盘见 `src/infection_scan/outbound/field_contract.json` 机读契约与 `docs/OUTBOUND.md` 说明） |
| 外部规范字段 | WS 670 扩展字段留占位并显式标注「外部规范引用，待院方核版本号后补齐」，占位字段不出现在请求体中 |
| 人工确认 | 只有经医师确认（`confirmed`）的候选才允许写回；未经确认调用一律拒绝 |

**干跑与脱敏替身**：脱敏替身只出现在 `tests/` 数据层；产品代码里的接口与字段规范就是上面这套真实约定，替换数据源不换代码。

## 典型场景

### 场景 1：院感科周一筛查当日回报

检验科上午把当天的阳性回报丢进投递目录，院感科专职人员想知道哪些该报的还没报。

```bash
# 1) 服务常驻时：把文件放进投递目录
cp 检验科_培养回报_20260309.xlsx inbox/

# 2) 运维通道手动跑一遍（也可由服务自动消费投递目录）
python3 -m infection_scan.cli scan \
  --sample inbox/检验科_培养回报_20260309.xlsx \
  --out out/verdicts.csv

# 3) 看哪些要素缺了
grep -E 'missing|undetermined|conflict' out/verdicts.csv
```

产出：一份带依据条款号的候选清单，缺哪个要素写在 `expected_missing_elements` 列；待人工处理清单另存一份，检验科与信息科分头处理。

### 场景 2：院感科出周报，复算漏报率

```bash
# 按监测月份出周报（漏报率 + 发病例次率 + 已确认例次数 + 科室感染谱 + 逐例回放入口）
python3 -m infection_scan.cli report --records <台账.jsonl> --period 2026-02 \
    --census <住院患者数.json> --window-start 2025-12 \
    --out out/weekly-report-2026-02.md
```

产出：一份 Markdown 周报 + 一份逐例清单 CSV + 一份可直接分发的 HTML。
漏报率与发病例次率按标准公式由**已确认记录**复算（未确认候选不进分母），报告里
标明所用口径版本与统计区间；周报必备的漏报率或已确认例次数缺任一项 → 直接拒绝
出稿并说明缺哪一项；分母为 0 时给「本期不适用」的明确文案，不返回 0 冒充有效值。
末段是连续 12 个月的分区概览（按 (年, 月) 排序，跨年不错序），每个月按**各自
当时的口径版本**复算。

看某一例当时是怎么判的（周报里每条逐例行都带这条命令）：

```bash
python3 -m infection_scan.cli replay --case-key 0002a1b2c3d4e5f6202602#1
```

要**当场核对**这两个数是不是按公式算的，用复算入口（台账导出 + 住院患者数）：

```bash
python3 scripts/eval_metrics.py --records <台账.jsonl> --period 2026-03 \
    --census-from-view
# → 漏报率：50.00%（WS/T 312—2023 §6.2.2 / v2 / 2026-03）；未确认候选 6 条不进分母
# → 医院感染发病(例次)率：28.57%（WS/T 312—2023 附录 A.4.1 / v2 / 2026-03）；分母取自住院视图
```

在**界面**上出稿走的是同一套复算（同一个 `GET /api/report`，界面自己不另算一遍）：

```bash
# 1) 起常驻服务，浏览器打开 http://127.0.0.1:8770/
python3 -m infection_scan.server

# 2) 顶栏切到「监测周报」→ 选监测月份 → 看漏报率与感染谱
# 3) 导出给科室：点「导出 CSV」（逐例清单）或「导出 HTML」（单文件周报）
curl -sS "http://127.0.0.1:8770/api/report?period=2026-02" | head -c 400
curl -sS -o 逐例清单.csv "http://127.0.0.1:8770/api/report/export.csv?period=2026-02"
# → Content-Disposition: attachment; filename="weekly-report-2026-02.csv"
```

界面上还有一张**上报台账**：按监测月份分区列出已确认 / 已上报的记录（病例键、
科室、要素结论、依据条款号、确认人、确认时刻、回执号、状态）。点任意一行展开，
看这条记录完整的要素结论与确认留痕。台账里**只有已确认与已上报** —— 它们才是
漏报率的分子分母，草稿与退回补录不列进去，免得看着像也进了分母。

### 场景 3：责任科室医师补录缺失要素

候选被标成「退回补录」，医师按清单从对应来源补齐后重新判定。

```bash
# 1) 看这条候选当时判成什么、缺哪个要素、缺在哪张表（回放是只读的）
python3 -m infection_scan.cli replay --case-key 2bbe8b318f8031fd#1
# → 病例 2bbe8b318f8031fd#1 · 口径 v2 · 5 步 · 合计 0.2ms · 回放（只读）
#   第 1 步 诊断 → undetermined（依据 WS/T 312—2023 附录 A.2.1@v2；来源 HIS_诊断视图；0.1ms；口径 v2；第 1 次）
#   第 2 步 培养 → undetermined（依据 WS/T 312—2023 附录 A.2.2@v2；来源 LIS_培养视图；0.0ms；口径 v2；第 1 次）
#   ...

# 2) 补录后重新跑一次该病例的判定链
python3 -m infection_scan.cli scan --sample inbox/补录后的回报单.xlsx --out out/verdicts.csv
```

产出：补录后结论按新口径重算；步骤账只增不改，旧结论仍可翻出来对比。

补录前后两次判定可以并排比：`replay --rerun-facts` 按病例事实重投一次，新结论**追加**
进步骤账（旧口径版本的旧结论原样留着），但**不落候选、不登记上报意向** —— 重跑判定
不会变成「又上报了一遍」。

```bash
# 3) 重投一次，与旧结论并排比
python3 -m infection_scan.cli replay --case-key 2bbe8b318f8031fd#1 \
    --rerun-facts tests/samples/语料_病例事实.jsonl
```

### 场景 4：院感科发现同科室同病原体扎堆

周一汇总时想知道「呼吸内科这一周是不是铜绿假单胞菌扎堆了」。产品只出**信号**，
暴发判定与处置按院内流程走，信号不外发。

```bash
# 从导出的台账出聚集信号（台账行需带送检日期 / 感染日期）
python3 -m infection_scan.cli cluster --records <台账.jsonl> --period 2026-02 \
    --rule-version v2 --out out/cluster-signals-2026-02.md
# → 呼吸内科 · 铜绿假单胞菌：2026-02-03 ~ 2026-02-06 窗口内 3 例次
#   （阈值 ≥ 3 例，命中区间累计 3 例次 / 3 例）—— 聚集信号，非暴发结论
```

产出：一条聚集信号（科室 / 病原体 / 命中区间 / 窗口内例次数 / 阈值）+ 参与病例
的脱敏病例键，可点回明细。**没确认的候选不进计数**（还没人看过的不算感染事实）；
**同一住院查了痰液又查血培养只算一例**。

## 输出样例

> 下面是代表性片段；**完整样例**（判定行 / 待人工处理清单 / 终端回显 / 判定链回放 /
> 周报 / 上报台账 / 逐例清单 / 聚集信号 / doctor 自检 / 金标准混淆矩阵）见
> [`docs/examples.md`](docs/examples.md)。

### 判定行（`out/verdicts.csv`）

每行一条要素级判定：结论四值 + 依据条款号 + 读过的来源视图 + 本步耗时。

```csv
case_key,element,verdict,basis_ref,source_views,duration_ms,detail,expected_missing_elements
5c7fb27b2496b3de#1,培养,missing,WS/T 312—2023 附录 A.2.2@v1,文件投递:培养回报_真实形态.xlsx,0.001,缺少必需要素：送检日期,送检日期,
2bbe8b318f8031fd#1,培养,complete,WS/T 312—2023 附录 A.2.2@v1,文件投递:培养回报_真实形态.xlsx,0.004,培养要素齐备：病原体培养标本名称 / 送检日期 / 病原体名称 / 药物敏感试验结果,,
```

### 待人工处理清单（`out/pending_ingest.csv`）

三路取数的失败都落成同一张表：稳定错误码 + 载体定位（视图名 / 文件名+行列 /
接口路径）+ 是否整批拒收 + 能否重投 + 处理建议，检验科与信息科分头处理。

```csv
来源类型,来源,行号,列名,原因码,说明,整批拒收,可重投,发生时刻,处理建议
文件投递,培养回报_真实形态.xlsx,12,病原体名称,FILE_MISSING_VALUE,必填字段为空：病原体名称,否,否,2026-11-30 16:40:25,在源文件的该行该列补上取值后重新投递
文件投递,培养回报_真实形态.xlsx,14,,FILE_EMPTY_ROW,空值行：无任何有效字段,否,否,2026-11-30 16:40:25,删除该空行后重新投递
```

### 终端回显

```bash
$ python3 -m infection_scan.cli scan --sample "tests/samples/培养回报_真实形态.xlsx" --out out/verdicts.csv
可用病例事实：6 条；判定行：6 条 → out/verdicts.csv
待人工处理：4 条 → out/pending_ingest.csv
  complete: 4 / missing: 1 / undetermined: 1
  ! FILE_MISSING_VALUE 第 12 行 病原体名称 必填字段为空：病原体名称
  ! FILE_EMPTY_ROW 第 14 行  空值行：无任何有效字段
```

### 判定链回放（`python3 -m infection_scan.cli replay --case-key <病例键>`）

回放**只读**：不写台账、不改候选状态、不触发上报。每一步列出结论四值、依据条款号、
读过的来源视图与本步耗时。

```
病例 b39237b0b6a36cc4#1 · 口径 v2 · 5 步 · 合计 0.2ms · 回放（只读）
  第 1 步 诊断 → undetermined（依据 WS/T 312—2023 附录 A.2.1@v2；来源 HIS_诊断视图；0.1ms；口径 v2；第 1 次）
  第 2 步 培养 → undetermined（依据 WS/T 312—2023 附录 A.2.2@v2；来源 LIS_培养视图；0.0ms；口径 v2；第 1 次）
  ...
```

### 周报（`out/weekly-report-2026-02.md`）

周报里每个数都标着依据条款号、口径版本与统计区间；末段是连续 12 个月的分区
概览（按 (年, 月) 排序，跨年不错序），每个月按各自当时的口径版本复算。

```markdown
| 指标 | 数值 | 依据 | 口径版本 | 统计区间 |
|------|------|------|----------|----------|
| 漏报率 | 50.00% | WS/T 312—2023 §6.2.2 | v2 | 2026-02 |
| 医院感染发病(例次)率 | 14.29% | WS/T 312—2023 附录 A.4.1 | v2 | 2026-02 |

| 病例键 | 科室 | 状态 | 病原体 | 回放入口 |
|------|------|------|--------|----------|
| 0002a1b2c3d4e5f6202602#1 | 血液科 | reported | 肺炎克雷伯菌 | `python3 -m infection_scan.cli replay --case-key 0002a1b2c3d4e5f6202602#1` |
```

### 上报台账（`GET /api/ledger`）

台账只列**已确认 / 已上报** —— 它们是漏报率与发病(例次)率的分子分母。草稿、
退回补录、已驳回、已撤回不是监测事实，不列进去。

```json
{
  "items": [
    {"case_key": "1857c62c953c397e#3", "period": "2026-02", "dept_name": "泌尿外科",
     "verdict": "undetermined", "basis_ref": "WS/T 312—2023 附录 A.2.2@v2",
     "status": "confirmed", "confirmed_by": "院感监测员-演示", "rule_version": "v2"}
  ],
  "total": 12, "periods": ["2026-01", "2026-02"], "statuses": ["confirmed", "reported"]
}
```

### 周报逐例清单（`GET /api/report/export.csv`）

导出件**不含姓名 / 床号 / 身份证**：导出前过与 `cli audit` 同一份 PII 黑名单，
命中就不发出。拿到文件后可再复扫一遍：

```csv
case_key,period,dept_name,status,episode_count,receipt,pathogen_names
1857c62c953c397e#3,2026-02,泌尿外科,confirmed,1,,阪崎肠杆菌
56019b1b0e0008d6#1,2026-02,血液净化中心,reported,1,RCPT-DEMO-d6#1,大肠埃希菌
```

### 聚集信号（`out/cluster-signals-2026-02.md`）

```markdown
> 口径版本 v2｜滑动窗 7 天｜阈值 ≥ 3 例
> **聚集信号，非暴发结论**。不外发：信号只进界面与周报，暴发判定与处置按院内暴发处置流程走。

| 科室 | 病原体 | 命中区间 | 窗口内例次数 | 阈值 |
|------|--------|----------|--------------|------|
| 呼吸内科 | 铜绿假单胞菌 | 2026-02-03 ~ 2026-02-06 | 3 | ≥ 3 例 |
```

### 部署自检（`python3 -m infection_scan.cli doctor --json`）

八项配置与连通性逐项体检，**只做只读探测**（视图只取列元数据、接口只发 GET），
体检期间出站写请求计数必须为 0；失败项退出码为 1，每项带稳定错误码与一句可执行建议。

```json
{"counts": {"fail": 5, "warn": 1, "ok": 2}, "exit_code": 1,
 "checks": [{"check": "lis_db", "title": "LIS 只读视图", "status": "fail",
             "code": "LIS_DB_CREDENTIAL_MISSING",
             "hint": "在部署环境的 .env 中补齐该只读账号配置后重启服务"}]}
```

### 金标准混淆矩阵（`reports/gold-matrix.md`）

判定质量只认人工标注的 `tests/gold/` 夹具；`tests/stress/` 是生成器造的压力集，
**不参与通过判定**，其命中率不得当作产品准确率。

| 指标 | 数值 | 门槛 |
|------|------|------|
| precision | 0.9892 | ≥ 0.90 |
| recall | 0.9892 | ≥ 0.85 |
| 拒判率 | 0.4301 | ≥ 0.10（刻意安全阀：证据不足宁可拒判） |
| 依据条款号一致率 | 0.9570 | — |

误判逐条清单见 `reports/gold-errors.md`（当前 1 条：`GOLD-0023`，属夹具事实缺陷，
内核不为凑指标改口径，留待标注组按仲裁记录复核）。

## 概念 / 实测对照

### 视觉目标

视觉目标卡见 [`docs/concepts/视觉目标卡.md`](docs/concepts/视觉目标卡.md)：三栏布局（左栏入口 / 中栏候选表格为唯一主角 / 右栏要素级证据卡）、判定进度带逐格点亮、每行末尾一枚要素缺口小方块。配色与字号遵循本项目自带的设计基线（令牌唯一真源 `web/static/tokens.css`，完整说明见 [`docs/DESIGN.md`](docs/DESIGN.md)），主色 `#175CD3`，语义四色（成功 / 警告 / 危险 / 信息）只做状态表达，且状态一律「颜色 + 图标 + 文字」三重表达。运行环境不具备图像生成能力，因此**只保留结构化视觉目标卡，不放任何概念图**，避免用效果图冒充真实界面。

### 实测证据

**接上真实候选数据后的主屏**（本机 Chromium 打开**常驻服务**渲染，采集命令 `python scripts/capture_main_screen.py`；数据来自确定性语料跑真判定链 + 真确认门，不是手写的假行）：

![漏报候选列表（真实数据，1440 档）](docs/screenshots/main-01-candidates-1440.png)

![空态：筛选无命中时给「清空筛选」的下一步动作（1440 档）](docs/screenshots/main-02-empty-1440.png)

![错态：稳定错误码 + 院方可执行的动作（1440 档）](docs/screenshots/main-06-error-1440.png)

![1024 档：证据卡折到表格下方](docs/screenshots/main-03-candidates-1024.png)

![768 档：单列，候选表格仍排第一](docs/screenshots/main-04-candidates-768.png)

![390 档：只留 病例键 / 要素结论 / 状态 三列，徽标完整不裁切](docs/screenshots/main-05-candidates-390.png)

骨架阶段的**真实渲染**（本机 Chromium 打开 `web/static/index.html` 真实绘制，采集命令 `python scripts/capture_skeleton_screenshots.py`）：

![主屏三栏（骨架占位行，1440 档）](docs/screenshots/skeleton-01-main-1440.png)

![空态（1440 档）](docs/screenshots/skeleton-02-empty-1440.png)

![错态（1440 档）](docs/screenshots/skeleton-04-error-1440.png)

**写回失败待重投（真实服务 + 真 HTTP 协议替身，对端持续 503，退避重试用尽）**：

![顶栏「写回失败待重投 1 条」](docs/screenshots/pending-alert-live.png)

![顶部告警区展开：错误码 + 建议动作](docs/screenshots/pending-alert-expanded.png)

**判定链进度带 · SSE 逐步点亮**（采集命令 `python scripts/capture_chain_band.py`；真语料 → 真判定链 → 真事件总线 → 真 SSE → 真浏览器渲染，判定链在服务运行期间跑）：

![判定链五格按序点亮，每格带本步耗时与依据条款号](docs/screenshots/chain-01-progress-1440.png)

![展开某一步的来源视图清单](docs/screenshots/chain-02-detail-1440.png)

![事件丢了时标「状态未知，请点回放」，不显示假状态](docs/screenshots/chain-03-unknown-1440.png)

**要素级证据卡 + 四个确认动作**（采集命令 `python scripts/capture_evidence_card.py`；真语料 → 真判定链 → 真台账 → 真 REST → 真浏览器渲染）：

![证据卡：冲突差集、缺在哪张表、依据条款号、五要素明细与四个动作按钮](docs/screenshots/evidence-01-card-1440.png)

![「退回补录」表单：确认人 / 理由 / 需补要素（勾选清单来自证据卡的缺口明细）](docs/screenshots/evidence-02-form-1440.png)

![写回失败告警条：错误码 + 建议动作 + 「重试写回」按钮](docs/screenshots/evidence-03-alert-1440.png)

**上报台账 + 监测周报**（采集命令 `python scripts/capture_ledger_report.py`；真语料 → 真判定链 → 真确认门 → 真写回路径（回执台账 / 幂等键 / 退避重试全部真代码，只把「发到院感监测系统」那一跳换成本地替身）→ 真 REST → 真浏览器渲染）：

![上报台账：按监测月份分区列出已确认 / 已上报记录（1440 档）](docs/screenshots/ledger-01-ledger-1440.png)

![1024 档：确认时刻一列折进行详情，值不丢](docs/screenshots/ledger-02-ledger-1024.png)

![768 档：依据条款号 / 确认人 / 回执号折进行详情](docs/screenshots/ledger-03-ledger-768.png)

![390 档：只留 病例键 / 要素结论 / 状态 三列，徽标完整不裁切](docs/screenshots/ledger-04-ledger-390.png)

![监测周报：漏报率 62.50%（分子 5 / 分母 8）+ 科室感染谱 + 逐例回放入口（1440 档）](docs/screenshots/ledger-05-report-1440.png)

![768 档：周报单列](docs/screenshots/ledger-06-report-768.png)

![390 档：周报指标卡竖排](docs/screenshots/ledger-07-report-390.png)

**七态 × 四视口**（采集命令 `python scripts/capture_ui_states.py`；每一态都**真实触发**：悬停是真 hover、按下是鼠标不松手、焦点是真按 Tab 键走出来的、加载是把 fetch 变慢 2.6 秒、错是**真的把服务停掉**再取数）：

![满数据主屏（1440 档）](docs/screenshots/states-01-default-1440.png)

![加载态：骨架屏 + 区域 aria-busy](docs/screenshots/states-05-loading-1440.png)

![空态：给下一步动作，不是一张空表](docs/screenshots/states-07-empty-1440.png)

![错态：稳定错误码 SERVER_UNREACHABLE + 院方可执行的动作](docs/screenshots/states-10-error-1440.png)

![焦点可见：2px 主色焦点环（真按 Tab 键走出来的）](docs/screenshots/states-14-focus-1440.png)

![禁用态：四个动作按钮全部禁用，各带 title 说明为什么不能点](docs/screenshots/states-16-disabled-1440.png)

**真实终端会话与导出件**（采集命令 `python scripts/capture_screenshots.py`；下列为终端回显与导出文件的**真实内容**，未编辑；完整文件在 `docs/screenshots/`）：

`docs/screenshots/terminal-02-scan.txt` —— 主语料一次扫描的真实回显（406 条判定行 + 111 条待人工处理，逐条带行号）：

```
来源：语料_主集_真实形态.xlsx
取数判定：表头行：第 2 行
本批可用：是
可用病例事实：406 条；判定行：406 条 → out/verdicts.csv
待人工处理：111 条 → out/pending_ingest.csv
  complete: 308
  conflict: 11
  undetermined: 87
  ! FILE_MISSING_VALUE 第 115 行 病原体名称 必填字段为空：病原体名称
  ! FILE_EMPTY_ROW 第 127 行  空值行：无任何有效字段
```

`docs/screenshots/terminal-01-doctor.txt` —— 部署自检的真实回显（未配院内凭据时的样子；每项给稳定错误码 + 一句可执行建议，体检全程出站写请求 0 次）：

```
  [fail] LIS 只读视图
         说明：视图 LIS_培养视图 不可用：LIS 只读连接串或账号未配置
         错误码：LIS_DB_CREDENTIAL_MISSING
         建议：在部署环境的 .env 中补齐该只读账号配置后重启服务
  [warn] 病例主键密钥
         说明：CASE_KEY_SECRET 未配置，用的是开发期默认串
         错误码：DOCTOR_CASE_KEY_SECRET_DEFAULT
  [ok  ] 体检过程未产生写请求
         说明：出站写请求计数保持 0（体检只做只读探测）

  自检结论：8 项检查，2 项正常、1 项告警、5 项失败
  本次体检只做只读探测，出站写请求 0 次。
```

`docs/screenshots/terminal-03-sse-stream.txt` —— 判定链事件流的真实 SSE 回显（每步一条 `step_done`，带依据条款号与本步耗时）：

```
id: 1
event: step_done
data: {"basis_ref": "WS/T 312—2023 附录 A.2.1@v2", "case_key": "146075970801fa32#1", "element": "诊断", "verdict": "complete", "duration_ms": 0.99, ...}
```

`docs/screenshots/export-03-verdicts.csv` —— 真实导出的判定行（含 `conflict_detail` / `rule_id` / `rule_version` 三列）：

```csv
case_key,element,verdict,basis_ref,source_views,duration_ms,detail,expected_missing_elements,conflict_detail,rule_id,rule_version
b39237b0b6a36cc4#1,培养,undetermined,WS/T 312—2023 附录 A.2.2@v2,文件投递:语料_主集_真实形态.xlsx,0.007,药敏整段为空：药敏未回报，不等于药敏阴性，无法判定药敏结果是否齐备。,,,R2-CULTURE-SUSCEPTIBILITY,v2
056b764b321c7a7c#1,培养,complete,WS/T 312—2023 附录 A.2.2@v2,文件投递:语料_主集_真实形态.xlsx,0.005,培养要素齐备：病原体培养标本名称 / 送检日期 / 病原体名称 / 药物敏感试验结果,,,R2-CULTURE-CORE,v2
```

`docs/screenshots/export-01-weekly-report-cases.csv` —— 真实导出的周报逐例清单（Excel 双击打开不乱码，带 BOM 与逐例回放命令）：

```csv
case_key,period,dept_code,dept_name,status,episode_count,receipt,pathogen_names,replay_command
146075970801fa32#1,2026-01,0301,呼吸内科,reported,1,RCPT-DEMO-32#1,铜绿假单胞菌,python -m infection_scan.cli replay --case-key 146075970801fa32#1
```

`docs/screenshots/export-02-weekly-report-body.html` —— 真实导出的单文件 HTML 周报（可直接发科室，样式与界面共用同一套令牌）。

> **诚实标注**：上面按出现顺序是**接上真实候选数据的主屏 6 张（1440 / 1024 / 768 / 390 + 空态 + 错态）**、骨架阶段 3 张、写回失败待重投 2 张、判定链进度带 3 张、要素级证据卡与四操作 3 张、上报台账与监测周报 7 张、七态 × 四视口 6 张（仓库里另有 11 张七态 × 四视口的分档截图，见 [`docs/screenshots/README.md`](docs/screenshots/README.md)），再加 6 项真实终端会话与导出件 —— **除骨架那 3 张外全部是接上真数据后的实测渲染**，骨架那 3 张的表格是占位行，这一点不混说。判定链进度带已接上 SSE 逐步点亮（五格按序点亮、带本步耗时与依据条款号、丢事件标「状态未知，请点回放」）；要素级证据卡已接上真实证据（结论四值、冲突差集、缺在哪张表、依据条款号、每步来源视图与耗时、确认留痕），四个确认动作按确认门状态机的 `legal_actions` 启禁，操作后回读并与事件流交叉核对；上报台账只列已确认 / 已上报（漏报率的分子分母），周报的数全部由服务端按 §6.2.2 复算、界面不自己算，四档宽度实测页面级与表格容器级都不横向滚动、状态徽标不被裁切；七态逐态实测，焦点环画得出来（脚本读计算样式断言 `outline-style: solid`），悬停底色真的变了（脚本比对悬停前后的计算底色）。目标卡写的是「左侧 240px 固定导航栏、判定进度带在内容区上方横排」，实测是顶栏导航 + 中栏竖排判定链（理由：左侧栏会吃掉 1024 档的表格宽度）。差距清单逐条写在 [`docs/screenshots/README.md`](docs/screenshots/README.md)，不生成「事后效果图」去抹平差距。

## 架构与数据流

```
  入站三路（同一套内部结构，逐字段一致）
  ┌──────────────────────┬──────────────────────┬──────────────────────┐
  │ ① 只读 SQL 视图      │ ② 检验科文件投递     │ ③ 集成平台 / 前置机  │
  │ LIS 培养 + HIS 诊断  │ xlsx / csv 阳性回报  │ REST + HL7 v2 ORU^R01│
  └──────────┬───────────┴──────────┬───────────┴──────────┬───────────┘
             └──────────────┬───────┴──────────────┬───────┘
                            ▼                      ▼
                 ┌───────────────────────────────────────┐
                 │ 归一化：→ 统一 CaseRecord              │
                 │ 病例键 = HMAC(住院号) + 住院次数        │
                 │ 同号不同次判两例；字段缺失显式置空       │
                 └───────────────┬───────────────────────┘
                                 ▼
                 ┌───────────────────────────────────────┐
                 │ 判定链（有界多步，单步失败不中断整批）  │
                 │ 诊断 → 培养 → 手术 → 抗菌药物 → 体温    │
                 │ 每步结论 + 依据条款号 + 来源清单 + 耗时 │
                 └───────────────┬───────────────────────┘
                                 │  每判完一步 → 事件总线 → SSE 逐条推给界面
                                 ▼
                 ┌───────────────────────────────────────┐
                 │ 差异比对：与已上报台账按幂等键对账      │
                 │ → 漏报候选（带要素级证据）+ 科室感染谱 │
                 └───────────────┬───────────────────────┘
                                 ▼
                 ┌───────────────────────────────────────┐
                 │ 人工确认门：确认 / 驳回 / 退回补录      │
                 │ 系统不自动推进，确认人 + 确认时刻留痕   │
                 └───────────────┬───────────────────────┘
                                 ▼
                 ┌───────────────────────────────────────┐
                 │ 写回院感监测系统 → 回执入台账          │
                 │ POST /api/v1/infection-cases           │
                 │ 幂等键 case_key|period|rule_version    │
                 └───────────────┬───────────────────────┘
                                 ▼
                 ┌───────────────────────────────────────┐
                 │ 周报：漏报率（§6.2.2）+ 发病例次率     │
                 │ 分子分母均只取已确认记录               │
                 └───────────────┬───────────────────────┘
                                 ▼
                 ┌───────────────────────────────────────┐
                 │ 聚集信号：科室 × 病原体滑动窗          │
                 │ 只计数已确认记录 · 只出信号不下结论    │
                 │ 非暴发结论 · 不外发（只进界面与周报）  │
                 └───────────────────────────────────────┘
```

### 关键不变量

- **幂等键**：`case_key|period|rule_version`；同一标本重复投递、同一病例同一口径版本重跑，都不产生第二条候选。
- **同号不同次**：住院号相同但住院次数不同判为两例，绝不合并；住院号缺失时拒判挂起，不猜、不并到别的住院次。
- **状态迁移有校验**：候选草稿 / 已确认 / 已上报三种状态不可混写，非法迁移被拒并返回稳定错误码；**未经医师确认的候选调上报接口，出站请求发不出去（计数为 0）**；撤回只改状态留理由，原行不删。
- **失败不静默改数据**：解析失败、字段缺失、接口异常一律落稳定错误码与待人工处理清单；该拒判就拒判（药敏整段为空判不可判定，不猜成阴性）。
- **产出件无患者可识别明细**：只落脱敏病例键、要素级结论与依据条款号；姓名、床号、身份证不进入日志、导出件与截图。
- **聚集信号只计数已确认记录**：未经医师确认的候选不是感染事实，不进聚集计数；同一住院查了痰液又查血培养只算一例；滑动窗在同一个病例上滑过多次只计一次。

## 安全与合规边界

- **只判要素齐备性，不下诊断**：本系统判断的是「监测要素是否齐备、来源是否冲突」，**不输出诊断结论、不给治疗建议**。是否发生医院感染属临床判断，由院感医师结合病历与临床调查确认。
- **不自动上报**：未经医师确认的候选不得写回院感监测系统；系统不自动签名、不代签。
- **不写 HIS / LIS**：读侧一律只读账号，写侧只走院感监测系统的上报接口。
- **产出件脱敏**：病例键为脱敏派生值；姓名、床号、身份证不进入任何日志、导出件与截图。
- **交出去之前先过一道机器审计**：台账导出、步骤账、周报、逐例清单、待人工处理清单、运行日志按**字段名口径 + 值形态口径**两种口径扫一遍，命中即非零退出码（`PII_*` / `CASE_KEY_NOT_DESENSITIZED`），报告给「文件名 + 行号 + 掩码片段」。**只报告、不改产出件** —— 静默改值比静默丢字段更危险，改过的数据没人知道被改过，修复是人的动作。
- **聚集信号不外发**：科室 × 病原体的聚集提示只进界面与周报，按院内暴发处置流程走，不由系统下暴发结论。

## 验收与自检

| 验收项 | 命令 | 期望结果 |
|--------|------|----------|
| 自检用例全绿 | `python3 -m pytest tests/` | 1575 passed |
| 判定链按序点亮 | `python3 -m pytest tests/test_sse_stream.py` | 17 passed：五格按序点亮（真浏览器 + 真 SSE）、事件字段齐全、**丢事件标「状态未知，请点回放」而非假状态** |
| 证据卡与四操作 | `python3 -m pytest tests/test_confirm_ui.py` | 27 passed：四个动作的可用性矩阵按状态启禁（真浏览器）、确认后状态与留痕刷新、写回失败告警条出现（错误码 + 建议动作 + 重试按钮）、非法迁移 409 / 缺必填项 400、未经确认不外发 |
| 台账视图 + 周报导出 + 四档响应式 | `python3 -m pytest tests/test_report_view.py` | 44 passed：台账只列已确认 / 已上报；周报接口字段齐全（漏报率 + 发病例次率 + 已确认例次数 + 科室感染谱 + 逐例回放入口 + 口径版本）；导出 CSV / HTML 与接口**逐字节一致**且过 PII 扫描 0 命中；四档宽度下页面级与表格容器级都不横向滚动、状态徽标不裁切（真浏览器）；两张周报表不共用列类名（窄屏折叠不串台） |
| 台账与周报的真实渲染 | `python3 scripts/capture_ledger_report.py` | 落 7 张真实渲染截图（台账 1440 / 1024 / 768 / 390 + 周报 1440 / 768 / 390），逐档断言无页面级与容器级横向滚动 |
| 一条命令出判定行 | `python3 -m infection_scan.cli scan --sample "tests/samples/培养回报_真实形态.xlsx" --out out/verdicts.csv` | 退出码 0，`out/verdicts.csv` ≥ 1 行且 `basis_ref` 非空 |
| 结论四值语义 | `python3 -m pytest tests/test_scan_slice.py` | 齐备 / 缺失 / 不可判定三值各自命中；药敏整段为空判不可判定 |
| 脏数据有坐标 | `python3 -m pytest tests/test_scan_slice.py` | 重复行 / 缺列 / 空值行各有稳定错误码与行号列名 |
| 病例键脱敏且分次 | `python3 -m pytest tests/test_scan_slice.py` | 同住院号不同住院次数两键不同；键中不含住院号原文 |
| 产出件无患者可识别明细 | `python3 -m pytest tests/test_scan_slice.py` | 判定行与待人工处理清单中无姓名 / 床号 / 身份证字段 |
| 样例数据可重生成 | `python3 scripts/make_sample_xlsx.py` | 重新生成 `tests/samples/` 下两份脱敏样例 |
| 入站③接口与 HL7 行为 | `python3 -m pytest tests/test_api_adapter.py` | 401 / 超时 / 部分成功 / 幂等重投 / HL7 段缺失各 ≥1 例；错误码稳定；已取到的页照常入库 |
| 三路取数逐字段一致 | `python3 -m pytest tests/test_conformance.py` | 12 passed：同一批 60 例三路读出逐字段相等（含诊断 / 手术 / 抗菌药物 / 体温四组顺序与内容） |
| 摄入失败统一登记 | `python3 -m pytest tests/test_ingest_failures.py` | 11 passed：三路失败各 ≥1 例，错误码稳定、定位到视图名或行列；3 行脏 + 20 行正常 → 20 行照常入库、3 行进清单 |
| 界面骨架与四态 | `python3 scripts/capture_skeleton_screenshots.py` | 落 7 张真实渲染截图（1440 / 1024 / 768 / 390 四档 + 空 / 错 / 加载三态），每档断言无页面级横向滚动 |
| 七态 × 四视口实测 | `python3 scripts/capture_ui_states.py` | 落 17 张真实渲染截图；七态逐态**真实触发**（悬停/按下/焦点/禁用/加载/空/错）；每档断言无页面级横向滚动，焦点环断言 `outline-style: solid`，悬停断言底色真的变了 |
| 界面代码层纪律 | `python3 scripts/audit_ui.py` | 退出码 0：裸色值 / 裸 px 字号 / 裸 px 间距 / emoji 图标 / 缺 `:focus-visible` / 缺降级块 全部 0 命中；`--self-test` 证明扫描器非恒真 |
| 配色对比度（浅色 + 深色） | `python3 scripts/check_contrast.py` | 退出码 0：两套色板各 19 对实测，文字 ≥ 4.5:1、非文本 ≥ 3:1 全部达标（浅色最低 5.20:1 / 深色最低 5.38:1） |
| 界面审计报告 | `docs/UI_AUDIT.md` | 逐项结论随仓库落盘：裸色值 / emoji 图标 / 焦点态 / 降级块全部 0 命中；用 `python3 scripts/audit_ui.py` 可重跑复现 |
| 金标准夹具合规 | `python3 -m pytest tests/test_gold_schema.py` | 合法行零问题；每类非法行被判出对应错误码（校验器非恒真） |
| 判定链有界与降级 | `python3 -m pytest tests/test_chain_runner.py` | 30 passed：步数用尽显式报错、单步异常只降级该步、其余要素照常、单步超时降级并继续、逐步推送顺序正确 |
| 与朴素做法逐条对拍 | `python3 scripts/bench_checkers.py` | 93 例人工标注上引擎判对 92（precision 0.9892 / 拒判率 0.4301）；跨来源取值打架的 3 例引擎全查出、朴素做法全漏；应判不出的 40 例引擎拒判 40、朴素做法误判 40 |
| 漏报率 / 发病例次率可复算 | `python3 scripts/eval_metrics.py --records tests/fixtures/台账样例_候选状态.jsonl --period 2026-02 --census tests/fixtures/住院患者数样例.json` | 退出码 0：漏报率 50.00%（§6.2.2 / v2 / 2026-02，未确认候选 6 条不进分母）、发病例次率 28.57%（附录 A.4.1，分母 7 人取自住院视图） |
| 复算纪律（分母为 0 / 跨版本 / 分母不反推） | `python3 -m pytest tests/test_metrics.py tests/test_census.py` | 55 passed：分母为 0 判「不适用」不返回 0；跨口径版本混算报 `MIXED_RULE_VERSION`；住院患者总数取不到报错不从候选表反推 |
| 周报字段齐全 + R9 出稿闸门 | `python3 -m pytest tests/test_report.py` | 29 passed：必备字段缺任一 → `REPORT_FIELD_MISSING` 且不出稿；分母为 0 → 「不适用」不写 0；未确认候选不进分母 |
| 12 个月分区查询与跨年排序 | `python3 -m pytest tests/test_report.py` | 12 个月分区顺序按 (年, 月)，`2025-12` → `2026-11` 跨年不错序；不补零月份（`2026-9`）排序正确；空月份占格；各月按各自口径版本复算，混版本月份标「本月不复算」 |
| 周报端到端出稿 | `python3 -m infection_scan.cli report --records tests/fixtures/台账样例_12个月.jsonl --period 2026-02 --rule-version v2 --census tests/fixtures/住院患者数样例_12个月.json --window-start 2025-12 --out out/weekly-report-2026-02.md` | 退出码 0：漏报率 50.00%（§6.2.2 / v2 / 2026-02，未确认候选 1 条不进分母）、发病例次率 14.29%（附录 A.4.1，分母 14 人取自住院视图）；落 Markdown / CSV / HTML 三份产物；12 个月分区齐全 |
| 与人工基线对照 | `python3 scripts/bench_manual_baseline.py` | 30 例上人工中位 35.0 分钟/例（占位值·待实测）vs 产品中位 0.05 毫秒/例；三值样本一致率 0.9524、「信息不全」样本拒判一致率 1.0000；差异 1 条逐条带来源；占位值单列在「待实测清单」 |
| 聚集信号：窗口边界与去重 | `python3 -m pytest tests/test_cluster.py` | 50 passed：窗口 / 阈值 / 阈值含等号三项来自口径规则表且已版本化；恰好等于阈值按声明的包含关系处理；跨窗样本只计一次；同一病例多标本只计一次；未确认候选不计入；跨版本混算被拒 |
| 聚集信号不外发 | `python3 -m pytest tests/test_cluster_no_outbound.py` | 8 passed：检测与渲染期间出站调用计数为 0；AST 断言无 urllib / httpx / requests / socket 能力 |
| 确认门：非法迁移被拒 | `python3 -m pytest tests/test_state_machine.py tests/test_confirm_gate.py` | 59 passed（状态机 43 + 闸门 16）：13 组非法迁移逐条返回稳定错误码（草稿直跳已上报 / 已上报回退成已确认 / 重复确认 / 终态复活全被拒）；合法路径草稿→已确认→已上报每步留操作人、时刻与依据；退回补录须带需补要素、未补齐不放行；撤回后原候选行仍在（不物理删除） |
| 聚集信号端到端 | `python3 -m infection_scan.cli cluster --records tests/fixtures/台账样例_聚集信号.jsonl --period 2026-02 --rule-version v2` | 退出码 0：呼吸内科铜绿假单胞菌 + 重症医学科鲍曼不动杆菌两条信号（各 3 例）；神经内科 2 例未达阈值不出信号；落 `out/cluster-signals-2026-02.md` |
| 未经确认不外发 | `python3 -m pytest tests/test_confirm_gate.py` | 未确认候选调用上报 → 出站客户端调用计数 **0**；写回失败 → 上报意向转 `pending` 且候选仍「已确认未上报」；重复上报不重复外发；系统不自动推进 |
| 实时主屏：候选表格接真数据 | `python3 -m pytest tests/test_ui_main_screen.py tests/test_ui_skeleton.py` | 42 passed：筛选参数名对着 FastAPI 路由签名逐字相等；表头 8 列 = 每行 8 个单元格；加载 / 空 / 错 / 禁用四态各有真实插槽；四值结论与六种状态各配图标 + 中文标签；`/api/meta` 的建议文案与错误码注册表逐条相等；界面 0 裸色值 / 0 emoji / 只用本地图标 |
| 常驻服务：确认门 + 事件流 | `python3 -m pytest tests/test_api.py` | 20 passed：四个确认动作的合法与非法路径（非法迁移 409、缺操作人/理由/需补要素 400）、列表过滤与分页、详情带要素级结论与步骤序列、SSE 事件顺序与五个字段齐备、断线重连按 `Last-Event-ID` 补齐、缓冲区滚动时先给缺口说明、静态页与 `/api/health` 可访问 |
| 未经确认不外发（服务层） | `python3 -m pytest tests/test_api_no_autopush.py` | 5 passed：跑判定链 / 读列表 / 读详情期间出站调用计数 **0** 且事件流里没有 `outbound_result`；未确认就写回 → 403 + `CONFIRM_GATE_NOT_CONFIRMED` + 出站计数 0；AST 断言服务层无 urllib / httpx / requests / socket 能力；**反向对照**：确认之后写回确实拿到回执号 |
| 写回失败可恢复 | `python3 -m pytest tests/test_outbound_retry.py tests/test_pending_alert.py tests/test_retry_endpoint.py` | 40 passed：超时按指数退避重试 3 次后抛 `OUTBOUND_RETRY_EXHAUSTED`（最后一次的 `REPORT_TIMEOUT` 不被吃掉）；4xx 一次都不试；退避序列 0.5→1.0s 可配、抖动有界、封顶生效；重试用尽 → 回执台账记错误码 + 累计次数 + 退避序列，上报意向转 `pending`、**候选仍 `confirmed`**（仍计入漏报率分子）；顶部告警区返回非空告警（**色 + 图标 + 文字**三重表达）；同幂等键重投回执台账仍只有一行；重投端点无可重投对象 → 409 `OUTBOUND_NOTHING_TO_RETRY` 且出站请求数 0 |
| 服务起得来、界面打得开 | `python3 -m infection_scan.server` | 端口取 `$INFECTION_SCAN_PORT`；`curl http://127.0.0.1:8770/api/health` 返回 `ok:true`；浏览器打开 `http://127.0.0.1:8770/` 是工作台页面 |
| doctor 自检 | `python3 -m infection_scan.cli doctor --json` | 退出码 0（无失败项时）：八项检查各落 ok / warn / fail 之一，每项带稳定错误码与一句可执行建议；**体检期间出站写请求数为 0** |
| 产出件无患者可识别明细（审计） | `python3 scripts/scan_pii.py --quiet` | 退出码 0（干净）：台账导出 / 步骤账 / 周报 / CSV / 日志按**字段名口径 + 值形态口径**两种口径扫，0 命中；病例主键全部是脱敏形态 |
| 审计器本身有效（不是恒真） | `python3 -m pytest tests/test_audit_redaction.py` | 36 passed：注入含姓名 / 床号 / 身份证 / 手机号的样例 → 扫描器逐条命中（错误码稳定、片段掩码）；免责声明里的字段名**不算**命中；**日志侧与扫描器共用同一份黑名单**（各写一份迟早漂） |
| 步骤账只增不改（产出件视角） | `python3 -m pytest tests/test_audit_append_only.py` | 13 passed：JSONL 落盘件重跑三轮行数 5 → 10 → 15 且旧行字节不变；状态库步骤账表只开 INSERT，旧行的结论 / 依据 / 修订号不动 |

## 项目结构

```
infection-underreport-scan/
├── src/infection_scan/            # 产品代码（src 布局，安装后可直接 import）
│   ├── __init__.py                # 包入口与版本号
│   ├── cli.py                     # 命令行入口：scan / expr / rules / impact / replay / report / cluster / doctor / audit 九个子命令
│   ├── config.py                  # 环境变量配置面：凭据只从环境变量读，缺失即报错
│   ├── doctor.py                  # 部署自检：八项配置与连通性逐项体检（三态 + 稳定错误码 + 可操作建议）
│   ├── error_codes.py             # 稳定错误码总表（唯一真源）：含义 / 触发条件 / 院方可执行的处理动作
│   ├── audit.py                   # 产出件安全审计：PII 扫描（字段名 + 值形态两种口径）+ 病例主键脱敏复核（只报告、不改产出件）
│   ├── audit_denylist.json        # PII 黑名单唯一真源：字段名 / 值形态正则 / 主键形态 / 产出件目录清单
│   ├── report_tokens.css          # 周报导出件的内联样式表（由 scripts/sync_tokens.py 从 tokens.css 生成，与界面共用一套令牌）
│   ├── logging.py                 # 结构化运行日志：JSON 行 + 字段白名单 + 写盘前脱敏
│   ├── normalize.py               # 内部结构契约（CaseRecord / 病例键派生）的定义与共用工具
│   ├── gold.py                    # 金标准夹具的加载与校验（评测脚本与测试共用一份真源）
│   ├── store.py                   # 常驻服务状态库：候选台账 / 步骤账 / 幂等键 / 口径版本 / 回执 / 审计（WAL + 幂等键唯一索引）
│   ├── server.py                  # 常驻服务：REST（确认门四动作 + 候选列表/详情）+ SSE（判定链逐步推送）+ 静态页挂载
│   ├── events.py                  # 事件总线：发布 / 保留最近 N 条 / 按 Last-Event-ID 补齐（断线重连不丢步骤）
│   ├── migrations.py              # 版本化 schema 迁移（幂等可重复执行 + 历史改动检测）
│   ├── migrations/                # 迁移脚本目录：001_init.sql（六张表）/ 002 台账与回执索引 / 003 出站重试 / 004 台账病原体字段
│   ├── ingest/                    # 入站适配层：三路取数 → 同一 CaseRecord
│   │   ├── normalize.py            # 归一化与实体绑定：三路原始行 → 统一 CaseRecord（住院号 × 住院次数 → 病例键）
│   │   ├── db_adapter.py          # ① 只读 SQL 视图（五视图各自独立查询 + 5 条失败路径）
│   │   ├── file_adapter.py        # ② 文件投递（xlsx / csv / .xls + GB18030 解码 + 上下文文件按列名认类型）
│   │   ├── api_adapter.py         # ③ 集成平台 REST（分页拉取 / 部分成功 / 幂等去重 / 整批归一）
│   │   ├── hl7.py                 # ③ HL7 v2 ORU^R01 解析（段缺失指明缺哪一段）
│   │   ├── failures.py            # 三路摄入失败的统一登记结构 + 待人工处理清单落地
│   │   ├── record_schema.py       # 内部结构的机读契约加载与逐字段对拍工具
│   │   ├── case_record_schema.json # 字段 / 类型 / 必填 / 空值约定的唯一真源
│   │   └── census.py              # 病例基础视图按月统计同期住院患者总数（发病例次率的分母，不产出病例记录）
│   ├── checkers/                  # 五要素检查器与院内口径规则表
│   │   ├── __init__.py            # 检查器包出口
│   │   ├── registry.py            # 五要素检查器注册表 + 注册期入参 schema 校验
│   │   ├── verdict.py             # 结论四值语义 + 结论生成契约（三字段兜底）
│   │   ├── conflict.py            # 同要素多来源比对（集合差 → 冲突）
│   │   ├── rules.py               # 院内口径规则表转发 + 各要素转发
│   │   ├── rule_spec.py           # 口径规则条目（依据条款号 + 口径版本）
│   │   ├── diagnosis.py           # 诊断要素（附录 A.2.1 / A.2.2）
│   │   ├── culture.py             # 培养要素（附录 A.2.2 病原学四项）
│   │   ├── operation.py           # 手术要素（附录 A.2.1 切口类型 4 值）
│   │   ├── antibiotic.py          # 抗菌药物要素（§6.3.5 停嘱与未开须分清）
│   │   ├── temperature.py         # 体温要素（附录 A.2.2 采样时点缺口）
│   │   ├── summary.py             # 五要素结论 → 候选级结论（归并优先级）
│   │   ├── rule_table.py          # 版本化口径规则表：生效期 / 升版 / 幂等键 / 表达式求值
│   │   ├── impact.py              # 口径变更影响分析：规则差集 → 受影响的历史候选
│   │   ├── guards.py              # 五要素共用的主键 / 跨科室 / 来源未取到守卫
│   │   └── sandbox.py             # 口径表达式 DSL 的 AST 白名单受限求值沙箱
│   ├── chain/                     # 判定链：有界多步执行器（逐病例跑五要素）
│   │   ├── __init__.py            # 判定链包出口
│   │   ├── runner.py              # 有界 runner：步数 / 耗时 / 操作数三上限 + 单步失败降级 + 逐步推送
│   │   ├── pipeline.py            # 判定链主流程编排：取数 → 归一 → 逐要素 → 归并结论
│   │   ├── steps.py               # 步骤账（只增不改）：每步结论 / 依据 / 来源 / 耗时
│   │   ├── replay.py              # 判定链回放：按病例键还原当时的每一步
│   │   ├── persist.py             # 步骤账落盘与读取（JSONL，只追加不覆盖）
│   │   └── singleflight.py        # 单飞并发：同一病例键并发到达只跑一次
│   ├── confirm/                   # 人工确认门：候选生命周期（唯一推进者是院感医师）
│   │   ├── __init__.py            # 确认门包出口
│   │   ├── state_machine.py       # 七态词表 + 候选/上报意向迁移矩阵 + 只增不改的确认账
│   │   └── gate.py                # 候选行 / 上报意向 + 确认门（唯一推进入口、唯一外发入口）
│   ├── outbound/                  # 出站写回：院感监测系统上报接口（幂等键 + 字段契约 + 失败恢复）
│   │   ├── __init__.py            # 出站包出口
│   │   ├── client.py              # HTTP 客户端 + 机读字段契约 + 「该不该重试」分类（18 个稳定错误码）
│   │   ├── field_contract.json    # 上报字段契约：字段名 / 类型 / 必填 / 依据条款号（不合契约一个字节都不发）
│   │   └── retry.py               # 指数退避重试：可配退避序列 / 用尽抛 OUTBOUND_RETRY_EXHAUSTED / 待重投告警装配
│   └── diff/                      # 差异比对：跟本院已上报台账对账，产出漏报候选
│       ├── __init__.py            # 差异比对包出口
│       ├── reconcile.py           # 幂等差异比对：已上报不重复产候选 / 口径升版重筛 / 候选级只计一次
│       ├── metrics.py             # 漏报率（§6.2.2）/ 发病例次率（附录 A.4.1）复算：分子分母只取已确认记录
│       ├── report.py              # 周报产出 + 12 个月分区查询：R9 必备字段闸门 / 科室感染谱 / 逐例回放入口
│       └── cluster.py             # 聚集信号：科室 × 病原体滑动窗（只计数 · 非暴发结论 · 不外发）
├── web/static/                    # 实时界面静态资源（令牌 / 骨架 / 交互）
│   ├── tokens.css                 # 设计令牌唯一真源（颜色 / 字号 / 间距 / 时长 + 深色模式覆盖块 + 减少动态效果降级块）
│   ├── tokens.json                # 令牌同源镜像（Python 侧导出复用同一套色值）
│   ├── app.css                    # 组件样式：七态、表格、判定链、证据卡、台账与周报、响应式四档
│   ├── app.js                     # 状态容器 + SSE 事件流（判定链进度带逐步点亮 / 候选列表随登记刷新 / 台账与周报视图）
│   ├── index.html                 # 院感监测工作台页（漏报候选 / 上报台账 / 监测周报 三视图）
│   └── vendor/lucide/             # 本地 Lucide SVG 45 个（ISC），不用 CDN、不用 emoji
├── tests/                         # 测试与数据层（脱敏替身只在这里）
│   ├── test_scan_slice.py         # 竖切验收：真实形态输入 → 判定 → 落盘产物
│   ├── test_db_adapter.py         # 入站①：只读视图 5 条失败路径（连不上 / 字段改名 / 无权限 / 编码 / 超时）
│   ├── test_file_adapter.py       # 入站②：GB18030 / 合并表头 / 缺列拒收 / 脏行 / 日期序列号 / .xls 旧格式
│   ├── test_api_adapter.py        # 入站③：401 / 超时 / 部分成功 / 幂等重投 / HL7 段缺失
│   ├── test_entity_binding.py     # 实体绑定：住院次缺失拒判 / 同号不同次两例 / 药敏展开 / 脱敏
│   ├── test_conformance.py        # 三路逐字段对拍：同一批病例三路读出逐字段相等（含上下文四组顺序与内容）
│   ├── test_ingest_failures.py    # 摄入失败统一登记 + 部分失败不阻断其余（3 行脏 + 20 行正常）
│   ├── test_checker_registry.py   # 检查器注册表：注册期入参 schema 校验（非法声明逐条抛错）
│   ├── test_verdict_semantics.py  # 结论四值判定算子：证据不足优先于齐备、冲突 > 缺失 > 齐备
│   ├── test_conflict.py           # 同要素多来源集合差：值域不一致 → 冲突；语义不可比 → 不可判定
│   ├── test_diagnosis.py          # 诊断要素四路径 + 关系枚举越界 + 时间序越窗
│   ├── test_culture.py            # 培养要素四路径 + 药敏整段为空判不可判定 + 时间序矛盾
│   ├── test_operation.py          # 手术要素：切口类型 4 值枚举 + 越界判冲突
│   ├── test_antibiotic.py         # 抗菌药物要素：停嘱与未开必须由视图区分
│   ├── test_temperature.py        # 体温要素：缺 38.5℃ 采样时点 → 显式报缺口
│   ├── test_summary.py            # 五要素结论归并：冲突优先于缺失，缺一项不拖累其余
│   ├── test_verdict_steps.py      # 每条结论带 basis_ref / source_views / duration_ms
│   ├── test_sandbox.py            # 口径表达式沙箱：越权 import / 未定义名 / 未注册函数逐条拒绝
│   ├── test_rules_version.py      # 版本化口径规则表：生效期 / 升版 / 幂等键进版本
│   ├── test_impact.py             # 口径变更影响分析：规则差集 → 受影响历史候选
│   ├── test_chain_runner.py       # 判定链：步数上限 / 单步异常降级 / 单步超时 / 逐步推送
│   ├── test_idempotency.py        # 幂等：同一幂等键不产生第二条
│   ├── test_resume.py             # 断点续跑：中断后按断点接着跑
│   ├── test_replay_consistency.py # 回放一致性：同一病例同一口径版本重放结论一致
│   ├── test_replay_readonly.py    # 回放只读：回放不写台账、不改状态、不外发
│   ├── test_replay_writeback.py   # 回放重投：新结论追加进步骤账，不落候选、不上报
│   ├── test_reconcile.py          # 漏报候选：已上报不重复产候选 / 口径升版重筛 / 冲突优先于缺失
│   ├── test_candidate_dedup.py    # 候选去重：应用层 + 存储层唯一索引两道兜底
│   ├── test_metrics.py            # 复算：公式对拍 / 未确认候选不进分母 / 分母为 0 判不适用 / 跨版本拒绝
│   ├── test_census.py             # 住院视图统计：按月分组 / 去重 / 视图不可用与字段改名
│   ├── test_report.py             # 周报：R9 出稿闸门 / 12 个月分区与跨年排序 / 各月各口径版本复算
│   ├── test_cluster.py            # 聚集信号：窗口边界 / 跨窗只计一次 / 多标本去重 / 只认已确认
│   ├── test_cluster_no_outbound.py # 聚集信号不外发：出站调用计数为 0 + AST 静态扫描
│   ├── test_state_machine.py      # 确认门状态机：非法迁移逐条被拒 / 合法路径留痕 / 撤回不删行
│   ├── test_confirm_gate.py       # 确认门闸门：未确认候选上报 → 出站调用计数为 0
│   ├── test_store.py              # 状态库：迁移幂等 / WAL / 幂等键唯一 / 12 个月分区查询 / 并发写不炸库
│   ├── test_outbound_contract.py  # 上报字段契约：不合契约一个字节都不发
│   ├── test_outbound_retry.py     # 退避重试：可重试分类 / 指数退避序列 / 抖动有界 / 回执台账留痕
│   ├── test_pending_alert.py      # 待重投告警：告警区非空 / 文案含错误码与建议动作 / 色+图标+文字
│   ├── test_retry_endpoint.py     # 重投端点：无可重投对象 → 409 且出站计数 0 / 回执台账仍只有一行
│   ├── test_api.py                # 常驻服务：确认四动作合法/非法路径 / 过滤分页 / SSE 顺序 / 断线重连补齐
│   ├── test_api_no_autopush.py    # 未经确认不外发：运行期计数 + 事件面 + AST 静态扫描 + 反向对照
│   ├── test_sse_stream.py         # 判定链 SSE：逐步点亮 + 事件字段齐备 + 丢事件标「状态未知」
│   ├── test_report_view.py        # 台账视图 + 周报导出 + 响应式四档（真浏览器，无横向滚动）
│   ├── test_confirm_ui.py         # 证据卡与四操作：启禁矩阵 / 确认后留痕刷新 / 写回失败告警条
│   ├── test_ui_skeleton.py        # 视觉骨架：三栏结构 / 七态标记 / 焦点可见 / 响应式断点
│   ├── test_ui_main_screen.py     # 主屏：筛选参数对着路由签名 / 表头列数对齐 / 徽标三重表达
│   ├── test_ui_visual_audit.py    # 界面视觉验收：裸色值 / emoji / 焦点环 / 降级块静态扫描
│   ├── test_tokens_consistency.py # 令牌：CSS 与 JSON 逐条相等 / 必需令牌齐备 / 对比度达标
│   ├── test_doctor.py             # 部署自检：三态 / 稳定错误码 / 修复建议 / 退出码 / 零外发写请求
│   ├── test_logging.py            # 结构化日志：JSON 行合法 / 固定字段齐备 / 落盘件不含 PII 与连接串明文
│   ├── test_audit_redaction.py    # 产出件脱敏：步骤账全表扫描 / 两种口径命中 / 片段掩码 / 主键不可反解
│   ├── test_audit_append_only.py  # 步骤账只增不改：JSONL 旧行字节不变 / 状态库表只开 INSERT
│   ├── test_gold_schema.py        # 金标准夹具：schema 口径 / 校验器自证非恒真 / 规模与负样本门槛
│   ├── test_gold_metrics.py       # 判定质量：precision / recall / 拒判率三项门槛 + 确定性
│   ├── test_dataset_isolation.py  # 数据集隔离：压力集不参与通过判定（AST 扫描）
│   ├── test_bench_checkers.py     # 对拍：基线独立性 / 三项门槛 / 冲突与拒判两个专项 / 确定性
│   ├── test_bench_manual_baseline.py # 人工基线对照：耗时中位数 / 一致率 / 差异清单
│   ├── test_corpus_independence.py # 语料独立性：生成器不 import 判定内核、不含标签
│   ├── test_corpus_reproducible.py # 语料可重跑：同 seed 两次生成 sha256 一致 / 断网守卫
│   ├── baseline/                  # 对照臂（只依赖标准库，不 import 产品代码）
│   │   └── naive_field_rules.py   # 朴素逐字段基线：只做 if/else 判定，用于对拍
│   ├── samples/                   # 真实形态样例：合并表头 / 生僻字 / 日期序列号 / 脏行
│   │   ├── 培养回报_真实形态.xlsx  # 检验科回报单形态的脱敏样例（竖切用）
│   │   ├── 培养回报_GB18030.csv   # 同一批数据的 GB18030 编码形态
│   │   ├── 语料_主集_真实形态.xlsx # 主语料：420 例病例事实 + 真实数据质量噪声
│   │   ├── 语料_主集_合并表头.xlsx # 多表头合并单元格形态
│   │   ├── 语料_主集_缺列.xlsx    # 缺列形态（整批拒收用）
│   │   ├── 语料_主集_旧格式.xls   # .xls 旧格式形态
│   │   ├── 语料_病例事实.jsonl     # 病例事实（只含事实，不含任何判定标签）
│   │   ├── 语料_噪声清单.json      # 噪声类型清单（13 种，供测试断言）
│   │   ├── 视图导出快照/          # 六张只读视图的导出快照（供只读 adapter 复现）
│   │   └── hl7/                   # HL7 v2 报文样例：完整 / 缺 OBX 段 / 非 ORU 报文
│   ├── gold/                      # 金标准夹具（人工标注，参与通过判定）
│   │   ├── README.md              # 标注指南：四值口径 / 依据条款 / 负样本分类 / 替换条件
│   │   ├── schema.json            # 夹具行 schema（机读真源：字段 / 类型 / 取值域 / 门槛）
│   │   ├── annotations.md         # 双标仲裁规程与分歧条目登记
│   │   └── cases.jsonl            # 夹具本体：93 例人工标注（负样本 66 例 = 70.97%）
│   ├── fixtures/                  # 契约文件与本地替身（不是金标准用例）
│   │   ├── gold_schema_examples.jsonl  # 证明校验器不是恒真的正反例
│   │   ├── case_record_schema.json    # 一致性字段清单（与随包副本同一份）
│   │   ├── conformance_sample.py  # 三路对拍样例：同一批病例物化成三种载体
│   │   ├── chain_support.py       # 判定链测试的公共夹具
│   │   ├── report_samples.py      # 周报与指标复算的样例数据
│   │   ├── stub_api.py            # 集成平台本地协议替身（真 HTTP + 真 Bearer 头）
│   │   ├── stub_db.py             # 只读视图本地替身库（sqlite）
│   │   ├── stub_report_server.py  # 院感监测系统上报接口本地协议替身（真 HTTP）
│   │   ├── manual_baseline.json   # 人工基线记录（人工耗时 + 人工结论 + 依据；含来源与占位标注）
│   │   ├── pii_denylist.json      # PII 黑名单测试副本
│   │   ├── 台账样例_候选状态.jsonl  # 候选台账样例（含 confirmed / reported / draft 状态）
│   │   ├── 台账样例_聚集信号.jsonl  # 聚集信号样例（带观测日期，多科室多病原体，含未确认候选）
│   │   ├── 台账样例_12个月.jsonl   # 12 个月分区样例（跨年排序用）
│   │   ├── 住院患者数样例.json      # 同期住院患者数样例（按监测月份）
│   │   └── impact/                # 影响分析示例输入（新口径表规格 + 历史候选导出）
│   └── stress/                    # 压力集（生成器造，只做鲁棒性，不参与通过判定）
│       ├── 压力集_200例_不参与通过判定.jsonl # 200 例压力集
│       ├── 压力集_200例_不参与通过判定.xlsx  # 同上的 xlsx 形态
│       └── README.md              # 「不参与通过判定」声明与用途边界
├── scripts/                       # 脚本：语料生成 / 评测 / 截图 / 审计 / 令牌同步
│   ├── gen_corpus.py              # 确定性语料生成器：固定 seed，只产出输入，不 import 判定内核
│   ├── make_sample_xlsx.py        # 生成脱敏样例数据，可重复执行
│   ├── eval_gold.py               # 金标准评测：混淆矩阵与三项门槛指标
│   ├── bench_checkers.py          # 引擎 vs 朴素基线对拍：一致率 / 冲突专项 / 拒判专项 / 耗时
│   ├── bench_manual_baseline.py   # 人工基线对照：人工耗时 vs 引擎耗时 / 人工结论 vs 引擎结论
│   ├── eval_metrics.py            # 漏报率 / 发病例次率复算入口（周报数字的公式核对）
│   ├── gen_rule_impact_example.py # 生成影响分析样例（新口径表 + 历史候选 + 报告）
│   ├── gen_error_codes_doc.py     # 从错误码注册表生成 docs/error-codes.md（--check 校验是否漂移）
│   ├── scan_pii.py                # 产出件 PII 扫描：命中即非零退出码（字段名 + 值形态两种口径；只报告、不改件）
│   ├── sync_tokens.py             # 令牌真源 → tokens.json 同源生成（防漂移）
│   ├── vendor_lucide_icons.py     # 图标本地化：Lucide SVG 固化为本地文件
│   ├── capture_screenshots.py     # 终端会话真实回显采集（doctor / scan / SSE 流）
│   ├── capture_skeleton_screenshots.py  # 骨架阶段真实渲染截图（开发期工具）
│   ├── capture_main_screen.py     # 主屏真实渲染截图（起真服务 + 真语料跑真判定链 + 真确认门）
│   ├── capture_chain_band.py      # 判定链进度带真实渲染截图（判定链在服务运行期间跑，事件经真 SSE 推到页面）
│   ├── capture_evidence_card.py   # 要素级证据卡与四操作真实渲染截图（真语料 → 真判定链 → 真台账 → 真 REST → 真浏览器）
│   ├── capture_ledger_report.py   # 上报台账与监测周报真实渲染截图（四档逐档断言无横向滚动）
│   ├── capture_ui_states.py       # 七态 × 四视口真实渲染截图（七态逐态真实触发；焦点环可见 + 悬停底色真变）
│   ├── audit_ui.py                # 视觉验收静态扫描：裸色值 / 裸字号 / emoji / 缺焦点环 / 降级块（--self-test 自证非恒真）
│   └── check_contrast.py          # 配色对比度实测：浅色板与深色板逐对算 WCAG 比值（不达标退出码 1）
├── reports/                       # 评测与影响分析报告（可复跑生成）
│   ├── gold-matrix.md / .json     # 金标准混淆矩阵：precision / recall / 拒判率 / 逐值逐要素
│   ├── gold-errors.md             # 误判清单：逐条给期望 / 实际与归因
│   ├── bench-checkers.md / .json  # 引擎 vs 朴素基线对拍：一致率、两个专项、耗时
│   ├── bench-manual-baseline.md / .json  # 人工基线对照：耗时中位数 / P95 / 一致率 / 差异清单 / 待实测清单
│   └── rule-impact-example.md / .csv    # 口径变更影响分析样例：升版后哪些历史候选结论会变
├── docs/                          # 开发与运维文档
│   ├── cli.md                     # 命令行与接口速查：九个子命令的完整参数（由 --help 真实输出汇编）
│   ├── examples.md                # 输出样例完整版：判定行 / 待人工处理清单 / 回显 / 周报 / 台账 / doctor / 混淆矩阵
│   ├── concepts/视觉目标卡.md      # 结构化视觉目标（起始态 / 首个可用瞬间 / 成形态）
│   ├── screenshots/               # 真实运行截图与终端会话回显采集（见其 README 的差距清单）
│   ├── DESIGN.md                  # 设计规范：色板、字号、间距、七态与骨架落地说明 + 深色模式与视觉验收结论
│   ├── CONTRAST.md                # 配色对比度实测报告（浅色 / 深色两套色板逐对比值）
│   ├── UI_AUDIT.md                # 视觉验收静态扫描报告（裸色值 / 焦点环 / 降级块逐项结论）
│   ├── CHECKERS.md                # 五要素检查器契约：判定算子、注册期校验清单
│   ├── VERDICTS.md                # 结论四值语义与三字段证据契约
│   ├── SANDBOX.md                 # 口径表达式沙箱：白名单、硬拒绝、有界执行与边界声明
│   ├── CHAIN.md                   # 判定链：有界三上限、单步失败降级、逐步推送
│   ├── METRICS.md                 # 复算层：漏报率与发病例次率公式、已确认口径、分母来源与错误码
│   ├── REPORT.md                  # 周报层：R9 出稿闸门、12 个月分区查询、科室感染谱与逐例回放入口
│   ├── RECONCILE.md               # 漏报候选：幂等差异比对、口径重筛、候选去重与单标签口径
│   ├── CLUSTER.md                 # 聚集信号层：滑动窗口径、三条去重纪律、不外发边界与错误码
│   ├── CONFIRM.md                 # 确认门：七态词表、迁移矩阵、唯一推进者与零外发闸门
│   ├── OUTBOUND.md                # 出站写回：字段契约、幂等键、退避重试与失败恢复
│   ├── STORE.md                   # 状态库：六张表、版本化迁移、跨年分区与并发策略
│   ├── SERVER.md                  # 常驻服务：事件类型、断线重连补齐、错误语义与接口一览
│   ├── AUDIT.md                   # 产出件安全审计：两种口径、黑名单唯一真源、病例主键形态与只增不改纪律
│   ├── BENCHMARK.md               # 对拍报告怎么读：两个专项、阈值怎么落、这份对拍不证明什么
│   ├── rules.md                   # 口径规则表：字段说明、填写指引与「待院方确认」标记规则
│   └── error-codes.md             # 稳定错误码表：错误码 → 含义 → 触发条件 → 院方可执行的处理动作（生成件）
├── design-system/                 # 令牌同源副本（由 scripts/sync_tokens.py --mirror 同步，防界面与导出件两处漂移）
│   └── default/                   # MASTER.md + tokens.css + tokens.json
├── out/                           # 运行时产物：判定行与待人工处理清单（不入库）
├── data/                          # 运行时状态：本地状态库与步骤账（不入库）
├── logs/                          # 运行时日志（不入库）
├── .env.example                   # 配置样例：只写变量名与占位，不含真实凭据
├── .gitignore                     # 排除运行时数据与缓存，不排除 qrcode.jpg
├── conftest.py                    # pytest 根配置：统一测试路径与临时目录
├── pyproject.toml                 # 打包与依赖声明
├── requirements.txt               # 运行期依赖
├── requirements-dev.txt           # 开发与自检依赖
├── qrcode.jpg                     # 关注二维码
└── README.md
```

## License

MIT

---

## 关注我们

欢迎扫码关注公众号，获取项目更新与交流加群：

![关注我们](qrcode.jpg)