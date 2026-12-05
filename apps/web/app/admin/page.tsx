"use client";

import { Suspense, useEffect, useMemo } from "react";
import { useRouter, useSearchParams } from "next/navigation";
import { AdminForbidden, AdminShell, type AdminTab } from "@/components/admin/admin-shell";
import { UsersPanel } from "@/components/admin/users-panel";
import { WorkspacesPanel } from "@/components/admin/workspaces-panel";
import { KbPanel } from "@/components/admin/kb-panel";
import { SettingsPanel } from "@/components/admin/settings-panel";
import { useAuth } from "@/components/providers/auth-provider";

const VALID_TABS: AdminTab[] = ["users", "workspaces", "kb", "settings"];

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

  if (status === "loading" || (requireAuth && !token)) {
    return (
      <div className="flex h-full items-center justify-center text-sm text-muted">
        校验登录态…
      </div>
    );
  }

  if (!user || user.role !== "admin") {
    return <AdminForbidden />;
  }

  return (
    <AdminShell tab={tab}>
      {tab === "users" ? <UsersPanel /> : null}
      {tab === "workspaces" ? <WorkspacesPanel /> : null}
      {tab === "kb" ? <KbPanel /> : null}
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
