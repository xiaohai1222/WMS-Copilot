"use client";

import { useCallback, useEffect, useMemo, useState, type FormEvent, type ReactNode } from "react";
import { Check, Copy, Eye, EyeOff, RefreshCw } from "lucide-react";
import {
  adminCreateUser,
  adminListUsers,
  adminPatchUser,
} from "@/lib/api";
import { ROLE_LABEL } from "@/lib/auth";
import { evaluatePasswordStrength, generateStrongPassword } from "@/lib/password";
import type { UserOut, UserRole } from "@/lib/types";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { cn } from "@/lib/utils";

const ROLES: UserRole[] = ["admin", "developer", "operator"];

export function UsersPanel() {
  const [users, setUsers] = useState<UserOut[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [showCreate, setShowCreate] = useState(false);
  const [form, setForm] = useState({
    username: "",
    display_name: "",
    password: "",
    role: "operator" as UserRole,
    allowed_tenants: "",
  });
  const [busyId, setBusyId] = useState<number | null>(null);
  const [showCreatePw, setShowCreatePw] = useState(false);
  const [copiedCreatePw, setCopiedCreatePw] = useState(false);
  const createPwStrength = useMemo(() => evaluatePasswordStrength(form.password), [form.password]);

  const reload = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      setUsers(await adminListUsers());
    } catch (err) {
      setError(err instanceof Error ? err.message : "加载失败");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    let cancelled = false;
    queueMicrotask(() => {
      if (!cancelled) void reload();
    });
    return () => {
      cancelled = true;
    };
  }, [reload]);

  async function onCreate(event: FormEvent) {
    event.preventDefault();
    setError(null);
    if (!createPwStrength.checks.length || !createPwStrength.checks.noSpace) {
      setError("密码需至少 6 位且不能包含空格。");
      return;
    }
    if (!createPwStrength.checks.notAllDigits) {
      setError("密码不能为纯数字。");
      return;
    }
    try {
      const tenants = form.allowed_tenants
        .split(",")
        .map((item) => item.trim())
        .filter(Boolean);
      await adminCreateUser({
        username: form.username.trim(),
        display_name: form.display_name.trim(),
        password: form.password,
        role: form.role,
        allowed_tenants: tenants.length ? tenants : undefined,
      });
      setShowCreate(false);
      setForm({ username: "", display_name: "", password: "", role: "operator", allowed_tenants: "" });
      setShowCreatePw(false);
      setCopiedCreatePw(false);
      await reload();
    } catch (err) {
      setError(err instanceof Error ? err.message : "创建失败");
    }
  }

  async function patch(userId: number, payload: Parameters<typeof adminPatchUser>[1]) {
    setBusyId(userId);
    setError(null);
    try {
      await adminPatchUser(userId, payload);
      await reload();
    } catch (err) {
      setError(err instanceof Error ? err.message : "更新失败");
    } finally {
      setBusyId(null);
    }
  }

  return (
    <div className="flex h-full min-h-0 flex-col">
      <header className="flex items-center justify-between border-b border-line px-5 py-3">
        <div>
          <h2 className="text-sm font-semibold text-ink">账号与权限</h2>
          <p className="mt-0.5 text-xs text-muted">管理登录账号、角色与启停状态</p>
        </div>
        <Button type="button" size="sm" onClick={() => setShowCreate((v) => !v)}>
          {showCreate ? "取消" : "新增账号"}
        </Button>
      </header>

      <div className="thin-scroll min-h-0 flex-1 overflow-y-auto p-5">
        {error ? <p className="mb-3 text-xs text-over">{error}</p> : null}

        {showCreate ? (
          <form onSubmit={onCreate} className="mb-5 grid gap-3 rounded-xl border border-line p-4 md:grid-cols-2">
            <Field label="账号">
              <Input value={form.username} onChange={(e) => setForm({ ...form, username: e.target.value })} required />
            </Field>
            <Field label="显示名">
              <Input value={form.display_name} onChange={(e) => setForm({ ...form, display_name: e.target.value })} required />
            </Field>
            <Field label="密码">
              <div className="space-y-1.5">
                <div className="relative">
                  <Input
                    type={showCreatePw ? "text" : "password"}
                    value={form.password}
                    onChange={(e) => setForm({ ...form, password: e.target.value })}
                    placeholder="至少 6 位，不能为纯数字"
                    className="pr-9"
                    required
                  />
                  <button
                    type="button"
                    onClick={() => setShowCreatePw((prev) => !prev)}
                    className="absolute right-2.5 top-1/2 -translate-y-1/2 text-muted hover:text-ink"
                    aria-label={showCreatePw ? "隐藏密码" : "显示密码"}
                  >
                    {showCreatePw ? <EyeOff className="h-4 w-4" /> : <Eye className="h-4 w-4" />}
                  </button>
                </div>
                <div className="flex items-center justify-between text-[11px]">
                  <span
                    className={cn(
                      createPwStrength.level === "strong"
                        ? "text-emerald-600"
                        : createPwStrength.level === "medium"
                          ? "text-amber-600"
                          : createPwStrength.level === "weak"
                            ? "text-over"
                            : "text-faint",
                    )}
                  >
                    {form.password ? `强度：${createPwStrength.label}` : "至少 6 位，推荐含大小写、数字和符号"}
                  </span>
                  <div className="flex items-center gap-2">
                    <button
                      type="button"
                      onClick={() => {
                        const pw = generateStrongPassword(14);
                        setForm({ ...form, password: pw });
                        setShowCreatePw(true);
                        setCopiedCreatePw(false);
                      }}
                      className="inline-flex items-center gap-1 text-ink-2 hover:text-ink"
                    >
                      <RefreshCw className="h-3 w-3" />
                      随机生成
                    </button>
                    {form.password ? (
                      <button
                        type="button"
                        onClick={() => {
                          if (!navigator.clipboard) return;
                          void navigator.clipboard.writeText(form.password).then(() => {
                            setCopiedCreatePw(true);
                            setTimeout(() => setCopiedCreatePw(false), 1800);
                          });
                        }}
                        className="inline-flex items-center gap-1 text-muted hover:text-ink"
                      >
                        {copiedCreatePw ? <Check className="h-3 w-3 text-emerald-600" /> : <Copy className="h-3 w-3" />}
                        {copiedCreatePw ? "已复制" : "复制"}
                      </button>
                    ) : null}
                  </div>
                </div>
              </div>
            </Field>
            <Field label="角色">
              <select
                className="h-9 w-full rounded-md border border-border bg-card px-3 text-sm"
                value={form.role}
                onChange={(e) => setForm({ ...form, role: e.target.value as UserRole })}
              >
                {ROLES.map((role) => (
                  <option key={role} value={role}>
                    {ROLE_LABEL[role]}
                  </option>
                ))}
              </select>
            </Field>
            <Field label="租户范围（逗号分隔，可空）" className="md:col-span-2">
              <Input
                value={form.allowed_tenants}
                onChange={(e) => setForm({ ...form, allowed_tenants: e.target.value })}
                placeholder="如 TENANT_A,TENANT_B"
              />
            </Field>
            <div className="md:col-span-2">
              <Button type="submit">创建</Button>
            </div>
          </form>
        ) : null}

        {loading ? (
          <p className="text-sm text-muted">加载中…</p>
        ) : (
          <div className="overflow-hidden rounded-xl border border-line">
            <table className="w-full text-left text-[13px]">
              <thead className="bg-surface text-xs text-muted">
                <tr>
                  <th className="px-3 py-2 font-medium">账号</th>
                  <th className="px-3 py-2 font-medium">显示名</th>
                  <th className="px-3 py-2 font-medium">角色</th>
                  <th className="px-3 py-2 font-medium">状态</th>
                  <th className="px-3 py-2 font-medium">操作</th>
                </tr>
              </thead>
              <tbody>
                {users.map((user) => (
                  <tr key={user.id} className="border-t border-line">
                    <td className="px-3 py-2 font-mono text-[12px]">{user.username}</td>
                    <td className="px-3 py-2">{user.display_name}</td>
                    <td className="px-3 py-2">
                      <select
                        className="h-8 rounded-md border border-line bg-canvas px-2 text-[12px]"
                        value={user.role}
                        disabled={busyId === user.id}
                        onChange={(e) => void patch(user.id, { role: e.target.value as UserRole })}
                      >
                        {ROLES.map((role) => (
                          <option key={role} value={role}>
                            {ROLE_LABEL[role]}
                          </option>
                        ))}
                      </select>
                    </td>
                    <td className="px-3 py-2">
                      <span className={cn("text-xs", user.is_active ? "text-ink-2" : "text-over")}>
                        {user.is_active ? "启用" : "停用"}
                      </span>
                    </td>
                    <td className="px-3 py-2">
                      <div className="flex flex-wrap gap-1">
                        <Button
                          type="button"
                          size="sm"
                          variant="outline"
                          disabled={busyId === user.id}
                          onClick={() => void patch(user.id, { is_active: !user.is_active })}
                        >
                          {user.is_active ? "停用" : "启用"}
                        </Button>
                        <Button
                          type="button"
                          size="sm"
                          variant="ghost"
                          disabled={busyId === user.id}
                          onClick={() => {
                            const password = window.prompt("输入新密码（至少 6 位，不能为纯数字）", "");
                            if (!password) return;
                            void patch(user.id, { password });
                          }}
                        >
                          重置密码
                        </Button>
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </div>
  );
}

function Field({
  label,
  children,
  className,
}: {
  label: string;
  children: ReactNode;
  className?: string;
}) {
  return (
    <label className={cn("block", className)}>
      <span className="mb-1 block text-xs text-muted">{label}</span>
      {children}
    </label>
  );
}
