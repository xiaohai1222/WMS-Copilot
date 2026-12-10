"use client";

import { createContext, useContext, type ReactNode } from "react";
import { useWorkbench } from "@/hooks/use-workbench";
import type { ToolCallView } from "@/lib/types";

type WorkbenchState = ReturnType<typeof useWorkbench>;

const WorkbenchContext = createContext<WorkbenchState | null>(null);

/** 将 tool_start / tool_end 落盘字段映射为展示用元数据 */
export function resolveToolDisplayMeta(tool: Pick<ToolCallView, "display_label" | "hidden_details">): {
  displayLabel?: string;
  hiddenDetails: boolean;
} {
  return {
    displayLabel: tool.display_label,
    hiddenDetails: Boolean(tool.hidden_details),
  };
}

export function WorkbenchProvider({ children }: { children: ReactNode }) {
  const value = useWorkbench();
  return <WorkbenchContext.Provider value={value}>{children}</WorkbenchContext.Provider>;
}

export function useWorkbenchState(): WorkbenchState {
  const value = useContext(WorkbenchContext);
  if (!value) {
    throw new Error("useWorkbenchState 必须在 WorkbenchProvider 内使用");
  }
  return value;
}
