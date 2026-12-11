"use client";

import Link from "next/link";
import type { ReactNode } from "react";

export type AdminTab =
  | "users"
  | "workspaces"
  | "datasources"
  | "repos"
  | "sql-audit"
  | "kb"
  | "analytics"
  | "cases"
  | "settings";

const TABS: { id: AdminTab; label: string }[] = [
  { id: "users", label: "账号权限" },
  { id: "workspaces", label: "工作区" },
  { id: "datasources", label: "数据源与护栏" },
  { id: "repos", label: "代码仓库" },
  { id: "sql-audit", label: "SQL 审计" },
  { id: "kb", label: "知识库" },
  { id: "analytics", label: "高频统计" },
  { id: "cases", label: "案例审核" },
  { id: "settings", label: "模型与策略" },
];

export function AdminShell({
  tab,
  children,
}: {
  tab: AdminTab;
  children: ReactNode;
}) {
  const current = TABS.find((item) => item.id === tab) ?? TABS[0];

  return (
    <div className="flex h-full min-h-0 flex-col bg-canvas">
      <header className="shrink-0 border-b border-line bg-canvas px-5">
        <div className="flex h-11 items-center justify-between gap-4">
          <h1 className="text-[14px] font-medium text-ink">{current.label}</h1>
        </div>
      </header>
      <main className="min-h-0 min-w-0 flex-1 overflow-hidden">{children}</main>
    </div>
  );
}

export function AdminForbidden() {
  return (
    <div className="flex h-full flex-col items-center justify-center gap-3 px-4 text-center">
      <p className="text-sm font-medium text-ink">403 无权限</p>
      <p className="max-w-sm text-xs text-muted">
        仅系统管理员（admin）可访问后台管理。请使用超管账号登录后再试。
      </p>
      <Link
        href="/login"
        className="inline-flex h-9 items-center rounded-md bg-primary px-3 text-sm text-primary-foreground hover:bg-accent-hover"
      >
        返回登录
      </Link>
    </div>
  );
}
