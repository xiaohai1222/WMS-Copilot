"use client";

import { Menu, PanelRight } from "lucide-react";
import { AGENT_API_URL } from "@/lib/constants";
import { cn } from "@/lib/utils";
import { useDataMode } from "@/components/providers/data-mode";
import { useShellChrome } from "@/components/providers/shell-chrome";
import { useWorkbenchState } from "@/components/providers/workbench-state";

export function CanvasControls({ showTrace }: { showTrace: boolean }) {
  const { mode, setMode } = useDataMode();
  const shell = useShellChrome();
  const desk = useWorkbenchState();
  const title = showTrace ? (desk.activeSession?.title ?? "新的排查") : "评测看板";

  return (
    <header className="flex h-12 shrink-0 items-center gap-2 border-b border-line bg-canvas px-4">
      <button
        type="button"
        aria-label="打开会话栏"
        className="inline-flex size-8 items-center justify-center rounded-lg text-ink-2 hover:bg-fill lg:hidden"
        onClick={() => shell.setMobileNavOpen(true)}
      >
        <Menu className="size-4" />
      </button>
      <p className="mr-auto min-w-0 truncate text-[13px] text-muted">{title}</p>
      <div
        className="flex shrink-0 gap-0.5 rounded-[9px] bg-fill p-[3px]"
        title={mode === "real" ? AGENT_API_URL : "本地 SSE 脚本"}
      >
        <button
          type="button"
          aria-pressed={mode === "mock"}
          className={cn(
            "rounded-[7px] px-2.5 py-1 text-[12.5px] whitespace-nowrap",
            mode === "mock" ? "bg-canvas font-medium text-ink shadow-[0_1px_2px_rgb(0_0_0/0.08)]" : "text-muted",
          )}
          onClick={() => setMode("mock")}
        >
          Mock
        </button>
        <button
          type="button"
          aria-pressed={mode === "real"}
          className={cn(
            "rounded-[7px] px-2.5 py-1 text-[12.5px] whitespace-nowrap",
            mode === "real" ? "bg-canvas font-medium text-ink shadow-[0_1px_2px_rgb(0_0_0/0.08)]" : "text-muted",
          )}
          onClick={() => setMode("real")}
        >
          直连网关
        </button>
      </div>
      {showTrace ? (
        <button
          type="button"
          aria-label="溯源面板"
          aria-pressed={shell.inspectorOpen}
          className={cn(
            "inline-flex size-8 items-center justify-center rounded-lg text-ink-2 hover:bg-fill",
            shell.inspectorOpen && "bg-fill text-ink",
          )}
          onClick={shell.toggleInspector}
        >
          <PanelRight className="size-4" />
        </button>
      ) : null}
    </header>
  );
}
