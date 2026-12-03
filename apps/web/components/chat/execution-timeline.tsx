"use client";

import { Collapsible } from "@base-ui/react/collapsible";
import { ChevronDown } from "lucide-react";
import type { TimelineStep } from "@/lib/types";

const NODE_LABEL: Record<string, string> = {
  router: "路由",
  diagnose_agent: "诊断",
  rag: "规则检索",
  action_proposal: "动作提案",
  human_approval: "人工审批",
  execute_action: "执行写操作",
  synthesize: "汇总回答",
};

export function ExecutionTimeline({
  steps,
  bare = false,
}: {
  steps: TimelineStep[];
  bare?: boolean;
}) {
  if (steps.length === 0) return null;
  const running = steps.some((step) => step.status === "running");
  const list = (
    <ol className="trail">
      {steps.map((step) => (
        <li key={step.node}>
          <code>{NODE_LABEL[step.node] ?? step.node}</code>
          {step.label}
        </li>
      ))}
    </ol>
  );

  if (bare) return list;

  return (
    <Collapsible.Root defaultOpen className="rounded-[10px] border border-line bg-canvas px-3 py-1">
      <Collapsible.Trigger className="flex w-full items-center gap-2 px-1 py-2 text-left text-sm">
        <ChevronDown className="size-4 text-muted-foreground" />
        <span className="font-medium">执行步骤</span>
        <span className="text-xs text-muted-foreground">
          {running ? "进行中" : `${steps.length} 个节点`}
        </span>
      </Collapsible.Trigger>
      <Collapsible.Panel>{list}</Collapsible.Panel>
    </Collapsible.Root>
  );
}
