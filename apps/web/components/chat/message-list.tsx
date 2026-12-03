"use client";

import { ActivityCapsule } from "@/components/chat/activity-capsule";
import { HitlApprovalCard } from "@/components/chat/hitl-approval-card";
import { MarkdownMessage } from "@/components/chat/markdown-message";
import { Button } from "@/components/ui/button";
import type { ApprovalDecision, ChatMessage, CitationItem, TicketPayload } from "@/lib/types";

export function MessageList({
  messages,
  activeCite,
  onCite,
  onCiteHover,
  onCiteLeave,
  onRetry,
  onApproval,
}: {
  messages: ChatMessage[];
  activeCite?: number | null;
  onCite: (items: CitationItem[], index: number) => void;
  onCiteHover?: (items: CitationItem[], index: number) => void;
  onCiteLeave?: (items: CitationItem[]) => void;
  onRetry: () => void;
  onApproval: (messageId: string, decision: ApprovalDecision, payload: TicketPayload) => void;
}) {
  return (
    <div className="thin-scroll min-h-0 flex-1 overflow-y-auto border-b border-line scroll-pb-4">
      <div className="mx-auto flex w-full max-w-[768px] flex-col gap-8 px-6 pt-6 pb-12">
        {messages.map((message) => {
          if (message.role === "user") {
            return (
              <div key={message.id} className="flex justify-end">
                <div className="max-w-[85%] rounded-2xl bg-fill px-4 py-2 text-[14.5px] leading-relaxed whitespace-pre-wrap text-ink">
                  {message.content}
                </div>
              </div>
            );
          }

          return (
            <article key={message.id} className="space-y-3">
              <ActivityCapsule message={message} />
              {message.content ? (
                <MarkdownMessage
                  content={message.content}
                  activeCite={activeCite}
                  onCite={(index) => onCite(message.citations, index)}
                  onCiteHover={(index) => onCiteHover?.(message.citations, index)}
                  onCiteLeave={() => onCiteLeave?.(message.citations)}
                />
              ) : message.streaming && message.timeline.length === 0 ? (
                <p className="text-[15px] leading-7 text-muted">正在连接事件流…</p>
              ) : null}
              {message.streaming && message.content ? (
                <span className="inline-block h-4 w-1.5 animate-pulse bg-ink" />
              ) : null}
              {message.approval ? (
                <HitlApprovalCard
                  approval={message.approval}
                  onSubmit={(decision, payload) => onApproval(message.id, decision, payload)}
                />
              ) : null}
              {message.error ? (
                <div className="rounded-2xl bg-red-50 px-4 py-3 text-sm leading-6 text-red-800">
                  <p>
                    {message.error.code}：{message.error.message}
                  </p>
                  <Button className="mt-2" size="sm" variant="outline" onClick={onRetry}>
                    重试
                  </Button>
                </div>
              ) : null}
              {message.done ? (
                <details className="meta">
                  <summary>运行信息</summary>
                  <div>
                    {message.done.trace_id} · {message.done.usage.prompt_tokens} / {message.done.usage.completion_tokens} tokens
                  </div>
                </details>
              ) : null}
            </article>
          );
        })}
      </div>
    </div>
  );
}
