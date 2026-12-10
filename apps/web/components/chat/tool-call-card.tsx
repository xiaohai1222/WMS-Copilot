"use client";

import { Collapsible } from "@base-ui/react/collapsible";
import { Badge } from "@/components/ui/badge";
import { resolveToolDisplayMeta } from "@/components/providers/workbench-state";
import type { ToolCallView, UserRole } from "@/lib/types";

const SQL_DETAIL_TOOLS = new Set(["safe_readonly_query", "inspect_datasource_schema"]);

function asRecord(value: unknown): Record<string, unknown> | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  return value as Record<string, unknown>;
}

function asString(value: unknown): string | undefined {
  if (typeof value === "string" && value.trim()) return value;
  if (typeof value === "number" && Number.isFinite(value)) return String(value);
  return undefined;
}

function asNumber(value: unknown): number | undefined {
  if (typeof value === "number" && Number.isFinite(value)) return value;
  if (typeof value === "string" && value.trim()) {
    const parsed = Number(value);
    return Number.isFinite(parsed) ? parsed : undefined;
  }
  return undefined;
}

function pickDatasource(tool: ToolCallView): string | undefined {
  const summary = asRecord(tool.summary);
  const args = asRecord(tool.args);
  return (
    asString(summary?.datasource_name) ??
    asString(summary?.datasource) ??
    asString(args?.datasource_name) ??
    (asNumber(args?.datasource_id) != null ? `数据源 #${asNumber(args?.datasource_id)}` : undefined)
  );
}

function pickSql(tool: ToolCallView): string | undefined {
  const summary = asRecord(tool.summary);
  const args = asRecord(tool.args);
  return (
    asString(args?.sql) ??
    asString(summary?.normalized_sql) ??
    asString(summary?.sql) ??
    asString(summary?.audit_sql)
  );
}

function pickGuardStatus(tool: ToolCallView): { label: string; tone: "ok" | "warn" | "danger" | "neutral" } {
  const summary = asRecord(tool.summary);
  const decision = asString(summary?.decision)?.toLowerCase();
  const code = asString(summary?.guardrail_code) ?? asString(summary?.error_code);
  const reason = asString(summary?.reason) ?? asString(summary?.message);
  if (decision === "blocked" || summary?.ok === false) {
    return {
      label: [code, reason].filter(Boolean).join(" · ") || "护栏拦截",
      tone: "danger",
    };
  }
  if (decision === "allowed" || summary?.ok === true) {
    return { label: code ? `已放行 · ${code}` : "已放行", tone: "ok" };
  }
  if (tool.status === "running") return { label: "执行中", tone: "warn" };
  return { label: "已完成", tone: "neutral" };
}

function SqlDetailBody({ tool }: { tool: ToolCallView }) {
  const summary = asRecord(tool.summary);
  const datasource = pickDatasource(tool);
  const sql = pickSql(tool);
  const estimated = asNumber(summary?.estimated_rows);
  const returned = asNumber(summary?.returned_rows) ?? asNumber(summary?.row_count);
  const guard = pickGuardStatus(tool);
  const isSchema = tool.tool === "inspect_datasource_schema";
  const columnCount = Array.isArray(summary?.columns) ? summary.columns.length : undefined;

  return (
    <div className="space-y-2.5 pb-3">
      <div className="flex flex-wrap items-center gap-2">
        <Badge tone={guard.tone}>{guard.label}</Badge>
        {tool.durationMs !== undefined ? (
          <span className="text-[11px] text-muted">{tool.durationMs} ms</span>
        ) : null}
      </div>
      {datasource ? (
        <div className="text-[12px] leading-5 text-ink-2">
          <span className="text-muted">数据源</span>
          <span className="ml-2 text-ink">{datasource}</span>
        </div>
      ) : null}
      <div className="flex flex-wrap gap-x-4 gap-y-1 text-[12px] leading-5 text-ink-2">
        {estimated !== undefined ? (
          <span>
            <span className="text-muted">估算行数</span>
            <span className="ml-1.5 tabular-nums text-ink">{estimated}</span>
          </span>
        ) : null}
        {returned !== undefined ? (
          <span>
            <span className="text-muted">返回行数</span>
            <span className="ml-1.5 tabular-nums text-ink">{returned}</span>
          </span>
        ) : null}
        {isSchema && columnCount !== undefined ? (
          <span>
            <span className="text-muted">字段数</span>
            <span className="ml-1.5 tabular-nums text-ink">{columnCount}</span>
          </span>
        ) : null}
      </div>
      {sql ? (
        <div>
          <p className="mb-1 text-[11px] text-muted">SQL</p>
          <pre className="max-h-48 overflow-auto rounded-md border border-line bg-surface p-2.5 font-mono text-[11px] leading-5 whitespace-pre-wrap text-ink-2">
            {sql}
          </pre>
        </div>
      ) : null}
      {!sql && !isSchema && summary ? (
        <>
          <p className="text-[11px] text-muted">返回摘要</p>
          <pre className="max-h-40 overflow-auto rounded-md border border-line bg-surface p-2 font-mono text-[11px] leading-5 text-ink-2">
            {JSON.stringify(summary, null, 2)}
          </pre>
        </>
      ) : null}
    </div>
  );
}

function GenericDetailBody({ tool }: { tool: ToolCallView }) {
  return (
    <div className="space-y-2 pb-3">
      <p className="text-xs text-muted">入参</p>
      <pre className="max-h-40 overflow-auto rounded-md border border-line bg-surface p-2 font-mono text-[11px] leading-5 text-ink-2">
        {JSON.stringify(tool.args, null, 2)}
      </pre>
      {tool.summary ? (
        <>
          <p className="text-xs text-muted">返回摘要</p>
          <pre className="max-h-56 overflow-auto rounded-md border border-line bg-surface p-2 font-mono text-[11px] leading-5 text-ink-2">
            {JSON.stringify(tool.summary, null, 2)}
          </pre>
        </>
      ) : null}
    </div>
  );
}

export function ToolCallCard({
  tool,
  userRole,
}: {
  tool: ToolCallView;
  userRole?: UserRole | null;
}) {
  const { displayLabel, hiddenDetails } = resolveToolDisplayMeta(tool);
  const canSeeDetails =
    (userRole === "developer" || userRole === "admin") && !hiddenDetails;
  if (!canSeeDetails) return null;

  const running = tool.status === "running";
  const showSqlDetail = SQL_DETAIL_TOOLS.has(tool.tool);
  const title = displayLabel || tool.tool;

  return (
    <Collapsible.Root className="rounded-[10px] border border-line bg-canvas px-3">
      <Collapsible.Trigger className="flex w-full items-center gap-2 py-2.5 text-left">
        <Badge tone={running ? "warn" : "ok"}>{running ? "调用中" : "完成"}</Badge>
        <span className={showSqlDetail ? "text-xs text-ink" : "font-mono text-xs"}>{title}</span>
        {tool.durationMs !== undefined ? (
          <span className="ml-auto text-xs text-muted">{tool.durationMs} ms</span>
        ) : null}
      </Collapsible.Trigger>
      <Collapsible.Panel>
        {showSqlDetail ? <SqlDetailBody tool={tool} /> : <GenericDetailBody tool={tool} />}
      </Collapsible.Panel>
    </Collapsible.Root>
  );
}
