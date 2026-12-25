"use client";

import { useCallback, useEffect, useMemo, useState, type FormEvent, type ReactNode } from "react";
import { Check, Copy, Eye, EyeOff, Pencil, RefreshCw, X } from "lucide-react";
import {
  adminCreateUser,
  adminListUsers,
  adminPatchUser,
} from "@/lib/api";
import { ROLE_LABEL } from "@/lib/auth";
import { evaluatePasswordStrength, generateStrongPassword } from "@/lib/password";
import type { UserDataScope, UserOut, UserRole } from "@/lib/types";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { cn } from "@/lib/utils";
import { useActionDialog } from "@/components/ui/action-dialog";

const ROLES: UserRole[] = ["admin", "developer", "support", "operator"];

type DataScopeType = UserDataScope["scope_type"];

const SCOPE_TYPE_OPTIONS: { value: DataScopeType; label: string }[] = [
  { value: "all", label: "全局 / 服务商" },
  { value: "warehouse", label: "仓库视角" },
  { value: "seller", label: "卖家视角" },
];

interface DataScopeFormState {
  scope_type: DataScopeType;
  tenant_ids: string;
  warehouse_ids: string;
  seller_ids: string;
}

function emptyDataScopeForm(): DataScopeFormState {
  return {
    scope_type: "all",
    tenant_ids: "",
    warehouse_ids: "",
    seller_ids: "",
  };
}

function parseCsvList(raw: string): string[] {
  const seen = new Set<string>();
  const items: string[] = [];
  for (const part of raw.split(/[,，\s]+/)) {
    const trimmed = part.trim();
    if (trimmed && !seen.has(trimmed)) {
      seen.add(trimmed);
      items.push(trimmed);
    }
  }
  return items;
}

function resolveUserDataScope(user: UserOut): UserDataScope {
  if (user.data_scope) {
    return {
      scope_type: user.data_scope.scope_type ?? "all",
      tenant_ids: user.data_scope.tenant_ids ?? [],
      warehouse_ids: user.data_scope.warehouse_ids ?? [],
      seller_ids: user.data_scope.seller_ids ?? [],
    };
  }
  return {
    scope_type: "all",
    tenant_ids: user.allowed_tenants ?? [],
    warehouse_ids: [],
    seller_ids: [],
  };
}

function formFromUserDataScope(user: UserOut): DataScopeFormState {
  const scope = resolveUserDataScope(user);
  return {
    scope_type: scope.scope_type,
    tenant_ids: scope.tenant_ids.join(", "),
    warehouse_ids: scope.warehouse_ids.join(", "),
    seller_ids: scope.seller_ids.join(", "),
  };
}

function buildDataScopePayload(form: DataScopeFormState): UserDataScope {
  const tenant_ids = parseCsvList(form.tenant_ids);
  const warehouse_ids = form.scope_type === "warehouse" ? parseCsvList(form.warehouse_ids) : [];
  const seller_ids = form.scope_type === "seller" ? parseCsvList(form.seller_ids) : [];

  if (form.scope_type === "warehouse" && warehouse_ids.length === 0) {
    throw new Error("仓库视角请至少填写一个仓库 ID");
  }
  if (form.scope_type === "seller" && seller_ids.length === 0) {
    throw new Error("卖家视角请至少填写一个卖家 ID");
  }

  return {
    scope_type: form.scope_type,
    tenant_ids,
    warehouse_ids,
    seller_ids,
  };
}

function formatDataScopeSummary(user: UserOut): string {
  const scope = resolveUserDataScope(user);
  if (scope.scope_type === "all") {
    return scope.tenant_ids.length > 0
      ? `全局 · 服务商 ${scope.tenant_ids.join(",")}`
      : "全局（不限服务商）";
  }

  const parts = [scope.scope_type === "warehouse" ? "仓库视角" : "卖家视角"];
  parts.push(scope.tenant_ids.length > 0 ? `服务商 ${scope.tenant_ids.join(",")}` : "不限服务商");
  if (scope.scope_type === "warehouse" && scope.warehouse_ids.length > 0) {
    parts.push(`仓库 ${scope.warehouse_ids.join(",")}`);
  }
  if (scope.scope_type === "seller" && scope.seller_ids.length > 0) {
    parts.push(`卖家 ${scope.seller_ids.join(",")}`);
  }
  return parts.join(" · ");
}

export function UsersPanel() {
  const dialog = useActionDialog();
  const [users, setUsers] = useState<UserOut[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [showCreate, setShowCreate] = useState(false);
  const [editingUser, setEditingUser] = useState<UserOut | null>(null);
  const [form, setForm] = useState({
    username: "",
    display_name: "",
    password: "",
    role: "operator" as UserRole,
    ...emptyDataScopeForm(),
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
      const data_scope = buildDataScopePayload(form);
      await adminCreateUser({
        username: form.username.trim(),
        display_name: form.display_name.trim(),
        password: form.password,
        role: form.role,
        allowed_tenants: data_scope.tenant_ids,
        data_scope,
      });
      setShowCreate(false);
      setForm({
        username: "",
        display_name: "",
        password: "",
        role: "operator",
        ...emptyDataScopeForm(),
      });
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
          <p className="mt-0.5 text-xs text-muted">管理登录账号、角色、数据视角与启停状态</p>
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
            <div className="md:col-span-2">
              <DataScopeFields
                value={form}
                onChange={(next) => setForm((prev) => ({ ...prev, ...next }))}
              />
            </div>
            <div className="md:col-span-2">
              <Button type="submit">创建</Button>
            </div>
          </form>
        ) : null}

        {loading ? (
          <p className="text-sm text-muted">加载中…</p>
        ) : (
          <div className="overflow-x-auto rounded-xl border border-line">
            <table className="w-full text-left text-[13px]">
              <thead className="bg-surface text-xs text-muted">
                <tr>
                  <th className="px-3 py-2 font-medium">账号</th>
                  <th className="px-3 py-2 font-medium">显示名</th>
                  <th className="px-3 py-2 font-medium">角色</th>
                  <th className="px-3 py-2 font-medium">数据视角</th>
                  <th className="px-3 py-2 font-medium">状态</th>
                  <th className="px-3 py-2 font-medium">操作</th>
                </tr>
              </thead>
              <tbody>
                {users.map((user) => {
                  const scopeSummary = formatDataScopeSummary(user);
                  return (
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
                        <span
                          className="inline-flex max-w-[300px] items-center truncate rounded border border-line bg-surface px-2 py-0.5 text-[11px] text-ink-2"
                          title={scopeSummary}
                        >
                          {scopeSummary}
                        </span>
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
                            onClick={() => setEditingUser(user)}
                          >
                            <Pencil className="size-3.5" />
                            编辑
                          </Button>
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
                            onClick={async () => {
                              const password = await dialog.prompt({
                                title: "重置用户密码",
                                description: "输入新密码（至少 6 位，不能为纯数字）",
                                inputType: "password",
                                placeholder: "请输入新密码",
                                required: true,
                              });
                              if (!password) return;
                              void patch(user.id, { password });
                            }}
                          >
                            重置密码
                          </Button>
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </div>

      {editingUser ? (
        <EditUserDialog
          key={editingUser.id}
          user={editingUser}
          onClose={() => setEditingUser(null)}
          onSaved={() => {
            setEditingUser(null);
            void reload();
          }}
        />
      ) : null}
    </div>
  );
}

function DataScopeFields({
  value,
  onChange,
}: {
  value: DataScopeFormState;
  onChange: (next: DataScopeFormState) => void;
}) {
  return (
    <div className="space-y-2.5 rounded-lg border border-line bg-surface/40 p-3">
      <div className="flex items-center justify-between gap-2">
        <span className="text-xs font-medium text-ink-2">数据范围配置</span>
        <span className="text-[11px] text-faint">用于控制 SQL 护栏查询隔离维度</span>
      </div>
      <div className="grid gap-3 md:grid-cols-2">
        <Field label="数据视角">
          <select
            className="h-9 w-full rounded-md border border-border bg-card px-3 text-sm"
            value={value.scope_type}
            onChange={(e) => onChange({ ...value, scope_type: e.target.value as DataScopeType })}
          >
            {SCOPE_TYPE_OPTIONS.map((opt) => (
              <option key={opt.value} value={opt.value}>
                {opt.label}
              </option>
            ))}
          </select>
        </Field>
        <Field label="服务商 ID（逗号分隔，留空不限）">
          <Input
            value={value.tenant_ids}
            onChange={(e) => onChange({ ...value, tenant_ids: e.target.value })}
            placeholder="支持逗号分隔多个服务商 ID，如 1008, 1009（留空不限）"
            className="font-mono text-xs"
          />
        </Field>
        {value.scope_type === "warehouse" ? (
          <Field label="仓库 ID（逗号分隔）" className="md:col-span-2">
            <Input
              value={value.warehouse_ids}
              onChange={(e) => onChange({ ...value, warehouse_ids: e.target.value })}
              placeholder="如 10004, 10005"
              className="font-mono text-xs"
            />
          </Field>
        ) : null}
        {value.scope_type === "seller" ? (
          <Field label="卖家 ID（逗号分隔）" className="md:col-span-2">
            <Input
              value={value.seller_ids}
              onChange={(e) => onChange({ ...value, seller_ids: e.target.value })}
              placeholder="如 SELLER_A, SELLER_B"
              className="font-mono text-xs"
            />
          </Field>
        ) : null}
      </div>
    </div>
  );
}

function EditUserDialog({
  user,
  onClose,
  onSaved,
}: {
  user: UserOut;
  onClose: () => void;
  onSaved: () => void;
}) {
  const [displayName, setDisplayName] = useState(user.display_name);
  const [role, setRole] = useState<UserRole>(user.role);
  const [isActive, setIsActive] = useState(user.is_active);
  const [scopeForm, setScopeForm] = useState<DataScopeFormState>(() => formFromUserDataScope(user));
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || saving) return;
      onClose();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [onClose, saving]);

  async function onSubmit(event: FormEvent) {
    event.preventDefault();
    setError(null);
    const trimmedName = displayName.trim();
    if (!trimmedName) {
      setError("显示名不能为空。");
      return;
    }
    setSaving(true);
    try {
      const data_scope = buildDataScopePayload(scopeForm);
      await adminPatchUser(user.id, {
        display_name: trimmedName,
        role,
        is_active: isActive,
        allowed_tenants: data_scope.tenant_ids,
        data_scope,
      });
      onSaved();
    } catch (err) {
      setError(err instanceof Error ? err.message : "保存失败");
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/30 p-4">
      <form
        onSubmit={onSubmit}
        className="thin-scroll flex max-h-[90vh] w-full max-w-lg flex-col overflow-y-auto rounded-lg border border-line-strong bg-canvas"
      >
        <header className="flex items-center justify-between border-b border-line px-4 py-3">
          <div>
            <h3 className="text-sm font-medium text-ink">编辑账号</h3>
            <p className="mt-0.5 font-mono text-[11px] text-muted">{user.username}</p>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="rounded p-1 text-muted hover:bg-fill hover:text-ink"
            aria-label="关闭"
          >
            <X className="size-4" />
          </button>
        </header>

        <div className="space-y-3 px-4 py-4">
          <div className="grid gap-3 sm:grid-cols-2">
            <Field label="显示名">
              <Input value={displayName} onChange={(e) => setDisplayName(e.target.value)} required />
            </Field>
            <Field label="角色">
              <select
                className="h-9 w-full rounded-md border border-border bg-card px-3 text-sm"
                value={role}
                onChange={(e) => setRole(e.target.value as UserRole)}
              >
                {ROLES.map((r) => (
                  <option key={r} value={r}>
                    {ROLE_LABEL[r]}
                  </option>
                ))}
              </select>
            </Field>
          </div>

          <DataScopeFields value={scopeForm} onChange={setScopeForm} />

          <label className="flex items-center gap-2 text-xs text-ink-2">
            <input
              type="checkbox"
              checked={isActive}
              onChange={(e) => setIsActive(e.target.checked)}
            />
            启用该账号
          </label>

          {error ? <p className="text-xs text-over">{error}</p> : null}
        </div>

        <footer className="flex items-center justify-end gap-2 border-t border-line px-4 py-3">
          <Button type="button" variant="outline" size="sm" onClick={onClose} disabled={saving}>
            取消
          </Button>
          <Button type="submit" size="sm" disabled={saving}>
            {saving ? "保存中…" : "保存"}
          </Button>
        </footer>
      </form>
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
