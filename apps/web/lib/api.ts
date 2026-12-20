import { AGENT_API_URL } from "@/lib/constants";
import { authFetch } from "@/lib/auth";
import type {
  AdminSettings,
  AnalyticsOverviewOut,
  CaseDraftOut,
  CaseNoteOut,
  CaseNoteType,
  CaseOut,
  DatasourceHealthCheckOut,
  DbQueryAuditListOut,
  KbDocMeta,
  SessionGroupOut,
  SqlDryRunOut,
  SqlDryRunScopeContext,
  ThreadMetaOut,
  ThreadStateMessage,
  UserDataScope,
  UserOut,
  UserRole,
  WorkspaceDatasourceCreateIn,
  WorkspaceDatasourceOut,
  WorkspaceDatasourceUpdateIn,
  WorkspaceOut,
  WorkspaceRepo,
  WorkspaceRepoInput,
  WorkspaceRepoReindexOut,
  WorkspaceRepoUpdateInput,
} from "@/lib/types";

export interface ChunkDetail {
  chunk_uid: string;
  doc_title: string;
  section_title: string | null;
  parent_content: string | null;
  child_content: string;
  char_start: number;
  char_end: number;
  raw_content: string;
  highlight_verified: boolean;
}

async function readErrorMessage(response: Response, fallback: string): Promise<string> {
  try {
    const body = (await response.json()) as { message?: unknown; detail?: unknown; code?: unknown };
    if (typeof body.message === "string" && body.message) return body.message;
    if (typeof body.detail === "string" && body.detail) return body.detail;
    if (Array.isArray(body.detail)) {
      const parts = body.detail.map((item) => {
        if (typeof item === "string") return item;
        if (!item || typeof item !== "object") return String(item);
        const row = item as { loc?: unknown; msg?: unknown };
        const loc = Array.isArray(row.loc)
          ? row.loc.filter((part) => part !== "body").join(".")
          : "";
        const msg = typeof row.msg === "string" ? row.msg : JSON.stringify(item);
        return loc ? `${loc}: ${msg}` : msg;
      });
      if (parts.length > 0) return parts.join("；");
    }
  } catch {
    /* ignore */
  }
  return `${fallback} HTTP ${response.status}`;
}

export async function fetchChunkDetail(chunkId: string, signal?: AbortSignal): Promise<ChunkDetail | null> {
  const response = await authFetch(`${AGENT_API_URL}/api/kb/chunks/${encodeURIComponent(chunkId)}`, {
    method: "GET",
    signal,
  });
  if (response.status === 404) return null;
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, "原文拉取失败"));
  }
  return (await response.json()) as ChunkDetail;
}

export async function fetchThreads(options: {
  workspaceId: number;
  includeArchived?: boolean;
  limit?: number;
  signal?: AbortSignal;
}): Promise<ThreadMetaOut[]> {
  const params = new URLSearchParams({
    workspace_id: String(options.workspaceId),
    include_archived: String(options.includeArchived ?? true),
    limit: String(options.limit ?? 50),
  });
  const response = await authFetch(`${AGENT_API_URL}/api/threads?${params}`, {
    method: "GET",
    signal: options.signal,
  });
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, "会话列表拉取失败"));
  }
  const body = (await response.json()) as { threads?: ThreadMetaOut[] };
  return body.threads ?? [];
}

/** @deprecated 使用 fetchThreads；保留兼容旧调用 */
export async function fetchRecentThreads(limit = 30, signal?: AbortSignal): Promise<unknown[]> {
  const response = await authFetch(`${AGENT_API_URL}/api/threads?limit=${limit}`, {
    method: "GET",
    signal,
  });
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, "会话列表拉取失败"));
  }
  const body = (await response.json()) as { threads?: unknown[] };
  return body.threads ?? [];
}

export interface ThreadPendingAction {
  action_type?: string;
  payload?: Record<string, unknown>;
  rule_basis?: string;
  thread_id?: string;
  [key: string]: unknown;
}

export interface ThreadStatePayload {
  thread_id: string;
  title?: string | null;
  workspace_id?: number | null;
  messages?: ThreadStateMessage[];
  awaiting_approval?: boolean;
  pending_action?: ThreadPendingAction | null;
  interrupts?: ThreadPendingAction[] | null;
  [key: string]: unknown;
}

export async function fetchThreadState(
  threadId: string,
  signal?: AbortSignal,
): Promise<ThreadStatePayload> {
  const response = await authFetch(`${AGENT_API_URL}/api/threads/${encodeURIComponent(threadId)}/state`, {
    method: "GET",
    signal,
  });
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, "会话状态拉取失败"));
  }
  return (await response.json()) as ThreadStatePayload;
}

export async function patchThread(
  threadId: string,
  patch: {
    title?: string;
    is_pinned?: boolean;
    is_archived?: boolean;
    group_id?: number | null;
  },
): Promise<ThreadMetaOut> {
  const response = await authFetch(`${AGENT_API_URL}/api/threads/${encodeURIComponent(threadId)}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(patch),
  });
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, "会话更新失败"));
  }
  return (await response.json()) as ThreadMetaOut;
}

export async function fetchGroups(options: {
  workspaceId: number;
  signal?: AbortSignal;
}): Promise<SessionGroupOut[]> {
  const params = new URLSearchParams({ workspace_id: String(options.workspaceId) });
  const response = await authFetch(`${AGENT_API_URL}/api/groups?${params}`, {
    method: "GET",
    signal: options.signal,
  });
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, "分组列表拉取失败"));
  }
  const body = (await response.json()) as { groups?: SessionGroupOut[] };
  return body.groups ?? [];
}

export async function createGroup(payload: {
  workspace_id: number;
  name: string;
}): Promise<SessionGroupOut> {
  const response = await authFetch(`${AGENT_API_URL}/api/groups`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, "创建分组失败"));
  }
  return (await response.json()) as SessionGroupOut;
}

export async function patchGroup(
  groupId: number,
  payload: { name: string },
): Promise<SessionGroupOut> {
  const response = await authFetch(`${AGENT_API_URL}/api/groups/${groupId}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, "重命名分组失败"));
  }
  return (await response.json()) as SessionGroupOut;
}

export async function deleteGroup(groupId: number): Promise<void> {
  const response = await authFetch(`${AGENT_API_URL}/api/groups/${groupId}`, {
    method: "DELETE",
  });
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, "删除分组失败"));
  }
}

export async function deleteThread(threadId: string): Promise<void> {
  const response = await authFetch(`${AGENT_API_URL}/api/threads/${encodeURIComponent(threadId)}`, {
    method: "DELETE",
  });
  // 幂等：资源已不存在视为删除成功，避免前端回滚空草稿
  if (response.status === 404) return;
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, "会话删除失败"));
  }
}

export async function batchDeleteThreads(
  threadIds: string[],
): Promise<{ deleted_ids: string[]; deleted_count: number }> {
  const response = await authFetch(`${AGENT_API_URL}/api/threads/batch-delete`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ thread_ids: threadIds }),
  });
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, "批量删除会话失败"));
  }
  return (await response.json()) as { deleted_ids: string[]; deleted_count: number };
}

export async function fetchWorkspaces(signal?: AbortSignal): Promise<WorkspaceOut[]> {
  const response = await authFetch(`${AGENT_API_URL}/api/workspaces`, { method: "GET", signal });
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, "工作区列表拉取失败"));
  }
  const body = (await response.json()) as { workspaces?: WorkspaceOut[] };
  return body.workspaces ?? [];
}

/* ---------- Admin APIs ---------- */

export async function adminListUsers(signal?: AbortSignal): Promise<UserOut[]> {
  const response = await authFetch(`${AGENT_API_URL}/api/admin/users`, { signal });
  if (!response.ok) throw new Error(await readErrorMessage(response, "用户列表拉取失败"));
  const body = (await response.json()) as { users?: UserOut[] };
  return body.users ?? [];
}

export async function adminCreateUser(payload: {
  username: string;
  display_name: string;
  password: string;
  role: UserRole;
  allowed_tenants?: string[];
  data_scope?: UserDataScope;
}): Promise<UserOut> {
  const response = await authFetch(`${AGENT_API_URL}/api/admin/users`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!response.ok) throw new Error(await readErrorMessage(response, "创建账号失败"));
  return (await response.json()) as UserOut;
}

export async function adminPatchUser(
  userId: number,
  payload: {
    display_name?: string;
    role?: UserRole;
    is_active?: boolean;
    password?: string;
    allowed_tenants?: string[];
    data_scope?: UserDataScope;
  },
): Promise<UserOut> {
  const response = await authFetch(`${AGENT_API_URL}/api/admin/users/${userId}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!response.ok) throw new Error(await readErrorMessage(response, "更新账号失败"));
  return (await response.json()) as UserOut;
}

export async function adminListWorkspaces(signal?: AbortSignal): Promise<WorkspaceOut[]> {
  const response = await authFetch(`${AGENT_API_URL}/api/admin/workspaces`, { signal });
  if (!response.ok) throw new Error(await readErrorMessage(response, "工作区列表拉取失败"));
  const body = (await response.json()) as { workspaces?: WorkspaceOut[] };
  return body.workspaces ?? [];
}

export async function adminCreateWorkspace(payload: {
  slug: string;
  name: string;
  description?: string;
  is_default?: boolean;
}): Promise<WorkspaceOut> {
  const response = await authFetch(`${AGENT_API_URL}/api/admin/workspaces`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!response.ok) throw new Error(await readErrorMessage(response, "创建工作区失败"));
  return (await response.json()) as WorkspaceOut;
}

export async function adminPatchWorkspace(
  workspaceId: number,
  payload: { name?: string; description?: string; is_default?: boolean },
): Promise<WorkspaceOut> {
  const response = await authFetch(`${AGENT_API_URL}/api/admin/workspaces/${workspaceId}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!response.ok) throw new Error(await readErrorMessage(response, "更新工作区失败"));
  return (await response.json()) as WorkspaceOut;
}

export async function adminDeleteWorkspace(workspaceId: number): Promise<void> {
  const response = await authFetch(`${AGENT_API_URL}/api/admin/workspaces/${workspaceId}`, {
    method: "DELETE",
  });
  if (!response.ok) throw new Error(await readErrorMessage(response, "删除工作区失败"));
}

export async function adminGetSettings(signal?: AbortSignal): Promise<AdminSettings> {
  const response = await authFetch(`${AGENT_API_URL}/api/admin/settings`, { signal });
  if (!response.ok) throw new Error(await readErrorMessage(response, "配置拉取失败"));
  return (await response.json()) as AdminSettings;
}

export async function adminPatchSettings(
  payload: Partial<
    Pick<
      AdminSettings,
      | "llm_model"
      | "llm_temperature"
      | "llm_enable_thinking"
      | "default_retrieval_mode"
      | "llm_timeout_seconds"
      | "request_timeout_seconds"
      | "case_publish_mode"
      | "case_suggest_threshold"
      | "l1_short_circuit_threshold"
    >
  >,
): Promise<AdminSettings> {
  const response = await authFetch(`${AGENT_API_URL}/api/admin/settings`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!response.ok) throw new Error(await readErrorMessage(response, "配置更新失败"));
  return (await response.json()) as AdminSettings;
}

export async function adminListKbDocs(signal?: AbortSignal): Promise<KbDocMeta[]> {
  const response = await authFetch(`${AGENT_API_URL}/api/admin/kb/docs`, { signal });
  if (!response.ok) throw new Error(await readErrorMessage(response, "知识库列表拉取失败"));
  const body = (await response.json()) as { docs?: KbDocMeta[] };
  return body.docs ?? [];
}

export async function adminGetKbDoc(
  filename: string,
  signal?: AbortSignal,
): Promise<{ filename: string; content: string }> {
  const response = await authFetch(
    `${AGENT_API_URL}/api/admin/kb/docs/${encodeURIComponent(filename)}`,
    { signal },
  );
  if (!response.ok) throw new Error(await readErrorMessage(response, "文档拉取失败"));
  return (await response.json()) as { filename: string; content: string };
}

export async function adminPutKbDoc(
  filename: string,
  content: string,
): Promise<{ ok: true; filename: string; size_bytes: number }> {
  const response = await authFetch(
    `${AGENT_API_URL}/api/admin/kb/docs/${encodeURIComponent(filename)}`,
    {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ content }),
    },
  );
  if (!response.ok) throw new Error(await readErrorMessage(response, "文档保存失败"));
  return (await response.json()) as { ok: true; filename: string; size_bytes: number };
}

export async function adminReindexKb(): Promise<{ ok: true; doc_count: number; chunk_count: number }> {
  const response = await authFetch(`${AGENT_API_URL}/api/admin/kb/reindex`, { method: "POST" });
  if (!response.ok) throw new Error(await readErrorMessage(response, "重新入库失败"));
  return (await response.json()) as { ok: true; doc_count: number; chunk_count: number };
}

/* ---------- Cases / Analytics APIs ---------- */

export async function fetchCases(options: {
  workspaceId?: number;
  status?: string;
  category?: string;
  q?: string;
  limit?: number;
  offset?: number;
  signal?: AbortSignal;
}): Promise<{ cases: CaseOut[]; total: number }> {
  const params = new URLSearchParams();
  if (options.workspaceId != null) params.set("workspace_id", String(options.workspaceId));
  if (options.status) params.set("status", options.status);
  if (options.category) params.set("category", options.category);
  if (options.q) params.set("q", options.q);
  params.set("limit", String(options.limit ?? 50));
  params.set("offset", String(options.offset ?? 0));
  const response = await authFetch(`${AGENT_API_URL}/api/cases?${params}`, {
    method: "GET",
    signal: options.signal,
  });
  if (!response.ok) throw new Error(await readErrorMessage(response, "案例列表拉取失败"));
  const body = (await response.json()) as { cases?: CaseOut[]; total?: number };
  return { cases: body.cases ?? [], total: body.total ?? 0 };
}

export async function fetchCaseDetail(
  caseId: number,
  signal?: AbortSignal,
): Promise<CaseOut> {
  const response = await authFetch(`${AGENT_API_URL}/api/cases/${caseId}`, {
    method: "GET",
    signal,
  });
  if (!response.ok) throw new Error(await readErrorMessage(response, "案例详情拉取失败"));
  return (await response.json()) as CaseOut;
}

export async function draftCaseFromChat(payload: {
  user_query: string;
  assistant_answer: string;
  thread_id?: string;
  title?: string;
  category?: string;
  workspace_id?: number;
}): Promise<CaseDraftOut> {
  const response = await authFetch(`${AGENT_API_URL}/api/cases/draft-from-chat`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!response.ok) throw new Error(await readErrorMessage(response, "案例预填失败"));
  return (await response.json()) as CaseDraftOut;
}

export async function createCase(payload: {
  title: string;
  symptom: string;
  resolution: string;
  category?: string;
  pattern_key?: string | null;
  tags?: string[];
  source_thread_id?: string | null;
  workspace_id?: number;
  status?: string;
}): Promise<CaseOut> {
  const response = await authFetch(`${AGENT_API_URL}/api/cases`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!response.ok) throw new Error(await readErrorMessage(response, "创建案例失败"));
  return (await response.json()) as CaseOut;
}

export async function patchCase(
  caseId: number,
  payload: {
    title?: string;
    symptom?: string;
    resolution?: string;
    category?: string;
    pattern_key?: string | null;
    tags?: string[];
    status?: string;
  },
): Promise<CaseOut> {
  const response = await authFetch(`${AGENT_API_URL}/api/cases/${caseId}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!response.ok) throw new Error(await readErrorMessage(response, "更新案例失败"));
  return (await response.json()) as CaseOut;
}

export async function deleteCase(caseId: number): Promise<void> {
  const response = await authFetch(`${AGENT_API_URL}/api/cases/${caseId}`, {
    method: "DELETE",
  });
  if (response.status === 404) return;
  if (!response.ok) throw new Error(await readErrorMessage(response, "删除案例失败"));
}

export async function createCaseNote(
  caseId: number,
  payload: {
    note_type: CaseNoteType | string;
    content: string;
    author_role: UserRole | string;
    author_name?: string;
  },
): Promise<CaseNoteOut> {
  const response = await authFetch(`${AGENT_API_URL}/api/cases/${caseId}/notes`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!response.ok) throw new Error(await readErrorMessage(response, "添加批注失败"));
  return (await response.json()) as CaseNoteOut;
}

export async function deleteCaseNote(caseId: number, noteId: number): Promise<void> {
  const response = await authFetch(`${AGENT_API_URL}/api/cases/${caseId}/notes/${noteId}`, {
    method: "DELETE",
  });
  if (response.status === 404) return;
  if (!response.ok) throw new Error(await readErrorMessage(response, "删除批注失败"));
}

export async function submitCaseFeedback(
  caseId: number,
  payload: {
    action: "confirm" | "bypass";
    query_log_id?: number | null;
  },
): Promise<{ ok: true }> {
  const response = await authFetch(`${AGENT_API_URL}/api/cases/${caseId}/feedback`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!response.ok) throw new Error(await readErrorMessage(response, "案例反馈提交失败"));
  return (await response.json()) as { ok: true };
}

export async function fetchAnalyticsOverview(options?: {
  workspaceId?: number;
  signal?: AbortSignal;
}): Promise<AnalyticsOverviewOut> {
  const params = new URLSearchParams();
  if (options?.workspaceId != null) params.set("workspace_id", String(options.workspaceId));
  const qs = params.toString();
  const response = await authFetch(
    `${AGENT_API_URL}/api/admin/analytics/overview${qs ? `?${qs}` : ""}`,
    { method: "GET", signal: options?.signal },
  );
  if (!response.ok) throw new Error(await readErrorMessage(response, "统计概览拉取失败"));
  return (await response.json()) as AnalyticsOverviewOut;
}

/* ---------- Phase 2.3：数据源与 SQL 护栏 ---------- */

function datasourceBase(workspaceId: number): string {
  return `${AGENT_API_URL}/api/admin/workspaces/${workspaceId}/datasources`;
}

export async function adminListDatasources(
  workspaceId: number,
  signal?: AbortSignal,
): Promise<WorkspaceDatasourceOut[]> {
  const response = await authFetch(datasourceBase(workspaceId), { method: "GET", signal });
  if (!response.ok) throw new Error(await readErrorMessage(response, "数据源列表拉取失败"));
  const body = (await response.json()) as { datasources?: WorkspaceDatasourceOut[] };
  return body.datasources ?? [];
}

export async function adminCreateDatasource(
  workspaceId: number,
  payload: WorkspaceDatasourceCreateIn,
): Promise<WorkspaceDatasourceOut> {
  const response = await authFetch(datasourceBase(workspaceId), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!response.ok) throw new Error(await readErrorMessage(response, "创建数据源失败"));
  return (await response.json()) as WorkspaceDatasourceOut;
}

export async function adminPatchDatasource(
  workspaceId: number,
  datasourceId: number,
  payload: WorkspaceDatasourceUpdateIn,
): Promise<WorkspaceDatasourceOut> {
  const response = await authFetch(`${datasourceBase(workspaceId)}/${datasourceId}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!response.ok) throw new Error(await readErrorMessage(response, "更新数据源失败"));
  return (await response.json()) as WorkspaceDatasourceOut;
}

export async function adminDeleteDatasource(
  workspaceId: number,
  datasourceId: number,
): Promise<{ deleted: boolean; id: number }> {
  const response = await authFetch(`${datasourceBase(workspaceId)}/${datasourceId}`, {
    method: "DELETE",
  });
  if (!response.ok) throw new Error(await readErrorMessage(response, "删除数据源失败"));
  return (await response.json()) as { deleted: boolean; id: number };
}

export async function adminTestDatasource(
  workspaceId: number,
  datasourceId: number,
): Promise<DatasourceHealthCheckOut> {
  const response = await authFetch(`${datasourceBase(workspaceId)}/${datasourceId}/test`, {
    method: "POST",
  });
  if (!response.ok) throw new Error(await readErrorMessage(response, "数据源体检失败"));
  return (await response.json()) as DatasourceHealthCheckOut;
}

export async function adminDryRunDatasourceSql(
  workspaceId: number,
  datasourceId: number,
  sql: string,
  scopeContext?: SqlDryRunScopeContext,
): Promise<SqlDryRunOut> {
  const body: { sql: string; scope_context?: SqlDryRunScopeContext } = { sql };
  if (scopeContext) {
    // 兼容旧 tenant_id 与新 tenant_ids：两者可并存，优先透传调用方原样字段
    body.scope_context = {
      scope_type: scopeContext.scope_type,
      warehouse_ids: scopeContext.warehouse_ids,
      seller_ids: scopeContext.seller_ids,
      ...(scopeContext.tenant_ids != null ? { tenant_ids: scopeContext.tenant_ids } : {}),
      ...(scopeContext.tenant_id != null ? { tenant_id: scopeContext.tenant_id } : {}),
    };
  }
  const response = await authFetch(`${datasourceBase(workspaceId)}/${datasourceId}/dry-run`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!response.ok) throw new Error(await readErrorMessage(response, "护栏试跑失败"));
  return (await response.json()) as SqlDryRunOut;
}

export async function adminListDbQueryAudit(options?: {
  workspaceId?: number;
  datasourceId?: number;
  decision?: "all" | "allowed" | "blocked";
  limit?: number;
  offset?: number;
  signal?: AbortSignal;
}): Promise<DbQueryAuditListOut> {
  const params = new URLSearchParams();
  if (options?.workspaceId != null) params.set("workspace_id", String(options.workspaceId));
  if (options?.datasourceId != null) params.set("datasource_id", String(options.datasourceId));
  params.set("decision", options?.decision ?? "all");
  params.set("limit", String(options?.limit ?? 50));
  params.set("offset", String(options?.offset ?? 0));
  const response = await authFetch(`${AGENT_API_URL}/api/admin/audit/db-queries?${params}`, {
    method: "GET",
    signal: options?.signal,
  });
  if (!response.ok) throw new Error(await readErrorMessage(response, "SQL 审计拉取失败"));
  const body = (await response.json()) as Partial<DbQueryAuditListOut>;
  return { items: body.items ?? [], total: body.total ?? 0, summary: body.summary ?? null };
}

/* ---------- Wave 2.3-B：工作区代码仓库 ---------- */

function repoBase(workspaceId: number): string {
  return `${AGENT_API_URL}/api/admin/workspaces/${workspaceId}/repos`;
}

export async function listAdminRepos(
  workspaceId: number,
  signal?: AbortSignal,
): Promise<WorkspaceRepo[]> {
  const response = await authFetch(repoBase(workspaceId), { method: "GET", signal });
  if (!response.ok) throw new Error(await readErrorMessage(response, "代码仓库列表拉取失败"));
  const body = (await response.json()) as { items?: WorkspaceRepo[] };
  return body.items ?? [];
}

export async function createAdminRepo(
  workspaceId: number,
  payload: WorkspaceRepoInput,
): Promise<WorkspaceRepo> {
  const response = await authFetch(repoBase(workspaceId), {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!response.ok) throw new Error(await readErrorMessage(response, "创建代码仓库失败"));
  return (await response.json()) as WorkspaceRepo;
}

export async function updateAdminRepo(
  workspaceId: number,
  repoId: number,
  payload: WorkspaceRepoUpdateInput,
): Promise<WorkspaceRepo> {
  const response = await authFetch(`${repoBase(workspaceId)}/${repoId}`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  if (!response.ok) throw new Error(await readErrorMessage(response, "更新代码仓库失败"));
  return (await response.json()) as WorkspaceRepo;
}

export async function deleteAdminRepo(
  workspaceId: number,
  repoId: number,
): Promise<{ deleted: boolean; id: number }> {
  const response = await authFetch(`${repoBase(workspaceId)}/${repoId}`, {
    method: "DELETE",
  });
  if (!response.ok) throw new Error(await readErrorMessage(response, "删除代码仓库失败"));
  return (await response.json()) as { deleted: boolean; id: number };
}

export async function reindexAdminRepo(
  workspaceId: number,
  repoId: number,
): Promise<WorkspaceRepoReindexOut> {
  const response = await authFetch(`${repoBase(workspaceId)}/${repoId}/reindex`, {
    method: "POST",
  });
  if (!response.ok) throw new Error(await readErrorMessage(response, "扫描索引失败"));
  return (await response.json()) as WorkspaceRepoReindexOut;
}
