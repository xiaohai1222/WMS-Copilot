"use client";

import { Suspense, useEffect, useMemo } from "react";
import { useRouter, useSearchParams } from "next/navigation";
import { AdminShell, type AdminTab } from "@/components/admin/admin-shell";
import { AnalyticsPanel } from "@/components/admin/analytics-panel";
import { CasesPanel } from "@/components/admin/cases-panel";
import { DatasourcesPanel } from "@/components/admin/datasources-panel";
import { KbPanel } from "@/components/admin/kb-panel";
import { ReposPanel } from "@/components/admin/repos-panel";
import { SqlAuditPanel } from "@/components/admin/sql-audit-panel";
import { SettingsPanel } from "@/components/admin/settings-panel";
import { UsersPanel } from "@/components/admin/users-panel";
import { WorkspacesPanel } from "@/components/admin/workspaces-panel";
import { useAuth } from "@/components/providers/auth-provider";

const VALID_TABS: AdminTab[] = [
  "users",
  "workspaces",
  "datasources",
  "repos",
  "sql-audit",
  "kb",
  "analytics",
  "cases",
  "settings",
];

function resolveTab(raw: string | null): AdminTab {
  if (raw && VALID_TABS.includes(raw as AdminTab)) return raw as AdminTab;
  return "users";
}

function AdminPageInner() {
  const { status, token, user, requireAuth } = useAuth();
  const router = useRouter();
  const searchParams = useSearchParams();
  const tab = useMemo(() => resolveTab(searchParams.get("tab")), [searchParams]);

  useEffect(() => {
    if (status === "ready" && requireAuth && !token) {
      router.replace("/login");
    }
  }, [status, requireAuth, token, router]);

  useEffect(() => {
    if (status === "ready" && user && user.role !== "admin") {
      router.replace("/");
    }
  }, [status, user, router]);

  if (status === "loading" || (requireAuth && !token)) {
    return (
      <div className="flex h-full items-center justify-center text-sm text-muted">
        校验登录态…
      </div>
    );
  }

  if (!user || user.role !== "admin") {
    return null;
  }

  return (
    <AdminShell tab={tab}>
      {tab === "users" ? <UsersPanel /> : null}
      {tab === "workspaces" ? <WorkspacesPanel /> : null}
      {tab === "datasources" ? <DatasourcesPanel /> : null}
      {tab === "repos" ? <ReposPanel /> : null}
      {tab === "sql-audit" ? <SqlAuditPanel /> : null}
      {tab === "kb" ? <KbPanel /> : null}
      {tab === "analytics" ? <AnalyticsPanel /> : null}
      {tab === "cases" ? <CasesPanel /> : null}
      {tab === "settings" ? <SettingsPanel /> : null}
    </AdminShell>
  );
}

export default function AdminPage() {
  return (
    <Suspense
      fallback={
        <div className="flex h-full items-center justify-center text-sm text-muted">加载后台…</div>
      }
    >
      <AdminPageInner />
    </Suspense>
  );
}
