import type { TicketType } from "@/lib/constants";

export interface TicketPayload {
  order_no: string | null;
  tenant_code: string;
  ticket_type: TicketType;
  amount: number;
  reason: string;
  rule_citation: string;
}

export type TicketStatus = "APPROVED" | "REJECTED" | "PROCESSING" | "CLOSED";

export interface TicketView {
  ticket_no: string;
  order_no: string | null;
  tenant_code: string;
  ticket_type: TicketType;
  amount_cny: number;
  reason: string;
  rule_citation: string;
  status: TicketStatus;
  approved_by: string;
  source: "seed" | "mock";
}

export interface CitationItem {
  index: number;
  chunk_id: string;
  doc_title: string;
  section: string;
  snippet: string;
  highlight?: string;
}

export interface NodeStatusData {
  node: string;
  status: "running" | "done" | "skipped";
  label: string;
}

export interface ToolStartData {
  call_id: string;
  tool: string;
  args: Record<string, unknown>;
}

export interface ToolEndData {
  call_id: string;
  tool: string;
  duration_ms: number;
  summary: Record<string, unknown>;
}

export interface CitationsData {
  items: CitationItem[];
}

export interface TokenData {
  content: string;
}

export interface InterruptApprovalData {
  thread_id: string;
  action_type: "create_compensation_ticket";
  payload: TicketPayload;
  rule_basis: string;
}

export interface DoneData {
  thread_id: string;
  trace_id: string;
  usage: {
    prompt_tokens: number;
    completion_tokens: number;
  };
}

export interface ErrorData {
  code: string;
  message: string;
}

export type SseEvent =
  | { event: "node_status"; data: NodeStatusData }
  | { event: "tool_start"; data: ToolStartData }
  | { event: "tool_end"; data: ToolEndData }
  | { event: "citations"; data: CitationsData }
  | { event: "token"; data: TokenData }
  | { event: "interrupt_approval"; data: InterruptApprovalData }
  | { event: "done"; data: DoneData }
  | { event: "error"; data: ErrorData };

export type SseEventName = SseEvent["event"];

export interface TimelineStep {
  node: string;
  status: "running" | "done" | "skipped";
  label: string;
}

export interface ToolCallView {
  callId: string;
  tool: string;
  args: Record<string, unknown>;
  status: "running" | "done";
  durationMs?: number;
  summary?: Record<string, unknown>;
}

export type ApprovalDecision = "approve" | "reject" | "edit";

export interface ApprovalState {
  threadId: string;
  actionType: "create_compensation_ticket";
  payload: TicketPayload;
  ruleBasis: string;
  submitting: boolean;
  pendingDecision?: ApprovalDecision;
  decision?: ApprovalDecision;
  error?: string;
}

export interface OrderMeta {
  found: boolean;
  isArchived: boolean;
  dataSource: string;
  archiveNotice?: string;
  skuMapping: Record<string, unknown> | null;
  references: Record<string, unknown>[];
}

export interface OpsSnapshot {
  order: Record<string, unknown> | null;
  orderMeta: OrderMeta | null;
  billing: Record<string, unknown> | null;
  tracking: Record<string, unknown> | null;
  resync: Record<string, unknown> | null;
  inventory: Record<string, unknown> | null;
  tickets: TicketView[];
}

export interface UserMessage {
  id: string;
  role: "user";
  content: string;
  createdAt: number;
}

export interface AssistantMessage {
  id: string;
  role: "assistant";
  content: string;
  createdAt: number;
  timeline: TimelineStep[];
  tools: ToolCallView[];
  citations: CitationItem[];
  approval?: ApprovalState;
  done?: DoneData;
  error?: ErrorData;
  streaming: boolean;
}

export type ChatMessage = UserMessage | AssistantMessage;

export interface Session {
  id: string;
  title: string;
  scenarioId?: string;
  messages: ChatMessage[];
  snapshot: OpsSnapshot;
  updatedAt: number;
}

export interface Scenario {
  id: string;
  orderLabel: string;
  title: string;
  summary: string;
  prompt: string;
}

export interface ChatStreamRequest {
  kind: "chat";
  message: string;
  threadId: string;
  scenarioId?: string;
}

export interface ResumeStreamRequest {
  kind: "resume";
  threadId: string;
  decision: ApprovalDecision;
  payload: TicketPayload;
  existingTickets: TicketView[];
}

export type StreamRequest = ChatStreamRequest | ResumeStreamRequest;

export function emptySnapshot(): OpsSnapshot {
  return {
    order: null,
    orderMeta: null,
    billing: null,
    tracking: null,
    resync: null,
    inventory: null,
    tickets: [],
  };
}
