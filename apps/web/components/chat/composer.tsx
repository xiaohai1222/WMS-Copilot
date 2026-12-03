"use client";

import { FormEvent, useState } from "react";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/input";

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

  function submit(event?: FormEvent) {
    event?.preventDefault();
    const next = text.trim();
    if (!next || disabled) return;
    onSend(next);
    setText("");
  }

  return (
    <form onSubmit={submit} className="border-t border-border bg-card p-3">
      {hint ? <p className="mb-2 text-xs text-amber-800">{hint}</p> : null}
      <div className="flex items-end gap-2">
        <Textarea
          value={text}
          placeholder="输入订单号或直接点左侧故障场景"
          disabled={disabled}
          className="min-h-16"
          onChange={(event) => setText(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Enter" && !event.shiftKey) {
              event.preventDefault();
              submit();
            }
          }}
        />
        <Button type="submit" disabled={disabled || text.trim().length === 0}>
          发送
        </Button>
      </div>
    </form>
  );
}
