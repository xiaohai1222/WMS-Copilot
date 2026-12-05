"use client";

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from "react";
import { usePathname, useRouter } from "next/navigation";
import {
  DEMO_PASSWORD,
  MOCK_WORKSPACES,
  fetchMe,
  getStoredAccessToken,
  getStoredWorkspaceId,
  loginRequest,
  logoutRequest,
  registerRequest,
  setAuthUnauthorizedHandler,
  setStoredAccessToken,
  setStoredWorkspaceId,
} from "@/lib/auth";
import type { UserOut, WorkspaceOut } from "@/lib/types";
import { useDataMode } from "@/components/providers/data-mode";

type AuthStatus = "loading" | "ready";

interface AuthContextValue {
  status: AuthStatus;
  token: string | null;
  user: UserOut | null;
  workspaces: WorkspaceOut[];
  workspaceId: number | null;
  setWorkspaceId: (id: number) => void;
  login: (username: string, password: string) => Promise<void>;
  register: (username: string, displayName: string, password: string) => Promise<void>;
  logout: () => Promise<void>;
  refreshMe: () => Promise<void>;
  requireAuth: boolean;
}

const AuthContext = createContext<AuthContextValue | null>(null);

function pickWorkspaceId(workspaces: WorkspaceOut[], preferred: number | null): number | null {
  if (workspaces.length === 0) return null;
  if (preferred != null && workspaces.some((item) => item.id === preferred)) return preferred;
  const defaultWs = workspaces.find((item) => item.is_default);
  return defaultWs?.id ?? workspaces[0]?.id ?? null;
}

export function AuthProvider({ children }: { children: ReactNode }) {
  const { mode } = useDataMode();
  const router = useRouter();
  const pathname = usePathname();
  const [status, setStatus] = useState<AuthStatus>("loading");
  const [token, setToken] = useState<string | null>(null);
  const [user, setUser] = useState<UserOut | null>(null);
  const [workspaces, setWorkspaces] = useState<WorkspaceOut[]>([]);
  const [workspaceId, setWorkspaceIdState] = useState<number | null>(null);

  const requireAuth = mode === "real";

  const clearAuth = useCallback((redirectLogin: boolean) => {
    setStoredAccessToken(null);
    setToken(null);
    setUser(null);
    setWorkspaces(requireAuth ? [] : MOCK_WORKSPACES);
    setWorkspaceIdState(requireAuth ? null : MOCK_WORKSPACES[0]?.id ?? null);
    if (redirectLogin && requireAuth && pathname !== "/login") {
      router.replace("/login");
    }
  }, [pathname, requireAuth, router]);

  const applySession = useCallback((nextToken: string, nextUser: UserOut, nextWorkspaces: WorkspaceOut[]) => {
    setStoredAccessToken(nextToken);
    setToken(nextToken);
    setUser(nextUser);
    setWorkspaces(nextWorkspaces);
    const nextWorkspaceId = pickWorkspaceId(nextWorkspaces, getStoredWorkspaceId());
    setWorkspaceIdState(nextWorkspaceId);
    setStoredWorkspaceId(nextWorkspaceId);
  }, []);

  const refreshMe = useCallback(async () => {
    const stored = getStoredAccessToken();
    if (!stored) {
      clearAuth(false);
      setStatus("ready");
      return;
    }
    try {
      const me = await fetchMe();
      applySession(stored, me.user, me.workspaces);
    } catch {
      clearAuth(requireAuth);
    } finally {
      setStatus("ready");
    }
  }, [applySession, clearAuth, requireAuth]);

  useEffect(() => {
    setAuthUnauthorizedHandler(() => {
      clearAuth(true);
    });
    return () => setAuthUnauthorizedHandler(null);
  }, [clearAuth]);

  useEffect(() => {
    let cancelled = false;
    queueMicrotask(() => {
      if (cancelled) return;
      if (!requireAuth) {
        const stored = getStoredAccessToken();
        setToken(stored);
        if (stored) {
          void refreshMe();
          return;
        }
        setUser(null);
        setWorkspaces(MOCK_WORKSPACES);
        const wsId = pickWorkspaceId(MOCK_WORKSPACES, getStoredWorkspaceId());
        setWorkspaceIdState(wsId);
        setStoredWorkspaceId(wsId);
        setStatus("ready");
        return;
      }
      void refreshMe();
    });
    return () => {
      cancelled = true;
    };
  }, [refreshMe, requireAuth]);

  const login = useCallback(
    async (username: string, password: string) => {
      const result = await loginRequest(username, password);
      setStoredAccessToken(result.access_token);
      try {
        const me = await fetchMe();
        // 异步响应必须绑定本次登录账号，杜绝串号/过期令牌回写
        if (getStoredAccessToken() !== result.access_token) {
          throw new Error("登录校验已失效，请重试");
        }
        if (me.user.username !== result.user.username) {
          throw new Error("登录校验失败：账号不一致");
        }
        applySession(result.access_token, me.user, me.workspaces);
        setStatus("ready");
        router.replace(me.user.role === "admin" ? "/admin" : "/");
      } catch (error) {
        // Real 登录以 /me 成功为准：失败绝不回退模拟工作区进入首页
        setStoredAccessToken(null);
        setToken(null);
        setUser(null);
        setWorkspaces([]);
        setWorkspaceIdState(null);
        setStoredWorkspaceId(null);
        throw error instanceof Error ? error : new Error("登录校验失败，请重试");
      }
    },
    [applySession, router],
  );

  const register = useCallback(
    async (username: string, displayName: string, password: string) => {
      const result = await registerRequest(username, displayName, password);
      setStoredAccessToken(result.access_token);
      let nextUser = result.user;
      try {
        const me = await fetchMe();
        applySession(result.access_token, me.user, me.workspaces);
        nextUser = me.user;
      } catch {
        applySession(result.access_token, result.user, []);
      }
      setStatus("ready");
      router.replace(nextUser.role === "admin" ? "/admin" : "/");
    },
    [applySession, router],
  );

  const logout = useCallback(async () => {
    await logoutRequest();
    clearAuth(requireAuth);
    setStatus("ready");
    if (requireAuth) router.replace("/login");
  }, [clearAuth, requireAuth, router]);

  const setWorkspaceId = useCallback((id: number) => {
    setWorkspaceIdState(id);
    setStoredWorkspaceId(id);
  }, []);

  const value = useMemo<AuthContextValue>(
    () => ({
      status,
      token,
      user,
      workspaces,
      workspaceId,
      setWorkspaceId,
      login,
      register,
      logout,
      refreshMe,
      requireAuth,
    }),
    [status, token, user, workspaces, workspaceId, setWorkspaceId, login, register, logout, refreshMe, requireAuth],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthContextValue {
  const value = useContext(AuthContext);
  if (!value) throw new Error("useAuth 必须在 AuthProvider 内使用");
  return value;
}

export { DEMO_PASSWORD };
