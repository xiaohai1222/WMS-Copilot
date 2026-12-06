"use client";

import { useCallback, useEffect, useState, type FormEvent } from "react";
import { useAuth } from "@/components/providers/auth-provider";
import { Button } from "@/components/ui/button";
import { Input, Textarea } from "@/components/ui/input";
import { fetchCases, patchCase } from "@/lib/api";
import type { CaseOut, CaseStatus } from "@/lib/types";
import { cn } from "@/lib/utils";

const CATEGORY_LABEL: Record<string, string> = {
  logistics: "物流",
  inventory: "库存",
  billing: "计费",
  order: "订单",
  general: "综合",
};

const STATUS_FILTERS: { value: "" | CaseStatus; label: string }[] = [
  { value: "", label: "全部状态" },
  { value: "pending_review", label: "待审核" },
  { value: "published", label: "已发布" },
  { value: "rejected", label: "已驳回" },
  { value: "draft", label: "草稿" },
  { value: "archived", label: "已下架" },
];

const STATUS_LABEL: Record<string, string> = {
  draft: "草稿",
  pending_review: "待审核",
  published: "已发布",
  rejected: "已驳回",
  archived: "已下架",
};

export function CasesPanel() {
  const { workspaceId } = useAuth();
  const [cases, setCases] = useState<CaseOut[]>([]);
  const [total, setTotal] = useState(0);
  const [status, setStatus] = useState<"" | CaseStatus>("pending_review");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [busyId, setBusyId] = useState<number | null>(null);
  const [editingId, setEditingId] = useState<number | null>(null);
  const [editForm, setEditForm] = useState({
    title: "",
    category: "general",
    symptom: "",
    resolution: "",
  });

  const reload = useCallback(
    async (signal?: AbortSignal) => {
      setLoading(true);
      setError(null);
      try {
        const result = await fetchCases({
          workspaceId: workspaceId ?? undefined,
          status: status || undefined,
          limit: 100,
          signal,
        });
        setCases(result.cases);
        setTotal(result.total);
      } catch (err) {
        if (signal?.aborted) return;
        setError(err instanceof Error ? err.message : "案例列表加载失败");
        setCases([]);
        setTotal(0);
      } finally {
        if (!signal?.aborted) setLoading(false);
      }
    },
    [workspaceId, status],
  );

  useEffect(() => {
    let cancelled = false;
    const controller = new AbortController();
    queueMicrotask(() => {
      if (!cancelled) void reload(controller.signal);
    });
    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [reload]);

  async function updateStatus(caseId: number, nextStatus: CaseStatus) {
    setBusyId(caseId);
    setError(null);
    try {
      await patchCase(caseId, { status: nextStatus });
      await reload();
    } catch (err) {
      setError(err instanceof Error ? err.message : "状态更新失败");
    } finally {
      setBusyId(null);
    }
  }

  function startEdit(item: CaseOut) {
    setEditingId(item.id);
    setEditForm({
      title: item.title,
      category: item.category || "general",
      symptom: item.symptom,
      resolution: item.resolution,
    });
  }

  async function onSaveEdit(event: FormEvent) {
    event.preventDefault();
    if (editingId == null) return;
    setBusyId(editingId);
    setError(null);
    try {
      await patchCase(editingId, {
        title: editForm.title.trim(),
        category: editForm.category,
        symptom: editForm.symptom.trim(),
        resolution: editForm.resolution.trim(),
      });
      setEditingId(null);
      await reload();
    } catch (err) {
      setError(err instanceof Error ? err.message : "案例保存失败");
    } finally {
      setBusyId(null);
    }
  }

  return (
    <div className="flex h-full min-h-0 flex-col">
      <header className="border-b border-line px-5 py-3">
        <h2 className="text-sm font-semibold text-ink">案例审核</h2>
        <p className="mt-0.5 text-xs text-muted">按状态筛选，支持通过 / 驳回 / 下架 / 编辑</p>
      </header>

      <div className="shrink-0 border-b border-line px-5 py-3">
        <div className="flex flex-wrap gap-1.5">
          {STATUS_FILTERS.map((item) => (
            <button
              key={item.value || "all"}
              type="button"
              onClick={() => setStatus(item.value)}
              className={cn(
                "rounded-md border px-2.5 py-1 text-[12px]",
                status === item.value
                  ? "border-line-strong bg-fill text-ink"
                  : "border-line text-muted hover:bg-fill/50",
              )}
            >
              {item.label}
            </button>
          ))}
        </div>
        <p className="mt-2 text-[11px] text-muted">共 {total} 条</p>
      </div>

      <div className="thin-scroll min-h-0 flex-1 overflow-y-auto p-5">
        {error ? <p className="mb-3 text-xs text-over">{error}</p> : null}
        {loading ? <p className="text-sm text-muted">加载中…</p> : null}

        {!loading && cases.length === 0 ? (
          <p className="rounded-md border border-line px-3 py-6 text-center text-xs text-muted">
            当前筛选下暂无案例
          </p>
        ) : null}

        <ul className="space-y-3">
          {cases.map((item) => {
            const busy = busyId === item.id;
            const editing = editingId === item.id;
            return (
              <li key={item.id} className="rounded-md border border-line p-4">
                <div className="flex flex-wrap items-start justify-between gap-2">
                  <div className="min-w-0">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="text-[13px] font-medium text-ink">{item.title}</span>
                      <span className="rounded border border-line px-1.5 py-0.5 text-[11px] text-muted">
                        {STATUS_LABEL[item.status] ?? item.status}
                      </span>
                      <span className="rounded border border-line px-1.5 py-0.5 text-[11px] text-muted">
                        {CATEGORY_LABEL[item.category] ?? item.category}
                      </span>
                    </div>
                    <p className="mt-1 text-[11px] text-muted">
                      命中 {item.hit_count} · 批注 {item.notes_count ?? 0} · #{item.id}
                    </p>
                  </div>
                  <div className="flex flex-wrap gap-1.5">
                    {item.status === "pending_review" || item.status === "draft" ? (
                      <Button
                        type="button"
                        size="sm"
                        disabled={busy}
                        onClick={() => void updateStatus(item.id, "published")}
                      >
                        通过
                      </Button>
                    ) : null}
                    {item.status === "pending_review" ? (
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        disabled={busy}
                        onClick={() => void updateStatus(item.id, "rejected")}
                      >
                        驳回
                      </Button>
                    ) : null}
                    {item.status === "published" ? (
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        disabled={busy}
                        onClick={() => void updateStatus(item.id, "archived")}
                      >
                        下架
                      </Button>
                    ) : null}
                    {item.status === "archived" || item.status === "rejected" ? (
                      <Button
                        type="button"
                        size="sm"
                        variant="secondary"
                        disabled={busy}
                        onClick={() => void updateStatus(item.id, "published")}
                      >
                        重新发布
                      </Button>
                    ) : null}
                    <Button
                      type="button"
                      size="sm"
                      variant="ghost"
                      disabled={busy}
                      onClick={() => (editing ? setEditingId(null) : startEdit(item))}
                    >
                      {editing ? "取消编辑" : "编辑"}
                    </Button>
                  </div>
                </div>

                {!editing ? (
                  <div className="mt-3 grid gap-2 text-[12px] text-ink-2 md:grid-cols-2">
                    <p className="line-clamp-3 whitespace-pre-wrap">
                      <span className="text-muted">现象：</span>
                      {item.symptom}
                    </p>
                    <p className="line-clamp-3 whitespace-pre-wrap">
                      <span className="text-muted">方案：</span>
                      {item.resolution}
                    </p>
                  </div>
                ) : (
                  <form onSubmit={onSaveEdit} className="mt-3 space-y-3 border-t border-line pt-3">
                    <label className="block">
                      <span className="mb-1 block text-xs text-muted">标题</span>
                      <Input
                        value={editForm.title}
                        onChange={(e) => setEditForm({ ...editForm, title: e.target.value })}
                        required
                      />
                    </label>
                    <label className="block">
                      <span className="mb-1 block text-xs text-muted">分类</span>
                      <select
                        className="h-9 w-full rounded-md border border-border bg-card px-3 text-sm"
                        value={editForm.category}
                        onChange={(e) => setEditForm({ ...editForm, category: e.target.value })}
                      >
                        {Object.entries(CATEGORY_LABEL).map(([value, label]) => (
                          <option key={value} value={value}>
                            {label}
                          </option>
                        ))}
                      </select>
                    </label>
                    <label className="block">
                      <span className="mb-1 block text-xs text-muted">现象</span>
                      <Textarea
                        value={editForm.symptom}
                        onChange={(e) => setEditForm({ ...editForm, symptom: e.target.value })}
                        required
                        rows={3}
                      />
                    </label>
                    <label className="block">
                      <span className="mb-1 block text-xs text-muted">方案</span>
                      <Textarea
                        value={editForm.resolution}
                        onChange={(e) => setEditForm({ ...editForm, resolution: e.target.value })}
                        required
                        rows={3}
                      />
                    </label>
                    <Button type="submit" size="sm" disabled={busy}>
                      {busy ? "保存中…" : "保存修改"}
                    </Button>
                  </form>
                )}
              </li>
            );
          })}
        </ul>
      </div>
    </div>
  );
}
