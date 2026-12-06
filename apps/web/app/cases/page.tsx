"use client";

import { Suspense, useCallback, useEffect, useMemo, useState, type FormEvent } from "react";
import { useRouter, useSearchParams } from "next/navigation";
import { BookMarked, Plus, Search } from "lucide-react";
import { CaseDetailDrawer, CATEGORY_LABEL } from "@/components/cases/case-detail-drawer";
import { useAuth } from "@/components/providers/auth-provider";
import { Button } from "@/components/ui/button";
import { Input, Textarea } from "@/components/ui/input";
import { createCase, fetchCases } from "@/lib/api";
import type { CaseOut } from "@/lib/types";
import { cn } from "@/lib/utils";

const CATEGORIES = [
  { value: "", label: "全部分类" },
  { value: "logistics", label: "物流" },
  { value: "inventory", label: "库存" },
  { value: "billing", label: "计费" },
  { value: "order", label: "订单" },
  { value: "general", label: "综合" },
] as const;

/** 剥离常见 Markdown 标记，得到可读纯文本 */
function stripMarkdown(text: string): string {
  return text
    .replace(/\r\n/g, "\n")
    .replace(/^#{1,6}\s+/gm, "")
    .replace(/^>\s?/gm, "")
    .replace(/^\s*[-*+]\s+/gm, "")
    .replace(/[*_`~]/g, "")
    .replace(/\[([^\]]+)\]\([^)]+\)/g, "$1")
    .replace(/[ \t]+\n/g, "\n")
    .replace(/[ \t]{2,}/g, " ")
    .trim();
}

function firstPlainLine(text: string): string {
  const plain = stripMarkdown(text);
  const line = plain.split("\n").map((part) => part.trim()).find(Boolean);
  return line ?? plain;
}

/** symptom 与 title 重合时改用 resolution 首行，避免副标题重复 */
function caseSummaryLine(item: CaseOut): string {
  const title = item.title.trim();
  const symptomLine = firstPlainLine(item.symptom);
  const resolutionLine = firstPlainLine(item.resolution);
  const titleNorm = title.toLowerCase();
  const symptomNorm = symptomLine.toLowerCase();
  const overlaps =
    !symptomLine ||
    symptomNorm === titleNorm ||
    (titleNorm.length >= 4 && symptomNorm.includes(titleNorm)) ||
    (symptomNorm.length >= 4 && titleNorm.includes(symptomNorm));

  if (overlaps && resolutionLine) return resolutionLine;
  return symptomLine || resolutionLine;
}

function formatUpdatedAt(value: string): string {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleString("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
}

function CasesPageInner() {
  const { status, token, user, workspaceId, requireAuth } = useAuth();
  const router = useRouter();
  const searchParams = useSearchParams();
  const urlCaseId = useMemo(() => {
    const raw = searchParams.get("id");
    if (!raw) return null;
    const parsed = Number.parseInt(raw, 10);
    return Number.isFinite(parsed) && parsed > 0 ? parsed : null;
  }, [searchParams]);

  const [cases, setCases] = useState<CaseOut[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [category, setCategory] = useState("");
  const [keyword, setKeyword] = useState("");
  const [query, setQuery] = useState("");
  const activeCaseId = urlCaseId;
  const drawerOpen = urlCaseId != null;
  const [showCreate, setShowCreate] = useState(false);
  const [creating, setCreating] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [form, setForm] = useState({
    title: "",
    category: "general",
    symptom: "",
    resolution: "",
  });

  const canCreate = user?.role === "developer" || user?.role === "admin";

  useEffect(() => {
    if (status === "ready" && requireAuth && !token) {
      router.replace("/login");
    }
  }, [status, requireAuth, token, router]);

  const reload = useCallback(async (signal?: AbortSignal, opts?: { silent?: boolean }) => {
    const silent = opts?.silent === true;
    if (!silent) {
      setLoading(true);
      setError(null);
    }
    try {
      const result = await fetchCases({
        workspaceId: workspaceId ?? undefined,
        status: "published",
        category: category || undefined,
        q: query || undefined,
        limit: 100,
        signal,
      });
      setCases(result.cases);
      setTotal(result.total);
    } catch (err) {
      if (signal?.aborted) return;
      if (!silent) {
        setError(err instanceof Error ? err.message : "案例列表加载失败");
        setCases([]);
        setTotal(0);
      }
    } finally {
      if (!silent && !signal?.aborted) setLoading(false);
    }
  }, [workspaceId, category, query]);

  useEffect(() => {
    if (status === "loading") return;
    if (requireAuth && !token) return;
    let cancelled = false;
    const controller = new AbortController();
    queueMicrotask(() => {
      if (!cancelled) void reload(controller.signal);
    });
    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [status, requireAuth, token, reload]);

  function openCase(id: number) {
    const params = new URLSearchParams(searchParams.toString());
    params.set("id", String(id));
    router.replace(`/cases?${params.toString()}`, { scroll: false });
  }

  function handleDrawerChange(open: boolean) {
    if (!open) {
      const params = new URLSearchParams(searchParams.toString());
      params.delete("id");
      const qs = params.toString();
      router.replace(qs ? `/cases?${qs}` : "/cases", { scroll: false });
    }
  }

  function onSearch(event: FormEvent) {
    event.preventDefault();
    setQuery(keyword.trim());
  }

  async function onCreate(event: FormEvent) {
    event.preventDefault();
    if (!canCreate) return;
    setCreating(true);
    setError(null);
    setNotice(null);
    try {
      const created = await createCase({
        title: form.title.trim(),
        category: form.category,
        symptom: form.symptom.trim(),
        resolution: form.resolution.trim(),
        workspace_id: workspaceId ?? undefined,
        tags: form.category !== "general" ? [form.category] : [],
      });
      setShowCreate(false);
      setForm({ title: "", category: "general", symptom: "", resolution: "" });
      await reload();
      if (created.status === "published") {
        openCase(created.id);
        setNotice(null);
      } else {
        setNotice("案例已提交，等待超管审核通过后会出现在公共库。");
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "创建案例失败");
    } finally {
      setCreating(false);
    }
  }

  if (status === "loading" || (requireAuth && !token)) {
    return (
      <div className="flex h-full items-center justify-center text-sm text-muted">校验登录态…</div>
    );
  }

  return (
    <div className="flex h-full min-h-0 flex-col bg-canvas">
      <header className="flex shrink-0 flex-wrap items-center gap-3 border-b border-line px-5 py-3">
        <h1 className="min-w-0 flex-1 text-[14px] font-medium text-ink">案例库</h1>
        <p className="text-[12px] text-muted">已发布 {total} 条</p>
        {canCreate ? (
          <Button type="button" size="sm" variant="outline" onClick={() => setShowCreate((v) => !v)}>
            <Plus className="size-3.5" />
            {showCreate ? "取消" : "新建案例"}
          </Button>
        ) : null}
      </header>

      <div className="thin-scroll min-h-0 flex-1 overflow-y-auto px-5 py-4">
        <div className="mx-auto w-full max-w-5xl">
          <div className="mb-3 flex flex-wrap items-center gap-2">
            <div className="flex min-w-0 flex-1 flex-wrap gap-1.5">
              {CATEGORIES.map((item) => (
                <button
                  key={item.value || "all"}
                  type="button"
                  onClick={() => setCategory(item.value)}
                  className={cn(
                    "rounded-md border px-2.5 py-1 text-[12px]",
                    category === item.value
                      ? "border-line-strong bg-fill text-ink"
                      : "border-line text-muted hover:bg-fill/50",
                  )}
                >
                  {item.label}
                </button>
              ))}
            </div>
            <form onSubmit={onSearch} className="flex w-full gap-2 sm:w-auto sm:min-w-[240px]">
              <div className="relative min-w-0 flex-1">
                <Search className="pointer-events-none absolute left-2.5 top-1/2 size-3.5 -translate-y-1/2 text-muted" />
                <Input
                  value={keyword}
                  onChange={(e) => setKeyword(e.target.value)}
                  placeholder="搜索标题、现象、方案…"
                  className="pl-8"
                />
              </div>
              <Button type="submit" size="sm" variant="secondary">
                搜索
              </Button>
            </form>
          </div>

          {error ? <p className="mb-3 text-xs text-over">{error}</p> : null}
          {notice ? <p className="mb-3 text-xs text-ink-2">{notice}</p> : null}

          {showCreate && canCreate ? (
            <form
              onSubmit={onCreate}
              className="mb-4 space-y-3 rounded-md border border-line bg-canvas p-4"
            >
              <div className="grid gap-3 md:grid-cols-2">
                <label className="block md:col-span-2">
                  <span className="mb-1 block text-xs text-muted">标题</span>
                  <Input
                    value={form.title}
                    onChange={(e) => setForm({ ...form, title: e.target.value })}
                    required
                    maxLength={200}
                  />
                </label>
                <label className="block">
                  <span className="mb-1 block text-xs text-muted">分类</span>
                  <select
                    className="h-9 w-full rounded-md border border-border bg-card px-3 text-sm"
                    value={form.category}
                    onChange={(e) => setForm({ ...form, category: e.target.value })}
                  >
                    {CATEGORIES.filter((c) => c.value).map((item) => (
                      <option key={item.value} value={item.value}>
                        {item.label}
                      </option>
                    ))}
                  </select>
                </label>
              </div>
              <label className="block">
                <span className="mb-1 block text-xs text-muted">现象</span>
                <Textarea
                  value={form.symptom}
                  onChange={(e) => setForm({ ...form, symptom: e.target.value })}
                  required
                  rows={3}
                />
              </label>
              <label className="block">
                <span className="mb-1 block text-xs text-muted">方案</span>
                <Textarea
                  value={form.resolution}
                  onChange={(e) => setForm({ ...form, resolution: e.target.value })}
                  required
                  rows={3}
                />
              </label>
              <Button type="submit" size="sm" disabled={creating}>
                {creating ? "提交中…" : "提交案例"}
              </Button>
            </form>
          ) : null}

          {loading ? (
            <p className="text-sm text-muted">加载案例…</p>
          ) : cases.length === 0 ? (
            <div className="mx-auto mt-12 max-w-sm rounded-md border border-line px-5 py-8 text-center">
              <span className="mx-auto flex size-9 items-center justify-center rounded-full border border-line bg-fill text-ink-2">
                <BookMarked className="size-4" />
              </span>
              <p className="mt-3 text-[13px] font-medium text-ink">暂无已发布案例</p>
              <p className="mt-1 text-[12px] text-muted">调整筛选条件，或由研发/超管新建沉淀</p>
            </div>
          ) : (
            <div className="overflow-x-auto rounded-md border border-line">
              <table className="w-full min-w-[640px] border-collapse text-left text-[13px]">
                <thead>
                  <tr className="border-b border-line bg-fill/40 text-[11px] font-medium text-muted">
                    <th className="px-3 py-2 font-medium">案例标题与方案摘要</th>
                    <th className="w-[72px] px-3 py-2 font-medium">分类</th>
                    <th className="w-[56px] px-3 py-2 text-right font-medium">命中</th>
                    <th className="w-[56px] px-3 py-2 text-right font-medium">批注</th>
                    <th className="w-[108px] px-3 py-2 font-medium">更新时间</th>
                  </tr>
                </thead>
                <tbody>
                  {cases.map((item) => (
                    <tr
                      key={item.id}
                      tabIndex={0}
                      role="button"
                      onClick={() => openCase(item.id)}
                      onKeyDown={(event) => {
                        if (event.key === "Enter" || event.key === " ") {
                          event.preventDefault();
                          openCase(item.id);
                        }
                      }}
                      className="cursor-pointer border-b border-line last:border-b-0 hover:bg-fill/50"
                    >
                      <td className="px-3 py-2.5 align-top">
                        <p className="truncate font-medium text-ink">{item.title}</p>
                        <p className="mt-0.5 line-clamp-1 text-[12px] text-ink-2">
                          {caseSummaryLine(item)}
                        </p>
                      </td>
                      <td className="px-3 py-2.5 align-top text-[12px] text-muted">
                        {CATEGORY_LABEL[item.category] ?? item.category}
                      </td>
                      <td className="px-3 py-2.5 align-top text-right tabular-nums text-muted">
                        {item.hit_count}
                      </td>
                      <td className="px-3 py-2.5 align-top text-right tabular-nums text-muted">
                        {item.notes_count ?? 0}
                      </td>
                      <td className="px-3 py-2.5 align-top whitespace-nowrap text-[12px] text-muted">
                        {formatUpdatedAt(item.updated_at)}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      </div>

      <CaseDetailDrawer
        caseId={activeCaseId}
        open={drawerOpen}
        onOpenChange={handleDrawerChange}
        onUpdated={() => {
          void reload(undefined, { silent: true });
        }}
        userRole={user?.role}
        userDisplayName={user?.display_name}
      />
    </div>
  );
}

export default function CasesPage() {
  return (
    <Suspense
      fallback={
        <div className="flex h-full items-center justify-center text-sm text-muted">加载案例库…</div>
      }
    >
      <CasesPageInner />
    </Suspense>
  );
}
