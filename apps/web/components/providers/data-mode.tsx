"use client";

import {
  createContext,
  useContext,
  useMemo,
  useState,
  type ReactNode,
} from "react";
import {
  DATA_MODE_STORAGE_KEY,
  type DataMode,
} from "@/lib/constants";

interface DataModeContextValue {
  mode: DataMode;
  setMode: (mode: DataMode) => void;
}

const DataModeContext = createContext<DataModeContextValue | null>(null);

const MOCK_SWITCH_ENABLED = process.env.NEXT_PUBLIC_ENABLE_MOCK_SWITCH === "true";

export function DataModeProvider({ children }: { children: ReactNode }) {
  // 默认锁定 real，避免 localStorage 中旧的 mock 状态卡住演示环境
  const [mode, setModeState] = useState<DataMode>("real");

  const value = useMemo<DataModeContextValue>(
    () => ({
      mode,
      setMode: (next) => {
        if (next === "mock" && !MOCK_SWITCH_ENABLED) return;
        setModeState(next);
        window.localStorage.setItem(DATA_MODE_STORAGE_KEY, next);
      },
    }),
    [mode],
  );

  return <DataModeContext.Provider value={value}>{children}</DataModeContext.Provider>;
}

export function useDataMode(): DataModeContextValue {
  const value = useContext(DataModeContext);
  if (!value) {
    throw new Error("useDataMode 必须在 DataModeProvider 内使用");
  }
  return value;
}
