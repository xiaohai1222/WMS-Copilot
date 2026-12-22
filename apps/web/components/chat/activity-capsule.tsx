"use client";

import { ChevronRight } from "lucide-react";
import { ExecutionTimeline } from "@/components/chat/execution-timeline";
import {
  FALLBACK_TOOL_LABELS,
  groupConsecutiveTools,
  resolveToolOutcome,
  ToolCallCard,
  ToolCallGroupCard,
} from "@/components/chat/tool-call-card";
import { resolveToolDisplayMeta } from "@/components/providers/workbench-state";
import type { AssistantMessage, UserRole } from "@/lib/types";

function normalizeCompactLabel(displayLabel?: string, toolName?: string): string {
  const raw = displayLabel || (toolName ? FALLBACK_TOOL_LABELS[toolName] : undefined);
  if (!raw) return "核查业务信息";
  return raw
    .trim()
    .replace(/^(?:正在|已)/, "")
    .replace(/（无匹配记录）$/, "")
    .replace(/失败$/, "")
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
  // 已收到 done 且流已结束即为终态，残留的 running 子状态不再拉回运行态
  const settled = !message.streaming && message.done !== undefined;
  const running =
    !settled &&
    (message.streaming ||
      message.tools.some((tool) => tool.status === "running") ||
      message.timeline.some((step) => step.status === "running"));
  const duration = message.tools.reduce((sum, tool) => sum + (tool.durationMs ?? 0), 0);
  const outcomes = message.tools.map((tool) => resolveToolOutcome(tool));
  const failedCount = outcomes.filter((outcome) => outcome.kind === "failed").length;
  const emptyCount = outcomes.filter((outcome) => outcome.kind === "empty").length;

  const compactRoleView = userRole === "operator" || userRole === "support";
  const allHidden =
    toolCount > 0 && message.tools.every((tool) => resolveToolDisplayMeta(tool).hiddenDetails);
  const compactOnly = compactRoleView || allHidden;

  if (compactOnly) {
    const seen = new Set<string>();
    const compactActions: string[] = [];
    for (const tool of message.tools) {
      const action = normalizeCompactLabel(resolveToolDisplayMeta(tool).displayLabel, tool.tool);
      if (!action || seen.has(action)) continue;
      seen.add(action);
      compactActions.push(action);
      if (compactActions.length >= 3) break;
    }

    const runningAction = [...message.tools]
      .reverse()
      .map((tool) =>
        tool.status === "running"
          ? normalizeCompactLabel(resolveToolDisplayMeta(tool).displayLabel, tool.tool)
          : "",
      )
      .find(Boolean);
    const currentAction = runningAction || compactActions[0];
    const actionsText = compactActions.join("、");

    let compactLabel: string;
    if (running) {
      compactLabel = currentAction ? `正在${currentAction}…` : "正在核查业务信息…";
    } else if (toolCount > 0 && failedCount === toolCount) {
      compactLabel = actionsText ? `核查未成功：${actionsText}` : "业务核查未成功";
    } else if (failedCount > 0) {
      compactLabel = actionsText
        ? `已核对：${actionsText}（部分查询未完成）`
        : "已完成业务核查（部分查询未完成）";
    } else if (emptyCount > 0) {
      compactLabel = actionsText
        ? `已核对：${actionsText}（含未命中记录）`
        : "已完成业务核查（含未命中记录）";
    } else {
      compactLabel = actionsText ? `已核对：${actionsText}` : "已完成业务核查";
    }

    return (
      <div className="mb-3 truncate text-[12.5px] leading-5 text-muted" title={compactLabel}>
        {compactLabel}
      </div>
    );
  }

  const durationSuffix = duration > 0 ? ` · ${duration}ms` : "";
  let label: string;
  if (running) {
    label = `正在进行 ${count} 项系统排查`;
  } else if (toolCount > 0 && failedCount === toolCount) {
    label = `排查失败（${toolCount} 项均未成功）${durationSuffix}`;
  } else if (failedCount > 0) {
    label = `部分完成（${count} 项排查，含 ${failedCount} 项失败）${durationSuffix}`;
  } else {
    label = `已完成 ${count} 项系统排查${durationSuffix}`;
  }

  const hiddenTools = message.tools.filter((tool) => resolveToolDisplayMeta(tool).hiddenDetails);
  const groupedTools = groupConsecutiveTools(message.tools);

  return (
    <details className="think">
      <summary>
        {label}
        <ChevronRight className="chev size-2.5" aria-hidden />
      </summary>
      <div className="space-y-2">
        <ExecutionTimeline steps={message.timeline} bare />
        {hiddenTools.map((tool, index) => {
          const { displayLabel } = resolveToolDisplayMeta(tool);
          return (
            <p key={`hidden-${tool.callId}-${index}`} className="text-[12.5px] leading-5 text-muted">
              {displayLabel || FALLBACK_TOOL_LABELS[tool.tool] || "已完成一项业务数据核查"}
            </p>
          );
        })}
        {groupedTools.map((entry, index) => {
          if (entry.type === "group") {
            return (
              <ToolCallGroupCard
                key={`group-${entry.tools[0].callId}-${index}`}
                tools={entry.tools}
                userRole={userRole}
              />
            );
          }
          if (resolveToolDisplayMeta(entry.tool).hiddenDetails) return null;
          return (
            <ToolCallCard key={`tool-${entry.tool.callId}-${index}`} tool={entry.tool} userRole={userRole} />
          );
        })}
      </div>
    </details>
  );
}
