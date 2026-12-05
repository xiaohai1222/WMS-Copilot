"use client";

import type { Scenario, Session } from "@/lib/types";
import { CONTENT_MAX_WIDTH } from "@/lib/constants";

function sessionPreview(session: Session): string {
  if (session.lastMessagePreview) return session.lastMessagePreview;
  return "暂无消息预览";
}

export function WelcomePanel({
  scenarios,
  recentSessions,
  disabled,
  onScenario,
  onSelectSession,
}: {
  scenarios: Scenario[];
  recentSessions: Session[];
  disabled: boolean;
  onScenario: (scenario: Scenario) => void;
  onSelectSession: (sessionId: string) => void;
}) {
  return (
    <div className="thin-scroll min-h-0 flex-1 overflow-y-auto border-b border-line">
      <div
        className="mx-auto flex w-full flex-col px-6 pt-10 pb-12"
        style={{ maxWidth: CONTENT_MAX_WIDTH }}
      >
        <h1 className="text-[28px] font-medium tracking-tight text-ink">今天要排查哪一单？</h1>
        <p className="mt-2 text-sm text-muted">输入订单号、运单号或 SKU，或从下方场景直接开始。</p>

        <section className="mt-8">
          <h2 className="mb-3 text-[14px] font-medium text-ink">常见排查场景</h2>
          <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
            {scenarios.map((scenario) => (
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

        {recentSessions.length > 0 ? (
          <section className="mt-8">
            <h2 className="mb-3 text-[14px] font-medium text-ink">最近会话</h2>
            <div className="overflow-hidden rounded-lg border border-line">
              {recentSessions.map((session, index) => (
                <button
                  key={session.id}
                  type="button"
                  disabled={disabled}
                  onClick={() => onSelectSession(session.id)}
                  className={
                    index === 0
                      ? "flex w-full flex-col gap-0.5 px-3.5 py-2.5 text-left hover:bg-fill disabled:opacity-40"
                      : "flex w-full flex-col gap-0.5 border-t border-line px-3.5 py-2.5 text-left hover:bg-fill disabled:opacity-40"
                  }
                >
                  <span className="truncate text-[14px] text-ink">{session.title}</span>
                  <span className="truncate text-[12px] text-faint">{sessionPreview(session)}</span>
                </button>
              ))}
            </div>
          </section>
        ) : null}
      </div>
    </div>
  );
}
