-- ============================================================
-- 004_v2_cases_analytics.sql
-- WMS-Copilot V2.2：已解决问题案例库、案例备注与查询分析日志
-- 所有 DDL 均严格幂等（可重复执行零报错）
-- ============================================================

CREATE TABLE IF NOT EXISTS resolved_cases (
    id                   BIGSERIAL PRIMARY KEY,
    workspace_id         BIGINT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    source_thread_id     VARCHAR(128),
    title                VARCHAR(200) NOT NULL,
    category             VARCHAR(64) NOT NULL DEFAULT 'general',
    pattern_key          VARCHAR(128),
    symptom              TEXT NOT NULL,
    resolution           TEXT NOT NULL,
    tags                 JSONB NOT NULL DEFAULT '[]'::jsonb,
    status               VARCHAR(32) NOT NULL DEFAULT 'published',
    hit_count            INTEGER NOT NULL DEFAULT 0,
    confirmed_hit_count  INTEGER NOT NULL DEFAULT 0,
    embedding            VECTOR(1024),
    created_by           BIGINT REFERENCES users(id) ON DELETE SET NULL,
    reviewed_by          BIGINT REFERENCES users(id) ON DELETE SET NULL,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS case_notes (
    id           BIGSERIAL PRIMARY KEY,
    case_id      BIGINT NOT NULL REFERENCES resolved_cases(id) ON DELETE CASCADE,
    author_id    BIGINT REFERENCES users(id) ON DELETE SET NULL,
    author_name  VARCHAR(64) NOT NULL DEFAULT '',
    author_role  VARCHAR(32) NOT NULL,
    note_type    VARCHAR(32) NOT NULL,
    content      TEXT NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS query_analytics_logs (
    id                  BIGSERIAL PRIMARY KEY,
    workspace_id        BIGINT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    thread_id           VARCHAR(128),
    user_id             BIGINT REFERENCES users(id) ON DELETE SET NULL,
    raw_query           TEXT NOT NULL,
    normalized_query    TEXT NOT NULL,
    pattern_key         VARCHAR(128) NOT NULL,
    category            VARCHAR(64) NOT NULL DEFAULT 'general',
    hit_case_id         BIGINT REFERENCES resolved_cases(id) ON DELETE SET NULL,
    l1_short_circuited   BOOLEAN NOT NULL DEFAULT FALSE,
    l1_confirmed        BOOLEAN,
    bypass_l1           BOOLEAN NOT NULL DEFAULT FALSE,
    latency_ms          INTEGER NOT NULL DEFAULT 0,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_resolved_cases_ws_status
    ON resolved_cases (workspace_id, status);

CREATE INDEX IF NOT EXISTS idx_resolved_cases_pattern
    ON resolved_cases (workspace_id, pattern_key);

CREATE INDEX IF NOT EXISTS idx_case_notes_case_id
    ON case_notes (case_id);

CREATE INDEX IF NOT EXISTS idx_query_analytics_ws_pattern_created
    ON query_analytics_logs (workspace_id, pattern_key, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_query_analytics_ws_created
    ON query_analytics_logs (workspace_id, created_at DESC);
