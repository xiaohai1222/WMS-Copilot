"use client";

import { Collapsible } from "@base-ui/react/collapsible";
import { Badge } from "@/components/ui/badge";
import type { ToolCallView } from "@/lib/types";

export function ToolCallCard({ tool }: { tool: ToolCallView }) {
  const running = tool.status === "running";
  return (
    <Collapsible.Root className="rounded-[10px] border border-line bg-canvas px-3">
      <Collapsible.Trigger className="flex w-full items-center gap-2 py-2.5 text-left">
        <Badge tone={running ? "warn" : "ok"}>{running ? "调用中" : "完成"}</Badge>
        <span className="font-mono text-xs">{tool.tool}</span>
        {tool.durationMs !== undefined ? (
          <span className="ml-auto text-xs text-muted-foreground">{tool.durationMs} ms</span>
        ) : null}
      </Collapsible.Trigger>
      <Collapsible.Panel>
        <div className="space-y-2 pb-3">
          <p className="text-xs text-muted-foreground">入参</p>
          <pre className="max-h-40 overflow-auto rounded-md bg-surface p-2 font-mono text-[11px] leading-5 text-ink-2">
            {JSON.stringify(tool.args, null, 2)}
          </pre>
          {tool.summary ? (
            <>
              <p className="text-xs text-muted-foreground">返回摘要</p>
              <pre className="max-h-56 overflow-auto rounded-md bg-surface p-2 font-mono text-[11px] leading-5 text-ink-2">
                {JSON.stringify(tool.summary, null, 2)}
              </pre>
            </>
          ) : null}
        </div>
      </Collapsible.Panel>
    </Collapsible.Root>
  );
}
