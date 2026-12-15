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
  display_label?: string;
  hidden_details?: boolean;
}

export interface ToolEndData {
  call_id: string;
  tool: string;
  duration_ms: number;
  summary: Record<string, unknown>;
  display_label?: string;
  hidden_details?: boolean;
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
  action_id?: string;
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

/** 研发交接：SQL 证据条目（与后端 build_dev_handoff 对齐） */
export interface DevHandoffSqlEvidence {
  datasource?: string;
  sql: string;
  row_count?: number;
  note?: string;
}

/** 研发交接：代码定位条目 */
export interface DevHandoffCodeLocation {
  repo?: string;
  path: string;
  symbol?: string;
  line?: number;
  snippet?: string;
}

/** 研发交接卡片完整载荷（SSE / 历史消息共用） */
export interface DevHandoffData {
  handoff_mode: "root_cause_confirmed" | "call_chain_guide";
  summary: string;
  sql_evidences: DevHandoffSqlEvidence[];
  code_locations: DevHandoffCodeLocation[];
  call_chain: string[];
  next_checks: string[];
  markdown: string;
}

export type CaseNoteType = "operator_tip" | "dev_fix" | "root_cause";

export type CaseStatus = "draft" | "pending_review" | "published" | "rejected" | "archived";

export interface CaseNoteOut {
  id: number;
  case_id: number;
  author_id: number | null;
  author_name: string;
  author_role: UserRole | string;
  note_type: CaseNoteType;
  content: string;
  created_at: string;
  updated_at?: string;
}

export interface CaseOut {
  id: number;
  workspace_id: number;
  source_thread_id: string | null;
  title: string;
  category: string;
  pattern_key: string | null;
  symptom: string;
  resolution: string;
  tags: string[];
  status: CaseStatus | string;
  hit_count: number;
  confirmed_hit_count: number;
  created_by: number | null;
  reviewed_by: number | null;
  created_at: string;
  updated_at: string;
  notes_count?: number;
  notes?: CaseNoteOut[];
}

export interface CaseDraftOut {
  title: string;
  category: string;
  pattern_key: string;
  symptom: string;
  resolution: string;
  tags: string[];
}

export interface CaseNotePreview {
  id?: number;
  note_type: CaseNoteType | string;
  content: string;
  author_name?: string;
  author_role?: string;
  created_at?: string;
}

export interface CaseHitData {
  case_id: number;
  title: string;
  category: string;
  similarity: number;
  hit_count: number;
  query_log_id: number | null;
  notes_preview: CaseNotePreview[];
}

export interface CaseSuggestionData {
  pattern_key: string;
  category: string;
  repeat_count: number;
  threshold: number;
  suggested_title: string;
  suggested_symptom: string;
  suggested_resolution: string;
}

export interface AnalyticsTopPattern {
  pattern_key: string;
  category: string;
  count: number;
  has_case: boolean;
  case_id: number | null;
}

export interface AnalyticsCategoryBreakdown {
  category: string;
  count: number;
}

export interface AnalyticsDailyTrend {
  date: string;
  total_queries: number;
  l1_hit_count: number;
}

export interface AnalyticsOverviewOut {
  total_queries: number;
  l1_hit_count: number;
  l1_confirmed_count: number;
  l1_bypass_count: number;
  l1_interception_rate: number;
  published_case_count: number;
  pending_case_count: number;
  top_patterns: AnalyticsTopPattern[];
  category_breakdown: AnalyticsCategoryBreakdown[];
  daily_trend: AnalyticsDailyTrend[];
}

export type SseEvent =
  | { event: "node_status"; data: NodeStatusData }
  | { event: "tool_start"; data: ToolStartData }
  | { event: "tool_end"; data: ToolEndData }
  | { event: "citations"; data: CitationsData }
  | { event: "token"; data: TokenData }
  | { event: "interrupt_approval"; data: InterruptApprovalData }
  | { event: "case_hit"; data: CaseHitData }
  | { event: "case_suggestion"; data: CaseSuggestionData }
  | { event: "dev_handoff"; data: DevHandoffData }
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
  display_label?: string;
  hidden_details?: boolean;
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
  actionId?: string;
}

export interface OrderMeta {
  found: boolean;
  isArchived: boolean;
  dataSource: string;
  archiveNotice?: string;
  skuMapping: Record<string, unknown> | null;
  references: Record<string, unknown>[];
}

export interface DatasourceQueryRecord {
  datasource_name?: string;
  row_count: number;
  columns: string[];
  rows: Record<string, unknown>[];
  ok?: boolean;
}

export interface OpsSnapshot {
  order: Record<string, unknown> | null;
  orderMeta: OrderMeta | null;
  billing: Record<string, unknown> | null;
  tracking: Record<string, unknown> | null;
  resync: Record<string, unknown> | null;
  inventory: Record<string, unknown> | null;
  tickets: TicketView[];
  datasourceQueries?: DatasourceQueryRecord[];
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
  caseHit?: CaseHitData;
  caseSuggestion?: CaseSuggestionData;
  caseConfirmed?: boolean;
  /** 研发交接卡片（前端驼峰） */
  devHandoff?: DevHandoffData | null;
  /** 研发交接卡片（后端蛇形字段兼容） */
  dev_handoff?: DevHandoffData | null;
  /** 本轮对话对应的运维快照（按助手消息维度缓存） */
  snapshot?: OpsSnapshot;
}

export type ChatMessage = UserMessage | AssistantMessage;

export type UserRole = "operator" | "support" | "developer" | "admin";

export interface UserDataScope {
  scope_type: "all" | "warehouse" | "seller";
  tenant_ids: string[];
  warehouse_ids: string[];
  seller_ids: string[];
}

export interface UserOut {
  id: number;
  username: string;
  display_name: string;
  role: UserRole;
  is_active: boolean;
  allowed_tenants: string[];
  data_scope?: UserDataScope;
  created_at: string;
}

export interface WorkspaceOut {
  id: number;
  slug: string;
  name: string;
  description: string;
  is_default: boolean;
  repo_count: number;
  datasource_count: number;
  /** 启用中的代码仓或数据源数量 > 0；旧后端可能不返回 */
  has_real_sources?: boolean;
  created_at: string;
}

export interface ThreadMetaOut {
  thread_id: string;
  workspace_id: number;
  title: string;
  is_pinned: boolean;
  is_archived: boolean;
  group_id?: number | null;
  last_message_preview: string;
  created_at: string;
  updated_at: string;
}

export interface SessionGroupOut {
  id: number;
  workspace_id: number;
  name: string;
  created_at: string;
  updated_at?: string;
}

export interface ThreadStateMessage {
  role: "user" | "assistant";
  content: string;
  /** 历史消息中的研发交接（前端驼峰） */
  devHandoff?: DevHandoffData | null;
  /** 历史消息中的研发交接（后端蛇形字段兼容） */
  dev_handoff?: DevHandoffData | null;
}

/** 历史会话还原：最后一轮工具轨迹（可选，兼容旧后端） */
export interface ThreadToolTrace {
  call_id: string;
  tool: string;
  args?: Record<string, unknown>;
  duration_ms?: number;
  summary?: Record<string, unknown>;
  display_label?: string;
  hidden_details?: boolean;
}

export interface AdminSettings {
  llm_model: string;
  llm_temperature: number;
  llm_enable_thinking: boolean;
  default_retrieval_mode: "vector_only" | "hybrid" | "hybrid_rerank";
  llm_timeout_seconds: number;
  request_timeout_seconds: number;
  llm_base_url: string;
  embedding_model: string;
  rerank_model: string;
  api_key_configured: boolean;
  case_publish_mode: "direct" | "review";
  case_suggest_threshold: number;
  l1_short_circuit_threshold: number;
}

export interface KbDocMeta {
  filename: string;
  title: string;
  size_bytes: number;
  updated_at: string;
  chunk_count: number;
}

export interface Session {
  id: string;
  title: string;
  scenarioId?: string;
  messages: ChatMessage[];
  snapshot: OpsSnapshot;
  updatedAt: number;
  workspaceId?: number;
  groupId?: number | null;
  isPinned?: boolean;
  isArchived?: boolean;
  lastMessagePreview?: string;
  createdAt?: number;
  /** 是否已从网关拉取过完整历史消息 */
  historyLoaded?: boolean;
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
  workspaceId?: number;
  bypassL1?: boolean;
}

export interface ResumeStreamRequest {
  kind: "resume";
  threadId: string;
  decision: ApprovalDecision;
  payload: TicketPayload;
  existingTickets: TicketView[];
  actionId?: string;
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
    datasourceQueries: [],
  };
}

/* ---------- Phase 2.3：数据源与 SQL 护栏 ---------- */

export type DatasourceEngine = "postgresql" | "mysql";

export type DatasourceHealthStatus = "unknown" | "ok" | "failed";

export interface WorkspaceDatasourceOut {
  id: number;
  workspace_id: number;
  name: string;
  engine: DatasourceEngine;
  /** 已脱敏连接串，或形如 env:DATABASE_URL 的环境变量引用 */
  dsn_masked: string;
  /** 是否使用环境变量引用而非明文连接串 */
  uses_env?: boolean;
  is_enabled: boolean;
  pool_max: number;
  timeout_ms: number;
  max_rows: number;
  shard_rule?: Record<string, unknown> | null;
  sensitive_columns?: string[] | null;
  health_status?: DatasourceHealthStatus | string | null;
  health_message?: string | null;
  last_checked_at?: string | null;
  created_at?: string;
  updated_at?: string;
}

export interface WorkspaceDatasourceCreateIn {
  name: string;
  engine: DatasourceEngine;
  /** 推荐传 env:DATABASE_URL 这类环境变量引用 */
  dsn: string;
  is_enabled?: boolean;
  pool_max?: number;
  timeout_ms?: number;
  max_rows?: number;
  shard_rule?: Record<string, unknown> | null;
  sensitive_columns?: string[];
}

export interface WorkspaceDatasourceUpdateIn {
  name?: string;
  engine?: DatasourceEngine;
  /** 留空表示不修改连接串 */
  dsn?: string;
  is_enabled?: boolean;
  pool_max?: number;
  timeout_ms?: number;
  max_rows?: number;
  shard_rule?: Record<string, unknown> | null;
  sensitive_columns?: string[];
}

export interface DatasourceHealthCheckOut {
  ok: boolean;
  datasource_id?: number;
  /** 只读体检：是否确认连接账号无写权限 */
  read_only?: boolean | null;
  latency_ms?: number | null;
  server_version?: string | null;
  message?: string | null;
  checked_at?: string | null;
}

/** SQL 试跑数据范围上下文：兼容旧 tenant_id 与新 tenant_ids */
export interface SqlDryRunScopeContext {
  scope_type: "all" | "warehouse" | "seller";
  /** @deprecated 请优先使用 tenant_ids */
  tenant_id?: string;
  tenant_ids?: string[];
  warehouse_ids?: string[];
  seller_ids?: string[];
}

export interface SqlDryRunOut {
  /** 是否放行 */
  allowed: boolean;
  /** 触发的护栏编号，G1~G8 */
  guard_codes?: string[];
  /** 拦截或放行原因（中文） */
  reason?: string | null;
  explain_rows?: number | null;
  elapsed_ms?: number | null;
  cache_hit?: boolean;
  masked_columns?: string[];
  columns?: string[];
  rows?: Array<Record<string, unknown> | unknown[]>;
  row_count?: number | null;
  truncated?: boolean;
}

export interface DbQueryAuditLogOut {
  id: number;
  created_at: string;
  workspace_id?: number | null;
  workspace_name?: string | null;
  datasource_id?: number | null;
  datasource_name?: string | null;
  /** 执行者，如用户名或 agent */
  actor?: string | null;
  /** 来源，如 agent / dry_run / mcp */
  source?: string | null;
  decision: "allowed" | "blocked" | string;
  guard_codes?: string[];
  block_reason?: string | null;
  sql_text: string;
  explain_rows?: number | null;
  row_count?: number | null;
  elapsed_ms?: number | null;
  cache_hit?: boolean;
}

export interface DbQueryAuditListOut {
  items: DbQueryAuditLogOut[];
  total: number;
  summary?: {
    total?: number;
    allowed?: number;
    blocked?: number;
    top_guard?: string | null;
    top_guard_count?: number | null;
  } | null;
}

/* ---------- Wave 2.3-B：工作区代码仓库 ---------- */

export interface WorkspaceRepoEntryPoint {
  rel_path: string;
  line_no: number;
  signature: string;
}

export interface WorkspaceRepoIndexMeta {
  total_files?: number;
  language_distribution?: Record<string, number>;
  entry_points?: WorkspaceRepoEntryPoint[];
  table_references?: string[];
  description?: string;
  [key: string]: unknown;
}

export interface WorkspaceRepo {
  id: number;
  workspace_id: number;
  name: string;
  root_path: string;
  language_stack: string;
  ignore_patterns: string[];
  is_active: boolean;
  description: string;
  last_indexed_at: string | null;
  index_meta: WorkspaceRepoIndexMeta;
  created_at: string;
  updated_at: string;
}

export interface WorkspaceRepoInput {
  name: string;
  root_path: string;
  language_stack?: string;
  ignore_patterns?: string[];
  is_active?: boolean;
  description?: string;
}

export type WorkspaceRepoUpdateInput = Partial<WorkspaceRepoInput>;

export interface WorkspaceRepoReindexOut {
  ok: boolean;
  repo: WorkspaceRepo;
  message: string;
}
