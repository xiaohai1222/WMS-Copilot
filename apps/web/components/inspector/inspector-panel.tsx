"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { Badge } from "@/components/ui/badge";
import { ScrollArea } from "@/components/ui/scroll-area";
import { TabGroup, TabPanel } from "@/components/ui/tabs";
import { useDataMode } from "@/components/providers/data-mode";
import { RuleContent, resolveRuleBody } from "@/components/inspector/rule-content";
import { fetchChunkDetail, type ChunkDetail } from "@/lib/api";
import { TICKET_TYPE_LABEL } from "@/lib/constants";
import { displayValue, formatCny } from "@/lib/format";
import { cn } from "@/lib/utils";
import type { CitationItem, OpsSnapshot } from "@/lib/types";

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

export function InspectorPanel({
  snapshot,
  focus,
}: {
  snapshot: OpsSnapshot;
  focus: { items: CitationItem[]; index: number } | null;
}) {
  const { mode } = useDataMode();
  const focusToken = useMemo(
    () => (focus ? `${focus.index}:${focus.items.map((item) => `${item.index}:${item.chunk_id}`).join("|")}` : ""),
    [focus],
  );
  const [panel, setPanel] = useState<{ token: string; tab: string; picked: number | null }>({
    token: "",
    tab: "citation",
    picked: null,
  });
  const [chunkState, setChunkState] = useState<ChunkState>({ status: "idle" });
  const itemRefs = useRef<Record<number, HTMLButtonElement | null>>({});

  const tab = panel.token === focusToken ? panel.tab : focus ? "citation" : panel.tab || "snapshot";
  const selectedIndex =
    panel.token === focusToken ? (panel.picked ?? focus?.index ?? null) : (focus?.index ?? null);
  const items = focus?.items ?? [];
  const active = items.find((item) => item.index === selectedIndex) ?? items[0];

  useEffect(() => {
    if (selectedIndex == null) return;
    itemRefs.current[selectedIndex]?.scrollIntoView({ block: "nearest" });
  }, [selectedIndex]);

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

  return (
    <TabGroup
      value={tab}
      onValueChange={(next) => setPanel({ token: focusToken, tab: next, picked: selectedIndex })}
      tabs={[
        { value: "citation", label: "原文引用" },
        { value: "snapshot", label: "业务速览" },
      ]}
    >
      <TabPanel value="citation">
        <ScrollArea className="h-full">
          <div className="px-2.5 pt-2.5 pb-8">
            {items.length === 0 ? (
              <p className="note px-2 text-[11.5px] text-faint">回答里的数字角标会打开对应条款，并高亮命中片段。</p>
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
                      onClick={() => setPanel({ token: focusToken, tab: "citation", picked: item.index })}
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
          </div>
        </ScrollArea>
      </TabPanel>
    </TabGroup>
  );
}
