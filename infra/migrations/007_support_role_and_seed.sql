-- 007_support_role_and_seed.sql
-- 新增 support 角色并幂等更新演示账号显示名与租户范围

ALTER TABLE users DROP CONSTRAINT IF EXISTS users_role_check;
ALTER TABLE users ADD CONSTRAINT users_role_check CHECK (role IN ('operator', 'support', 'developer', 'admin'));

UPDATE users
SET display_name = '运营 Alice',
    updated_at = NOW()
WHERE username = 'ops_alice' AND display_name = '客服 Alice';

UPDATE users
SET data_scope = jsonb_set(COALESCE(data_scope, '{}'::jsonb), '{tenant_ids}', '["1008","1009"]'::jsonb, true),
    allowed_tenants = '["1008","1009"]'::jsonb,
    updated_at = NOW()
WHERE username = 'ops_alice'
  AND COALESCE(data_scope->'tenant_ids', '[]'::jsonb) = '[]'::jsonb;

UPDATE users
SET display_name = '运营 Bob',
    updated_at = NOW()
WHERE username = 'ops_bob' AND display_name = '客服 Bob';

UPDATE users
SET data_scope = jsonb_set(COALESCE(data_scope, '{}'::jsonb), '{tenant_ids}', '["1008"]'::jsonb, true),
    allowed_tenants = '["1008"]'::jsonb,
    updated_at = NOW()
WHERE username = 'ops_bob'
  AND COALESCE(data_scope->'tenant_ids', '[]'::jsonb) = '[]'::jsonb;
