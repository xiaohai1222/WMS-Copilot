import { AGENT_API_URL } from "@/lib/constants";
import { authFetch } from "@/lib/auth";
import type {
  AdminSettings,
  KbDocMeta,
  SessionGroupOut,
  ThreadMetaOut,
  ThreadStateMessage,
  UserOut,
  UserRole,
  WorkspaceOut,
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
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, "会话删除失败"));
  }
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
