"use client";

import { createContext, useContext, type ReactNode } from "react";
import { useWorkbench } from "@/hooks/use-workbench";

type WorkbenchState = ReturnType<typeof useWorkbench>;

const WorkbenchContext = createContext<WorkbenchState | null>(null);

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
