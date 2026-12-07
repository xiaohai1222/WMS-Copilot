-- Workspace repositories, data sources and query audit
CREATE TABLE IF NOT EXISTS workspace_repos (
    id BIGSERIAL PRIMARY KEY,
    workspace_id BIGINT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    root_path TEXT NOT NULL,
    language_stack TEXT NOT NULL DEFAULT 'auto',
    ignore_patterns JSONB NOT NULL DEFAULT '[]'::jsonb,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    last_indexed_at TIMESTAMPTZ,
    index_meta JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (workspace_id, name)
);

CREATE TABLE IF NOT EXISTS workspace_datasources (
    id BIGSERIAL PRIMARY KEY,
    workspace_id BIGINT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    engine TEXT NOT NULL CHECK (engine IN ('postgresql', 'mysql')),
    dsn_ref TEXT NOT NULL,
    max_connections INT NOT NULL DEFAULT 5 CHECK (max_connections BETWEEN 1 AND 5),
    query_timeout_ms INT NOT NULL DEFAULT 3000 CHECK (query_timeout_ms BETWEEN 500 AND 10000),
    max_rows INT NOT NULL DEFAULT 50 CHECK (max_rows BETWEEN 1 AND 50),
    sharding_rules JSONB NOT NULL DEFAULT '{}'::jsonb,
    sensitive_columns JSONB NOT NULL DEFAULT '["phone","mobile","tel","recipient_name","customer_name","address","id_card","password","password_hash","api_key","secret","token"]'::jsonb,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    readonly_verified BOOLEAN NOT NULL DEFAULT FALSE,
    last_checked_at TIMESTAMPTZ,
    last_check_message TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (workspace_id, name)
);

CREATE TABLE IF NOT EXISTS db_query_audit_logs (
    id BIGSERIAL PRIMARY KEY,
    workspace_id BIGINT REFERENCES workspaces(id) ON DELETE SET NULL,
    datasource_id BIGINT REFERENCES workspace_datasources(id) ON DELETE SET NULL,
    datasource_name TEXT NOT NULL DEFAULT '',
    engine TEXT NOT NULL DEFAULT 'postgresql',
    actor_user_id BIGINT,
    actor_username TEXT NOT NULL DEFAULT 'system',
    thread_id TEXT,
    source TEXT NOT NULL DEFAULT 'mcp',
    raw_sql TEXT NOT NULL,
    normalized_sql TEXT NOT NULL DEFAULT '',
    decision TEXT NOT NULL CHECK (decision IN ('allowed', 'blocked')),
    guardrail_code TEXT,
    reason TEXT NOT NULL DEFAULT '',
    estimated_rows BIGINT,
    returned_rows INT NOT NULL DEFAULT 0,
    result_bytes INT NOT NULL DEFAULT 0,
    duration_ms INT NOT NULL DEFAULT 0,
    cached BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_workspace_repos_ws ON workspace_repos(workspace_id);
CREATE INDEX IF NOT EXISTS idx_workspace_datasources_ws ON workspace_datasources(workspace_id);
CREATE INDEX IF NOT EXISTS idx_db_query_audit_ws_created ON db_query_audit_logs(workspace_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_db_query_audit_ds_created ON db_query_audit_logs(datasource_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_db_query_audit_decision_created ON db_query_audit_logs(decision, created_at DESC);
