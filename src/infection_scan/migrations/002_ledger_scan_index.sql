-- 002_ledger_scan_index.sql · 台账视图与回执扫描索引
--
-- 这一版只加索引，不动表结构：
--   * 台账视图（院感科翻历史候选）按「状态 + 时间」翻页，不按月份翻；
--   * 回执表按「状态 + 时间」查待重投项（写回失败重试队列的取数口）。
--
-- 为什么单独一版而不是并进 001：版本化迁移的意义就在这儿——
-- 已经发出去的 001 不许改，要加索引就发 002，迁移器按版本号顺序补齐。

CREATE INDEX IF NOT EXISTS ix_candidates_status_created
    ON candidates(status, created_at);

CREATE INDEX IF NOT EXISTS ix_reports_status_created
    ON reports(status, created_at);
