"use client";

import { useState } from "react";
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
  const [confirming, setConfirming] = useState(false);
  const locked = Boolean(approval.decision) || approval.submitting;
  const parsedAmount = Number(amount);
  const amountValid = Number.isFinite(parsedAmount) && parsedAmount >= 0;
  const reasonValid = reason.trim().length >= 5;
  const changed =
    (amountValid && Math.abs(parsedAmount - approval.payload.amount) > 0.001) ||
    reason.trim() !== approval.payload.reason;

  const frozen = locked || confirming;
  const status =
    approval.decision === "reject" ? "已驳回" : approval.decision ? "已确认" : confirming ? "待确认" : "待人工审批";
  const statusKind = approval.decision === "reject" ? "held" : approval.decision ? "sent" : "draft";
  const payload = {
    ...approval.payload,
    amount: Number((amountValid ? parsedAmount : approval.payload.amount).toFixed(2)),
    reason: reason.trim(),
  };

  return (
    <section className="mt-9 overflow-hidden rounded-xl border border-line bg-canvas shadow-[var(--shadow-card)]">
      <div className="flex flex-wrap items-center justify-between gap-1.5 border-b border-line px-[18px] py-3.5">
        <h3 className="text-sm font-semibold text-ink">{TICKET_TYPE_LABEL[approval.payload.ticket_type]}</h3>
        <span className="state" data-s={statusKind}>
          {status}
        </span>
      </div>
      <div className="space-y-3 px-[18px] py-3.5 text-[13.5px]">
        <p className="text-xs text-muted">
          <span className="font-mono">{approval.actionType}</span>
          <span className="mx-1.5">·</span>
          {approval.payload.ticket_type}
        </p>
        <p className="leading-6 text-ink-2">{approval.ruleBasis}</p>
        <div className="grid gap-3 sm:grid-cols-2">
          <label className="text-xs text-muted">
            金额（CNY）
            <Input
              className="mt-1 bg-canvas"
              inputMode="decimal"
              value={amount}
              disabled={frozen}
              onChange={(event) => setAmount(event.target.value)}
            />
          </label>
          <div className="text-xs text-muted">
            <p>订单</p>
            <p className="mt-2 font-mono text-sm text-ink">{approval.payload.order_no ?? "无单笔订单"}</p>
            <p className="mt-2">
              租户 <span className="font-mono text-ink">{approval.payload.tenant_code}</span>
            </p>
          </div>
        </div>
        <label className="block text-xs text-muted">
          备注
          <Textarea
            className="mt-1 bg-canvas"
            value={reason}
            disabled={frozen}
            onChange={(event) => setReason(event.target.value)}
          />
        </label>
        {!reasonValid ? <p className="text-xs text-over">备注至少 5 个字。</p> : null}
        {!amountValid ? <p className="text-xs text-over">金额需要是大于等于 0 的数字。</p> : null}
        {approval.error ? <p className="text-sm text-over">{approval.error}</p> : null}
      </div>
      <div className="flex flex-wrap items-center gap-2 border-t border-line px-[18px] py-3">
        {approval.decision ? (
          <p className="text-sm text-ink-2">
            {approval.decision === "reject"
              ? "已驳回，未执行写工具。"
              : `已确认${approval.decision === "edit" ? "并修改参数" : ""}，金额 ${formatCny(amountValid ? parsedAmount : approval.payload.amount)} 元。`}
          </p>
        ) : confirming ? (
          <>
            <span className="hint mr-auto text-xs text-muted">确认提交：金额 ¥{formatCny(payload.amount)}？</span>
            <Button variant="outline" disabled={locked} onClick={() => setConfirming(false)}>
              返回
            </Button>
            <Button
              disabled={locked}
              onClick={() => onSubmit(changed ? "edit" : "approve", payload)}
            >
              {approval.submitting ? "提交中" : "确认提交"}
            </Button>
          </>
        ) : (
          <>
            <span className="hint mr-auto text-xs text-muted">提交前不会写库</span>
            <Button variant="outline" disabled={locked} onClick={() => onSubmit("reject", approval.payload)}>
              驳回
            </Button>
            <Button
              disabled={locked || !amountValid || !reasonValid}
              onClick={() => setConfirming(true)}
            >
              批准执行
            </Button>
          </>
        )}
      </div>
    </section>
  );
}
