"use client";

import { createContext, useContext, useMemo, useState, type ReactNode } from "react";

interface ShellChromeValue {
  inspectorOpen: boolean;
  setInspectorOpen: (open: boolean) => void;
  toggleInspector: () => void;
  sidebarCollapsed: boolean;
  mobileNavOpen: boolean;
  setMobileNavOpen: (open: boolean) => void;
  toggleSidebar: () => void;
}

const ShellChromeContext = createContext<ShellChromeValue | null>(null);

export function ShellChromeProvider({ children }: { children: ReactNode }) {
  const [inspectorOpen, setInspectorOpen] = useState(false);
  const [sidebarCollapsed, setSidebarCollapsed] = useState(false);
  const [mobileNavOpen, setMobileNavOpen] = useState(false);

  const value = useMemo<ShellChromeValue>(
    () => ({
      inspectorOpen,
      setInspectorOpen,
      toggleInspector: () => setInspectorOpen((open) => !open),
      sidebarCollapsed,
      mobileNavOpen,
      setMobileNavOpen,
      toggleSidebar: () => {
        if (window.matchMedia("(min-width: 1024px)").matches) {
          setSidebarCollapsed((collapsed) => !collapsed);
        } else {
          setMobileNavOpen((open) => !open);
        }
      },
    }),
    [inspectorOpen, mobileNavOpen, sidebarCollapsed],
  );

  return <ShellChromeContext.Provider value={value}>{children}</ShellChromeContext.Provider>;
}

export function useShellChrome(): ShellChromeValue {
  const value = useContext(ShellChromeContext);
  if (!value) {
    throw new Error("useShellChrome 必须在 ShellChromeProvider 内使用");
  }
  return value;
}
