"use client";

import { Collapsible } from "@base-ui/react/collapsible";
import { ChevronDown } from "lucide-react";
import type { TimelineStep } from "@/lib/types";

const NODE_LABEL: Record<string, string> = {
  case_short_circuit: "历史案例匹配",
  case_short_circuit_node: "历史案例匹配",
  router: "意图识别",
  router_node: "意图识别",
  diagnose_agent: "数据排查",
  diagnose_agent_node: "数据排查",
  rag: "规则检索",
  rag_node: "规则检索",
  action_proposal: "处理提案",
  action_proposal_node: "处理提案",
  human_approval: "人工审批",
  human_approval_node: "人工审批",
  execute_action: "执行写操作",
  execute_action_node: "执行写操作",
  synthesize: "整理答复",
  synthesize_node: "整理答复",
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
          <code>{NODE_LABEL[step.node] ?? "处理步骤"}</code>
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
