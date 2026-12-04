"use client";

import { useState } from "react";
import { Button } from "@/components/ui/button";
import { Input, Textarea } from "@/components/ui/input";
import { TICKET_TYPE_LABEL } from "@/lib/constants";
import { formatCny } from "@/lib/format";
import type { ApprovalDecision, ApprovalState, TicketPayload } from "@/lib/types";

/** 写工具内部动作名 → 审批卡片友好中文；未映射则回退原文。 */
const ACTION_TYPE_LABEL: Record<string, string> = {
  create_compensation_ticket: "创建赔付/调账工单",
};

function actionTypeLabel(actionType: string): string {
  return ACTION_TYPE_LABEL[actionType] ?? actionType;
}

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
    <section className="hitl" aria-label="工单确认">
      <div className="hitl-head">
        <h3>{TICKET_TYPE_LABEL[approval.payload.ticket_type]}工单</h3>
        <span className="state" data-s={statusKind}>
          {status}
        </span>
      </div>
      <dl className="kv">
        <dt>订单号</dt>
        <dd className="font-mono text-[0.94em]">{approval.payload.order_no ?? "无单笔订单"}</dd>
        <dt>动作</dt>
        <dd>{actionTypeLabel(approval.actionType)}</dd>
        <dt>金额</dt>
        <dd>
          {frozen ? (
            <span className="num-i">¥{formatCny(amountValid ? parsedAmount : approval.payload.amount)}</span>
          ) : (
            <Input
              className="mt-0.5 max-w-[180px] bg-canvas"
              inputMode="decimal"
              value={amount}
              disabled={frozen}
              onChange={(event) => setAmount(event.target.value)}
            />
          )}
        </dd>
        <dt>规则依据</dt>
        <dd>{approval.ruleBasis}</dd>
        <dt>调账原因</dt>
        <dd>
          {frozen ? (
            reason
          ) : (
            <Textarea
              className="mt-0.5 bg-canvas"
              value={reason}
              disabled={frozen}
              onChange={(event) => setReason(event.target.value)}
            />
          )}
        </dd>
      </dl>
      {!reasonValid ? <p className="px-[18px] pb-2 text-xs text-over">备注至少 5 个字。</p> : null}
      {!amountValid ? <p className="px-[18px] pb-2 text-xs text-over">金额需要是大于等于 0 的数字。</p> : null}
      {approval.error ? <p className="px-[18px] pb-2 text-sm text-over">{approval.error}</p> : null}
      <div className="hitl-foot">
        {approval.decision ? (
          <p className="hint">
            {approval.decision === "reject"
              ? "已驳回，未执行写工具。"
              : `已确认${approval.decision === "edit" ? "并修改参数" : ""}，金额 ¥${formatCny(amountValid ? parsedAmount : approval.payload.amount)}。`}
          </p>
        ) : confirming ? (
          <>
            <span className="hint">确认提交：金额 ¥{formatCny(payload.amount)}？</span>
            <Button variant="outline" className="h-8 rounded-lg px-3.5 text-[13px]" disabled={locked} onClick={() => setConfirming(false)}>
              返回
            </Button>
            <Button
              className="h-8 rounded-lg px-3.5 text-[13px]"
              disabled={locked}
              onClick={() => onSubmit(changed ? "edit" : "approve", payload)}
            >
              {approval.submitting ? "提交中" : "确认提交"}
            </Button>
          </>
        ) : (
          <>
            <span className="hint">提交前不会写库</span>
            <Button
              variant="outline"
              className="h-8 rounded-lg px-3.5 text-[13px]"
              disabled={locked}
              onClick={() => onSubmit("reject", approval.payload)}
            >
              驳回
            </Button>
            <Button
              className="h-8 rounded-lg px-3.5 text-[13px]"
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
