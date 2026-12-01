# 输出样例（完整版）

> README 的「输出样例」只放代表性片段；这里是同一批产物的完整样例。
> 全部为脱敏样例：病例键是 HMAC 派生的 16 位十六进制，住院号 / 标本号 / 病原体名
> 均为不可逆占位串，产出件里不出现姓名、床号、身份证。

## 判定行（`out/verdicts.csv`）

```csv
case_key,element,verdict,basis_ref,source_views,duration_ms,detail,expected_missing_elements
5e1de164e9bba08f#1,培养,undetermined,WS/T 312—2023 附录 A.2.2@v1,文件投递:培养回报_真实形态.xlsx,0.001,药敏整段为空：药敏未回报，不等于药敏阴性，无法判定药敏结果是否齐备,,
5c7fb27b2496b3de#1,培养,missing,WS/T 312—2023 附录 A.2.2@v1,文件投递:培养回报_真实形态.xlsx,0.001,缺少必需要素：送检日期,送检日期,
2bbe8b318f8031fd#1,培养,complete,WS/T 312—2023 附录 A.2.2@v1,文件投递:培养回报_真实形态.xlsx,0.004,培养要素齐备：病原体培养标本名称 / 送检日期 / 病原体名称 / 药物敏感试验结果,,
```

## 待人工处理清单（`out/pending_ingest.csv`）

三路取数的失败都落成同一张表：稳定错误码 + 载体定位（视图名 / 文件名+行列 /
接口路径）+ 是否整批拒收 + 能否重投 + 处理建议，检验科与信息科分头处理。

```csv
来源类型,来源,行号,列名,原因码,说明,整批拒收,可重投,发生时刻,处理建议
文件投递,培养回报_真实形态.xlsx,12,病原体名称,FILE_MISSING_VALUE,必填字段为空：病原体名称,否,否,2026-11-30 16:40:25,在源文件的该行该列补上取值后重新投递
文件投递,培养回报_真实形态.xlsx,13,住院号,FILE_MISSING_VALUE,必填字段为空：住院号,否,否,2026-11-30 16:40:25,在源文件的该行该列补上取值后重新投递
文件投递,培养回报_真实形态.xlsx,14,,FILE_EMPTY_ROW,空值行：无任何有效字段,否,否,2026-11-30 16:40:25,删除该空行后重新投递
文件投递,培养回报_真实形态.xlsx,11,,FILE_DUPLICATE_ROW,重复行（标本号+病原体+送检日期+药物）：<SPECIMEN_NO_0002> / 阪崎肠杆菌 / 2026-03-03 / 亚胺培南,否,否,2026-11-30 16:40:25,删除重复行后重新投递；本产品已按业务键去重，不会重复入库
```

## 终端回显

```bash
$ python3 -m infection_scan.cli scan --sample "tests/samples/培养回报_真实形态.xlsx" --out out/verdicts.csv
来源：培养回报_真实形态.xlsx
取数判定：表头行：第 3 行
本批可用：是
可用病例事实：6 条；判定行：6 条 → out/verdicts.csv
待人工处理：4 条 → out/pending_ingest.csv
  complete: 4
  missing: 1
  undetermined: 1
  ! FILE_MISSING_VALUE 第 12 行 病原体名称 必填字段为空：病原体名称
  ! FILE_MISSING_VALUE 第 13 行 住院号 必填字段为空：住院号
  ! FILE_EMPTY_ROW 第 14 行  空值行：无任何有效字段
  ! FILE_DUPLICATE_ROW 第 11 行  重复行（标本号+病原体+送检日期+药物）：<SPECIMEN_NO_0002> / 阪崎肠杆菌 / 2026-03-03 / 亚胺培南
```

## 判定链回放（`python3 -m infection_scan.cli replay --case-key <病例键>`）

回放**只读**：不写台账、不改候选状态、不触发上报。每一步列出结论四值、依据条款号、
读过的来源视图与本步耗时。

```
病例 b39237b0b6a36cc4#1 · 口径 v2 · 5 步 · 合计 0.2ms · 回放（只读）
  [2026-11-30 22:15:23] 第 1 步 诊断 → undetermined（依据 WS/T 312—2023 附录 A.2.1@v2；来源 HIS_诊断视图；0.1ms；口径 v2；第 1 次）
  [2026-11-30 22:15:23] 第 2 步 培养 → undetermined（依据 WS/T 312—2023 附录 A.2.2@v2；来源 LIS_培养视图；0.0ms；口径 v2；第 1 次）
  [2026-11-30 22:15:23] 第 3 步 手术 → undetermined（依据 WS/T 312—2023 附录 A.2.1@v2；来源 HIS_手术视图；0.0ms；口径 v2；第 1 次）
  [2026-11-30 22:15:23] 第 4 步 抗菌药物 → undetermined（依据 WS/T 312—2023 §6.3.5@v2；来源 HIS_抗菌药物医嘱视图；0.0ms；口径 v2；第 1 次）
  [2026-11-30 22:15:23] 第 5 步 体温 → undetermined（依据 WS/T 312—2023 附录 A.2.2@v2；来源 护理_体温视图；0.0ms；口径 v2；第 1 次）
```

## 周报（`out/weekly-report-2026-02.md`）

周报里每个数都标着依据条款号、口径版本与统计区间；末段是连续 12 个月的分区
概览（按 (年, 月) 排序，跨年不错序），每个月按各自当时的口径版本复算。

```markdown
# 医院感染监测周报（2026-02）

> 监测区间 2026-02-01 ~ 2026-02-28｜口径版本 v2｜分区窗口 2025-12 ~ 2026-11（12 个月）

必备字段依据：WS/T 312—2023 §5.6——应使用漏报率指标评估监测质量：周报必备漏报率与已确认例次数

## 一、监测质量指标

| 指标 | 数值 | 依据 | 口径版本 | 统计区间 | 说明 |
|------|------|------|----------|----------|------|
| 漏报率 | 50.00% | WS/T 312—2023 §6.2.2 | v2 | 2026-02 | （已确认感染病例数 2 − 已报告数 1） / 已确认感染病例总数 2 × 100；未确认候选 1 条不进分母 |
| 医院感染发病(例次)率 | 14.29% | WS/T 312—2023 附录 A.4.1 | v2 | 2026-02 | 已确认例次数 2 / 同期住院患者总数 14 × 100；分母取自住院视图按监测月份统计，不从候选表反推 |

## 三、科室感染谱

| 科室 | 编码 | 已确认病例数 | 已确认例次数 | 已上报病例数 | 病原体分布 |
|------|------|--------------|--------------|--------------|------------|
| 血液科 | 0503 | 2 | 2 | 1 | 肺炎克雷伯菌 2、铜绿假单胞菌 1 |

## 四、逐例回放入口

| 病例键 | 科室 | 状态 | 例次数 | 病原体 | 回放入口 |
|------|------|------|--------|--------|----------|
| 0002a1b2c3d4e5f6202602#1 | 血液科 | reported | 1 | 肺炎克雷伯菌 | `python3 -m infection_scan.cli replay --case-key 0002a1b2c3d4e5f6202602#1` |
```

## 上报台账（`GET /api/ledger`）

台账只列**已确认 / 已上报** —— 它们是漏报率与发病(例次)率的分子分母。草稿、
退回补录、已驳回、已撤回不是监测事实，不列进去。

```json
{
  "ok": true,
  "items": [
    {
      "case_key": "1857c62c953c397e#3",
      "period": "2026-02",
      "dept_code": "0603",
      "dept_name": "泌尿外科",
      "verdict": "undetermined",
      "basis_ref": "WS/T 312—2023 附录 A.2.2@v2",
      "source_views": ["HIS_诊断视图", "护理_体温视图"],
      "missing_elements": ["送检日期"],
      "status": "confirmed",
      "confirmed_by": "院感监测员-演示",
      "confirmed_at": "2026-02-10 09:20:00",
      "receipt": "",
      "rule_version": "v2"
    }
  ],
  "total": 12,
  "periods": ["2026-01", "2026-02"],
  "statuses": ["confirmed", "reported"]
}
```

## 周报逐例清单（`GET /api/report/export.csv`）

导出件**不含姓名 / 床号 / 身份证**：导出前过与 `cli audit` 同一份 PII 黑名单，
命中就不发出。拿到文件后可再复扫一遍：

```csv
case_key,period,dept_code,dept_name,status,episode_count,receipt,pathogen_names,replay_command
1857c62c953c397e#3,2026-02,0603,泌尿外科,confirmed,1,,阪崎肠杆菌,python -m infection_scan.cli replay --case-key 1857c62c953c397e#3
56019b1b0e0008d6#1,2026-02,0902,血液净化中心,reported,1,RCPT-DEMO-d6#1,大肠埃希菌,python -m infection_scan.cli replay --case-key 56019b1b0e0008d6#1
75e4d2dac0fbb67e#1,2026-02,0301,呼吸内科,reported,1,RCPT-DEMO-7e#1,粪肠球菌,python -m infection_scan.cli replay --case-key 75e4d2dac0fbb67e#1
```

```bash
# 导出件复扫（与 cli audit 同一份黑名单，命中即退出码 1）
python3 scripts/scan_pii.py --targets weekly-report-2026-02.csv weekly-report-2026-02.html
# → 0 命中：产出件未发现可识别明细，病例主键均为脱敏形态。
```

## 聚集信号（`out/cluster-signals-2026-02.md`）

```markdown
# 科室 × 病原体聚集信号（2026-02）

> 口径版本 v2｜滑动窗 7 天｜阈值 ≥ 3 例
> **聚集信号，非暴发结论**。不外发：信号只进界面与周报，暴发判定与处置按院内暴发处置流程走。

本期观测病例 13 例，其中已确认 9 例参与聚集计数；未确认候选不计入（draft 3 条、returned 1 条）。

| 科室 | 编码 | 病原体 | 命中区间 | 窗口内例次数 | 命中区间例次数 | 涉及病例数 | 阈值 |
|------|------|--------|----------|--------------|----------------|------------|------|
| 呼吸内科 | 0301 | 铜绿假单胞菌 | 2026-02-03 ~ 2026-02-06 | 3 | 3 | 3 | ≥ 3 例 |
| 重症医学科 | 0501 | 鲍曼不动杆菌 | 2026-02-02 ~ 2026-02-04 | 3 | 3 | 3 | ≥ 3 例 |

参与病例（可点回明细；只落脱敏病例主键）：

- 呼吸内科 · 铜绿假单胞菌（2026-02-03 ~ 2026-02-06）：04e0a31d4d408a55#1; 9c4ee47626f96072#1; b6ff233fa5d6c64e#1
```

## 部署自检（`python3 -m infection_scan.cli doctor`）

八项配置与连通性逐项体检：**只做只读探测**（视图只取列元数据、接口只发 GET），
体检期间出站写请求计数必须为 0。失败项退出码为 1；`--json` 给机读输出。

下面是**未配置院内凭据**时的真实输出（开发环境裸跑 `doctor --json`）：

```json
{
  "started_at": "2026-12-01 16:29:39",
  "duration_ms": 2.713,
  "counts": { "fail": 5, "warn": 1, "ok": 2 },
  "exit_code": 1,
  "checks": [
    {
      "check": "lis_db", "title": "LIS 只读视图", "status": "fail",
      "code": "LIS_DB_CREDENTIAL_MISSING",
      "detail": "视图 LIS_培养视图 不可用：LIS 只读连接串或账号未配置",
      "hint": "在部署环境的 .env 中补齐该只读账号配置后重启服务",
      "duration_ms": 2.643, "carrier": "LIS_培养视图"
    },
    {
      "check": "his_db", "title": "HIS 只读视图", "status": "fail",
      "code": "LIS_DB_CREDENTIAL_MISSING",
      "detail": "视图 HIS_诊断视图 不可用：HIS 只读连接串或账号未配置",
      "hint": "在部署环境的 .env 中补齐该只读账号配置后重启服务",
      "duration_ms": 0.009, "carrier": "HIS_诊断视图"
    },
    {
      "check": "lis_api", "title": "集成平台 REST 接口", "status": "fail",
      "code": "LIS_API_CREDENTIAL_MISSING",
      "detail": "环境变量 LIS_BASE_URL 未配置",
      "hint": "在部署环境的 .env 中补齐 LIS_BASE_URL 与 LIS_TOKEN 后重启服务",
      "duration_ms": 0.002, "carrier": ""
    },
    {
      "check": "inbox", "title": "检验科投递目录", "status": "fail",
      "code": "FILE_INBOX_NOT_FOUND",
      "detail": "目录不存在：inbox",
      "hint": "确认 INFECTION_SCAN_INBOX 指向的投递目录存在且可读；确认后重投本批",
      "duration_ms": 0.011, "carrier": "inbox"
    },
    {
      "check": "report_api", "title": "院感监测系统上报接口", "status": "fail",
      "code": "REPORT_CREDENTIAL_MISSING",
      "detail": "环境变量 INFECTION_REPORT_BASE_URL 未配置",
      "hint": "在部署环境的 .env 中补齐 INFECTION_REPORT_BASE_URL 与 INFECTION_REPORT_TOKEN 后重启服务",
      "duration_ms": 0.002, "carrier": ""
    },
    {
      "check": "local_db", "title": "本地状态库", "status": "ok", "code": "",
      "detail": "状态库可写：data/infection_scan.sqlite3", "hint": "",
      "duration_ms": 0.021, "carrier": ""
    },
    {
      "check": "case_key_secret", "title": "病例主键密钥", "status": "warn",
      "code": "DOCTOR_CASE_KEY_SECRET_DEFAULT",
      "detail": "CASE_KEY_SECRET 未配置，用的是开发期默认串",
      "hint": "在部署环境配置 CASE_KEY_SECRET（足够长的随机串）后重启服务；换密钥会让历史病例键对不上",
      "duration_ms": 0.002, "carrier": ""
    },
    {
      "check": "outbound_guard", "title": "体检过程未产生写请求", "status": "ok", "code": "",
      "detail": "出站写请求计数保持 0（体检只做只读探测）", "hint": "",
      "duration_ms": 0.0, "carrier": ""
    }
  ]
}
```

## 金标准混淆矩阵（`reports/gold-matrix.md`）

判定质量只认人工标注的 `tests/gold/` 夹具；`tests/stress/` 是生成器造的压力集，
**不参与通过判定**，其命中率不得当作产品准确率。

| 指标 | 数值 | 门槛 |
|------|------|------|
| precision | 0.9892 | ≥ 0.90 |
| recall | 0.9892 | ≥ 0.85 |
| 拒判率 | 0.4301 | ≥ 0.10（刻意安全阀：证据不足宁可拒判） |
| 依据条款号一致率 | 0.9570 | — |
| 冲突差集命中率 | 0.9091 | — |

误判逐条清单见 `reports/gold-errors.md`（当前 1 条：`GOLD-0023`，夹具事实缺陷，
标注差集引用了事实里不存在的字段；内核不为凑指标改口径，留待标注组按仲裁记录复核）。
