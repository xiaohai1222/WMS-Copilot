import { MCP_TOOLS, isTicketType, type TicketType } from "@/lib/constants";
import type { DatasourceQueryRecord, OpsSnapshot, TicketStatus, TicketView } from "@/lib/types";

const TICKET_STATUS = new Set<TicketStatus>([
  "APPROVED",
  "REJECTED",
  "PROCESSING",
  "CLOSED",
]);

function asRecord(value: unknown): Record<string, unknown> | null {
  if (value && typeof value === "object" && !Array.isArray(value)) {
    return value as Record<string, unknown>;
  }
  return null;
}

function asRecordList(value: unknown): Record<string, unknown>[] {
  if (!Array.isArray(value)) return [];
  return value.filter(
    (item): item is Record<string, unknown> =>
      Boolean(item) && typeof item === "object" && !Array.isArray(item),
  );
}

function readStatus(value: unknown): TicketStatus {
  return typeof value === "string" && TICKET_STATUS.has(value as TicketStatus)
    ? (value as TicketStatus)
    : "APPROVED";
}

function readAmount(value: unknown): number {
  const amount = typeof value === "number" ? value : Number(value);
  return Number.isFinite(amount) ? amount : 0;
}

function toTicket(
  raw: Record<string, unknown>,
  source: TicketView["source"],
): TicketView | null {
  if (!isTicketType(raw.ticket_type) || typeof raw.ticket_no !== "string") {
    return null;
  }
  const orderNo = raw.order_no;
  return {
    ticket_no: raw.ticket_no,
    order_no: typeof orderNo === "string" ? orderNo : null,
    tenant_code: typeof raw.tenant_code === "string" ? raw.tenant_code : "",
    ticket_type: raw.ticket_type as TicketType,
    amount_cny: readAmount(raw.amount_cny ?? raw.amount),
    reason: typeof raw.reason === "string" ? raw.reason : "",
    rule_citation: typeof raw.rule_citation === "string" ? raw.rule_citation : "",
    status: readStatus(raw.status),
    approved_by: typeof raw.approved_by === "string" ? raw.approved_by : "ops_reviewer",
    source,
  };
}

function upsertTickets(current: TicketView[], incoming: TicketView[]): TicketView[] {
  const map = new Map(current.map((item) => [item.ticket_no, item]));
  for (const item of incoming) {
    map.set(item.ticket_no, item);
  }
  return [...map.values()].sort((left, right) =>
    left.ticket_no < right.ticket_no ? 1 : -1,
  );
}

export function mergeToolSummary(
  snapshot: OpsSnapshot,
  tool: string,
  summary: Record<string, unknown>,
): OpsSnapshot {
  const next: OpsSnapshot = {
    ...snapshot,
    tickets: snapshot.tickets,
    datasourceQueries: snapshot.datasourceQueries ?? [],
  };

  if (tool === MCP_TOOLS.GET_ORDER_DETAIL) {
    next.order = asRecord(summary.order);
    next.orderMeta = {
      found: summary.found === true,
      isArchived: summary.is_archived === true,
      dataSource: typeof summary.data_source === "string" ? summary.data_source : "",
      archiveNotice:
        typeof summary.archive_notice === "string" ? summary.archive_notice : undefined,
      skuMapping: asRecord(summary.sku_mapping),
      references: asRecordList(summary.tenant_matched_sku_references),
    };
    return next;
  }

  if (tool === MCP_TOOLS.GET_BILLING_DIFF) {
    next.billing = summary;
    return next;
  }

  if (tool === MCP_TOOLS.GET_LOGISTICS_TRACKING) {
    next.tracking = summary;
    return next;
  }

  if (tool === MCP_TOOLS.TRIGGER_TRACK_RESYNC) {
    next.resync = summary;
    return next;
  }

  if (tool === MCP_TOOLS.GET_INVENTORY_LEDGER) {
    next.inventory = summary;
    return next;
  }

  if (tool === MCP_TOOLS.LIST_RELATED_TICKETS) {
    const incoming = asRecordList(summary.tickets)
      .map((item) => toTicket(item, "seed"))
      .filter((item): item is TicketView => item !== null);
    next.tickets = upsertTickets(snapshot.tickets, incoming);
    return next;
  }

  if (tool === MCP_TOOLS.CREATE_COMPENSATION_TICKET && summary.ok === true) {
    const created = toTicket(asRecord(summary.ticket) ?? {}, "mock");
    if (created) {
      next.tickets = upsertTickets(snapshot.tickets, [created]);
    }
    return next;
  }

  if (tool === "safe_readonly_query") {
    if (summary.ok === true && Array.isArray(summary.rows) && summary.rows.length > 0) {
      const rows = asRecordList(summary.rows).slice(0, 20);
      if (rows.length > 0) {
        const columns = Array.isArray(summary.columns)
          ? summary.columns.filter((col): col is string => typeof col === "string" && col.length > 0)
          : Object.keys(rows[0] ?? {});
        const rowCount =
          typeof summary.row_count === "number" && Number.isFinite(summary.row_count)
            ? summary.row_count
            : rows.length;
        const record: DatasourceQueryRecord = {
          datasource_name:
            typeof summary.datasource_name === "string" && summary.datasource_name.trim()
              ? summary.datasource_name
              : undefined,
          row_count: rowCount,
          columns,
          rows,
          ok: true,
        };
        next.datasourceQueries = [...(snapshot.datasourceQueries ?? []), record].slice(-8);
      }
    }
    return next;
  }

  return next;
}
