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

-- 5. 费用账单明细（覆盖场景 2 异常与场景 6 正常对照，幂等写入）
INSERT INTO billing_ledger (
    order_no, tenant_code, fee_type, expected_amount, charged_amount, charge_count,
    snapshot_meta, anomaly_flag, anomaly_note
)
SELECT v.order_no, v.tenant_code, v.fee_type, v.expected_amount, v.charged_amount, v.charge_count,
       v.snapshot_meta, v.anomaly_flag, v.anomaly_note
FROM (
    VALUES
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
    ('CB202611280006', 'TNT-STAR', 'LAST_MILE',  30.50, 30.50, 1, '{"carrier":"YUNTU","weight_kg":0.28}'::jsonb, FALSE, NULL)
) AS v(order_no, tenant_code, fee_type, expected_amount, charged_amount, charge_count, snapshot_meta, anomaly_flag, anomaly_note)
WHERE NOT EXISTS (
    SELECT 1 FROM billing_ledger b
    WHERE b.order_no = v.order_no AND b.fee_type = v.fee_type
);

-- 6. 物流轨迹数据（场景 3 超期未上网 + 场景 6 正常妥投，幂等写入）
INSERT INTO logistics_tracks (
    order_no, tracking_no, carrier_code, service_channel, track_status,
    last_event_time, last_event_desc, days_without_scan, declared_value_usd, track_events
)
SELECT v.order_no, v.tracking_no, v.carrier_code, v.service_channel, v.track_status,
       v.last_event_time, v.last_event_desc, v.days_without_scan, v.declared_value_usd, v.track_events
FROM (
    VALUES
    (
        'CB202611150003', 'YT263190088123456', 'YUNTU', '云途全球专线挂号(标快)', 'DELAYED',
        '2026-11-16 19:10:00+08'::timestamptz, '已交接深圳云途分拨中心待揽收上网（此后连续 8 天无更新）', 8, 28.00,
        '[
            {"time": "2026-11-15 16:00:00+08", "desc": "系统交运成功，生成运单号 YT263190088123456"},
            {"time": "2026-11-16 18:40:00+08", "desc": "深圳云仓 SZ-A01 扫描出库装车"},
            {"time": "2026-11-16 19:10:00+08", "desc": "交接云途深圳分拨中心待上网扫描"}
        ]'::jsonb
    ),
    (
        'CB202611280006', 'YT263320099887766', 'YUNTU', '云途全球专线挂号(标快)', 'DELIVERED',
        '2026-11-29 14:10:00+08'::timestamptz, '美国洛杉矶尾程已妥投签收', 0, 25.00,
        '[
            {"time": "2026-11-24 17:00:00+08", "desc": "深圳云仓 SZ-A01 出库"},
            {"time": "2026-11-25 04:20:00+08", "desc": "云途深圳分拨中心已揽收上网"},
            {"time": "2026-11-29 14:10:00+08", "desc": "尾程已妥投签收"}
        ]'::jsonb
    )
) AS v(order_no, tracking_no, carrier_code, service_channel, track_status, last_event_time, last_event_desc, days_without_scan, declared_value_usd, track_events)
WHERE NOT EXISTS (
    SELECT 1 FROM logistics_tracks t
    WHERE t.order_no = v.order_no AND t.tracking_no = v.tracking_no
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

-- 9. 全链路操作日志种子数据（覆盖 6 大脱敏业务场景，幂等写入）
INSERT INTO order_operation_logs (
    order_no, sku_code, action_title, content, operator, service_module, created_at
)
SELECT v.order_no, v.sku_code, v.action_title, v.content, v.operator, v.service_module, v.created_at
FROM (
    VALUES
    -- 场景 1：CB202611200001（TikTok 新店铺推单，SKU 未映射卡在待审核）
    ('CB202611200001', 'TT-EARBUD-PRO-NEW', 'OMS 推单入库', '接收自有 OMS 推送的 TikTok 订单 TT-20261120-88412，校验租户 TNT-STAR 状态正常（余额 18500.00 元），落库生成待审核订单。', 'oms_gateway', 'wms-api', '2026-11-20 09:15:02+08'::timestamptz),
    ('CB202611200001', 'TT-EARBUD-PRO-NEW', '规则审单 SKU 校验拦截', '执行待审核前置规则校验：租户额度、渠道 YUNTU 与包材 BOX-S 均通过，但店铺货号 TT-EARBUD-PRO-NEW 未绑定仓内货号，订单保留在待审核状态等待人工补配。', 'audit_rule_engine', 'wms-exe', '2026-11-20 09:15:05+08'::timestamptz),
    ('CB202611200001', 'TT-EARBUD-PRO-NEW', '留存占位映射写入', '自动在 SKU 映射表生成未匹配占位记录，已推送待补配提醒至租户待办队列，未进入交运拉面单环节。', 'audit_rule_engine', 'wms-exe', '2026-11-20 09:15:06+08'::timestamptz),

    -- 场景 2：CB202611200002（包材费异步重试重复扣 + MES 贴标回调超时漏扣）
    ('CB202611200002', 'SKU-WH-2008', 'ERP 定时拉单与审单放行', '定时任务同步外部单 ERP-20261120-77105，组合货号 SKU-WH-2008 映射匹配成功，标记需要 MES 贴标加工，审核放行。', 'erp_sync_job', 'wms-api', '2026-11-20 10:30:05+08'::timestamptz),
    ('CB202611200002', 'SKU-WH-2008', '波次配货与打包出库', '深圳 A 仓完成组合子件占库配货、分拣复核与中号纸箱 BOX-M 打包，同时下发 MES 贴标工单 MES-20261120-551；燕文面单 YW9928172635CN 压缩打印完成并扫描出库。', 'wh_packer_07', 'wms-exe', '2026-11-21 15:20:00+08'::timestamptz),
    ('CB202611200002', 'SKU-WH-2008', '称重扣费包材重复入账告警', '出库计费批处理任务（批次 RETRY-9912）因网络抖动触发异步重试且缺少包材幂等键，导致中号纸箱 BOX-M 包材费 4.50 元连续扣款 2 次（实扣 9.00 元）。', 'billing_async_worker', 'wms-run', '2026-11-21 15:22:18+08'::timestamptz),
    ('CB202611200002', 'SKU-WH-2008', 'MES 贴标回调超时漏扣', 'MES 车间已完成工单 MES-20261120-551 贴标，但完工结果回传计费中心超时，导致 3.00 元贴标加工费未入账（实扣 0.00 元）。', 'mes_callback_sync', 'wms-run', '2026-11-21 15:25:40+08'::timestamptz),

    -- 场景 3：CB202611150003（云途专线连续 8 天无上网扫描）
    ('CB202611150003', 'SKU-WH-1001', '开放 API 推单与交运拉面单', '接收客户开放 API 订单 API-20261115-30921，校验通过并向云途渠道申请面单成功，获取运单号 YT263190088123456。', 'open_api_gateway', 'wms-api', '2026-11-15 16:00:10+08'::timestamptz),
    ('CB202611150003', 'SKU-WH-1001', '面单压缩打印与装车交接', '深圳 A 仓完成小号纸箱 BOX-S 打包与面单压缩打印，于 11-16 18:40 扫描装车并在 19:10 交接云途深圳分拨中心。', 'wh_dispatch_03', 'wms-exe', '2026-11-16 19:10:00+08'::timestamptz),
    ('CB202611150003', 'SKU-WH-1001', '异步轨迹同步超期预警', '物流轨迹定时同步任务连续 8 天轮询云途接口未获取到揽收上网扫描节点，触发超期预警，达到云途 7 天无上网赔付核查门槛。', 'track_sync_cron', 'wms-run', '2026-11-24 20:00:00+08'::timestamptz),

    -- 场景 4：SKU-WH-9001（仓位每日快照历史字段截断导致少算）
    (NULL, 'SKU-WH-9001', '9 月末进销存快照正常落库', '深圳 A 仓每日凌晨 02:00 汇总 SKU-WH-9001 库位占用（3 个库位，理论与快照均为 1200 件 / 12.000 立方米），对账一致。', 'snapshot_daily_cron', 'wms-run', '2026-09-30 02:05:12+08'::timestamptz),
    (NULL, 'SKU-WH-9001', '10 月末快照库位明细截断异常', '库存扩容至 4 个以上库位，旧版快照拼接库位明细超出字段长度被截断（末尾出现截断标记），导致快照少算 470 件 / 4.700 立方米。', 'snapshot_daily_cron', 'wms-run', '2026-10-31 02:06:33+08'::timestamptz),
    (NULL, 'SKU-WH-9001', '11 月仓位偏差扩大触发核销告警', '最新快照理论流水 1920 件但快照仅统计 1210 件，累计少算 710 件 / 7.100 立方米，巡检打标截断损坏并建议按线性拟合补数核销。', 'snapshot_audit_job', 'wms-run', '2026-11-25 02:10:00+08'::timestamptz),

    -- 场景 5：CB202603100088（超过半年已完成订单定时迁移归档库）
    ('CB202603100088', 'SKU-WH-1001', '历史订单履约完成', 'ERP 同步单 ERP-20260310-10492 经深圳 A 仓打包并通过递四方（4PX300019283746）发出，于 2026-03-18 完成签收闭环。', 'wh_dispatch_01', 'wms-exe', '2026-03-18 16:30:00+08'::timestamptz),
    ('CB202603100088', 'SKU-WH-1001', '半年冷热分离定时归档', '订单已完成满 6 个月，月度归档任务将其从在线热表迁移至历史归档库（只读留存），因此在常规订单后台默认搜不到。', 'order_archive_cron', 'wms-run', '2026-09-20 02:00:15+08'::timestamptz),

    -- 场景 6：CB202611280006（正常已完成对照组）
    ('CB202611280006', 'SKU-WH-1001', '推单审单与交运出库', 'OMS 推单校验通过，深圳 A 仓完成配货、分拣、打包称重及云途面单打印出库，操作费/包材费/尾程运费计费一次准确扣款。', 'wh_packer_02', 'wms-exe', '2026-11-24 17:00:00+08'::timestamptz),
    ('CB202611280006', 'SKU-WH-1001', '轨迹同步妥投签收', '云途分拨次日正常上网，2026-11-29 14:10 尾程美国洛杉矶已妥投签收，订单状态流转至已完成，全链路无异常。', 'track_sync_cron', 'wms-run', '2026-11-29 14:15:00+08'::timestamptz)
) AS v(order_no, sku_code, action_title, content, operator, service_module, created_at)
WHERE NOT EXISTS (
    SELECT 1
    FROM order_operation_logs l
    WHERE l.action_title = v.action_title
      AND l.created_at = v.created_at
      AND COALESCE(l.order_no, '') = COALESCE(v.order_no, '')
);
