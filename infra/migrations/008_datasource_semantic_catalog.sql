-- 008_datasource_semantic_catalog.sql
-- 数据源表级语义目录与预留 SQL 示例库（幂等迁移）

CREATE TABLE IF NOT EXISTS datasource_table_catalog (
    id BIGSERIAL PRIMARY KEY,
    workspace_id BIGINT NOT NULL,
    datasource_id BIGINT NOT NULL,
    table_schema TEXT NOT NULL,
    logical_table TEXT NOT NULL,
    sample_table TEXT NOT NULL,
    shard_count INTEGER NOT NULL DEFAULT 1,
    shard_pattern_candidate TEXT,
    shard_rule_hint TEXT,
    table_comment TEXT,
    business_meaning TEXT,
    join_hints_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    columns_summary_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    is_core_table BOOLEAN NOT NULL DEFAULT FALSE,
    embedding vector(1024),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_datasource_table_catalog_ds_schema_table
        UNIQUE (datasource_id, table_schema, logical_table)
);

CREATE INDEX IF NOT EXISTS idx_datasource_table_catalog_ws_ds
    ON datasource_table_catalog (workspace_id, datasource_id);

CREATE INDEX IF NOT EXISTS idx_datasource_table_catalog_core
    ON datasource_table_catalog (workspace_id, datasource_id, is_core_table);

CREATE INDEX IF NOT EXISTS idx_datasource_table_catalog_embedding_hnsw
    ON datasource_table_catalog USING hnsw (embedding vector_cosine_ops);

CREATE TABLE IF NOT EXISTS datasource_sql_examples (
    id BIGSERIAL PRIMARY KEY,
    workspace_id BIGINT NOT NULL,
    datasource_id BIGINT NOT NULL,
    engine TEXT NOT NULL,
    question TEXT NOT NULL,
    sql_template TEXT NOT NULL,
    tables_used JSONB NOT NULL DEFAULT '[]'::jsonb,
    verified BOOLEAN NOT NULL DEFAULT FALSE,
    embedding vector(1024),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_datasource_sql_examples_ws_ds
    ON datasource_sql_examples (workspace_id, datasource_id);
