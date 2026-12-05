"use client";

import { useEffect } from "react";
import { useRouter } from "next/navigation";
import { Workbench } from "@/components/workbench/workbench";
import { useAuth } from "@/components/providers/auth-provider";

export default function HomePage() {
  const { status, token, user, requireAuth } = useAuth();
  const router = useRouter();

  useEffect(() => {
    if (status !== "ready") return;
    if (requireAuth && !token) {
      router.replace("/login");
      return;
    }
    if (user?.role === "admin") {
      router.replace("/admin");
    }
  }, [status, requireAuth, token, user?.role, router]);

  if (requireAuth && (status === "loading" || !token)) {
    return (
      <div className="flex h-full items-center justify-center text-sm text-muted">
        校验登录态…
      </div>
    );
  }

  if (user?.role === "admin") {
    return (
      <div className="flex h-full items-center justify-center text-sm text-muted">
        正在进入后台…
      </div>
    );
  }

  return <Workbench />;
}
