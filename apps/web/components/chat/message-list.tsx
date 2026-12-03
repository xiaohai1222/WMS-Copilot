"use client";

import { ExecutionTimeline } from "@/components/chat/execution-timeline";
import { HitlApprovalCard } from "@/components/chat/hitl-approval-card";
import { MarkdownMessage } from "@/components/chat/markdown-message";
import { ToolCallCard } from "@/components/chat/tool-call-card";
import { Button } from "@/components/ui/button";
import { ScrollArea } from "@/components/ui/scroll-area";
import type { ApprovalDecision, ChatMessage, CitationItem, TicketPayload } from "@/lib/types";

export function MessageList({
  messages,
  onCite,
  onRetry,
  onApproval,
}: {
  messages: ChatMessage[];
  onCite: (items: CitationItem[], index: number) => void;
  onRetry: () => void;
  onApproval: (messageId: string, decision: ApprovalDecision, payload: TicketPayload) => void;
}) {
  return (
    <ScrollArea className="min-h-0 flex-1">
      <div className="mx-auto flex w-full max-w-3xl flex-col gap-4 px-4 py-4">
        {messages.length === 0 ? (
          <div className="rounded-xl border border-dashed border-border bg-card px-4 py-8 text-sm leading-6 text-muted-foreground">
            从左侧选择一个故障场景，或输入订单号。Mock 会按 SSE 协议依次推出节点、工具卡片、引用和审批暂停。
          </div>
        ) : null}
        {messages.map((message) => {
          if (message.role === "user") {
            return (
              <div key={message.id} className="flex justify-end">
                <div className="max-w-[85%] rounded-2xl bg-primary px-3 py-2 text-sm leading-6 text-primary-foreground">
                  {message.content}
                </div>
              </div>
            );
          }

          return (
            <article key={message.id} className="space-y-3">
              <ExecutionTimeline steps={message.timeline} />
              {message.tools.map((tool) => (
                <ToolCallCard key={tool.callId} tool={tool} />
              ))}
              {message.content ? (
                <div className="rounded-xl bg-card px-3 py-3">
                  <MarkdownMessage
                    content={message.content}
                    onCite={(index) => onCite(message.citations, index)}
                  />
                  {message.streaming ? (
                    <span className="mt-1 inline-block h-4 w-1.5 animate-pulse bg-primary" />
                  ) : null}
                </div>
              ) : message.streaming ? (
                <p className="text-sm text-muted-foreground">正在连接事件流…</p>
              ) : null}
              {message.approval ? (
                <HitlApprovalCard
                  approval={message.approval}
                  onSubmit={(decision, payload) => onApproval(message.id, decision, payload)}
                />
              ) : null}
              {message.error ? (
                <div className="rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-sm text-red-800">
                  <p>
                    {message.error.code}：{message.error.message}
                  </p>
                  <Button className="mt-2" size="sm" variant="outline" onClick={onRetry}>
                    重试
                  </Button>
                </div>
              ) : null}
              {message.done ? (
                <p className="text-[11px] text-muted-foreground">
                  Trace {message.done.trace_id} · 输入 {message.done.usage.prompt_tokens} / 输出{" "}
                  {message.done.usage.completion_tokens} tokens
                </p>
              ) : null}
            </article>
          );
        })}
      </div>
    </ScrollArea>
  );
}
