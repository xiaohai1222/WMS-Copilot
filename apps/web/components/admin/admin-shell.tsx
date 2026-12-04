"use client";

import Link from "next/link";
import { ArrowLeft } from "lucide-react";
import type { ReactNode } from "react";
import { cn } from "@/lib/utils";

export type AdminTab = "users" | "workspaces" | "kb" | "settings";

const TABS: { id: AdminTab; label: string }[] = [
  { id: "users", label: "账号与权限" },
  { id: "workspaces", label: "工作区管理" },
  { id: "kb", label: "知识库管理" },
  { id: "settings", label: "模型与策略" },
];

export function AdminShell({
  tab,
  onTabChange,
  children,
}: {
  tab: AdminTab;
  onTabChange: (tab: AdminTab) => void;
  children: ReactNode;
}) {
  return (
    <div className="flex h-full min-h-0 bg-white">
      <aside className="flex w-[220px] shrink-0 flex-col border-r border-line bg-surface">
        <div className="border-b border-line px-3 py-3">
          <Link
            href="/"
            className="inline-flex h-8 items-center gap-1.5 rounded-md px-2 text-[13px] text-ink-2 hover:bg-fill"
          >
            <ArrowLeft className="size-3.5" />
            返回工作台
          </Link>
          <h1 className="mt-3 px-2 text-sm font-semibold text-ink">后台管理</h1>
        </div>
        <nav className="flex flex-col gap-0.5 p-2">
          {TABS.map((item) => (
            <button
              key={item.id}
              type="button"
              onClick={() => onTabChange(item.id)}
              className={cn(
                "h-9 rounded-lg px-2.5 text-left text-[13px] text-ink-2 hover:bg-fill",
                tab === item.id && "bg-fill font-medium text-ink",
              )}
            >
              {item.label}
            </button>
          ))}
        </nav>
      </aside>
      <main className="min-h-0 min-w-0 flex-1 overflow-hidden">{children}</main>
    </div>
  );
}

export function AdminForbidden() {
  return (
    <div className="flex h-full flex-col items-center justify-center gap-3 px-4 text-center">
      <p className="text-sm font-medium text-ink">403 无权限</p>
      <p className="max-w-sm text-xs text-muted">仅系统管理员（admin）可访问后台管理。请使用超管账号登录后再试。</p>
      <Link
        href="/"
        className="inline-flex h-9 items-center rounded-md bg-primary px-3 text-sm text-primary-foreground hover:bg-accent-hover"
      >
        返回工作台
      </Link>
    </div>
  );
}
