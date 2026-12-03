"use client";

import {
  Archive,
  Boxes,
  PackageSearch,
  ReceiptText,
  ShieldCheck,
  Trash2,
  Truck,
} from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { ScrollArea } from "@/components/ui/scroll-area";
import { formatClock } from "@/lib/format";
import type { Scenario, Session } from "@/lib/types";

const ICONS = [PackageSearch, ReceiptText, Truck, Boxes, Archive, ShieldCheck];

export function SessionSidebar({
  scenarios,
  sessions,
  activeId,
  onNewChat,
  onSelect,
  onDelete,
  onScenario,
}: {
  scenarios: Scenario[];
  sessions: Session[];
  activeId: string | null;
  onNewChat: () => void;
  onSelect: (sessionId: string) => void;
  onDelete: (sessionId: string) => void;
  onScenario: (scenario: Scenario) => void;
}) {
  return (
    <div className="flex h-full min-h-0 flex-col bg-card">
      <div className="flex items-center justify-between px-3 py-3">
        <div>
          <p className="text-sm font-medium">会话</p>
          <p className="text-xs text-muted-foreground">6 个脱敏故障可一键回放</p>
        </div>
        <Button variant="outline" size="sm" onClick={onNewChat}>
          新对话
        </Button>
      </div>
      <ScrollArea className="min-h-0 flex-1">
        <div className="space-y-2 px-3 pb-3">
          {scenarios.map((scenario, index) => {
            const Icon = ICONS[index] ?? PackageSearch;
            return (
              <button
                key={scenario.id}
                type="button"
                onClick={() => onScenario(scenario)}
                className="flex w-full items-start gap-2 rounded-lg border border-border bg-background px-2.5 py-2 text-left hover:border-primary/40 hover:bg-accent"
              >
                <Icon className="mt-0.5 size-4 shrink-0 text-primary" />
                <span className="min-w-0">
                  <span className="block text-sm font-medium">{scenario.title}</span>
                  <span className="block truncate font-mono text-[11px] text-muted-foreground">
                    {scenario.orderLabel}
                  </span>
                  <span className="block text-xs text-muted-foreground">{scenario.summary}</span>
                </span>
              </button>
            );
          })}
        </div>
        <div className="px-3 pb-4">
          <p className="mb-2 text-xs font-medium text-muted-foreground">最近会话</p>
          <div className="space-y-1">
            {sessions.length === 0 ? (
              <p className="text-xs text-muted-foreground">还没有会话。点上面的场景即可开始。</p>
            ) : (
              sessions.map((session) => (
                <div
                  key={session.id}
                  className={`flex items-center gap-1 rounded-md px-2 py-1.5 ${
                    session.id === activeId ? "bg-accent" : "hover:bg-muted"
                  }`}
                >
                  <button
                    type="button"
                    className="min-w-0 flex-1 text-left"
                    onClick={() => onSelect(session.id)}
                  >
                    <span className="block truncate text-sm">{session.title}</span>
                    <span className="text-[11px] text-muted-foreground">
                      {formatClock(session.updatedAt)}
                    </span>
                  </button>
                  {session.scenarioId ? <Badge>演示</Badge> : null}
                  <button
                    type="button"
                    className="rounded p-1 text-muted-foreground hover:bg-background hover:text-foreground"
                    aria-label="删除会话"
                    onClick={() => onDelete(session.id)}
                  >
                    <Trash2 className="size-3.5" />
                  </button>
                </div>
              ))
            )}
          </div>
        </div>
      </ScrollArea>
    </div>
  );
}
