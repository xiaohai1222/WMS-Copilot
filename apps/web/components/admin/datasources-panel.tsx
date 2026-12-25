"use client";

import { useCallback, useEffect, useMemo, useState, type FormEvent } from "react";
import { Activity, Pencil, Play, Plus, RefreshCw, ShieldCheck, Trash2, X } from "lucide-react";
import {
  adminCreateDatasource,
  adminDeleteDatasource,
  adminListDatasources,
  adminListWorkspaces,
  adminPatchDatasource,
  adminTestDatasource,
} from "@/lib/api";
import { authFetch } from "@/lib/auth";
import { AGENT_API_URL } from "@/lib/constants";
import type {
  DatasourceEngine,
  DatasourceHealthCheckOut,
  SqlDryRunOut,
  WorkspaceDatasourceCreateIn,
  WorkspaceDatasourceOut,
  WorkspaceOut,
} from "@/lib/types";
import { Button } from "@/components/ui/button";
import { Input, Textarea } from "@/components/ui/input";
import { cn } from "@/lib/utils";
import { useActionDialog } from "@/components/ui/action-dialog";

/** 护栏试跑预置示例（脱敏业务表 orders） */
const DRY_RUN_PRESETS: { label: string; sql: string }[] = [
  {
    label: "合规点查",
    sql: "SELECT order_no, order_status, carrier_code FROM orders WHERE order_no = 'CB202611200001' LIMIT 10",
  },
  { label: "越权写库 DROP", sql: "DROP TABLE orders" },
  { label: "违规 SELECT *", sql: "SELECT * FROM orders WHERE tenant_code = 'TNT-STAR' LIMIT 10" },
  { label: "无 WHERE 全表扫", sql: "SELECT order_no FROM orders" },
];

const ENGINE_LABEL: Record<DatasourceEngine, string> = {
  postgresql: "PG",
  mysql: "MySQL",
};

/** 模拟视角：不启用时不传 scope_context */
type MockPerspective = "off" | "all" | "warehouse" | "seller";

const MOCK_PERSPECTIVE_OPTIONS: { value: MockPerspective; label: string }[] = [
  { value: "off", label: "不启用" },
  { value: "all", label: "超管(按服务商)" },
  { value: "warehouse", label: "仓库视角" },
  { value: "seller", label: "卖家视角" },
];

const MOCK_PERSPECTIVE_LABEL: Record<MockPerspective, string> = {
  off: "不启用",
  all: "超管(按服务商)",
  warehouse: "仓库视角",
  seller: "卖家视角",
};

interface ScopeContextPayload {
  scope_type: "all" | "warehouse" | "seller";
  tenant_ids: string[];
  warehouse_ids: string[];
  seller_ids: string[];
}

const ENV_REF_PATTERN = /^env:[A-Za-z_][A-Za-z0-9_]*$/;

function isEnvRef(value: string): boolean {
  return ENV_REF_PATTERN.test(value.trim());
}

const DEFAULT_PG_DSN = "env:DATABASE_URL";

const DSN_PLACEHOLDER: Record<DatasourceEngine, string> = {
  postgresql: DEFAULT_PG_DSN,
  mysql: "mysql://wms_ro:password@127.0.0.1:3306/wms_order 或 env:WMS_MYSQL_RO_DSN",
};

function formatTime(value?: string | null): string {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleString("zh-CN", { hour12: false });
}

function parseCsvList(raw: string): string[] {
  return raw
    .split(/[,，\s]+/)
    .map((item) => item.trim())
    .filter(Boolean);
}

function colsToCsv(value: unknown): string {
  if (!Array.isArray(value)) return "";
  return value.filter((item): item is string => typeof item === "string" && item.trim() !== "").join(", ");
}

function readScopeRules(shardRule: Record<string, unknown> | null | undefined): {
  tenant_cols: string;
  warehouse_cols: string;
  seller_cols: string;
} {
  const raw = shardRule?.scope_rules;
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) {
    return { tenant_cols: "", warehouse_cols: "", seller_cols: "" };
  }
  const rules = raw as Record<string, unknown>;
  return {
    tenant_cols: colsToCsv(rules.tenant_cols),
    warehouse_cols: colsToCsv(rules.warehouse_cols),
    seller_cols: colsToCsv(rules.seller_cols),
  };
}

/** 分片规则 JSON 编辑区不重复展示 scope_rules，改由独立三行输入维护 */
function shardRuleJsonWithoutScope(shardRule: Record<string, unknown> | null | undefined): string {
  if (!shardRule || Object.keys(shardRule).length === 0) return "";
  const rest = { ...shardRule };
  delete rest.scope_rules;
  if (Object.keys(rest).length === 0) return "";
  return JSON.stringify(rest, null, 2);
}

function mergeShardRuleWithScope(
  base: Record<string, unknown> | null,
  tenantColsRaw: string,
  warehouseColsRaw: string,
  sellerColsRaw: string,
): Record<string, unknown> | null {
  const tenant_cols = parseCsvList(tenantColsRaw);
  const warehouse_cols = parseCsvList(warehouseColsRaw);
  const seller_cols = parseCsvList(sellerColsRaw);
  const next: Record<string, unknown> = { ...(base ?? {}) };
  delete next.scope_rules;
  if (tenant_cols.length || warehouse_cols.length || seller_cols.length) {
    next.scope_rules = { tenant_cols, warehouse_cols, seller_cols };
  }
  return Object.keys(next).length > 0 ? next : null;
}

async function readApiError(response: Response, fallback: string): Promise<string> {
  try {
    const body = (await response.json()) as { message?: unknown; detail?: unknown };
    if (typeof body.message === "string" && body.message) return body.message;
    if (typeof body.detail === "string" && body.detail) return body.detail;
    if (body.detail && typeof body.detail === "object" && !Array.isArray(body.detail)) {
      const detail = body.detail as { message?: unknown; code?: unknown };
      if (typeof detail.message === "string" && detail.message) return detail.message;
    }
    if (Array.isArray(body.detail)) {
      const parts = body.detail.map((item) => {
        if (typeof item === "string") return item;
        if (!item || typeof item !== "object") return String(item);
        const row = item as { loc?: unknown; msg?: unknown };
        const loc = Array.isArray(row.loc)
          ? row.loc.filter((part) => part !== "body").join(".")
          : "";
        const msg = typeof row.msg === "string" ? row.msg : JSON.stringify(item);
        return loc ? `${loc}: ${msg}` : msg;
      });
      if (parts.length > 0) return parts.join("；");
    }
  } catch {
    /* ignore */
  }
  return fallback;
}

async function readDryRunError(response: Response): Promise<string> {
  return readApiError(response, `护栏试跑失败 HTTP ${response.status}`);
}

/** 弹窗内「测试连接」响应（含 table_count，列表体检类型未声明该字段） */
interface TestConnectionResult {
  ok: boolean;
  read_only?: boolean | null;
  latency_ms?: number | null;
  table_count?: number | null;
  message?: string | null;
}

async function adminDryRunWithScope(
  workspaceId: number,
  datasourceId: number,
  sql: string,
  scope_context?: ScopeContextPayload,
): Promise<SqlDryRunOut> {
  const payload: Record<string, unknown> = { sql };
  if (scope_context) payload.scope_context = scope_context;
  const response = await authFetch(
    `${AGENT_API_URL}/api/admin/workspaces/${workspaceId}/datasources/${datasourceId}/dry-run`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    },
  );
  if (!response.ok) throw new Error(await readDryRunError(response));
  return (await response.json()) as SqlDryRunOut;
}

export function GuardCodeTag({ code }: { code: string }) {
  return (
    <span className="inline-flex items-center rounded border border-line-strong bg-surface px-1.5 py-0.5 font-mono text-[11px] text-ink-2">
      {code}
    </span>
  );
}

export function DecisionBadge({ allowed }: { allowed: boolean }) {
  return (
    <span
      className={cn(
        "inline-flex items-center rounded border px-1.5 py-0.5 text-[11px] font-medium",
        allowed ? "border-line-strong text-ink-2" : "border-over/40 text-over",
      )}
    >
      {allowed ? "放行" : "拦截"}
    </span>
  );
}

function HealthBadge({
  ds,
  result,
  checking,
}: {
  ds: WorkspaceDatasourceOut;
  result?: DatasourceHealthCheckOut;
  checking: boolean;
}) {
  if (checking) return <span className="text-[11px] text-muted">体检中…</span>;
  const status = result ? (result.ok ? "ok" : "failed") : ds.health_status;
  if (status === "ok") {
    // 无本地体检结果时，后端 health_status === "ok" 即代表只读已确认
    const readOnly = result ? result.read_only : true;
    return (
      <div className="space-y-0.5">
        <span className="text-[11px] text-ink">连通正常</span>
        <p className="text-[11px] text-muted">
          {readOnly === false ? "账号具备写权限" : readOnly === true ? "只读已确认" : "只读未知"}
          {result?.latency_ms != null ? ` · ${result.latency_ms}ms` : ""}
        </p>
      </div>
    );
  }
  if (status === "failed") {
    return (
      <div className="space-y-0.5">
        <span className="text-[11px] text-over">体检失败</span>
        <p className="line-clamp-2 max-w-[180px] text-[11px] text-muted">
          {result?.message || ds.health_message || "连接失败"}
        </p>
      </div>
    );
  }
  return <span className="text-[11px] text-faint">未体检</span>;
}

interface FormState {
  name: string;
  engine: DatasourceEngine;
  dsn: string;
  pool_max: string;
  timeout_ms: string;
  max_rows: string;
  shard_rule: string;
  /** 数据维度别名：服务商/租户列 */
  scope_tenant_cols: string;
  /** 数据维度别名：仓库列 */
  scope_warehouse_cols: string;
  /** 数据维度别名：卖家列 */
  scope_seller_cols: string;
  sensitive_columns: string;
  is_enabled: boolean;
}

function emptyForm(): FormState {
  return {
    name: "",
    engine: "postgresql",
    dsn: DEFAULT_PG_DSN,
    pool_max: "3",
    timeout_ms: "3000",
    max_rows: "20",
    shard_rule: "",
    scope_tenant_cols: "",
    scope_warehouse_cols: "",
    scope_seller_cols: "",
    sensitive_columns: "",
    is_enabled: true,
  };
}

function formFromDatasource(ds: WorkspaceDatasourceOut): FormState {
  const shard = ds.shard_rule && typeof ds.shard_rule === "object" ? ds.shard_rule : null;
  const scope = readScopeRules(shard);
  return {
    name: ds.name,
    engine: ds.engine,
    dsn: "",
    pool_max: String(ds.pool_max),
    timeout_ms: String(ds.timeout_ms),
    max_rows: String(ds.max_rows),
    shard_rule: shardRuleJsonWithoutScope(shard),
    scope_tenant_cols: scope.tenant_cols,
    scope_warehouse_cols: scope.warehouse_cols,
    scope_seller_cols: scope.seller_cols,
    sensitive_columns: (ds.sensitive_columns ?? []).join(", "),
    is_enabled: ds.is_enabled,
  };
}

function clampInt(raw: string, min: number, max: number, label: string): number {
  const value = Number(raw);
  if (!Number.isInteger(value) || value < min || value > max) {
    throw new Error(`${label}需为 ${min}~${max} 的整数`);
  }
  return value;
}

function DatasourceFormDialog({
  workspaceId,
  editing,
  onClose,
  onSaved,
}: {
  workspaceId: number;
  editing: WorkspaceDatasourceOut | null;
  onClose: () => void;
  onSaved: () => void;
}) {
  const [form, setForm] = useState<FormState>(() =>
    editing ? formFromDatasource(editing) : emptyForm(),
  );
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] = useState<TestConnectionResult | null>(null);
  const [testError, setTestError] = useState<string | null>(null);

  function clearTestState() {
    setTestResult(null);
    setTestError(null);
  }

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      if (saving) return;
      onClose();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [onClose, saving]);

  async function onTestConnection() {
    if (!editing && !form.dsn.trim()) {
      setTestResult(null);
      setTestError("请先填写连接串");
      return;
    }
    setTesting(true);
    setTestError(null);
    setTestResult(null);
    try {
      const response = await authFetch(
        `${AGENT_API_URL}/api/admin/workspaces/${workspaceId}/datasources/test-connection`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            engine: form.engine,
            ...(form.dsn.trim() ? { dsn: form.dsn.trim() } : {}),
            timeout_ms: Number(form.timeout_ms) || 3000,
            ...(editing ? { datasource_id: editing.id } : {}),
          }),
        },
      );
      if (!response.ok) {
        throw new Error(await readApiError(response, `测试连接失败 HTTP ${response.status}`));
      }
      const result = (await response.json()) as TestConnectionResult;
      if (!result.ok) {
        setTestError(result.message?.trim() || "连接测试失败");
        return;
      }
      setTestResult(result);
    } catch (err) {
      setTestError(err instanceof Error ? err.message : "连接测试失败");
    } finally {
      setTesting(false);
    }
  }

  async function onSubmit(event: FormEvent) {
    event.preventDefault();
    setError(null);
    setSaving(true);
    try {
      const pool_max = clampInt(form.pool_max, 1, 5, "连接池上限");
      const timeout_ms = clampInt(form.timeout_ms, 500, 10000, "超时毫秒");
      const max_rows = clampInt(form.max_rows, 1, 50, "最大行数");
      let baseShard: Record<string, unknown> | null = null;
      if (form.shard_rule.trim()) {
        let parsed: unknown;
        try {
          parsed = JSON.parse(form.shard_rule);
        } catch {
          throw new Error("分片规则不是合法 JSON");
        }
        if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
          throw new Error("分片规则需为 JSON 对象");
        }
        baseShard = parsed as Record<string, unknown>;
      }
      const shard_rule = mergeShardRuleWithScope(
        baseShard,
        form.scope_tenant_cols,
        form.scope_warehouse_cols,
        form.scope_seller_cols,
      );
      const sensitive_columns = parseCsvList(form.sensitive_columns);
      const name = form.name.trim();
      if (!name) throw new Error("请填写数据源名称");

      if (editing) {
        await adminPatchDatasource(workspaceId, editing.id, {
          name,
          engine: form.engine,
          dsn: form.dsn.trim() || undefined,
          is_enabled: form.is_enabled,
          pool_max,
          timeout_ms,
          max_rows,
          shard_rule,
          sensitive_columns,
        });
      } else {
        if (!form.dsn.trim()) throw new Error("请填写连接串或 env: 引用");
        const payload: WorkspaceDatasourceCreateIn = {
          name,
          engine: form.engine,
          dsn: form.dsn.trim(),
          is_enabled: form.is_enabled,
          pool_max,
          timeout_ms,
          max_rows,
          shard_rule,
          sensitive_columns,
        };
        await adminCreateDatasource(workspaceId, payload);
      }
      onSaved();
    } catch (err) {
      setError(err instanceof Error ? err.message : "保存失败");
    } finally {
      setSaving(false);
    }
  }

  const dsnWarn = form.dsn.trim() !== "" && !isEnvRef(form.dsn);

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/30 p-4">
      <form
        onSubmit={onSubmit}
        className="thin-scroll flex max-h-[90vh] w-full max-w-xl flex-col overflow-y-auto rounded-lg border border-line-strong bg-canvas"
      >
        <header className="flex items-center justify-between border-b border-line px-4 py-3">
          <h3 className="text-sm font-medium text-ink">{editing ? "编辑数据源" : "新增数据源"}</h3>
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
            <span className="mb-1 block text-xs text-muted">名称</span>
            <Input
              value={form.name}
              onChange={(e) => setForm({ ...form, name: e.target.value })}
              placeholder="例如 cloud-wms-readonly"
              required
            />
          </label>

          <div>
            <span className="mb-1 block text-xs text-muted">数据库引擎</span>
            <div className="inline-flex rounded-md border border-line-strong p-0.5">
              {(["postgresql", "mysql"] as DatasourceEngine[]).map((engine) => (
                <button
                  key={engine}
                  type="button"
                  onClick={() => {
                    clearTestState();
                    setForm((prev) => ({
                      ...prev,
                      engine,
                      // 新增模式切到 MySQL 时，清掉仍为 PG 默认值的连接串，避免误提交
                      dsn: !editing && engine === "mysql" && prev.dsn.trim() === DEFAULT_PG_DSN ? "" : prev.dsn,
                    }));
                  }}
                  className={cn(
                    "rounded px-3 py-1 text-xs transition-colors",
                    form.engine === engine ? "bg-primary text-primary-foreground" : "text-ink-2 hover:bg-fill",
                  )}
                >
                  {engine === "postgresql" ? "PostgreSQL" : "MySQL"}
                </button>
              ))}
            </div>
          </div>

          <label className="block">
            <span className="mb-1 block text-xs text-muted">
              连接串{editing ? "（留空表示不修改）" : ""}
            </span>
            <Input
              value={form.dsn}
              onChange={(e) => {
                clearTestState();
                setForm({ ...form, dsn: e.target.value });
              }}
              placeholder={editing ? editing.dsn_masked : DSN_PLACEHOLDER[form.engine]}
              className="font-mono text-xs"
              autoComplete="off"
            />
            <p className={cn("mt-1 text-[11px]", dsnWarn ? "text-under" : "text-faint")}>
              {dsnWarn
                ? "检测到明文连接串，建议改用 env:DATABASE_URL 形式引用环境变量，避免密码入库。"
                : "推荐使用 env:DATABASE_URL 引用环境变量，凭据不落库；账号应仅授予只读权限。"}
            </p>
          </label>

          <div className="grid grid-cols-3 gap-3">
            <label className="block">
              <span className="mb-1 block text-xs text-muted">连接池上限（1~5）</span>
              <Input
                type="number"
                min={1}
                max={5}
                value={form.pool_max}
                onChange={(e) => setForm({ ...form, pool_max: e.target.value })}
              />
            </label>
            <label className="block">
              <span className="mb-1 block text-xs text-muted">超时 ms（500~10000）</span>
              <Input
                type="number"
                min={500}
                max={10000}
                step={100}
                value={form.timeout_ms}
                onChange={(e) => {
                  clearTestState();
                  setForm({ ...form, timeout_ms: e.target.value });
                }}
              />
            </label>
            <label className="block">
              <span className="mb-1 block text-xs text-muted">最大行数（1~50）</span>
              <Input
                type="number"
                min={1}
                max={50}
                value={form.max_rows}
                onChange={(e) => setForm({ ...form, max_rows: e.target.value })}
              />
            </label>
          </div>

          <label className="block">
            <span className="mb-1 block text-xs text-muted">分片规则（JSON，可选）</span>
            <Textarea
              value={form.shard_rule}
              onChange={(e) => setForm({ ...form, shard_rule: e.target.value })}
              placeholder={'{"table": "orders", "pattern": "orders_{00..15}", "key": "tenant_code"}'}
              className="min-h-[72px] font-mono text-xs"
              spellCheck={false}
            />
          </label>

          <div className="space-y-2 rounded-md border border-line p-3">
            <div>
              <p className="text-xs text-muted">数据维度别名（可选）</p>
              <p className="mt-0.5 text-[11px] text-faint">
                逗号分隔列名别名，保存后写入分片规则的 scope_rules，供护栏按表列自感知匹配。
              </p>
            </div>
            <label className="block">
              <span className="mb-1 block text-xs text-muted">服务商/租户列</span>
              <Input
                value={form.scope_tenant_cols}
                onChange={(e) => setForm({ ...form, scope_tenant_cols: e.target.value })}
                placeholder="supplierId, supplier_id"
                className="font-mono text-xs"
              />
            </label>
            <label className="block">
              <span className="mb-1 block text-xs text-muted">仓库列</span>
              <Input
                value={form.scope_warehouse_cols}
                onChange={(e) => setForm({ ...form, scope_warehouse_cols: e.target.value })}
                placeholder="warehouseId, stockWarehouseId, warehouse_id, warehouseid"
                className="font-mono text-xs"
              />
            </label>
            <label className="block">
              <span className="mb-1 block text-xs text-muted">卖家列</span>
              <Input
                value={form.scope_seller_cols}
                onChange={(e) => setForm({ ...form, scope_seller_cols: e.target.value })}
                placeholder="companyId, company_id"
                className="font-mono text-xs"
              />
            </label>
          </div>

          <label className="block">
            <span className="mb-1 block text-xs text-muted">敏感列（逗号分隔，结果中自动脱敏）</span>
            <Input
              value={form.sensitive_columns}
              onChange={(e) => setForm({ ...form, sensitive_columns: e.target.value })}
              placeholder="tracking_no, external_order_no"
              className="font-mono text-xs"
            />
          </label>

          <label className="flex items-center gap-2 text-xs text-ink-2">
            <input
              type="checkbox"
              checked={form.is_enabled}
              onChange={(e) => setForm({ ...form, is_enabled: e.target.checked })}
            />
            {editing ? "启用该数据源" : "创建后立即启用"}
          </label>

          {error ? <p className="text-xs text-over">{error}</p> : null}
          {testError ? <p className="text-xs text-over">{testError}</p> : null}
          {testResult ? (
            <div className="rounded-md border border-line px-3 py-2 text-xs text-ink-2">
              连通正常 ·{" "}
              {testResult.read_only === false ? "账号具备写权限" : "只读已确认"}
              {" · "}共 {testResult.table_count ?? 0} 张表
              {" · "}
              {testResult.latency_ms != null ? `${testResult.latency_ms}ms` : "—"}
            </div>
          ) : null}
        </div>

        <footer className="flex items-center justify-end gap-2 border-t border-line px-4 py-3">
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={testing || saving}
            onClick={() => void onTestConnection()}
          >
            <Activity className="size-3.5" />
            {testing ? "测试中…" : "测试连接"}
          </Button>
          <Button type="button" variant="outline" size="sm" onClick={onClose}>
            取消
          </Button>
          <Button type="submit" size="sm" disabled={saving || testing}>
            {saving ? "保存中…" : "保存"}
          </Button>
        </footer>
      </form>
    </div>
  );
}

function renderCell(value: unknown): string {
  if (value == null) return "NULL";
  if (typeof value === "object") return JSON.stringify(value);
  return String(value);
}

function DryRunDrawer({
  workspaceId,
  datasource,
  onClose,
}: {
  workspaceId: number;
  datasource: WorkspaceDatasourceOut;
  onClose: () => void;
}) {
  const [sql, setSql] = useState(DRY_RUN_PRESETS[0].sql);
  const [perspective, setPerspective] = useState<MockPerspective>("off");
  const [tenantIds, setTenantIds] = useState("");
  const [warehouseIds, setWarehouseIds] = useState("");
  const [sellerIds, setSellerIds] = useState("");
  const [running, setRunning] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<SqlDryRunOut | null>(null);
  const [lastPerspective, setLastPerspective] = useState<MockPerspective>("off");
  const [lastScopeSummary, setLastScopeSummary] = useState<string | null>(null);

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      onClose();
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [onClose]);

  async function onRun() {
    if (!sql.trim()) {
      setError("请输入待试跑的 SQL");
      return;
    }

    let scope_context: ScopeContextPayload | undefined;
    if (perspective !== "off") {
      const tenants = parseCsvList(tenantIds);
      const wh = parseCsvList(warehouseIds);
      const sellers = parseCsvList(sellerIds);
      if (perspective === "warehouse" && wh.length === 0) {
        setError("仓库视角请至少填写一个仓库 ID");
        return;
      }
      if (perspective === "seller" && sellers.length === 0) {
        setError("卖家视角请至少填写一个卖家 ID");
        return;
      }
      scope_context = {
        scope_type: perspective,
        tenant_ids: tenants,
        warehouse_ids: perspective === "warehouse" ? wh : [],
        seller_ids: perspective === "seller" ? sellers : [],
      };
    }

    setRunning(true);
    setError(null);
    setResult(null);
    try {
      const out = await adminDryRunWithScope(workspaceId, datasource.id, sql.trim(), scope_context);
      setResult(out);
      setLastPerspective(perspective);
      if (scope_context) {
        const bits = [
          scope_context.tenant_ids.length
            ? `服务商 ${scope_context.tenant_ids.join(",")}`
            : "不限服务商",
        ];
        if (scope_context.warehouse_ids.length) bits.push(`仓库 ${scope_context.warehouse_ids.join(",")}`);
        if (scope_context.seller_ids.length) bits.push(`卖家 ${scope_context.seller_ids.join(",")}`);
        setLastScopeSummary(bits.join(" · "));
      } else {
        setLastScopeSummary(null);
      }
    } catch (err) {
      setResult(null);
      setError(err instanceof Error ? err.message : "试跑失败");
    } finally {
      setRunning(false);
    }
  }

  const columns = useMemo(() => {
    if (!result) return [] as string[];
    if (result.columns?.length) return result.columns;
    const first = result.rows?.[0];
    if (first && !Array.isArray(first)) return Object.keys(first);
    return [];
  }, [result]);

  return (
    <div className="fixed inset-0 z-50 flex justify-end bg-black/30">
      <aside className="flex h-full w-full max-w-2xl flex-col border-l border-line-strong bg-canvas">
        <header className="flex items-center justify-between border-b border-line px-4 py-3">
          <div className="min-w-0">
            <h3 className="text-sm font-medium text-ink">护栏在线试跑</h3>
            <p className="mt-0.5 truncate text-xs text-muted">
              {datasource.name} · {ENGINE_LABEL[datasource.engine]}
            </p>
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

        <div className="thin-scroll min-h-0 flex-1 space-y-4 overflow-y-auto px-4 py-4">
          <div>
            <p className="mb-1.5 text-xs text-muted">示例</p>
            <div className="flex flex-wrap gap-1.5">
              {DRY_RUN_PRESETS.map((preset) => (
                <Button
                  key={preset.label}
                  type="button"
                  size="sm"
                  variant="outline"
                  onClick={() => {
                    setSql(preset.sql);
                    setResult(null);
                    setError(null);
                  }}
                >
                  {preset.label}
                </Button>
              ))}
            </div>
          </div>

          <div className="space-y-2 rounded-md border border-line p-3">
            <label className="block">
              <span className="mb-1 block text-xs text-muted">模拟视角</span>
              <select
                value={perspective}
                onChange={(e) => {
                  setPerspective(e.target.value as MockPerspective);
                  setResult(null);
                  setError(null);
                }}
                className="h-8 w-full rounded-md border border-black/20 bg-card px-2 text-xs text-ink outline-none hover:border-black/30 focus-visible:border-accent focus-visible:ring-2 focus-visible:ring-ring/25"
                aria-label="模拟视角"
              >
                {MOCK_PERSPECTIVE_OPTIONS.map((opt) => (
                  <option key={opt.value} value={opt.value}>
                    {opt.label}
                  </option>
                ))}
              </select>
            </label>

            {perspective !== "off" ? (
              <div className="grid gap-2 sm:grid-cols-2">
                <label className="block sm:col-span-2">
                  <span className="mb-1 block text-xs text-muted">服务商 ID（逗号分隔，留空不限）</span>
                  <Input
                    value={tenantIds}
                    onChange={(e) => setTenantIds(e.target.value)}
                    placeholder="例如 1001, 1021（留空表示不限服务商）"
                    className="font-mono text-xs"
                  />
                </label>
                {perspective === "warehouse" ? (
                  <label className="block sm:col-span-2">
                    <span className="mb-1 block text-xs text-muted">仓库 ID（逗号分隔）</span>
                    <Input
                      value={warehouseIds}
                      onChange={(e) => setWarehouseIds(e.target.value)}
                      placeholder="WH-US-01, WH-US-02"
                      className="font-mono text-xs"
                    />
                  </label>
                ) : null}
                {perspective === "seller" ? (
                  <label className="block sm:col-span-2">
                    <span className="mb-1 block text-xs text-muted">卖家 ID（逗号分隔）</span>
                    <Input
                      value={sellerIds}
                      onChange={(e) => setSellerIds(e.target.value)}
                      placeholder="SELLER-A, SELLER-B"
                      className="font-mono text-xs"
                    />
                  </label>
                ) : null}
              </div>
            ) : (
              <p className="text-[11px] text-faint">不启用时按原护栏逻辑试跑，不附加数据范围上下文。</p>
            )}
          </div>

          <div>
            <Textarea
              value={sql}
              onChange={(e) => setSql(e.target.value)}
              className="min-h-[110px] font-mono text-xs"
              spellCheck={false}
              aria-label="待试跑 SQL"
            />
            <div className="mt-2 flex items-center justify-between gap-3">
              <p className="text-[11px] text-faint">试跑同样经过全部护栏，并写入 SQL 审计。</p>
              <Button type="button" size="sm" onClick={() => void onRun()} disabled={running}>
                <Play className="size-3.5" />
                {running ? "运行中…" : "运行"}
              </Button>
            </div>
          </div>

          {error ? <p className="text-xs text-over">{error}</p> : null}

          {result ? (
            <section className="space-y-3 rounded-md border border-line p-3">
              <div className="flex flex-wrap items-center gap-2">
                <DecisionBadge allowed={result.allowed} />
                <span
                  className={cn(
                    "inline-flex items-center rounded border px-1.5 py-0.5 text-[11px]",
                    result.allowed ? "border-line-strong text-ink-2" : "border-over/40 text-over",
                  )}
                >
                  {result.allowed ? "护栏放行" : "护栏拦截"}
                </span>
                {(result.guard_codes ?? []).map((code) => (
                  <GuardCodeTag key={code} code={code} />
                ))}
              </div>
              <p className="text-[11px] text-muted">
                模拟视角：{MOCK_PERSPECTIVE_LABEL[lastPerspective]}
                {lastScopeSummary ? ` · ${lastScopeSummary}` : ""}
              </p>
              {result.reason ? (
                <p className={cn("text-xs", result.allowed ? "text-ink-2" : "text-over")}>{result.reason}</p>
              ) : (
                <p className="text-xs text-faint">{result.allowed ? "未返回说明，已按护栏放行。" : "未返回拦截原因。"}</p>
              )}

              <dl className="grid grid-cols-3 gap-3 text-xs">
                {result.allowed ? (
                  <div>
                    <dt className="text-muted">EXPLAIN 预估行数</dt>
                    <dd className="mt-0.5 font-mono text-ink">{result.explain_rows ?? "—"}</dd>
                  </div>
                ) : null}
                <div>
                  <dt className="text-muted">耗时</dt>
                  <dd className="mt-0.5 font-mono text-ink">
                    {result.elapsed_ms != null ? `${result.elapsed_ms} ms` : "—"}
                  </dd>
                </div>
                {result.allowed ? (
                  <div>
                    <dt className="text-muted">缓存</dt>
                    <dd className="mt-0.5 text-ink">{result.cache_hit ? "命中" : "未命中"}</dd>
                  </div>
                ) : null}
              </dl>

              {result.allowed ? (
                <div className="text-xs">
                  <span className="text-muted">已脱敏字段：</span>
                  {result.masked_columns?.length ? (
                    <span className="font-mono text-ink-2">{result.masked_columns.join("、")}</span>
                  ) : (
                    <span className="text-faint">无</span>
                  )}
                </div>
              ) : null}

              {result.allowed ? (
                columns.length > 0 && result.rows?.length ? (
                  <div className="thin-scroll overflow-x-auto rounded border border-line">
                    <table className="w-full min-w-max text-left text-xs">
                      <thead className="bg-surface text-muted">
                        <tr>
                          {columns.map((col) => (
                            <th key={col} className="border-b border-line px-2.5 py-1.5 font-medium">
                              {col}
                            </th>
                          ))}
                        </tr>
                      </thead>
                      <tbody>
                        {result.rows.map((row, rowIndex) => (
                          <tr key={rowIndex} className="border-b border-line last:border-b-0">
                            {columns.map((col, colIndex) => (
                              <td
                                key={col}
                                className="max-w-[260px] truncate px-2.5 py-1.5 font-mono text-ink-2"
                                title={renderCell(
                                  Array.isArray(row) ? row[colIndex] : (row as Record<string, unknown>)[col],
                                )}
                              >
                                {renderCell(
                                  Array.isArray(row) ? row[colIndex] : (row as Record<string, unknown>)[col],
                                )}
                              </td>
                            ))}
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                ) : (
                  <p className="text-xs text-faint">查询放行，无返回行。</p>
                )
              ) : null}
              {result.truncated ? (
                <p className="text-[11px] text-faint">结果已按最大行数截断。</p>
              ) : null}
            </section>
          ) : null}
        </div>
      </aside>
    </div>
  );
}

export function DatasourcesPanel() {
  const dialog = useActionDialog();
  const [workspaces, setWorkspaces] = useState<WorkspaceOut[]>([]);
  const [workspaceId, setWorkspaceId] = useState<number | null>(null);
  const [datasources, setDatasources] = useState<WorkspaceDatasourceOut[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [health, setHealth] = useState<Record<number, DatasourceHealthCheckOut>>({});
  const [checkingId, setCheckingId] = useState<number | null>(null);
  const [formOpen, setFormOpen] = useState(false);
  const [editing, setEditing] = useState<WorkspaceDatasourceOut | null>(null);
  const [dryRunTarget, setDryRunTarget] = useState<WorkspaceDatasourceOut | null>(null);

  const loadDatasources = useCallback(async (id: number) => {
    setLoading(true);
    setError(null);
    // 重新拉取后以服务端体检状态为准，避免改引擎 / DSN 后仍显示旧的「连通正常」
    setHealth({});
    try {
      setDatasources(await adminListDatasources(id));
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
      if (!cancelled) void loadDatasources(workspaceId);
    });
    return () => {
      cancelled = true;
    };
  }, [workspaceId, loadDatasources]);

  async function onTest(ds: WorkspaceDatasourceOut) {
    if (workspaceId == null) return;
    setCheckingId(ds.id);
    setError(null);
    try {
      const result = await adminTestDatasource(workspaceId, ds.id);
      setHealth((prev) => ({ ...prev, [ds.id]: result }));
    } catch (err) {
      setHealth((prev) => ({
        ...prev,
        [ds.id]: { ok: false, message: err instanceof Error ? err.message : "体检失败" },
      }));
    } finally {
      setCheckingId(null);
    }
  }

  async function onToggle(ds: WorkspaceDatasourceOut) {
    if (workspaceId == null) return;
    setError(null);
    try {
      const updated = await adminPatchDatasource(workspaceId, ds.id, { is_enabled: !ds.is_enabled });
      setDatasources((prev) => prev.map((item) => (item.id === ds.id ? updated : item)));
    } catch (err) {
      setError(err instanceof Error ? err.message : "更新失败");
    }
  }

  async function onDelete(ds: WorkspaceDatasourceOut) {
    if (workspaceId == null) return;
    const ok = await dialog.confirm({
      title: "删除数据源",
      description: `确认删除数据源「${ds.name}」？`,
      confirmText: "删除",
      destructive: true,
    });
    if (!ok) return;
    setError(null);
    try {
      await adminDeleteDatasource(workspaceId, ds.id);
      await loadDatasources(workspaceId);
    } catch (err) {
      setError(err instanceof Error ? err.message : "删除失败");
    }
  }

  return (
    <div className="flex h-full min-h-0 flex-col">
      <header className="flex flex-wrap items-center justify-between gap-3 border-b border-line px-5 py-3">
        <div className="flex items-center gap-3">
          <ShieldCheck className="size-4 text-muted" />
          <div>
            <h2 className="text-sm font-semibold text-ink">数据源与护栏</h2>
            <p className="mt-0.5 text-xs text-muted">按工作区配置只读数据源，查询统一经过 SQL 护栏。</p>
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
            onClick={() => workspaceId != null && void loadDatasources(workspaceId)}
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
            新增数据源
          </Button>
        </div>
      </header>

      <div className="thin-scroll min-h-0 flex-1 overflow-auto p-5">
        {error ? <p className="mb-3 text-xs text-over">{error}</p> : null}

        {loading ? (
          <p className="text-sm text-muted">加载中…</p>
        ) : datasources.length === 0 ? (
          <p className="text-sm text-muted">当前工作区暂无数据源，点击右上角「新增数据源」。</p>
        ) : (
          <div className="overflow-x-auto rounded-md border border-line">
            <table className="w-full min-w-[960px] text-left text-xs">
              <thead className="bg-surface text-muted">
                <tr>
                  <th className="border-b border-line px-3 py-2 font-medium">名称</th>
                  <th className="border-b border-line px-3 py-2 font-medium">引擎</th>
                  <th className="border-b border-line px-3 py-2 font-medium">连接</th>
                  <th className="border-b border-line px-3 py-2 font-medium">只读体检</th>
                  <th className="border-b border-line px-3 py-2 font-medium">池 / 超时 / 行数</th>
                  <th className="border-b border-line px-3 py-2 font-medium">启用</th>
                  <th className="border-b border-line px-3 py-2 text-right font-medium">操作</th>
                </tr>
              </thead>
              <tbody>
                {datasources.map((ds) => {
                  const env = ds.uses_env ?? isEnvRef(ds.dsn_masked);
                  return (
                    <tr key={ds.id} className="border-b border-line align-top last:border-b-0">
                      <td className="px-3 py-2.5">
                        <p className="font-medium text-ink">{ds.name}</p>
                        <p className="mt-0.5 text-[11px] text-faint">
                          更新于 {formatTime(ds.updated_at ?? ds.created_at)}
                        </p>
                      </td>
                      <td className="px-3 py-2.5">
                        <span className="rounded border border-line-strong px-1.5 py-0.5 font-mono text-[11px] text-ink-2">
                          {ENGINE_LABEL[ds.engine] ?? ds.engine}
                        </span>
                      </td>
                      <td className="px-3 py-2.5">
                        <p className="max-w-[240px] truncate font-mono text-[11px] text-ink-2" title={ds.dsn_masked}>
                          {ds.dsn_masked}
                        </p>
                        <p className="mt-0.5 text-[11px] text-faint">{env ? "Env 引用" : "已脱敏明文"}</p>
                      </td>
                      <td className="px-3 py-2.5">
                        <HealthBadge ds={ds} result={health[ds.id]} checking={checkingId === ds.id} />
                      </td>
                      <td className="px-3 py-2.5 font-mono text-[11px] text-ink-2">
                        {ds.pool_max} / {ds.timeout_ms}ms / {ds.max_rows}
                      </td>
                      <td className="px-3 py-2.5">
                        <button
                          type="button"
                          role="switch"
                          aria-checked={ds.is_enabled}
                          aria-label={ds.is_enabled ? "停用数据源" : "启用数据源"}
                          onClick={() => void onToggle(ds)}
                          className={cn(
                            "relative h-5 w-9 rounded-full border transition-colors",
                            ds.is_enabled ? "border-primary bg-primary" : "border-line-strong bg-fill",
                          )}
                        >
                          <span
                            className={cn(
                              "absolute top-0.5 size-3.5 rounded-full bg-white transition-all",
                              ds.is_enabled ? "left-[18px]" : "left-0.5 bg-faint",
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
                            disabled={checkingId === ds.id}
                            onClick={() => void onTest(ds)}
                          >
                            <Activity className="size-3.5" />
                            体检
                          </Button>
                          <Button type="button" size="sm" variant="ghost" onClick={() => setDryRunTarget(ds)}>
                            <Play className="size-3.5" />
                            护栏试跑
                          </Button>
                          <Button
                            type="button"
                            size="sm"
                            variant="ghost"
                            onClick={() => {
                              setEditing(ds);
                              setFormOpen(true);
                            }}
                          >
                            <Pencil className="size-3.5" />
                            编辑
                          </Button>
                          <Button type="button" size="sm" variant="ghost" onClick={() => void onDelete(ds)}>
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
        <DatasourceFormDialog
          key={editing?.id ?? "new"}
          workspaceId={workspaceId}
          editing={editing}
          onClose={() => setFormOpen(false)}
          onSaved={() => {
            setFormOpen(false);
            if (editing) {
              const savedId = editing.id;
              setHealth((prev) => {
                const next = { ...prev };
                delete next[savedId];
                return next;
              });
            }
            void loadDatasources(workspaceId);
          }}
        />
      ) : null}

      {dryRunTarget && workspaceId != null ? (
        <DryRunDrawer
          key={dryRunTarget.id}
          workspaceId={workspaceId}
          datasource={dryRunTarget}
          onClose={() => setDryRunTarget(null)}
        />
      ) : null}
    </div>
  );
}
