"use client";

import { useEffect } from "react";
import { useRouter } from "next/navigation";
import { Workbench } from "@/components/workbench/workbench";
import { useAuth } from "@/components/providers/auth-provider";

export default function HomePage() {
  const { status, token, requireAuth } = useAuth();
  const router = useRouter();

  useEffect(() => {
    if (status === "ready" && requireAuth && !token) {
      router.replace("/login");
    }
  }, [status, requireAuth, token, router]);

  if (requireAuth && (status === "loading" || !token)) {
    return (
      <div className="flex h-full items-center justify-center text-sm text-muted">
        校验登录态…
      </div>
    );
  }

  return <Workbench />;
}
