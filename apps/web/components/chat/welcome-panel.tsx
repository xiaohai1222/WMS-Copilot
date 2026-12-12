"use client";

import type { Scenario, Session } from "@/lib/types";
import { CONTENT_MAX_WIDTH } from "@/lib/constants";
import { useAuth } from "@/components/providers/auth-provider";

/** V1 Demo 场景标识：订单号 CB2026… 或库存 SKU-WH-… */
function isDemoScenario(scenario: Scenario): boolean {
  const label = scenario.orderLabel.trim();
  return /^CB2026/i.test(label) || /^SKU-WH-/i.test(label);
}

export function WelcomePanel({
  scenarios,
  disabled,
  onScenario,
}: {
  scenarios: Scenario[];
  /** 兼容旧调用方，欢迎页已不再展示最近会话 */
  recentSessions?: Session[];
  disabled: boolean;
  onScenario: (scenario: Scenario) => void;
  /** 兼容旧调用方，欢迎页已不再展示最近会话 */
  onSelectSession?: (sessionId: string) => void;
}) {
  const { workspaces, workspaceId } = useAuth();
  const currentWorkspace = workspaces.find((item) => item.id === workspaceId);
  const hideDemoCards = currentWorkspace?.has_real_sources === true;
  const visibleScenarios = hideDemoCards
    ? scenarios.filter((scenario) => !isDemoScenario(scenario))
    : scenarios;

  return (
    <div className="thin-scroll min-h-0 flex-1 overflow-y-auto border-b border-line">
      <div
        className="mx-auto flex w-full flex-col px-6 pt-10 pb-12"
        style={{ maxWidth: CONTENT_MAX_WIDTH }}
      >
        <h1 className="text-[28px] font-medium tracking-tight text-ink">今天要排查哪一单？</h1>
        <p className="mt-2 text-sm text-muted">
          {visibleScenarios.length > 0
            ? "输入订单号、运单号或 SKU，或从下方场景直接开始。"
            : "输入订单号、运单号或 SKU 开始排查。"}
        </p>

        {visibleScenarios.length > 0 ? (
          <section className="mt-8">
            <h2 className="mb-3 text-[14px] font-medium text-ink">常见排查场景</h2>
            <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
              {visibleScenarios.map((scenario) => (
                <button
                  key={scenario.id}
                  type="button"
                  disabled={disabled}
                  onClick={() => onScenario(scenario)}
                  className="rounded-lg border border-line bg-canvas px-3.5 py-3 text-left hover:bg-fill disabled:opacity-40"
                >
                  <span className="block truncate text-[14px] font-medium text-ink">{scenario.title}</span>
                  <span className="mt-1 block truncate font-mono text-[12px] text-muted">
                    {scenario.orderLabel}
                  </span>
                  <span className="mt-1 block truncate text-[12px] text-faint">{scenario.summary}</span>
                </button>
              ))}
            </div>
          </section>
        ) : null}
      </div>
    </div>
  );
}
