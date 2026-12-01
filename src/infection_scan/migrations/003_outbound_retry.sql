-- 003_outbound_retry.sql · 回执台账补齐「上报写回失败恢复」需要的字段
--
-- 背景（任务 id 41）：
--   写回失败必须**可恢复、可观测、显式报错**。光有「回执号 / 状态」两个列
--   记不住一次失败的来龙去脉，院方追查时要问的是：
--     * 这次上报**什么时候**出去的（上报时刻）；
--     * 报出去的**是什么**（请求体摘要 —— 脱敏后的字段清单与摘要值）；
--     * 对端**回什么**（响应体摘要）；
--     * 对端给的**业务错误码是什么**（原样留档，便于院方找厂商追查）；
--     * 退避重试的**间隔序列**（复盘「退避了几次」）。
--
-- 做法：回执表 reports 增列。
--   SQLite 的 ALTER TABLE ... ADD COLUMN 不支持 IF NOT EXISTS，手工重放会炸。
--   这里走**建新表 → 拷数据 → 换名**的老路，整段脚本**可重复执行**：
--   第二次跑时 reports_new 已不存在（已改名成 reports），CREATE IF NOT EXISTS
--   会重新建一张空表，拷贝的源表 reports 已经是新结构，字段对得上，数据不丢。
--
-- 纪律：
--   * 老列一个都不删、不改语义（status / receipt / attempts / error_code 的
--     取值词表仍以 confirm/state_machine.py 与 store.REPORT_STATUSES 为准）；
--   * 新列一律 NOT NULL DEFAULT ''，老库升级后不补值也读得出来；
--   * 病例主键仍只落**脱敏形态**（HMAC 派生 + 住院次数）；
--   * **整段跑在一个写事务里**（BEGIN IMMEDIATE → COMMIT）：常驻服务与
--     运维通道可能同时对**同一个库文件**首次建库，两个连接会同时看到
--     「003 还没迁」。001 / 002 全是 CREATE TABLE IF NOT EXISTS，并发跑
--     无害；本脚本要换表（建新表 → 拷数据 → 换名），并发跑会撞车。
--     写事务把两者串行化：第二个连接等第一个提交完再跑一遍，而本脚本
--     **可重复执行**（第二次跑是空转），所以串行化之后结果一致。

BEGIN IMMEDIATE;

CREATE TABLE IF NOT EXISTS reports_new (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    idempotency_key  TEXT    NOT NULL REFERENCES idempotency_keys(idempotency_key),
    case_key         TEXT    NOT NULL DEFAULT '',
    period           TEXT    NOT NULL DEFAULT '',
    period_key       INTEGER NOT NULL DEFAULT 0,
    rule_version     TEXT    NOT NULL DEFAULT '',
    status           TEXT    NOT NULL DEFAULT 'pending',
    receipt          TEXT    NOT NULL DEFAULT '',
    attempts         INTEGER NOT NULL DEFAULT 0,
    error_code       TEXT    NOT NULL DEFAULT '',
    detail           TEXT    NOT NULL DEFAULT '',
    payload          TEXT    NOT NULL DEFAULT '',
    created_at       TEXT    NOT NULL,
    updated_at       TEXT    NOT NULL,
    -- 上报时刻：拿到回执号的那一瞬间（不是建行的时间）
    reported_at      TEXT    NOT NULL DEFAULT '',
    -- 请求体摘要：发出去的报文长什么样（脱敏后：字段名 + 摘要值 + 报文 sha256）
    request_summary  TEXT    NOT NULL DEFAULT '',
    -- 响应体摘要：对端回什么（HTTP 状态 + 报文摘要，不含敏感明文）
    response_summary TEXT    NOT NULL DEFAULT '',
    -- 对端业务错误码：原样留档（不翻译、不丢弃，院方据此找厂商追查）
    peer_error_code  TEXT    NOT NULL DEFAULT '',
    -- 退避序列：每次重试前的等待秒数（逗号分隔），复盘「退避了几次」
    retry_delays     TEXT    NOT NULL DEFAULT '',
    -- 最后一次尝试的时刻
    last_attempt_at  TEXT    NOT NULL DEFAULT ''
);

INSERT INTO reports_new (
    id, idempotency_key, case_key, period, period_key, rule_version,
    status, receipt, attempts, error_code, detail, payload,
    created_at, updated_at
)
SELECT
    id, idempotency_key, case_key, period, period_key, rule_version,
    status, receipt, attempts, error_code, detail, payload,
    created_at, updated_at
FROM reports;

DROP TABLE reports;

ALTER TABLE reports_new RENAME TO reports;

-- 回执表的外键指向幂等键：没登记过幂等键的写回请求**落不进来**
CREATE UNIQUE INDEX IF NOT EXISTS ux_reports_idempotency
    ON reports(idempotency_key);

CREATE INDEX IF NOT EXISTS ix_reports_period_status
    ON reports(period_key, status);

-- 待重投查询：只看「还没拿到回执号」的行（界面顶部告警区的数据源）
CREATE INDEX IF NOT EXISTS ix_reports_pending
    ON reports(status, updated_at);

COMMIT;
