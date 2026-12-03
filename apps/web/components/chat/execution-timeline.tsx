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

export function ExecutionTimeline({ steps }: { steps: TimelineStep[] }) {
  if (steps.length === 0) return null;
  const running = steps.some((step) => step.status === "running");

  return (
    <Collapsible.Root defaultOpen className="rounded-lg border border-border bg-background">
      <Collapsible.Trigger className="flex w-full items-center gap-2 px-3 py-2 text-left text-sm">
        <ChevronDown className="size-4 text-muted-foreground" />
        <span className="font-medium">执行步骤</span>
        <span className="text-xs text-muted-foreground">
          {running ? "进行中" : `${steps.length} 个节点`}
        </span>
      </Collapsible.Trigger>
      <Collapsible.Panel>
        <ol className="space-y-2 px-3 pb-3">
          {steps.map((step) => (
            <li key={step.node} className="flex items-start gap-2 text-sm">
              <span
                className={`mt-1 size-2 shrink-0 rounded-full ${
                  step.status === "running"
                    ? "bg-primary"
                    : step.status === "skipped"
                      ? "bg-border"
                      : "bg-emerald-500"
                }`}
              />
              <span>
                <span className="font-medium">{NODE_LABEL[step.node] ?? step.node}</span>
                <span className="ml-2 text-muted-foreground">{step.label}</span>
              </span>
            </li>
          ))}
        </ol>
      </Collapsible.Panel>
    </Collapsible.Root>
  );
}
