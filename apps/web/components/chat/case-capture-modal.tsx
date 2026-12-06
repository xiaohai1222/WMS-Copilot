"use client";

import { Dialog } from "@base-ui/react/dialog";
import { X } from "lucide-react";
import { useEffect, useState } from "react";
import { useAuth } from "@/components/providers/auth-provider";
import { useDataMode } from "@/components/providers/data-mode";
import { Button } from "@/components/ui/button";
import { Input, Textarea } from "@/components/ui/input";
import { createCase, createCaseNote, draftCaseFromChat } from "@/lib/api";
import type { CaseOut, CaseSuggestionData } from "@/lib/types";

export interface CaseCaptureSource {
  userQuery: string;
  assistantAnswer: string;
  threadId?: string;
  workspaceId?: number;
  suggestion?: CaseSuggestionData;
}

export interface CaseCaptureModalProps {
  open: boolean;
  onClose?: () => void;
  workspaceId?: number;
  threadId?: string;
  userQuery?: string;
  assistantAnswer?: string;
  suggestion?: CaseSuggestionData;
  onCreated?: (c: CaseOut) => void;
  /** @deprecated 兼容旧调用方，优先使用扁平 props */
  onOpenChange?: (open: boolean) => void;
  /** @deprecated 兼容旧调用方，优先使用扁平 props */
  source?: CaseCaptureSource | null;
}

function resolveFields(props: CaseCaptureModalProps) {
  return {
    userQuery: props.userQuery ?? props.source?.userQuery ?? "",
    assistantAnswer: props.assistantAnswer ?? props.source?.assistantAnswer ?? "",
    threadId: props.threadId ?? props.source?.threadId,
    workspaceId: props.workspaceId ?? props.source?.workspaceId,
    suggestion: props.suggestion ?? props.source?.suggestion,
  };
}

function formKey(fields: ReturnType<typeof resolveFields>): string {
  return [
    fields.threadId ?? "",
    fields.suggestion?.pattern_key ?? "",
    fields.userQuery.slice(0, 64),
  ].join("::");
}

function CaseCaptureForm({
  userQuery,
  assistantAnswer,
  threadId,
  workspaceId,
  suggestion,
  onClose,
  onCreated,
}: {
  userQuery: string;
  assistantAnswer: string;
  threadId?: string;
  workspaceId?: number;
  suggestion?: CaseSuggestionData;
  onClose: () => void;
  onCreated?: (c: CaseOut) => void;
}) {
  const { mode } = useDataMode();
  const { user } = useAuth();
  const [title, setTitle] = useState(suggestion?.suggested_title ?? "");
  const [category, setCategory] = useState(suggestion?.category ?? "");
  const [symptom, setSymptom] = useState(suggestion?.suggested_symptom ?? userQuery);
  const [resolution, setResolution] = useState(
    suggestion?.suggested_resolution ?? assistantAnswer,
  );
  const [patternKey, setPatternKey] = useState<string | null>(suggestion?.pattern_key ?? null);
  const [tags, setTags] = useState<string[]>([]);
  const [note, setNote] = useState("");
  const [loading, setLoading] = useState(() => mode !== "mock");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (mode === "mock") return;

    let cancelled = false;
    void (async () => {
      try {
        const draft = await draftCaseFromChat({
          user_query: userQuery,
          assistant_answer: assistantAnswer,
          thread_id: threadId,
          title: suggestion?.suggested_title,
          category: suggestion?.category,
          workspace_id: workspaceId,
        });
        if (cancelled) return;
        setTitle(draft.title || suggestion?.suggested_title || "");
        setCategory(draft.category || suggestion?.category || "");
        setSymptom(draft.symptom || suggestion?.suggested_symptom || userQuery);
        setResolution(
          draft.resolution || suggestion?.suggested_resolution || assistantAnswer,
        );
        setPatternKey(draft.pattern_key || suggestion?.pattern_key || null);
        setTags(Array.isArray(draft.tags) ? draft.tags : []);
      } catch (err) {
        if (!cancelled) {
          setError(err instanceof Error ? err.message : "案例预填失败");
        }
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();

    return () => {
      cancelled = true;
    };
  }, [mode, userQuery, assistantAnswer, threadId, workspaceId, suggestion]);

  async function handleSubmit() {
    const nextTitle = title.trim();
    const nextSymptom = symptom.trim();
    const nextResolution = resolution.trim();
    if (!nextTitle || !nextSymptom || !nextResolution) {
      setError("标题、问题现象与处理方案不能为空");
      return;
    }

    setSubmitting(true);
    setError(null);
    try {
      let created: CaseOut;
      if (mode === "real") {
        created = await createCase({
          title: nextTitle,
          symptom: nextSymptom,
          resolution: nextResolution,
          category: category.trim() || "未分类",
          pattern_key: patternKey,
          tags,
          source_thread_id: threadId ?? null,
          workspace_id: workspaceId,
        });
        const noteText = note.trim();
        if (noteText) {
          await createCaseNote(created.id, {
            note_type: "operator_tip",
            content: noteText,
            author_role: user?.role ?? "operator",
            author_name: user?.display_name,
          });
        }
      } else {
        const now = new Date().toISOString();
        created = {
          id: Date.now(),
          workspace_id: workspaceId ?? 1,
          source_thread_id: threadId ?? null,
          title: nextTitle,
          category: category.trim() || "未分类",
          pattern_key: patternKey,
          symptom: nextSymptom,
          resolution: nextResolution,
          tags,
          status: "draft",
          hit_count: 0,
          confirmed_hit_count: 0,
          created_by: user?.id ?? null,
          reviewed_by: null,
          created_at: now,
          updated_at: now,
          notes_count: note.trim() ? 1 : 0,
        };
      }
      onCreated?.(created);
      onClose();
    } catch (err) {
      setError(err instanceof Error ? err.message : "创建案例失败");
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <>
      <div className="thin-scroll min-h-0 flex-1 overflow-y-auto px-4 py-3">
        <Dialog.Description className="mb-3 text-[12.5px] leading-5 text-muted">
          核对预填内容后提交；可补充一条初始注释供后续同事参考。
        </Dialog.Description>

        {loading ? (
          <p className="py-8 text-center text-sm text-muted">正在预填…</p>
        ) : (
          <div className="flex flex-col gap-3">
            <label className="flex flex-col gap-1.5">
              <span className="text-[12px] text-muted">标题</span>
              <Input value={title} onChange={(e) => setTitle(e.target.value)} />
            </label>
            <label className="flex flex-col gap-1.5">
              <span className="text-[12px] text-muted">分类</span>
              <Input value={category} onChange={(e) => setCategory(e.target.value)} />
            </label>
            <label className="flex flex-col gap-1.5">
              <span className="text-[12px] text-muted">问题现象</span>
              <Textarea
                className="min-h-24 bg-canvas"
                value={symptom}
                onChange={(e) => setSymptom(e.target.value)}
              />
            </label>
            <label className="flex flex-col gap-1.5">
              <span className="text-[12px] text-muted">处理方案</span>
              <Textarea
                className="min-h-28 bg-canvas"
                value={resolution}
                onChange={(e) => setResolution(e.target.value)}
              />
            </label>
            <label className="flex flex-col gap-1.5">
              <span className="text-[12px] text-muted">初始注释（可选）</span>
              <Textarea
                className="min-h-16 bg-canvas"
                value={note}
                placeholder="例如：核对运单状态后再按此方案执行"
                onChange={(e) => setNote(e.target.value)}
              />
            </label>
          </div>
        )}

        {error ? <p className="mt-3 text-[12.5px] text-over">{error}</p> : null}
      </div>

      <div className="flex shrink-0 justify-end gap-2 border-t border-line px-4 py-3">
        <Button
          variant="outline"
          size="sm"
          className="h-8 rounded-md px-3 text-[12.5px]"
          disabled={submitting}
          onClick={onClose}
        >
          取消
        </Button>
        <Button
          size="sm"
          className="h-8 rounded-md px-3 text-[12.5px]"
          disabled={loading || submitting}
          onClick={() => void handleSubmit()}
        >
          {submitting ? "提交中…" : "提交案例"}
        </Button>
      </div>
    </>
  );
}

export function CaseCaptureModal(props: CaseCaptureModalProps) {
  const { open, onClose, onOpenChange, onCreated } = props;
  const fields = resolveFields(props);

  function handleOpenChange(next: boolean) {
    if (!next) {
      onClose?.();
      onOpenChange?.(false);
      return;
    }
    onOpenChange?.(true);
  }

  function handleClose() {
    onClose?.();
    onOpenChange?.(false);
  }

  const ready = Boolean(fields.userQuery || fields.assistantAnswer || props.source);

  return (
    <Dialog.Root open={open} onOpenChange={handleOpenChange}>
      <Dialog.Portal>
        <Dialog.Backdrop className="fixed inset-0 z-40 bg-slate-950/35" />
        <Dialog.Popup className="fixed top-1/2 left-1/2 z-50 flex max-h-[min(88vh,720px)] w-[min(100%-1.5rem,560px)] -translate-x-1/2 -translate-y-1/2 flex-col overflow-hidden rounded-lg border border-line bg-surface outline-none">
          <div className="flex shrink-0 items-center justify-between border-b border-line px-4 py-3">
            <Dialog.Title className="text-[14.5px] font-semibold text-ink">
              沉淀为公共案例
            </Dialog.Title>
            <Dialog.Close
              className="inline-flex size-8 items-center justify-center rounded-md text-muted hover:bg-fill hover:text-ink"
              aria-label="关闭"
            >
              <X className="size-4" />
            </Dialog.Close>
          </div>

          {open && ready ? (
            <CaseCaptureForm
              key={formKey(fields)}
              userQuery={fields.userQuery}
              assistantAnswer={fields.assistantAnswer}
              threadId={fields.threadId}
              workspaceId={fields.workspaceId}
              suggestion={fields.suggestion}
              onClose={handleClose}
              onCreated={onCreated}
            />
          ) : null}
        </Dialog.Popup>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
