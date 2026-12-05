"use client";

import { usePathname } from "next/navigation";
import { Menu, PanelRight } from "lucide-react";
import { cn } from "@/lib/utils";
import { useShellChrome } from "@/components/providers/shell-chrome";
import { useWorkbenchState } from "@/components/providers/workbench-state";

export function CanvasControls({ showTrace }: { showTrace: boolean }) {
  const shell = useShellChrome();
  const desk = useWorkbenchState();
  const pathname = usePathname();

  let title = "工作台";
  if (showTrace) title = desk.activeSession?.title ?? "新的排查";
  else if (pathname.startsWith("/evals")) title = "评测看板";
  else if (pathname.startsWith("/cases")) title = "案例库";

  return (
    <header className="flex h-12 shrink-0 items-center gap-2 border-b border-line bg-canvas pr-3.5 pl-5">
      <button
        type="button"
        aria-label="打开会话栏"
        className="inline-flex size-[30px] items-center justify-center rounded-[7px] text-muted hover:bg-fill hover:text-ink lg:hidden"
        onClick={() => shell.setMobileNavOpen(true)}
      >
        <Menu className="size-4" />
      </button>
      <p className="mr-auto min-w-0 truncate text-[14px] text-muted">{title}</p>
      {showTrace ? (
        <button
          type="button"
          aria-label="溯源面板"
          aria-pressed={shell.inspectorOpen}
          aria-expanded={shell.inspectorOpen}
          className={cn(
            "inline-flex size-[30px] items-center justify-center rounded-[7px] text-muted hover:bg-fill hover:text-ink",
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
