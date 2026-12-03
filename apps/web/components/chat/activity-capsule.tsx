"use client";

import { useState } from "react";
import { ChevronRight } from "lucide-react";
import { ExecutionTimeline } from "@/components/chat/execution-timeline";
import { ToolCallCard } from "@/components/chat/tool-call-card";
import { cn } from "@/lib/utils";
import type { AssistantMessage } from "@/lib/types";

export function ActivityCapsule({ message }: { message: AssistantMessage }) {
  const [open, setOpen] = useState(false);
  const toolCount = message.tools.length;
  const stepCount = message.timeline.length;
  if (toolCount === 0 && stepCount === 0) return null;

  const count = toolCount > 0 ? toolCount : stepCount;
  const running =
    message.streaming ||
    message.tools.some((tool) => tool.status === "running") ||
    message.timeline.some((step) => step.status === "running");
  const duration = message.tools.reduce((sum, tool) => sum + (tool.durationMs ?? 0), 0);
  const label = running
    ? `正在进行 ${count} 项系统排查`
    : `已完成 ${count} 项系统排查${duration > 0 ? ` · ${duration}ms` : ""}`;

  return (
    <div className="mb-3.5">
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setOpen((value) => !value)}
        className="think-summary"
      >
        {label}
        <ChevronRight className={cn("size-2.5 transition", open && "rotate-90")} />
      </button>
      {open ? (
        <div className="space-y-2">
          <ExecutionTimeline steps={message.timeline} bare />
          {message.tools.map((tool) => (
            <ToolCallCard key={tool.callId} tool={tool} />
          ))}
        </div>
      ) : null}
    </div>
  );
}
