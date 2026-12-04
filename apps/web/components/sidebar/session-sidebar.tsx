"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { ChartNoAxesColumn, PanelLeftClose, PanelLeftOpen, SquarePen, Trash2, UserRound } from "lucide-react";
import { cn } from "@/lib/utils";
import { BrandMark } from "@/components/layout/brand-mark";
import { SCENARIOS } from "@/lib/mock/scenarios";
import type { Session } from "@/lib/types";

function sessionSubtitle(session: Session): string {
  const scenario = SCENARIOS.find((item) => item.id === session.scenarioId);
  if (scenario?.orderLabel) return scenario.orderLabel;
  const match = session.title.match(/(CB\d{12}|SKU-WH-\d+|YT\d+|YW\d+)/);
  return match?.[1] ?? "未输入单号";
}

function isToday(timestamp: number): boolean {
  const date = new Date(timestamp);
  const now = new Date();
  return (
    date.getFullYear() === now.getFullYear() &&
    date.getMonth() === now.getMonth() &&
    date.getDate() === now.getDate()
  );
}

export function SessionSidebar({
  sessions,
  activeId,
  collapsed,
  onToggle,
  onNewChat,
  onSelect,
  onDelete,
}: {
  sessions: Session[];
  activeId: string | null;
  collapsed?: boolean;
  onToggle?: () => void;
  onNewChat: () => void;
  onSelect: (sessionId: string) => void;
  onDelete: (sessionId: string) => void;
}) {
  const pathname = usePathname();
  const evalsActive = pathname.startsWith("/evals");

  if (collapsed) {
    return (
      <div className="flex h-full flex-col items-center bg-surface px-2 py-2.5">
        <button
          type="button"
          aria-label="展开会话栏"
          className="inline-flex size-9 items-center justify-center rounded-lg text-ink-2 hover:bg-fill"
          onClick={onToggle}
        >
          <PanelLeftOpen className="size-4" />
        </button>
        <button
          type="button"
          aria-label="开启新对话"
          className="mt-1 inline-flex size-9 items-center justify-center rounded-lg text-ink-2 hover:bg-fill"
          onClick={onNewChat}
        >
          <SquarePen className="size-4" />
        </button>
        <Link
          href="/evals"
          aria-label="评测看板"
          className={cn(
            "mt-1 inline-flex size-9 items-center justify-center rounded-lg text-ink-2 hover:bg-fill",
            evalsActive && "bg-fill text-ink",
          )}
        >
          <ChartNoAxesColumn className="size-4" />
        </Link>
        <div className="mt-auto pb-1">
          <span className="flex size-8 items-center justify-center rounded-full bg-fill text-ink-2">
            <UserRound className="size-4" />
          </span>
        </div>
      </div>
    );
  }

  const today = sessions.filter((session) => isToday(session.updatedAt));
  const earlier = sessions.filter((session) => !isToday(session.updatedAt));

  return (
    <div className="flex h-full min-h-0 flex-col gap-0.5 bg-surface p-2.5">
      <div className="mb-2 flex h-9 items-center gap-2.5 px-1">
        <BrandMark />
        <span className="min-w-0 flex-1 truncate text-sm font-semibold">WMS-Copilot</span>
        <button
          type="button"
          aria-label="收起会话栏"
          className="inline-flex size-8 items-center justify-center rounded-lg text-ink-2 hover:bg-fill"
          onClick={onToggle}
        >
          <PanelLeftClose className="size-4" />
        </button>
      </div>
      <nav className="space-y-0.5">
        <button
          type="button"
          onClick={onNewChat}
          className="flex h-[34px] w-full items-center gap-2.5 rounded-lg px-2 text-[13.5px] text-ink-2 hover:bg-fill"
        >
          <SquarePen className="size-4 shrink-0" />
          开启新对话
        </button>
        <Link
          href="/evals"
          className={cn(
            "flex h-[34px] items-center gap-2.5 rounded-lg px-2 text-[13.5px] text-ink-2 hover:bg-fill",
            evalsActive && "bg-fill font-medium text-ink",
          )}
        >
          <ChartNoAxesColumn className="size-4 shrink-0" />
          评测看板
        </Link>
      </nav>
      <div className="thin-scroll mt-2 min-h-0 flex-1 overflow-y-auto">
        <SessionGroup label="今天" sessions={today} activeId={activeId} onSelect={onSelect} onDelete={onDelete} />
        <SessionGroup label="更早" sessions={earlier} activeId={activeId} onSelect={onSelect} onDelete={onDelete} />
      </div>
      <div className="mt-auto flex h-[34px] items-center gap-2.5 rounded-lg px-2 text-[13.5px] text-ink-2">
        <UserRound className="size-4 shrink-0" />
        <span className="truncate">云仓运营</span>
      </div>
    </div>
  );
}

function SessionGroup({
  label,
  sessions,
  activeId,
  onSelect,
  onDelete,
}: {
  label: string;
  sessions: Session[];
  activeId: string | null;
  onSelect: (sessionId: string) => void;
  onDelete: (sessionId: string) => void;
}) {
  if (sessions.length === 0) return null;
  return (
    <div className="mb-2">
      <p className="px-2 pt-4 pb-1.5 text-xs text-muted">{label}</p>
      <div className="space-y-0.5">
        {sessions.map((session) => (
          <div key={session.id} className="group relative">
            <button
              type="button"
              onClick={() => onSelect(session.id)}
              className={cn(
                "w-full rounded-lg px-2.5 py-1.5 pr-8 text-left leading-[1.45] hover:bg-fill",
                session.id === activeId && "bg-fill",
              )}
            >
              <span
                className={cn(
                  "block truncate text-[13px] text-ink-2",
                  session.id === activeId && "font-medium text-ink",
                )}
              >
                {session.title}
              </span>
              <small className="block truncate font-mono text-[11px] leading-[1.5] text-faint">
                {sessionSubtitle(session)}
              </small>
            </button>
            <button
              type="button"
              aria-label="删除会话"
              className="absolute top-1/2 right-1 inline-flex size-7 -translate-y-1/2 items-center justify-center rounded-md text-muted opacity-0 hover:bg-surface hover:text-ink group-hover:opacity-100"
              onClick={() => onDelete(session.id)}
            >
              <Trash2 className="size-3.5" />
            </button>
          </div>
        ))}
      </div>
    </div>
  );
}
