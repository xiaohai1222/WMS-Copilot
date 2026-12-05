"use client";

import Link from "next/link";
import type { ReactNode } from "react";

export type AdminTab = "users" | "workspaces" | "kb" | "settings";

export function AdminShell({
  tab,
  children,
}: {
  tab: AdminTab;
  children: ReactNode;
}) {
  const titleMap: Record<AdminTab, string> = {
    users: "账号权限",
    workspaces: "工作区",
    kb: "知识库",
    settings: "模型与策略",
  };

  return (
    <div className="flex h-full min-h-0 flex-col bg-canvas">
      <header className="flex h-12 shrink-0 items-center border-b border-line bg-canvas px-5">
        <h1 className="text-[14px] font-medium text-ink">{titleMap[tab]}</h1>
      </header>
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
        href="/login"
        className="inline-flex h-9 items-center rounded-md bg-primary px-3 text-sm text-primary-foreground hover:bg-accent-hover"
      >
        返回登录
      </Link>
    </div>
  );
}
