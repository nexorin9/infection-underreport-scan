-- 004_ledger_pathogen.sql · 候选台账补「病原体名称」列
--
-- 背景（任务 id 46）：
--   周报的「科室感染谱」要按科室统计**病原体分布**，逐例清单也要显示这一例
--   检出的是什么病原体 —— 但候选台账里**没有这一列**，周报只能写「—」。
--   一份没有病原体分布的感染谱，不是感染谱，只是科室例次统计。
--
--   病原体名称来自**病原学回报**（菌种名，不是患者明细），按 WS/T 312—2023
--   附录 A.2.2 的口径取「病原体名称」字段 —— 脱敏交付时它是可以交出去的
--   业务字段（科室感染谱本来就要按它分组）。
--
-- 做法：与 003 同一套「建新表 → 拷数据 → 换名」，整段**可重复执行**：
--   第二次跑时 candidates_new 已不存在（已改名成 candidates），
--   CREATE IF NOT EXISTS 会重新建一张空表，拷的源表已经是新结构，数据不丢。
--
-- 纪律：
--   * 老列一个都不删、不改语义；
--   * 新列 NOT NULL DEFAULT ''，老库升级后不补值也读得出来（读出来就是
--     「这一列当时没记」，不猜、不回填）；
--   * 病例主键仍只落**脱敏形态**（HMAC 派生 + 住院次数）；
--   * 索引随旧表一起被 DROP，**必须重建**（漏重建会让「按幂等键去重」失效）；
--   * **整段跑在一个写事务里**：常驻服务与运维通道可能同时对同一个库文件
--     首次建库，写事务把两者串行化。

BEGIN IMMEDIATE;

CREATE TABLE IF NOT EXISTS candidates_new (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    case_key         TEXT    NOT NULL,
    period           TEXT    NOT NULL DEFAULT '',
    period_key       INTEGER NOT NULL DEFAULT 0,
    dept_code        TEXT    NOT NULL DEFAULT '',
    dept_name        TEXT    NOT NULL DEFAULT '',
    rule_version     TEXT    NOT NULL DEFAULT '',
    idempotency_key  TEXT    NOT NULL DEFAULT '',
    verdict          TEXT    NOT NULL DEFAULT '',
    basis_ref        TEXT    NOT NULL DEFAULT '',
    source_views     TEXT    NOT NULL DEFAULT '',
    missing_elements TEXT    NOT NULL DEFAULT '',
    conflict_items   TEXT    NOT NULL DEFAULT '',
    status           TEXT    NOT NULL DEFAULT 'draft',
    confirmed_by     TEXT    NOT NULL DEFAULT '',
    confirmed_at     TEXT    NOT NULL DEFAULT '',
    reported_by      TEXT    NOT NULL DEFAULT '',
    reported_at      TEXT    NOT NULL DEFAULT '',
    receipt          TEXT    NOT NULL DEFAULT '',
    rejected_reason  TEXT    NOT NULL DEFAULT '',
    withdrawn_reason TEXT    NOT NULL DEFAULT '',
    returned_elements TEXT   NOT NULL DEFAULT '',
    detail           TEXT    NOT NULL DEFAULT '',
    payload          TEXT    NOT NULL DEFAULT '',
    created_at       TEXT    NOT NULL,
    updated_at       TEXT    NOT NULL,
    -- 病原体名称（分号分隔，可多条）：周报的科室感染谱按它统计病原体分布
    pathogen_names   TEXT    NOT NULL DEFAULT ''
);

INSERT INTO candidates_new (
    id, case_key, period, period_key, dept_code, dept_name, rule_version,
    idempotency_key, verdict, basis_ref, source_views, missing_elements,
    conflict_items, status, confirmed_by, confirmed_at, reported_by,
    reported_at, receipt, rejected_reason, withdrawn_reason, returned_elements,
    detail, payload, created_at, updated_at
)
SELECT
    id, case_key, period, period_key, dept_code, dept_name, rule_version,
    idempotency_key, verdict, basis_ref, source_views, missing_elements,
    conflict_items, status, confirmed_by, confirmed_at, reported_by,
    reported_at, receipt, rejected_reason, withdrawn_reason, returned_elements,
    detail, payload, created_at, updated_at
FROM candidates;

DROP TABLE candidates;

ALTER TABLE candidates_new RENAME TO candidates;

-- 一条幂等键只对应一条候选（同一份标本不产生第二条候选）
CREATE UNIQUE INDEX IF NOT EXISTS ux_candidates_idempotency
    ON candidates(idempotency_key)
    WHERE idempotency_key <> '';

-- 台账主查询：按监测月份 + 状态筛
CREATE INDEX IF NOT EXISTS ix_candidates_period_status
    ON candidates(period_key, status);

-- 科室维度：科室感染谱与按科室筛候选
CREATE INDEX IF NOT EXISTS ix_candidates_dept_period
    ON candidates(dept_code, period_key);

-- 台账视图按「状态 + 时间」翻页（002 建的索引 —— 换表后**必须重建**，
-- 漏重建会让台账翻页退化成全表扫描）
CREATE INDEX IF NOT EXISTS ix_candidates_status_created
    ON candidates(status, created_at);

COMMIT;
