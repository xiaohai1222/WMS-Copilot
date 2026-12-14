"use client";

import { Collapsible } from "@base-ui/react/collapsible";
import { Badge } from "@/components/ui/badge";
import { resolveToolDisplayMeta } from "@/components/providers/workbench-state";
import type { ToolCallView, UserRole } from "@/lib/types";

const SQL_DETAIL_TOOLS = new Set(["safe_readonly_query", "inspect_datasource_schema"]);
const CODE_DETAIL_TOOLS = new Set([
  "search_code_symbol",
  "locate_symbol_definition",
  "trace_cross_repo_flow",
  "read_code_slice",
]);

/** 历史消息缺失后端 display_label 时的前端中文业务兜底映射 */
export const FALLBACK_TOOL_LABELS: Record<string, string> = {
  inspect_datasource_schema: "核对业务数据结构",
  safe_readonly_query: "查询订单与操作记录",
  get_order_detail: "查询订单详情",
  get_operation_logs: "查询操作轨迹",
  get_billing_diff: "核对账单费用",
  get_logistics_tracking: "查询物流轨迹",
  get_inventory_ledger: "核对库存流水",
  list_related_tickets: "查询关联工单",
  create_compensation_ticket: "提交处理工单",
  trigger_track_resync: "同步物流轨迹",
  search_code_symbol: "检索代码符号",
  locate_symbol_definition: "定位方法与定义",
  trace_cross_repo_flow: "追踪跨仓调用链",
  read_code_slice: "阅读源码片段",
};

export type ToolOutcomeKind = "running" | "failed" | "empty" | "ok";

export interface ToolOutcome {
  kind: ToolOutcomeKind;
  label: string;
  tone: "warn" | "danger" | "neutral" | "ok";
}

/** 根据工具状态与返回摘要统一判定前端展示结论（调用中 / 失败 / 无结果 / 完成） */
export function resolveToolOutcome(tool: ToolCallView): ToolOutcome {
  if (tool.status === "running") {
    return { kind: "running", label: "调用中", tone: "warn" };
  }
  const summary = asRecord(tool.summary);
  const decision = asString(summary?.decision)?.toLowerCase();
  if (summary?.ok === false || decision === "blocked") {
    return { kind: "failed", label: "失败", tone: "danger" };
  }
  const isEmpty =
    summary?.row_count === 0 ||
    (Array.isArray(summary?.rows) && summary.rows.length === 0) ||
    (Array.isArray(summary?.matches) && summary.matches.length === 0) ||
    (Array.isArray(summary?.definitions) && summary.definitions.length === 0) ||
    summary?.found === false;
  if (isEmpty) {
    return { kind: "empty", label: "无结果", tone: "neutral" };
  }
  return { kind: "ok", label: "完成", tone: "ok" };
}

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

type CodeHitView = {
  repo: string;
  file: string;
  line?: string;
  preview?: string;
};

function lineRangeLabel(start?: number, end?: number): string | undefined {
  if (start == null) return undefined;
  if (end != null && end !== start) return `${start}-${end}`;
  return String(start);
}

function pushCodeHit(target: CodeHitView[], value: unknown) {
  const rec = asRecord(value);
  if (!rec) return;
  const repo = asString(rec.repo_name) ?? "";
  const file = asString(rec.rel_path) ?? asString(rec.file_path) ?? "";
  if (!repo && !file) return;
  const line =
    asString(rec.line_no) ??
    asString(rec.definition_line) ??
    lineRangeLabel(asNumber(rec.start_line), asNumber(rec.end_line));
  const preview =
    asString(rec.preview) ??
    asString(rec.snippet) ??
    asString(rec.content)?.split("\n").find((part) => part.trim());
  target.push({ repo, file, line, preview });
}

function extractCodeHits(tool: ToolCallView): {
  hits: CodeHitView[];
  slice?: CodeHitView & { content?: string };
} {
  const summary = asRecord(tool.summary);
  if (!summary) return { hits: [] };

  if (tool.tool === "read_code_slice") {
    const repo = asString(summary.repo_name) ?? "";
    const file = asString(summary.rel_path) ?? asString(summary.file_path) ?? "";
    const line = lineRangeLabel(asNumber(summary.start_line), asNumber(summary.end_line));
    return {
      hits: [],
      slice: {
        repo,
        file,
        line,
        content: asString(summary.content),
      },
    };
  }

  const hits: CodeHitView[] = [];
  for (const item of Array.isArray(summary.matches) ? summary.matches : []) {
    pushCodeHit(hits, item);
  }
  for (const item of Array.isArray(summary.definitions) ? summary.definitions : []) {
    pushCodeHit(hits, item);
  }
  const stages = asRecord(summary.flow_stages);
  if (stages) {
    for (const stageHits of Object.values(stages)) {
      if (!Array.isArray(stageHits)) continue;
      for (const item of stageHits) pushCodeHit(hits, item);
    }
  }
  return { hits };
}

function formatCodeHitLine(hit: CodeHitView): string {
  const filePart = hit.line ? `${hit.file || "未知文件"}:${hit.line}` : hit.file || "未知文件";
  return [hit.repo || "未知仓库", filePart, hit.preview].filter(Boolean).join(" · ");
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

function CodeDetailBody({ tool }: { tool: ToolCallView }) {
  const { hits, slice } = extractCodeHits(tool);
  const summary = asRecord(tool.summary);
  const failed = summary?.ok === false;
  const message = asString(summary?.message);

  return (
    <div className="space-y-2.5 pb-3">
      {tool.durationMs !== undefined ? (
        <p className="text-[11px] text-muted">{tool.durationMs} ms</p>
      ) : null}
      {failed && message ? <p className="text-[12px] leading-5 text-over">{message}</p> : null}
      {slice ? (
        <div className="space-y-1.5">
          <p className="text-[12px] leading-5 text-ink-2">{formatCodeHitLine(slice)}</p>
          {slice.content ? (
            <pre className="max-h-56 overflow-auto rounded-md border border-line bg-surface p-2.5 font-mono text-[11px] leading-5 whitespace-pre-wrap text-ink-2">
              {slice.content}
            </pre>
          ) : null}
        </div>
      ) : null}
      {hits.length > 0 ? (
        <ul className="space-y-1.5">
          {hits.slice(0, 20).map((hit, idx) => (
            <li
              key={`${hit.repo}-${hit.file}-${hit.line ?? idx}`}
              className="rounded-md border border-line bg-surface px-2.5 py-1.5 text-[12px] leading-5 text-ink-2"
            >
              {formatCodeHitLine(hit)}
            </li>
          ))}
        </ul>
      ) : null}
      {!slice && hits.length === 0 && !failed ? (
        <p className="text-[12px] leading-5 text-muted">暂无代码命中</p>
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
}: {
  tool: ToolCallView;
  /** 兼容调用方；详情可见性只看 hidden_details */
  userRole?: UserRole | null;
}) {
  const { displayLabel, hiddenDetails } = resolveToolDisplayMeta(tool);
  // C2：详情可见性只由后端 hidden_details 决定
  if (hiddenDetails) return null;

  const outcome = resolveToolOutcome(tool);
  const showSqlDetail = SQL_DETAIL_TOOLS.has(tool.tool);
  const showCodeDetail = CODE_DETAIL_TOOLS.has(tool.tool);
  const title = displayLabel || FALLBACK_TOOL_LABELS[tool.tool] || "业务核查";

  return (
    <Collapsible.Root className="rounded-[10px] border border-line bg-canvas px-3">
      <Collapsible.Trigger className="flex w-full items-center gap-2 py-2.5 text-left">
        <Badge tone={outcome.tone}>{outcome.label}</Badge>
        <span className="text-xs text-ink">{title}</span>
        {tool.durationMs !== undefined ? (
          <span className="ml-auto text-xs text-muted">{tool.durationMs} ms</span>
        ) : null}
      </Collapsible.Trigger>
      <Collapsible.Panel>
        {showSqlDetail ? (
          <SqlDetailBody tool={tool} />
        ) : showCodeDetail ? (
          <CodeDetailBody tool={tool} />
        ) : (
          <GenericDetailBody tool={tool} />
        )}
      </Collapsible.Panel>
    </Collapsible.Root>
  );
}
