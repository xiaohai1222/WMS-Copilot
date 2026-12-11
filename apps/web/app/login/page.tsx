"use client";

import { useEffect, useMemo, useState, type FormEvent } from "react";
import { useRouter } from "next/navigation";
import { Check, Copy, Eye, EyeOff, RefreshCw } from "lucide-react";
import { BrandMark } from "@/components/layout/brand-mark";
import { useAuth, DEMO_PASSWORD } from "@/components/providers/auth-provider";
import { useDataMode } from "@/components/providers/data-mode";
import { DEMO_ACCOUNTS } from "@/lib/auth";
import { evaluatePasswordStrength, generateStrongPassword } from "@/lib/password";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { cn } from "@/lib/utils";

type AuthTab = "login" | "register";

const SHOW_DEMO_HINTS = process.env.NEXT_PUBLIC_SHOW_DEMO_HINTS === "true";

export default function LoginPage() {
  const { login, register, token, user, status, requireAuth } = useAuth();
  const { mode, setMode } = useDataMode();
  const router = useRouter();

  const [tab, setTab] = useState<AuthTab>("login");
  const [username, setUsername] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [password, setPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [copied, setCopied] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  const strength = useMemo(() => evaluatePasswordStrength(password), [password]);
  const passwordsMatch = confirmPassword === password;

  useEffect(() => {
    if (status === "ready" && token) {
      router.replace(user?.role === "admin" ? "/admin" : "/");
    }
  }, [status, token, user?.role, router]);

  function switchTab(nextTab: AuthTab) {
    setTab(nextTab);
    setError(null);
    setPassword("");
    setConfirmPassword("");
    setShowPassword(false);
    setCopied(false);
  }

  function handleGeneratePassword() {
    const generated = generateStrongPassword(14);
    setPassword(generated);
    setConfirmPassword(generated);
    setShowPassword(true);
    setCopied(false);
    setError(null);
  }

  async function handleCopyPassword() {
    if (!password || !navigator.clipboard) return;
    try {
      await navigator.clipboard.writeText(password);
      setCopied(true);
      setTimeout(() => setCopied(false), 1800);
    } catch {
      /* ignore clipboard error */
    }
  }

  async function onSubmit(event: FormEvent) {
    event.preventDefault();
    setError(null);

    const trimmedUsername = username.trim();
    if (tab === "login") {
      if (!trimmedUsername) {
        setError("请输入账号。");
        return;
      }
      if (!password) {
        setError("请输入密码。");
        return;
      }
    } else {
      if (trimmedUsername.length < 3 || !/^[A-Za-z0-9_.\-]+$/.test(trimmedUsername)) {
        setError("账号需为 3-64 位字母、数字、下划线或短横线。");
        return;
      }
      if (!displayName.trim()) {
        setError("请输入显示名称。");
        return;
      }
      if (!strength.checks.length || !strength.checks.noSpace) {
        setError("密码需至少 6 位且不能包含空格。");
        return;
      }
      if (!strength.checks.notAllDigits) {
        setError("密码不能为纯数字。");
        return;
      }
      if (!passwordsMatch) {
        setError("两次输入的密码不一致，请核对后重试。");
        return;
      }
    }

    setSubmitting(true);
    try {
      if (mode !== "real") setMode("real");
      if (tab === "login") {
        await login(trimmedUsername, password);
      } else {
        await register(trimmedUsername, displayName.trim(), password);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : tab === "login" ? "登录失败" : "注册失败");
    } finally {
      setSubmitting(false);
    }
  }

  function fillDemo(account: (typeof DEMO_ACCOUNTS)[number]) {
    setTab("login");
    setUsername(account.username);
    setPassword(DEMO_PASSWORD);
    setError(null);
  }

  return (
    <div className="flex h-full min-h-0 items-center justify-center overflow-y-auto bg-surface px-4 py-6">
      <div className="w-full max-w-[420px]">
        <div className="mb-6 flex flex-col items-center gap-3 text-center">
          <BrandMark />
          <div>
            <h1 className="text-lg font-semibold text-ink">WMS-Copilot</h1>
            <p className="mt-1 text-sm text-muted">
              {tab === "login" ? "登录后进入跨境云仓智能运维工作台" : "注册新运营账号并自动进入工作台"}
            </p>
          </div>
        </div>

        <form
          noValidate
          onSubmit={onSubmit}
          className="rounded-xl border border-line bg-canvas p-5 shadow-[var(--shadow-card)]"
        >
          <div className="mb-4 grid grid-cols-2 rounded-lg border border-line bg-surface p-1">
            <button
              type="button"
              onClick={() => switchTab("login")}
              className={cn(
                "rounded-md py-1.5 text-xs font-medium transition-colors",
                tab === "login" ? "bg-canvas text-ink shadow-xs" : "text-muted hover:text-ink",
              )}
            >
              登录
            </button>
            <button
              type="button"
              onClick={() => switchTab("register")}
              className={cn(
                "rounded-md py-1.5 text-xs font-medium transition-colors",
                tab === "register" ? "bg-canvas text-ink shadow-xs" : "text-muted hover:text-ink",
              )}
            >
              注册账号
            </button>
          </div>

          <label className="mb-3 block">
            <span className="mb-1.5 block text-xs text-muted">账号</span>
            <Input
              autoComplete="username"
              value={username}
              onChange={(e) => setUsername(e.target.value)}
              placeholder={tab === "register" ? "3-64位字母、数字、下划线或短横线" : "请输入账号"}
              required
            />
          </label>

          {tab === "register" ? (
            <label className="mb-3 block">
              <span className="mb-1.5 block text-xs text-muted">显示名称</span>
              <Input
                autoComplete="name"
                value={displayName}
                onChange={(e) => setDisplayName(e.target.value)}
                placeholder="例如：客服小张"
                required
              />
            </label>
          ) : null}

          <div className="mb-3">
            <div className="mb-1.5 flex items-center justify-between">
              <span className="text-xs text-muted">密码</span>
              {tab === "register" ? (
                <div className="flex items-center gap-2">
                  <button
                    type="button"
                    onClick={handleGeneratePassword}
                    className="inline-flex items-center gap-1 text-[11px] font-medium text-ink-2 hover:text-ink"
                  >
                    <RefreshCw className="h-3 w-3" />
                    随机生成
                  </button>
                  {password ? (
                    <button
                      type="button"
                      onClick={() => void handleCopyPassword()}
                      className="inline-flex items-center gap-1 text-[11px] text-muted hover:text-ink"
                    >
                      {copied ? <Check className="h-3 w-3 text-emerald-600" /> : <Copy className="h-3 w-3" />}
                      {copied ? "已复制" : "复制"}
                    </button>
                  ) : null}
                </div>
              ) : null}
            </div>
            <div className="relative">
              <Input
                type={showPassword ? "text" : "password"}
                autoComplete={tab === "login" ? "current-password" : "new-password"}
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                placeholder={tab === "register" ? "至少 6 位，不能为纯数字" : "请输入密码"}
                className="pr-9"
                required
              />
              <button
                type="button"
                onClick={() => setShowPassword((prev) => !prev)}
                className="absolute right-2.5 top-1/2 -translate-y-1/2 text-muted hover:text-ink"
                aria-label={showPassword ? "隐藏密码" : "显示密码"}
              >
                {showPassword ? <EyeOff className="h-4 w-4" /> : <Eye className="h-4 w-4" />}
              </button>
            </div>
          </div>

          {tab === "register" ? (
            <>
              <div className="mb-3 rounded-lg border border-line bg-surface px-3 py-2.5">
                <div className="mb-1.5 flex items-center justify-between text-[11px]">
                  <span className="text-muted">密码强度（仅供参考）</span>
                  <span
                    className={cn(
                      "font-medium",
                      strength.level === "strong"
                        ? "text-emerald-600"
                        : strength.level === "medium"
                          ? "text-amber-600"
                          : strength.level === "weak"
                            ? "text-over"
                            : "text-faint",
                    )}
                  >
                    {strength.label || "待输入"}
                  </span>
                </div>
                <div className="mb-2 grid grid-cols-3 gap-1.5">
                  <span
                    className={cn(
                      "h-1.5 rounded-full transition-colors",
                      strength.passedCount >= 1
                        ? strength.level === "strong"
                          ? "bg-emerald-500"
                          : strength.level === "medium"
                            ? "bg-amber-500"
                            : "bg-red-400"
                        : "bg-line",
                    )}
                  />
                  <span
                    className={cn(
                      "h-1.5 rounded-full transition-colors",
                      strength.valid
                        ? strength.level === "strong"
                          ? "bg-emerald-500"
                          : "bg-amber-500"
                        : "bg-line",
                    )}
                  />
                  <span
                    className={cn(
                      "h-1.5 rounded-full transition-colors",
                      strength.level === "strong" ? "bg-emerald-500" : "bg-line",
                    )}
                  />
                </div>
                <div className="flex flex-wrap gap-1.5 text-[11px]">
                  {[
                    { ok: password.length >= 8, text: "≥8位" },
                    { ok: strength.checks.upper, text: "大写字母" },
                    { ok: strength.checks.lower, text: "小写字母" },
                    { ok: strength.checks.number, text: "数字" },
                    { ok: strength.checks.symbol, text: "特殊字符" },
                  ].map((rule) => (
                    <span
                      key={rule.text}
                      className={cn(
                        "rounded px-1.5 py-0.5",
                        rule.ok ? "bg-emerald-500/10 text-emerald-700" : "bg-canvas text-faint",
                      )}
                    >
                      {rule.ok ? "✓ " : ""}
                      {rule.text}
                    </span>
                  ))}
                </div>
              </div>

              <label className="mb-4 block">
                <span className="mb-1.5 block text-xs text-muted">确认密码</span>
                <Input
                  type={showPassword ? "text" : "password"}
                  autoComplete="new-password"
                  value={confirmPassword}
                  onChange={(e) => setConfirmPassword(e.target.value)}
                  placeholder="请再次输入密码"
                  required
                />
                {confirmPassword && !passwordsMatch ? (
                  <p className="mt-1 text-[11px] text-over">两次输入的密码不一致</p>
                ) : null}
              </label>
            </>
          ) : null}

          {error ? <p className="mb-3 text-xs text-over">{error}</p> : null}

          <Button type="submit" className="w-full" disabled={submitting}>
            {submitting
              ? tab === "login"
                ? "登录中…"
                : "注册中…"
              : tab === "login"
                ? "登录"
                : "注册并登录"}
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

        {SHOW_DEMO_HINTS ? (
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
            <p className="mt-2 text-center text-[11px] text-faint">统一密码 {DEMO_PASSWORD}</p>
          </div>
        ) : null}
      </div>
    </div>
  );
}
