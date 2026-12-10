"use client";

import { ChevronRight } from "lucide-react";
import { ExecutionTimeline } from "@/components/chat/execution-timeline";
import { ToolCallCard } from "@/components/chat/tool-call-card";
import { resolveToolDisplayMeta } from "@/components/providers/workbench-state";
import type { AssistantMessage, UserRole } from "@/lib/types";

export function ActivityCapsule({
  message,
  userRole,
}: {
  message: AssistantMessage;
  userRole?: UserRole | null;
}) {
  const toolCount = message.tools.length;
  const stepCount = message.timeline.length;
  if (toolCount === 0 && stepCount === 0) return null;

  const count = toolCount > 0 ? toolCount : stepCount;
  const running =
    message.streaming ||
    message.tools.some((tool) => tool.status === "running") ||
    message.timeline.some((step) => step.status === "running");
  const duration = message.tools.reduce((sum, tool) => sum + (tool.durationMs ?? 0), 0);

  const operatorView = userRole === "operator";
  const allHidden =
    toolCount > 0 && message.tools.every((tool) => resolveToolDisplayMeta(tool).hiddenDetails);
  const compactOnly = operatorView || allHidden;

  const label = compactOnly
    ? running
      ? `正在进行 ${count} 项业务数据核查`
      : `已完成 ${count} 项业务数据核查`
    : running
      ? `正在进行 ${count} 项系统排查`
      : `已完成 ${count} 项系统排查${duration > 0 ? ` · ${duration}ms` : ""}`;

  if (compactOnly) {
    return (
      <div className="mb-3 text-[12.5px] leading-5 text-muted">
        {label}
        {!running && message.tools.some((tool) => resolveToolDisplayMeta(tool).displayLabel) ? (
          <ul className="mt-1.5 space-y-0.5 text-[12px] text-ink-2">
            {message.tools.map((tool) => {
              const { displayLabel } = resolveToolDisplayMeta(tool);
              if (!displayLabel) return null;
              return <li key={tool.callId}>{displayLabel}</li>;
            })}
          </ul>
        ) : null}
      </div>
    );
  }

  const visibleTools = message.tools.filter((tool) => !resolveToolDisplayMeta(tool).hiddenDetails);
  const hiddenTools = message.tools.filter((tool) => resolveToolDisplayMeta(tool).hiddenDetails);

  return (
    <details className="think">
      <summary>
        {label}
        <ChevronRight className="chev size-2.5" aria-hidden />
      </summary>
      <div className="space-y-2">
        <ExecutionTimeline steps={message.timeline} bare />
        {hiddenTools.map((tool) => {
          const { displayLabel } = resolveToolDisplayMeta(tool);
          return (
            <p key={tool.callId} className="text-[12.5px] leading-5 text-muted">
              {displayLabel || "已完成一项业务数据核查"}
            </p>
          );
        })}
        {visibleTools.map((tool) => (
          <ToolCallCard key={tool.callId} tool={tool} userRole={userRole} />
        ))}
      </div>
    </details>
  );
}
