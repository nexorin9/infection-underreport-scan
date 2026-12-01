> **本报告是样例**：v3 口径表与三条历史候选都是本脚本造的示例输入，
> 用来演示「升版后哪些历史候选结论会变」长什么样。
> 复现命令：`python scripts/gen_rule_impact_example.py`
> （等价命令：`python -m infection_scan.cli impact --candidates tests/fixtures/impact/candidates_sample.jsonl --new-table tests/fixtures/impact/new_table_v3.json --recompute`）
> 候选主键为 HMAC 派生值，不含姓名 / 床号 / 身份证 / 原始住院号。

# 口径变更影响分析：v2 → v3

- 规则差集：v2 → v3：新增 1 条、修改 2 条、失效 1 条
- 历史候选：3 条；受影响 2 条；不受影响 1 条；结论已变 1 条；待重算 0 条
- 模式：预演（只算不落库）

## 规则差集

| 规则 | 变化 | 差异字段 | 依据 |
|------|------|----------|------|
| R23-HOUSE-SUSP-REPORT-DEADLINE | 新增 | basis_ref、element、operator、title、confirmed、effective_from、effective_to、expression、true_verdict、false_verdict、priority | WS/T 312—2023 附录 A.2.2@v3 |
| R12-SUMMARY-PRIORITY | 修改 | priority | WS/T 312—2023 附录 A.2@v3 |
| R14-CULTURE-SUS-EXPR | 修改 | title、false_verdict | WS/T 312—2023 附录 A.2.2@v3 |
| R21-HOUSE-READMIT-SCOPE | 失效 | basis_ref、element、operator、title、confirmed、effective_from、effective_to、expression、true_verdict、false_verdict、priority | WS/T 312—2023 附录 A.1@v2 |

## 受影响候选

| 病例主键 | 监测月份 | 旧结论 | 新结论 | 命中规则 | 变化原因 |
|----------|----------|--------|--------|----------|----------|
| 2bbe8b318f8031fd#1 | 2026-02 | conflict | missing | R12-SUMMARY-PRIORITY、R14-CULTURE-SUS-EXPR | 规则 R12-SUMMARY-PRIORITY 的 priority：conflict>missing>undetermined>complete → missing>conflict>undetermined>complete；新口径依据：WS/T 312—2023 附录 A.2@v3；规则 R14-CULTURE-SUS-EXPR 的 title：药物敏感试验结果：未回报不等于阴性，为假判不可判定 → 药物敏感试验结果：为假时按院内细则判要素缺失（v3 调整）；false_verdict：undetermined → missing；新口径依据：WS/T 312—2023 附录 A.2.2@v3；该口径「为假」时的结论落点变了（口径细则改判，按新口径重跑才作数）。按新口径重算：conflict → missing（结论已变）；新依据：WS/T 312—2023 附录 A.2@v3 |
| 1f3fba3773447479#1 | 2026-02 | undetermined | undetermined | R12-SUMMARY-PRIORITY、R14-CULTURE-SUS-EXPR | 规则 R12-SUMMARY-PRIORITY 的 priority：conflict>missing>undetermined>complete → missing>conflict>undetermined>complete；新口径依据：WS/T 312—2023 附录 A.2@v3；规则 R14-CULTURE-SUS-EXPR 的 title：药物敏感试验结果：未回报不等于阴性，为假判不可判定 → 药物敏感试验结果：为假时按院内细则判要素缺失（v3 调整）；false_verdict：undetermined → missing；新口径依据：WS/T 312—2023 附录 A.2.2@v3；该口径「为假」时的结论落点变了（口径细则改判，按新口径重跑才作数）。按新口径重算：undetermined → undetermined（结论未变）；新依据：WS/T 312—2023 附录 A.2@v3 |
