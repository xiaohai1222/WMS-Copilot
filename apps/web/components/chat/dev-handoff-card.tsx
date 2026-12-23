"use client";

import { useEffect, useRef, useState, type MouseEvent } from "react";
import { Collapsible } from "@base-ui/react/collapsible";
import { Check, ChevronRight, Code2, Copy, Database } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import type { DevHandoffData, UserRole } from "@/lib/types";

const MODE_LABEL: Record<DevHandoffData["handoff_mode"], string> = {
  root_cause_confirmed: "已确认根因",
  call_chain_guide: "调用链线索",
};

function formatCodeLocation(path: string, line?: number): string {
  if (line != null && Number.isFinite(line)) return `${path}:${line}`;
  return path;
}

export function DevHandoffCard({
  handoff,
  userRole,
}: {
  handoff: DevHandoffData;
  userRole?: UserRole | null;
}) {
  const [copied, setCopied] = useState(false);
  const resetTimer = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => {
    return () => {
      if (resetTimer.current) clearTimeout(resetTimer.current);
    };
  }, []);

  if (!handoff || (userRole !== "support" && userRole !== "developer" && userRole !== "admin")) {
    return null;
  }

  const modeLabel = MODE_LABEL[handoff.handoff_mode] ?? "研发线索";
  const tone = handoff.handoff_mode === "root_cause_confirmed" ? "ok" : "neutral";

  const handleCopy = async (event: MouseEvent) => {
    event.preventDefault();
    event.stopPropagation();
    const text = handoff.markdown?.trim();
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
      setCopied(true);
      if (resetTimer.current) clearTimeout(resetTimer.current);
      resetTimer.current = setTimeout(() => setCopied(false), 1800);
    } catch {
      setCopied(false);
    }
  };

  const hasSql = (handoff.sql_evidences?.length ?? 0) > 0;
  const hasCode = (handoff.code_locations?.length ?? 0) > 0;
  const hasChain = (handoff.call_chain?.length ?? 0) > 0;
  const hasChecks = (handoff.next_checks?.length ?? 0) > 0;

  const isSupportView = userRole === "support";

  const copyButton = (
    <button
      type="button"
      onClick={handleCopy}
      className="inline-flex h-7 shrink-0 items-center gap-1 rounded-md border border-line bg-surface px-2.5 text-[12px] text-ink-2 transition-colors hover:border-line-strong hover:text-ink"
    >
      {copied ? (
        <>
          <Check className="size-3.5" aria-hidden />
          已复制
        </>
      ) : (
        <>
          <Copy className="size-3.5" aria-hidden />
          复制研发单
        </>
      )}
    </button>
  );

  if (isSupportView) {
    return (
      <div className="mt-3 rounded-[10px] border border-line bg-canvas">
        <div className="flex items-center gap-2 px-3 py-2.5">
          <Badge tone={tone} className="shrink-0 border border-line bg-fill/60">
            {modeLabel}
          </Badge>
          <span className="min-w-0 flex-1 truncate text-[12.5px] leading-5 text-ink-2">
            {handoff.summary || "暂无摘要"}
          </span>
          {copyButton}
        </div>
      </div>
    );
  }

  return (
    <Collapsible.Root className="mt-3 rounded-[10px] border border-line bg-canvas">
      <div className="flex items-center gap-2 px-3 py-2.5">
        <Collapsible.Trigger className="group flex min-w-0 flex-1 items-center gap-2 text-left">
          <Badge tone={tone} className="shrink-0 border border-line bg-fill/60">
            {modeLabel}
          </Badge>
          <span className="min-w-0 flex-1 truncate text-[12.5px] leading-5 text-ink-2">
            {handoff.summary || "暂无摘要"}
          </span>
          <ChevronRight
            className="size-3.5 shrink-0 text-muted transition-transform duration-150 group-data-panel-open:rotate-90"
            aria-hidden
          />
        </Collapsible.Trigger>
        {copyButton}
      </div>

      <Collapsible.Panel>
        <div className="space-y-3 border-t border-line px-3 py-3">
          {hasSql ? (
            <section className="space-y-1.5">
              <div className="flex items-center gap-1.5 text-[11px] text-muted">
                <Database className="size-3.5" aria-hidden />
                <span>SQL 证据</span>
              </div>
              <ul className="space-y-2">
                {handoff.sql_evidences.map((item, index) => (
                  <li
                    key={`sql-${index}`}
                    className="rounded-md border border-line bg-surface px-2.5 py-2"
                  >
                    <div className="mb-1 flex flex-wrap items-center gap-x-3 gap-y-0.5 text-[11px] text-muted">
                      {item.datasource ? <span>数据源 · {item.datasource}</span> : null}
                      {item.row_count != null ? (
                        <span className="tabular-nums">返回 {item.row_count} 行</span>
                      ) : null}
                      {item.note ? <span>{item.note}</span> : null}
                    </div>
                    <pre className="max-h-40 overflow-auto font-mono text-[11px] leading-5 whitespace-pre-wrap text-ink-2">
                      {item.sql}
                    </pre>
                  </li>
                ))}
              </ul>
            </section>
          ) : null}

          {hasCode ? (
            <section className="space-y-1.5">
              <div className="flex items-center gap-1.5 text-[11px] text-muted">
                <Code2 className="size-3.5" aria-hidden />
                <span>涉及代码位置</span>
              </div>
              <ul className="space-y-2">
                {handoff.code_locations.map((loc, index) => (
                  <li
                    key={`code-${loc.repo ?? ""}-${loc.path}-${loc.line ?? ""}-${loc.symbol ?? ""}-${index}`}
                    className="rounded-md border border-line bg-surface px-2.5 py-2"
                  >
                    <p className="text-[12px] leading-5 text-ink">
                      {[loc.repo, formatCodeLocation(loc.path, loc.line), loc.symbol]
                        .filter(Boolean)
                        .join(" · ")}
                    </p>
                    {loc.snippet ? (
                      <pre className="mt-1.5 max-h-36 overflow-auto font-mono text-[11px] leading-5 whitespace-pre-wrap text-ink-2">
                        {loc.snippet}
                      </pre>
                    ) : null}
                  </li>
                ))}
              </ul>
            </section>
          ) : null}

          {hasChain ? (
            <section className="space-y-1.5">
              <p className="text-[11px] text-muted">调用链</p>
              <ol className="space-y-1 rounded-md border border-line bg-surface px-2.5 py-2">
                {handoff.call_chain.map((step, index) => (
                  <li key={`chain-${index}`} className="text-[12px] leading-5 text-ink-2">
                    <span className="mr-1.5 tabular-nums text-muted">{index + 1}.</span>
                    {step}
                  </li>
                ))}
              </ol>
            </section>
          ) : null}

          {hasChecks ? (
            <section className="space-y-1.5">
              <p className="text-[11px] text-muted">建议核查点</p>
              <ul className="space-y-1 rounded-md border border-line bg-surface px-2.5 py-2">
                {handoff.next_checks.map((check, index) => (
                  <li key={`check-${index}`} className="text-[12px] leading-5 text-ink-2">
                    <span className="mr-1.5 text-muted">·</span>
                    {check}
                  </li>
                ))}
              </ul>
            </section>
          ) : null}

          {!hasSql && !hasCode && !hasChain && !hasChecks ? (
            <p className="text-[12px] leading-5 text-muted">暂无展开明细</p>
          ) : null}
        </div>
      </Collapsible.Panel>
    </Collapsible.Root>
  );
}
