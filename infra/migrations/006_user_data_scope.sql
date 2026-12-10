-- User data scope for tenant, warehouse and seller access
ALTER TABLE users
    ADD COLUMN IF NOT EXISTS data_scope JSONB NOT NULL
    DEFAULT '{"scope_type":"all","tenant_ids":[],"warehouse_ids":[],"seller_ids":[]}'::jsonb;
