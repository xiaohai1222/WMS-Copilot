"use client";

import { useCallback, useEffect, useMemo, useState, type FormEvent } from "react";
import { Dialog } from "@base-ui/react/dialog";
import { MessageSquarePlus, X } from "lucide-react";
import { createCaseNote, fetchCaseDetail } from "@/lib/api";
import { ROLE_LABEL } from "@/lib/auth";
import type { CaseNoteOut, CaseNoteType, CaseOut, UserRole } from "@/lib/types";
import { MarkdownMessage } from "@/components/chat/markdown-message";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/input";
import { cn } from "@/lib/utils";

const NOTE_TYPE_LABEL: Record<CaseNoteType, string> = {
  operator_tip: "客服提示",
  dev_fix: "研发备注",
  root_cause: "根因分析",
};

const CATEGORY_LABEL: Record<string, string> = {
  logistics: "物流",
  inventory: "库存",
  billing: "计费",
  order: "订单",
  general: "综合",
};

function formatDateTime(value: string): string {
  const ts = Date.parse(value);
  if (!Number.isFinite(ts)) return value;
  return new Intl.DateTimeFormat("zh-CN", {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  }).format(ts);
}

function allowedNoteTypes(role: UserRole | undefined): CaseNoteType[] {
  if (role === "developer" || role === "admin") {
    return ["operator_tip", "dev_fix", "root_cause"];
  }
  return ["operator_tip"];
}

export function CaseDetailDrawer({
  caseId,
  open,
  onOpenChange,
  onUpdated,
  userRole,
  userDisplayName,
}: {
  caseId: number | null;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** 批注提交成功后回调，便于父级刷新列表批注数 */
  onUpdated?: () => void;
  userRole?: UserRole | null;
  userDisplayName?: string | null;
}) {
  const [detail, setDetail] = useState<CaseOut | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [noteType, setNoteType] = useState<CaseNoteType>("operator_tip");
  const [noteContent, setNoteContent] = useState("");
  const [submitting, setSubmitting] = useState(false);

  const noteOptions = useMemo(() => allowedNoteTypes(userRole ?? undefined), [userRole]);
  const selectedNoteType = noteOptions.includes(noteType)
    ? noteType
    : (noteOptions[0] ?? "operator_tip");

  const reload = useCallback(async (id: number, signal?: AbortSignal) => {
    setLoading(true);
    setError(null);
    try {
      const next = await fetchCaseDetail(id, signal);
      setDetail(next);
    } catch (err) {
      if (signal?.aborted) return;
      setDetail(null);
      setError(err instanceof Error ? err.message : "案例详情加载失败");
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (!open || caseId == null) {
      let cancelled = false;
      queueMicrotask(() => {
        if (cancelled) return;
        setDetail(null);
        setError(null);
        setNoteContent("");
        setNoteType("operator_tip");
      });
      return () => {
        cancelled = true;
      };
    }
    let cancelled = false;
    const controller = new AbortController();
    queueMicrotask(() => {
      if (!cancelled) void reload(caseId, controller.signal);
    });
    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [open, caseId, reload]);

  async function onSubmitNote(event: FormEvent) {
    event.preventDefault();
    if (caseId == null || !noteContent.trim() || !userRole) return;
    setSubmitting(true);
    setError(null);
    try {
      await createCaseNote(caseId, {
        note_type: selectedNoteType,
        content: noteContent.trim(),
        author_role: userRole,
        author_name: userDisplayName ?? undefined,
      });
      setNoteContent("");
      await reload(caseId);
      onUpdated?.();
    } catch (err) {
      setError(err instanceof Error ? err.message : "批注提交失败");
    } finally {
      setSubmitting(false);
    }
  }

  const notes: CaseNoteOut[] = useMemo(() => {
    const list = detail?.notes ?? [];
    return [...list].sort(
      (a, b) => Date.parse(a.created_at) - Date.parse(b.created_at),
    );
  }, [detail?.notes]);

  return (
    <Dialog.Root open={open} onOpenChange={onOpenChange}>
      <Dialog.Portal>
        <Dialog.Backdrop className="fixed inset-0 z-40 bg-slate-950/30" />
        <Dialog.Popup className="fixed inset-y-0 right-0 z-50 flex h-full w-full max-w-xl flex-col border-l border-line bg-canvas outline-none">
          <Dialog.Title className="sr-only">案例详情</Dialog.Title>
          <Dialog.Description className="sr-only">案例现象、方案与双向批注</Dialog.Description>

          <header className="flex h-12 shrink-0 items-center justify-between border-b border-line px-4">
            <div className="min-w-0">
              <p className="truncate text-[13px] font-medium text-ink">
                {detail?.title ?? (loading ? "加载中…" : "案例详情")}
              </p>
              {detail ? (
                <p className="mt-0.5 truncate text-[11px] text-muted">
                  {CATEGORY_LABEL[detail.category] ?? detail.category}
                  {" · "}命中 {detail.hit_count}
                  {" · "}批注 {detail.notes_count ?? notes.length}
                </p>
              ) : null}
            </div>
            <button
              type="button"
              aria-label="关闭"
              className="inline-flex size-8 items-center justify-center rounded-md text-ink-2 hover:bg-fill"
              onClick={() => onOpenChange(false)}
            >
              <X className="size-4" />
            </button>
          </header>

          <div className="thin-scroll min-h-0 flex-1 overflow-y-auto px-4 py-4">
            {error ? <p className="mb-3 text-xs text-over">{error}</p> : null}
            {loading && !detail ? <p className="text-sm text-muted">加载案例…</p> : null}

            {detail ? (
              <div className="space-y-5">
                <section className="rounded-md border border-line px-3 py-3">
                  <h3 className="text-[11px] font-medium text-muted">现象</h3>
                  <div className="mt-1.5 overflow-x-auto text-[13px] leading-relaxed text-ink-2">
                    <MarkdownMessage content={detail.symptom} onCite={() => {}} />
                  </div>
                </section>
                <section className="rounded-md border border-line px-3 py-3">
                  <h3 className="text-[11px] font-medium text-muted">方案</h3>
                  <div className="mt-1.5 overflow-x-auto text-[13px] leading-relaxed text-ink-2">
                    <MarkdownMessage content={detail.resolution} onCite={() => {}} />
                  </div>
                </section>

                {detail.tags?.length ? (
                  <section>
                    <h3 className="text-[11px] font-medium text-muted">标签</h3>
                    <div className="mt-1.5 flex flex-wrap gap-1.5">
                      {detail.tags.map((tag) => (
                        <span
                          key={tag}
                          className="rounded border border-line px-1.5 py-0.5 text-[11px] text-muted"
                        >
                          {tag}
                        </span>
                      ))}
                    </div>
                  </section>
                ) : null}

                <p className="text-[11px] text-faint">
                  创建于 {formatDateTime(detail.created_at)}
                  {detail.updated_at && detail.updated_at !== detail.created_at
                    ? ` · 更新于 ${formatDateTime(detail.updated_at)}`
                    : ""}
                </p>

                <section>
                  <h3 className="mb-2 text-[11px] font-medium text-muted">双向批注时间线</h3>
                  {notes.length === 0 ? (
                    <p className="rounded-md border border-line bg-fill/40 px-3 py-3 text-xs text-muted">
                      暂无批注。客服可补充业务提示，研发可追加复盘与根因。
                    </p>
                  ) : (
                    <ol className="space-y-0 border-l border-line pl-3">
                      {notes.map((note) => {
                        const typeKey = note.note_type as CaseNoteType;
                        const typeLabel = NOTE_TYPE_LABEL[typeKey] ?? note.note_type;
                        const isDevSide = typeKey !== "operator_tip";
                        return (
                          <li key={note.id} className="relative pb-4 last:pb-0">
                            <span
                              className={cn(
                                "absolute -left-[3.5px] top-1.5 size-1.5 rounded-full",
                                isDevSide ? "bg-accent" : "bg-ink-2",
                              )}
                            />
                            <div className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
                              <span className="text-[12px] font-medium text-ink">{typeLabel}</span>
                              <span className="text-[11px] text-muted">
                                {note.author_name || "匿名"}
                                {note.author_role
                                  ? ` · ${ROLE_LABEL[note.author_role as UserRole] ?? note.author_role}`
                                  : ""}
                              </span>
                              <span className="text-[11px] text-faint">
                                {formatDateTime(note.created_at)}
                              </span>
                            </div>
                            <p className="mt-1 whitespace-pre-wrap text-[12px] leading-relaxed text-ink-2">
                              {note.content}
                            </p>
                          </li>
                        );
                      })}
                    </ol>
                  )}
                </section>
              </div>
            ) : null}
          </div>

          {userRole && caseId != null ? (
            <form onSubmit={onSubmitNote} className="shrink-0 border-t border-line px-4 py-3">
              <div className="mb-2 flex items-center gap-2 text-[12px] text-ink-2">
                <MessageSquarePlus className="size-3.5" />
                添加批注
              </div>
              <div className="mb-2 flex flex-wrap gap-1.5">
                {noteOptions.map((type) => (
                  <button
                    key={type}
                    type="button"
                    onClick={() => setNoteType(type)}
                    className={cn(
                      "rounded-md border px-2 py-1 text-[11px]",
                      selectedNoteType === type
                        ? "border-line-strong bg-fill text-ink"
                        : "border-line text-muted hover:bg-fill/60",
                    )}
                  >
                    {NOTE_TYPE_LABEL[type]}
                  </button>
                ))}
              </div>
              <Textarea
                value={noteContent}
                onChange={(e) => setNoteContent(e.target.value)}
                placeholder="补充可执行提示或根因说明"
                rows={3}
                required
              />
              <div className="mt-2 flex justify-end">
                <Button type="submit" size="sm" disabled={submitting || !noteContent.trim()}>
                  {submitting ? "提交中…" : "提交批注"}
                </Button>
              </div>
            </form>
          ) : null}
        </Dialog.Popup>
      </Dialog.Portal>
    </Dialog.Root>
  );
}

export { CATEGORY_LABEL, NOTE_TYPE_LABEL };
