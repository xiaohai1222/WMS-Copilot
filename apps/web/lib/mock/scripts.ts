import { MAX_TICKET_AMOUNT_CNY, MCP_TOOLS, TICKET_TYPE } from "@/lib/constants";
import { resolveScenarioId } from "@/lib/mock/scenarios";
import {
  cite,
  finish,
  interrupt,
  phase,
  phaseDone,
  tokens,
  toolEnd,
  toolStart,
} from "@/lib/mock/frames";
import type { CitationItem, SseEvent, TicketPayload, TicketView } from "@/lib/types";

const SKU_CITATIONS: CitationItem[] = [
  {
    index: 1,
    chunk_id: "sku-sop-2-3",
    doc_title: "组合 SKU 与店铺映射异常处理 SOP（脱敏）",
    section: "2.3 未映射拦截",
    snippet:
      "店铺 SKU 未绑定仓内 SKU 时，订单必须停留在待审核 PENDING_AUDIT，禁止进入交运。系统只保留推单事实，不自动猜测仓内编码。",
    highlight: "订单必须停留在待审核 PENDING_AUDIT，禁止进入交运",
  },
  {
    index: 2,
    chunk_id: "sku-sop-2-4",
    doc_title: "组合 SKU 与店铺映射异常处理 SOP（脱敏）",
    section: "2.4 同租户参考映射",
    snippet:
      "同租户下其他店铺已经 MATCHED 的映射只能作为补配参考。未经过人工确认，不得把参考仓内 SKU 写回当前未映射订单。",
    highlight: "不得把参考仓内 SKU 写回当前未映射订单",
  },
];

const BILLING_CITATIONS: CitationItem[] = [
  {
    index: 1,
    chunk_id: "billing-sop-3-2",
    doc_title: "云仓包材与 MES 加工费计费标准（脱敏）",
    section: "3.2 包材费幂等",
    snippet:
      "同一订单、同一包材编码只允许扣费一次。异步重试若未携带幂等批次，会造成 PACKAGING 重复入账，差额应通过 BILLING_ADJUST 退还租户。",
    highlight: "同一订单、同一包材编码只允许扣费一次",
  },
  {
    index: 2,
    chunk_id: "billing-sop-4-1",
    doc_title: "云仓包材与 MES 加工费计费标准（脱敏）",
    section: "4.1 MES 回调超时",
    snippet:
      "仓库已完成贴标但 ERP 回调超时时，MES_PROCESS 仍应按加工任务计费。漏扣与包材多扣要分项列明，净额退补不能掩盖明细异常。",
    highlight: "漏扣与包材多扣要分项列明",
  },
];

const CLAIM_CITATIONS: CitationItem[] = [
  {
    index: 1,
    chunk_id: "yuntu-claim-1-2",
    doc_title: "云途全球专线超时与丢件赔付规则（脱敏）",
    section: "1.2 未上网赔付",
    snippet:
      "云途全球专线挂号交运后，连续无扫描超过 5 天视为超期未上网。赔付金额按申报价值乘以演示汇率 7.00 计提，工单类型使用 LOGISTICS_CLAIM，必须人工确认后才能落库。",
    highlight: "连续无扫描超过 5 天视为超期未上网",
  },
  {
    index: 2,
    chunk_id: "yuntu-claim-1-4",
    doc_title: "云途全球专线超时与丢件赔付规则（脱敏）",
    section: "1.4 轨迹补拉与赔付的边界",
    snippet:
      "trigger_track_resync 只向承运商排队补拉轨迹，不改变账单和赔付责任。补拉任务不能代替 LOGISTICS_CLAIM 审批。",
    highlight: "补拉任务不能代替 LOGISTICS_CLAIM 审批",
  },
];

const INVENTORY_CITATIONS: CitationItem[] = [
  {
    index: 1,
    chunk_id: "inventory-sop-5-2",
    doc_title: "仓位快照截断与进销存补数核销手册（脱敏）",
    section: "5.2 历史字段截断",
    snippet:
      "raw_bin_detail 被截断时，快照库存和仓位体积都会少计后半段库位。此类问题使用 INVENTORY_REPAIR，允许不绑定单笔订单，但必须写明租户编码。",
    highlight: "允许不绑定单笔订单，但必须写明租户编码",
  },
];

const ARCHIVE_CITATIONS: CitationItem[] = [
  {
    index: 1,
    chunk_id: "archive-policy-1",
    doc_title: "跨境云仓订单归档策略（脱敏）",
    section: "1. 满六个月迁移",
    snippet:
      "已完成超过 6 个月的订单由定时任务从热表 orders 迁移到 orders_archive。热表查无此单时，应先下钻归档库，再判断是不是丢单。",
    highlight: "热表查无此单时，应先下钻归档库",
  },
];

const CONTROL_CITATIONS: CitationItem[] = [
  {
    index: 1,
    chunk_id: "billing-sop-2-1",
    doc_title: "云仓计费核对 SOP（脱敏）",
    section: "2.1 例行抽检",
    snippet:
      "账单各项预期与实扣一致、物流已妥投、且没有未关闭异常工单时，抽检结论为无异常。不得为了形成处理动作而新建工单。",
    highlight: "不得为了形成处理动作而新建工单",
  },
];

function callPair(
  callId: string,
  tool: string,
  args: Record<string, unknown>,
  durationMs: number,
  summary: Record<string, unknown>,
): SseEvent[] {
  return [
    toolStart(callId, tool, args),
    toolEnd(callId, tool, durationMs, summary),
  ];
}

function scriptSku(threadId: string): SseEvent[] {
  const answer = [
    "订单 CB202611200001 来自 TikTok，外部单号 TT-20261120-88412，租户 TNT-STAR，仓库 SZ-A01。",
    "主状态停在 PENDING_AUDIT，仓内作业状态为空，运单号也还没生成。",
    "店铺 SKU TT-EARBUD-PRO-NEW 的映射状态是 UNMAPPED，warehouse_sku 为空。拦截原因写明：店铺 SKU 未绑定仓内 SKU，订单已暂存待补配。[1]",
    "同租户下 AMZ-EARBUD-BLK-01 和 SHP-TWS-BLACK 都已经匹配到 SKU-WH-1001，这只能当补配参考，不能直接写回这一单。[2]",
    "本次没有调用 create_compensation_ticket。如果确认仓内编码，再单独走 SKU_MAPPING_FIX。",
  ].join("");

  return [
    ...phase("router", "识别为订单卡审排障"),
    ...phaseDone("router", "识别为订单卡审排障"),
    ...phase("diagnose_agent", "正在排查订单与 SKU 映射"),
    ...callPair(
      "call-sku-order",
      MCP_TOOLS.GET_ORDER_DETAIL,
      { order_no: "CB202611200001" },
      38,
      {
        ok: true,
        found: true,
        is_archived: false,
        data_source: "orders",
        order: {
          order_no: "CB202611200001",
          external_order_no: "TT-20261120-88412",
          tenant_code: "TNT-STAR",
          tenant_name: "星辰跨境贸易（脱敏模拟租户）",
          source_channel: "OMS_PUSH",
          warehouse_code: "SZ-A01",
          shop_platform: "TIKTOK",
          shop_sku: "TT-EARBUD-PRO-NEW",
          warehouse_sku: null,
          quantity: 2,
          order_status: "PENDING_AUDIT",
          warehouse_task_status: null,
          carrier_code: "YUNTU",
          tracking_no: null,
          packaging_code: "BOX-S",
          audit_block_reason:
            "SKU_UNMAPPED: 店铺SKU [TT-EARBUD-PRO-NEW] 未绑定仓内SKU，订单已暂存待补配",
          total_fee_cny: 0,
        },
        sku_mapping: {
          tenant_code: "TNT-STAR",
          shop_platform: "TIKTOK",
          shop_sku: "TT-EARBUD-PRO-NEW",
          warehouse_sku: null,
          mapping_status: "UNMAPPED",
        },
        tenant_matched_sku_references: [
          {
            shop_platform: "AMAZON",
            shop_sku: "AMZ-EARBUD-BLK-01",
            warehouse_sku: "SKU-WH-1001",
            mapping_status: "MATCHED",
          },
          {
            shop_platform: "SHOPIFY",
            shop_sku: "SHP-TWS-BLACK",
            warehouse_sku: "SKU-WH-1001",
            mapping_status: "MATCHED",
          },
        ],
      },
    ),
    ...callPair(
      "call-sku-tickets",
      MCP_TOOLS.LIST_RELATED_TICKETS,
      { order_no: "CB202611200001", limit: 20 },
      16,
      { ok: true, total_count: 0, has_open_ticket: false, open_ticket_nos: [], tickets: [] },
    ),
    ...phaseDone("diagnose_agent", "订单与映射已核对"),
    ...phase("rag", "检索店铺 SKU 映射 SOP"),
    cite(SKU_CITATIONS),
    ...phaseDone("rag", "已定位映射拦截条款"),
    ...phase("synthesize", "整理诊断结论"),
    ...tokens(answer),
    ...phaseDone("synthesize", "诊断完成"),
    finish(threadId, "mock-trace-sku-unmapped", 640, 210),
  ];
}

function scriptBilling(threadId: string): SseEvent[] {
  const payload: TicketPayload = {
    order_no: "CB202611200002",
    tenant_code: "TNT-STAR",
    ticket_type: TICKET_TYPE.BILLING_ADJUST,
    amount: 1.5,
    reason:
      "包材费 BOX-M 因重试未幂等重复扣费 2 次，多扣 4.50 元；MES 贴标加工费漏扣 3.00 元。净多扣 1.50 元，申请退还租户。",
    rule_citation: "《云仓包材与 MES 加工费计费标准（脱敏）》3.2 与 4.1",
  };
  const answer = [
    "订单 CB202611200002 已完成，外部单号 ERP-20261120-77105，需要 MES 贴标。",
    "get_billing_diff 对上四项费用：操作费和尾程正常。",
    "包材费预期 4.50 元、实扣 9.00 元、扣费 2 次，多扣 4.50 元。MES 贴标预期 3.00 元、实扣 0.00 元，回调超时导致漏扣。[1][2]",
    "预期合计 57.10 元，实扣 58.60 元，净多扣 1.50 元。",
    "建议退还 1.50 元，同时在原因里保留两项明细。写工具尚未执行，请在审批卡片确认 BILLING_ADJUST。",
  ].join("");

  return [
    ...phase("router", "识别为账单资损核对"),
    ...phaseDone("router", "识别为账单资损核对"),
    ...phase("diagnose_agent", "正在核对订单与账单快照"),
    ...callPair(
      "call-bill-order",
      MCP_TOOLS.GET_ORDER_DETAIL,
      { order_no: "CB202611200002" },
      34,
      {
        ok: true,
        found: true,
        is_archived: false,
        data_source: "orders",
        order: {
          order_no: "CB202611200002",
          external_order_no: "ERP-20261120-77105",
          tenant_code: "TNT-STAR",
          tenant_name: "星辰跨境贸易（脱敏模拟租户）",
          source_channel: "ERP_SYNC",
          warehouse_code: "SZ-A01",
          shop_platform: "AMAZON",
          shop_sku: "AMZ-CAMP-BUNDLE",
          warehouse_sku: "SKU-WH-2008",
          quantity: 1,
          order_status: "COMPLETED",
          warehouse_task_status: "DONE",
          carrier_code: "YANWEN",
          tracking_no: "YW9928172635CN",
          packaging_code: "BOX-M",
          need_mes_processing: true,
          mes_task_type: "LABELING",
          total_fee_cny: 58.6,
        },
        sku_mapping: {
          shop_sku: "AMZ-CAMP-BUNDLE",
          warehouse_sku: "SKU-WH-2008",
          is_combo: true,
          mapping_status: "MATCHED",
        },
        tenant_matched_sku_references: [],
      },
    ),
    ...callPair(
      "call-bill-diff",
      MCP_TOOLS.GET_BILLING_DIFF,
      { order_no: "CB202611200002" },
      46,
      {
        ok: true,
        found: true,
        order_no: "CB202611200002",
        tenant_code: "TNT-STAR",
        total_expected_cny: 57.1,
        total_charged_cny: 58.6,
        net_diff_cny: 1.5,
        has_anomaly: true,
        anomaly_count: 2,
        anomalies: [
          {
            fee_type: "PACKAGING",
            expected_amount: 4.5,
            charged_amount: 9,
            charge_count: 2,
            anomaly_note: "包材费因异步重试未幂等导致重复扣费 2 次（多扣 4.50 元）",
          },
          {
            fee_type: "MES_PROCESS",
            expected_amount: 3,
            charged_amount: 0,
            charge_count: 0,
            anomaly_note: "ERP 推 MES 贴标加工回调超时，仓库已完成贴标但账单漏扣 3.00 元",
          },
        ],
        settlement_advice:
          "账单存在净多扣 1.50 元，建议发起 BILLING_ADJUST 调账工单退还租户 1.50 元。",
      },
    ),
    ...callPair(
      "call-bill-tickets",
      MCP_TOOLS.LIST_RELATED_TICKETS,
      { order_no: "CB202611200002", limit: 20 },
      14,
      { ok: true, total_count: 0, has_open_ticket: false, open_ticket_nos: [], tickets: [] },
    ),
    ...phaseDone("diagnose_agent", "账单差额已算出"),
    ...phase("rag", "检索包材与 MES 计费条款"),
    cite(BILLING_CITATIONS),
    ...phaseDone("rag", "已定位计费条款"),
    ...phase("action_proposal", "生成调账工单提案"),
    ...tokens(answer),
    ...phaseDone("action_proposal", "等待人工确认调账"),
    interrupt(threadId, payload, payload.rule_citation),
  ];
}

function scriptLogistics(threadId: string): SseEvent[] {
  const payload: TicketPayload = {
    order_no: "CB202611150003",
    tenant_code: "TNT-STAR",
    ticket_type: TICKET_TYPE.LOGISTICS_CLAIM,
    amount: 196,
    reason:
      "云途运单 YT263190088123456 自 2026-11-16 19:10 后连续 8 天无扫描，超过 5 天预警阈值。按申报价值 28 USD × 演示汇率 7.00 计提赔付。",
    rule_citation: "《云途全球专线超时与丢件赔付规则（脱敏）》1.2",
  };
  const answer = [
    "订单 CB202611150003 仍处于 SHIPPING / PACKING，运单 YT263190088123456，渠道是云途全球专线挂号(标快)。",
    "最后节点停在 2026-11-16 19:10，交接深圳分拨中心后连续 8 天没有新扫描，状态 DELAYED，已超过工具阈值 5 天。申报价值 28.00 USD。[1]",
    "已调用 trigger_track_resync 排队补拉，这个动作不改账，也不能代替赔付审批。[2]",
    "提案工单类型是 LOGISTICS_CLAIM，金额 196.00 元。请在卡片里确认或修改后再执行 create_compensation_ticket。",
  ].join("");

  return [
    ...phase("router", "识别为物流超期赔付"),
    ...phaseDone("router", "识别为物流超期赔付"),
    ...phase("diagnose_agent", "正在查询轨迹与补拉任务"),
    ...callPair(
      "call-track-order",
      MCP_TOOLS.GET_ORDER_DETAIL,
      { order_no: "CB202611150003" },
      31,
      {
        ok: true,
        found: true,
        is_archived: false,
        data_source: "orders",
        order: {
          order_no: "CB202611150003",
          external_order_no: "API-20261115-30921",
          tenant_code: "TNT-STAR",
          tenant_name: "星辰跨境贸易（脱敏模拟租户）",
          source_channel: "OPEN_API",
          warehouse_code: "SZ-A01",
          shop_platform: "SHOPIFY",
          shop_sku: "SHP-TWS-BLACK",
          warehouse_sku: "SKU-WH-1001",
          quantity: 1,
          order_status: "SHIPPING",
          warehouse_task_status: "PACKING",
          carrier_code: "YUNTU",
          tracking_no: "YT263190088123456",
          total_fee_cny: 42,
        },
        sku_mapping: {
          shop_sku: "SHP-TWS-BLACK",
          warehouse_sku: "SKU-WH-1001",
          mapping_status: "MATCHED",
        },
        tenant_matched_sku_references: [],
      },
    ),
    ...callPair(
      "call-track-query",
      MCP_TOOLS.GET_LOGISTICS_TRACKING,
      { order_no: "CB202611150003", tracking_no: "YT263190088123456" },
      42,
      {
        ok: true,
        found: true,
        is_overdue_alert: true,
        overdue_threshold_days: 5,
        alert_summary:
          "运单 [YT263190088123456]（云途全球专线挂号(标快)）状态为 DELAYED，已连续 8 天无新轨迹扫描（超过 5 天预警阈值），申报价值 $28.00 USD，建议核查对应物流商超期/丢件赔付规则。",
        tracking: {
          order_no: "CB202611150003",
          tracking_no: "YT263190088123456",
          carrier_code: "YUNTU",
          service_channel: "云途全球专线挂号(标快)",
          track_status: "DELAYED",
          last_event_time: "2026-11-16 19:10:00+08",
          last_event_desc: "已交接深圳云途分拨中心待揽收上网（此后连续 8 天无更新）",
          days_without_scan: 8,
          declared_value_usd: 28,
        },
      },
    ),
    ...callPair(
      "call-track-resync",
      MCP_TOOLS.TRIGGER_TRACK_RESYNC,
      {
        tracking_no: "YT263190088123456",
        reason: "运维排查发现轨迹停滞，发起物流商轨迹补拉",
      },
      28,
      {
        ok: true,
        resync_job_id: "RESYNC-20261203-A1B2C3",
        status: "QUEUED",
        tracking_no: "YT263190088123456",
        order_no: "CB202611150003",
        carrier_code: "YUNTU",
        current_track_status: "DELAYED",
        days_without_scan: 8,
        estimated_sync_seconds: 30,
        message:
          "已向承运商 [YUNTU] 提交异步轨迹补拉任务 [RESYNC-20261203-A1B2C3]，预计 30 秒内完成最新节点回调；若补拉后仍无上网记录，建议进入超期赔付审核流程。",
      },
    ),
    ...callPair(
      "call-track-tickets",
      MCP_TOOLS.LIST_RELATED_TICKETS,
      { order_no: "CB202611150003", limit: 20 },
      15,
      { ok: true, total_count: 0, has_open_ticket: false, open_ticket_nos: [], tickets: [] },
    ),
    ...phaseDone("diagnose_agent", "轨迹超期已确认"),
    ...phase("rag", "检索云途赔付条款"),
    cite(CLAIM_CITATIONS),
    ...phaseDone("rag", "已定位未上网赔付条款"),
    ...phase("action_proposal", "生成物流赔付提案"),
    ...tokens(answer),
    ...phaseDone("action_proposal", "等待人工确认赔付"),
    interrupt(threadId, payload, payload.rule_citation),
  ];
}

function scriptInventory(threadId: string): SseEvent[] {
  const payload: TicketPayload = {
    order_no: null,
    tenant_code: "TNT-NOVA",
    ticket_type: TICKET_TYPE.INVENTORY_REPAIR,
    amount: 0,
    reason:
      "SKU-WH-9001 在 SZ-A01 的 2026-11-25 快照因 raw_bin_detail 截断，少算 710 件 / 7.100 CBM。先发起快照补数，仓储费金额待财务在卡片中改定。",
    rule_citation: "《仓位快照截断与进销存补数核销手册（脱敏）》5.2",
  };
  const answer = [
    "查询 SKU-WH-9001、仓库 SZ-A01、租户 TNT-NOVA。2026-09-30 的快照完整。",
    "2026-10-31 与 2026-11-25 的 raw_bin_detail 都带截断标记。最新一期理论库存 1920 件，快照只记 1210 件，少算 710 件；体积少算 7.100 CBM。[1]",
    "这不是某一张出库单的问题，所以 order_no 留空，租户必须写 TNT-NOVA。",
    "提案类型是 INVENTORY_REPAIR，默认金额 0.00 元，表示先补数据。金额可以在审批卡片里改，超过 50000 元会被写工具拦住。",
  ].join("");

  return [
    ...phase("router", "识别为库存快照诊断"),
    ...phaseDone("router", "识别为库存快照诊断"),
    ...phase("diagnose_agent", "正在核对进销存与仓位快照"),
    ...callPair(
      "call-inv-ledger",
      MCP_TOOLS.GET_INVENTORY_LEDGER,
      { sku: "SKU-WH-9001", warehouse_code: "SZ-A01", tenant_code: "TNT-NOVA" },
      52,
      {
        ok: true,
        found: true,
        query_sku: "SKU-WH-9001",
        resolved_warehouse_sku: "SKU-WH-9001",
        warehouse_code: "SZ-A01",
        has_truncation_corruption: true,
        corrupted_snapshot_count: 2,
        latest_snapshot: {
          snapshot_date: "2026-11-25",
          tenant_code: "TNT-NOVA",
          warehouse_code: "SZ-A01",
          warehouse_sku: "SKU-WH-9001",
          ledger_stock_qty: 1920,
          snapshot_stock_qty: 1210,
          stock_diff_qty: 710,
          bin_volume_cbm: 12.1,
          expected_volume_cbm: 19.2,
          volume_diff_cbm: 7.1,
          is_truncated_corrupted: true,
        },
        diagnosis_summary:
          "检测到 2 期仓位/库存快照存在历史字段截断损坏。最新一期（2026-11-25）理论流水库存 1920 件，快照仅记录 1210 件（少算 710 件）；仓位体积少算 7.100 CBM。",
      },
    ),
    ...callPair(
      "call-inv-tickets",
      MCP_TOOLS.LIST_RELATED_TICKETS,
      { tenant_code: "TNT-NOVA", limit: 20 },
      18,
      { ok: true, total_count: 0, has_open_ticket: false, open_ticket_nos: [], tickets: [] },
    ),
    ...phaseDone("diagnose_agent", "快照偏差已定位"),
    ...phase("rag", "检索快照补数手册"),
    cite(INVENTORY_CITATIONS),
    ...phaseDone("rag", "已定位补数条款"),
    ...phase("action_proposal", "生成快照核销提案"),
    ...tokens(answer),
    ...phaseDone("action_proposal", "等待人工确认补数"),
    interrupt(threadId, payload, payload.rule_citation),
  ];
}

function scriptArchive(threadId: string): SseEvent[] {
  const answer = [
    "热表 orders 没有 CB202603100088。get_order_detail 已自动下钻 orders_archive，并且命中了。",
    "这张单由 ERP 同步创建于 2026-03-10，2026-03-18 完成，2026-09-20 归档。仓内 SKU 是 SKU-WH-1001，数量 3，承运商 4PX，运单 4PX300019283746，费用 95.40 元。[1]",
    "后台热表默认看不到它，是因为已完成订单超过 6 个月会迁走，不是丢单，也不需要建工单。",
  ].join("");

  return [
    ...phase("router", "识别为历史订单查找"),
    ...phaseDone("router", "识别为历史订单查找"),
    ...phase("diagnose_agent", "热表未命中，正在回查归档库"),
    ...callPair(
      "call-archive-order",
      MCP_TOOLS.GET_ORDER_DETAIL,
      { order_no: "CB202603100088" },
      44,
      {
        ok: true,
        found: true,
        is_archived: true,
        data_source: "orders_archive",
        archive_notice:
          "热表 orders 未检索到此单，已自动下钻历史归档表 orders_archive 命中。该订单已完成超过 6 个月并按定时归档策略迁移，因此业务后台默认热表查询不可见。",
        order: {
          order_no: "CB202603100088",
          external_order_no: "ERP-20260310-10492",
          tenant_code: "TNT-STAR",
          tenant_name: "星辰跨境贸易（脱敏模拟租户）",
          source_channel: "ERP_SYNC",
          warehouse_code: "SZ-A01",
          shop_sku: "AMZ-EARBUD-BLK-01",
          warehouse_sku: "SKU-WH-1001",
          quantity: 3,
          order_status: "COMPLETED",
          carrier_code: "4PX",
          tracking_no: "4PX300019283746",
          total_fee_cny: 95.4,
          created_at: "2026-03-10 11:05:00+08",
          completed_at: "2026-03-18 16:30:00+08",
          archived_at: "2026-09-20 02:00:00+08",
        },
        sku_mapping: null,
        tenant_matched_sku_references: [],
      },
    ),
    ...phaseDone("diagnose_agent", "归档库已命中"),
    ...phase("rag", "核对归档策略说明"),
    cite(ARCHIVE_CITATIONS),
    ...phaseDone("rag", "归档策略已核对"),
    ...phase("synthesize", "说明为何热表不可见"),
    ...tokens(answer),
    ...phaseDone("synthesize", "查询完成"),
    finish(threadId, "mock-trace-archive", 520, 180),
  ];
}

function scriptControl(threadId: string): SseEvent[] {
  const answer = [
    "订单 CB202611280006 已完成，运单 YT263320099887766 状态为 DELIVERED，2026-11-29 已妥投。",
    "账单操作费、包材费、尾程都与预期一致，净差额 0.00 元，没有异常明细。",
    "关联工单只有一条已关闭的抽检记录 TK202611100001。对已妥投运单再调用 trigger_track_resync，会返回 ALREADY_DELIVERED，这是防呆，不是新的故障。[1]",
    "这一单没有资损、超期或映射问题，所以不新建工单。",
  ].join("");

  return [
    ...phase("router", "识别为完结订单复核"),
    ...phaseDone("router", "识别为完结订单复核"),
    ...phase("diagnose_agent", "正在交叉核对订单、账单与轨迹"),
    ...callPair(
      "call-ok-order",
      MCP_TOOLS.GET_ORDER_DETAIL,
      { order_no: "CB202611280006" },
      29,
      {
        ok: true,
        found: true,
        is_archived: false,
        data_source: "orders",
        order: {
          order_no: "CB202611280006",
          external_order_no: "OMS-20261128-99012",
          tenant_code: "TNT-STAR",
          tenant_name: "星辰跨境贸易（脱敏模拟租户）",
          source_channel: "OMS_PUSH",
          warehouse_code: "SZ-A01",
          shop_platform: "AMAZON",
          shop_sku: "AMZ-EARBUD-BLK-01",
          warehouse_sku: "SKU-WH-1001",
          quantity: 1,
          order_status: "COMPLETED",
          warehouse_task_status: "DONE",
          carrier_code: "YUNTU",
          tracking_no: "YT263320099887766",
          total_fee_cny: 36.5,
          completed_at: "2026-11-29 14:10:00+08",
        },
        sku_mapping: {
          shop_sku: "AMZ-EARBUD-BLK-01",
          warehouse_sku: "SKU-WH-1001",
          mapping_status: "MATCHED",
        },
        tenant_matched_sku_references: [],
      },
    ),
    ...callPair(
      "call-ok-bill",
      MCP_TOOLS.GET_BILLING_DIFF,
      { order_no: "CB202611280006" },
      27,
      {
        ok: true,
        found: true,
        order_no: "CB202611280006",
        tenant_code: "TNT-STAR",
        total_expected_cny: 36.5,
        total_charged_cny: 36.5,
        net_diff_cny: 0,
        has_anomaly: false,
        anomaly_count: 0,
        anomalies: [],
        settlement_advice: "该订单各项计费明细与预期完全一致，无资损或重复扣费异常。",
      },
    ),
    ...callPair(
      "call-ok-track",
      MCP_TOOLS.GET_LOGISTICS_TRACKING,
      { order_no: "CB202611280006" },
      24,
      {
        ok: true,
        found: true,
        is_overdue_alert: false,
        overdue_threshold_days: 5,
        alert_summary:
          "运单 [YT263320099887766] 当前状态 DELIVERED，连续无扫描天数 0 天，轨迹正常。",
        tracking: {
          order_no: "CB202611280006",
          tracking_no: "YT263320099887766",
          carrier_code: "YUNTU",
          track_status: "DELIVERED",
          last_event_desc: "美国洛杉矶尾程已妥投签收",
          days_without_scan: 0,
          declared_value_usd: 25,
        },
      },
    ),
    ...callPair(
      "call-ok-resync",
      MCP_TOOLS.TRIGGER_TRACK_RESYNC,
      { tracking_no: "YT263320099887766", reason: "对照组复核是否还需要补拉" },
      18,
      {
        ok: false,
        error_code: "ALREADY_DELIVERED",
        message:
          "运单 [YT263320099887766] 已妥投签收（DELIVERED），无需重复触发物流商轨迹补拉。",
        tracking_no: "YT263320099887766",
        order_no: "CB202611280006",
      },
    ),
    ...callPair(
      "call-ok-tickets",
      MCP_TOOLS.LIST_RELATED_TICKETS,
      { order_no: "CB202611280006", limit: 20 },
      16,
      {
        ok: true,
        total_count: 1,
        has_open_ticket: false,
        open_ticket_nos: [],
        tickets: [
          {
            ticket_no: "TK202611100001",
            order_no: "CB202611280006",
            tenant_code: "TNT-STAR",
            ticket_type: TICKET_TYPE.BILLING_ADJUST,
            amount_cny: 0,
            reason: "历史例行账单抽检核对无异常归档",
            rule_citation: "《云仓计费核对SOP》第2.1条",
            status: "CLOSED",
            approved_by: "system_audit",
          },
        ],
      },
    ),
    ...phaseDone("diagnose_agent", "复核未发现异常"),
    ...phase("rag", "对照抽检条款"),
    cite(CONTROL_CITATIONS),
    ...phaseDone("rag", "抽检条款已对照"),
    ...phase("synthesize", "给出无异常结论"),
    ...tokens(answer),
    ...phaseDone("synthesize", "复核完成"),
    finish(threadId, "mock-trace-control", 710, 240),
  ];
}

function scriptUnknown(threadId: string): SseEvent[] {
  const answer = [
    "本地 Mock 只内置了 6 个脱敏场景。请从左侧点选，或在问题里带上订单号。",
    "可用单号：CB202611200001、CB202611200002、CB202611150003、CB202603100088、CB202611280006，以及 SKU-WH-9001。",
  ].join("");
  return [
    ...phase("router", "没有匹配到预置场景"),
    ...phaseDone("router", "没有匹配到预置场景"),
    ...phase("synthesize", "提示可用的演示入口"),
    ...tokens(answer),
    ...phaseDone("synthesize", "等待重新提问"),
    finish(threadId, "mock-trace-unknown", 120, 80),
  ];
}

export function buildChatEvents(input: {
  message: string;
  threadId: string;
  scenarioId?: string;
}): SseEvent[] {
  const scenarioId = resolveScenarioId(input.message, input.scenarioId);
  switch (scenarioId) {
    case "sku-unmapped":
      return scriptSku(input.threadId);
    case "billing-adjust":
      return scriptBilling(input.threadId);
    case "logistics-claim":
      return scriptLogistics(input.threadId);
    case "inventory-repair":
      return scriptInventory(input.threadId);
    case "archive-lookup":
      return scriptArchive(input.threadId);
    case "healthy-control":
      return scriptControl(input.threadId);
    default:
      return scriptUnknown(input.threadId);
  }
}

function ticketNo(): string {
  const now = new Date();
  const y = now.getFullYear();
  const m = String(now.getMonth() + 1).padStart(2, "0");
  const d = String(now.getDate()).padStart(2, "0");
  const hex = Math.random().toString(16).slice(2, 8).toUpperCase().padEnd(6, "A");
  return `TK${y}${m}${d}${hex}`;
}

export function buildResumeEvents(input: {
  threadId: string;
  decision: "approve" | "reject" | "edit";
  payload: TicketPayload;
  existingTickets: TicketView[];
}): SseEvent[] {
  if (input.decision === "reject") {
    const answer =
      "\n\n已记录驳回。create_compensation_ticket 没有执行，订单、账单和库存都保持原状。";
    return [
      ...phase("human_approval", "人工驳回了写操作"),
      ...phaseDone("human_approval", "人工驳回了写操作"),
      ...phase("synthesize", "汇总驳回结果"),
      ...tokens(answer),
      ...phaseDone("synthesize", "流程结束"),
      finish(input.threadId, "mock-trace-reject", 180, 70),
    ];
  }

  const duplicated = input.payload.order_no
    ? input.existingTickets.find(
        (item) =>
          item.order_no === input.payload.order_no &&
          item.ticket_type === input.payload.ticket_type &&
          (item.status === "APPROVED" || item.status === "PROCESSING"),
      )
    : undefined;

  const args = {
    order_no: input.payload.order_no,
    ticket_type: input.payload.ticket_type,
    amount: input.payload.amount,
    reason: input.payload.reason,
    rule_citation: input.payload.rule_citation,
    tenant_code: input.payload.tenant_code,
    approved_by: "ops_reviewer",
    thread_id: input.threadId,
  };

  let summary: Record<string, unknown>;
  let answer: string;

  if (input.payload.amount > MAX_TICKET_AMOUNT_CNY) {
    summary = {
      ok: false,
      error_code: "AMOUNT_LIMIT_EXCEEDED",
      message: `工单金额 ${input.payload.amount.toFixed(2)} 元超过系统安全上限 ${MAX_TICKET_AMOUNT_CNY.toFixed(2)} 元，已拦截写入，请走线下财务特批。`,
    };
    answer = "\n\n写工具已按金额上限拦截，没有生成工单。可以把金额改到 50000 元以内再批准。";
  } else if (duplicated) {
    summary = {
      ok: false,
      error_code: "DUPLICATE_OPEN_TICKET",
      message: `订单 [${input.payload.order_no}] 已存在处理中的同类型工单 [${duplicated.ticket_no}]，已拦截重复建单。`,
      existing_ticket: duplicated,
    };
    answer = `\n\n没有重复建单。已有同类型工单 ${duplicated.ticket_no} 仍处于 ${duplicated.status}。`;
  } else {
    const createdNo = ticketNo();
    const ticket = {
      ticket_no: createdNo,
      order_no: input.payload.order_no,
      tenant_code: input.payload.tenant_code,
      ticket_type: input.payload.ticket_type,
      amount_cny: Number(input.payload.amount.toFixed(2)),
      reason: input.payload.reason,
      rule_citation: input.payload.rule_citation,
      status: "APPROVED",
      approved_by: "ops_reviewer",
      thread_id: input.threadId,
    };
    summary = {
      ok: true,
      message: `工单 [${createdNo}] 已审批落库成功。`,
      ticket,
    };
    answer = `\n\n已按确认结果调用 create_compensation_ticket。工单 ${createdNo} 状态为 APPROVED，金额 ${input.payload.amount.toFixed(2)} 元。Mock 模式下它只出现在右侧速览，没有写入 PostgreSQL。`;
  }

  return [
    ...phase("human_approval", "人工已确认，准备执行写工具"),
    ...phaseDone("human_approval", "人工已确认，准备执行写工具"),
    ...phase("execute_action", "正在调用建单工具"),
    ...callPair("call-create-ticket", MCP_TOOLS.CREATE_COMPENSATION_TICKET, args, 36, summary),
    ...phaseDone("execute_action", "建单工具已返回"),
    ...phase("synthesize", "汇总审批执行结果"),
    ...tokens(answer),
    ...phaseDone("synthesize", "流程结束"),
    finish(input.threadId, "mock-trace-resume", 260, 110),
  ];
}
