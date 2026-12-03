"use client";

import { Tabs } from "@base-ui/react/tabs";
import type { ReactNode } from "react";
import { cn } from "@/lib/utils";

export function TabGroup({
  value,
  onValueChange,
  tabs,
  children,
}: {
  value: string;
  onValueChange: (value: string) => void;
  tabs: { value: string; label: string }[];
  children: ReactNode;
}) {
  return (
    <Tabs.Root
      value={value}
      onValueChange={(next) => {
        if (typeof next === "string") onValueChange(next);
      }}
      className="flex h-full min-h-0 flex-col"
    >
      <Tabs.List className="mx-4 flex gap-0.5 rounded-[9px] bg-fill p-[3px]">
        {tabs.map((tab) => (
          <Tabs.Tab
            key={tab.value}
            value={tab.value}
            className="flex-1 rounded-[7px] px-2.5 py-1 text-[12.5px] text-muted data-[active]:bg-canvas data-[active]:font-medium data-[active]:text-ink data-[active]:shadow-[0_1px_2px_rgb(0_0_0/0.08)]"
          >
            {tab.label}
          </Tabs.Tab>
        ))}
      </Tabs.List>
      <div className="min-h-0 flex-1 overflow-hidden">{children}</div>
    </Tabs.Root>
  );
}

export function TabPanel({
  value,
  className,
  children,
}: {
  value: string;
  className?: string;
  children: ReactNode;
}) {
  return (
    <Tabs.Panel value={value} className={cn("h-full", className)}>
      {children}
    </Tabs.Panel>
  );
}
