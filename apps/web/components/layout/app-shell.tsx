"use client";

import { usePathname, useRouter } from "next/navigation";
import {
  Suspense,
  useEffect,
  useRef,
  useState,
  type CSSProperties,
  type PointerEvent as ReactPointerEvent,
  type ReactNode,
} from "react";
import { CanvasControls } from "@/components/layout/canvas-controls";
import { useAuth } from "@/components/providers/auth-provider";
import { useShellChrome } from "@/components/providers/shell-chrome";
import { useWorkbenchState } from "@/components/providers/workbench-state";
import { SessionSidebar } from "@/components/sidebar/session-sidebar";
import { Sheet } from "@/components/ui/sheet";
import {
  SIDEBAR_WIDTH_COLLAPSED,
  SIDEBAR_WIDTH_DEFAULT,
  SIDEBAR_WIDTH_MAX,
  SIDEBAR_WIDTH_MIN,
  SIDEBAR_WIDTH_STORAGE_KEY,
} from "@/lib/constants";
import { cn } from "@/lib/utils";

function clampSidebarWidth(width: number): number {
  return Math.min(SIDEBAR_WIDTH_MAX, Math.max(SIDEBAR_WIDTH_MIN, Math.round(width)));
}

function readStoredSidebarWidth(): number {
  if (typeof window === "undefined") return SIDEBAR_WIDTH_DEFAULT;
  const raw = window.localStorage.getItem(SIDEBAR_WIDTH_STORAGE_KEY);
  if (!raw) return SIDEBAR_WIDTH_DEFAULT;
  const parsed = Number.parseInt(raw, 10);
  return Number.isFinite(parsed) ? clampSidebarWidth(parsed) : SIDEBAR_WIDTH_DEFAULT;
}

function persistSidebarWidth(width: number) {
  window.localStorage.setItem(SIDEBAR_WIDTH_STORAGE_KEY, String(width));
}

export function AppShell({ children }: { children: ReactNode }) {
  const shell = useShellChrome();
  const desk = useWorkbenchState();
  const { user } = useAuth();
  const pathname = usePathname();
  const router = useRouter();
  const isAdmin = user?.role === "admin";
  const [sidebarWidth, setSidebarWidth] = useState(SIDEBAR_WIDTH_DEFAULT);
  const [resizing, setResizing] = useState(false);
  const [handleActive, setHandleActive] = useState(false);
  const dragRef = useRef<{ startX: number; startWidth: number } | null>(null);

  useEffect(() => {
    queueMicrotask(() => setSidebarWidth(readStoredSidebarWidth()));
  }, []);

  useEffect(() => {
    if (!resizing) return;

    function onPointerMove(event: PointerEvent) {
      const drag = dragRef.current;
      if (!drag) return;
      const next = clampSidebarWidth(drag.startWidth + (event.clientX - drag.startX));
      setSidebarWidth(next);
    }

    function onPointerUp() {
      const drag = dragRef.current;
      dragRef.current = null;
      setResizing(false);
      setHandleActive(false);
      if (!drag) return;
      setSidebarWidth((current) => {
        const clamped = clampSidebarWidth(current);
        persistSidebarWidth(clamped);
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

  if (pathname.startsWith("/login")) {
    return <div className="h-full min-h-0 overflow-hidden bg-white">{children}</div>;
  }

  function openDesk() {
    if (pathname !== "/") router.push("/");
  }

  function newChat() {
    desk.newChat();
    shell.setInspectorOpen(false);
    shell.setMobileNavOpen(false);
    openDesk();
  }

  function selectSession(sessionId: string) {
    desk.selectSession(sessionId);
    shell.setMobileNavOpen(false);
    openDesk();
  }

  function onResizePointerDown(event: ReactPointerEvent<HTMLDivElement>) {
    if (event.button !== 0 || shell.sidebarCollapsed) return;
    event.preventDefault();
    dragRef.current = { startX: event.clientX, startWidth: sidebarWidth };
    setResizing(true);
    setHandleActive(true);
  }

  function onResizeDoubleClick() {
    const next = clampSidebarWidth(SIDEBAR_WIDTH_DEFAULT);
    setSidebarWidth(next);
    persistSidebarWidth(next);
  }

  const expandedWidth = shell.sidebarCollapsed ? SIDEBAR_WIDTH_COLLAPSED : sidebarWidth;
  const asideStyle = {
    ["--sidebar-width" as string]: `${expandedWidth}px`,
  } as CSSProperties;

  const sidebarProps = {
    sessions: desk.sessions,
    groups: desk.groups,
    threadsError: desk.threadsError,
    activeId: pathname === "/" ? desk.activeId : null,
    onNewChat: newChat,
    onSelect: selectSession,
    onDelete: (id: string) => void desk.deleteSession(id),
    onBatchDelete: (ids: string[]) => desk.deleteSessions(ids),
    onRename: (id: string, title: string) => void desk.renameSession(id, title),
    onTogglePin: (id: string) => void desk.togglePinSession(id),
    onToggleArchive: (id: string) => void desk.toggleArchiveSession(id),
    onCreateGroup: (name: string) => desk.createSessionGroup(name),
    onRenameGroup: (groupId: number, name: string) => desk.renameSessionGroup(groupId, name),
    onDeleteGroup: (groupId: number) => desk.removeSessionGroup(groupId),
    onMoveToGroup: (id: string, groupId: number | null) => void desk.moveSessionToGroup(id, groupId),
  };

  const sidebarFallback = (
    <div className="flex h-full items-center justify-center text-[12px] text-muted">加载侧栏…</div>
  );

  return (
    <div className={cn("flex h-full min-h-0 overflow-hidden bg-white", resizing && "select-none")}>
      <aside
        className={cn(
          "relative hidden h-full shrink-0 overflow-hidden border-r border-line bg-surface lg:block",
          !resizing && "transition-[width] duration-200",
          "w-[var(--sidebar-width)]",
        )}
        style={asideStyle}
      >
        <Suspense fallback={sidebarFallback}>
          <SessionSidebar
            {...sidebarProps}
            collapsed={shell.sidebarCollapsed}
            onToggle={shell.toggleSidebar}
          />
        </Suspense>
        {!shell.sidebarCollapsed ? (
          <div
            role="separator"
            aria-orientation="vertical"
            aria-label="调节侧栏宽度"
            title="拖动调整宽度，双击恢复默认"
            className="absolute inset-y-0 right-0 z-10 w-2 cursor-col-resize touch-none"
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
                "pointer-events-none absolute inset-y-0 right-0 w-0.5 transition-colors duration-150",
                handleActive || resizing
                  ? "bg-[color-mix(in_srgb,var(--accent)_45%,var(--line-strong))]"
                  : "bg-transparent",
              )}
            />
          </div>
        ) : null}
      </aside>
      <div className="flex h-full min-h-0 min-w-0 flex-1 flex-col overflow-hidden bg-canvas">
        {!pathname.startsWith("/admin") ? (
          <CanvasControls showTrace={pathname === "/"} />
        ) : null}
        <div className="flex min-h-0 flex-1 flex-col overflow-hidden">{children}</div>
      </div>
      <Sheet
        open={shell.mobileNavOpen}
        onOpenChange={shell.setMobileNavOpen}
        title={isAdmin ? "后台" : "会话"}
      >
        <Suspense fallback={sidebarFallback}>
          <SessionSidebar
            {...sidebarProps}
            collapsed={false}
            onToggle={() => shell.setMobileNavOpen(false)}
          />
        </Suspense>
      </Sheet>
    </div>
  );
}
