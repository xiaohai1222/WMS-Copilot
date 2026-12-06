"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { applyEvent, finishStreaming, markApprovalPending } from "@/lib/chat-reducer";
import {
  MAX_SESSION_GROUPS_PER_WORKSPACE,
  SESSION_GROUPS_STORAGE_KEY,
  SESSION_STORAGE_KEY,
  isTicketType,
} from "@/lib/constants";
import { SCENARIOS } from "@/lib/mock/scenarios";
import { openEventStream } from "@/lib/sse/client";
import {
  createGroup,
  deleteGroup,
  deleteThread,
  fetchGroups,
  fetchThreadState,
  fetchThreads,
  patchGroup,
  patchThread,
  submitCaseFeedback,
  type ThreadPendingAction,
  type ThreadStatePayload,
} from "@/lib/api";
import {
  emptySnapshot,
  type ApprovalDecision,
  type ApprovalState,
  type AssistantMessage,
  type ChatMessage,
  type Scenario,
  type Session,
  type SessionGroupOut,
  type SseEvent,
  type ThreadMetaOut,
  type TicketPayload,
  type UserMessage,
} from "@/lib/types";
import { useDataMode } from "@/components/providers/data-mode";
import { useAuth } from "@/components/providers/auth-provider";

/** 非 HTTPS 公网 IP 下 crypto.randomUUID 不可用，按优先级降级生成 ID。 */
function makeId(prefix: string): string {
  const cryptoObj = globalThis.crypto;
  const uuid = cryptoObj?.randomUUID?.();
  if (uuid) return `${prefix}-${uuid}`;

  if (cryptoObj?.getRandomValues) {
    const bytes = new Uint8Array(16);
    cryptoObj.getRandomValues(bytes);
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
    const rfc4122 = `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
    return `${prefix}-${rfc4122}`;
  }

  return `${prefix}-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
}

function createAssistant(): AssistantMessage {
  return {
    id: makeId("msg"),
    role: "assistant",
    content: "",
    createdAt: Date.now(),
    timeline: [],
    tools: [],
    citations: [],
    streaming: true,
  };
}

function createUser(content: string): UserMessage {
  return { id: makeId("msg"), role: "user", content, createdAt: Date.now() };
}

function createSession(
  title: string,
  options?: { scenarioId?: string; workspaceId?: number | null },
): Session {
  return {
    id: makeId("thread"),
    title,
    scenarioId: options?.scenarioId,
    messages: [],
    snapshot: emptySnapshot(),
    updatedAt: Date.now(),
    createdAt: Date.now(),
    workspaceId: options?.workspaceId ?? undefined,
    groupId: null,
    isPinned: false,
    isArchived: false,
    historyLoaded: true,
  };
}

function isSession(value: unknown): value is Session {
  if (!value || typeof value !== "object") return false;
  const session = value as Session;
  return typeof session.id === "string" && Array.isArray(session.messages) && Boolean(session.snapshot);
}

function restoreSessions(raw: string | null): Session[] {
  if (!raw) return [];
  try {
    const parsed = JSON.parse(raw) as unknown;
    if (!Array.isArray(parsed)) return [];
    return parsed.filter(isSession).map((session) => ({
      ...session,
      groupId: session.groupId ?? null,
      isPinned: session.isPinned ?? false,
      isArchived: session.isArchived ?? false,
      historyLoaded: true,
      snapshot: { ...emptySnapshot(), ...session.snapshot, tickets: session.snapshot.tickets ?? [] },
      messages: session.messages.map((message) => {
        if (message.role !== "assistant") return message;
        return {
          ...message,
          streaming: false,
          approval: message.approval ? { ...message.approval, submitting: false } : undefined,
        };
      }),
    }));
  } catch {
    return [];
  }
}

function groupsStorageKey(userId: number | string | undefined, workspaceId: number | null): string {
  return `${userId ?? "anon"}:${workspaceId ?? "none"}`;
}

function restoreGroups(raw: string | null, scope: string): SessionGroupOut[] {
  if (!raw) return [];
  try {
    const parsed = JSON.parse(raw) as unknown;
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return [];
    const bucket = (parsed as Record<string, unknown>)[scope];
    if (!Array.isArray(bucket)) return [];
    return bucket
      .filter((item): item is SessionGroupOut => {
        if (!item || typeof item !== "object") return false;
        const row = item as SessionGroupOut;
        return typeof row.id === "number" && typeof row.name === "string";
      })
      .map((item) => ({
        id: item.id,
        workspace_id: item.workspace_id,
        name: item.name,
        created_at: item.created_at,
        updated_at: item.updated_at,
      }));
  } catch {
    return [];
  }
}

function persistGroupsBucket(scope: string, groups: SessionGroupOut[]) {
  let all: Record<string, SessionGroupOut[]> = {};
  try {
    const raw = window.localStorage.getItem(SESSION_GROUPS_STORAGE_KEY);
    if (raw) {
      const parsed = JSON.parse(raw) as unknown;
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
        all = parsed as Record<string, SessionGroupOut[]>;
      }
    }
  } catch {
    all = {};
  }
  all[scope] = groups;
  window.localStorage.setItem(SESSION_GROUPS_STORAGE_KEY, JSON.stringify(all));
}

function metaToSession(meta: ThreadMetaOut): Session {
  return {
    id: meta.thread_id,
    title: meta.title || "未命名会话",
    messages: [],
    snapshot: emptySnapshot(),
    updatedAt: Date.parse(meta.updated_at) || Date.now(),
    createdAt: Date.parse(meta.created_at) || Date.now(),
    workspaceId: meta.workspace_id,
    groupId: meta.group_id ?? null,
    isPinned: meta.is_pinned,
    isArchived: meta.is_archived,
    lastMessagePreview: meta.last_message_preview,
    historyLoaded: false,
  };
}

function normalizeGroupName(name: string): string | null {
  const trimmed = name.trim();
  if (trimmed.length < 1 || trimmed.length > 20) return null;
  return trimmed;
}

function stateMessagesToChat(raw: Array<{ role: "user" | "assistant"; content: string }>): ChatMessage[] {
  return raw.map((item) => {
    if (item.role === "user") {
      return {
        id: makeId("msg"),
        role: "user" as const,
        content: item.content,
        createdAt: Date.now(),
      };
    }
    return {
      id: makeId("msg"),
      role: "assistant" as const,
      content: item.content,
      createdAt: Date.now(),
      timeline: [],
      tools: [],
      citations: [],
      streaming: false,
    };
  });
}

function normalizeTicketPayload(raw: unknown): TicketPayload | null {
  if (!raw || typeof raw !== "object") return null;
  const data = raw as Record<string, unknown>;
  if (!isTicketType(data.ticket_type)) return null;
  const amountRaw = data.amount;
  const amount =
    typeof amountRaw === "number"
      ? amountRaw
      : typeof amountRaw === "string"
        ? Number.parseFloat(amountRaw)
        : Number.NaN;
  if (!Number.isFinite(amount)) return null;
  return {
    order_no: data.order_no == null || data.order_no === "" ? null : String(data.order_no),
    tenant_code: String(data.tenant_code ?? ""),
    ticket_type: data.ticket_type,
    amount,
    reason: String(data.reason ?? ""),
    rule_citation: String(data.rule_citation ?? ""),
  };
}

function pickApprovalSource(state: ThreadStatePayload): ThreadPendingAction | null {
  if (state.pending_action && typeof state.pending_action === "object") {
    return state.pending_action;
  }
  const first = Array.isArray(state.interrupts) ? state.interrupts[0] : null;
  if (first && typeof first === "object") return first;
  return null;
}

function approvalFromThreadState(threadId: string, state: ThreadStatePayload): ApprovalState | undefined {
  if (!state.awaiting_approval) return undefined;
  const source = pickApprovalSource(state);
  if (!source) return undefined;
  const payload = normalizeTicketPayload(source.payload);
  if (!payload) return undefined;
  return {
    threadId: typeof source.thread_id === "string" && source.thread_id ? source.thread_id : threadId,
    actionType: "create_compensation_ticket",
    payload,
    ruleBasis: String(source.rule_basis ?? payload.rule_citation ?? ""),
    submitting: false,
  };
}

function applyThreadStateToSession(session: Session, state: ThreadStatePayload): Session {
  const messages = stateMessagesToChat(state.messages ?? []);
  const approval = approvalFromThreadState(session.id, state);
  if (approval) {
    let attached = false;
    for (let index = messages.length - 1; index >= 0; index -= 1) {
      const message = messages[index];
      if (message?.role === "assistant") {
        messages[index] = { ...message, approval };
        attached = true;
        break;
      }
    }
    if (!attached) {
      messages.push({
        id: makeId("msg"),
        role: "assistant",
        content: "当前有待审批的工单提案，请核对后继续。",
        createdAt: Date.now(),
        timeline: [],
        tools: [],
        citations: [],
        streaming: false,
        approval,
      });
    }
  }

  return {
    ...session,
    title: state.title || session.title,
    workspaceId: state.workspace_id ?? session.workspaceId,
    messages,
    historyLoaded: true,
    updatedAt: Date.now(),
  };
}

function sortSessions(list: Session[]): Session[] {
  return [...list].sort((a, b) => {
    const pinDiff = Number(Boolean(b.isPinned)) - Number(Boolean(a.isPinned));
    if (pinDiff !== 0) return pinDiff;
    return b.updatedAt - a.updatedAt;
  });
}

/** 本地空草稿：尚无消息且无服务端预览，不应进入会话列表。 */
function isEmptyLocalDraft(session: Session): boolean {
  return session.messages.length === 0 && !session.lastMessagePreview?.trim();
}

function pickActiveId(list: Session[], preferred: string | null): string | null {
  if (preferred && list.some((item) => item.id === preferred)) return preferred;
  return (
    list.find((item) => !item.isArchived && !isEmptyLocalDraft(item))?.id ??
    null
  );
}

/** 挂载 case_hit / case_suggestion；其余事件走通用 reducer。 */
function applyStreamEvent(session: Session, messageId: string, event: SseEvent): Session {
  if (event.event === "case_hit" || event.event === "case_suggestion") {
    return {
      ...session,
      updatedAt: Date.now(),
      messages: session.messages.map((message) => {
        if (message.id !== messageId || message.role !== "assistant") return message;
        if (event.event === "case_hit") {
          return { ...message, caseHit: event.data };
        }
        return { ...message, caseSuggestion: event.data };
      }),
    };
  }
  return applyEvent(session, messageId, event);
}

export function useWorkbench() {
  const { mode } = useDataMode();
  const { workspaceId, status: authStatus, token, requireAuth, user } = useAuth();
  const [sessions, setSessions] = useState<Session[]>([]);
  const [groups, setGroups] = useState<SessionGroupOut[]>([]);
  const [activeId, setActiveId] = useState<string | null>(null);
  const [hydrated, setHydrated] = useState(false);
  const [mockPersistReady, setMockPersistReady] = useState(false);
  const [threadsLoading, setThreadsLoading] = useState(false);
  const [threadsError, setThreadsError] = useState<string | null>(null);
  const threadsErrorTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const abortRef = useRef<AbortController | null>(null);

  const reportThreadsError = useCallback((message: string | null) => {
    if (threadsErrorTimerRef.current) {
      clearTimeout(threadsErrorTimerRef.current);
      threadsErrorTimerRef.current = null;
    }
    setThreadsError(message);
    if (!message) return;
    threadsErrorTimerRef.current = setTimeout(() => {
      setThreadsError(null);
      threadsErrorTimerRef.current = null;
    }, 3000);
  }, []);
  const historyAbortRef = useRef<AbortController | null>(null);
  const modeRef = useRef(mode);
  const workspaceRef = useRef(workspaceId);
  const activeIdRef = useRef<string | null>(null);
  const groupsRef = useRef<SessionGroupOut[]>([]);
  const scopeKey = `${mode}:${user?.id ?? "anon"}:${workspaceId ?? "none"}`;
  const scopeKeyRef = useRef(scopeKey);
  const mockGroupsScope = groupsStorageKey(user?.id, workspaceId);

  useEffect(() => {
    modeRef.current = mode;
  }, [mode]);

  useEffect(() => {
    workspaceRef.current = workspaceId;
  }, [workspaceId]);

  useEffect(() => {
    activeIdRef.current = activeId;
  }, [activeId]);

  useEffect(() => {
    groupsRef.current = groups;
  }, [groups]);

  const loadSessionHistory = useCallback(async (sessionId: string, signal?: AbortSignal) => {
    try {
      const state = await fetchThreadState(sessionId, signal);
      if (signal?.aborted) return;
      setSessions((prev) => {
        const target = prev.find((item) => item.id === sessionId);
        if (!target || target.historyLoaded) return prev;
        return prev.map((item) =>
          item.id === sessionId ? applyThreadStateToSession(item, state) : item,
        );
      });
    } catch (error) {
      if (signal?.aborted) return;
      reportThreadsError(error instanceof Error ? error.message : "历史会话加载失败");
    }
  }, [reportThreadsError]);

  const loadRemoteThreads = useCallback(
    async (wsId: number, signal?: AbortSignal) => {
      setThreadsLoading(true);
      reportThreadsError(null);
      try {
        const [rows, remoteGroups] = await Promise.all([
          fetchThreads({ workspaceId: wsId, includeArchived: true, signal }),
          fetchGroups({ workspaceId: wsId, signal }).catch(() => [] as SessionGroupOut[]),
        ]);
        if (signal?.aborted) return;
        const next = sortSessions(rows.map(metaToSession));
        const preferred = pickActiveId(next, activeIdRef.current);
        setSessions(next);
        setGroups(remoteGroups);
        setActiveId(preferred);
        activeIdRef.current = preferred;
        if (preferred) {
          historyAbortRef.current?.abort();
          const historyController = new AbortController();
          historyAbortRef.current = historyController;
          if (signal) {
            const onAbort = () => historyController.abort();
            if (signal.aborted) historyController.abort();
            else signal.addEventListener("abort", onAbort, { once: true });
          }
          void loadSessionHistory(preferred, historyController.signal);
        }
      } catch (error) {
        if (signal?.aborted) return;
        reportThreadsError(error instanceof Error ? error.message : "会话列表加载失败");
      } finally {
        if (!signal?.aborted) setThreadsLoading(false);
      }
    },
    [loadSessionHistory, reportThreadsError],
  );

  // 切换模式 / 账号 / 工作区：中止请求、清空内存态，再按作用域重新加载
  useEffect(() => {
    abortRef.current?.abort();
    historyAbortRef.current?.abort();
    abortRef.current = null;
    historyAbortRef.current = null;
    scopeKeyRef.current = scopeKey;

    let cancelled = false;
    const listController = new AbortController();

    queueMicrotask(() => {
      if (cancelled || scopeKeyRef.current !== scopeKey) return;

      setSessions([]);
      setGroups([]);
      setActiveId(null);
      activeIdRef.current = null;
      setHydrated(false);
      setMockPersistReady(false);
      reportThreadsError(null);
      setThreadsLoading(false);

      if (authStatus !== "ready") return;

      if (mode === "real") {
        if (!token || workspaceId == null) {
          setHydrated(true);
          return;
        }
        void loadRemoteThreads(workspaceId, listController.signal).finally(() => {
          if (!listController.signal.aborted && scopeKeyRef.current === scopeKey) {
            setHydrated(true);
          }
        });
        return;
      }

      // Mock：仅在本作用域加载完成后再允许写入 localStorage；丢弃历史遗留空草稿
      const restored = restoreSessions(window.localStorage.getItem(SESSION_STORAGE_KEY)).filter(
        (session) => !isEmptyLocalDraft(session),
      );
      const restoredGroups = restoreGroups(
        window.localStorage.getItem(SESSION_GROUPS_STORAGE_KEY),
        groupsStorageKey(user?.id, workspaceId),
      );
      const nextActive = pickActiveId(restored, null);
      setSessions(sortSessions(restored));
      setGroups(restoredGroups);
      setActiveId(nextActive);
      activeIdRef.current = nextActive;
      setThreadsLoading(false);
      reportThreadsError(null);
      setMockPersistReady(true);
      setHydrated(true);
    });

    return () => {
      cancelled = true;
      listController.abort();
    };
  }, [authStatus, mode, token, workspaceId, user?.id, scopeKey, loadRemoteThreads, reportThreadsError]);

  // 仅 Mock 且本作用域 Mock 数据已就绪时才持久化，杜绝 Real 会话污染
  useEffect(() => {
    if (!hydrated || mode !== "mock" || !mockPersistReady) return;
    window.localStorage.setItem(SESSION_STORAGE_KEY, JSON.stringify(sessions));
  }, [hydrated, sessions, mode, mockPersistReady]);

  useEffect(() => {
    if (!hydrated || mode !== "mock" || !mockPersistReady) return;
    persistGroupsBucket(mockGroupsScope, groups);
  }, [hydrated, groups, mode, mockPersistReady, mockGroupsScope]);

  const consume = useCallback(async (sessionId: string, messageId: string, request: Parameters<typeof openEventStream>[0]) => {
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    try {
      for await (const event of openEventStream(request, modeRef.current, controller.signal)) {
        if (controller.signal.aborted) return;
        setSessions((current) =>
          sortSessions(
            current.map((session) =>
              session.id === sessionId ? applyStreamEvent(session, messageId, event) : session,
            ),
          ),
        );
      }
    } catch (error) {
      if (controller.signal.aborted) return;
      const message = error instanceof Error ? error.message : "流式输出中断";
      setSessions((current) =>
        current.map((session) =>
          session.id === sessionId
            ? applyStreamEvent(session, messageId, {
                event: "error",
                data: { code: "STREAM_INTERRUPTED", message },
              })
            : session,
        ),
      );
    } finally {
      setSessions((current) =>
        current.map((session) =>
          session.id === sessionId ? finishStreaming(session, messageId) : session,
        ),
      );
    }
  }, []);

  const begin = useCallback(
    (session: Session, content: string, scenarioId?: string, options?: { bypassL1?: boolean }) => {
      const userMessage = createUser(content);
      const assistant = createAssistant();
      const titled = session.messages.length === 0 ? content.slice(0, 24) : session.title;
      const nextSession: Session = {
        ...session,
        title: titled,
        scenarioId: scenarioId ?? session.scenarioId,
        messages: [...session.messages, userMessage, assistant],
        updatedAt: Date.now(),
        isArchived: false,
        historyLoaded: true,
        workspaceId: session.workspaceId ?? workspaceRef.current ?? undefined,
      };
      setSessions((current) => {
        const rest = current.filter((item) => item.id !== session.id);
        return sortSessions([nextSession, ...rest]).slice(0, 50);
      });
      setActiveId(session.id);
      void consume(session.id, assistant.id, {
        kind: "chat",
        message: content,
        threadId: session.id,
        scenarioId: scenarioId ?? session.scenarioId,
        workspaceId: nextSession.workspaceId,
        bypassL1: options?.bypassL1,
      });
    },
    [consume],
  );

  const startScenario = useCallback(
    (scenario: Scenario) => {
      begin(createSession(scenario.title, { scenarioId: scenario.id, workspaceId }), scenario.prompt, scenario.id);
    },
    [begin, workspaceId],
  );

  const sendMessage = useCallback(
    (content: string) => {
      const text = content.trim();
      if (!text) return;
      const current = sessions.find((session) => session.id === activeId);
      begin(
        current ?? createSession(text.slice(0, 24), { workspaceId }),
        text,
        current?.scenarioId,
      );
    },
    [activeId, begin, sessions, workspaceId],
  );

  const retry = useCallback(
    (sessionId: string) => {
      const session = sessions.find((item) => item.id === sessionId);
      if (!session) return;
      const lastUser = [...session.messages].reverse().find((message) => message.role === "user");
      if (!lastUser) return;
      const assistant = createAssistant();
      setSessions((current) =>
        current.map((item) =>
          item.id === sessionId
            ? { ...item, messages: [...item.messages, assistant], updatedAt: Date.now() }
            : item,
        ),
      );
      void consume(sessionId, assistant.id, {
        kind: "chat",
        message: lastUser.content,
        threadId: sessionId,
        scenarioId: session.scenarioId,
        workspaceId: session.workspaceId ?? workspaceId ?? undefined,
      });
    },
    [consume, sessions, workspaceId],
  );

  const submitApproval = useCallback(
    (sessionId: string, messageId: string, decision: ApprovalDecision, payload: TicketPayload) => {
      const session = sessions.find((item) => item.id === sessionId);
      if (!session) return;
      setSessions((current) =>
        current.map((item) =>
          item.id === sessionId ? markApprovalPending(item, messageId, decision) : item,
        ),
      );
      void consume(sessionId, messageId, {
        kind: "resume",
        threadId: sessionId,
        decision,
        payload,
        existingTickets: session.snapshot.tickets,
      });
    },
    [consume, sessions],
  );

  const confirmCaseHit = useCallback(
    async (messageId: string, caseId: number, queryLogId: number | null) => {
      try {
        if (modeRef.current === "real") {
          await submitCaseFeedback(caseId, {
            action: "confirm",
            query_log_id: queryLogId,
          });
        }
        setSessions((current) =>
          current.map((session) => ({
            ...session,
            messages: session.messages.map((message) => {
              if (message.id !== messageId || message.role !== "assistant") return message;
              return { ...message, caseConfirmed: true };
            }),
            updatedAt: Date.now(),
          })),
        );
      } catch (error) {
        reportThreadsError(error instanceof Error ? error.message : "案例确认失败");
      }
    },
    [reportThreadsError],
  );

  const resendBypassL1 = useCallback(
    async (userQuery: string, caseId: number, queryLogId: number | null) => {
      const text = userQuery.trim();
      if (!text) return;

      try {
        if (modeRef.current === "real") {
          await submitCaseFeedback(caseId, {
            action: "bypass",
            query_log_id: queryLogId,
          });
        }
      } catch (error) {
        reportThreadsError(error instanceof Error ? error.message : "案例反馈提交失败");
        return;
      }

      const current = sessions.find((session) => session.id === activeId);
      begin(
        current ?? createSession(text.slice(0, 24), { workspaceId }),
        text,
        current?.scenarioId,
        { bypassL1: true },
      );
    },
    [activeId, begin, reportThreadsError, sessions, workspaceId],
  );

  const newChat = useCallback(() => {
    abortRef.current?.abort();
    // Lazy Draft：不插入空会话，进入右侧欢迎页，首条消息发送时再真正建 Session
    setActiveId(null);
    activeIdRef.current = null;
  }, []);

  const selectSession = useCallback(
    (sessionId: string) => {
      setActiveId(sessionId);
      if (modeRef.current !== "real") return;

      setSessions((current) => {
        const target = current.find((item) => item.id === sessionId);
        if (!target || target.historyLoaded) return current;

        historyAbortRef.current?.abort();
        const controller = new AbortController();
        historyAbortRef.current = controller;
        void loadSessionHistory(sessionId, controller.signal);
        return current;
      });
    },
    [loadSessionHistory],
  );

  const renameSession = useCallback(async (sessionId: string, title: string) => {
    const nextTitle = title.trim() || "未命名会话";
    let previous: Session | undefined;
    setSessions((current) => {
      previous = current.find((item) => item.id === sessionId);
      return current.map((item) =>
        item.id === sessionId ? { ...item, title: nextTitle, updatedAt: Date.now() } : item,
      );
    });
    if (modeRef.current === "real") {
      try {
        await patchThread(sessionId, { title: nextTitle });
      } catch (error) {
        if (previous) {
          const snapshot = previous;
          setSessions((current) =>
            current.map((item) => (item.id === sessionId ? snapshot : item)),
          );
        }
        reportThreadsError(error instanceof Error ? error.message : "重命名失败");
      }
    }
  }, [reportThreadsError]);

  const togglePinSession = useCallback(async (sessionId: string) => {
    let previous: Session | undefined;
    let nextPinned = false;
    setSessions((current) => {
      previous = current.find((item) => item.id === sessionId);
      const mapped = current.map((item) => {
        if (item.id !== sessionId) return item;
        nextPinned = !item.isPinned;
        return { ...item, isPinned: nextPinned, updatedAt: Date.now() };
      });
      return sortSessions(mapped);
    });
    if (modeRef.current === "real") {
      try {
        await patchThread(sessionId, { is_pinned: nextPinned });
      } catch (error) {
        if (previous) {
          const snapshot = previous;
          setSessions((current) =>
            sortSessions(current.map((item) => (item.id === sessionId ? snapshot : item))),
          );
        }
        reportThreadsError(error instanceof Error ? error.message : "置顶更新失败");
      }
    }
  }, [reportThreadsError]);

  const toggleArchiveSession = useCallback(async (sessionId: string) => {
    let previous: Session | undefined;
    let previousActive: string | null = null;
    let nextArchived = false;
    setActiveId((active) => {
      previousActive = active;
      if (active !== sessionId) return active;
      return null;
    });
    setSessions((current) => {
      previous = current.find((item) => item.id === sessionId);
      const mapped = current.map((item) => {
        if (item.id !== sessionId) return item;
        nextArchived = !item.isArchived;
        return {
          ...item,
          isArchived: nextArchived,
          isPinned: nextArchived ? false : item.isPinned,
          updatedAt: Date.now(),
        };
      });
      return sortSessions(mapped);
    });
    if (modeRef.current === "real") {
      try {
        await patchThread(sessionId, {
          is_archived: nextArchived,
          ...(nextArchived ? { is_pinned: false } : {}),
        });
      } catch (error) {
        if (previous) {
          const snapshot = previous;
          setSessions((current) =>
            sortSessions(current.map((item) => (item.id === sessionId ? snapshot : item))),
          );
          setActiveId(previousActive);
        }
        reportThreadsError(error instanceof Error ? error.message : "归档更新失败");
      }
    }
  }, [reportThreadsError]);

  const deleteSession = useCallback(
    async (sessionId: string) => {
      const wasActive = activeId === sessionId;
      let removed: Session | undefined;
      setSessions((current) => {
        removed = current.find((session) => session.id === sessionId);
        return current.filter((session) => session.id !== sessionId);
      });

      const localDraft = removed ? isEmptyLocalDraft(removed) : false;

      if (modeRef.current === "real" && !localDraft) {
        try {
          await deleteThread(sessionId);
        } catch (error) {
          const message = error instanceof Error ? error.message : "删除失败";
          // 404 / 不存在：视为已删除，不回滚、不报错
          if (/\b404\b/.test(message) || /不存在|not found/i.test(message)) {
            /* keep removed */
          } else if (removed) {
            const snapshot = removed;
            setSessions((current) => sortSessions([snapshot, ...current]));
            if (wasActive) {
              setActiveId(sessionId);
              activeIdRef.current = sessionId;
            }
            reportThreadsError(message);
            return;
          } else {
            reportThreadsError(message);
            return;
          }
        }
      }

      if (wasActive) {
        setActiveId(null);
        activeIdRef.current = null;
      }
    },
    [activeId, reportThreadsError],
  );

  const createSessionGroup = useCallback(
    async (name: string): Promise<boolean> => {
      const nextName = normalizeGroupName(name);
      if (!nextName) {
        reportThreadsError("分组名称需为 1～20 个字");
        return false;
      }
      if (groupsRef.current.length >= MAX_SESSION_GROUPS_PER_WORKSPACE) {
        reportThreadsError(`每个工作区最多 ${MAX_SESSION_GROUPS_PER_WORKSPACE} 个分组`);
        return false;
      }
      if (workspaceId == null) {
        reportThreadsError("请先选择工作区");
        return false;
      }

      if (modeRef.current === "real") {
        try {
          const created = await createGroup({ workspace_id: workspaceId, name: nextName });
          setGroups((current) => [...current, created]);
          reportThreadsError(null);
          return true;
        } catch (error) {
          reportThreadsError(error instanceof Error ? error.message : "创建分组失败");
          return false;
        }
      }

      const now = new Date().toISOString();
      const mockGroup: SessionGroupOut = {
        id: Date.now(),
        workspace_id: workspaceId,
        name: nextName,
        created_at: now,
        updated_at: now,
      };
      setGroups((current) => [...current, mockGroup]);
      reportThreadsError(null);
      return true;
    },
    [workspaceId, reportThreadsError],
  );

  const renameSessionGroup = useCallback(async (groupId: number, name: string): Promise<boolean> => {
    const nextName = normalizeGroupName(name);
    if (!nextName) {
      reportThreadsError("分组名称需为 1～20 个字");
      return false;
    }
    let previous: SessionGroupOut | undefined;
    setGroups((current) => {
      previous = current.find((item) => item.id === groupId);
      return current.map((item) =>
        item.id === groupId
          ? { ...item, name: nextName, updated_at: new Date().toISOString() }
          : item,
      );
    });
    if (modeRef.current === "real") {
      try {
        const updated = await patchGroup(groupId, { name: nextName });
        setGroups((current) => current.map((item) => (item.id === groupId ? updated : item)));
        reportThreadsError(null);
        return true;
      } catch (error) {
        if (previous) {
          const snapshot = previous;
          setGroups((current) => current.map((item) => (item.id === groupId ? snapshot : item)));
        }
        reportThreadsError(error instanceof Error ? error.message : "重命名分组失败");
        return false;
      }
    }
    reportThreadsError(null);
    return true;
  }, [reportThreadsError]);

  const removeSessionGroup = useCallback(async (groupId: number): Promise<boolean> => {
    let previousGroups: SessionGroupOut[] = [];
    let previousSessions: Session[] = [];
    setGroups((current) => {
      previousGroups = current;
      return current.filter((item) => item.id !== groupId);
    });
    setSessions((current) => {
      previousSessions = current;
      return current.map((item) =>
        item.groupId === groupId ? { ...item, groupId: null, updatedAt: Date.now() } : item,
      );
    });
    if (modeRef.current === "real") {
      try {
        await deleteGroup(groupId);
        reportThreadsError(null);
        return true;
      } catch (error) {
        setGroups(previousGroups);
        setSessions(previousSessions);
        reportThreadsError(error instanceof Error ? error.message : "删除分组失败");
        return false;
      }
    }
    reportThreadsError(null);
    return true;
  }, [reportThreadsError]);

  const moveSessionToGroup = useCallback(async (sessionId: string, groupId: number | null) => {
    let previous: Session | undefined;
    setSessions((current) => {
      previous = current.find((item) => item.id === sessionId);
      return current.map((item) =>
        item.id === sessionId ? { ...item, groupId, updatedAt: Date.now() } : item,
      );
    });
    if (modeRef.current === "real") {
      try {
        await patchThread(sessionId, { group_id: groupId });
        reportThreadsError(null);
      } catch (error) {
        if (previous) {
          const snapshot = previous;
          setSessions((current) =>
            current.map((item) => (item.id === sessionId ? snapshot : item)),
          );
        }
        reportThreadsError(error instanceof Error ? error.message : "移动分组失败");
      }
    }
  }, [reportThreadsError]);

  const activeSession = sessions.find((session) => session.id === activeId) ?? null;

  return {
    scenarios: SCENARIOS,
    sessions,
    groups,
    activeSession,
    activeId,
    hydrated,
    threadsLoading,
    threadsError,
    requireAuth,
    selectSession,
    deleteSession,
    renameSession,
    togglePinSession,
    toggleArchiveSession,
    createSessionGroup,
    renameSessionGroup,
    removeSessionGroup,
    moveSessionToGroup,
    startScenario,
    sendMessage,
    retry,
    submitApproval,
    confirmCaseHit,
    resendBypassL1,
    newChat,
    reloadThreads: () => {
      if (workspaceId != null && mode === "real") void loadRemoteThreads(workspaceId);
    },
  };
}
