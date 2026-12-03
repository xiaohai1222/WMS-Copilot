"use client";

import { Archive, Boxes, PackageSearch, ReceiptText, ShieldCheck, Truck } from "lucide-react";
import { Composer } from "@/components/chat/composer";
import type { Scenario } from "@/lib/types";

const ICONS = [PackageSearch, ReceiptText, Truck, Boxes, Archive, ShieldCheck];

export function WelcomePanel({
  scenarios,
  disabled,
  onScenario,
  onSend,
}: {
  scenarios: Scenario[];
  disabled: boolean;
  onScenario: (scenario: Scenario) => void;
  onSend: (text: string) => void;
}) {
  return (
    <div className="flex h-full min-h-0 items-center justify-center overflow-y-auto px-6">
      <div className="w-full max-w-2xl py-16">
        <h1 className="text-center text-[28px] font-medium tracking-tight text-ink">你好，今天要排查哪一单？</h1>
        <div className="mt-8">
          <Composer variant="inline" disabled={disabled} onSend={onSend} />
        </div>
        <div className="mx-auto mt-4 grid max-w-xl grid-cols-1 gap-0.5 sm:grid-cols-2">
          {scenarios.map((scenario, index) => {
            const Icon = ICONS[index] ?? PackageSearch;
            return (
              <button
                key={scenario.id}
                type="button"
                disabled={disabled}
                onClick={() => onScenario(scenario)}
                className="flex h-9 items-center gap-2 rounded-lg px-3 text-left text-sm text-ink-2 hover:bg-fill disabled:opacity-40"
              >
                <Icon className="size-4 shrink-0 text-muted" />
                <span className="truncate">{scenario.title}</span>
              </button>
            );
          })}
        </div>
      </div>
    </div>
  );
}
