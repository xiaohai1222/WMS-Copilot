"use client";

import { useEffect, useState, type FormEvent } from "react";
import { useRouter } from "next/navigation";
import { BrandMark } from "@/components/layout/brand-mark";
import { useAuth, DEMO_PASSWORD } from "@/components/providers/auth-provider";
import { useDataMode } from "@/components/providers/data-mode";
import { DEMO_ACCOUNTS } from "@/lib/auth";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";

export default function LoginPage() {
  const { login, token, status, requireAuth } = useAuth();
  const { mode, setMode } = useDataMode();
  const router = useRouter();
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  useEffect(() => {
    if (status === "ready" && token) {
      router.replace("/");
    }
  }, [status, token, router]);

  async function onSubmit(event: FormEvent) {
    event.preventDefault();
    setError(null);
    setSubmitting(true);
    try {
      if (mode !== "real") setMode("real");
      await login(username.trim(), password);
    } catch (err) {
      setError(err instanceof Error ? err.message : "登录失败");
    } finally {
      setSubmitting(false);
    }
  }

  function fillDemo(account: (typeof DEMO_ACCOUNTS)[number]) {
    setUsername(account.username);
    setPassword(DEMO_PASSWORD);
    setError(null);
  }

  return (
    <div className="flex h-full min-h-0 items-center justify-center bg-surface px-4">
      <div className="w-full max-w-[400px]">
        <div className="mb-8 flex flex-col items-center gap-3 text-center">
          <BrandMark />
          <div>
            <h1 className="text-lg font-semibold text-ink">WMS-Copilot</h1>
            <p className="mt-1 text-sm text-muted">登录后进入跨境云仓智能运维工作台</p>
          </div>
        </div>

        <form
          onSubmit={onSubmit}
          className="rounded-xl border border-line bg-canvas p-5 shadow-[var(--shadow-card)]"
        >
          <label className="mb-3 block">
            <span className="mb-1.5 block text-xs text-muted">账号</span>
            <Input
              autoComplete="username"
              value={username}
              onChange={(e) => setUsername(e.target.value)}
              placeholder="请输入账号"
              required
            />
          </label>
          <label className="mb-4 block">
            <span className="mb-1.5 block text-xs text-muted">密码</span>
            <Input
              type="password"
              autoComplete="current-password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              placeholder="请输入密码"
              required
            />
          </label>

          {error ? <p className="mb-3 text-xs text-over">{error}</p> : null}

          <Button type="submit" className="w-full" disabled={submitting || !username || !password}>
            {submitting ? "登录中…" : "登录"}
          </Button>

          {!requireAuth ? (
            <button
              type="button"
              className="mt-3 w-full text-center text-xs text-muted hover:text-ink"
              onClick={() => router.push("/")}
            >
              返回 Mock 演示工作台
            </button>
          ) : null}
        </form>

        <div className="mt-5">
          <p className="mb-2 text-center text-xs text-muted">演示账号一键填入</p>
          <div className="grid grid-cols-2 gap-2">
            {DEMO_ACCOUNTS.map((account) => (
              <button
                key={account.username}
                type="button"
                onClick={() => fillDemo(account)}
                className="rounded-lg border border-line bg-canvas px-2.5 py-2 text-left hover:bg-fill"
              >
                <span className="block truncate text-[12.5px] font-medium text-ink">
                  {account.displayName}
                </span>
                <span className="mt-0.5 block truncate font-mono text-[11px] text-faint">
                  {account.username} · {account.roleLabel}
                </span>
              </button>
            ))}
          </div>
          <p className="mt-2 text-center text-[11px] text-faint">统一密码 Demo1234!</p>
        </div>
      </div>
    </div>
  );
}
