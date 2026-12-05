"use client";

import type { Scenario } from "@/lib/types";

export function WelcomePanel({
  scenarios,
  disabled,
  onScenario,
}: {
  scenarios: Scenario[];
  disabled: boolean;
  onScenario: (scenario: Scenario) => void;
}) {
  return (
    <div className="thin-scroll min-h-0 flex-1 overflow-y-auto border-b border-line">
      <div className="mx-auto flex min-h-full w-full max-w-[768px] flex-col justify-center px-6 py-12">
        <h1 className="text-center text-[28px] font-medium tracking-tight text-ink">你好，今天要排查哪一单？</h1>
        <p className="mt-3 text-center text-sm text-muted">在底部输入订单号、运单号或 SKU，或选择下方常见排查场景。</p>
        <div className="mx-auto mt-8 grid w-full max-w-xl grid-cols-1 gap-0.5 sm:grid-cols-2">
          {scenarios.map((scenario) => (
            <button
              key={scenario.id}
              type="button"
              disabled={disabled}
              onClick={() => onScenario(scenario)}
              className="rounded-lg px-3 py-2 text-left hover:bg-fill disabled:opacity-40"
            >
              <span className="block truncate text-sm text-ink-2">{scenario.title}</span>
              <span className="mt-0.5 block truncate font-mono text-[11px] text-faint">{scenario.orderLabel}</span>
            </button>
          ))}
        </div>
      </div>
    </div>
  );
}
