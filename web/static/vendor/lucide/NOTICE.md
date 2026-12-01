# 图标来源与许可

- 图标库：Lucide（上游 https://github.com/lucide-icons/lucide），许可 **ISC**。
- 固化方式：`scripts/vendor_lucide_icons.py` 从 lucide-react 发行包的图标节点数据
  抽出路径，统一输出为独立 SVG（`viewBox="0 0 24 24"`、`fill="none"`、
  `stroke="currentColor"`）。
- **SVG 内不含任何色值字面量**：图标颜色一律继承 `--color-*` 令牌，
  换主题时图标跟随变色；页面样式统一用 `stroke: currentColor` 控制。
- 图标尺寸随字号走（14 / 16 / 20），由 `--icon-size-*` 令牌控制。
- emoji 不得作图标（基线第五节）。

## 本次固化的图标

| 文件 | 分类 | 用途 |
|------|------|------|
| `book-open.svg` | 依据 | 院内口径条款依据 |
| `external-link.svg` | 依据 | 打开条款原文 |
| `file-check-2.svg` | 依据 | 上报字段规范 |
| `history.svg` | 依据 | 判定链回放 |
| `shield-check.svg` | 依据 | 合规与脱敏自检 |
| `database.svg` | 取数 | LIS / HIS 只读视图取数 |
| `file-text.svg` | 取数 | 病原学回报文件 |
| `folder-open.svg` | 取数 | 检验科文件投递取数 |
| `plug.svg` | 取数 | 集成平台正式接口取数 |
| `check.svg` | 操作 | 确认 |
| `chevron-down.svg` | 操作 | 展开 |
| `chevron-right.svg` | 操作 | 折叠 |
| `download.svg` | 操作 | 导出台账 / 周报 |
| `filter.svg` | 操作 | 筛选 |
| `loader.svg` | 操作 | 加载中（旧名别名） |
| `loader-circle.svg` | 操作 | 加载中 |
| `refresh-cw.svg` | 操作 | 重跑判定链 |
| `search.svg` | 操作 | 搜索病例键 |
| `badge-check.svg` | 状态 | 已确认（confirmed） |
| `file-clock.svg` | 状态 | 候选草稿（draft） |
| `hourglass.svg` | 状态 | 写回失败待重投（pending） |
| `rotate-ccw.svg` | 状态 | 退回补录（returned） |
| `send.svg` | 状态 | 已上报（reported） |
| `undo-2.svg` | 状态 | 已撤回（withdrawn） |
| `x.svg` | 状态 | 已驳回（rejected） |
| `circle-alert.svg` | 结论 | 要素缺失（missing） |
| `circle-check.svg` | 结论 | 要素齐备（complete） |
| `circle-dashed.svg` | 结论 | 尚未判定 / 未开始 |
| `circle-help.svg` | 结论 | 不可判定（undetermined） |
| `triangle-alert.svg` | 结论 | 来源冲突（conflict） |
| `flask-conical.svg` | 要素 | 培养要素 |
| `pill.svg` | 要素 | 抗菌药物要素 |
| `scissors.svg` | 要素 | 手术要素 |
| `stethoscope.svg` | 要素 | 诊断要素 |
| `thermometer.svg` | 要素 | 体温要素 |
| `building-2.svg` | 视图 | 科室 |
| `calendar-days.svg` | 视图 | 监测月份 |
| `circle-x.svg` | 视图 | 空态 / 无结果 |
| `clock.svg` | 视图 | 耗时 |
| `info.svg` | 视图 | 说明 |
| `list-checks.svg` | 视图 | 候选清单 |
| `rows-3.svg` | 视图 | 表格视图 |
| `user-round.svg` | 视图 | 确认人 |
