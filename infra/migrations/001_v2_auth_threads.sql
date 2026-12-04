-- ============================================================
-- 001_v2_auth_threads.sql
-- WMS-Copilot V2.1：版本化迁移记录、多账号鉴权、工作区、会话隔离与热配置表
-- 所有 DDL 均严格幂等（可重复执行零报错）
-- ============================================================

-- 1. 数据库版本化迁移记录表
CREATE TABLE IF NOT EXISTS schema_migrations (
    version      TEXT PRIMARY KEY,
    description  TEXT NOT NULL DEFAULT '',
    applied_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 2. 多账号用户与角色权限表
CREATE TABLE IF NOT EXISTS users (
    id              BIGSERIAL PRIMARY KEY,
    username        TEXT UNIQUE NOT NULL,
    display_name    TEXT NOT NULL,
    password_hash   TEXT NOT NULL,
    role            TEXT NOT NULL CHECK (role IN ('operator', 'developer', 'admin')),
    is_active       BOOLEAN NOT NULL DEFAULT TRUE,
    allowed_tenants JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 3. 业务工作区表
CREATE TABLE IF NOT EXISTS workspaces (
    id           BIGSERIAL PRIMARY KEY,
    slug         TEXT UNIQUE NOT NULL,
    name         TEXT NOT NULL,
    description  TEXT NOT NULL DEFAULT '',
    is_default   BOOLEAN NOT NULL DEFAULT FALSE,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 4. 用户私密会话元数据表（与 LangGraph Checkpointer thread_id 绑定实现严格 A/B 隔离）
CREATE TABLE IF NOT EXISTS chat_threads (
    thread_id             TEXT PRIMARY KEY,
    user_id               BIGINT REFERENCES users(id),
    owner_operator_id     TEXT NOT NULL DEFAULT '',
    workspace_id          BIGINT NOT NULL REFERENCES workspaces(id),
    title                 TEXT NOT NULL DEFAULT '新对话',
    is_pinned             BOOLEAN NOT NULL DEFAULT FALSE,
    is_archived           BOOLEAN NOT NULL DEFAULT FALSE,
    is_deleted            BOOLEAN NOT NULL DEFAULT FALSE,
    last_message_preview  TEXT NOT NULL DEFAULT '',
    created_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at            TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_chat_threads_user_ws_sort
    ON chat_threads (user_id, workspace_id, is_deleted, is_pinned DESC, updated_at DESC);

-- 5. 系统运行时热配置表（持久化 /api/admin/settings 策略覆盖）
CREATE TABLE IF NOT EXISTS system_settings (
    key         TEXT PRIMARY KEY,
    value_json  JSONB NOT NULL,
    updated_by  BIGINT REFERENCES users(id),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
