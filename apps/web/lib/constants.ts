/** 与 apps/mcp-server/src/wms_mcp/server.py 中 @mcp.tool(name=...) 保持一致。 */
export const MCP_TOOLS = {
  GET_ORDER_DETAIL: "get_order_detail",
  GET_INVENTORY_LEDGER: "get_inventory_ledger",
  GET_BILLING_DIFF: "get_billing_diff",
  GET_LOGISTICS_TRACKING: "get_logistics_tracking",
  LIST_RELATED_TICKETS: "list_related_tickets",
  CREATE_COMPENSATION_TICKET: "create_compensation_ticket",
  TRIGGER_TRACK_RESYNC: "trigger_track_resync",
} as const;

export type McpToolName = (typeof MCP_TOOLS)[keyof typeof MCP_TOOLS];

/** 与 infra/init_sql/01_schema.sql compensation_tickets.ticket_type 注释一致。 */
export const TICKET_TYPE = {
  BILLING_ADJUST: "BILLING_ADJUST",
  LOGISTICS_CLAIM: "LOGISTICS_CLAIM",
  INVENTORY_REPAIR: "INVENTORY_REPAIR",
  SKU_MAPPING_FIX: "SKU_MAPPING_FIX",
} as const;

export type TicketType = (typeof TICKET_TYPE)[keyof typeof TICKET_TYPE];

export const TICKET_TYPE_LABEL: Record<TicketType, string> = {
  BILLING_ADJUST: "账单调账",
  LOGISTICS_CLAIM: "物流赔付",
  INVENTORY_REPAIR: "快照补数核销",
  SKU_MAPPING_FIX: "SKU 映射补配",
};

/** 与 MCP 写工具 config.max_ticket_amount_cny 默认值一致。 */
export const MAX_TICKET_AMOUNT_CNY = 50000;

/**
 * 网关基址：仅当环境变量为 undefined 时回退本地 8100。
 * 空字符串或 "/" 归一为 ""，供 Nginx 80 同源反代走相对路径 /api/...。
 * 禁止用 || 回退，否则 "" 会被误判为假值。
 */
function resolveAgentApiUrl(): string {
  const raw = process.env.NEXT_PUBLIC_AGENT_API_URL;
  if (raw === undefined) return "http://127.0.0.1:8100";
  const normalized = raw.trim().replace(/\/+$/, "");
  return normalized;
}

export const AGENT_API_URL = resolveAgentApiUrl();

export const DATA_MODE_STORAGE_KEY = "wms-copilot-data-mode";
export const SESSION_STORAGE_KEY = "wms-copilot-sessions-v1";
export const SESSION_GROUPS_STORAGE_KEY = "wms-copilot-session-groups-v1";
export const INSPECTOR_WIDTH_STORAGE_KEY = "wms-copilot-inspector-width";
export const SIDEBAR_WIDTH_STORAGE_KEY = "wms-copilot-sidebar-width";

/** 每人每工作区会话分组上限 */
export const MAX_SESSION_GROUPS_PER_WORKSPACE = 10;

/** 溯源抽屉桌面端默认 / 最小宽度（px）。 */
export const INSPECTOR_WIDTH_DEFAULT = 380;
export const INSPECTOR_WIDTH_MIN = 300;

/** 左侧栏默认 / 可调范围 / 折叠宽度（px）。 */
export const SIDEBAR_WIDTH_DEFAULT = 288;
export const SIDEBAR_WIDTH_MIN = 240;
export const SIDEBAR_WIDTH_MAX = 380;
export const SIDEBAR_WIDTH_COLLAPSED = 52;

/** 对话内容区与输入框最大宽度（px）。 */
export const CONTENT_MAX_WIDTH = 960;

export type DataMode = "mock" | "real";

export function defaultDataMode(): DataMode {
  return process.env.NEXT_PUBLIC_MOCK_MODE === "false" ? "real" : "mock";
}

export function isTicketType(value: unknown): value is TicketType {
  return (
    value === TICKET_TYPE.BILLING_ADJUST ||
    value === TICKET_TYPE.LOGISTICS_CLAIM ||
    value === TICKET_TYPE.INVENTORY_REPAIR ||
    value === TICKET_TYPE.SKU_MAPPING_FIX
  );
}
