"use client";

import { X } from "lucide-react";
import { useEffect, useRef, useState, type CSSProperties, type PointerEvent as ReactPointerEvent } from "react";
import {
  CaseCaptureModal,
  type CaseCaptureSource,
} from "@/components/chat/case-capture-modal";
import { Composer } from "@/components/chat/composer";
import { MessageList } from "@/components/chat/message-list";
import { WelcomePanel } from "@/components/chat/welcome-panel";
import { InspectorPanel } from "@/components/inspector/inspector-panel";
import { useAuth } from "@/components/providers/auth-provider";
import { useShellChrome } from "@/components/providers/shell-chrome";
import { useWorkbenchState } from "@/components/providers/workbench-state";
import {
  INSPECTOR_WIDTH_DEFAULT,
  INSPECTOR_WIDTH_MIN,
  INSPECTOR_WIDTH_STORAGE_KEY,
} from "@/lib/constants";
import { cn } from "@/lib/utils";
import { emptySnapshot, type AssistantMessage, type CitationItem, type OpsSnapshot } from "@/lib/types";

function maxInspectorWidth(viewportWidth: number): number {
  return Math.min(640, Math.floor(viewportWidth * 0.5));
}

function clampInspectorWidth(width: number, viewportWidth = window.innerWidth): number {
  return Math.min(maxInspectorWidth(viewportWidth), Math.max(INSPECTOR_WIDTH_MIN, Math.round(width)));
}

function readStoredInspectorWidth(): number | null {
  const raw = window.localStorage.getItem(INSPECTOR_WIDTH_STORAGE_KEY);
  if (!raw) return null;
  const parsed = Number.parseInt(raw, 10);
  return Number.isFinite(parsed) ? clampInspectorWidth(parsed) : null;
}

function persistInspectorWidth(width: number) {
  window.localStorage.setItem(INSPECTOR_WIDTH_STORAGE_KEY, String(width));
}

function turnSnapshot(message: AssistantMessage | undefined): OpsSnapshot | undefined {
  if (!message) return undefined;
  return (message as AssistantMessage & { snapshot?: OpsSnapshot }).snapshot;
}

export function Workbench() {
  const desk = useWorkbenchState();
  const { user } = useAuth();
  const shell = useShellChrome();
  const setInspectorOpen = shell.setInspectorOpen;
  const [focus, setFocus] = useState<{ items: CitationItem[]; index: number } | null>(null);
  const [selectedTurnId, setSelectedTurnId] = useState<string | null>(null);
  const messages = desk.activeSession?.messages ?? [];
  const waitingApproval = messages.some(
    (message) => message.role === "assistant" && message.approval && !message.approval.decision,
  );
  const streaming = messages.some((message) => message.role === "assistant" && message.streaming);
  const empty = messages.length === 0;
  const [liveCite, setLiveCite] = useState<number | null>(null);
  const pinnedCite = useRef<number | null>(null);
  const seenSession = useRef(desk.activeId);
  const [inspectorWidth, setInspectorWidth] = useState(INSPECTOR_WIDTH_DEFAULT);
  const [resizing, setResizing] = useState(false);
  const [handleActive, setHandleActive] = useState(false);
  const dragRef = useRef<{ startX: number; startWidth: number } | null>(null);
  const [captureOpen, setCaptureOpen] = useState(false);
  const [captureSource, setCaptureSource] = useState<CaseCaptureSource | null>(null);
  const [caseActionBusy, setCaseActionBusy] = useState(false);

  const assistantMessages = messages.filter(
    (message): message is AssistantMessage => message.role === "assistant",
  );
  const latestAssistant = assistantMessages[assistantMessages.length - 1];
  const selectedTurn =
    selectedTurnId != null
      ? assistantMessages.find((message) => message.id === selectedTurnId)
      : undefined;
  const activeTurn = selectedTurn ?? latestAssistant;
  const activeTurnNumber = activeTurn
    ? assistantMessages.findIndex((message) => message.id === activeTurn.id) + 1
    : 0;
  const isViewingHistory = Boolean(
    selectedTurnId && latestAssistant && activeTurn && activeTurn.id !== latestAssistant.id,
  );
  const activeSnapshot =
    turnSnapshot(activeTurn) ??
    (activeTurn?.id === latestAssistant?.id ? desk.activeSession?.snapshot : undefined) ??
    emptySnapshot();

  const lastLatestAssistantId = useRef<string | undefined>(latestAssistant?.id);

  useEffect(() => {
    if (seenSession.current === desk.activeId) return;
    seenSession.current = desk.activeId;
    pinnedCite.current = null;
    queueMicrotask(() => {
      setSelectedTurnId(null);
      setLiveCite(null);
      setFocus(null);
      setInspectorOpen(false);
    });
  }, [desk.activeId, setInspectorOpen]);

  useEffect(() => {
    const nextId = latestAssistant?.id;
    if (lastLatestAssistantId.current === nextId) return;
    lastLatestAssistantId.current = nextId;
    queueMicrotask(() => setSelectedTurnId(null));
  }, [latestAssistant?.id]);

  useEffect(() => {
    const stored = readStoredInspectorWidth();
    if (stored != null) {
      queueMicrotask(() => setInspectorWidth(stored));
    }

    function onWindowResize() {
      setInspectorWidth((current) => clampInspectorWidth(current));
    }

    window.addEventListener("resize", onWindowResize);
    return () => window.removeEventListener("resize", onWindowResize);
  }, []);

  useEffect(() => {
    if (!resizing) return;

    function onPointerMove(event: PointerEvent) {
      const drag = dragRef.current;
      if (!drag) return;
      // 左边缘拖拽：指针左移加宽，右移收窄
      const next = clampInspectorWidth(drag.startWidth + (drag.startX - event.clientX));
      setInspectorWidth(next);
    }

    function onPointerUp() {
      const drag = dragRef.current;
      dragRef.current = null;
      setResizing(false);
      setHandleActive(false);
      if (!drag) return;
      setInspectorWidth((current) => {
        const clamped = clampInspectorWidth(current);
        persistInspectorWidth(clamped);
        return clamped;
      });
    }

    window.addEventListener("pointermove", onPointerMove);
    window.addEventListener("pointerup", onPointerUp);
    return () => {
      window.removeEventListener("pointermove", onPointerMove);
      window.removeEventListener("pointerup", onPointerUp);
    };
  }, [resizing]);

  function selectTurn(messageId: string) {
    const target = assistantMessages.find((message) => message.id === messageId);
    if (messageId === latestAssistant?.id) {
      setSelectedTurnId(null);
    } else {
      setSelectedTurnId(messageId);
    }
    if (target && target.citations.length > 0) {
      setFocus({ items: target.citations, index: target.citations[0]!.index });
    } else {
      setFocus(null);
    }
    pinnedCite.current = null;
    setLiveCite(null);
    shell.setInspectorOpen(true);
  }

  function openCitation(items: CitationItem[], index: number, messageId: string) {
    if (messageId !== latestAssistant?.id) {
      setSelectedTurnId(messageId);
    } else {
      setSelectedTurnId(null);
    }
    pinnedCite.current = index;
    setLiveCite(index);
    setFocus({ items, index });
    shell.setInspectorOpen(true);
  }

  function hoverCitation(items: CitationItem[], index: number, messageId: string) {
    void messageId;
    if (!shell.inspectorOpen) return;
    setLiveCite(index);
    setFocus({ items, index });
  }

  function leaveCitation(items: CitationItem[], messageId: string) {
    void messageId;
    const pinned = pinnedCite.current;
    setLiveCite(pinned);
    if (pinned != null) setFocus({ items, index: pinned });
  }

  function startScenario(scenario: Parameters<typeof desk.startScenario>[0]) {
    desk.startScenario(scenario);
    shell.setMobileNavOpen(false);
    shell.setInspectorOpen(false);
    pinnedCite.current = null;
    setSelectedTurnId(null);
    setLiveCite(null);
    setFocus(null);
  }

  function returnToLatest() {
    if (!latestAssistant) return;
    setSelectedTurnId(null);
    if (latestAssistant.citations.length > 0) {
      setFocus({ items: latestAssistant.citations, index: latestAssistant.citations[0]!.index });
    } else {
      setFocus(null);
    }
    pinnedCite.current = null;
    setLiveCite(null);
  }

  function onResizePointerDown(event: ReactPointerEvent<HTMLDivElement>) {
    if (event.button !== 0) return;
    event.preventDefault();
    dragRef.current = { startX: event.clientX, startWidth: inspectorWidth };
    setResizing(true);
    setHandleActive(true);
  }

  function onResizeDoubleClick() {
    const next = clampInspectorWidth(INSPECTOR_WIDTH_DEFAULT);
    setInspectorWidth(next);
    persistInspectorWidth(next);
  }

  const asideStyle = {
    ["--inspector-width" as string]: `${inspectorWidth}px`,
  } as CSSProperties;

  const recentSessions = desk.sessions
    .filter(
      (session) =>
        !session.isArchived &&
        (session.messages.length > 0 || Boolean(session.lastMessagePreview?.trim())),
    )
    .slice()
    .sort((a, b) => b.updatedAt - a.updatedAt)
    .slice(0, 5);

  return (
    <div className={cn("flex h-full min-h-0 overflow-hidden bg-canvas", resizing && "select-none")}>
      <div className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
        {/* 首屏与 SSR 统一渲染 WelcomePanel，避免「正在恢复本地会话…」白屏；
            hydrated 前后均为空会话态，不会触发 Hydration Mismatch。 */}
        {!desk.hydrated || empty ? (
          <WelcomePanel
            scenarios={desk.scenarios}
            recentSessions={recentSessions}
            disabled={Boolean(!desk.hydrated || streaming || waitingApproval)}
            onScenario={startScenario}
            onSelectSession={(sessionId) => {
              desk.selectSession(sessionId);
              shell.setMobileNavOpen(false);
            }}
          />
        ) : (
          <MessageList
            sessionId={desk.activeSession?.id ?? null}
            historyLoaded={desk.activeSession?.historyLoaded ?? true}
            messages={messages}
            userRole={user?.role}
            caseActionBusy={caseActionBusy}
            activeTurnId={activeTurn?.id ?? null}
            onSelectTurn={selectTurn}
            onCite={openCitation}
            onCiteHover={hoverCitation}
            onCiteLeave={leaveCitation}
            activeCite={shell.inspectorOpen ? liveCite : null}
            onRetry={() => {
              if (desk.activeSession) desk.retry(desk.activeSession.id);
            }}
            onApproval={(messageId, decision, payload) => {
              if (!desk.activeSession) return;
              desk.submitApproval(desk.activeSession.id, messageId, decision, payload);
            }}
            onConfirmCaseHit={(messageId, caseId, queryLogId) => {
              setCaseActionBusy(true);
              void desk.confirmCaseHit(messageId, caseId, queryLogId).finally(() => {
                setCaseActionBusy(false);
              });
            }}
            onBypassCaseHit={(userQuery, caseId, queryLogId) => {
              setCaseActionBusy(true);
              void desk.resendBypassL1(userQuery, caseId, queryLogId).finally(() => {
                setCaseActionBusy(false);
              });
            }}
            onCaptureCase={({ userQuery, assistantAnswer, suggestion }) => {
              setCaptureSource({
                userQuery,
                assistantAnswer,
                threadId: desk.activeSession?.id,
                workspaceId: desk.activeSession?.workspaceId,
                suggestion,
              });
              setCaptureOpen(true);
            }}
          />
        )}
        <Composer
          disabled={Boolean(!desk.hydrated || streaming || waitingApproval)}
          hint={waitingApproval ? "请先处理审批卡片，再继续提问。" : undefined}
          onSend={desk.sendMessage}
        />
        <CaseCaptureModal
          open={captureOpen}
          onOpenChange={(open) => {
            setCaptureOpen(open);
            if (!open) setCaptureSource(null);
          }}
          source={captureSource}
        />
      </div>
      <aside
        className={cn(
          "relative flex h-full min-w-0 shrink-0 flex-col overflow-hidden border-line bg-surface",
          !resizing && "transition-[width] duration-200",
          shell.inspectorOpen
            ? "w-[var(--inspector-width)] border-l max-lg:fixed max-lg:inset-y-0 max-lg:right-0 max-lg:z-30 max-lg:w-[min(320px,100%)] max-lg:shadow-[var(--shadow-float)]"
            : "pointer-events-none w-0 border-l-0",
        )}
        style={asideStyle}
        aria-hidden={!shell.inspectorOpen}
      >
        {shell.inspectorOpen ? (
          <div
            role="separator"
            aria-orientation="vertical"
            aria-label="调节溯源面板宽度"
            title="拖动调整宽度，双击恢复默认"
            className="absolute inset-y-0 left-0 z-10 hidden w-2 cursor-col-resize touch-none lg:block"
            onPointerDown={onResizePointerDown}
            onDoubleClick={onResizeDoubleClick}
            onPointerEnter={() => setHandleActive(true)}
            onPointerLeave={() => {
              if (!resizing) setHandleActive(false);
            }}
          >
            <span
              aria-hidden
              className={cn(
                "pointer-events-none absolute inset-y-0 left-1/2 w-0.5 -translate-x-1/2 rounded-full transition-colors duration-150",
                handleActive || resizing ? "bg-[color-mix(in_srgb,var(--accent)_45%,var(--line-strong))]" : "bg-transparent",
              )}
            />
          </div>
        ) : null}
        <div className="flex shrink-0 items-center justify-between px-[18px] pt-2.5 pb-2">
          <p className="text-[13px] font-semibold">溯源</p>
          <button
            type="button"
            aria-label="收起溯源"
            className="inline-flex size-[30px] items-center justify-center rounded-[7px] text-muted hover:bg-fill hover:text-ink"
            onClick={() => shell.setInspectorOpen(false)}
          >
            <X className="size-4" />
          </button>
        </div>
        {isViewingHistory ? (
          <div className="flex shrink-0 items-center justify-between border-y border-line bg-fill/60 px-[18px] py-1.5">
            <p className="text-[12px] text-ink-2">正在查看第 {activeTurnNumber} 轮</p>
            <button
              type="button"
              className="text-[12px] text-ink-2 underline-offset-2 hover:text-ink hover:underline"
              onClick={returnToLatest}
            >
              回到最新
            </button>
          </div>
        ) : null}
        <div className="flex min-h-0 flex-1 flex-col overflow-hidden">
          <InspectorPanel snapshot={activeSnapshot} focus={focus} />
        </div>
      </aside>
    </div>
  );
}
