"use client";

import { useEffect, useRef, useState } from "react";
import { ArrowDown, BookmarkPlus } from "lucide-react";
import { ActivityCapsule } from "@/components/chat/activity-capsule";
import { CaseHitBanner } from "@/components/chat/case-hit-banner";
import { DevHandoffCard } from "@/components/chat/dev-handoff-card";
import { HitlApprovalCard } from "@/components/chat/hitl-approval-card";
import { MarkdownMessage } from "@/components/chat/markdown-message";
import { Button } from "@/components/ui/button";
import { CONTENT_MAX_WIDTH } from "@/lib/constants";
import { cn } from "@/lib/utils";
import type {
  ApprovalDecision,
  AssistantMessage,
  CaseSuggestionData,
  ChatMessage,
  CitationItem,
  OpsSnapshot,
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

/** 兼容并发任务尚未合入 types 时的 per-message snapshot */
function messageSnapshot(message: AssistantMessage): OpsSnapshot | null | undefined {
  return (message as AssistantMessage & { snapshot?: OpsSnapshot | null }).snapshot;
}

function hasTurnEvidence(message: AssistantMessage): boolean {
  if (message.citations.length > 0) return true;
  const snapshot = messageSnapshot(message);
  if (!snapshot) return false;
  return (
    (snapshot.datasourceQueries?.length ?? 0) > 0 ||
    Boolean(snapshot.order) ||
    Boolean(snapshot.billing) ||
    Boolean(snapshot.tracking) ||
    Boolean(snapshot.resync) ||
    Boolean(snapshot.inventory) ||
    snapshot.tickets.length > 0
  );
}

export function MessageList({
  sessionId,
  historyLoaded = true,
  messages,
  userRole,
  activeCite,
  activeTurnId,
  caseActionBusy = false,
  onCite,
  onCiteHover,
  onCiteLeave,
  onSelectTurn,
  onRetry,
  onApproval,
  onConfirmCaseHit,
  onBypassCaseHit,
  onCaptureCase,
}: {
  sessionId?: string | null;
  historyLoaded?: boolean;
  messages: ChatMessage[];
  userRole?: UserRole | null;
  activeCite?: number | null;
  activeTurnId?: string | null;
  caseActionBusy?: boolean;
  onCite: (items: CitationItem[], index: number, messageId: string) => void;
  onCiteHover?: (items: CitationItem[], index: number, messageId: string) => void;
  onCiteLeave?: (items: CitationItem[], messageId: string) => void;
  onSelectTurn?: (messageId: string) => void;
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
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const isNearBottomRef = useRef(true);
  const [showScrollBottom, setShowScrollBottom] = useState(false);

  const lastMessage = messages[messages.length - 1];
  const lastContentLen = lastMessage?.content.length ?? 0;

  // 切换会话或历史记录加载完成时，立即滚动到底部
  useEffect(() => {
    const el = scrollRef.current;
    if (!el || !historyLoaded || messages.length === 0) return;
    el.scrollTop = el.scrollHeight;
    isNearBottomRef.current = true;
    setShowScrollBottom(false);
  }, [sessionId, historyLoaded, messages.length]);

  // 流式输出或新增消息时，仅当用户停在底部附近才自动跟随
  useEffect(() => {
    const el = scrollRef.current;
    if (!el || !isNearBottomRef.current) return;
    el.scrollTop = el.scrollHeight;
  }, [messages.length, lastContentLen]);

  function handleScroll() {
    const el = scrollRef.current;
    if (!el) return;
    const distanceFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
    isNearBottomRef.current = distanceFromBottom < 80;
    setShowScrollBottom(distanceFromBottom > 160);
  }

  function scrollToBottom() {
    const el = scrollRef.current;
    if (!el) return;
    isNearBottomRef.current = true;
    setShowScrollBottom(false);
    el.scrollTo({ top: el.scrollHeight, behavior: "smooth" });
  }

  return (
    <div className="relative flex min-h-0 flex-1 flex-col">
      <div
        ref={scrollRef}
        onScroll={handleScroll}
        className="thin-scroll min-h-0 flex-1 overflow-y-auto border-b border-line scroll-pb-4"
      >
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
          const turnActive = !activeTurnId || activeTurnId === message.id;
          const viewingThisTurn = activeTurnId === message.id;
          const showEvidenceEntry = !message.streaming && hasTurnEvidence(message);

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
                  activeCite={turnActive ? activeCite : null}
                  onCite={(citeIndex) => onCite(message.citations, citeIndex, message.id)}
                  onCiteHover={(citeIndex) => onCiteHover?.(message.citations, citeIndex, message.id)}
                  onCiteLeave={() => onCiteLeave?.(message.citations, message.id)}
                />
              ) : message.streaming && message.timeline.length === 0 ? (
                <p className="text-[15px] leading-7 text-muted">正在连接事件流…</p>
              ) : null}
              {message.streaming && message.content ? (
                <span className="mt-2 inline-block h-4 w-1.5 animate-pulse bg-ink" />
              ) : null}
              {message.devHandoff ? (
                <DevHandoffCard handoff={message.devHandoff} userRole={userRole} />
              ) : null}
              {message.approval ? (
                <HitlApprovalCard
                  approval={message.approval}
                  onSubmit={(decision, payload) => onApproval(message.id, decision, payload)}
                />
              ) : null}
              {message.caseSuggestion && !message.streaming && userRole !== "operator" ? (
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
                    {userRole !== "developer" && userRole !== "admin"
                      ? message.error.message
                      : `${message.error.code}：${message.error.message}`}
                  </p>
                  <Button className="mt-2" size="sm" variant="outline" onClick={onRetry}>
                    重试
                  </Button>
                </div>
              ) : null}
              {showEvidenceEntry ? (
                <div className="mt-3">
                  <button
                    type="button"
                    onClick={() => onSelectTurn?.(message.id)}
                    className={cn(
                      "inline-flex h-7 items-center rounded-md border px-2.5 text-[12px] transition-colors",
                      viewingThisTurn
                        ? "border-ink/25 bg-fill text-ink"
                        : "border-line bg-surface text-ink-2 hover:border-line-strong hover:text-ink",
                    )}
                  >
                    {viewingThisTurn ? "正在查看本轮" : "查看本轮查证"}
                  </button>
                </div>
              ) : null}
              {message.done && (userRole === "developer" || userRole === "admin") ? (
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
    {showScrollBottom ? (
      <button
        type="button"
        onClick={scrollToBottom}
        aria-label="直达底部"
        title="直达底部"
        className="absolute bottom-4 left-1/2 z-10 flex size-8 -translate-x-1/2 items-center justify-center rounded-full border border-line bg-canvas text-muted shadow-sm transition-colors hover:border-line-strong hover:text-ink"
      >
        <ArrowDown className="size-4" />
      </button>
    ) : null}
  </div>
  );
}
