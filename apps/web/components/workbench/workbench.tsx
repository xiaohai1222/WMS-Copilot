"use client";

import { useEffect, useState } from "react";
import { Composer } from "@/components/chat/composer";
import { MessageList } from "@/components/chat/message-list";
import { InspectorPanel } from "@/components/inspector/inspector-panel";
import { SessionSidebar } from "@/components/sidebar/session-sidebar";
import { Button } from "@/components/ui/button";
import { Sheet } from "@/components/ui/sheet";
import { useWorkbench } from "@/hooks/use-workbench";
import { emptySnapshot, type CitationItem } from "@/lib/types";

export function Workbench() {
  const desk = useWorkbench();
  const [sessionsOpen, setSessionsOpen] = useState(false);
  const [inspectorOpen, setInspectorOpen] = useState(false);
  const [wide, setWide] = useState(false);
  const [focus, setFocus] = useState<{ items: CitationItem[]; index: number } | null>(null);
  const snapshot = desk.activeSession?.snapshot ?? emptySnapshot();
  const waitingApproval = desk.activeSession?.messages.some(
    (message) => message.role === "assistant" && message.approval && !message.approval.decision,
  );
  const streaming = desk.activeSession?.messages.some(
    (message) => message.role === "assistant" && message.streaming,
  );

  useEffect(() => {
    const media = window.matchMedia("(min-width: 1280px)");
    const apply = () => setWide(media.matches);
    apply();
    media.addEventListener("change", apply);
    return () => media.removeEventListener("change", apply);
  }, []);

  function openCitation(items: CitationItem[], index: number) {
    setFocus({ items, index });
    if (!wide) setInspectorOpen(true);
  }

  const sidebar = (
    <SessionSidebar
      scenarios={desk.scenarios}
      sessions={desk.sessions}
      activeId={desk.activeId}
      onNewChat={() => {
        desk.newChat();
        setSessionsOpen(false);
        setFocus(null);
      }}
      onSelect={(sessionId) => {
        desk.selectSession(sessionId);
        setSessionsOpen(false);
        setFocus(null);
      }}
      onDelete={desk.deleteSession}
      onScenario={(scenario) => {
        desk.startScenario(scenario);
        setSessionsOpen(false);
        setFocus(null);
      }}
    />
  );

  return (
    <div className="flex h-full min-h-0">
      <aside className="hidden h-full w-72 shrink-0 border-r border-border lg:flex">{sidebar}</aside>
      <section className="flex min-w-0 flex-1 flex-col">
        <div className="flex items-center gap-2 border-b border-border bg-card px-3 py-2 lg:hidden">
          <Button size="sm" variant="outline" onClick={() => setSessionsOpen(true)}>
            场景
          </Button>
          <Button size="sm" variant="outline" className="xl:hidden" onClick={() => setInspectorOpen(true)}>
            引用 / 速览
          </Button>
        </div>
        <div className="hidden items-center justify-end border-b border-border bg-card px-3 py-2 lg:flex xl:hidden">
          <Button size="sm" variant="outline" onClick={() => setInspectorOpen(true)}>
            引用 / 速览
          </Button>
        </div>
        {desk.hydrated ? (
          <MessageList
            messages={desk.activeSession?.messages ?? []}
            onCite={openCitation}
            onRetry={() => {
              if (desk.activeSession) desk.retry(desk.activeSession.id);
            }}
            onApproval={(messageId, decision, payload) => {
              if (!desk.activeSession) return;
              desk.submitApproval(desk.activeSession.id, messageId, decision, payload);
            }}
          />
        ) : (
          <div className="flex flex-1 items-center justify-center text-sm text-muted-foreground">
            正在恢复本地会话…
          </div>
        )}
        <Composer
          disabled={Boolean(streaming || waitingApproval)}
          hint={waitingApproval ? "请先处理审批卡片，再继续提问。" : undefined}
          onSend={desk.sendMessage}
        />
      </section>
      <aside className="hidden h-full w-[22rem] shrink-0 border-l border-border xl:flex">
        <InspectorPanel snapshot={snapshot} focus={focus} />
      </aside>
      <Sheet open={sessionsOpen} onOpenChange={setSessionsOpen} title="场景与会话">
        {sidebar}
      </Sheet>
      <Sheet open={inspectorOpen && !wide} onOpenChange={setInspectorOpen} side="right" title="引用与速览">
        <InspectorPanel snapshot={snapshot} focus={focus} />
      </Sheet>
    </div>
  );
}
