"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { Collapsible } from "@base-ui/react/collapsible";
import { ChevronDown } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { ScrollArea } from "@/components/ui/scroll-area";
import { TabGroup, TabPanel } from "@/components/ui/tabs";
import { useAuth } from "@/components/providers/auth-provider";
import { useDataMode } from "@/components/providers/data-mode";
import { RuleContent, resolveRuleBody } from "@/components/inspector/rule-content";
import { fetchChunkDetail, type ChunkDetail } from "@/lib/api";
import { TICKET_TYPE_LABEL } from "@/lib/constants";
import { displayValue, formatCny } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { CitationItem, DatasourceQueryRecord, OpsSnapshot } from "@/lib/types";

const ORDER_FIELDS: [string, string][] = [
  ["order_no", "订单号"],
  ["external_order_no", "外部单号"],
  ["tenant_code", "租户"],
  ["tenant_name", "租户名称"],
  ["source_channel", "来源"],
  ["warehouse_code", "仓库"],
  ["shop_platform", "平台"],
  ["shop_sku", "店铺 SKU"],
  ["warehouse_sku", "仓内 SKU"],
  ["quantity", "数量"],
  ["order_status", "订单状态"],
  ["warehouse_task_status", "仓内作业"],
  ["carrier_code", "承运商"],
  ["tracking_no", "运单号"],
  ["audit_block_reason", "拦截原因"],
  ["total_fee_cny", "费用合计"],
  ["archived_at", "归档时间"],
  ["completed_at", "完成时间"],
];

function FieldList({
  data,
  fields,
}: {
  data: Record<string, unknown>;
  fields: [string, string][];
}) {
  return (
    <dl className="kv px-2">
      {fields.map(([key, label]) => (
        <div key={key} className="contents">
          <dt>{label}</dt>
          <dd className="break-all">{displayValue(data[key])}</dd>
        </div>
      ))}
    </dl>
  );
}

function FullChunkView({ detail }: { detail: ChunkDetail }) {
  const { body, highlight } = resolveRuleBody(detail);
  const title = detail.doc_title?.trim();
  const section = detail.section_title?.trim();
  return (
    <div className="mt-3 rounded-lg border border-line bg-white p-3">
      {title || section ? (
        <div className="mb-3 space-y-0.5 border-b border-line pb-2">
          {title ? <p className="text-[13px] font-semibold text-ink">{title}</p> : null}
          {section ? <p className="text-[12px] text-muted">{section}</p> : null}
        </div>
      ) : null}
      <RuleContent content={body} highlight={highlight} />
      {!detail.highlight_verified ? (
        <p className="mt-2 text-[11px] text-under">偏移校验未通过，已按完整上下文回退展示。</p>
      ) : null}
    </div>
  );
}

type ChunkState =
  | { status: "idle" }
  | { status: "loading"; chunkId: string }
  | { status: "ready"; chunkId: string; detail: ChunkDetail | null; error: string | null };

const OPERATOR_TIME_KEYS = [
  "time",
  "operTime",
  "createTime",
  "create_time",
  "updateTime",
  "update_time",
  "oper_time",
];
const OPERATOR_TITLE_KEYS = ["title", "action", "status"];
const OPERATOR_CONTENT_KEYS = ["content", "remark", "message", "descr"];
const OPERATOR_ACTOR_KEYS = [
  "operName",
  "operator",
  "operUser",
  "userName",
  "user_name",
  "createBy",
  "create_by",
  "oper",
];

function pickRowText(row: Record<string, unknown>, keys: string[]): string | null {
  for (const key of keys) {
    const val = row[key];
    if (val !== null && val !== undefined && val !== "") {
      return displayValue(val);
    }
  }
  return null;
}

function formatOperatorRow(row: Record<string, unknown>): {
  time: string | null;
  title: string | null;
  content: string | null;
} {
  // 优先读 C1 脱敏字段 time / title / content
  const time = pickRowText(row, OPERATOR_TIME_KEYS);
  const title = pickRowText(row, OPERATOR_TITLE_KEYS);
  const content = pickRowText(row, OPERATOR_CONTENT_KEYS);
  if (time || title || content) {
    return { time, title, content };
  }
  // 回退展示非空值，避免向运营角色暴露英文字段名
  const fallbackValues = Object.values(row)
    .filter((val) => val !== null && val !== undefined && val !== "")
    .map(displayValue)
    .slice(0, 4);
  return {
    time: null,
    title: null,
    content: fallbackValues.length > 0 ? fallbackValues.join(" · ") : "已核查记录",
  };
}

function formatPrivilegedCompactRow(row: Record<string, unknown>): {
  time: string | null;
  actor: string | null;
  title: string | null;
  content: string | null;
} {
  return {
    time: pickRowText(row, OPERATOR_TIME_KEYS),
    actor: pickRowText(row, OPERATOR_ACTOR_KEYS),
    title: pickRowText(row, OPERATOR_TITLE_KEYS),
    content: pickRowText(row, OPERATOR_CONTENT_KEYS),
  };
}

const BUSINESS_ID_KEYS = [
  "id",
  "orderId",
  "orderNo",
  "order_no",
  "billNo",
  "trackingNo",
  "taskId",
];

function parseRowTimestamp(row: Record<string, unknown>): number | null {
  const raw = pickRowText(row, OPERATOR_TIME_KEYS);
  if (!raw) return null;
  const normalized = raw.includes("T") ? raw : raw.replace(" ", "T");
  const ts = Date.parse(normalized);
  return Number.isFinite(ts) ? ts : null;
}

/** 至少 2 条可解析时间时按时间戳升序稳定排序，否则保持原顺序 */
function sortRowsChronologically(
  rows: Record<string, unknown>[],
): Record<string, unknown>[] {
  const indexed = rows.map((row, index) => ({
    row,
    index,
    ts: parseRowTimestamp(row),
  }));
  const parsableCount = indexed.filter((item) => item.ts !== null).length;
  if (parsableCount < 2) return rows;
  return indexed
    .sort((a, b) => {
      if (a.ts !== null && b.ts !== null && a.ts !== b.ts) return a.ts - b.ts;
      if (a.ts !== null && b.ts === null) return -1;
      if (a.ts === null && b.ts !== null) return 1;
      return a.index - b.index;
    })
    .map((item) => item.row);
}

function pickBusinessIds(row: Record<string, unknown>): Array<{ key: string; value: string }> {
  const found: Array<{ key: string; value: string }> = [];
  for (const key of BUSINESS_ID_KEYS) {
    const val = row[key];
    if (val !== null && val !== undefined && val !== "") {
      found.push({ key, value: displayValue(val) });
    }
  }
  return found;
}

function OperatorLogTimeline({ records }: { records: DatasourceQueryRecord[] }) {
  const rows = sortRowsChronologically(records.flatMap((record) => record.rows));
  if (rows.length === 0) return null;
  return (
    <section>
      <h3 className="mb-2 px-2 font-medium">业务查证与操作日志</h3>
      <ol className="space-y-2 px-1">
        {rows.map((row, idx) => {
          const entry = formatOperatorRow(row);
          return (
            <li
              key={idx}
              className="relative rounded-[10px] border border-line bg-canvas px-3 py-2.5 pl-6"
            >
              <span
                aria-hidden
                className="absolute top-3.5 left-2.5 size-1.5 rounded-full bg-ink-2"
              />
              {entry.time ? (
                <p className="font-mono text-[11px] leading-4 text-faint">{entry.time}</p>
              ) : null}
              {entry.title ? (
                <p className="mt-0.5 text-xs font-medium leading-5 text-ink">{entry.title}</p>
              ) : null}
              {entry.content ? (
                <p className="mt-0.5 text-xs leading-5 break-words text-muted">{entry.content}</p>
              ) : null}
            </li>
          );
        })}
      </ol>
    </section>
  );
}

function SupportCheckPanel({ records }: { records: DatasourceQueryRecord[] }) {
  const rows = sortRowsChronologically(records.flatMap((record) => record.rows));
  if (rows.length === 0) return null;

  const latest = rows[rows.length - 1];
  const latestEntry = formatPrivilegedCompactRow(latest);
  const latestSummary = [latestEntry.time, latestEntry.title].filter(Boolean).join(" · ");

  return (
    <section>
      <h3 className="mb-2 px-2 font-medium">工单排查核验</h3>
      <div className="mx-1 mb-3 rounded-[10px] border border-line bg-canvas px-3 py-2.5">
        <p className="text-xs text-ink">共 {rows.length} 条流转记录</p>
        {latestSummary ? (
          <p className="mt-0.5 text-[11px] text-muted">最新：{latestSummary}</p>
        ) : null}
      </div>
      <ol className="space-y-2 px-1">
        {rows.map((row, idx) => {
          const entry = formatPrivilegedCompactRow(row);
          const meta = [entry.time, entry.actor].filter(Boolean).join(" · ");
          return (
            <li key={idx} className="rounded-[10px] border border-line bg-canvas px-3 py-2.5">
              {meta ? <p className="text-[11px] text-faint">{meta}</p> : null}
              {entry.title ? (
                <p className="mt-0.5 text-xs font-medium text-ink">{entry.title}</p>
              ) : null}
              {entry.content ? (
                <p className="mt-0.5 text-xs leading-5 break-words text-muted">{entry.content}</p>
              ) : null}
            </li>
          );
        })}
      </ol>
      <details className="mx-1 mt-3 rounded-[10px] border border-line bg-canvas px-3 py-2">
        <summary className="cursor-pointer text-[11px] text-muted select-none">转研发核查凭据</summary>
        <div className="mt-2 space-y-2 border-t border-line pt-2">
          {records.map((record, idx) => (
            <div key={idx} className="text-[11px] leading-5 text-muted">
              <p>
                数据来源：{record.datasource_name || "未命名数据源"} · 查询记录数{" "}
                {record.row_count}
              </p>
              <ul className="mt-1 space-y-1">
                {sortRowsChronologically(record.rows).map((row, rowIdx) => {
                  const ids = pickBusinessIds(row);
                  if (ids.length === 0) {
                    return (
                      <li key={rowIdx} className="text-faint">
                        记录 {rowIdx + 1}：无关联业务 ID
                      </li>
                    );
                  }
                  return (
                    <li key={rowIdx}>
                      记录 {rowIdx + 1}：
                      {ids.map((item) => `${item.key}=${item.value}`).join(" · ")}
                    </li>
                  );
                })}
              </ul>
            </div>
          ))}
        </div>
      </details>
    </section>
  );
}

function PrivilegedDatasourceList({ records }: { records: DatasourceQueryRecord[] }) {
  if (records.length === 0) return null;
  return (
    <section>
      <h3 className="mb-2 px-2 font-medium">数据源查证</h3>
      <div className="space-y-2 px-1">
        {records.map((record, idx) => {
          const cols = record.columns.length > 0 ? record.columns : Object.keys(record.rows[0] ?? {});
          const rowSummary =
            record.rows.length < record.row_count
              ? `前 ${record.rows.length} / ${record.row_count} 行`
              : `${record.row_count} 行`;
          const sortedRows = sortRowsChronologically(record.rows);
          return (
            <Collapsible.Root
              key={idx}
              defaultOpen={idx === records.length - 1}
              className="rounded-[10px] border border-line bg-canvas px-3"
            >
              <Collapsible.Trigger className="group flex w-full items-center gap-2 py-2.5 text-left">
                <ChevronDown className="size-3.5 shrink-0 text-muted transition-transform duration-150 group-not-data-panel-open:-rotate-90" />
                <span className="truncate text-xs font-medium text-ink">
                  {record.datasource_name || "未命名数据源"}
                </span>
                <Badge tone="neutral" className="ml-auto shrink-0 tabular-nums">
                  {rowSummary}
                </Badge>
              </Collapsible.Trigger>
              <Collapsible.Panel>
                <div className="divide-y divide-line border-t border-line py-1">
                  {sortedRows.map((row, rowIdx) => {
                    const compact = formatPrivilegedCompactRow(row);
                    const meta = [compact.time, compact.actor].filter(Boolean).join(" · ");
                    const hasSummary = Boolean(meta || compact.title || compact.content);
                    return (
                      <div key={rowIdx} className="py-2 first:pt-1.5 last:pb-1.5">
                        {hasSummary ? (
                          <>
                            {meta ? <p className="text-[11px] leading-4 text-faint">{meta}</p> : null}
                            {compact.title ? (
                              <p className="mt-0.5 text-xs font-medium leading-5 text-ink">
                                {compact.title}
                              </p>
                            ) : null}
                            {compact.content ? (
                              <p className="mt-0.5 text-xs leading-5 break-words text-muted">
                                {compact.content}
                              </p>
                            ) : null}
                          </>
                        ) : (
                          <p className="text-[12px] leading-5 text-muted">无摘要字段</p>
                        )}
                        <details className="mt-1.5">
                          <summary className="cursor-pointer text-[11px] text-muted select-none">
                            查看原始字段
                          </summary>
                          <dl className="mt-1.5 grid grid-cols-[minmax(88px,auto)_1fr] gap-x-2.5 gap-y-0.5 text-[11.5px] leading-5">
                            {cols.map((col) => {
                              const value = row[col];
                              if (value === null || value === undefined || value === "") return null;
                              return (
                                <div key={col} className="contents">
                                  <dt className="truncate font-mono text-faint" title={col}>
                                    {col}
                                  </dt>
                                  <dd className="break-all text-ink-2">{displayValue(value)}</dd>
                                </div>
                              );
                            })}
                          </dl>
                        </details>
                      </div>
                    );
                  })}
                </div>
              </Collapsible.Panel>
            </Collapsible.Root>
          );
        })}
      </div>
    </section>
  );
}

export function InspectorPanel({
  snapshot,
  focus,
}: {
  snapshot: OpsSnapshot;
  focus: { items: CitationItem[]; index: number } | null;
}) {
  const { user, workspaces, workspaceId } = useAuth();
  const { mode } = useDataMode();
  const focusToken = useMemo(
    () => (focus ? `${focus.index}:${focus.items.map((item) => `${item.index}:${item.chunk_id}`).join("|")}` : ""),
    [focus],
  );
  /** 引用集合指纹（不含 index），用于区分「同轮异步增补」与「新消息/新聚焦」 */
  const citationSetKey = useMemo(
    () =>
      focus && focus.items.length > 0
        ? focus.items.map((item) => `${item.index}:${item.chunk_id}`).join("|")
        : null,
    [focus],
  );
  const [panel, setPanel] = useState<{
    token: string | null;
    tab: string;
    picked: number | null;
    manualTab: string | null;
  }>({
    token: null,
    tab: "snapshot",
    picked: null,
    manualTab: null,
  });
  const [chunkState, setChunkState] = useState<ChunkState>({ status: "idle" });
  const itemRefs = useRef<Record<number, HTMLButtonElement | null>>({});
  const prevCitationSetKeyRef = useRef<string | null>(null);

  const items = focus?.items ?? [];
  const selectedIndex =
    panel.token === focusToken ? (panel.picked ?? focus?.index ?? null) : (focus?.index ?? null);
  const active = items.find((item) => item.index === selectedIndex) ?? items[0];

  useEffect(() => {
    if (selectedIndex == null) return;
    itemRefs.current[selectedIndex]?.scrollIntoView({ block: "nearest" });
  }, [selectedIndex]);

  // 切换到另一条新消息 / 新的非空引用聚焦时清除手动页签；同轮引用集合增补则保留
  useEffect(() => {
    const prev = prevCitationSetKeyRef.current;
    prevCitationSetKeyRef.current = citationSetKey;
    if (citationSetKey === null) return;
    if (prev !== null) {
      const prevParts = new Set(prev.split("|"));
      const nextParts = new Set(citationSetKey.split("|"));
      let grownOrSame = true;
      for (const part of prevParts) {
        if (!nextParts.has(part)) {
          grownOrSame = false;
          break;
        }
      }
      if (grownOrSame) return;
    }
    setPanel((current) =>
      current.manualTab !== null ? { ...current, manualTab: null, token: null } : current,
    );
  }, [citationSetKey]);

  useEffect(() => {
    if (!active || mode !== "real") return;
    const chunkId = active.chunk_id;
    const controller = new AbortController();
    let alive = true;
    queueMicrotask(() => {
      if (alive) setChunkState({ status: "loading", chunkId });
    });
    void fetchChunkDetail(chunkId, controller.signal)
      .then((detail) => {
        if (!alive || controller.signal.aborted) return;
        setChunkState({
          status: "ready",
          chunkId,
          detail,
          error: detail ? null : "网关未找到该切片原文。",
        });
      })
      .catch((error: unknown) => {
        if (!alive || controller.signal.aborted) return;
        setChunkState({
          status: "ready",
          chunkId,
          detail: null,
          error: error instanceof Error ? error.message : "原文拉取失败",
        });
      });
    return () => {
      alive = false;
      controller.abort();
    };
  }, [active, mode]);

  const chunkView =
    active && mode === "real" && chunkState.status !== "idle" && chunkState.chunkId === active.chunk_id
      ? chunkState
      : { status: "idle" as const };

  const datasourceQueries = snapshot.datasourceQueries ?? [];
  const hasDatasourceQueries = datasourceQueries.length > 0;
  const hasV1Data = Boolean(
    snapshot.order ||
      snapshot.billing ||
      snapshot.tracking ||
      snapshot.resync ||
      snapshot.inventory ||
      snapshot.tickets.length > 0,
  );
  const activeWorkspace = workspaces.find((w) => w.id === workspaceId) ?? null;
  const isRealSourceWorkspace = Boolean(
    mode === "real" &&
      activeWorkspace &&
      (activeWorkspace.has_real_sources ??
        (activeWorkspace.repo_count > 0 || activeWorkspace.datasource_count > 0)),
  );
  const showV1Sections = hasV1Data || (!hasDatasourceQueries && !isRealSourceWorkspace);
  const showRealEmptyHint = isRealSourceWorkspace && !hasDatasourceQueries && !hasV1Data;
  const role = user?.role ?? "operator";
  const hasCitations = items.length > 0;
  // 无规则引用时稳定停在「业务速览」，不因 focus 对象存在而回退到原文页
  const autoTab = hasCitations ? "citation" : "snapshot";
  const tab = panel.manualTab ?? (panel.token === focusToken ? panel.tab : autoTab);

  return (
    <TabGroup
      value={tab}
      onValueChange={(next) =>
        setPanel({ token: focusToken, tab: next, picked: selectedIndex, manualTab: next })
      }
      tabs={[
        { value: "citation", label: "原文引用" },
        { value: "snapshot", label: "业务速览" },
      ]}
    >
      <TabPanel value="citation">
        <ScrollArea className="h-full">
          <div className="px-2.5 pt-2.5 pb-8">
            {items.length === 0 ? (
              <p className="note px-2 text-[11.5px] text-faint">本次回答未引用规则文档</p>
            ) : (
              <>
                {items.map((item) => {
                  const hit = item.index === selectedIndex;
                  return (
                    <button
                      key={item.chunk_id}
                      type="button"
                      ref={(node) => {
                        itemRefs.current[item.index] = node;
                      }}
                      className={cn("src w-full text-left", hit && "hit")}
                      onClick={() =>
                        setPanel({
                          token: focusToken,
                          tab: "citation",
                          picked: item.index,
                          manualTab: panel.manualTab,
                        })
                      }
                    >
                      <b>
                        <span>{item.index}</span>
                        {item.doc_title}
                      </b>
                      {item.section ? (
                        <p className="mt-1 ml-[15px] text-[11.5px] text-faint">{item.section}</p>
                      ) : null}
                      <div className="mt-1 ml-[15px]">
                        <RuleContent
                          content={item.snippet}
                          highlight={hit ? item.highlight : undefined}
                          className="space-y-1.5 text-[12.5px] text-muted"
                        />
                      </div>
                    </button>
                  );
                })}
                {active ? (
                  <div className="mt-2 px-2">
                    <p className="text-[11.5px] text-faint">
                      {active.doc_title}
                      {active.section ? ` · ${active.section}` : ""}
                    </p>
                    {mode === "real" ? (
                      chunkView.status === "loading" ? (
                        <p className="mt-2 text-xs text-muted">正在拉取网关原文…</p>
                      ) : chunkView.status === "ready" && chunkView.error ? (
                        <p className="mt-2 text-xs text-over">{chunkView.error}</p>
                      ) : chunkView.status === "ready" && chunkView.detail ? (
                        <FullChunkView detail={chunkView.detail} />
                      ) : (
                        <p className="mt-2 text-[11.5px] text-faint">以上为摘要，完整原文待接入。</p>
                      )
                    ) : (
                      <p className="mt-2 text-[11.5px] text-faint">Mock 模式展示摘要；切到直连网关可拉取完整原文。</p>
                    )}
                  </div>
                ) : null}
              </>
            )}
          </div>
        </ScrollArea>
      </TabPanel>
      <TabPanel value="snapshot">
        <ScrollArea className="h-full">
          <div className="space-y-6 px-3 py-4 text-sm leading-6">
            {hasDatasourceQueries ? (
              role === "operator" ? (
                <OperatorLogTimeline records={datasourceQueries} />
              ) : role === "support" ? (
                <SupportCheckPanel records={datasourceQueries} />
              ) : (
                <PrivilegedDatasourceList records={datasourceQueries} />
              )
            ) : null}
            {showRealEmptyHint ? (
              <p className="px-2 text-xs text-muted">本轮对话未查询业务库表记录</p>
            ) : null}
            {showV1Sections ? (
              <>
                <section>
                  <h3 className="mb-2 px-2 font-medium">订单</h3>
                  {snapshot.order ? (
                    <>
                      {snapshot.orderMeta?.isArchived ? (
                        <p className="mb-2 rounded-md bg-surface px-2 py-1 text-xs leading-5 text-ink-2">
                          {snapshot.orderMeta.archiveNotice}
                        </p>
                      ) : null}
                      <FieldList data={snapshot.order} fields={ORDER_FIELDS} />
                    </>
                  ) : (
                    <p className="px-2 text-muted">还没有订单查询结果。</p>
                  )}
                </section>
                <section>
                  <h3 className="mb-2 px-2 font-medium">账单</h3>
                  {snapshot.billing ? (
                    <dl className="kv px-2">
                      <dt>应扣</dt>
                      <dd>{displayValue(snapshot.billing.total_expected_cny)} 元</dd>
                      <dt>实扣</dt>
                      <dd>{displayValue(snapshot.billing.total_charged_cny)} 元</dd>
                      <dt>净差额</dt>
                      <dd>{displayValue(snapshot.billing.net_diff_cny)} 元</dd>
                      <dt>建议</dt>
                      <dd>{displayValue(snapshot.billing.settlement_advice)}</dd>
                    </dl>
                  ) : (
                    <p className="px-2 text-muted">还没有账单核对结果。</p>
                  )}
                </section>
                <section>
                  <h3 className="mb-2 px-2 font-medium">物流</h3>
                  {snapshot.tracking ? (
                    <p className="px-2 text-xs leading-5 text-muted">{displayValue(snapshot.tracking.alert_summary)}</p>
                  ) : (
                    <p className="px-2 text-muted">还没有轨迹结果。</p>
                  )}
                  {snapshot.resync ? (
                    <p className="mt-2 px-2 text-xs leading-5">
                      补拉：{displayValue(snapshot.resync.message ?? snapshot.resync.error_code)}
                    </p>
                  ) : null}
                </section>
                <section>
                  <h3 className="mb-2 px-2 font-medium">库存快照</h3>
                  {snapshot.inventory ? (
                    <p className="px-2 text-xs leading-5 text-muted">
                      {displayValue(snapshot.inventory.diagnosis_summary)}
                    </p>
                  ) : (
                    <p className="px-2 text-muted">还没有库存诊断结果。</p>
                  )}
                </section>
                <section>
                  <h3 className="mb-2 px-2 font-medium">工单</h3>
                  {snapshot.tickets.length === 0 ? (
                    <p className="px-2 text-muted">当前没有关联工单。</p>
                  ) : (
                    <ul className="space-y-2 px-1">
                      {snapshot.tickets.map((ticket) => (
                        <li key={ticket.ticket_no} className="rounded-[10px] border border-line bg-canvas p-3">
                          <div className="flex flex-wrap items-center gap-1">
                            <span className="font-mono text-xs">{ticket.ticket_no}</span>
                            <Badge tone={ticket.status === "CLOSED" ? "neutral" : "ok"}>{ticket.status}</Badge>
                            <Badge>{TICKET_TYPE_LABEL[ticket.ticket_type]}</Badge>
                            {ticket.source === "mock" ? <Badge tone="warn">Mock</Badge> : null}
                          </div>
                          <p className="mt-1 text-xs text-muted">
                            {formatCny(ticket.amount_cny)} 元 · {ticket.order_no ?? ticket.tenant_code}
                          </p>
                          <p className="mt-1 text-xs leading-5">{ticket.reason}</p>
                        </li>
                      ))}
                    </ul>
                  )}
                  {snapshot.tickets.some((ticket) => ticket.source === "mock") ? (
                    <p className="mt-2 px-2 text-[11px] leading-5 text-faint">
                      带 Mock 标记的工单只存在于浏览器，尚未写入 PostgreSQL。
                    </p>
                  ) : null}
                </section>
              </>
            ) : null}
          </div>
        </ScrollArea>
      </TabPanel>
    </TabGroup>
  );
}
