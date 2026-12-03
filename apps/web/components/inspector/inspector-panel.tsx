"use client";

import { useEffect, useState } from "react";
import { Badge } from "@/components/ui/badge";
import { ScrollArea } from "@/components/ui/scroll-area";
import { TabGroup, TabPanel } from "@/components/ui/tabs";
import { TICKET_TYPE_LABEL } from "@/lib/constants";
import { displayValue, formatCny } from "@/lib/format";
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
    <dl className="grid grid-cols-[88px_minmax(0,1fr)] gap-x-3 gap-y-2 text-sm">
      {fields.map(([key, label]) => (
        <div key={key} className="contents">
          <dt className="text-muted">{label}</dt>
          <dd className="m-0 break-all text-ink">{displayValue(data[key])}</dd>
        </div>
      ))}
    </dl>
  );
}

function HighlightedSnippet({ text, highlight }: { text: string; highlight?: string }) {
  if (!highlight) return <>{text}</>;
  const index = text.indexOf(highlight);
  if (index < 0) return <>{text}</>;
  return (
    <>
      {text.slice(0, index)}
      <mark className="rounded bg-fill px-0.5 text-ink">{highlight}</mark>
      {text.slice(index + highlight.length)}
    </>
  );
}

export function InspectorPanel({
  snapshot,
  focus,
}: {
  snapshot: OpsSnapshot;
  focus: { items: CitationItem[]; index: number } | null;
}) {
  const [tab, setTab] = useState("snapshot");
  const [selectedIndex, setSelectedIndex] = useState<number | null>(null);
  const items = focus?.items ?? [];
  const active =
    items.find((item) => item.index === (selectedIndex ?? focus?.index)) ?? items[0];

  useEffect(() => {
    if (!focus) return;
    setSelectedIndex(focus.index);
    setTab("citation");
  }, [focus]);

  return (
    <TabGroup
      value={tab}
      onValueChange={setTab}
      tabs={[
        { value: "citation", label: "原文引用" },
        { value: "snapshot", label: "业务速览" },
      ]}
    >
      <TabPanel value="citation">
        <ScrollArea className="h-full">
          <div className="space-y-4 px-5 py-4">
            {!active ? (
              <p className="text-sm leading-6 text-muted-foreground">
                回答里的数字角标会打开对应条款，并高亮命中片段。
              </p>
            ) : (
              <>
                <div>
                  <Badge tone="info">[{active.index}]</Badge>
                  <h2 className="mt-2 text-sm font-semibold">{active.doc_title}</h2>
                  <p className="text-xs text-muted-foreground">{active.section}</p>
                  <p className="mt-1 font-mono text-[11px] text-muted-foreground">{active.chunk_id}</p>
                </div>
                <p className="rounded-lg bg-fill p-3 text-sm leading-relaxed">
                  <HighlightedSnippet text={active.snippet} highlight={active.highlight} />
                </p>
                {items.length > 1 ? (
                  <ul className="space-y-1">
                    {items.map((item) => (
                      <li key={item.chunk_id}>
                        <button
                          type="button"
                          className="text-left text-xs text-muted-foreground hover:text-foreground"
                          onClick={() => setSelectedIndex(item.index)}
                        >
                          [{item.index}] {item.section}
                        </button>
                      </li>
                    ))}
                  </ul>
                ) : null}
              </>
            )}
          </div>
        </ScrollArea>
      </TabPanel>
      <TabPanel value="snapshot">
        <ScrollArea className="h-full">
          <div className="space-y-6 px-5 py-4 text-sm leading-6">
            <section>
              <h3 className="mb-2 font-medium">订单</h3>
              {snapshot.order ? (
                <>
                  {snapshot.orderMeta?.isArchived ? (
                    <p className="mb-2 rounded-md bg-amber-50 px-2 py-1 text-xs leading-5 text-amber-900">
                      {snapshot.orderMeta.archiveNotice}
                    </p>
                  ) : null}
                  <FieldList data={snapshot.order} fields={ORDER_FIELDS} />
                </>
              ) : (
                <p className="text-muted-foreground">还没有订单查询结果。</p>
              )}
            </section>
            <section>
              <h3 className="mb-2 font-medium">账单</h3>
              {snapshot.billing ? (
                <div className="space-y-1">
                  <p>预期 {displayValue(snapshot.billing.total_expected_cny)} 元</p>
                  <p>实扣 {displayValue(snapshot.billing.total_charged_cny)} 元</p>
                  <p>净差额 {displayValue(snapshot.billing.net_diff_cny)} 元</p>
                  <p className="text-xs leading-5 text-muted-foreground">
                    {displayValue(snapshot.billing.settlement_advice)}
                  </p>
                </div>
              ) : (
                <p className="text-muted-foreground">还没有账单核对结果。</p>
              )}
            </section>
            <section>
              <h3 className="mb-2 font-medium">物流</h3>
              {snapshot.tracking ? (
                <p className="text-xs leading-5 text-muted-foreground">
                  {displayValue(snapshot.tracking.alert_summary)}
                </p>
              ) : (
                <p className="text-muted-foreground">还没有轨迹结果。</p>
              )}
              {snapshot.resync ? (
                <p className="mt-2 text-xs leading-5">
                  补拉：{displayValue(snapshot.resync.message ?? snapshot.resync.error_code)}
                </p>
              ) : null}
            </section>
            <section>
              <h3 className="mb-2 font-medium">库存快照</h3>
              {snapshot.inventory ? (
                <p className="text-xs leading-5 text-muted-foreground">
                  {displayValue(snapshot.inventory.diagnosis_summary)}
                </p>
              ) : (
                <p className="text-muted-foreground">还没有库存诊断结果。</p>
              )}
            </section>
            <section>
              <h3 className="mb-2 font-medium">工单</h3>
              {snapshot.tickets.length === 0 ? (
                <p className="text-muted-foreground">当前没有关联工单。</p>
              ) : (
                <ul className="space-y-2">
                  {snapshot.tickets.map((ticket) => (
                    <li key={ticket.ticket_no} className="rounded-[10px] border border-line bg-canvas p-3">
                      <div className="flex flex-wrap items-center gap-1">
                        <span className="font-mono text-xs">{ticket.ticket_no}</span>
                        <Badge tone={ticket.status === "CLOSED" ? "neutral" : "ok"}>
                          {ticket.status}
                        </Badge>
                        <Badge>{TICKET_TYPE_LABEL[ticket.ticket_type]}</Badge>
                        {ticket.source === "mock" ? <Badge tone="warn">Mock</Badge> : null}
                      </div>
                      <p className="mt-1 text-xs text-muted-foreground">
                        {formatCny(ticket.amount_cny)} 元 · {ticket.order_no ?? ticket.tenant_code}
                      </p>
                      <p className="mt-1 text-xs leading-5">{ticket.reason}</p>
                    </li>
                  ))}
                </ul>
              )}
              {snapshot.tickets.some((ticket) => ticket.source === "mock") ? (
                <p className="mt-2 text-[11px] leading-5 text-muted-foreground">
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
