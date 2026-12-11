import { AGENT_API_URL } from "@/lib/constants";
import type { UserOut, WorkspaceOut } from "@/lib/types";

export const ACCESS_TOKEN_KEY = "wms-copilot-access-token";
export const WORKSPACE_ID_KEY = "wms-copilot-workspace-id";

export const DEMO_PASSWORD = "Demo1234!";

export const DEMO_ACCOUNTS = [
  { username: "dev_li", displayName: "李研发", roleLabel: "研发" },
  { username: "support_chen", displayName: "客服 Chen", roleLabel: "客服" },
  { username: "ops_alice", displayName: "运营 Alice", roleLabel: "运营" },
  { username: "ops_bob", displayName: "运营 Bob", roleLabel: "运营" },
] as const;

export type UserRole = UserOut["role"];

export const ROLE_LABEL: Record<UserRole, string> = {
  admin: "超管",
  developer: "研发",
  support: "客服",
  operator: "运营",
};

export interface LoginResponse {
  access_token: string;
  token_type: "bearer";
  user: UserOut;
}

export interface MeResponse {
  user: UserOut;
  workspaces: WorkspaceOut[];
}

export type AuthUnauthorizedHandler = () => void;

let unauthorizedHandler: AuthUnauthorizedHandler | null = null;

export function setAuthUnauthorizedHandler(handler: AuthUnauthorizedHandler | null) {
  unauthorizedHandler = handler;
}

/** REST / SSE 共用：清理本地令牌并触发全局未认证回调（清 React 态 + 跳登录页）。 */
export function notifyAuthUnauthorized() {
  setStoredAccessToken(null);
  unauthorizedHandler?.();
}

export function getStoredAccessToken(): string | null {
  if (typeof window === "undefined") return null;
  return window.localStorage.getItem(ACCESS_TOKEN_KEY);
}

export function setStoredAccessToken(token: string | null) {
  if (typeof window === "undefined") return;
  if (token) window.localStorage.setItem(ACCESS_TOKEN_KEY, token);
  else window.localStorage.removeItem(ACCESS_TOKEN_KEY);
}

export function getStoredWorkspaceId(): number | null {
  if (typeof window === "undefined") return null;
  const raw = window.localStorage.getItem(WORKSPACE_ID_KEY);
  if (!raw) return null;
  const parsed = Number.parseInt(raw, 10);
  return Number.isFinite(parsed) ? parsed : null;
}

export function setStoredWorkspaceId(workspaceId: number | null) {
  if (typeof window === "undefined") return;
  if (workspaceId == null) window.localStorage.removeItem(WORKSPACE_ID_KEY);
  else window.localStorage.setItem(WORKSPACE_ID_KEY, String(workspaceId));
}

export function authHeaders(init?: HeadersInit): Headers {
  const headers = new Headers(init);
  const token = getStoredAccessToken();
  if (token && !headers.has("Authorization")) {
    headers.set("Authorization", `Bearer ${token}`);
  }
  return headers;
}

export async function authFetch(input: string, init: RequestInit = {}): Promise<Response> {
  const headers = authHeaders(init.headers);
  if (!headers.has("Accept")) headers.set("Accept", "application/json");
  const response = await fetch(input, { ...init, headers });
  if (response.status === 401) {
    notifyAuthUnauthorized();
  }
  return response;
}

async function readErrorMessage(response: Response, fallback: string): Promise<string> {
  try {
    const body = (await response.json()) as { message?: unknown; detail?: unknown };
    if (typeof body.message === "string" && body.message) return body.message;
    if (typeof body.detail === "string" && body.detail) return body.detail;
    if (body.detail && typeof body.detail === "object" && !Array.isArray(body.detail)) {
      const detailObj = body.detail as { message?: unknown };
      if (typeof detailObj.message === "string" && detailObj.message) {
        return detailObj.message;
      }
    }
    if (Array.isArray(body.detail)) {
      const parts = body.detail.map((item) => {
        if (typeof item === "string") return item;
        if (!item || typeof item !== "object") return String(item);
        const row = item as { loc?: unknown; msg?: unknown };
        const loc = Array.isArray(row.loc)
          ? row.loc.filter((part) => part !== "body").join(".")
          : "";
        const rawMsg = typeof row.msg === "string" ? row.msg : JSON.stringify(item);
        const cleanMsg = rawMsg.replace(/^Value error,\s*/i, "").trim();
        if (/[\u4e00-\u9fa5]/.test(cleanMsg)) {
          return cleanMsg;
        }
        return loc ? `${loc}: ${cleanMsg}` : cleanMsg;
      });
      if (parts.length > 0) return parts.join("；");
    }
  } catch {
    /* ignore */
  }
  return `${fallback} HTTP ${response.status}`;
}

export async function loginRequest(username: string, password: string): Promise<LoginResponse> {
  const response = await fetch(`${AGENT_API_URL}/api/auth/login`, {
    method: "POST",
    headers: { "Content-Type": "application/json", Accept: "application/json" },
    body: JSON.stringify({ username, password }),
  });
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, "登录失败"));
  }
  return (await response.json()) as LoginResponse;
}

export async function registerRequest(
  username: string,
  displayName: string,
  password: string,
): Promise<LoginResponse> {
  const response = await fetch(`${AGENT_API_URL}/api/auth/register`, {
    method: "POST",
    headers: { "Content-Type": "application/json", Accept: "application/json" },
    body: JSON.stringify({ username, display_name: displayName, password }),
  });
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, "注册失败"));
  }
  return (await response.json()) as LoginResponse;
}

export async function logoutRequest(): Promise<void> {
  try {
    await authFetch(`${AGENT_API_URL}/api/auth/logout`, { method: "POST" });
  } catch {
    /* 本地清态优先，忽略网络错误 */
  }
}

export async function fetchMe(): Promise<MeResponse> {
  const response = await authFetch(`${AGENT_API_URL}/api/auth/me`);
  if (!response.ok) {
    throw new Error(await readErrorMessage(response, "获取登录态失败"));
  }
  return (await response.json()) as MeResponse;
}

export const MOCK_WORKSPACES: WorkspaceOut[] = [
  {
    id: 1,
    slug: "default",
    name: "默认工作区",
    description: "Mock 演示工作区",
    is_default: true,
    repo_count: 0,
    datasource_count: 0,
    created_at: "2026-01-01T00:00:00Z",
  },
];
