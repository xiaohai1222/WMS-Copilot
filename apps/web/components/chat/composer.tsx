"use client";

import { FormEvent, useEffect, useRef, useState } from "react";
import { ArrowUp } from "lucide-react";
import { CONTENT_MAX_WIDTH } from "@/lib/constants";

const FILLS = [
  ["订单", "排查订单 "],
  ["运单", "排查运单 "],
  ["SKU", "查询 SKU "],
] as const;

export function Composer({
  disabled,
  hint,
  onSend,
}: {
  disabled: boolean;
  hint?: string;
  onSend: (text: string) => void;
}) {
  const [text, setText] = useState("");
  const field = useRef<HTMLTextAreaElement>(null);

  useEffect(() => {
    const element = field.current;
    if (!element) return;
    element.style.height = "auto";
    element.style.height = `${Math.min(element.scrollHeight, 160)}px`;
  }, [text]);

  function submit(event?: FormEvent) {
    event?.preventDefault();
    const next = text.trim();
    if (!next || disabled) return;
    onSend(next);
    setText("");
  }

  return (
    <div className="shrink-0 bg-canvas px-6 pt-3 pb-[max(14px,env(safe-area-inset-bottom))]">
      <form
        onSubmit={submit}
        className="mx-auto w-full rounded-2xl border border-line-strong bg-canvas px-4 pt-3 pb-2 shadow-[var(--shadow-float)] transition-colors focus-within:border-accent"
        style={{ maxWidth: CONTENT_MAX_WIDTH }}
      >
        <textarea
          ref={field}
          value={text}
          rows={1}
          placeholder="输入订单号、运单号或 SKU"
          aria-label="输入排查内容"
          disabled={disabled}
          className="block max-h-40 min-h-[26px] w-full resize-none bg-transparent p-0 text-[14.5px] leading-[26px] text-ink outline-none placeholder:text-faint disabled:opacity-60"
          onChange={(event) => setText(event.target.value)}
          onKeyDown={(event) => {
            const native = event.nativeEvent;
            if (event.key === "Enter" && !event.shiftKey && !native.isComposing && native.keyCode !== 229) {
              event.preventDefault();
              submit();
            }
          }}
        />
        <div className="mt-2 -ml-1.5 flex items-center gap-0.5">
          {FILLS.map(([label, fill]) => (
            <button
              key={label}
              type="button"
              className="rounded-md px-2 py-0.5 text-xs whitespace-nowrap text-muted hover:bg-fill hover:text-ink disabled:opacity-40"
              disabled={disabled}
              onClick={() => {
                setText(fill);
                field.current?.focus();
              }}
            >
              {label}
            </button>
          ))}
          <span className="mr-2.5 ml-auto hidden text-[11px] whitespace-nowrap text-faint sm:inline">
            {hint ?? "写操作需审批 · Shift+Enter 换行"}
          </span>
          <button
            type="submit"
            aria-label="发送"
            disabled={disabled || text.trim().length === 0}
            className="ml-auto inline-flex size-[30px] items-center justify-center rounded-[9px] bg-accent text-white hover:bg-accent-hover disabled:bg-fill disabled:text-faint sm:ml-0"
          >
            <ArrowUp className="size-4" />
          </button>
        </div>
      </form>
    </div>
  );
}
