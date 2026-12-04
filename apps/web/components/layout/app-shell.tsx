"use client";

import { usePathname, useRouter } from "next/navigation";
import type { ReactNode } from "react";
import { CanvasControls } from "@/components/layout/canvas-controls";
import { useShellChrome } from "@/components/providers/shell-chrome";
import { useWorkbenchState } from "@/components/providers/workbench-state";
import { SessionSidebar } from "@/components/sidebar/session-sidebar";
import { Sheet } from "@/components/ui/sheet";
import { cn } from "@/lib/utils";

export function AppShell({ children }: { children: ReactNode }) {
  const shell = useShellChrome();
  const desk = useWorkbenchState();
  const pathname = usePathname();
  const router = useRouter();

  if (pathname.startsWith("/login") || pathname.startsWith("/admin")) {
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

  const sidebar = (
    <SessionSidebar
      sessions={desk.sessions}
      activeId={pathname === "/" ? desk.activeId : null}
      collapsed={false}
      onToggle={() => shell.setMobileNavOpen(false)}
      onNewChat={newChat}
      onSelect={selectSession}
      onDelete={(id) => void desk.deleteSession(id)}
      onRename={(id, title) => void desk.renameSession(id, title)}
      onTogglePin={(id) => void desk.togglePinSession(id)}
      onToggleArchive={(id) => void desk.toggleArchiveSession(id)}
    />
  );

  return (
    <div className="flex h-full min-h-0 overflow-hidden bg-white">
      <aside
        className={cn(
          "hidden h-full shrink-0 overflow-hidden border-r border-line bg-surface transition-[width] duration-200 lg:block",
          shell.sidebarCollapsed ? "w-[52px]" : "w-[244px]",
        )}
      >
        <SessionSidebar
          sessions={desk.sessions}
          activeId={pathname === "/" ? desk.activeId : null}
          collapsed={shell.sidebarCollapsed}
          onToggle={shell.toggleSidebar}
          onNewChat={newChat}
          onSelect={selectSession}
          onDelete={(id) => void desk.deleteSession(id)}
          onRename={(id, title) => void desk.renameSession(id, title)}
          onTogglePin={(id) => void desk.togglePinSession(id)}
          onToggleArchive={(id) => void desk.toggleArchiveSession(id)}
        />
      </aside>
      <div className="flex h-full min-h-0 min-w-0 flex-1 flex-col overflow-hidden bg-canvas">
        <CanvasControls showTrace={pathname === "/"} />
        <div className="flex min-h-0 flex-1 flex-col overflow-hidden">{children}</div>
      </div>
      <Sheet open={shell.mobileNavOpen} onOpenChange={shell.setMobileNavOpen} title="会话">
        {sidebar}
      </Sheet>
    </div>
  );
}
