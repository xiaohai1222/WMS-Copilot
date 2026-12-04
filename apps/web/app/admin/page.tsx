"use client";

import { useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import { AdminForbidden, AdminShell, type AdminTab } from "@/components/admin/admin-shell";
import { UsersPanel } from "@/components/admin/users-panel";
import { WorkspacesPanel } from "@/components/admin/workspaces-panel";
import { KbPanel } from "@/components/admin/kb-panel";
import { SettingsPanel } from "@/components/admin/settings-panel";
import { useAuth } from "@/components/providers/auth-provider";

export default function AdminPage() {
  const { status, token, user, requireAuth } = useAuth();
  const router = useRouter();
  const [tab, setTab] = useState<AdminTab>("users");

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
    <AdminShell tab={tab} onTabChange={setTab}>
      {tab === "users" ? <UsersPanel /> : null}
      {tab === "workspaces" ? <WorkspacesPanel /> : null}
      {tab === "kb" ? <KbPanel /> : null}
      {tab === "settings" ? <SettingsPanel /> : null}
    </AdminShell>
  );
}
