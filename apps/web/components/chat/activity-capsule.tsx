"use client";

import { ChevronRight } from "lucide-react";
import { ExecutionTimeline } from "@/components/chat/execution-timeline";
import { ToolCallCard } from "@/components/chat/tool-call-card";
import { resolveToolDisplayMeta } from "@/components/providers/workbench-state";
import type { AssistantMessage, UserRole } from "@/lib/types";

function normalizeCompactLabel(displayLabel?: string): string {
  if (!displayLabel) return "";
  return displayLabel
    .trim()
    .replace(/^(?:正在|已)/, "")
    .replace(/[…]+$/, "")
    .trim();
}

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

  if (compactOnly) {
    const seen = new Set<string>();
    const compactActions: string[] = [];
    for (const tool of message.tools) {
      const action = normalizeCompactLabel(resolveToolDisplayMeta(tool).displayLabel);
      if (!action || seen.has(action)) continue;
      seen.add(action);
      compactActions.push(action);
      if (compactActions.length >= 3) break;
    }

    const runningAction = [...message.tools]
      .reverse()
      .map((tool) =>
        tool.status === "running"
          ? normalizeCompactLabel(resolveToolDisplayMeta(tool).displayLabel)
          : "",
      )
      .find(Boolean);
    const currentAction = runningAction || compactActions[0];

    const compactLabel = running
      ? currentAction
        ? `正在${currentAction}…`
        : "正在核查业务信息…"
      : compactActions.length > 0
        ? `已核对：${compactActions.join("、")}`
        : "已完成业务核查";

    return (
      <div className="mb-3 truncate text-[12.5px] leading-5 text-muted" title={compactLabel}>
        {compactLabel}
      </div>
    );
  }

  const label = running
    ? `正在进行 ${count} 项系统排查`
    : `已完成 ${count} 项系统排查${duration > 0 ? ` · ${duration}ms` : ""}`;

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
