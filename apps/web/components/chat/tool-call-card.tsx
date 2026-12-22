"use client";

import { Collapsible } from "@base-ui/react/collapsible";
import { ChevronRight } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { resolveToolDisplayMeta } from "@/components/providers/workbench-state";
import type { ToolCallView, UserRole } from "@/lib/types";

const SQL_DETAIL_TOOLS = new Set(["safe_readonly_query", "inspect_datasource_schema"]);
const CODE_DETAIL_TOOLS = new Set([
  "search_code_symbol",
  "locate_symbol_definition",
  "trace_cross_repo_flow",
  "read_code_slice",
  "trace_table_code_lineage",
  "query_call_graph",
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
  trace_table_code_lineage: "追踪库表代码血缘",
  query_call_graph: "查询方法调用图",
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
  const graphStatus = asString(summary?.graph_status)?.toLowerCase();
  if (graphStatus === "not_built" || graphStatus === "corrupted") {
    return { kind: "empty", label: "无结果", tone: "neutral" };
  }
  const decision = asString(summary?.decision)?.toLowerCase();
  if (summary?.ok === false || decision === "blocked") {
    return { kind: "failed", label: "失败", tone: "danger" };
  }
  const isEmpty =
    summary?.row_count === 0 ||
    (Array.isArray(summary?.rows) && summary.rows.length === 0) ||
    (Array.isArray(summary?.matches) && summary.matches.length === 0) ||
    (Array.isArray(summary?.definitions) && summary.definitions.length === 0) ||
    (Array.isArray(summary?.paths) && summary.paths.length === 0) ||
    (Array.isArray(summary?.nodes) && summary.nodes.length === 0) ||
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

/** 客服等业务角色：不暴露英文护栏代号，统一映射为克制中文提示 */
const SUPPORT_GUARD_LABELS: Record<string, string> = {
  G1_CONNECTION_FAILED: "业务数据暂时无法访问，请稍后重试",
  G1_DATASOURCE_UNAVAILABLE: "业务数据暂时无法访问，请稍后重试",
  G2_SELECT_STAR: "查询语法不符合安全规范，已自动拦截",
  G2_LEADING_WILDCARD: "查询条件不符合安全规范，已自动拦截",
  G2_LIMIT_EXCEEDED: "查询范围过大，已自动拦截",
  G2_SCOPE_REQUIRED: "数据访问范围受限，已拦截",
  G3_EXPLAIN_FAILED: "安全校验未通过，已拦截",
  G4_TEMPLATE_TABLE_FORBIDDEN: "查询对象不可用，已自动拦截",
  G4_SHARD_TABLE_NOT_FOUND: "未找到对应业务数据，已自动拦截",
  G5_QUERY_TIMEOUT: "查询超时，已安全终止",
  G5_QUERY_FAILED: "数据查询未成功，请稍后重试",
  G5_CONNECTION_FAILED: "业务数据暂时无法访问，请稍后重试",
  G5_RESULT_TOO_LARGE: "查询结果过多，已自动拦截",
  G6_TURN_BUDGET_EXCEEDED: "本轮查询次数已达上限",
  G7_SCOPE_DENIED: "数据访问权限受限，已拦截",
  EMPTY_SEARCH_SWITCH_REQUIRED: "多次检索未命中，已调整排查方式",
  TOOL_EXECUTION_ERROR: "核查步骤执行异常，请稍后重试",
};

/** 研发与管理员视图：护栏代号对应的精确中文说明，标题条与详情均不裸露英文代号 */
const GUARD_CODE_LABELS: Record<string, string> = {
  G1_DATASOURCE_UNAVAILABLE: "数据源不可用",
  G1_CONNECTION_FAILED: "数据源连接失败",
  G1_POOL_SATURATED: "数据源连接繁忙",
  G1_INVALID_DSN: "数据源连接配置无效",
  G2_NON_SELECT: "仅允许单条只读查询",
  G2_MULTI_STATEMENT: "仅允许单条查询语句",
  G2_SELECT_STAR: "需显式指定查询列",
  G2_LEADING_WILDCARD: "模糊匹配需使用固定前缀",
  G2_MISSING_OR_TRIVIAL_WHERE: "缺少有效过滤条件",
  G2_UNCONSTRAINED_JOIN: "关联查询缺少关联条件",
  G2_SENSITIVE_COLUMN_FORBIDDEN: "禁止访问敏感字段",
  G2_LIMIT_EXCEEDED: "查询行数超出上限",
  G2_SCOPE_REQUIRED: "缺少仓库范围过滤",
  G3_EXPLAIN_FAILED: "执行计划校验失败",
  G3_EXPLAIN_HIGH_COST: "执行计划估算成本过高",
  G3_EXPLAIN_FULL_SCAN: "执行计划含全表扫描",
  G3_EXPLAIN_TEMP_TABLE: "执行计划含大规模临时表",
  G4_SHARD_ROUTING_REQUIRED: "分表查询需限定分片条件",
  G4_TOO_MANY_SHARDS: "涉及分表数量超出上限",
  G4_SHARD_TABLE_NOT_FOUND: "目标分表不存在",
  G4_TEMPLATE_TABLE_FORBIDDEN: "不可查询分表空模板表",
  G5_QUERY_TIMEOUT: "查询超时已终止",
  G5_QUERY_FAILED: "查询执行失败",
  G5_CONNECTION_FAILED: "数据源连接失败",
  G5_RESULT_TOO_LARGE: "返回结果过大",
  G6_TURN_BUDGET_EXCEEDED: "本轮查询次数已达上限",
  G7_SCOPE_DENIED: "数据访问权限受限",
  G7_MISSING_SCOPE_KEY: "缺少数据权限范围",
  G7_PROBE_FAILED: "数据源连通性检查失败",
  G7_SCHEMA_FAILED: "数据结构读取失败",
  G8_AUDIT_UNAVAILABLE: "查询审计写入失败",
  EMPTY_SEARCH_SWITCH_REQUIRED: "连续检索无命中，需更换线索",
  TOOL_EXECUTION_ERROR: "核查步骤执行异常",
};

const INTERNAL_TABLE_NAMES = new Set(["datasource_table_catalog"]);

function isPrivilegedRole(userRole?: UserRole | null): boolean {
  return userRole === "developer" || userRole === "admin";
}

function maskInternalTableName(name: string, userRole?: UserRole | null): string {
  if (isPrivilegedRole(userRole)) return name;
  const bare = name.replace(/["'`]/g, "").split(".").pop()?.trim() ?? name;
  if (INTERNAL_TABLE_NAMES.has(bare.toLowerCase())) return "业务数据表";
  return name;
}

function supportGuardLabel(code?: string): string {
  if (!code) return "安全校验未通过，已拦截";
  return SUPPORT_GUARD_LABELS[code] ?? "安全校验未通过，已拦截";
}

function guardCodeLabel(code?: string): string {
  if (!code) return "安全校验未通过";
  return GUARD_CODE_LABELS[code] ?? "安全校验未通过";
}

function pickGuardStatus(
  tool: ToolCallView,
  userRole?: UserRole | null,
): { label: string; tone: "ok" | "warn" | "danger" | "neutral" } {
  const summary = asRecord(tool.summary);
  const decision = asString(summary?.decision)?.toLowerCase();
  const code = asString(summary?.guardrail_code) ?? asString(summary?.error_code);
  const reason = asString(summary?.reason) ?? asString(summary?.message);
  const privileged = isPrivilegedRole(userRole);

  if (decision === "blocked" || summary?.ok === false) {
    if (!privileged) {
      return { label: supportGuardLabel(code), tone: "danger" };
    }
    return {
      label: [guardCodeLabel(code), reason].filter(Boolean).join(" · "),
      tone: "danger",
    };
  }
  if (decision === "allowed" || summary?.ok === true) {
    if (!privileged) return { label: "已放行", tone: "ok" };
    const allowedNote = code ? GUARD_CODE_LABELS[code] : undefined;
    return { label: allowedNote ? `已放行 · ${allowedNote}` : "已放行", tone: "ok" };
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

function SqlDetailBody({
  tool,
  userRole,
}: {
  tool: ToolCallView;
  userRole?: UserRole | null;
}) {
  const summary = asRecord(tool.summary);
  const datasource = pickDatasource(tool);
  const rawSql = pickSql(tool);
  const privileged = isPrivilegedRole(userRole);
  const sql =
    rawSql && !privileged
      ? rawSql.replace(/\bdatasource_table_catalog\b/gi, "业务数据表")
      : rawSql;
  const estimated = asNumber(summary?.estimated_rows);
  const returned = asNumber(summary?.returned_rows) ?? asNumber(summary?.row_count);
  const guard = pickGuardStatus(tool, userRole);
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
      {!sql && !isSchema && summary && privileged ? (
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
              key={`${hit.repo}-${hit.file}-${hit.line ?? ""}-${idx}`}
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

const TARGET_TEXT_LIMIT = 32;
const CODE_KEYWORD_KEYS = ["symbol", "query", "keyword", "table_name", "topic", "symbol_name"] as const;

function clipText(value: string, max = TARGET_TEXT_LIMIT): string {
  const trimmed = value.trim();
  const chars = Array.from(trimmed);
  if (chars.length <= max) return trimmed;
  return chars.slice(0, max).join("");
}

function fileBaseName(path: string): string {
  const normalized = path.trim().replace(/\\/g, "/");
  const base = normalized.split("/").pop()?.trim();
  return base || normalized;
}

function collectTableNames(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  const names: string[] = [];
  for (const item of value) {
    const name =
      typeof item === "string"
        ? item.trim()
        : (asString(asRecord(item)?.table_name) ?? asString(asRecord(item)?.name));
    if (!name || names.includes(name)) continue;
    names.push(name);
  }
  return names;
}

function formatTableSet(
  names: string[],
  declaredCount?: number,
  userRole?: UserRole | null,
): string | undefined {
  if (names.length === 0) return undefined;
  const display = names.map((name) => maskInternalTableName(name, userRole));
  const count =
    declaredCount != null && declaredCount >= display.length ? declaredCount : display.length;
  if (count <= 1) return display[0];
  return `${display[0]} 等 ${count} 张表`;
}

/** FROM/JOIN 后的物理表名；跳过括号子查询，以及 EXTRACT/SUBSTRING 一类函数里的 FROM。 */
function extractPhysicalTableNames(sql: string): string[] {
  const names: string[] = [];
  const re = /\b(?:FROM|JOIN)\s+/gi;
  let match: RegExpExecArray | null;
  while ((match = re.exec(sql)) !== null) {
    const keywordAt = match.index;
    if (/\b(?:EXTRACT|SUBSTRING|OVERLAY|TRIM|POSITION)\s*\([^)]*$/i.test(sql.slice(0, keywordAt))) {
      continue;
    }
    let index = keywordAt + match[0].length;
    while (index < sql.length && /\s/.test(sql[index] ?? "")) index += 1;
    if (sql[index] === "(" || sql[index] == null) continue;
    const ident =
      /^(?:["'`]?[A-Za-z_][\w$]*["'`]?)(?:\s*\.\s*["'`]?[A-Za-z_][\w$]*["'`]?)?/.exec(
        sql.slice(index),
      );
    if (!ident) continue;
    const table = ident[0].replace(/["'`\s]/g, "").split(".").pop();
    if (!table || names.includes(table)) continue;
    names.push(table);
  }
  return names;
}

function schemaTargetSummary(
  tool: ToolCallView,
  userRole?: UserRole | null,
): string | undefined {
  const summary = asRecord(tool.summary);
  const args = asRecord(tool.args);
  const pattern = asString(args?.table_pattern) ?? asString(summary?.table_pattern);
  if (pattern) return maskInternalTableName(pattern, userRole);
  const names = collectTableNames(summary?.tables);
  return formatTableSet(names, asNumber(summary?.table_count), userRole);
}

function queryTargetSummary(
  tool: ToolCallView,
  userRole?: UserRole | null,
): string | undefined {
  const summary = asRecord(tool.summary);
  let names = collectTableNames(summary?.tables);
  const tableName = asString(summary?.table_name);
  if (names.length === 0 && tableName) names = [tableName];
  if (names.length === 0) {
    const sql = pickSql(tool);
    if (sql) names = extractPhysicalTableNames(sql);
  }
  const tableLabel = formatTableSet(names, undefined, userRole);
  const blocked = summary?.ok === false || asString(summary?.decision)?.toLowerCase() === "blocked";
  const guardCode = asString(summary?.guardrail_code) ?? asString(summary?.error_code);
  const returned = asNumber(summary?.returned_rows) ?? asNumber(summary?.row_count);
  const privileged = isPrivilegedRole(userRole);
  let metric: string | undefined;
  if (blocked && guardCode) {
    metric = privileged ? guardCodeLabel(guardCode) : supportGuardLabel(guardCode);
  } else if (returned != null) {
    metric = `${returned} 行`;
  } else if (guardCode && privileged) {
    metric = GUARD_CODE_LABELS[guardCode];
  }
  return [tableLabel, metric].filter(Boolean).join(" · ") || undefined;
}

function codeKeyword(tool: ToolCallView): string | undefined {
  const summary = asRecord(tool.summary);
  const args = asRecord(tool.args);
  for (const key of CODE_KEYWORD_KEYS) {
    const value = asString(args?.[key]) ?? asString(summary?.[key]);
    if (value) return clipText(value);
  }
  return undefined;
}

function codeHitCount(tool: ToolCallView): number | undefined {
  const summary = asRecord(tool.summary);
  if (!summary) return undefined;
  const explicit =
    asNumber(summary.total_hits) ??
    asNumber(summary.total_found) ??
    asNumber(summary.hit_count) ??
    asNumber(summary.match_count);
  if (explicit != null) return explicit;
  if (Array.isArray(summary.matches)) return summary.matches.length;
  if (Array.isArray(summary.definitions)) return summary.definitions.length;
  const stages = asRecord(summary.flow_stages);
  if (!stages) return undefined;
  let count = 0;
  let sawArray = false;
  for (const stageHits of Object.values(stages)) {
    if (!Array.isArray(stageHits)) continue;
    sawArray = true;
    count += stageHits.length;
  }
  return sawArray ? count : undefined;
}

function codeSearchTargetSummary(tool: ToolCallView): string | undefined {
  const keyword = codeKeyword(tool);
  const hits = codeHitCount(tool);
  if (keyword && hits != null) return `${keyword} · ${hits} 处`;
  if (keyword) return keyword;
  if (hits != null) return `${hits} 处`;
  return undefined;
}

function codeSliceTargetSummary(tool: ToolCallView): string | undefined {
  const summary = asRecord(tool.summary);
  const args = asRecord(tool.args);
  const path =
    asString(summary?.rel_path) ??
    asString(summary?.file_path) ??
    asString(args?.rel_path) ??
    asString(args?.file_path);
  if (!path) return undefined;
  const file = fileBaseName(path);
  const start = asNumber(summary?.start_line) ?? asNumber(args?.start_line);
  const end = asNumber(summary?.end_line) ?? asNumber(args?.end_line);
  const range = lineRangeLabel(start, end);
  return range ? `${file}:${range}` : file;
}

/** 折叠标题上的子目标：只保留表名、符号、文件与行号，不带 WHERE 条件值。 */
export function extractToolTargetSummary(
  tool: ToolCallView,
  userRole?: UserRole | null,
): string | undefined {
  if (tool.tool === "inspect_datasource_schema") return schemaTargetSummary(tool, userRole);
  if (tool.tool === "safe_readonly_query") return queryTargetSummary(tool, userRole);
  if (tool.tool === "read_code_slice") return codeSliceTargetSummary(tool);
  if (CODE_DETAIL_TOOLS.has(tool.tool)) return codeSearchTargetSummary(tool);
  return undefined;
}

export type ToolGroupKind = "schema" | "query" | "code";

export type GroupedToolEntry =
  | { type: "single"; tool: ToolCallView }
  | { type: "group"; kind: ToolGroupKind; tools: ToolCallView[] };

function groupKind(tool: ToolCallView): ToolGroupKind | null {
  if (resolveToolDisplayMeta(tool).hiddenDetails) return null;
  if (tool.tool === "inspect_datasource_schema") return "schema";
  if (tool.tool === "safe_readonly_query") return "query";
  if (CODE_DETAIL_TOOLS.has(tool.tool)) return "code";
  return null;
}

/**
 * 按原始顺序分组。隐藏项和异类工具会立刻断开当前组，
 * 避免过滤 hidden_details 之后把不相邻的调用拼到一起。
 */
export function groupConsecutiveTools(tools: ToolCallView[]): GroupedToolEntry[] {
  const entries: GroupedToolEntry[] = [];
  let buffer: ToolCallView[] = [];
  let bufferKind: ToolGroupKind | null = null;

  const flush = () => {
    if (buffer.length === 0 || !bufferKind) return;
    if (buffer.length >= 2) {
      entries.push({ type: "group", kind: bufferKind, tools: buffer });
    } else {
      entries.push({ type: "single", tool: buffer[0] });
    }
    buffer = [];
    bufferKind = null;
  };

  for (const tool of tools) {
    const kind = groupKind(tool);
    if (!kind) {
      flush();
      entries.push({ type: "single", tool });
      continue;
    }
    if (bufferKind && bufferKind !== kind) flush();
    bufferKind = kind;
    buffer.push(tool);
  }
  flush();
  return entries;
}

function resolveGroupOutcome(tools: ToolCallView[]): ToolOutcome {
  const outcomes = tools.map((tool) => resolveToolOutcome(tool));
  if (outcomes.some((outcome) => outcome.kind === "running")) {
    return { kind: "running", label: "调用中", tone: "warn" };
  }
  const failedCount = outcomes.filter((outcome) => outcome.kind === "failed").length;
  if (failedCount === tools.length) {
    return { kind: "failed", label: "失败", tone: "danger" };
  }
  if (failedCount > 0) {
    return { kind: "failed", label: `含 ${failedCount} 项失败`, tone: "danger" };
  }
  if (outcomes.length > 0 && outcomes.every((outcome) => outcome.kind === "empty")) {
    return { kind: "empty", label: "无结果", tone: "neutral" };
  }
  return { kind: "ok", label: "完成", tone: "ok" };
}

function groupTitle(tools: ToolCallView[], kind: ToolGroupKind): string {
  const labels = [
    ...new Set(tools.map((tool) => FALLBACK_TOOL_LABELS[tool.tool] || "业务核查")),
  ];
  const fallback =
    kind === "schema"
      ? "核对业务数据结构"
      : kind === "query"
        ? "查询订单与操作记录"
        : "代码核查";
  const name = labels.length === 1 ? labels[0] : fallback;
  return `${name} ${tools.length} 次`;
}

function uniqueTargetSummaries(
  tools: ToolCallView[],
  userRole?: UserRole | null,
  limit = 3,
): string[] {
  const seen = new Set<string>();
  const result: string[] = [];
  for (const tool of tools) {
    const summary = extractToolTargetSummary(tool, userRole);
    if (!summary || seen.has(summary)) continue;
    seen.add(summary);
    result.push(summary);
    if (result.length >= limit) break;
  }
  return result;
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
  /** 兼容调用方；详情可见性只看 hidden_details；客服视图脱敏护栏代号与内部表名 */
  userRole?: UserRole | null;
}) {
  const { displayLabel, hiddenDetails } = resolveToolDisplayMeta(tool);
  // C2：详情可见性只由后端 hidden_details 决定
  if (hiddenDetails) return null;

  const outcome = resolveToolOutcome(tool);
  const showSqlDetail = SQL_DETAIL_TOOLS.has(tool.tool);
  const showCodeDetail = CODE_DETAIL_TOOLS.has(tool.tool);
  const title = displayLabel || FALLBACK_TOOL_LABELS[tool.tool] || "业务核查";
  const targetSummary = extractToolTargetSummary(tool, userRole);

  return (
    <Collapsible.Root className="rounded-[10px] border border-line bg-canvas px-3">
      <Collapsible.Trigger className="flex w-full min-w-0 items-center gap-2 py-2.5 text-left">
        <Badge tone={outcome.tone} className="shrink-0">
          {outcome.label}
        </Badge>
        <span className="shrink-0 text-xs text-ink">{title}</span>
        {targetSummary ? (
          <span className="min-w-0 flex-1 truncate text-xs text-muted">{targetSummary}</span>
        ) : null}
        {tool.durationMs !== undefined ? (
          <span className="ml-auto shrink-0 text-xs text-muted">{tool.durationMs} ms</span>
        ) : null}
      </Collapsible.Trigger>
      <Collapsible.Panel>
        {showSqlDetail ? (
          <SqlDetailBody tool={tool} userRole={userRole} />
        ) : showCodeDetail ? (
          <CodeDetailBody tool={tool} />
        ) : (
          <GenericDetailBody tool={tool} />
        )}
      </Collapsible.Panel>
    </Collapsible.Root>
  );
}

function resolveGroupKind(tools: ToolCallView[]): ToolGroupKind {
  const kinds = tools.map((tool) => groupKind(tool)).filter((kind): kind is ToolGroupKind => !!kind);
  if (kinds.length > 0 && kinds.every((kind) => kind === kinds[0])) return kinds[0];
  if (tools.every((tool) => tool.tool === "inspect_datasource_schema")) return "schema";
  if (tools.every((tool) => tool.tool === "safe_readonly_query")) return "query";
  return "code";
}

export function ToolCallGroupCard({
  tools,
  userRole,
}: {
  tools: ToolCallView[];
  userRole?: UserRole | null;
}) {
  if (tools.length === 0) return null;
  const kind = resolveGroupKind(tools);
  const outcome = resolveGroupOutcome(tools);
  const targets = uniqueTargetSummaries(tools, userRole);
  const durations = tools
    .map((tool) => tool.durationMs)
    .filter((value): value is number => value !== undefined);
  const totalMs = durations.reduce((sum, value) => sum + value, 0);

  return (
    <Collapsible.Root className="rounded-[10px] border border-line bg-canvas px-3">
      <Collapsible.Trigger className="group flex w-full min-w-0 items-center gap-2 py-2.5 text-left">
        <Badge tone={outcome.tone} className="shrink-0">
          {outcome.label}
        </Badge>
        <span className="shrink-0 text-xs text-ink">{groupTitle(tools, kind)}</span>
        {targets.length > 0 ? (
          <span className="min-w-0 flex-1 truncate text-xs text-muted">{targets.join("、")}</span>
        ) : (
          <span className="min-w-0 flex-1" />
        )}
        {durations.length > 0 ? (
          <span className="shrink-0 text-xs tabular-nums text-muted">{totalMs} ms</span>
        ) : null}
        <ChevronRight
          className="size-3.5 shrink-0 text-muted transition-transform duration-150 group-data-panel-open:rotate-90"
          aria-hidden
        />
      </Collapsible.Trigger>
      <Collapsible.Panel>
        <div className="space-y-2 pb-3">
          {tools.map((tool, idx) => (
            <ToolCallCard key={`${tool.callId}-${idx}`} tool={tool} userRole={userRole} />
          ))}
        </div>
      </Collapsible.Panel>
    </Collapsible.Root>
  );
}
