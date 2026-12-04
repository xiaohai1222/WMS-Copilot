"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { applyEvent, finishStreaming, markApprovalPending } from "@/lib/chat-reducer";
import { SESSION_STORAGE_KEY } from "@/lib/constants";
import { SCENARIOS } from "@/lib/mock/scenarios";
import { openEventStream } from "@/lib/sse/client";
import {
  emptySnapshot,
  type ApprovalDecision,
  type AssistantMessage,
  type Scenario,
  type Session,
  type TicketPayload,
  type UserMessage,
} from "@/lib/types";
import { useDataMode } from "@/components/providers/data-mode";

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

function createSession(title: string, scenarioId?: string): Session {
  return {
    id: makeId("thread"),
    title,
    scenarioId,
    messages: [],
    snapshot: emptySnapshot(),
    updatedAt: Date.now(),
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

export function useWorkbench() {
  const { mode } = useDataMode();
  const [sessions, setSessions] = useState<Session[]>([]);
  const [activeId, setActiveId] = useState<string | null>(null);
  const [hydrated, setHydrated] = useState(false);
  const abortRef = useRef<AbortController | null>(null);
  const modeRef = useRef(mode);

  useEffect(() => {
    modeRef.current = mode;
  }, [mode]);

  useEffect(() => {
    const restored = restoreSessions(window.localStorage.getItem(SESSION_STORAGE_KEY));
    queueMicrotask(() => {
      setSessions(restored);
      setActiveId(restored[0]?.id ?? null);
      setHydrated(true);
    });
  }, []);

  useEffect(() => {
    if (!hydrated) return;
    window.localStorage.setItem(SESSION_STORAGE_KEY, JSON.stringify(sessions));
  }, [hydrated, sessions]);

  const consume = useCallback(async (sessionId: string, messageId: string, request: Parameters<typeof openEventStream>[0]) => {
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    try {
      for await (const event of openEventStream(request, modeRef.current, controller.signal)) {
        if (controller.signal.aborted) return;
        setSessions((current) =>
          current.map((session) =>
            session.id === sessionId ? applyEvent(session, messageId, event) : session,
          ),
        );
      }
    } catch (error) {
      if (controller.signal.aborted) return;
      const message = error instanceof Error ? error.message : "流式输出中断";
      setSessions((current) =>
        current.map((session) =>
          session.id === sessionId
            ? applyEvent(session, messageId, {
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
    (session: Session, content: string, scenarioId?: string) => {
      const user = createUser(content);
      const assistant = createAssistant();
      const titled = session.messages.length === 0 ? content.slice(0, 24) : session.title;
      const nextSession: Session = {
        ...session,
        title: titled,
        scenarioId: scenarioId ?? session.scenarioId,
        messages: [...session.messages, user, assistant],
        updatedAt: Date.now(),
      };
      setSessions((current) => {
        const rest = current.filter((item) => item.id !== session.id);
        return [nextSession, ...rest].slice(0, 30);
      });
      setActiveId(session.id);
      void consume(session.id, assistant.id, {
        kind: "chat",
        message: content,
        threadId: session.id,
        scenarioId: scenarioId ?? session.scenarioId,
      });
    },
    [consume],
  );

  const startScenario = useCallback(
    (scenario: Scenario) => {
      begin(createSession(scenario.title, scenario.id), scenario.prompt, scenario.id);
    },
    [begin],
  );

  const sendMessage = useCallback(
    (content: string) => {
      const text = content.trim();
      if (!text) return;
      const current = sessions.find((session) => session.id === activeId);
      begin(current ?? createSession(text.slice(0, 24)), text, current?.scenarioId);
    },
    [activeId, begin, sessions],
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
      });
    },
    [consume, sessions],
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

  const newChat = useCallback(() => {
    abortRef.current?.abort();
    const session = createSession("新的排查");
    setSessions((current) => [session, ...current].slice(0, 30));
    setActiveId(session.id);
  }, []);

  const deleteSession = useCallback((sessionId: string) => {
    setSessions((current) => {
      const next = current.filter((session) => session.id !== sessionId);
      setActiveId((active) => (active === sessionId ? (next[0]?.id ?? null) : active));
      return next;
    });
  }, []);

  const activeSession = sessions.find((session) => session.id === activeId) ?? null;

  return {
    scenarios: SCENARIOS,
    sessions,
    activeSession,
    activeId,
    hydrated,
    selectSession: setActiveId,
    deleteSession,
    startScenario,
    sendMessage,
    retry,
    submitApproval,
    newChat,
  };
}

