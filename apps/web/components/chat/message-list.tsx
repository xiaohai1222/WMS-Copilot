"use client";

import { BookmarkPlus } from "lucide-react";
import { ActivityCapsule } from "@/components/chat/activity-capsule";
import { CaseHitBanner } from "@/components/chat/case-hit-banner";
import { HitlApprovalCard } from "@/components/chat/hitl-approval-card";
import { MarkdownMessage } from "@/components/chat/markdown-message";
import { Button } from "@/components/ui/button";
import { CONTENT_MAX_WIDTH } from "@/lib/constants";
import type {
  ApprovalDecision,
  AssistantMessage,
  CaseSuggestionData,
  ChatMessage,
  CitationItem,
  TicketPayload,
  UserRole,
} from "@/lib/types";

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

function precedingUserQuery(messages: ChatMessage[], index: number): string {
  for (let i = index - 1; i >= 0; i -= 1) {
    const item = messages[i];
    if (item?.role === "user") return item.content;
  }
  return "";
}

export function MessageList({
  messages,
  userRole,
  activeCite,
  caseActionBusy = false,
  onCite,
  onCiteHover,
  onCiteLeave,
  onRetry,
  onApproval,
  onConfirmCaseHit,
  onBypassCaseHit,
  onCaptureCase,
}: {
  messages: ChatMessage[];
  userRole?: UserRole | null;
  activeCite?: number | null;
  caseActionBusy?: boolean;
  onCite: (items: CitationItem[], index: number) => void;
  onCiteHover?: (items: CitationItem[], index: number) => void;
  onCiteLeave?: (items: CitationItem[]) => void;
  onRetry: () => void;
  onApproval: (messageId: string, decision: ApprovalDecision, payload: TicketPayload) => void;
  onConfirmCaseHit?: (messageId: string, caseId: number, queryLogId: number | null) => void;
  onBypassCaseHit?: (userQuery: string, caseId: number, queryLogId: number | null) => void;
  onCaptureCase?: (payload: {
    messageId: string;
    userQuery: string;
    assistantAnswer: string;
    suggestion: CaseSuggestionData;
  }) => void;
}) {
  return (
    <div className="thin-scroll min-h-0 flex-1 overflow-y-auto border-b border-line scroll-pb-4">
      <div
        className="mx-auto flex w-full flex-col gap-7 px-6 pt-6 pb-12"
        style={{ maxWidth: CONTENT_MAX_WIDTH }}
      >
        {messages.map((message, index) => {
          if (message.role === "user") {
            return (
              <div key={message.id} className="flex justify-end">
                <div className="max-w-[85%] rounded-2xl bg-fill px-[15px] py-[9px] text-[14.5px] leading-[1.65] whitespace-pre-wrap text-ink">
                  {message.content}
                </div>
              </div>
            );
          }

          const userQuery = precedingUserQuery(messages, index);

          return (
            <article key={message.id}>
              {message.caseHit ? (
                <CaseHitBanner
                  caseHit={message.caseHit}
                  confirmed={Boolean(message.caseConfirmed)}
                  busy={caseActionBusy}
                  onConfirm={() =>
                    onConfirmCaseHit?.(
                      message.id,
                      message.caseHit!.case_id,
                      message.caseHit!.query_log_id,
                    )
                  }
                  onBypass={() =>
                    onBypassCaseHit?.(
                      userQuery,
                      message.caseHit!.case_id,
                      message.caseHit!.query_log_id,
                    )
                  }
                />
              ) : null}
              <ActivityCapsule message={message} userRole={userRole} />
              {message.content ? (
                <MarkdownMessage
                  content={message.content}
                  activeCite={activeCite}
                  onCite={(citeIndex) => onCite(message.citations, citeIndex)}
                  onCiteHover={(citeIndex) => onCiteHover?.(message.citations, citeIndex)}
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
              {message.caseSuggestion && !message.streaming ? (
                <div className="mt-4 flex flex-wrap items-center gap-2 rounded-lg border border-line bg-fill/50 px-3.5 py-2.5">
                  <p className="min-w-0 flex-1 text-[12.5px] leading-5 text-ink-2">
                    同类问题近期已被咨询 {message.caseSuggestion.repeat_count} 次，建议沉淀为公共案例
                  </p>
                  <Button
                    size="sm"
                    variant="outline"
                    className="h-8 gap-1.5 rounded-md px-3 text-[12.5px]"
                    onClick={() =>
                      onCaptureCase?.({
                        messageId: message.id,
                        userQuery,
                        assistantAnswer: message.content,
                        suggestion: message.caseSuggestion!,
                      })
                    }
                  >
                    <BookmarkPlus className="size-3.5" aria-hidden />
                    沉淀为公共案例
                  </Button>
                </div>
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
