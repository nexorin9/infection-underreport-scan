-- 001_init.sql · 常驻服务状态库初始结构
--
-- 六张表各管一件事（都是窄表，不引 ORM）：
--
--   candidates        候选台账：一条漏报候选的当前状态与责任痕迹
--   verdict_steps     步骤账：**只增不改**的留痕（判定链每步一行）
--   idempotency_keys  幂等键表：唯一索引保证「同一份标本只算一次」
--   rule_versions     口径版本表：口径版本进幂等键，升版后旧结论失效
--   reports           回执表：上报写回的请求 / 回执 / 失败重试状态
--   audit_log         审计表：谁在什么时候对哪条候选做了什么
--
-- 纪律：
--   * 所有语句用 IF NOT EXISTS —— 脚本被人手工重放也不炸；
--   * 每张表都带 created_at / updated_at（步骤账只增不改，两列始终相等）；
--   * 病例主键只落**脱敏形态**（HMAC 派生 + 住院次数），不含姓名 / 床号 / 身份证；
--   * period / period_key 是分区键：period_key = 年*100 + 月，让跨年的
--     12 个月窗口能用数值区间查（只按 YYYY-MM 字符串比较会漏掉跨年窗口）。

CREATE TABLE IF NOT EXISTS candidates (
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
    updated_at       TEXT    NOT NULL
);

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

CREATE TABLE IF NOT EXISTS verdict_steps (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    case_key     TEXT    NOT NULL,
    period       TEXT    NOT NULL DEFAULT '',
    period_key   INTEGER NOT NULL DEFAULT 0,
    element      TEXT    NOT NULL,
    verdict      TEXT    NOT NULL,
    basis_ref    TEXT    NOT NULL DEFAULT '',
    source_views TEXT    NOT NULL DEFAULT '',
    duration_ms  REAL    NOT NULL DEFAULT 0,
    error        TEXT    NOT NULL DEFAULT '',
    rule_id      TEXT    NOT NULL DEFAULT '',
    rule_version TEXT    NOT NULL DEFAULT '',
    step_number  INTEGER NOT NULL DEFAULT 0,
    status       TEXT    NOT NULL DEFAULT 'completed',
    revision     INTEGER NOT NULL DEFAULT 1,
    payload      TEXT    NOT NULL DEFAULT '',
    created_at   TEXT    NOT NULL,
    updated_at   TEXT    NOT NULL
);

-- 步骤账只增不改：不建任何唯一索引，靠追加语义保证「同键重跑追加新行」
CREATE INDEX IF NOT EXISTS ix_verdict_steps_case_rule
    ON verdict_steps(case_key, rule_version, created_at);

CREATE INDEX IF NOT EXISTS ix_verdict_steps_period
    ON verdict_steps(period_key, case_key);

CREATE TABLE IF NOT EXISTS idempotency_keys (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    idempotency_key TEXT    NOT NULL,
    scope           TEXT    NOT NULL DEFAULT '',
    case_key        TEXT    NOT NULL DEFAULT '',
    period          TEXT    NOT NULL DEFAULT '',
    period_key      INTEGER NOT NULL DEFAULT 0,
    rule_version    TEXT    NOT NULL DEFAULT '',
    payload_hash    TEXT    NOT NULL DEFAULT '',
    status          TEXT    NOT NULL DEFAULT 'claimed',
    result_payload  TEXT    NOT NULL DEFAULT '',
    detail          TEXT    NOT NULL DEFAULT '',
    created_at      TEXT    NOT NULL,
    updated_at      TEXT    NOT NULL
);

-- 幂等键的唯一索引：并发写入时「撞上了」不是异常，而是「复用既有那一条」
CREATE UNIQUE INDEX IF NOT EXISTS ux_idempotency_keys
    ON idempotency_keys(idempotency_key);

CREATE TABLE IF NOT EXISTS rule_versions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    version    TEXT    NOT NULL,
    rules_hash TEXT    NOT NULL DEFAULT '',
    rule_count INTEGER NOT NULL DEFAULT 0,
    source     TEXT    NOT NULL DEFAULT '',
    note       TEXT    NOT NULL DEFAULT '',
    is_active  INTEGER NOT NULL DEFAULT 0,
    created_at TEXT    NOT NULL,
    updated_at TEXT    NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_rule_versions_version
    ON rule_versions(version);

CREATE TABLE IF NOT EXISTS reports (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    idempotency_key TEXT    NOT NULL REFERENCES idempotency_keys(idempotency_key),
    case_key        TEXT    NOT NULL DEFAULT '',
    period          TEXT    NOT NULL DEFAULT '',
    period_key      INTEGER NOT NULL DEFAULT 0,
    rule_version    TEXT    NOT NULL DEFAULT '',
    status          TEXT    NOT NULL DEFAULT 'pending',
    receipt         TEXT    NOT NULL DEFAULT '',
    attempts        INTEGER NOT NULL DEFAULT 0,
    error_code      TEXT    NOT NULL DEFAULT '',
    detail          TEXT    NOT NULL DEFAULT '',
    payload         TEXT    NOT NULL DEFAULT '',
    created_at      TEXT    NOT NULL,
    updated_at      TEXT    NOT NULL
);

-- 回执表的外键指向幂等键：没登记过幂等键的写回请求**落不进来**
CREATE UNIQUE INDEX IF NOT EXISTS ux_reports_idempotency
    ON reports(idempotency_key);

CREATE INDEX IF NOT EXISTS ix_reports_period_status
    ON reports(period_key, status);

CREATE TABLE IF NOT EXISTS audit_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    case_key    TEXT    NOT NULL DEFAULT '',
    actor       TEXT    NOT NULL DEFAULT '',
    action      TEXT    NOT NULL,
    subject     TEXT    NOT NULL DEFAULT '',
    from_status TEXT    NOT NULL DEFAULT '',
    to_status   TEXT    NOT NULL DEFAULT '',
    reason      TEXT    NOT NULL DEFAULT '',
    detail      TEXT    NOT NULL DEFAULT '',
    created_at  TEXT    NOT NULL,
    updated_at  TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_audit_case
    ON audit_log(case_key, created_at);

CREATE INDEX IF NOT EXISTS ix_audit_action
    ON audit_log(action, created_at);
