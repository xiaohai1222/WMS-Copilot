"use client";

import { Fragment, useCallback, useEffect, useMemo, useState } from "react";
import { ChevronDown, ChevronRight, RefreshCw } from "lucide-react";
import { adminListDatasources, adminListDbQueryAudit, adminListWorkspaces } from "@/lib/api";
import type {
  DbQueryAuditListOut,
  DbQueryAuditLogOut,
  WorkspaceDatasourceOut,
  WorkspaceOut,
} from "@/lib/types";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";

/** 审计表专用徽章：强制单行不折行（避免窄列下“拦截/放行”竖排） */
function DecisionBadge({ allowed }: { allowed: boolean }) {
  return (
    <span
      className={cn(
        "inline-flex shrink-0 items-center whitespace-nowrap rounded border px-1.5 py-0.5 text-[11px] font-medium",
        allowed ? "border-line-strong text-ink-2" : "border-over/40 text-over",
      )}
    >
      {allowed ? "放行" : "拦截"}
    </span>
  );
}

function GuardCodeTag({ code }: { code: string }) {
  return (
    <span className="inline-flex shrink-0 items-center whitespace-nowrap rounded border border-line-strong bg-surface px-1.5 py-0.5 font-mono text-[11px] text-ink-2">
      {code}
    </span>
  );
}

type DecisionFilter = "all" | "allowed" | "blocked";

const DECISION_OPTIONS: { id: DecisionFilter; label: string }[] = [
  { id: "all", label: "全部" },
  { id: "allowed", label: "仅放行" },
  { id: "blocked", label: "仅拦截" },
];

const PAGE_SIZE = 50;

function formatTime(value: string): string {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleString("zh-CN", { hour12: false });
}

function sqlSummary(sql: string): string {
  const flat = sql.replace(/\s+/g, " ").trim();
  return flat.length > 70 ? `${flat.slice(0, 70)}…` : flat;
}

function SummaryItem({ label, value }: { label: string; value: string }) {
  return (
    <div className="min-w-0 px-4 py-2.5">
      <p className="text-[11px] text-muted">{label}</p>
      <p className="mt-0.5 font-mono text-sm text-ink">{value}</p>
    </div>
  );
}

function TopGuardItem({ code, count }: { code: string | null; count: number | null }) {
  return (
    <div className="min-w-0 px-4 py-2.5">
      <p className="text-[11px] text-muted">最高频触发护栏</p>
      {code ? (
        <p className="mt-0.5 flex min-w-0 items-baseline gap-1.5 font-mono text-sm text-ink">
          <span className="truncate" title={code}>
            {code}
          </span>
          {count != null ? <span className="shrink-0 whitespace-nowrap text-[11px] text-muted">{count} 次</span> : null}
        </p>
      ) : (
        <p className="mt-0.5 font-mono text-sm text-ink">—</p>
      )}
    </div>
  );
}

export function SqlAuditPanel() {
  const [workspaces, setWorkspaces] = useState<WorkspaceOut[]>([]);
  const [workspaceId, setWorkspaceId] = useState<number | "all">("all");
  const [datasources, setDatasources] = useState<WorkspaceDatasourceOut[]>([]);
  const [datasourceId, setDatasourceId] = useState<number | "all">("all");
  const [decision, setDecision] = useState<DecisionFilter>("all");
  const [offset, setOffset] = useState(0);
  const [data, setData] = useState<DbQueryAuditListOut>({ items: [], total: 0, summary: null });
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [expandedId, setExpandedId] = useState<number | null>(null);
  const [reloadTick, setReloadTick] = useState(0);

  useEffect(() => {
    let cancelled = false;
    queueMicrotask(async () => {
      try {
        const list = await adminListWorkspaces();
        if (!cancelled) setWorkspaces(list);
      } catch {
        /* 工作区列表失败不阻塞审计查询 */
      }
    });
    return () => {
      cancelled = true;
    };
  }, []);

  // 数据源归属工作区：选中具体工作区后才加载其数据源供筛选
  useEffect(() => {
    if (workspaceId === "all") return;
    let cancelled = false;
    queueMicrotask(async () => {
      try {
        const list = await adminListDatasources(workspaceId);
        if (!cancelled) setDatasources(list);
      } catch {
        if (!cancelled) setDatasources([]);
      }
    });
    return () => {
      cancelled = true;
    };
  }, [workspaceId]);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      setData(
        await adminListDbQueryAudit({
          workspaceId: workspaceId === "all" ? undefined : workspaceId,
          datasourceId: workspaceId === "all" || datasourceId === "all" ? undefined : datasourceId,
          decision,
          limit: PAGE_SIZE,
          offset,
        }),
      );
      setExpandedId(null);
    } catch (err) {
      setData({ items: [], total: 0, summary: null });
      setError(err instanceof Error ? err.message : "加载失败");
    } finally {
      setLoading(false);
    }
  }, [workspaceId, datasourceId, decision, offset]);

  useEffect(() => {
    let cancelled = false;
    queueMicrotask(() => {
      if (!cancelled) void load();
    });
    return () => {
      cancelled = true;
    };
  }, [load, reloadTick]);

  const workspaceName = useMemo(() => {
    const map = new Map(workspaces.map((ws) => [ws.id, ws.name]));
    return (row: DbQueryAuditLogOut) =>
      row.workspace_name ?? (row.workspace_id != null ? (map.get(row.workspace_id) ?? `#${row.workspace_id}`) : "—");
  }, [workspaces]);

  const summary = useMemo(() => {
    const given = data.summary;
    if (given && given.total != null) {
      return {
        total: given.total,
        allowed: given.allowed ?? 0,
        blocked: given.blocked ?? 0,
        topGuard: given.top_guard ?? null,
        topGuardCount: given.top_guard_count ?? null,
      };
    }
    // 后端未返回汇总时，按当前页流水兜底统计
    const counter = new Map<string, number>();
    let allowed = 0;
    let blocked = 0;
    for (const row of data.items) {
      if (row.decision === "allowed") allowed += 1;
      else blocked += 1;
      for (const code of row.guard_codes ?? []) counter.set(code, (counter.get(code) ?? 0) + 1);
    }
    let topGuard: string | null = null;
    let topGuardCount = 0;
    for (const [code, count] of counter) {
      if (count > topGuardCount) {
        topGuard = code;
        topGuardCount = count;
      }
    }
    return { total: data.total, allowed, blocked, topGuard, topGuardCount: topGuard ? topGuardCount : null };
  }, [data]);

  const pageEnd = Math.min(offset + data.items.length, data.total);

  return (
    <div className="flex h-full min-h-0 flex-col">
      <header className="border-b border-line px-5 py-3">
        <h2 className="text-sm font-semibold text-ink">SQL 审计</h2>
        <p className="mt-0.5 text-xs text-muted">Agent 与试跑发起的数据库查询，含护栏放行与拦截记录。</p>
      </header>

      <div className="grid grid-cols-2 divide-x divide-y divide-line border-b border-line md:grid-cols-4 md:divide-y-0">
        <SummaryItem label="总查询数" value={String(summary.total)} />
        <SummaryItem label="放行次数" value={String(summary.allowed)} />
        <SummaryItem label="拦截次数" value={String(summary.blocked)} />
        <TopGuardItem code={summary.topGuard} count={summary.topGuardCount} />
      </div>

      <div className="flex flex-wrap items-center gap-2 border-b border-line px-5 py-2.5">
        <select
          value={workspaceId}
          onChange={(e) => {
            setWorkspaceId(e.target.value === "all" ? "all" : Number(e.target.value));
            setDatasourceId("all");
            setDatasources([]);
            setOffset(0);
          }}
          className="h-8 rounded-md border border-line-strong bg-canvas px-2 text-xs text-ink outline-none focus-visible:ring-2 focus-visible:ring-ring"
          aria-label="筛选工作区"
        >
          <option value="all">全部工作区</option>
          {workspaces.map((ws) => (
            <option key={ws.id} value={ws.id}>
              {ws.name}
            </option>
          ))}
        </select>

        <select
          value={workspaceId === "all" ? "all" : datasourceId}
          disabled={workspaceId === "all"}
          onChange={(e) => {
            setDatasourceId(e.target.value === "all" ? "all" : Number(e.target.value));
            setOffset(0);
          }}
          className="h-8 rounded-md border border-line-strong bg-canvas px-2 text-xs text-ink outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:cursor-not-allowed disabled:text-faint"
          aria-label="筛选数据源"
          title={workspaceId === "all" ? "请先选择工作区" : undefined}
        >
          <option value="all">全部数据源</option>
          {datasources.map((ds) => (
            <option key={ds.id} value={ds.id}>
              {ds.name}
            </option>
          ))}
        </select>

        <div className="inline-flex rounded-md border border-line-strong p-0.5">
          {DECISION_OPTIONS.map((option) => (
            <button
              key={option.id}
              type="button"
              onClick={() => {
                setDecision(option.id);
                setOffset(0);
              }}
              className={cn(
                "rounded px-2.5 py-1 text-xs transition-colors",
                decision === option.id ? "bg-primary text-primary-foreground" : "text-ink-2 hover:bg-fill",
              )}
            >
              {option.label}
            </button>
          ))}
        </div>

        <Button
          type="button"
          size="sm"
          variant="outline"
          disabled={loading}
          onClick={() => setReloadTick((tick) => tick + 1)}
        >
          <RefreshCw className="size-3.5" />
          刷新
        </Button>
      </div>

      <div className="thin-scroll min-h-0 flex-1 overflow-auto p-5">
        {error ? <p className="mb-3 text-xs text-over">{error}</p> : null}

        {loading && data.items.length === 0 ? (
          <p className="text-sm text-muted">加载中…</p>
        ) : data.items.length === 0 ? (
          <p className="text-sm text-muted">暂无符合条件的审计记录。</p>
        ) : (
          <div className="overflow-x-auto rounded-md border border-line">
            <table className="w-full min-w-[1040px] text-left text-xs">
              <thead className="bg-surface text-muted">
                <tr>
                  <th className="w-8 border-b border-line px-2 py-2" />
                  <th className="border-b border-line px-3 py-2 font-medium">时间</th>
                  <th className="border-b border-line px-3 py-2 font-medium">工作区 / 数据源</th>
                  <th className="border-b border-line px-3 py-2 font-medium">执行者 / 来源</th>
                  <th className="w-[72px] min-w-[72px] whitespace-nowrap border-b border-line px-3 py-2 font-medium">结果</th>
                  <th className="border-b border-line px-3 py-2 font-medium">护栏</th>
                  <th className="border-b border-line px-3 py-2 font-medium">SQL 摘要</th>
                  <th className="border-b border-line px-3 py-2 font-medium">预估 / 返回行</th>
                  <th className="border-b border-line px-3 py-2 font-medium">耗时 / 缓存</th>
                </tr>
              </thead>
              <tbody>
                {data.items.map((row) => {
                  const expanded = expandedId === row.id;
                  const allowed = row.decision === "allowed";
                  return (
                    <Fragment key={row.id}>
                      <tr
                        onClick={() => setExpandedId(expanded ? null : row.id)}
                        className={cn(
                          "cursor-pointer border-b border-line align-top hover:bg-surface",
                          expanded && "bg-surface",
                        )}
                      >
                        <td className="px-2 py-2.5 text-muted">
                          {expanded ? <ChevronDown className="size-3.5" /> : <ChevronRight className="size-3.5" />}
                        </td>
                        <td className="whitespace-nowrap px-3 py-2.5 text-ink-2">{formatTime(row.created_at)}</td>
                        <td className="px-3 py-2.5">
                          <p className="text-ink">{workspaceName(row)}</p>
                          <p className="mt-0.5 text-[11px] text-faint">
                            {row.datasource_name ?? (row.datasource_id != null ? `#${row.datasource_id}` : "—")}
                          </p>
                        </td>
                        <td className="px-3 py-2.5">
                          <p className="text-ink">{row.actor || "—"}</p>
                          <p className="mt-0.5 text-[11px] text-faint">{row.source || "—"}</p>
                        </td>
                        <td className="w-[72px] min-w-[72px] whitespace-nowrap px-3 py-2.5">
                          <DecisionBadge allowed={allowed} />
                        </td>
                        <td className="px-3 py-2.5">
                          <div className="flex flex-wrap gap-1">
                            {(row.guard_codes ?? []).length > 0 ? (
                              (row.guard_codes ?? []).map((code) => <GuardCodeTag key={code} code={code} />)
                            ) : (
                              <span className="text-faint">—</span>
                            )}
                          </div>
                        </td>
                        <td className="px-3 py-2.5">
                          <p className="max-w-[280px] truncate font-mono text-[11px] text-ink-2" title={row.sql_text}>
                            {sqlSummary(row.sql_text)}
                          </p>
                        </td>
                        <td className="whitespace-nowrap px-3 py-2.5 font-mono text-[11px] text-ink-2">
                          {row.explain_rows ?? "—"} / {row.row_count ?? "—"}
                        </td>
                        <td className="whitespace-nowrap px-3 py-2.5 font-mono text-[11px] text-ink-2">
                          {row.elapsed_ms != null ? `${row.elapsed_ms}ms` : "—"}
                          {row.cache_hit ? " · 缓存" : ""}
                        </td>
                      </tr>
                      {expanded ? (
                        <tr className="border-b border-line bg-surface">
                          <td />
                          <td colSpan={8} className="px-3 pb-3 pt-1">
                            <p className="mb-1 text-[11px] text-muted">完整 SQL</p>
                            <pre className="thin-scroll max-h-56 overflow-auto whitespace-pre-wrap break-all rounded border border-line bg-canvas p-2.5 font-mono text-[11px] text-ink-2">
                              {row.sql_text}
                            </pre>
                            {!allowed ? (
                              <div className="mt-2 text-xs">
                                <span className="text-muted">拦截详情：</span>
                                <span className="text-over">{row.block_reason || "未返回拦截原因"}</span>
                              </div>
                            ) : null}
                          </td>
                        </tr>
                      ) : null}
                    </Fragment>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}

        {data.total > PAGE_SIZE ? (
          <div className="mt-3 flex items-center justify-between text-xs text-muted">
            <span>
              {offset + 1}–{pageEnd} / 共 {data.total} 条
            </span>
            <div className="flex gap-2">
              <Button
                type="button"
                size="sm"
                variant="outline"
                disabled={offset === 0 || loading}
                onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}
              >
                上一页
              </Button>
              <Button
                type="button"
                size="sm"
                variant="outline"
                disabled={offset + PAGE_SIZE >= data.total || loading}
                onClick={() => setOffset(offset + PAGE_SIZE)}
              >
                下一页
              </Button>
            </div>
          </div>
        ) : null}
      </div>
    </div>
  );
}
