-- ============================================================
-- 003_v2_chat_groups.sql
-- WMS-Copilot V2.2：会话分组（chat_groups）与会话 group_id 外键关联
-- 所有 DDL 均严格幂等（可重复执行零报错）
-- ============================================================

CREATE TABLE IF NOT EXISTS chat_groups (
    id           BIGSERIAL PRIMARY KEY,
    user_id      BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    workspace_id BIGINT NOT NULL REFERENCES workspaces(id) ON DELETE CASCADE,
    name         VARCHAR(20) NOT NULL,
    sort_order   INT NOT NULL DEFAULT 0,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (user_id, workspace_id, name)
);

CREATE INDEX IF NOT EXISTS idx_chat_groups_user_ws
    ON chat_groups (user_id, workspace_id, sort_order, id);

ALTER TABLE chat_threads
    ADD COLUMN IF NOT EXISTS group_id BIGINT REFERENCES chat_groups(id) ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS idx_chat_threads_group
    ON chat_threads (user_id, workspace_id, group_id, is_deleted);
