"use client";

import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import {
  Archive,
  ChartNoAxesColumn,
  ChevronDown,
  LogOut,
  MoreHorizontal,
  PanelLeftClose,
  PanelLeftOpen,
  Pencil,
  Pin,
  PinOff,
  Settings2,
  SquarePen,
  Trash2,
  UserRound,
} from "lucide-react";
import { useEffect, useRef, useState, type ReactNode } from "react";
import { cn } from "@/lib/utils";
import { BrandMark } from "@/components/layout/brand-mark";
import { useAuth } from "@/components/providers/auth-provider";
import { ROLE_LABEL } from "@/lib/auth";
import { SCENARIOS } from "@/lib/mock/scenarios";
import type { Session } from "@/lib/types";

function sessionSubtitle(session: Session): string {
  if (session.lastMessagePreview) return session.lastMessagePreview;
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
  onRename,
  onTogglePin,
  onToggleArchive,
}: {
  sessions: Session[];
  activeId: string | null;
  collapsed?: boolean;
  onToggle?: () => void;
  onNewChat: () => void;
  onSelect: (sessionId: string) => void;
  onDelete: (sessionId: string) => void;
  onRename: (sessionId: string, title: string) => void;
  onTogglePin: (sessionId: string) => void;
  onToggleArchive: (sessionId: string) => void;
}) {
  const pathname = usePathname();
  const router = useRouter();
  const { user, workspaces, workspaceId, setWorkspaceId, logout, requireAuth } = useAuth();
  const evalsActive = pathname.startsWith("/evals");
  const adminActive = pathname.startsWith("/admin");
  const [archivedOpen, setArchivedOpen] = useState(false);
  const [menuSessionId, setMenuSessionId] = useState<string | null>(null);
  const [renamingId, setRenamingId] = useState<string | null>(null);
  const [renameValue, setRenameValue] = useState("");

  const active = sessions.filter((session) => !session.isArchived);
  const archived = sessions.filter((session) => session.isArchived);
  const today = active.filter((session) => isToday(session.updatedAt));
  const earlier = active.filter((session) => !isToday(session.updatedAt));

  function beginRename(session: Session) {
    setMenuSessionId(null);
    setRenamingId(session.id);
    setRenameValue(session.title);
  }

  function commitRename() {
    if (!renamingId) return;
    onRename(renamingId, renameValue);
    setRenamingId(null);
    setRenameValue("");
  }

  function confirmDelete(sessionId: string) {
    setMenuSessionId(null);
    if (window.confirm("确认删除该会话？删除后不可恢复。")) {
      onDelete(sessionId);
    }
  }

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
        {user?.role === "admin" ? (
          <Link
            href="/admin"
            aria-label="后台管理"
            className={cn(
              "mt-1 inline-flex size-9 items-center justify-center rounded-lg text-ink-2 hover:bg-fill",
              adminActive && "bg-fill text-ink",
            )}
          >
            <Settings2 className="size-4" />
          </Link>
        ) : null}
        <div className="mt-auto pb-1">
          <span className="flex size-8 items-center justify-center rounded-full bg-fill text-ink-2">
            <UserRound className="size-4" />
          </span>
        </div>
      </div>
    );
  }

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

      <div className="mb-1 px-1">
        <label className="sr-only" htmlFor="workspace-switcher">
          工作区
        </label>
        <div className="relative">
          <select
            id="workspace-switcher"
            className="h-8 w-full appearance-none rounded-lg border border-line bg-canvas py-1 pr-7 pl-2.5 text-[12.5px] text-ink outline-none hover:bg-fill"
            value={workspaceId ?? ""}
            onChange={(event) => {
              const next = Number.parseInt(event.target.value, 10);
              if (Number.isFinite(next)) setWorkspaceId(next);
            }}
          >
            {workspaces.map((ws) => (
              <option key={ws.id} value={ws.id}>
                {ws.name}
              </option>
            ))}
          </select>
          <ChevronDown className="pointer-events-none absolute top-1/2 right-2 size-3.5 -translate-y-1/2 text-muted" />
        </div>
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
        {user?.role === "admin" ? (
          <Link
            href="/admin"
            className={cn(
              "flex h-[34px] items-center gap-2.5 rounded-lg px-2 text-[13.5px] text-ink-2 hover:bg-fill",
              adminActive && "bg-fill font-medium text-ink",
            )}
          >
            <Settings2 className="size-4 shrink-0" />
            后台管理
          </Link>
        ) : null}
      </nav>

      <div className="thin-scroll mt-2 min-h-0 flex-1 overflow-y-auto">
        <SessionGroup
          label="今天"
          sessions={today}
          activeId={activeId}
          renamingId={renamingId}
          renameValue={renameValue}
          menuSessionId={menuSessionId}
          onSelect={onSelect}
          onMenuToggle={setMenuSessionId}
          onBeginRename={beginRename}
          onRenameValueChange={setRenameValue}
          onCommitRename={commitRename}
          onCancelRename={() => setRenamingId(null)}
          onTogglePin={onTogglePin}
          onToggleArchive={onToggleArchive}
          onDelete={confirmDelete}
        />
        <SessionGroup
          label="更早"
          sessions={earlier}
          activeId={activeId}
          renamingId={renamingId}
          renameValue={renameValue}
          menuSessionId={menuSessionId}
          onSelect={onSelect}
          onMenuToggle={setMenuSessionId}
          onBeginRename={beginRename}
          onRenameValueChange={setRenameValue}
          onCommitRename={commitRename}
          onCancelRename={() => setRenamingId(null)}
          onTogglePin={onTogglePin}
          onToggleArchive={onToggleArchive}
          onDelete={confirmDelete}
        />

        {archived.length > 0 ? (
          <div className="mb-2">
            <button
              type="button"
              className="flex w-full items-center gap-1 px-2 pt-4 pb-1.5 text-xs text-muted hover:text-ink"
              onClick={() => setArchivedOpen((open) => !open)}
            >
              <Archive className="size-3" />
              已归档（{archived.length}）
              <ChevronDown className={cn("ml-auto size-3 transition-transform", archivedOpen && "rotate-180")} />
            </button>
            {archivedOpen ? (
              <div className="space-y-0.5">
                {archived.map((session) => (
                  <SessionRow
                    key={session.id}
                    session={session}
                    active={session.id === activeId}
                    renaming={renamingId === session.id}
                    renameValue={renameValue}
                    menuOpen={menuSessionId === session.id}
                    onSelect={onSelect}
                    onMenuToggle={setMenuSessionId}
                    onBeginRename={beginRename}
                    onRenameValueChange={setRenameValue}
                    onCommitRename={commitRename}
                    onCancelRename={() => setRenamingId(null)}
                    onTogglePin={onTogglePin}
                    onToggleArchive={onToggleArchive}
                    onDelete={confirmDelete}
                  />
                ))}
              </div>
            ) : null}
          </div>
        ) : null}
      </div>

      <div className="mt-auto border-t border-line pt-2">
        <div className="flex items-center gap-2 rounded-lg px-2 py-1.5">
          <span className="flex size-7 shrink-0 items-center justify-center rounded-full bg-fill text-ink-2">
            <UserRound className="size-3.5" />
          </span>
          <div className="min-w-0 flex-1">
            <p className="truncate text-[12.5px] font-medium text-ink">
              {user?.display_name ?? "云仓运营"}
            </p>
            <p className="truncate text-[11px] text-muted">
              {user ? ROLE_LABEL[user.role] : requireAuth ? "未登录" : "Mock 演示"}
            </p>
          </div>
          {user ? (
            <span className="shrink-0 rounded-md bg-fill px-1.5 py-0.5 text-[10px] text-ink-2">
              {ROLE_LABEL[user.role]}
            </span>
          ) : null}
        </div>
        <div className="mt-1 flex gap-1 px-1">
          <button
            type="button"
            className="flex h-7 flex-1 items-center justify-center rounded-md text-[11px] text-muted hover:bg-fill hover:text-ink"
            onClick={() => {
              void logout().then(() => router.replace("/login"));
            }}
          >
            切换账号
          </button>
          <button
            type="button"
            className="inline-flex size-7 items-center justify-center rounded-md text-muted hover:bg-fill hover:text-ink"
            aria-label="退出登录"
            onClick={() => void logout()}
          >
            <LogOut className="size-3.5" />
          </button>
        </div>
      </div>
    </div>
  );
}

function SessionGroup({
  label,
  sessions,
  activeId,
  renamingId,
  renameValue,
  menuSessionId,
  onSelect,
  onMenuToggle,
  onBeginRename,
  onRenameValueChange,
  onCommitRename,
  onCancelRename,
  onTogglePin,
  onToggleArchive,
  onDelete,
}: {
  label: string;
  sessions: Session[];
  activeId: string | null;
  renamingId: string | null;
  renameValue: string;
  menuSessionId: string | null;
  onSelect: (sessionId: string) => void;
  onMenuToggle: (sessionId: string | null) => void;
  onBeginRename: (session: Session) => void;
  onRenameValueChange: (value: string) => void;
  onCommitRename: () => void;
  onCancelRename: () => void;
  onTogglePin: (sessionId: string) => void;
  onToggleArchive: (sessionId: string) => void;
  onDelete: (sessionId: string) => void;
}) {
  if (sessions.length === 0) return null;
  return (
    <div className="mb-2">
      <p className="px-2 pt-4 pb-1.5 text-xs text-muted">{label}</p>
      <div className="space-y-0.5">
        {sessions.map((session) => (
          <SessionRow
            key={session.id}
            session={session}
            active={session.id === activeId}
            renaming={renamingId === session.id}
            renameValue={renameValue}
            menuOpen={menuSessionId === session.id}
            onSelect={onSelect}
            onMenuToggle={onMenuToggle}
            onBeginRename={onBeginRename}
            onRenameValueChange={onRenameValueChange}
            onCommitRename={onCommitRename}
            onCancelRename={onCancelRename}
            onTogglePin={onTogglePin}
            onToggleArchive={onToggleArchive}
            onDelete={onDelete}
          />
        ))}
      </div>
    </div>
  );
}

function SessionRow({
  session,
  active,
  renaming,
  renameValue,
  menuOpen,
  onSelect,
  onMenuToggle,
  onBeginRename,
  onRenameValueChange,
  onCommitRename,
  onCancelRename,
  onTogglePin,
  onToggleArchive,
  onDelete,
}: {
  session: Session;
  active: boolean;
  renaming: boolean;
  renameValue: string;
  menuOpen: boolean;
  onSelect: (sessionId: string) => void;
  onMenuToggle: (sessionId: string | null) => void;
  onBeginRename: (session: Session) => void;
  onRenameValueChange: (value: string) => void;
  onCommitRename: () => void;
  onCancelRename: () => void;
  onTogglePin: (sessionId: string) => void;
  onToggleArchive: (sessionId: string) => void;
  onDelete: (sessionId: string) => void;
}) {
  const menuRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!menuOpen) return;
    function onDocClick(event: MouseEvent) {
      if (!menuRef.current?.contains(event.target as Node)) onMenuToggle(null);
    }
    document.addEventListener("mousedown", onDocClick);
    return () => document.removeEventListener("mousedown", onDocClick);
  }, [menuOpen, onMenuToggle]);

  if (renaming) {
    return (
      <div className="rounded-lg bg-fill px-2 py-1.5">
        <input
          autoFocus
          className="h-7 w-full rounded-md border border-line-strong bg-canvas px-2 text-[13px] outline-none"
          value={renameValue}
          onChange={(event) => onRenameValueChange(event.target.value)}
          onBlur={onCommitRename}
          onKeyDown={(event) => {
            if (event.key === "Enter") onCommitRename();
            if (event.key === "Escape") onCancelRename();
          }}
        />
      </div>
    );
  }

  return (
    <div className="group relative" ref={menuRef}>
      <button
        type="button"
        onClick={() => onSelect(session.id)}
        className={cn(
          "w-full rounded-lg px-2.5 py-1.5 pr-8 text-left leading-[1.45] hover:bg-fill",
          active && "bg-fill",
        )}
      >
        <span className={cn("flex items-center gap-1 truncate text-[13px] text-ink-2", active && "font-medium text-ink")}>
          {session.isPinned ? <Pin className="size-3 shrink-0 text-muted" /> : null}
          <span className="truncate">{session.title}</span>
        </span>
        <small className="block truncate font-mono text-[11px] leading-[1.5] text-faint">
          {sessionSubtitle(session)}
        </small>
      </button>
      <button
        type="button"
        aria-label="更多操作"
        className={cn(
          "absolute top-1/2 right-1 inline-flex size-7 -translate-y-1/2 items-center justify-center rounded-md text-muted opacity-0 hover:bg-canvas hover:text-ink group-hover:opacity-100",
          menuOpen && "bg-canvas opacity-100",
        )}
        onClick={(event) => {
          event.stopPropagation();
          onMenuToggle(menuOpen ? null : session.id);
        }}
      >
        <MoreHorizontal className="size-3.5" />
      </button>
      {menuOpen ? (
        <div className="absolute top-8 right-1 z-20 w-36 overflow-hidden rounded-lg border border-line bg-canvas py-1 shadow-[var(--shadow-float)]">
          <MenuItem
            icon={<Pencil className="size-3.5" />}
            label="重命名"
            onClick={() => onBeginRename(session)}
          />
          <MenuItem
            icon={session.isPinned ? <PinOff className="size-3.5" /> : <Pin className="size-3.5" />}
            label={session.isPinned ? "取消置顶" : "置顶"}
            onClick={() => {
              onMenuToggle(null);
              onTogglePin(session.id);
            }}
          />
          <MenuItem
            icon={<Archive className="size-3.5" />}
            label={session.isArchived ? "取消归档" : "归档"}
            onClick={() => {
              onMenuToggle(null);
              onToggleArchive(session.id);
            }}
          />
          <MenuItem
            icon={<Trash2 className="size-3.5" />}
            label="删除"
            danger
            onClick={() => onDelete(session.id)}
          />
        </div>
      ) : null}
    </div>
  );
}

function MenuItem({
  icon,
  label,
  onClick,
  danger,
}: {
  icon: ReactNode;
  label: string;
  onClick: () => void;
  danger?: boolean;
}) {
  return (
    <button
      type="button"
      className={cn(
        "flex w-full items-center gap-2 px-2.5 py-1.5 text-left text-[12.5px] hover:bg-fill",
        danger ? "text-over" : "text-ink-2",
      )}
      onClick={onClick}
    >
      {icon}
      {label}
    </button>
  );
}
