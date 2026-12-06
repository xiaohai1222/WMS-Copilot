"use client";

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import { ArrowUpRight, RefreshCw } from "lucide-react";
import { useAuth } from "@/components/providers/auth-provider";
import { Button } from "@/components/ui/button";
import { fetchAnalyticsOverview } from "@/lib/api";
import type { AnalyticsOverviewOut } from "@/lib/types";

const CATEGORY_LABEL: Record<string, string> = {
  logistics: "物流",
  inventory: "库存",
  billing: "计费",
  order: "订单",
  general: "综合",
};

function formatRate(rate: number): string {
  if (!Number.isFinite(rate)) return "—";
  return `${(rate * 100).toFixed(1)}%`;
}

function formatPattern(patternKey: string): string {
  const parts = patternKey.split(":");
  if (parts.length < 2) return patternKey;
  const digest = parts.slice(1).join(":");
  const short = digest.length > 10 ? `${digest.slice(0, 8)}…` : digest;
  return `${parts[0]}:${short}`;
}

export function AnalyticsPanel() {
  const { workspaceId } = useAuth();
  const [data, setData] = useState<AnalyticsOverviewOut | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const reload = useCallback(
    async (signal?: AbortSignal) => {
      setLoading(true);
      setError(null);
      try {
        const overview = await fetchAnalyticsOverview({
          workspaceId: workspaceId ?? undefined,
          signal,
        });
        setData(overview);
      } catch (err) {
        if (signal?.aborted) return;
        setError(err instanceof Error ? err.message : "统计概览加载失败");
        setData(null);
      } finally {
        if (!signal?.aborted) setLoading(false);
      }
    },
    [workspaceId],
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

  return (
    <div className="flex h-full min-h-0 flex-col">
      <header className="flex items-center justify-between border-b border-line px-5 py-3">
        <div>
          <h2 className="text-sm font-semibold text-ink">高频问题统计</h2>
          <p className="mt-0.5 text-xs text-muted">总咨询量、L1 命中与分类分布</p>
        </div>
        <Button type="button" size="sm" variant="outline" onClick={() => void reload()} disabled={loading}>
          <RefreshCw className={loading ? "size-3.5 animate-spin" : "size-3.5"} />
          刷新
        </Button>
      </header>

      <div className="thin-scroll min-h-0 flex-1 overflow-y-auto p-5">
        {error ? <p className="mb-3 text-xs text-over">{error}</p> : null}
        {loading && !data ? <p className="text-sm text-muted">加载中…</p> : null}

        {data ? (
          <div className="space-y-6">
            <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
              {[
                { label: "总咨询量", value: String(data.total_queries) },
                { label: "L1 命中", value: String(data.l1_hit_count) },
                { label: "L1 确认", value: String(data.l1_confirmed_count) },
                { label: "L1 绕过", value: String(data.l1_bypass_count) },
              ].map((card) => (
                <div key={card.label} className="rounded-md border border-line px-3 py-3">
                  <p className="text-[11px] text-muted">{card.label}</p>
                  <p className="mt-1 text-[18px] font-medium tabular-nums text-ink">{card.value}</p>
                </div>
              ))}
            </div>

            <div className="grid gap-3 sm:grid-cols-3">
              <div className="rounded-md border border-line px-3 py-3">
                <p className="text-[11px] text-muted">L1 拦截率</p>
                <p className="mt-1 text-[18px] font-medium tabular-nums text-ink">
                  {formatRate(data.l1_interception_rate)}
                </p>
              </div>
              <div className="rounded-md border border-line px-3 py-3">
                <p className="text-[11px] text-muted">已发布案例</p>
                <p className="mt-1 text-[18px] font-medium tabular-nums text-ink">
                  {data.published_case_count}
                </p>
              </div>
              <div className="rounded-md border border-line px-3 py-3">
                <p className="text-[11px] text-muted">待审核案例</p>
                <p className="mt-1 text-[18px] font-medium tabular-nums text-ink">
                  {data.pending_case_count}
                </p>
              </div>
            </div>

            <section>
              <h3 className="mb-2 text-[13px] font-medium text-ink">Top 高频问题</h3>
              {data.top_patterns.length === 0 ? (
                <p className="rounded-md border border-line px-3 py-4 text-xs text-muted">暂无聚合数据</p>
              ) : (
                <div className="overflow-x-auto rounded-md border border-line">
                  <table className="w-full min-w-[520px] text-left text-[12px]">
                    <thead className="border-b border-line bg-fill/40 text-muted">
                      <tr>
                        <th className="px-3 py-2 font-medium">模式</th>
                        <th className="px-3 py-2 font-medium">分类</th>
                        <th className="px-3 py-2 font-medium">次数</th>
                        <th className="px-3 py-2 font-medium">操作</th>
                      </tr>
                    </thead>
                    <tbody>
                      {data.top_patterns.map((row) => (
                        <tr key={`${row.pattern_key}-${row.category}`} className="border-t border-line">
                          <td className="px-3 py-2 font-mono text-[11px] text-ink-2">
                            {formatPattern(row.pattern_key)}
                          </td>
                          <td className="px-3 py-2 text-ink-2">
                            {CATEGORY_LABEL[row.category] ?? row.category}
                          </td>
                          <td className="px-3 py-2 tabular-nums text-ink">{row.count}</td>
                          <td className="px-3 py-2">
                            {row.has_case && row.case_id != null ? (
                              <Link
                                href={`/cases?id=${row.case_id}`}
                                className="inline-flex items-center gap-0.5 text-ink underline-offset-2 hover:underline"
                              >
                                查看案例
                                <ArrowUpRight className="size-3" />
                              </Link>
                            ) : (
                              <Link
                                href="/admin?tab=cases"
                                className="inline-flex items-center gap-0.5 text-ink underline-offset-2 hover:underline"
                              >
                                去沉淀
                                <ArrowUpRight className="size-3" />
                              </Link>
                            )}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </section>

            <section>
              <h3 className="mb-2 text-[13px] font-medium text-ink">分类分布</h3>
              {data.category_breakdown.length === 0 ? (
                <p className="rounded-md border border-line px-3 py-4 text-xs text-muted">暂无分类数据</p>
              ) : (
                <ul className="divide-y divide-line rounded-md border border-line">
                  {data.category_breakdown.map((row) => {
                    const max = Math.max(...data.category_breakdown.map((item) => item.count), 1);
                    const width = Math.max(4, Math.round((row.count / max) * 100));
                    return (
                      <li key={row.category} className="flex items-center gap-3 px-3 py-2.5">
                        <span className="w-14 shrink-0 text-[12px] text-ink-2">
                          {CATEGORY_LABEL[row.category] ?? row.category}
                        </span>
                        <div className="h-1.5 min-w-0 flex-1 rounded-full bg-fill">
                          <div className="h-1.5 rounded-full bg-ink/70" style={{ width: `${width}%` }} />
                        </div>
                        <span className="w-10 shrink-0 text-right text-[12px] tabular-nums text-ink">
                          {row.count}
                        </span>
                      </li>
                    );
                  })}
                </ul>
              )}
            </section>
          </div>
        ) : null}
      </div>
    </div>
  );
}
