"use client";

import { X } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { Composer } from "@/components/chat/composer";
import { MessageList } from "@/components/chat/message-list";
import { WelcomePanel } from "@/components/chat/welcome-panel";
import { InspectorPanel } from "@/components/inspector/inspector-panel";
import { useShellChrome } from "@/components/providers/shell-chrome";
import { useWorkbenchState } from "@/components/providers/workbench-state";
import { cn } from "@/lib/utils";
import { emptySnapshot, type CitationItem } from "@/lib/types";

export function Workbench() {
  const desk = useWorkbenchState();
  const shell = useShellChrome();
  const setInspectorOpen = shell.setInspectorOpen;
  const [focus, setFocus] = useState<{ items: CitationItem[]; index: number } | null>(null);
  const snapshot = desk.activeSession?.snapshot ?? emptySnapshot();
  const messages = desk.activeSession?.messages ?? [];
  const waitingApproval = messages.some(
    (message) => message.role === "assistant" && message.approval && !message.approval.decision,
  );
  const streaming = messages.some((message) => message.role === "assistant" && message.streaming);
  const empty = messages.length === 0;
  const [liveCite, setLiveCite] = useState<number | null>(null);
  const pinnedCite = useRef<number | null>(null);
  const seenSession = useRef(desk.activeId);

  useEffect(() => {
    if (seenSession.current === desk.activeId) return;
    seenSession.current = desk.activeId;
    pinnedCite.current = null;
    queueMicrotask(() => {
      setLiveCite(null);
      setFocus(null);
      setInspectorOpen(false);
    });
  }, [desk.activeId, setInspectorOpen]);

  function openCitation(items: CitationItem[], index: number) {
    pinnedCite.current = index;
    setLiveCite(index);
    setFocus({ items, index });
    shell.setInspectorOpen(true);
  }

  function hoverCitation(items: CitationItem[], index: number) {
    if (!shell.inspectorOpen) return;
    setLiveCite(index);
    setFocus({ items, index });
  }

  function leaveCitation(items: CitationItem[]) {
    const pinned = pinnedCite.current;
    setLiveCite(pinned);
    if (pinned != null) setFocus({ items, index: pinned });
  }

  function startScenario(scenario: Parameters<typeof desk.startScenario>[0]) {
    desk.startScenario(scenario);
    shell.setMobileNavOpen(false);
    shell.setInspectorOpen(false);
    pinnedCite.current = null;
    setLiveCite(null);
    setFocus(null);
  }

  return (
    <div className="flex h-full min-h-0 overflow-hidden bg-canvas">
      <div className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
        {desk.hydrated ? (
          empty ? (
            <WelcomePanel
              scenarios={desk.scenarios}
              disabled={Boolean(streaming || waitingApproval)}
              onScenario={startScenario}
            />
          ) : (
            <MessageList
              messages={messages}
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
            />
          )
        ) : (
          <div className="flex min-h-0 flex-1 items-center justify-center text-sm text-muted">
            正在恢复本地会话…
          </div>
        )}
        {desk.hydrated ? (
          <Composer
            disabled={Boolean(streaming || waitingApproval)}
            hint={waitingApproval ? "请先处理审批卡片，再继续提问。" : undefined}
            onSend={desk.sendMessage}
          />
        ) : null}
      </div>
      <aside
        className={cn(
          "flex h-full min-w-0 shrink-0 flex-col overflow-hidden border-line bg-surface transition-[width] duration-200",
          shell.inspectorOpen
            ? "w-[min(100%,320px)] border-l max-lg:fixed max-lg:inset-y-0 max-lg:right-0 max-lg:z-30 max-lg:w-[min(320px,100%)] max-lg:shadow-[var(--shadow-float)]"
            : "pointer-events-none w-0 border-l-0",
        )}
        aria-hidden={!shell.inspectorOpen}
      >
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
        <div className="flex min-h-0 flex-1 flex-col overflow-hidden">
          <InspectorPanel snapshot={snapshot} focus={focus} />
        </div>
      </aside>
    </div>
  );
}
