"use client";

import { ActivityCapsule } from "@/components/chat/activity-capsule";
import { HitlApprovalCard } from "@/components/chat/hitl-approval-card";
import { MarkdownMessage } from "@/components/chat/markdown-message";
import { Button } from "@/components/ui/button";
import { CONTENT_MAX_WIDTH } from "@/lib/constants";
import type { ApprovalDecision, AssistantMessage, ChatMessage, CitationItem, TicketPayload } from "@/lib/types";

function runMeta(message: AssistantMessage): string {
  const duration = message.tools.reduce((sum, tool) => sum + (tool.durationMs ?? 0), 0);
  const parts = [
    duration > 0 ? `耗时 ${duration}ms` : null,
    message.done?.trace_id ? `Trace ${message.done.trace_id}` : null,
    message.done
      ? `Token ${message.done.usage.prompt_tokens} / ${message.done.usage.completion_tokens}`
      : null,
  ].filter(Boolean);
  return parts.join(" · ");
}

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
      <div
        className="mx-auto flex w-full flex-col gap-7 px-6 pt-6 pb-12"
        style={{ maxWidth: CONTENT_MAX_WIDTH }}
      >
        {messages.map((message) => {
          if (message.role === "user") {
            return (
              <div key={message.id} className="flex justify-end">
                <div className="max-w-[85%] rounded-2xl bg-fill px-[15px] py-[9px] text-[14.5px] leading-[1.65] whitespace-pre-wrap text-ink">
                  {message.content}
                </div>
              </div>
            );
          }

          return (
            <article key={message.id}>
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
                <span className="mt-2 inline-block h-4 w-1.5 animate-pulse bg-ink" />
              ) : null}
              {message.approval ? (
                <HitlApprovalCard
                  approval={message.approval}
                  onSubmit={(decision, payload) => onApproval(message.id, decision, payload)}
                />
              ) : null}
              {message.error ? (
                <div className="mt-4 rounded-xl border border-line bg-surface px-4 py-3 text-sm leading-6 text-ink-2">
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
                  <div>{runMeta(message)}</div>
                </details>
              ) : null}
            </article>
          );
        })}
      </div>
    </div>
  );
}
