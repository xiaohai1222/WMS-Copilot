-- ============================================================
-- WMS-Copilot (跨境云仓智能运维 Copilot) 核心业务与知识库 Schema
-- 所有业务表均基于真实跨境云仓(OMS/WMS/TMS)领域模型脱敏抽象
-- ============================================================

CREATE EXTENSION IF NOT EXISTS vector;

-- 1. 租户与账户余额表（用于订单入库余额/状态校验）
CREATE TABLE IF NOT EXISTS tenants (
    tenant_code       VARCHAR(32) PRIMARY KEY,
    tenant_name       VARCHAR(128) NOT NULL,
    status            VARCHAR(16) NOT NULL DEFAULT 'ACTIVE',  -- ACTIVE / FROZEN
    balance_cny       NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    credit_limit_cny  NUMERIC(12, 2) NOT NULL DEFAULT 0.00,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 2. 店铺 SKU -> 仓内 SKU 映射表（支持不同店铺不同 SKU 名映射同一仓内 SKU，允许暂未匹配留存）
CREATE TABLE IF NOT EXISTS sku_mappings (
    id                BIGSERIAL PRIMARY KEY,
    tenant_code       VARCHAR(32) NOT NULL REFERENCES tenants(tenant_code),
    shop_platform     VARCHAR(32) NOT NULL,                   -- AMAZON / SHOPIFY / TIKTOK / EBAY
    shop_sku          VARCHAR(64) NOT NULL,
    warehouse_sku     VARCHAR(64),                            -- NULL 表示尚未匹配，留存待人工补配
    is_combo          BOOLEAN NOT NULL DEFAULT FALSE,         -- 是否组合/虚拟 SKU
    combo_components  JSONB NOT NULL DEFAULT '[]'::jsonb,     -- 组合 SKU 拆分明细 [{"sku":"...", "qty":2}]
    mapping_status    VARCHAR(20) NOT NULL DEFAULT 'MATCHED', -- MATCHED / UNMAPPED / CONFLICT
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (tenant_code, shop_platform, shop_sku)
);

-- 3. 跨境云仓履约订单主表（热表：保留近 6 个月内订单）
CREATE TABLE IF NOT EXISTS orders (
    order_no              VARCHAR(40) PRIMARY KEY,
    external_order_no     VARCHAR(64) NOT NULL,
    tenant_code           VARCHAR(32) NOT NULL REFERENCES tenants(tenant_code),
    source_channel        VARCHAR(24) NOT NULL,               -- OMS_PUSH / ERP_SYNC / OPEN_API / TMS_MANUAL / SYSTEM_SELF
    warehouse_code        VARCHAR(24) NOT NULL,               -- SZ-A01 / US-LA02 / DE-HAM01
    shop_platform         VARCHAR(32) NOT NULL,
    shop_sku              VARCHAR(64) NOT NULL,
    warehouse_sku         VARCHAR(64),                        -- 未映射时为 NULL
    quantity              INT NOT NULL DEFAULT 1,
    -- 主状态机：PENDING_AUDIT -> PENDING_DISPATCH -> PENDING_SHIP -> SHIPPING -> COMPLETED
    order_status          VARCHAR(24) NOT NULL,
    -- 发货中仓库细分子状态：ALLOCATING(配货) / PICKING(分拣) / VERIFYING(校验) / PACKING(打包) / DONE
    warehouse_task_status VARCHAR(24),
    carrier_code          VARCHAR(32),                        -- YUNTU / YANWEN / 4PX / USPS
    tracking_no           VARCHAR(64),
    packaging_code        VARCHAR(32),                        -- 匹配包材规格：BOX-S / BOX-M / BAG-L
    need_mes_processing   BOOLEAN NOT NULL DEFAULT FALSE,     -- 是否需要 MES 增值加工（贴标/换标/组装）
    mes_task_type         VARCHAR(32),                        -- LABELING / REPACKING / ASSEMBLY
    audit_block_reason    TEXT,                               -- 待审核/拦截原因
    total_fee_cny         NUMERIC(10, 2) NOT NULL DEFAULT 0.00,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    shipped_at            TIMESTAMPTZ,
    completed_at          TIMESTAMPTZ
);

-- 4. 历史归档订单表（已完成满 6 个月后定时归档至此表）
CREATE TABLE IF NOT EXISTS orders_archive (
    order_no              VARCHAR(40) PRIMARY KEY,
    external_order_no     VARCHAR(64) NOT NULL,
    tenant_code           VARCHAR(32) NOT NULL,
    source_channel        VARCHAR(24) NOT NULL,
    warehouse_code        VARCHAR(24) NOT NULL,
    shop_sku              VARCHAR(64) NOT NULL,
    warehouse_sku         VARCHAR(64),
    quantity              INT NOT NULL DEFAULT 1,
    order_status          VARCHAR(24) NOT NULL,
    carrier_code          VARCHAR(32),
    tracking_no           VARCHAR(64),
    total_fee_cny         NUMERIC(10, 2) NOT NULL DEFAULT 0.00,
    created_at            TIMESTAMPTZ NOT NULL,
    completed_at          TIMESTAMPTZ NOT NULL,
    archived_at           TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 5. 费用账单与快照流水表（用于排查包材费快照不一致、MES 加工费漏扣/重复扣、尾程异常）
CREATE TABLE IF NOT EXISTS billing_ledger (
    id                BIGSERIAL PRIMARY KEY,
    order_no          VARCHAR(40) NOT NULL,
    tenant_code       VARCHAR(32) NOT NULL,
    fee_type          VARCHAR(32) NOT NULL,                   -- HANDLING(操作费) / PACKAGING(包材费) / MES_PROCESS(MES加工费) / LAST_MILE(尾程运费)
    expected_amount   NUMERIC(10, 2) NOT NULL,                -- 按规则应扣金额
    charged_amount    NUMERIC(10, 2) NOT NULL,                -- 实际入账扣费金额（0 表示漏扣，大于预期表示多扣/重复扣）
    charge_count      INT NOT NULL DEFAULT 1,                 -- 实际扣费次数（>1 说明重复扣费）
    snapshot_meta     JSONB NOT NULL DEFAULT '{}'::jsonb,     -- 计费快照上下文（包材编码、重量、MES工单号等）
    anomaly_flag      BOOLEAN NOT NULL DEFAULT FALSE,
    anomaly_note      TEXT,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_billing_order_no ON billing_ledger(order_no);

-- 6. 物流轨迹表（用于排查交运失败、尾程超期未上网、触发赔付核查）
CREATE TABLE IF NOT EXISTS logistics_tracks (
    id                BIGSERIAL PRIMARY KEY,
    order_no          VARCHAR(40) NOT NULL,
    tracking_no       VARCHAR(64) NOT NULL,
    carrier_code      VARCHAR(32) NOT NULL,
    service_channel   VARCHAR(64) NOT NULL,                   -- 如：云途全球专线挂号(标快)
    track_status      VARCHAR(24) NOT NULL,                   -- LABEL_CREATED / IN_TRANSIT / DELAYED / DELIVERED / LOST
    last_event_time   TIMESTAMPTZ NOT NULL,
    last_event_desc   TEXT NOT NULL,
    days_without_scan INT NOT NULL DEFAULT 0,                 -- 连续无新轨迹天数
    declared_value_usd NUMERIC(10, 2) NOT NULL DEFAULT 0.00,  -- 申报价值（用于核算赔付上限）
    track_events      JSONB NOT NULL DEFAULT '[]'::jsonb,
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_tracks_order_no ON logistics_tracks(order_no);
CREATE INDEX IF NOT EXISTS idx_tracks_tracking_no ON logistics_tracks(tracking_no);

-- 7. 仓位与进销存每日快照表（模拟历史字段截断导致仓位快照缺失/偏差的诊断场景）
CREATE TABLE IF NOT EXISTS inventory_snapshots (
    id                      BIGSERIAL PRIMARY KEY,
    snapshot_date           DATE NOT NULL,
    tenant_code             VARCHAR(32) NOT NULL,
    warehouse_code          VARCHAR(24) NOT NULL,
    warehouse_sku           VARCHAR(64) NOT NULL,
    ledger_stock_qty        INT NOT NULL,                     -- 按出入库流水推算的理论库存
    snapshot_stock_qty      INT NOT NULL,                     -- 快照表记录的库存
    bin_volume_cbm          NUMERIC(10, 3) NOT NULL,          -- 快照记录占用仓位(立方米)
    expected_volume_cbm     NUMERIC(10, 3) NOT NULL,          -- 理论仓位占用(立方米)
    raw_bin_detail          TEXT,                             -- 模拟早期字段长度受限被截断的仓位明细
    is_truncated_corrupted  BOOLEAN NOT NULL DEFAULT FALSE,   -- 是否因历史字段截断导致数据损坏
    note                    TEXT,
    UNIQUE (snapshot_date, tenant_code, warehouse_code, warehouse_sku)
);

-- 8. 运维/赔付/调账/核销工单表（供 MCP 写工具 + LangGraph HITL 人工审批落库）
CREATE TABLE IF NOT EXISTS compensation_tickets (
    ticket_no         VARCHAR(40) PRIMARY KEY,
    order_no          VARCHAR(40),
    tenant_code       VARCHAR(32) NOT NULL,
    ticket_type       VARCHAR(32) NOT NULL,                   -- BILLING_ADJUST(账单调账) / LOGISTICS_CLAIM(物流赔付) / INVENTORY_REPAIR(快照补数核销) / SKU_MAPPING_FIX(SKU映射补配)
    amount_cny        NUMERIC(10, 2) NOT NULL DEFAULT 0.00,
    reason            TEXT NOT NULL,
    rule_citation     TEXT,                                   -- 命中的规则条款依据
    status            VARCHAR(24) NOT NULL DEFAULT 'APPROVED',-- APPROVED / REJECTED / PROCESSING / CLOSED
    approved_by       VARCHAR(64) NOT NULL DEFAULT 'ops_reviewer',
    thread_id         VARCHAR(128),                           -- 关联 LangGraph 会话 thread_id
    idempotency_key   VARCHAR(128),                           -- 幂等重试键（同一次审批重试返回原工单）
    biz_dedup_key     VARCHAR(128),                           -- 非订单型工单业务防重键（如 租户:仓库:SKU:类型）
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 数据库级原子防重约束（彻底消除先查后插并发竞态）
CREATE UNIQUE INDEX IF NOT EXISTS uq_tickets_idempotency_key
    ON compensation_tickets (idempotency_key)
    WHERE idempotency_key IS NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS uq_tickets_active_order_type
    ON compensation_tickets (order_no, ticket_type)
    WHERE order_no IS NOT NULL AND status IN ('APPROVED', 'PROCESSING');

CREATE UNIQUE INDEX IF NOT EXISTS uq_tickets_active_biz_key
    ON compensation_tickets (biz_dedup_key)
    WHERE biz_dedup_key IS NOT NULL AND status IN ('APPROVED', 'PROCESSING');

-- 9. 企业级 RAG 知识库文档与父子分块表（pgvector + 全文检索）
CREATE TABLE IF NOT EXISTS kb_documents (
    id                BIGSERIAL PRIMARY KEY,
    doc_key           VARCHAR(64) UNIQUE NOT NULL,
    doc_title         VARCHAR(200) NOT NULL,
    category          VARCHAR(64) NOT NULL,                   -- LOGISTICS_CLAIM / BILLING_SOP / SKU_SOP / INVENTORY_SOP
    version           VARCHAR(32) NOT NULL DEFAULT 'v1.0',
    raw_content       TEXT NOT NULL,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS kb_chunks (
    id                BIGSERIAL PRIMARY KEY,
    chunk_uid         VARCHAR(80) UNIQUE NOT NULL,
    document_id       BIGINT NOT NULL REFERENCES kb_documents(id) ON DELETE CASCADE,
    doc_title         VARCHAR(200) NOT NULL,
    section_title     VARCHAR(200) NOT NULL,
    parent_content    TEXT NOT NULL,                          -- 父级完整段落（注入 LLM 保证上下文完整）
    child_content     TEXT NOT NULL,                          -- 子级精准切片（用于向量 & BM25 精准召回）
    char_start        INT NOT NULL DEFAULT 0,                 -- 原文起始偏移（供前端高亮定位）
    char_end          INT NOT NULL DEFAULT 0,                 -- 原文结束偏移
    embedding         vector(1024),                           -- 兼容 bge-m3 / text-embedding-v3 (1024 维)
    fts_tokens        TEXT NOT NULL DEFAULT '',               -- 预分词全文检索文本（用于中文 BM25 / FTS）
    metadata          JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_kb_chunks_doc_id ON kb_chunks(document_id);
CREATE INDEX IF NOT EXISTS idx_kb_chunks_embedding_hnsw
    ON kb_chunks USING hnsw (embedding vector_cosine_ops);

-- 10. 全链路订单/SKU 关键操作日志表（供仓库/客服按需回溯推单、审单、波次、面单、扣费、轨迹、归档时间线）
CREATE TABLE IF NOT EXISTS order_operation_logs (
    id                BIGSERIAL PRIMARY KEY,
    order_no          VARCHAR(40),                              -- 关联订单号（仓位/库存级日志可为空）
    sku_code          VARCHAR(64),                              -- 关联店铺 SKU 或仓内 SKU
    action_title      VARCHAR(100) NOT NULL,                    -- 动作标题（如：外部推单落库 / 规则审单拦截 / 称重扣费重试）
    content           TEXT NOT NULL,                            -- 操作详情与拦截日志原文
    operator          VARCHAR(64) NOT NULL DEFAULT 'system',    -- 操作人或定时任务标识
    service_module    VARCHAR(32) NOT NULL,                     -- 所属后台模块：wms-api / wms-exe / wms-run
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_op_logs_order_no ON order_operation_logs(order_no, created_at);
CREATE INDEX IF NOT EXISTS idx_op_logs_sku_code ON order_operation_logs(sku_code, created_at);
