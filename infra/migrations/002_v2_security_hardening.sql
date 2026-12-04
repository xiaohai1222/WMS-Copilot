-- ============================================================
-- 002_v2_security_hardening.sql
-- Phase 2.1 安全与并发加固：
--   1. users.token_version 支持登出/改密/停用立即撤销既有 JWT
--   2. workspaces 唯一部分索引，数据库级保障全局仅一个默认工作区
-- ============================================================

ALTER TABLE users
    ADD COLUMN IF NOT EXISTS token_version INT NOT NULL DEFAULT 1;

-- 历史异常修复：若存在多个默认工作区，仅保留 id 最小的一条为默认
WITH keep_default AS (
    SELECT id FROM workspaces WHERE is_default = TRUE ORDER BY id ASC LIMIT 1
)
UPDATE workspaces
SET is_default = FALSE, updated_at = NOW()
WHERE is_default = TRUE
  AND id NOT IN (SELECT id FROM keep_default);

CREATE UNIQUE INDEX IF NOT EXISTS uq_workspaces_single_default
    ON workspaces ((1))
    WHERE is_default = TRUE;
