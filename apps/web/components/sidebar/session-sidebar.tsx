"use client";

import Link from "next/link";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import {
  Archive,
  BarChart3,
  BookMarked,
  ChartNoAxesColumn,
  Check,
  ChevronDown,
  Database,
  Folder,
  FolderGit2,
  FolderInput,
  ListChecks,
  LogOut,
  MoreHorizontal,
  PanelLeftClose,
  PanelLeftOpen,
  Pencil,
  Pin,
  PinOff,
  Plus,
  ScrollText,
  Settings2,
  ShieldCheck,
  SquarePen,
  Trash2,
  Users,
  UserRound,
  Workflow,
  X,
} from "lucide-react";
import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { useActionDialog } from "@/components/ui/action-dialog";
import { cn } from "@/lib/utils";
import { BrandMark } from "@/components/layout/brand-mark";
import { useAuth } from "@/components/providers/auth-provider";
import { ROLE_LABEL } from "@/lib/auth";
import { MAX_SESSION_GROUPS_PER_WORKSPACE } from "@/lib/constants";
import { SCENARIOS } from "@/lib/mock/scenarios";
import type { Session, SessionGroupOut } from "@/lib/types";

const ADMIN_TABS = [
  { id: "users", label: "账号权限", href: "/admin?tab=users", icon: Users },
  { id: "workspaces", label: "工作区", href: "/admin?tab=workspaces", icon: Workflow },
  { id: "datasources", label: "数据源与护栏", href: "/admin?tab=datasources", icon: ShieldCheck },
  { id: "repos", label: "代码仓库", href: "/admin?tab=repos", icon: FolderGit2 },
  { id: "sql-audit", label: "SQL 审计", href: "/admin?tab=sql-audit", icon: ScrollText },
  { id: "kb", label: "知识库", href: "/admin?tab=kb", icon: Database },
  { id: "analytics", label: "高频统计", href: "/admin?tab=analytics", icon: BarChart3 },
  { id: "cases", label: "案例管理", href: "/admin?tab=cases", icon: BookMarked },
  { id: "settings", label: "模型与策略", href: "/admin?tab=settings", icon: Settings2 },
] as const;

/** 单次批量删除最多勾选的会话数。 */
const MAX_BATCH_SELECT = 100;

const ORDER_NO_RE = /(CB\d{12}|SKU-WH-\d+|YT\d+|YW\d+)/;

function extractOrderNo(...texts: Array<string | null | undefined>): string | null {
  for (const text of texts) {
    if (!text) continue;
    const match = text.match(ORDER_NO_RE);
    if (match?.[1]) return match[1];
  }
  return null;
}

/** 无内容时返回 null（不渲染副标题）；有内容时返回「单号 · 摘要」或纯摘要。 */
export function sessionSubtitle(session: Session): string | null {
  const preview =
    session.lastMessagePreview?.trim() ||
    [...session.messages]
      .reverse()
      .find((message) => message.content.trim())
      ?.content.trim()
      .replace(/\s+/g, " ")
      .slice(0, 48) ||
    "";

  if (!preview) return null;

  const scenario = SCENARIOS.find((item) => item.id === session.scenarioId);
  const orderNo = extractOrderNo(session.title, preview, scenario?.orderLabel);
  if (!orderNo) return preview;
  if (preview === orderNo || preview.startsWith(`${orderNo} · `) || preview.startsWith(`${orderNo}·`)) {
    return preview;
  }
  return `${orderNo} · ${preview}`;
}

function byUpdatedDesc(a: Session, b: Session): number {
  return b.updatedAt - a.updatedAt;
}

export function SessionSidebar({
  sessions,
  groups,
  threadsError,
  activeId,
  collapsed,
  onToggle,
  onNewChat,
  onSelect,
  onDelete,
  onRename,
  onTogglePin,
  onToggleArchive,
  onCreateGroup,
  onRenameGroup,
  onDeleteGroup,
  onMoveToGroup,
  onBatchDelete,
}: {
  sessions: Session[];
  groups: SessionGroupOut[];
  threadsError?: string | null;
  activeId: string | null;
  collapsed?: boolean;
  onToggle?: () => void;
  onNewChat: () => void;
  onSelect: (sessionId: string) => void;
  onDelete: (sessionId: string) => void;
  onRename: (sessionId: string, title: string) => void;
  onTogglePin: (sessionId: string) => void;
  onToggleArchive: (sessionId: string) => void;
  onCreateGroup: (name: string) => Promise<boolean>;
  onRenameGroup: (groupId: number, name: string) => Promise<boolean>;
  onDeleteGroup: (groupId: number) => Promise<boolean>;
  onMoveToGroup: (sessionId: string, groupId: number | null) => void;
  onBatchDelete?: (sessionIds: string[]) => Promise<boolean>;
}) {
  const pathname = usePathname();
  const searchParams = useSearchParams();
  const router = useRouter();
  const dialog = useActionDialog();
  const { user, workspaces, workspaceId, setWorkspaceId, logout, requireAuth } = useAuth();
  const evalsActive = pathname.startsWith("/evals");
  const casesActive = pathname.startsWith("/cases");
  const adminActive = pathname.startsWith("/admin");
  const adminTab = searchParams.get("tab") ?? "users";
  const isAdmin = user?.role === "admin";
  const [archivedOpen, setArchivedOpen] = useState(false);
  const [openGroupIds, setOpenGroupIds] = useState<Record<number, boolean>>({});
  const [menuSessionId, setMenuSessionId] = useState<string | null>(null);
  const [moveMenuSessionId, setMoveMenuSessionId] = useState<string | null>(null);
  const [groupMenuId, setGroupMenuId] = useState<number | null>(null);
  const [renamingId, setRenamingId] = useState<string | null>(null);
  const [renameValue, setRenameValue] = useState("");
  const [creatingGroup, setCreatingGroup] = useState(false);
  const [newGroupName, setNewGroupName] = useState("");
  const [creatingGroupSubmitting, setCreatingGroupSubmitting] = useState(false);
  const [renamingGroupId, setRenamingGroupId] = useState<number | null>(null);
  const [renameGroupValue, setRenameGroupValue] = useState("");
  const [renamingGroupSubmitting, setRenamingGroupSubmitting] = useState(false);
  const [batchMode, setBatchMode] = useState(false);
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [batchDeleting, setBatchDeleting] = useState(false);
  const batchDeletingRef = useRef(false);
  const [prevWorkspaceId, setPrevWorkspaceId] = useState(workspaceId);
  const [prevCollapsed, setPrevCollapsed] = useState(Boolean(collapsed));
  const [prevSessions, setPrevSessions] = useState(sessions);

  // 切换工作区或收起侧栏时退出批量模式；会话列表变化时剔除已不存在的勾选项。
  if (prevWorkspaceId !== workspaceId || prevCollapsed !== Boolean(collapsed)) {
    const shouldExit = prevWorkspaceId !== workspaceId || Boolean(collapsed);
    setPrevWorkspaceId(workspaceId);
    setPrevCollapsed(Boolean(collapsed));
    if (shouldExit && (batchMode || selectedIds.length > 0)) {
      setBatchMode(false);
      setSelectedIds([]);
    }
  }
  if (prevSessions !== sessions) {
    setPrevSessions(sessions);
    if (sessions.length === 0 && batchMode) {
      setBatchMode(false);
      setSelectedIds([]);
    } else if (selectedIds.length > 0) {
      const existing = new Set(sessions.map((session) => session.id));
      const next = selectedIds.filter((id) => existing.has(id));
      if (next.length !== selectedIds.length) setSelectedIds(next);
    }
  }

  const pinned = useMemo(
    () => sessions.filter((session) => session.isPinned && !session.isArchived).sort(byUpdatedDesc),
    [sessions],
  );
  const archived = useMemo(
    () => sessions.filter((session) => session.isArchived).sort(byUpdatedDesc),
    [sessions],
  );
  const recent = useMemo(
    () =>
      sessions
        .filter(
          (session) =>
            !session.isArchived && !session.isPinned && (session.groupId == null || session.groupId === undefined),
        )
        .sort(byUpdatedDesc),
    [sessions],
  );
  const sessionsByGroup = useMemo(() => {
    const map = new Map<number, Session[]>();
    for (const group of groups) map.set(group.id, []);
    for (const session of sessions) {
      if (session.isArchived || session.isPinned || session.groupId == null) continue;
      const bucket = map.get(session.groupId);
      if (bucket) bucket.push(session);
    }
    for (const list of map.values()) list.sort(byUpdatedDesc);
    return map;
  }, [groups, sessions]);

  const atGroupLimit = groups.length >= MAX_SESSION_GROUPS_PER_WORKSPACE;

  /** 批量「全选」范围：置顶 + 已展开分组 + 最近 + 已展开的归档，按界面顺序截取前 100 条。 */
  const visibleSessionIds = useMemo(() => {
    const ids: string[] = pinned.map((session) => session.id);
    for (const group of groups) {
      if (!(openGroupIds[group.id] ?? true)) continue;
      for (const session of sessionsByGroup.get(group.id) ?? []) ids.push(session.id);
    }
    for (const session of recent) ids.push(session.id);
    if (archivedOpen) for (const session of archived) ids.push(session.id);
    return ids.slice(0, MAX_BATCH_SELECT);
  }, [pinned, groups, openGroupIds, sessionsByGroup, recent, archivedOpen, archived]);

  const selectedSet = useMemo(() => new Set(selectedIds), [selectedIds]);
  const allVisibleSelected =
    visibleSessionIds.length > 0 && visibleSessionIds.every((id) => selectedSet.has(id));
  const canBatchManage = !isAdmin && !collapsed && sessions.length > 0 && Boolean(onBatchDelete);
  const showBatchBar = batchMode && !isAdmin && Boolean(onBatchDelete);

  function enterBatchMode() {
    setMenuSessionId(null);
    setMoveMenuSessionId(null);
    setGroupMenuId(null);
    setRenamingId(null);
    setRenameValue("");
    if (!renamingGroupSubmitting) {
      setRenamingGroupId(null);
      setRenameGroupValue("");
    }
    if (!creatingGroupSubmitting) {
      setCreatingGroup(false);
      setNewGroupName("");
    }
    setSelectedIds([]);
    setBatchMode(true);
  }

  function exitBatchMode() {
    if (batchDeletingRef.current) return;
    setBatchMode(false);
    setSelectedIds([]);
  }

  function toggleSelect(sessionId: string) {
    if (batchDeletingRef.current) return;
    setSelectedIds((prev) => {
      if (prev.includes(sessionId)) return prev.filter((id) => id !== sessionId);
      if (prev.length >= MAX_BATCH_SELECT) return prev;
      return [...prev, sessionId];
    });
  }

  function toggleSelectAll() {
    if (batchDeletingRef.current) return;
    setSelectedIds(allVisibleSelected ? [] : visibleSessionIds);
  }

  async function confirmBatchDelete() {
    if (!onBatchDelete || batchDeletingRef.current || selectedIds.length === 0) return;
    const ids = selectedIds.slice(0, MAX_BATCH_SELECT);
    const ok = await dialog.confirm({
      title: "批量删除会话",
      description: `确认删除选中的 ${ids.length} 个会话？删除后不可恢复。`,
      confirmText: "删除",
      destructive: true,
    });
    if (!ok) return;
    batchDeletingRef.current = true;
    setBatchDeleting(true);
    try {
      const ok = await onBatchDelete(ids);
      if (ok) {
        setBatchMode(false);
        setSelectedIds([]);
      }
    } finally {
      batchDeletingRef.current = false;
      setBatchDeleting(false);
    }
  }

  function beginRename(session: Session) {
    setMenuSessionId(null);
    setMoveMenuSessionId(null);
    setRenamingId(session.id);
    setRenameValue(session.title);
  }

  function commitRename() {
    if (!renamingId) return;
    onRename(renamingId, renameValue);
    setRenamingId(null);
    setRenameValue("");
  }

  async function confirmDelete(sessionId: string) {
    setMenuSessionId(null);
    setMoveMenuSessionId(null);
    const ok = await dialog.confirm({
      title: "删除会话",
      description: "确认删除该会话？删除后不可恢复。",
      confirmText: "删除",
      destructive: true,
    });
    if (ok) {
      onDelete(sessionId);
    }
  }

  async function handleCreateGroup() {
    if (creatingGroupSubmitting) return;
    setCreatingGroupSubmitting(true);
    try {
      const ok = await onCreateGroup(newGroupName);
      if (ok) {
        setCreatingGroup(false);
        setNewGroupName("");
      }
    } finally {
      setCreatingGroupSubmitting(false);
    }
  }

  function cancelCreateGroup() {
    if (creatingGroupSubmitting) return;
    setCreatingGroup(false);
    setNewGroupName("");
  }

  async function commitGroupRename() {
    if (renamingGroupId == null || renamingGroupSubmitting) return;
    setRenamingGroupSubmitting(true);
    try {
      const ok = await onRenameGroup(renamingGroupId, renameGroupValue);
      if (ok) {
        setRenamingGroupId(null);
        setRenameGroupValue("");
      }
    } finally {
      setRenamingGroupSubmitting(false);
    }
  }

  function cancelGroupRename() {
    if (renamingGroupSubmitting) return;
    setRenamingGroupId(null);
    setRenameGroupValue("");
  }

  async function confirmDeleteGroup(group: SessionGroupOut) {
    setGroupMenuId(null);
    const ok = await dialog.confirm({
      title: "删除分组",
      description: `删除分组「${group.name}」后，组内会话会回到「最近」，会话本身不会被删除。确认删除？`,
      confirmText: "删除",
      destructive: true,
    });
    if (ok) {
      await onDeleteGroup(group.id);
    }
  }

  async function handleLogout() {
    await logout();
    router.replace("/login");
  }

  if (collapsed) {
    return (
      <div className="flex h-full flex-col items-center bg-surface px-2 py-2.5">
        <button
          type="button"
          aria-label="展开侧栏"
          className="inline-flex size-9 items-center justify-center rounded-lg text-ink-2 hover:bg-fill"
          onClick={onToggle}
        >
          <PanelLeftOpen className="size-4" />
        </button>
        {isAdmin ? (
          <>
            {ADMIN_TABS.map((item) => {
              const Icon = item.icon;
              const activeTab = adminActive && adminTab === item.id;
              return (
                <Link
                  key={item.id}
                  href={item.href}
                  aria-label={item.label}
                  className={cn(
                    "mt-1 inline-flex size-9 items-center justify-center rounded-lg text-ink-2 hover:bg-fill",
                    activeTab && "bg-fill text-ink",
                  )}
                >
                  <Icon className="size-4" />
                </Link>
              );
            })}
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
          </>
        ) : (
          <>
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
            <Link
              href="/cases"
              aria-label="案例库"
              className={cn(
                "mt-1 inline-flex size-9 items-center justify-center rounded-lg text-ink-2 hover:bg-fill",
                casesActive && "bg-fill text-ink",
              )}
            >
              <BookMarked className="size-4" />
            </Link>
          </>
        )}
        <div className="mt-auto pb-1">
          <span className="flex size-8 items-center justify-center rounded-full bg-fill text-ink-2">
            <UserRound className="size-4" />
          </span>
        </div>
      </div>
    );
  }

  const rowProps = {
    renamingId,
    renameValue,
    menuSessionId,
    moveMenuSessionId,
    groups,
    onSelect,
    onMenuToggle: (id: string | null) => {
      setMenuSessionId(id);
      if (!id) setMoveMenuSessionId(null);
    },
    onMoveMenuToggle: setMoveMenuSessionId,
    onBeginRename: beginRename,
    onRenameValueChange: setRenameValue,
    onCommitRename: commitRename,
    onCancelRename: () => setRenamingId(null),
    onTogglePin,
    onToggleArchive,
    onDelete: confirmDelete,
    onMoveToGroup: (sessionId: string, groupId: number | null) => {
      setMenuSessionId(null);
      setMoveMenuSessionId(null);
      onMoveToGroup(sessionId, groupId);
    },
    batchMode: showBatchBar,
    selectedIds: selectedSet,
    onToggleSelect: toggleSelect,
  };

  return (
    <div className="flex h-full min-h-0 flex-col gap-1 bg-surface p-3">
      <div className="mb-2 flex h-10 items-center gap-2.5 px-1">
        <BrandMark />
        <span className="min-w-0 flex-1 truncate text-sm font-semibold">WMS-Copilot</span>
        <button
          type="button"
          aria-label="收起侧栏"
          className="inline-flex size-8 items-center justify-center rounded-lg text-ink-2 hover:bg-fill"
          onClick={onToggle}
        >
          <PanelLeftClose className="size-4" />
        </button>
      </div>

      {!isAdmin ? (
        <div className="mb-1.5 px-1">
          <label className="sr-only" htmlFor="workspace-switcher">
            工作区
          </label>
          <div className="relative">
            <select
              id="workspace-switcher"
              className="h-9 w-full appearance-none rounded-lg border border-line bg-canvas py-1 pr-7 pl-2.5 text-[12px] text-ink outline-none hover:bg-fill"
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
      ) : null}

      {isAdmin ? (
        <nav className="space-y-1">
          {ADMIN_TABS.map((item) => {
            const Icon = item.icon;
            const activeTab = adminActive && adminTab === item.id;
            return (
              <Link
                key={item.id}
                href={item.href}
                className={cn(
                  "flex h-[38px] items-center gap-2.5 rounded-lg px-2.5 text-[14px] text-ink-2 hover:bg-fill",
                  activeTab && "border border-line bg-fill font-medium text-ink",
                )}
              >
                <Icon className="size-4 shrink-0" />
                {item.label}
              </Link>
            );
          })}
          <Link
            href="/evals"
            className={cn(
              "flex h-[38px] items-center gap-2.5 rounded-lg px-2.5 text-[14px] text-ink-2 hover:bg-fill",
              evalsActive && "border border-line bg-fill font-medium text-ink",
            )}
          >
            <ChartNoAxesColumn className="size-4 shrink-0" />
            评测看板
          </Link>
        </nav>
      ) : (
        <>
          <nav className="space-y-1">
            <button
              type="button"
              onClick={onNewChat}
              className="flex h-[38px] w-full items-center gap-2.5 rounded-lg px-2.5 text-[14px] text-ink-2 hover:bg-fill"
            >
              <SquarePen className="size-4 shrink-0" />
              开启新对话
            </button>
            <Link
              href="/evals"
              className={cn(
                "flex h-[38px] items-center gap-2.5 rounded-lg px-2.5 text-[14px] text-ink-2 hover:bg-fill",
                evalsActive && "border border-line bg-fill font-medium text-ink",
              )}
            >
              <ChartNoAxesColumn className="size-4 shrink-0" />
              评测看板
            </Link>
            <Link
              href="/cases"
              className={cn(
                "flex h-[38px] items-center gap-2.5 rounded-lg px-2.5 text-[14px] text-ink-2 hover:bg-fill",
                casesActive && "border border-line bg-fill font-medium text-ink",
              )}
            >
              <BookMarked className="size-4 shrink-0" />
              案例库
            </Link>
          </nav>

          <div className="thin-scroll mt-2.5 min-h-0 flex-1 overflow-y-auto">
            {showBatchBar ? (
              <div className="sticky top-0 z-10 bg-surface pb-1">
                <div className="flex h-9 items-center gap-0.5 rounded-lg border border-line bg-canvas px-1">
                  <button
                    type="button"
                    disabled={batchDeleting || visibleSessionIds.length === 0}
                    className="inline-flex h-7 shrink-0 items-center rounded-md px-1.5 text-[12px] text-ink-2 hover:bg-fill hover:text-ink disabled:cursor-not-allowed disabled:opacity-40"
                    title={`范围为当前展开可见的会话，最多 ${MAX_BATCH_SELECT} 条`}
                    onClick={toggleSelectAll}
                  >
                    {allVisibleSelected ? "取消全选" : "全选"}
                  </button>
                  <span className="min-w-0 flex-1 truncate px-1 text-[12px] text-muted">
                    已选 {selectedIds.length}
                    {selectedIds.length >= MAX_BATCH_SELECT ? "（已达上限）" : ""}
                  </span>
                  <button
                    type="button"
                    disabled={batchDeleting || selectedIds.length === 0}
                    className="inline-flex h-7 shrink-0 items-center rounded-md px-1.5 text-[12px] text-over hover:bg-fill disabled:cursor-not-allowed disabled:opacity-40"
                    onClick={() => void confirmBatchDelete()}
                  >
                    {batchDeleting ? "删除中" : `删除(${selectedIds.length})`}
                  </button>
                  <button
                    type="button"
                    disabled={batchDeleting}
                    className="inline-flex h-7 shrink-0 items-center rounded-md px-1.5 text-[12px] text-ink-2 hover:bg-fill hover:text-ink disabled:cursor-not-allowed disabled:opacity-40"
                    onClick={exitBatchMode}
                  >
                    取消
                  </button>
                </div>
              </div>
            ) : canBatchManage ? (
              <div className="flex justify-end px-1">
                <button
                  type="button"
                  className="inline-flex h-7 items-center gap-1.5 rounded-md px-2 text-[12px] text-muted hover:bg-fill hover:text-ink"
                  onClick={enterBatchMode}
                >
                  <ListChecks className="size-3.5" />
                  批量管理
                </button>
              </div>
            ) : null}

            <SessionSection label="置顶" sessions={pinned} activeId={activeId} {...rowProps} />

            <div className="mb-2.5">
              <div className="flex items-center gap-1 px-2.5 pt-4 pb-1.5">
                <p className="text-[12px] text-muted">分组</p>
                <button
                  type="button"
                  aria-label={atGroupLimit ? `已达上限 ${MAX_SESSION_GROUPS_PER_WORKSPACE} 个` : "新建分组"}
                  title={
                    atGroupLimit
                      ? `每个工作区最多 ${MAX_SESSION_GROUPS_PER_WORKSPACE} 个分组`
                      : "新建分组"
                  }
                  disabled={atGroupLimit || creatingGroup || showBatchBar}
                  className={cn(
                    "ml-auto inline-flex size-5 items-center justify-center rounded text-muted hover:bg-fill hover:text-ink",
                    (atGroupLimit || creatingGroup || showBatchBar) &&
                      "cursor-not-allowed opacity-40 hover:bg-transparent hover:text-muted",
                  )}
                  onClick={() => {
                    setCreatingGroup(true);
                    setNewGroupName("");
                    setGroupMenuId(null);
                  }}
                >
                  <Plus className="size-3.5" />
                </button>
              </div>

              {creatingGroup ? (
                <div className="mb-1 rounded-lg border border-line bg-fill px-2.5 py-2">
                  <div className="flex items-center gap-1">
                    <input
                      autoFocus
                      maxLength={20}
                      placeholder="分组名称（1～20 字）"
                      disabled={creatingGroupSubmitting}
                      className="h-8 min-w-0 flex-1 rounded-md border border-line-strong bg-canvas px-2 text-[13px] outline-none disabled:opacity-60"
                      value={newGroupName}
                      onChange={(event) => setNewGroupName(event.target.value)}
                      onBlur={() => {
                        if (!newGroupName.trim() && !creatingGroupSubmitting) {
                          cancelCreateGroup();
                        }
                      }}
                      onKeyDown={(event) => {
                        if (event.key === "Enter" && !event.nativeEvent.isComposing) {
                          void handleCreateGroup();
                        }
                        if (event.key === "Escape") {
                          cancelCreateGroup();
                        }
                      }}
                    />
                    <InlineEditActions
                      confirmLabel="保存分组"
                      cancelLabel="取消新建"
                      disabled={creatingGroupSubmitting}
                      onConfirm={() => void handleCreateGroup()}
                      onCancel={cancelCreateGroup}
                    />
                  </div>
                </div>
              ) : null}

              {groups.length === 0 && !creatingGroup ? (
                <p className="px-2.5 pb-1 text-[12px] text-faint">暂无分组</p>
              ) : null}

              <div className="space-y-1">
                {groups.map((group) => {
                  const open = openGroupIds[group.id] ?? true;
                  const groupSessions = sessionsByGroup.get(group.id) ?? [];
                  return (
                    <div key={group.id} className="group/folder">
                      {renamingGroupId === group.id ? (
                        <div className="rounded-lg border border-line bg-fill px-2.5 py-2">
                          <div className="flex items-center gap-1">
                            <input
                              autoFocus
                              maxLength={20}
                              disabled={renamingGroupSubmitting}
                              className="h-8 min-w-0 flex-1 rounded-md border border-line-strong bg-canvas px-2 text-[13px] outline-none disabled:opacity-60"
                              value={renameGroupValue}
                              onChange={(event) => setRenameGroupValue(event.target.value)}
                              onBlur={() => {
                                if (!renamingGroupSubmitting) void commitGroupRename();
                              }}
                              onKeyDown={(event) => {
                                if (event.key === "Enter" && !event.nativeEvent.isComposing) {
                                  void commitGroupRename();
                                }
                                if (event.key === "Escape") {
                                  cancelGroupRename();
                                }
                              }}
                            />
                            <InlineEditActions
                              confirmLabel="保存分组"
                              cancelLabel="取消重命名"
                              disabled={renamingGroupSubmitting}
                              onConfirm={() => void commitGroupRename()}
                              onCancel={cancelGroupRename}
                            />
                          </div>
                        </div>
                      ) : (
                        <div className="relative">
                          <button
                            type="button"
                            className="flex h-8 w-full items-center gap-1.5 rounded-lg px-2.5 text-left text-[13px] text-ink-2 hover:bg-fill"
                            onClick={() =>
                              setOpenGroupIds((prev) => ({ ...prev, [group.id]: !open }))
                            }
                          >
                            <ChevronDown
                              className={cn(
                                "size-3 shrink-0 text-muted transition-transform",
                                !open && "-rotate-90",
                              )}
                            />
                            <Folder className="size-3.5 shrink-0 text-muted" />
                            <span className="min-w-0 flex-1 truncate">{group.name}</span>
                            <span
                              className={cn(
                                "text-[11px] text-faint transition-opacity",
                                !showBatchBar && "group-hover/folder:opacity-0",
                                groupMenuId === group.id && "opacity-0",
                              )}
                            >
                              {groupSessions.length}
                            </span>
                          </button>
                          {showBatchBar ? null : (
                            <button
                              type="button"
                              aria-label="分组操作"
                              className={cn(
                                "absolute top-1/2 right-1 inline-flex size-6 -translate-y-1/2 items-center justify-center rounded-md text-muted opacity-0 hover:bg-canvas hover:text-ink group-hover/folder:opacity-100",
                                groupMenuId === group.id && "bg-canvas opacity-100",
                              )}
                              onClick={(event) => {
                                event.stopPropagation();
                                setGroupMenuId(groupMenuId === group.id ? null : group.id);
                                setMenuSessionId(null);
                              }}
                            >
                              <MoreHorizontal className="size-3.5" />
                            </button>
                          )}
                          {groupMenuId === group.id && !showBatchBar ? (
                            <GroupMenu
                              onClose={() => setGroupMenuId(null)}
                              onRename={() => {
                                setGroupMenuId(null);
                                setRenamingGroupId(group.id);
                                setRenameGroupValue(group.name);
                              }}
                              onDelete={() => void confirmDeleteGroup(group)}
                            />
                          ) : null}
                        </div>
                      )}
                      {open ? (
                        <div className="mt-0.5 space-y-1 pl-2">
                          {groupSessions.map((session) => (
                            <SessionRow
                              key={session.id}
                              session={session}
                              active={session.id === activeId}
                              renaming={renamingId === session.id}
                              renameValue={renameValue}
                              menuOpen={menuSessionId === session.id}
                              moveMenuOpen={moveMenuSessionId === session.id}
                              groups={groups}
                              onSelect={onSelect}
                              onMenuToggle={rowProps.onMenuToggle}
                              onMoveMenuToggle={setMoveMenuSessionId}
                              onBeginRename={beginRename}
                              onRenameValueChange={setRenameValue}
                              onCommitRename={commitRename}
                              onCancelRename={() => setRenamingId(null)}
                              onTogglePin={onTogglePin}
                              onToggleArchive={onToggleArchive}
                              onDelete={confirmDelete}
                              onMoveToGroup={rowProps.onMoveToGroup}
                              batchMode={showBatchBar}
                              selected={selectedSet.has(session.id)}
                              onToggleSelect={toggleSelect}
                            />
                          ))}
                        </div>
                      ) : null}
                    </div>
                  );
                })}
              </div>
            </div>

            <SessionSection label="最近" sessions={recent} activeId={activeId} {...rowProps} />

            {archived.length > 0 ? (
              <div className="mb-2">
                <button
                  type="button"
                  className="flex w-full items-center gap-1 px-2.5 pt-4 pb-1.5 text-[12px] text-muted hover:text-ink"
                  onClick={() => setArchivedOpen((open) => !open)}
                >
                  <Archive className="size-3" />
                  已归档（{archived.length}）
                  <ChevronDown
                    className={cn("ml-auto size-3 transition-transform", archivedOpen && "rotate-180")}
                  />
                </button>
                {archivedOpen ? (
                  <div className="space-y-1">
                    {archived.map((session) => (
                      <SessionRow
                        key={session.id}
                        session={session}
                        active={session.id === activeId}
                        renaming={renamingId === session.id}
                        renameValue={renameValue}
                        menuOpen={menuSessionId === session.id}
                        moveMenuOpen={moveMenuSessionId === session.id}
                        groups={groups}
                        onSelect={onSelect}
                        onMenuToggle={rowProps.onMenuToggle}
                        onMoveMenuToggle={setMoveMenuSessionId}
                        onBeginRename={beginRename}
                        onRenameValueChange={setRenameValue}
                        onCommitRename={commitRename}
                        onCancelRename={() => setRenamingId(null)}
                        onTogglePin={onTogglePin}
                        onToggleArchive={onToggleArchive}
                        onDelete={confirmDelete}
                        onMoveToGroup={rowProps.onMoveToGroup}
                        batchMode={showBatchBar}
                        selected={selectedSet.has(session.id)}
                        onToggleSelect={toggleSelect}
                      />
                    ))}
                  </div>
                ) : null}
              </div>
            ) : null}
          </div>
        </>
      )}

      {isAdmin ? <div className="min-h-0 flex-1" /> : null}

      <div className="relative mt-auto border-t border-line pt-3">
        {threadsError ? (
          <div
            role="status"
            className="absolute right-0 bottom-full left-0 z-30 mb-2 rounded-lg border border-line bg-canvas px-2.5 py-2 text-[12px] leading-[1.45] text-ink-2 shadow-[var(--shadow-float)]"
          >
            {threadsError}
          </div>
        ) : null}
        <div className="flex items-center gap-2.5 rounded-lg border border-line bg-canvas px-2.5 py-2.5">
          <span className="flex size-9 shrink-0 items-center justify-center rounded-full bg-fill text-ink-2">
            <UserRound className="size-4" />
          </span>
          <div className="min-w-0 flex-1">
            <p className="truncate text-[14px] font-medium text-ink">
              {user?.display_name ?? "云仓运营"}
            </p>
            <p className="truncate text-[12px] text-muted">
              {user ? ROLE_LABEL[user.role] : requireAuth ? "未登录" : "Mock 演示"}
            </p>
          </div>
          {user ? (
            <span className="shrink-0 rounded-md border border-line bg-fill px-1.5 py-0.5 text-[11px] font-medium text-ink-2">
              {ROLE_LABEL[user.role]}
            </span>
          ) : null}
        </div>
        <div className="mt-2 flex gap-1 px-0.5">
          <button
            type="button"
            className="flex h-8 flex-1 items-center justify-center rounded-md text-[12px] text-muted hover:bg-fill hover:text-ink"
            onClick={() => {
              void handleLogout();
            }}
          >
            切换账号
          </button>
          <button
            type="button"
            className="inline-flex size-8 items-center justify-center rounded-md text-muted hover:bg-fill hover:text-ink"
            aria-label="退出登录"
            onClick={() => void handleLogout()}
          >
            <LogOut className="size-3.5" />
          </button>
        </div>
      </div>
    </div>
  );
}

function SessionSection({
  label,
  sessions,
  activeId,
  renamingId,
  renameValue,
  menuSessionId,
  moveMenuSessionId,
  groups,
  onSelect,
  onMenuToggle,
  onMoveMenuToggle,
  onBeginRename,
  onRenameValueChange,
  onCommitRename,
  onCancelRename,
  onTogglePin,
  onToggleArchive,
  onDelete,
  onMoveToGroup,
  batchMode,
  selectedIds,
  onToggleSelect,
}: {
  label: string;
  sessions: Session[];
  activeId: string | null;
  renamingId: string | null;
  renameValue: string;
  menuSessionId: string | null;
  moveMenuSessionId: string | null;
  groups: SessionGroupOut[];
  onSelect: (sessionId: string) => void;
  onMenuToggle: (sessionId: string | null) => void;
  onMoveMenuToggle: (sessionId: string | null) => void;
  onBeginRename: (session: Session) => void;
  onRenameValueChange: (value: string) => void;
  onCommitRename: () => void;
  onCancelRename: () => void;
  onTogglePin: (sessionId: string) => void;
  onToggleArchive: (sessionId: string) => void;
  onDelete: (sessionId: string) => void;
  onMoveToGroup: (sessionId: string, groupId: number | null) => void;
  batchMode: boolean;
  selectedIds: ReadonlySet<string>;
  onToggleSelect: (sessionId: string) => void;
}) {
  if (sessions.length === 0) return null;
  return (
    <div className="mb-2.5">
      <p className="px-2.5 pt-4 pb-1.5 text-[12px] text-muted">{label}</p>
      <div className="space-y-1">
        {sessions.map((session) => (
          <SessionRow
            key={session.id}
            session={session}
            active={session.id === activeId}
            renaming={renamingId === session.id}
            renameValue={renameValue}
            menuOpen={menuSessionId === session.id}
            moveMenuOpen={moveMenuSessionId === session.id}
            groups={groups}
            onSelect={onSelect}
            onMenuToggle={onMenuToggle}
            onMoveMenuToggle={onMoveMenuToggle}
            onBeginRename={onBeginRename}
            onRenameValueChange={onRenameValueChange}
            onCommitRename={onCommitRename}
            onCancelRename={onCancelRename}
            onTogglePin={onTogglePin}
            onToggleArchive={onToggleArchive}
            onDelete={onDelete}
            onMoveToGroup={onMoveToGroup}
            batchMode={batchMode}
            selected={selectedIds.has(session.id)}
            onToggleSelect={onToggleSelect}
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
  moveMenuOpen,
  groups,
  onSelect,
  onMenuToggle,
  onMoveMenuToggle,
  onBeginRename,
  onRenameValueChange,
  onCommitRename,
  onCancelRename,
  onTogglePin,
  onToggleArchive,
  onDelete,
  onMoveToGroup,
  batchMode = false,
  selected = false,
  onToggleSelect,
}: {
  session: Session;
  active: boolean;
  renaming: boolean;
  renameValue: string;
  menuOpen: boolean;
  moveMenuOpen: boolean;
  groups: SessionGroupOut[];
  onSelect: (sessionId: string) => void;
  onMenuToggle: (sessionId: string | null) => void;
  onMoveMenuToggle: (sessionId: string | null) => void;
  onBeginRename: (session: Session) => void;
  onRenameValueChange: (value: string) => void;
  onCommitRename: () => void;
  onCancelRename: () => void;
  onTogglePin: (sessionId: string) => void;
  onToggleArchive: (sessionId: string) => void;
  onDelete: (sessionId: string) => void;
  onMoveToGroup: (sessionId: string, groupId: number | null) => void;
  batchMode?: boolean;
  selected?: boolean;
  onToggleSelect?: (sessionId: string) => void;
}) {
  const menuRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!menuOpen || batchMode) return;
    function onDocClick(event: MouseEvent) {
      if (!menuRef.current?.contains(event.target as Node)) onMenuToggle(null);
    }
    document.addEventListener("mousedown", onDocClick);
    return () => document.removeEventListener("mousedown", onDocClick);
  }, [menuOpen, batchMode, onMenuToggle]);

  if (batchMode) {
    return (
      <button
        type="button"
        role="checkbox"
        aria-checked={selected}
        onClick={() => onToggleSelect?.(session.id)}
        className={cn(
          "flex w-full items-center gap-2 rounded-lg border border-transparent px-2.5 py-2 text-left leading-[1.45] hover:bg-fill",
          selected && "border-line bg-fill",
        )}
      >
        <span
          aria-hidden
          className={cn(
            "inline-flex size-3.5 shrink-0 items-center justify-center rounded-[4px] border border-line-strong bg-canvas text-canvas",
            selected && "border-ink bg-ink",
          )}
        >
          {selected ? <Check className="size-2.5" strokeWidth={3} /> : null}
        </span>
        <span
          className={cn(
            "flex min-w-0 flex-1 items-center gap-1 truncate text-[14px] text-ink-2",
            selected && "text-ink",
          )}
        >
          {session.isPinned ? <Pin className="size-3 shrink-0 text-muted" /> : null}
          <span className="truncate">{session.title}</span>
        </span>
      </button>
    );
  }

  if (renaming) {
    return (
      <div className="rounded-lg border border-line bg-fill px-2.5 py-2">
        <div className="flex items-center gap-1">
          <input
            autoFocus
            className="h-8 min-w-0 flex-1 rounded-md border border-line-strong bg-canvas px-2 text-[14px] outline-none"
            value={renameValue}
            onChange={(event) => onRenameValueChange(event.target.value)}
            onBlur={onCommitRename}
            onKeyDown={(event) => {
              if (event.key === "Enter" && !event.nativeEvent.isComposing) onCommitRename();
              if (event.key === "Escape") onCancelRename();
            }}
          />
          <InlineEditActions
            confirmLabel="保存会话名"
            cancelLabel="取消重命名"
            onConfirm={onCommitRename}
            onCancel={onCancelRename}
          />
        </div>
      </div>
    );
  }

  return (
    <div className="group relative" ref={menuRef}>
      <button
        type="button"
        onClick={() => onSelect(session.id)}
        className={cn(
          "w-full rounded-lg border border-transparent px-2.5 py-2 pr-8 text-left leading-[1.45] hover:bg-fill",
          active && "border-line bg-fill",
        )}
      >
        <span
          className={cn(
            "flex items-center gap-1 truncate text-[14px] text-ink-2",
            active && "font-medium text-ink",
          )}
        >
          {session.isPinned ? <Pin className="size-3 shrink-0 text-muted" /> : null}
          <span className="truncate">{session.title}</span>
        </span>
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
        <div className="absolute top-9 right-1 z-20 w-40 overflow-hidden rounded-lg border border-line bg-canvas py-1 shadow-[var(--shadow-float)]">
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
          <div>
            <button
              type="button"
              className="flex w-full items-center gap-2 px-2.5 py-1.5 text-left text-[12px] text-ink-2 hover:bg-fill"
              onClick={() => onMoveMenuToggle(moveMenuOpen ? null : session.id)}
            >
              <FolderInput className="size-3.5 shrink-0" />
              <span className="min-w-0 flex-1 truncate">移到分组</span>
              <ChevronDown
                className={cn(
                  "size-3 shrink-0 text-muted transition-transform",
                  !moveMenuOpen && "-rotate-90",
                )}
              />
            </button>
            {moveMenuOpen ? (
              <div className="border-t border-line py-1 pl-2">
                {groups.length === 0 ? (
                  <p className="px-2.5 py-1.5 text-[12px] leading-[1.45] text-muted">
                    暂无分组，请先点上方 + 新建
                  </p>
                ) : (
                  groups.map((group) => (
                    <MenuItem
                      key={group.id}
                      icon={<Folder className="size-3.5" />}
                      label={group.name}
                      onClick={() => onMoveToGroup(session.id, group.id)}
                    />
                  ))
                )}
                {session.groupId != null ? (
                  <MenuItem
                    icon={<FolderInput className="size-3.5" />}
                    label="移出分组"
                    onClick={() => onMoveToGroup(session.id, null)}
                  />
                ) : null}
              </div>
            ) : null}
          </div>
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

function GroupMenu({
  onClose,
  onRename,
  onDelete,
}: {
  onClose: () => void;
  onRename: () => void;
  onDelete: () => void;
}) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    function onDocClick(event: MouseEvent) {
      if (!ref.current?.contains(event.target as Node)) onClose();
    }
    document.addEventListener("mousedown", onDocClick);
    return () => document.removeEventListener("mousedown", onDocClick);
  }, [onClose]);

  return (
    <div
      ref={ref}
      className="absolute top-8 right-1 z-20 w-32 overflow-hidden rounded-lg border border-line bg-canvas py-1 shadow-[var(--shadow-float)]"
    >
      <MenuItem icon={<Pencil className="size-3.5" />} label="重命名" onClick={onRename} />
      <MenuItem icon={<Trash2 className="size-3.5" />} label="删除" danger onClick={onDelete} />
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
        "flex w-full items-center gap-2 px-2.5 py-1.5 text-left text-[12px] hover:bg-fill",
        danger ? "text-over" : "text-ink-2",
      )}
      onClick={onClick}
    >
      {icon}
      <span className="truncate">{label}</span>
    </button>
  );
}

function InlineEditActions({
  confirmLabel,
  cancelLabel,
  onConfirm,
  onCancel,
  disabled,
}: {
  confirmLabel: string;
  cancelLabel: string;
  onConfirm: () => void;
  onCancel: () => void;
  disabled?: boolean;
}) {
  return (
    <div className="flex shrink-0 items-center gap-0.5">
      <button
        type="button"
        aria-label={confirmLabel}
        disabled={disabled}
        className="inline-flex size-7 items-center justify-center rounded-md text-ink-2 hover:bg-canvas hover:text-ink disabled:cursor-not-allowed disabled:opacity-40"
        onMouseDown={(event) => event.preventDefault()}
        onClick={onConfirm}
      >
        <Check className="size-3.5" />
      </button>
      <button
        type="button"
        aria-label={cancelLabel}
        disabled={disabled}
        className="inline-flex size-7 items-center justify-center rounded-md text-ink-2 hover:bg-canvas hover:text-ink disabled:cursor-not-allowed disabled:opacity-40"
        onMouseDown={(event) => event.preventDefault()}
        onClick={onCancel}
      >
        <X className="size-3.5" />
      </button>
    </div>
  );
}
