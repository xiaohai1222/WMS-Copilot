"use client";

import { useState } from "react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input, Textarea } from "@/components/ui/input";
import { TICKET_TYPE_LABEL } from "@/lib/constants";
import { formatCny } from "@/lib/format";
import type { ApprovalDecision, ApprovalState, TicketPayload } from "@/lib/types";

export function HitlApprovalCard({
  approval,
  onSubmit,
}: {
  approval: ApprovalState;
  onSubmit: (decision: ApprovalDecision, payload: TicketPayload) => void;
}) {
  const [amount, setAmount] = useState(String(approval.payload.amount));
  const [reason, setReason] = useState(approval.payload.reason);
  const locked = Boolean(approval.decision) || approval.submitting;
  const parsedAmount = Number(amount);
  const amountValid = Number.isFinite(parsedAmount) && parsedAmount >= 0;
  const reasonValid = reason.trim().length >= 5;
  const changed =
    (amountValid && Math.abs(parsedAmount - approval.payload.amount) > 0.001) ||
    reason.trim() !== approval.payload.reason;

  return (
    <section className="rounded-lg border border-amber-200 bg-amber-50/70 p-3">
      <div className="mb-2 flex flex-wrap items-center gap-2">
        <Badge tone="warn">待人工审批</Badge>
        <span className="font-mono text-xs">{approval.actionType}</span>
        <Badge>{approval.payload.ticket_type}</Badge>
        <span className="text-xs text-muted-foreground">
          {TICKET_TYPE_LABEL[approval.payload.ticket_type]}
        </span>
      </div>
      <p className="mb-3 text-sm leading-6 text-foreground">{approval.ruleBasis}</p>
      <div className="grid gap-3 sm:grid-cols-2">
        <label className="text-xs text-muted-foreground">
          金额（CNY）
          <Input
            className="mt-1"
            inputMode="decimal"
            value={amount}
            disabled={locked}
            onChange={(event) => setAmount(event.target.value)}
          />
        </label>
        <div className="text-xs text-muted-foreground">
          <p>订单</p>
          <p className="mt-2 font-mono text-sm text-foreground">
            {approval.payload.order_no ?? "无单笔订单"}
          </p>
          <p className="mt-2">
            租户 <span className="font-mono text-foreground">{approval.payload.tenant_code}</span>
          </p>
        </div>
      </div>
      <label className="mt-3 block text-xs text-muted-foreground">
        备注
        <Textarea
          className="mt-1 bg-white"
          value={reason}
          disabled={locked}
          onChange={(event) => setReason(event.target.value)}
        />
      </label>
      {!reasonValid ? <p className="mt-1 text-xs text-red-700">备注至少 5 个字。</p> : null}
      {!amountValid ? <p className="mt-1 text-xs text-red-700">金额需要是大于等于 0 的数字。</p> : null}
      {approval.error ? <p className="mt-2 text-sm text-red-700">{approval.error}</p> : null}
      {approval.decision ? (
        <p className="mt-3 text-sm">
          {approval.decision === "reject"
            ? "已驳回，未执行写工具。"
            : `已确认${approval.decision === "edit" ? "并修改参数" : ""}，金额 ${formatCny(amountValid ? parsedAmount : approval.payload.amount)} 元。`}
        </p>
      ) : (
        <div className="mt-3 flex flex-wrap gap-2">
          <Button
            disabled={locked || !amountValid || !reasonValid}
            onClick={() =>
              onSubmit(changed ? "edit" : "approve", {
                ...approval.payload,
                amount: Number(parsedAmount.toFixed(2)),
                reason: reason.trim(),
              })
            }
          >
            {approval.submitting ? "提交中" : "批准执行"}
          </Button>
          <Button
            variant="outline"
            disabled={locked}
            onClick={() => onSubmit("reject", approval.payload)}
          >
            驳回
          </Button>
        </div>
      )}
    </section>
  );
}
