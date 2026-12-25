"use client";

import { useCallback, useEffect, useState, type FormEvent } from "react";
import {
  adminCreateWorkspace,
  adminDeleteWorkspace,
  adminListWorkspaces,
  adminPatchWorkspace,
} from "@/lib/api";
import type { WorkspaceOut } from "@/lib/types";
import { Button } from "@/components/ui/button";
import { Input, Textarea } from "@/components/ui/input";
import { useActionDialog } from "@/components/ui/action-dialog";

export function WorkspacesPanel() {
  const dialog = useActionDialog();
  const [workspaces, setWorkspaces] = useState<WorkspaceOut[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [showCreate, setShowCreate] = useState(false);
  const [form, setForm] = useState({ slug: "", name: "", description: "", is_default: false });

  const reload = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      setWorkspaces(await adminListWorkspaces());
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
    try {
      await adminCreateWorkspace({
        slug: form.slug.trim(),
        name: form.name.trim(),
        description: form.description.trim() || undefined,
        is_default: form.is_default,
      });
      setShowCreate(false);
      setForm({ slug: "", name: "", description: "", is_default: false });
      await reload();
    } catch (err) {
      setError(err instanceof Error ? err.message : "创建失败");
    }
  }

  async function onRename(ws: WorkspaceOut) {
    const name = await dialog.prompt({
      title: "重命名工作区",
      defaultValue: ws.name,
      placeholder: "输入工作区名称",
      required: true,
    });
    if (!name || name === ws.name) return;
    try {
      await adminPatchWorkspace(ws.id, { name: name.trim() });
      await reload();
    } catch (err) {
      setError(err instanceof Error ? err.message : "更新失败");
    }
  }

  async function onDelete(ws: WorkspaceOut) {
    if (ws.is_default) {
      setError("默认工作区不可删除");
      return;
    }
    const ok = await dialog.confirm({
      title: "删除工作区",
      description: `确认删除工作区「${ws.name}」？`,
      confirmText: "删除",
      destructive: true,
    });
    if (!ok) return;
    try {
      await adminDeleteWorkspace(ws.id);
      await reload();
    } catch (err) {
      setError(err instanceof Error ? err.message : "删除失败");
    }
  }

  return (
    <div className="flex h-full min-h-0 flex-col">
      <header className="flex items-center justify-between border-b border-line px-5 py-3">
        <div>
          <h2 className="text-sm font-semibold text-ink">工作区管理</h2>
          <p className="mt-0.5 text-xs text-muted">隔离会话与后续工程/数据源配置</p>
        </div>
        <Button type="button" size="sm" onClick={() => setShowCreate((v) => !v)}>
          {showCreate ? "取消" : "新建工作区"}
        </Button>
      </header>

      <div className="thin-scroll min-h-0 flex-1 overflow-y-auto p-5">
        {error ? <p className="mb-3 text-xs text-over">{error}</p> : null}

        {showCreate ? (
          <form onSubmit={onCreate} className="mb-5 space-y-3 rounded-xl border border-line p-4">
            <label className="block">
              <span className="mb-1 block text-xs text-muted">Slug</span>
              <Input value={form.slug} onChange={(e) => setForm({ ...form, slug: e.target.value })} required />
            </label>
            <label className="block">
              <span className="mb-1 block text-xs text-muted">名称</span>
              <Input value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })} required />
            </label>
            <label className="block">
              <span className="mb-1 block text-xs text-muted">描述</span>
              <Textarea value={form.description} onChange={(e) => setForm({ ...form, description: e.target.value })} />
            </label>
            <label className="flex items-center gap-2 text-xs text-ink-2">
              <input
                type="checkbox"
                checked={form.is_default}
                onChange={(e) => setForm({ ...form, is_default: e.target.checked })}
              />
              设为默认工作区
            </label>
            <Button type="submit">创建</Button>
          </form>
        ) : null}

        {loading ? (
          <p className="text-sm text-muted">加载中…</p>
        ) : (
          <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
            {workspaces.map((ws) => (
              <article key={ws.id} className="rounded-xl border border-line p-4">
                <div className="flex items-start justify-between gap-2">
                  <div className="min-w-0">
                    <h3 className="truncate text-sm font-medium text-ink">{ws.name}</h3>
                    <p className="mt-0.5 font-mono text-[11px] text-faint">{ws.slug}</p>
                  </div>
                  {ws.is_default ? (
                    <span className="shrink-0 rounded-md bg-fill px-1.5 py-0.5 text-[10px] text-ink-2">默认</span>
                  ) : null}
                </div>
                <p className="mt-2 line-clamp-2 text-xs text-muted">{ws.description || "暂无描述"}</p>
                <div className="mt-3 grid grid-cols-2 gap-2">
                  <div className="rounded-lg bg-surface px-2.5 py-2">
                    <p className="text-[11px] text-muted">代码工程数</p>
                    <p className="mt-0.5 text-sm font-medium text-ink">{ws.repo_count}</p>
                  </div>
                  <div className="rounded-lg bg-surface px-2.5 py-2">
                    <p className="text-[11px] text-muted">数据源数</p>
                    <p className="mt-0.5 text-sm font-medium text-ink">{ws.datasource_count}</p>
                  </div>
                </div>
                <div className="mt-3 flex gap-1">
                  <Button type="button" size="sm" variant="outline" onClick={() => void onRename(ws)}>
                    编辑
                  </Button>
                  <Button
                    type="button"
                    size="sm"
                    variant="ghost"
                    disabled={ws.is_default}
                    onClick={() => void onDelete(ws)}
                  >
                    删除
                  </Button>
                </div>
              </article>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}
