"use client";

import { useCallback, useEffect, useState, type FormEvent } from "react";
import { FolderGit2, Pencil, Plus, RefreshCw, ScanSearch, Trash2, X } from "lucide-react";
import {
  adminListWorkspaces,
  createAdminRepo,
  deleteAdminRepo,
  listAdminRepos,
  reindexAdminRepo,
  updateAdminRepo,
} from "@/lib/api";
import type { WorkspaceOut, WorkspaceRepo, WorkspaceRepoInput } from "@/lib/types";
import { Button } from "@/components/ui/button";
import { Input, Textarea } from "@/components/ui/input";
import { cn } from "@/lib/utils";
import { useActionDialog } from "@/components/ui/action-dialog";

const LANGUAGE_STACK_OPTIONS: { value: string; label: string }[] = [
  { value: "auto", label: "auto（自动识别）" },
  { value: "java", label: "Java" },
  { value: "python", label: "Python" },
  { value: "typescript", label: "TypeScript" },
  { value: "javascript", label: "JavaScript" },
  { value: "php", label: "PHP" },
  { value: "go", label: "Go" },
  { value: "mixed", label: "Mixed（多语言混合）" },
];

const LANGUAGE_STACK_LABEL: Record<string, string> = {
  auto: "auto",
  java: "Java",
  python: "Python",
  typescript: "TypeScript",
  javascript: "JavaScript",
  php: "PHP",
  go: "Go",
  mixed: "Mixed",
};

/** 语言分布中需过滤的非代码资源后缀 / 占位键 */
const NON_CODE_LANG_KEYS = new Set([
  "png",
  "jpg",
  "jpeg",
  "gif",
  "svg",
  "ico",
  "mp3",
  "mp4",
  "ttf",
  "woff",
  "woff2",
  "eot",
  "other",
  "prefs",
  "index",
  "txt",
  "md",
  "markdown",
]);

const LANGUAGE_SHORT_LABEL: Record<string, string> = {
  java: "Java",
  python: "Python",
  typescript: "TS",
  javascript: "JS",
  vue: "Vue",
  xml: "XML",
  kotlin: "Kotlin",
  go: "Go",
  php: "PHP",
  sql: "SQL",
  yaml: "YAML",
  json: "JSON",
  html: "HTML",
  css: "CSS",
  scss: "SCSS",
  shell: "Shell",
  powershell: "PS",
  properties: "Properties",
  dockerfile: "Docker",
  makefile: "Make",
};

const ENTRY_KIND_LABELS: { key: string; label: string }[] = [
  { key: "http", label: "接口" },
  { key: "scheduled", label: "定时" },
  { key: "mq", label: "MQ" },
  { key: "frontend_route", label: "路由" },
  { key: "frontend_api", label: "API" },
  { key: "bootstrap", label: "启动" },
];

function formatTime(value?: string | null): string {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleString("zh-CN", { hour12: false });
}

function parseIgnorePatterns(raw: string): string[] {
  return raw
    .split(/[,，\n]+/)
    .map((item) => item.trim())
    .filter(Boolean);
}

function formatLangKey(key: string): string {
  const lower = key.toLowerCase();
  if (LANGUAGE_SHORT_LABEL[lower]) return LANGUAGE_SHORT_LABEL[lower];
  if (lower.length <= 3) return lower.toUpperCase();
  return lower.charAt(0).toUpperCase() + lower.slice(1);
}

/** 从 language_distribution 过滤非代码资源，取前 N 个主要代码语言展示名 */
function topCodeLanguages(
  distribution?: Record<string, number> | null,
  limit = 2,
): string[] {
  if (!distribution || typeof distribution !== "object") return [];
  return Object.entries(distribution)
    .filter(([key, count]) => {
      if (typeof count !== "number" || count <= 0) return false;
      return !NON_CODE_LANG_KEYS.has(key.toLowerCase());
    })
    .sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))
    .slice(0, limit)
    .map(([key]) => formatLangKey(key));
}

function formatLanguageStackDisplay(repo: WorkspaceRepo): {
  text: string;
  showAutoBadge: boolean;
} {
  const stack = repo.language_stack || "auto";
  if (stack === "auto") {
    const langs = topCodeLanguages(repo.index_meta?.language_distribution);
    if (langs.length > 0) {
      return { text: langs.join(" / "), showAutoBadge: true };
    }
    return { text: "auto", showAutoBadge: false };
  }
  return {
    text: LANGUAGE_STACK_LABEL[stack] ?? stack,
    showAutoBadge: false,
  };
}

function formatEntryKindSummary(meta: Record<string, unknown>): string | null {
  const raw = meta.entry_counts_by_kind;
  if (raw && typeof raw === "object" && !Array.isArray(raw)) {
    const counts = raw as Record<string, unknown>;
    const parts = ENTRY_KIND_LABELS.flatMap(({ key, label }) => {
      const n = Number(counts[key]);
      if (!Number.isFinite(n) || n <= 0) return [];
      return [`${label} ${n}`];
    });
    if (parts.length > 0) return parts.join(" · ");
  }
  const entryPoints = meta.entry_points;
  if (Array.isArray(entryPoints) && entryPoints.length > 0) {
    return `${entryPoints.length} 入口`;
  }
  return null;
}

function formatTableRwSummary(meta: Record<string, unknown>): string | null {
  const raw = meta.table_rw_summary;
  if (raw && typeof raw === "object" && !Array.isArray(raw)) {
    const rw = raw as { read?: unknown; write?: unknown };
    const readList = Array.isArray(rw.read) ? rw.read : [];
    const writeList = Array.isArray(rw.write) ? rw.write : [];
    const read = readList.length;
    const write = writeList.length;
    if (read > 0 || write > 0) {
      const refs = Array.isArray(meta.table_references) ? meta.table_references.length : 0;
      const unique = new Set(
        [...readList, ...writeList].filter((item): item is string => typeof item === "string"),
      ).size;
      const total = refs > 0 ? refs : unique;
      return `表 ${total}（读${read}/写${write}）`;
    }
  }
  const tableRefs = meta.table_references;
  if (Array.isArray(tableRefs) && tableRefs.length > 0) {
    return `${tableRefs.length} 表`;
  }
  return null;
}

function readIndexCounts(repo: WorkspaceRepo): {
  indexed: boolean;
  fileCount: number;
  entrySummary: string | null;
  tableSummary: string | null;
} {
  const meta = (repo.index_meta ?? {}) as Record<string, unknown>;
  const hasFiles = typeof meta.total_files === "number";
  const indexed = Boolean(repo.last_indexed_at) || hasFiles;
  const fileCount = typeof meta.total_files === "number" ? meta.total_files : 0;
  return {
    indexed,
    fileCount,
    entrySummary: formatEntryKindSummary(meta),
    tableSummary: formatTableRwSummary(meta),
  };
}

interface RepoFormState {
  name: string;
  root_path: string;
  language_stack: string;
  ignore_patterns: string;
  description: string;
  is_active: boolean;
}

function emptyRepoForm(): RepoFormState {
  return {
    name: "",
    root_path: "",
    language_stack: "auto",
    ignore_patterns: "",
    description: "",
    is_active: true,
  };
}

function formFromRepo(repo: WorkspaceRepo): RepoFormState {
  return {
    name: repo.name,
    root_path: repo.root_path,
    language_stack: repo.language_stack || "auto",
    ignore_patterns: (repo.ignore_patterns ?? []).join(", "),
    description: repo.description || "",
    is_active: repo.is_active,
  };
}

function RepoFormDialog({
  workspaceId,
  editing,
  onClose,
  onSaved,
}: {
  workspaceId: number;
  editing: WorkspaceRepo | null;
  onClose: () => void;
  onSaved: () => void;
}) {
  const [form, setForm] = useState<RepoFormState>(() =>
    editing ? formFromRepo(editing) : emptyRepoForm(),
  );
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

  const stackOptions = LANGUAGE_STACK_OPTIONS.some((opt) => opt.value === form.language_stack)
    ? LANGUAGE_STACK_OPTIONS
    : [...LANGUAGE_STACK_OPTIONS, { value: form.language_stack, label: form.language_stack }];

  async function onSubmit(event: FormEvent) {
    event.preventDefault();
    setError(null);

    const name = form.name.trim();
    const root_path = form.root_path.trim();
    const language_stack = form.language_stack.trim() || "auto";
    if (!name) {
      setError("请填写仓库名称");
      return;
    }
    if (!root_path) {
      setError("请填写本机代码目录路径");
      return;
    }

    const payload: WorkspaceRepoInput = {
      name,
      root_path,
      language_stack,
      ignore_patterns: parseIgnorePatterns(form.ignore_patterns),
      description: form.description.trim(),
      is_active: form.is_active,
    };

    setSaving(true);
    try {
      if (editing) {
        await updateAdminRepo(workspaceId, editing.id, payload);
      } else {
        await createAdminRepo(workspaceId, payload);
      }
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
        className="thin-scroll flex max-h-[90vh] w-full max-w-xl flex-col overflow-y-auto rounded-lg border border-line-strong bg-canvas"
      >
        <header className="flex items-center justify-between border-b border-line px-4 py-3">
          <h3 className="text-sm font-medium text-ink">{editing ? "编辑代码仓库" : "新增代码仓库"}</h3>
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
          <label className="block">
            <span className="mb-1 block text-xs text-muted">仓库名称</span>
            <Input
              value={form.name}
              onChange={(e) => setForm({ ...form, name: e.target.value })}
              placeholder="例如 wms-exe-demo"
              maxLength={100}
              required
            />
          </label>

          <label className="block">
            <span className="mb-1 block text-xs text-muted">本机目录路径</span>
            <Input
              value={form.root_path}
              onChange={(e) => setForm({ ...form, root_path: e.target.value })}
              placeholder="data/demo_sandbox_repos/wms-exe-demo 或本机绝对路径"
              className="font-mono text-xs"
              maxLength={500}
              required
            />
            <p className="mt-1 text-[11px] text-faint">
              填写服务进程可访问的本机目录，例如相对路径{" "}
              <code className="font-mono text-ink-2">data/demo_sandbox_repos/wms-exe-demo</code> 或绝对路径{" "}
              <code className="font-mono text-ink-2">D:\repos\wms-core</code>。
            </p>
          </label>

          <label className="block">
            <span className="mb-1 block text-xs text-muted">语言栈</span>
            <select
              value={form.language_stack}
              onChange={(e) => setForm({ ...form, language_stack: e.target.value })}
              className="h-9 w-full rounded-md border border-black/20 bg-card px-2.5 text-xs text-ink outline-none hover:border-black/30 focus-visible:border-accent focus-visible:ring-2 focus-visible:ring-ring/25"
              aria-label="语言栈"
            >
              {stackOptions.map((opt) => (
                <option key={opt.value} value={opt.value}>
                  {opt.label}
                </option>
              ))}
            </select>
          </label>

          <label className="block">
            <span className="mb-1 block text-xs text-muted">忽略规则（逗号分隔，可选）</span>
            <Input
              value={form.ignore_patterns}
              onChange={(e) => setForm({ ...form, ignore_patterns: e.target.value })}
              placeholder="target, dist, *.log, fixtures/*"
              className="font-mono text-xs"
            />
            <p className="mt-1 text-[11px] text-faint">
              系统已内置忽略 .git、node_modules、.env、密钥文件等敏感目录与产物，此处可追加额外过滤规则。
            </p>
          </label>

          <label className="block">
            <span className="mb-1 block text-xs text-muted">职责备注（可选）</span>
            <Textarea
              value={form.description}
              onChange={(e) => setForm({ ...form, description: e.target.value })}
              placeholder="例如：负责波次拣货、订单下发与库内作业状态机源码检索"
              className="min-h-[72px] text-xs"
              maxLength={500}
            />
          </label>

          <label className="flex items-center gap-2 text-xs text-ink-2">
            <input
              type="checkbox"
              checked={form.is_active}
              onChange={(e) => setForm({ ...form, is_active: e.target.checked })}
            />
            {editing ? "启用该代码仓库" : "创建后立即启用"}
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

export function ReposPanel() {
  const dialog = useActionDialog();
  const [workspaces, setWorkspaces] = useState<WorkspaceOut[]>([]);
  const [workspaceId, setWorkspaceId] = useState<number | null>(null);
  const [repos, setRepos] = useState<WorkspaceRepo[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [reindexingId, setReindexingId] = useState<number | null>(null);
  const [formOpen, setFormOpen] = useState(false);
  const [editing, setEditing] = useState<WorkspaceRepo | null>(null);

  const loadRepos = useCallback(async (id: number) => {
    setLoading(true);
    setError(null);
    try {
      setRepos(await listAdminRepos(id));
    } catch (err) {
      setError(err instanceof Error ? err.message : "加载失败");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    let cancelled = false;
    queueMicrotask(async () => {
      try {
        const list = await adminListWorkspaces();
        if (cancelled) return;
        setWorkspaces(list);
        const initial = list.find((ws) => ws.is_default) ?? list[0];
        if (initial) setWorkspaceId(initial.id);
        else setLoading(false);
      } catch (err) {
        if (cancelled) return;
        setError(err instanceof Error ? err.message : "工作区加载失败");
        setLoading(false);
      }
    });
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    if (workspaceId == null) return;
    let cancelled = false;
    queueMicrotask(() => {
      if (!cancelled) {
        setNotice(null);
        void loadRepos(workspaceId);
      }
    });
    return () => {
      cancelled = true;
    };
  }, [workspaceId, loadRepos]);

  async function onToggle(repo: WorkspaceRepo) {
    if (workspaceId == null) return;
    setError(null);
    setNotice(null);
    try {
      const updated = await updateAdminRepo(workspaceId, repo.id, { is_active: !repo.is_active });
      setRepos((prev) => prev.map((item) => (item.id === repo.id ? updated : item)));
    } catch (err) {
      setError(err instanceof Error ? err.message : "更新失败");
    }
  }

  async function onReindex(repo: WorkspaceRepo) {
    if (workspaceId == null) return;
    setReindexingId(repo.id);
    setError(null);
    setNotice(null);
    try {
      const result = await reindexAdminRepo(workspaceId, repo.id);
      setRepos((prev) => prev.map((item) => (item.id === repo.id ? result.repo : item)));
      if (result.ok) {
        setNotice(result.message || `已完成仓库「${repo.name}」索引扫描。`);
      } else {
        setError(result.message || "扫描索引失败");
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "扫描索引失败");
    } finally {
      setReindexingId(null);
    }
  }

  async function onDelete(repo: WorkspaceRepo) {
    if (workspaceId == null) return;
    const ok = await dialog.confirm({
      title: "删除代码仓库",
      description: `确认删除代码仓库「${repo.name}」？`,
      confirmText: "删除",
      destructive: true,
    });
    if (!ok) return;
    setError(null);
    setNotice(null);
    try {
      await deleteAdminRepo(workspaceId, repo.id);
      await loadRepos(workspaceId);
    } catch (err) {
      setError(err instanceof Error ? err.message : "删除失败");
    }
  }

  return (
    <div className="flex h-full min-h-0 flex-col">
      <header className="flex flex-wrap items-center justify-between gap-3 border-b border-line px-5 py-3">
        <div className="flex items-center gap-3">
          <FolderGit2 className="size-4 text-muted" />
          <div>
            <h2 className="text-sm font-semibold text-ink">代码仓库</h2>
            <p className="mt-0.5 text-xs text-muted">
              按工作区绑定只读源码目录，供代码检索工具扫描入口与表引用。
            </p>
          </div>
        </div>
        <div className="flex items-center gap-2">
          <select
            value={workspaceId ?? ""}
            onChange={(e) => setWorkspaceId(Number(e.target.value))}
            className="h-8 rounded-md border border-line-strong bg-canvas px-2 text-xs text-ink outline-none focus-visible:ring-2 focus-visible:ring-ring"
            aria-label="选择工作区"
          >
            {workspaces.map((ws) => (
              <option key={ws.id} value={ws.id}>
                {ws.name}
              </option>
            ))}
          </select>
          <Button
            type="button"
            size="sm"
            variant="outline"
            disabled={workspaceId == null || loading}
            onClick={() => workspaceId != null && void loadRepos(workspaceId)}
          >
            <RefreshCw className="size-3.5" />
            刷新
          </Button>
          <Button
            type="button"
            size="sm"
            disabled={workspaceId == null}
            onClick={() => {
              setEditing(null);
              setFormOpen(true);
            }}
          >
            <Plus className="size-3.5" />
            新增仓库
          </Button>
        </div>
      </header>

      <div className="thin-scroll min-h-0 flex-1 overflow-auto p-5">
        {error ? <p className="mb-3 text-xs text-over">{error}</p> : null}
        {notice ? (
          <p className="mb-3 rounded-md border border-line bg-surface px-3 py-2 text-xs text-ink-2">
            {notice}
          </p>
        ) : null}

        {loading ? (
          <p className="text-sm text-muted">加载中…</p>
        ) : repos.length === 0 ? (
          <p className="text-sm text-muted">当前工作区暂无代码仓库，点击右上角「新增仓库」。</p>
        ) : (
          <div className="overflow-x-auto rounded-md border border-line">
            <table className="w-full min-w-[960px] text-left text-xs">
              <thead className="bg-surface text-muted">
                <tr>
                  <th className="border-b border-line px-3 py-2 font-medium">名称</th>
                  <th className="border-b border-line px-3 py-2 font-medium">本机路径</th>
                  <th className="border-b border-line px-3 py-2 font-medium">语言栈</th>
                  <th className="border-b border-line px-3 py-2 font-medium">索引摘要</th>
                  <th className="border-b border-line px-3 py-2 font-medium">启用</th>
                  <th className="border-b border-line px-3 py-2 text-right font-medium">操作</th>
                </tr>
              </thead>
              <tbody>
                {repos.map((repo) => {
                  const counts = readIndexCounts(repo);
                  const langDisplay = formatLanguageStackDisplay(repo);
                  const isReindexing = reindexingId === repo.id;
                  const summaryParts = [
                    counts.fileCount > 0 ? `${counts.fileCount} 文件` : null,
                    counts.entrySummary,
                    counts.tableSummary,
                  ].filter(Boolean);
                  return (
                    <tr key={repo.id} className="border-b border-line align-top last:border-b-0">
                      <td className="px-3 py-2.5">
                        <p className="font-medium text-ink">{repo.name}</p>
                        <p className="mt-0.5 line-clamp-2 max-w-[240px] text-[11px] text-muted">
                          {repo.description || `更新于 ${formatTime(repo.updated_at)}`}
                        </p>
                      </td>
                      <td className="px-3 py-2.5">
                        <p
                          className="max-w-[260px] truncate font-mono text-[11px] text-ink-2"
                          title={repo.root_path}
                        >
                          {repo.root_path}
                        </p>
                        <p className="mt-0.5 text-[11px] text-faint">
                          {repo.ignore_patterns.length > 0
                            ? `附加忽略 ${repo.ignore_patterns.length} 项`
                            : "仅默认忽略规则"}
                        </p>
                      </td>
                      <td className="px-3 py-2.5">
                        <div className="flex flex-wrap items-center gap-1">
                          <span className="rounded border border-line-strong px-1.5 py-0.5 font-mono text-[11px] text-ink-2">
                            {langDisplay.text}
                          </span>
                          {langDisplay.showAutoBadge ? (
                            <span className="rounded border border-line bg-surface px-1 py-0.5 text-[10px] text-faint">
                              自动
                            </span>
                          ) : null}
                        </div>
                      </td>
                      <td className="px-3 py-2.5">
                        {isReindexing ? (
                          <span className="text-[11px] text-muted">扫描索引中…</span>
                        ) : counts.indexed ? (
                          <div className="space-y-0.5">
                            <p className="text-[11px] text-ink">
                              {summaryParts.length > 0 ? summaryParts.join(" · ") : "已索引"}
                            </p>
                            <p className="text-[11px] text-faint">
                              索引于 {formatTime(repo.last_indexed_at)}
                            </p>
                          </div>
                        ) : (
                          <span className="text-[11px] text-faint">未索引</span>
                        )}
                      </td>
                      <td className="px-3 py-2.5">
                        <button
                          type="button"
                          role="switch"
                          aria-checked={repo.is_active}
                          aria-label={repo.is_active ? "停用代码仓库" : "启用代码仓库"}
                          onClick={() => void onToggle(repo)}
                          className={cn(
                            "relative h-5 w-9 rounded-full border transition-colors",
                            repo.is_active ? "border-primary bg-primary" : "border-line-strong bg-fill",
                          )}
                        >
                          <span
                            className={cn(
                              "absolute top-0.5 size-3.5 rounded-full bg-white transition-all",
                              repo.is_active ? "left-[18px]" : "left-0.5 bg-faint",
                            )}
                          />
                        </button>
                      </td>
                      <td className="px-3 py-2.5">
                        <div className="flex items-center justify-end gap-1">
                          <Button
                            type="button"
                            size="sm"
                            variant="ghost"
                            disabled={isReindexing || !repo.is_active}
                            title={!repo.is_active ? "停用状态下不可扫描索引" : undefined}
                            onClick={() => void onReindex(repo)}
                          >
                            <ScanSearch className="size-3.5" />
                            {isReindexing ? "扫描中…" : "扫描索引"}
                          </Button>
                          <Button
                            type="button"
                            size="sm"
                            variant="ghost"
                            onClick={() => {
                              setEditing(repo);
                              setFormOpen(true);
                            }}
                          >
                            <Pencil className="size-3.5" />
                            编辑
                          </Button>
                          <Button type="button" size="sm" variant="ghost" onClick={() => void onDelete(repo)}>
                            <Trash2 className="size-3.5" />
                            删除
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

      {formOpen && workspaceId != null ? (
        <RepoFormDialog
          key={editing?.id ?? "new"}
          workspaceId={workspaceId}
          editing={editing}
          onClose={() => setFormOpen(false)}
          onSaved={() => {
            setFormOpen(false);
            setNotice(editing ? `已更新代码仓库「${editing.name}」。` : "已新增代码仓库。");
            void loadRepos(workspaceId);
          }}
        />
      ) : null}
    </div>
  );
}
