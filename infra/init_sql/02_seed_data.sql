-- ============================================================
-- WMS-Copilot 6 大脱敏业务演示场景种子数据
-- ============================================================

-- 1. 租户数据
INSERT INTO tenants (tenant_code, tenant_name, status, balance_cny, credit_limit_cny) VALUES
('TNT-STAR',  '星辰跨境贸易（脱敏模拟租户）', 'ACTIVE', 18500.00, 5000.00),
('TNT-NOVA',  '诺瓦出海云商（脱敏模拟租户）', 'ACTIVE', 230.50,   0.00)
ON CONFLICT (tenant_code) DO NOTHING;

-- 2. SKU 映射数据（包含：正常多店铺映射、组合 SKU、未映射留存）
INSERT INTO sku_mappings (tenant_code, shop_platform, shop_sku, warehouse_sku, is_combo, combo_components, mapping_status) VALUES
('TNT-STAR', 'AMAZON',  'AMZ-EARBUD-BLK-01', 'SKU-WH-1001', FALSE, '[]'::jsonb, 'MATCHED'),
('TNT-STAR', 'SHOPIFY', 'SHP-TWS-BLACK',     'SKU-WH-1001', FALSE, '[]'::jsonb, 'MATCHED'),
('TNT-STAR', 'TIKTOK',  'TT-EARBUD-PRO-NEW', NULL,          FALSE, '[]'::jsonb, 'UNMAPPED'),
('TNT-STAR', 'AMAZON',  'AMZ-CAMP-BUNDLE',   'SKU-WH-2008', TRUE,  '[{"sku":"SKU-WH-2001","qty":1},{"sku":"SKU-WH-2002","qty":2}]'::jsonb, 'MATCHED'),
('TNT-NOVA', 'EBAY',    'EB-LED-LAMP-9001',  'SKU-WH-9001', FALSE, '[]'::jsonb, 'MATCHED')
ON CONFLICT (tenant_code, shop_platform, shop_sku) DO NOTHING;

-- 3. 订单主表（场景 1、2、3、6）
-- 场景 1：CB202611200001 - TikTok 新店铺推单，店铺 SKU 未匹配仓内 SKU，卡在 PENDING_AUDIT（待审核）
-- 场景 2：CB202611200002 - ERP 定时同步推单，需要 MES 贴标加工；已发货完成，但账单包材费重复扣 2 次 + MES 加工费漏扣
-- 场景 3：CB202611150003 - 客户开放 API 推单，走云途专线，交运后已连续 8 天无上网扫描轨迹（触发赔付条款）
-- 场景 6：CB202611280006 - 正常已完成订单（对照组，核查无异常，防幻觉）
INSERT INTO orders (
    order_no, external_order_no, tenant_code, source_channel, warehouse_code,
    shop_platform, shop_sku, warehouse_sku, quantity,
    order_status, warehouse_task_status, carrier_code, tracking_no,
    packaging_code, need_mes_processing, mes_task_type, audit_block_reason,
    total_fee_cny, created_at, shipped_at, completed_at
) VALUES
(
    'CB202611200001', 'TT-20261120-88412', 'TNT-STAR', 'OMS_PUSH', 'SZ-A01',
    'TIKTOK', 'TT-EARBUD-PRO-NEW', NULL, 2,
    'PENDING_AUDIT', NULL, 'YUNTU', NULL,
    'BOX-S', FALSE, NULL, 'SKU_UNMAPPED: 店铺SKU [TT-EARBUD-PRO-NEW] 未绑定仓内SKU，订单已暂存待补配',
    0.00, '2026-11-20 09:15:00+08', NULL, NULL
),
(
    'CB202611200002', 'ERP-20261120-77105', 'TNT-STAR', 'ERP_SYNC', 'SZ-A01',
    'AMAZON', 'AMZ-CAMP-BUNDLE', 'SKU-WH-2008', 1,
    'COMPLETED', 'DONE', 'YANWEN', 'YW9928172635CN',
    'BOX-M', TRUE, 'LABELING', NULL,
    58.60, '2026-11-20 10:30:00+08', '2026-11-21 15:20:00+08', '2026-11-27 11:00:00+08'
),
(
    'CB202611150003', 'API-20261115-30921', 'TNT-STAR', 'OPEN_API', 'SZ-A01',
    'SHOPIFY', 'SHP-TWS-BLACK', 'SKU-WH-1001', 1,
    'SHIPPING', 'PACKING', 'YUNTU', 'YT263190088123456',
    'BOX-S', FALSE, NULL, NULL,
    42.00, '2026-11-15 14:00:00+08', '2026-11-16 18:40:00+08', NULL
),
(
    'CB202611280006', 'OMS-20261128-99012', 'TNT-STAR', 'OMS_PUSH', 'SZ-A01',
    'AMAZON', 'AMZ-EARBUD-BLK-01', 'SKU-WH-1001', 1,
    'COMPLETED', 'DONE', 'YUNTU', 'YT263320099887766',
    'BOX-S', FALSE, NULL, NULL,
    36.50, '2026-11-24 08:20:00+08', '2026-11-24 17:00:00+08', '2026-11-29 14:10:00+08'
)
ON CONFLICT (order_no) DO NOTHING;

-- 4. 历史归档订单表（场景 5：超过半年的历史已完成订单，运营在热表搜不到）
INSERT INTO orders_archive (
    order_no, external_order_no, tenant_code, source_channel, warehouse_code,
    shop_sku, warehouse_sku, quantity, order_status, carrier_code, tracking_no,
    total_fee_cny, created_at, completed_at, archived_at
) VALUES
(
    'CB202603100088', 'ERP-20260310-10492', 'TNT-STAR', 'ERP_SYNC', 'SZ-A01',
    'AMZ-EARBUD-BLK-01', 'SKU-WH-1001', 3, 'COMPLETED', '4PX', '4PX300019283746',
    95.40, '2026-03-10 11:05:00+08', '2026-03-18 16:30:00+08', '2026-09-20 02:00:00+08'
)
ON CONFLICT (order_no) DO NOTHING;

-- 5. 费用账单明细（覆盖场景 2 异常与场景 6 正常对照）
INSERT INTO billing_ledger (
    order_no, tenant_code, fee_type, expected_amount, charged_amount, charge_count,
    snapshot_meta, anomaly_flag, anomaly_note
) VALUES
-- 场景 2：CB202611200002（包材费重复扣 2 次多扣 4.50 元；MES 贴标加工费漏扣 3.00 元；净差额需退还租户 1.50 元并补挂 MES 加工记录）
('CB202611200002', 'TNT-STAR', 'HANDLING',    3.50,  3.50, 1, '{"rule":"标准出库操作费"}'::jsonb, FALSE, NULL),
('CB202611200002', 'TNT-STAR', 'PACKAGING',   4.50,  9.00, 2, '{"packaging_code":"BOX-M","unit_price":4.50,"duplicate_batch_id":"RETRY-9912"}'::jsonb, TRUE, '包材费因异步重试未幂等导致重复扣费 2 次（多扣 4.50 元）'),
('CB202611200002', 'TNT-STAR', 'MES_PROCESS', 3.00,  0.00, 0, '{"mes_task_type":"LABELING","mes_wo_no":"MES-20261120-551","erp_callback":"TIMEOUT"}'::jsonb, TRUE, 'ERP 推 MES 贴标加工回调超时，仓库已完成贴标但账单漏扣 3.00 元'),
('CB202611200002', 'TNT-STAR', 'LAST_MILE',  46.10, 46.10, 1, '{"carrier":"YANWEN","weight_kg":0.62}'::jsonb, FALSE, NULL),

-- 场景 3：CB202611150003（计费本身正常，问题在物流超期）
('CB202611150003', 'TNT-STAR', 'HANDLING',    3.50,  3.50, 1, '{"rule":"标准出库操作费"}'::jsonb, FALSE, NULL),
('CB202611150003', 'TNT-STAR', 'PACKAGING',   2.50,  2.50, 1, '{"packaging_code":"BOX-S"}'::jsonb, FALSE, NULL),
('CB202611150003', 'TNT-STAR', 'LAST_MILE',  36.00, 36.00, 1, '{"carrier":"YUNTU","weight_kg":0.35}'::jsonb, FALSE, NULL),

-- 场景 6：CB202611280006（完全正常对照组）
('CB202611280006', 'TNT-STAR', 'HANDLING',    3.50,  3.50, 1, '{"rule":"标准出库操作费"}'::jsonb, FALSE, NULL),
('CB202611280006', 'TNT-STAR', 'PACKAGING',   2.50,  2.50, 1, '{"packaging_code":"BOX-S"}'::jsonb, FALSE, NULL),
('CB202611280006', 'TNT-STAR', 'LAST_MILE',  30.50, 30.50, 1, '{"carrier":"YUNTU","weight_kg":0.28}'::jsonb, FALSE, NULL);

-- 6. 物流轨迹数据（场景 3 超期未上网 + 场景 6 正常妥投）
INSERT INTO logistics_tracks (
    order_no, tracking_no, carrier_code, service_channel, track_status,
    last_event_time, last_event_desc, days_without_scan, declared_value_usd, track_events
) VALUES
(
    'CB202611150003', 'YT263190088123456', 'YUNTU', '云途全球专线挂号(标快)', 'DELAYED',
    '2026-11-16 19:10:00+08', '已交接深圳云途分拨中心待揽收上网（此后连续 8 天无更新）', 8, 28.00,
    '[
        {"time": "2026-11-15 16:00:00+08", "desc": "系统交运成功，生成运单号 YT263190088123456"},
        {"time": "2026-11-16 18:40:00+08", "desc": "深圳云仓 SZ-A01 扫描出库装车"},
        {"time": "2026-11-16 19:10:00+08", "desc": "交接云途深圳分拨中心待上网扫描"}
    ]'::jsonb
),
(
    'CB202611280006', 'YT263320099887766', 'YUNTU', '云途全球专线挂号(标快)', 'DELIVERED',
    '2026-11-29 14:10:00+08', '美国洛杉矶尾程已妥投签收', 0, 25.00,
    '[
        {"time": "2026-11-24 17:00:00+08", "desc": "深圳云仓 SZ-A01 出库"},
        {"time": "2026-11-25 04:20:00+08", "desc": "云途深圳分拨中心已揽收上网"},
        {"time": "2026-11-29 14:10:00+08", "desc": "尾程已妥投签收"}
    ]'::jsonb
);

-- 7. 仓位与进销存快照数据（场景 4：模拟历史字段过短截断导致连续数月仓位/库存快照偏差）
INSERT INTO inventory_snapshots (
    snapshot_date, tenant_code, warehouse_code, warehouse_sku,
    ledger_stock_qty, snapshot_stock_qty, bin_volume_cbm, expected_volume_cbm,
    raw_bin_detail, is_truncated_corrupted, note
) VALUES
('2026-09-30', 'TNT-NOVA', 'SZ-A01', 'SKU-WH-9001', 1200, 1200, 12.000, 12.000, 'A01-01:400;A01-02:400;A01-03:400', FALSE, '字段长度未超限，快照正常'),
('2026-10-31', 'TNT-NOVA', 'SZ-A01', 'SKU-WH-9001', 1650, 1180, 11.800, 16.500, 'A01-01:400;A01-02:400;A01-03:380;A01-04:...[TRUNCATED]', TRUE, '历史 raw_bin_detail 字段长度截断导致后半段库位丢失，快照少算 470 件 / 4.700 CBM'),
('2026-11-25', 'TNT-NOVA', 'SZ-A01', 'SKU-WH-9001', 1920, 1210, 12.100, 19.200, 'A01-01:410;A01-02:400;A01-03:400;A01-04:...[TRUNCATED]', TRUE, '仓位持续增长且字段仍截断，累计快照偏差 710 件 / 7.100 CBM，需按仓位增长拟合算法补数并核销仓储费')
ON CONFLICT (snapshot_date, tenant_code, warehouse_code, warehouse_sku) DO NOTHING;

-- 8. 预置一条已关闭历史工单（供 list_related_tickets 工具查询验证）
INSERT INTO compensation_tickets (
    ticket_no, order_no, tenant_code, ticket_type, amount_cny, reason, rule_citation, status, approved_by
) VALUES
(
    'TK202611100001', 'CB202611280006', 'TNT-STAR', 'BILLING_ADJUST', 0.00,
    '历史例行账单抽检核对无异常归档', '《云仓计费核对SOP》第2.1条', 'CLOSED', 'system_audit'
)
ON CONFLICT (ticket_no) DO NOTHING;
