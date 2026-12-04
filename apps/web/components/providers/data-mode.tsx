"use client";

import {
  createContext,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from "react";
import {
  DATA_MODE_STORAGE_KEY,
  defaultDataMode,
  type DataMode,
} from "@/lib/constants";

interface DataModeContextValue {
  mode: DataMode;
  setMode: (mode: DataMode) => void;
}

const DataModeContext = createContext<DataModeContextValue | null>(null);

function readStoredMode(): DataMode | null {
  const stored = window.localStorage.getItem(DATA_MODE_STORAGE_KEY);
  return stored === "mock" || stored === "real" ? stored : null;
}

export function DataModeProvider({ children }: { children: ReactNode }) {
  const [mode, setModeState] = useState<DataMode>(defaultDataMode);

  useEffect(() => {
    const stored = readStoredMode();
    if (!stored) return;
    queueMicrotask(() => setModeState(stored));
  }, []);

  const value = useMemo<DataModeContextValue>(
    () => ({
      mode,
      setMode: (next) => {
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
