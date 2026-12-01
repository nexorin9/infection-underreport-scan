# 命令行与接口速查

> 本文件由 `python3 -m infection_scan.cli --help` 与各子命令 `--help` 的真实输出汇编而成，是参数的完整参考；README 只留常用几条。

## 顶层

```
usage: infection-scan [-h]
                      {scan,expr,rules,impact,replay,report,cluster,doctor,audit}
                      ...

医院感染监测漏报筛查系统 · 运维通道

positional arguments:
  {scan,expr,rules,impact,replay,report,cluster,doctor,audit}
    scan                把病原学回报文件跑成带依据的判定行
    expr                体检并试算一条院内口径表达式（受限求值沙箱）
    rules               查看现行院内口径规则表（含待院感科确认的条目）
    impact              口径升版影响分析：哪些历史候选结论会变
    replay              按病例键回放判定链：当时怎么判的、依据哪一条款
    report              出周报：漏报率 + 科室感染谱 + 逐例回放入口（按监测月份分区查询）
    cluster             出聚集信号：科室 × 病原体滑动窗（只计数出信号，非暴发结论、不外发）
    doctor              部署自检：配置与连通性一项项体检（只做只读探测，不外发写请求）
    audit               产出件安全审计：扫描台账导出 / 步骤账 / 周报里的可识别明细（命中即非零退出码）

options:
  -h, --help            show this help message and exit
```

## `scan`

```
usage: infection-scan scan [-h]
                           (--sample SAMPLE | --inbox INBOX | --api | --hl7-dir HL7_DIR)
                           [--api-snapshot-dir API_SNAPSHOT_DIR] [--out OUT]
                           [--pending-out PENDING_OUT]

options:
  -h, --help            show this help message and exit
  --sample SAMPLE       检验科投递的病原学回报文件（xlsx / csv / .xls）
  --inbox INBOX         投递目录（默认取环境变量 INFECTION_SCAN_INBOX）：扫描目录内全部投递文件
  --api                 院内集成平台 REST 接口（凭据取环境变量 LIS_BASE_URL / LIS_TOKEN）
  --hl7-dir HL7_DIR     前置机落盘的 HL7 v2 ORU^R01 报文目录（默认取环境变量
                        INFECTION_SCAN_HL7_INBOX）
  --api-snapshot-dir API_SNAPSHOT_DIR
                        集成平台原始报文快照目录（留空不落快照；仅用于复现）
  --out OUT             判定行输出路径（默认 out/verdicts.csv）
  --pending-out PENDING_OUT
                        待人工处理清单输出路径（默认与 --out 同目录的 out/pending_ingest.csv）
```

## `expr`

```
usage: infection-scan expr [-h] [--expr EXPR] [--context CONTEXT]
                           [--context-file CONTEXT_FILE]
                           [--case-file CASE_FILE] [--case-id CASE_ID]
                           [--check-only] [--list-functions] [--list-samples]

options:
  -h, --help            show this help message and exit
  --expr EXPR           口径表达式（如 present(susceptibility) and
                        size(susceptibility) > 0）
  --context CONTEXT     上下文 JSON 对象（字符串，或 @文件路径）
  --context-file CONTEXT_FILE
                        上下文 JSON 文件路径
  --case-file CASE_FILE
                        病例事实 JSONL 文件（配合 --case-id 取一条作上下文）
  --case-id CASE_ID     病例事实的编号（如 CORPUS-0001）
  --check-only          只做静态体检，不求值
  --list-functions      列出口径表达式可调用的函数
  --list-samples        列出示例口径表达式
```

## `rules`

```
usage: infection-scan rules [-h] [--as-of AS_OF] [--pending-only] [--json]

options:
  -h, --help      show this help message and exit
  --as-of AS_OF   按哪一天判定生效期（默认今天，格式 YYYY-MM-DD）
  --pending-only  只看待院感科确认的条目
  --json          以机读 JSON 输出（界面「口径表」页用这份）
```

## `impact`

```
usage: infection-scan impact [-h] --candidates CANDIDATES --new-table
                             NEW_TABLE [--out OUT] [--csv-out CSV_OUT]
                             [--recompute]

options:
  -h, --help            show this help message and exit
  --candidates CANDIDATES
                        历史候选 JSONL 文件（每行一条候选，含 case_key / verdict / rule_ids）
  --new-table NEW_TABLE
                        新口径规则表规格 JSON（version + rules[]）
  --out OUT             影响分析报告输出路径（默认 reports/rule-impact.md）
  --csv-out CSV_OUT     受影响候选清单 CSV 输出路径（默认与 --out 同目录的 rule-impact.csv）
  --recompute           按新口径重算受影响候选（候选行需带 facts 字段）
```

## `replay`

```
usage: infection-scan replay [-h] --case-key CASE_KEY
                             [--rule-version RULE_VERSION] [--ledger LEDGER]
                             [--rerun-facts RERUN_FACTS] [--json]

options:
  -h, --help            show this help message and exit
  --case-key CASE_KEY   病例键（脱敏形态 <16 位十六进制>#<住院次数>）
  --rule-version RULE_VERSION
                        只回放该口径版本下的步骤（默认取最新一次落账的版本）
  --ledger LEDGER       步骤账 JSONL 路径（默认取 $INFECTION_SCAN_STEPS_LEDGER）
  --rerun-facts RERUN_FACTS
                        按病例事实 JSONL 重投一次（新结论追加进步骤账；不落候选、不上报）
  --json                输出机器可读的 JSON（默认人读逐行）
```

## `report`

```
usage: infection-scan report [-h] --records RECORDS --period PERIOD
                             [--rule-version RULE_VERSION] [--census CENSUS]
                             [--census-from-view]
                             [--window-months WINDOW_MONTHS]
                             [--window-start WINDOW_START] [--out OUT]
                             [--csv-out CSV_OUT] [--html-out HTML_OUT]
                             [--json]

options:
  -h, --help            show this help message and exit
  --records RECORDS     候选台账 JSONL（每行一条监测记录：case_key / period / rule_version /
                        status …）
  --period PERIOD       本期监测月份（YYYY-MM）
  --rule-version RULE_VERSION
                        口径版本（默认取当前口径版本；跨版本混算会被拒）
  --census CENSUS       同期住院患者总数 JSON（{"2026-02": 18}）—— 发病(例次)率的分母
  --census-from-view    从只读住院视图统计分母（分母绝不从候选表反推）
  --window-months WINDOW_MONTHS
                        分区查询窗口月数（默认 12，一次覆盖连续 12 个月）
  --window-start WINDOW_START
                        分区窗口起点监测月份（默认与 --period 相同）
  --out OUT             周报 Markdown 落盘路径（默认 out/weekly-report-<period>.md）
  --csv-out CSV_OUT     逐例清单 CSV 落盘路径（默认与周报同目录的 weekly-report-cases.csv）
  --html-out HTML_OUT   周报 HTML 落盘路径（默认与周报同目录的 weekly-report.html）
  --json                以机读 JSON 输出周报内容（默认人读摘要）
```

## `cluster`

```
usage: infection-scan cluster [-h] --records RECORDS --period PERIOD
                              [--rule-version RULE_VERSION]
                              [--window-days WINDOW_DAYS]
                              [--threshold THRESHOLD] [--exclusive]
                              [--out OUT] [--json]

options:
  -h, --help            show this help message and exit
  --records RECORDS     候选台账 JSONL（每行一条监测记录，需带观测日期：observed_on /
                        culture_send_date / infection_date / report_date）
  --period PERIOD       本期监测月份（YYYY-MM）
  --rule-version RULE_VERSION
                        口径版本（默认取当前口径版本；跨版本混算会被拒）
  --window-days WINDOW_DAYS
                        滑动窗长度（天）；缺省取口径规则表里的值（待院感科确认）
  --threshold THRESHOLD
                        窗口内例次数阈值；缺省取口径规则表里的值（待院感科确认）
  --exclusive           阈值按「严格大于」判定（默认「大于等于」）
  --out OUT             聚集信号 Markdown 落盘路径（默认 reports/cluster-
                        signals-<period>.md）
  --json                以机读 JSON 输出聚集信号（默认人读摘要）
```

## `doctor`

```
usage: infection-scan doctor [-h] [--json] [--strict]

options:
  -h, --help  show this help message and exit
  --json      以机读 JSON 输出体检结果（巡检脚本用）
  --strict    告警项也算失败（退出码非零）；默认只有失败项才非零
```

## `audit`

```
usage: infection-scan audit [-h] [--targets TARGETS [TARGETS ...]]
                            [--denylist DENYLIST] [--json]

options:
  -h, --help            show this help message and exit
  --targets TARGETS [TARGETS ...]
                        要扫的目录或文件（默认取黑名单登记的产出件目录）
  --denylist DENYLIST   PII 黑名单路径（默认随包那份；也可用 $INFECTION_SCAN_PII_DENYLIST）
  --json                以机读 JSON 输出命中明细（CI 与看板用）
```
