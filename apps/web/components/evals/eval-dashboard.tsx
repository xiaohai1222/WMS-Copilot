import type { EvalAbReport, EvalMetricRow } from "@/lib/eval-loader";

function formatScore(value: number): string {
  const pct = value * 100;
  const rounded = Math.round(pct * 10) / 10;
  return Number.isInteger(rounded) ? `${rounded}%` : `${rounded.toFixed(1)}%`;
}

function formatLatencySeconds(ms: number): string {
  const seconds = ms / 1000;
  return `${seconds.toFixed(1)} s`;
}

function formatTokens(value: number): string {
  return Math.round(value).toLocaleString("en-US");
}

function formatMetricValue(metric: EvalMetricRow, side: "a" | "b"): string {
  const point = metric[side];
  if (metric.pending || point.value === null) return "待接入 Ragas";
  if (metric.unit === "ms") return formatLatencySeconds(point.value);
  if (metric.unit === "tokens") return formatTokens(point.value);
  return formatScore(point.value);
}

function formatDelta(metric: EvalMetricRow): string {
  if (metric.pending || metric.a.value === null || metric.b.value === null) {
    return "—";
  }
  if (metric.key === "judge_score" && metric.relativeImprovementPct !== null) {
    const sign = metric.relativeImprovementPct > 0 ? "+" : "";
    return `${formatScore(metric.a.value)} → ${formatScore(metric.b.value)}（${sign}${metric.relativeImprovementPct.toFixed(2)}%）`;
  }
  if (metric.relativeImprovementPct === null) return "—";
  if (metric.relativeImprovementPct === 0) return "持平";
  const sign = metric.relativeImprovementPct > 0 ? "+" : "";
  const betterSide =
    metric.higherIsBetter === metric.relativeImprovementPct > 0 ? "B 更好" : "A 更好";
  return `${sign}${metric.relativeImprovementPct.toFixed(2)}% · ${betterSide}`;
}

function statusLine(done: number, total: number, errors: number): string {
  return `${done}/${total} 完成，${errors} 评分报错`;
}

export function EvalDashboard({ report }: { report: EvalAbReport }) {
  return (
    <div className="thin-scroll h-full min-h-0 overflow-y-auto">
      <div className="mx-auto max-w-5xl space-y-8 px-6 pt-8 pb-10">
        <header>
          <h1 className="text-2xl font-semibold tracking-tight text-ink">{report.title}</h1>
          <p className="mt-2 max-w-3xl text-sm leading-6 text-ink-2">
            40 题黄金评测集（`{report.dataset}`）。A 组 `{report.groups.a.mode}`（
            {statusLine(
              report.groups.a.doneCases,
              report.groups.a.requestedCases,
              report.groups.a.scoringErrorCases,
            )}
            ）vs B 组 `{report.groups.b.mode}`（
            {statusLine(
              report.groups.b.doneCases,
              report.groups.b.requestedCases,
              report.groups.b.scoringErrorCases,
            )}
            ）。
          </p>
          <p className="mt-2 text-xs text-faint">数据来源：{report.sourceLabel}</p>
        </header>

        <div className="grid gap-3 sm:grid-cols-2">
          {[report.groups.a, report.groups.b].map((group) => (
            <article
              key={group.mode}
              className="rounded-xl border border-line bg-canvas p-5 shadow-[var(--shadow-card)]"
            >
              <h2 className="text-sm font-semibold text-ink">{group.label}</h2>
              <p className="mt-1 font-mono text-xs text-faint">{group.mode}</p>
              <p className="mt-2 text-sm text-muted">
                {statusLine(group.doneCases, group.requestedCases, group.scoringErrorCases)}
              </p>
            </article>
          ))}
        </div>

        <section className="space-y-3">
          <h2 className="text-sm font-semibold text-ink">核心指标对比</h2>
          <div className="overflow-hidden rounded-xl border border-line bg-canvas shadow-[var(--shadow-card)]">
            <table className="w-full text-left text-sm">
              <thead className="bg-surface text-xs text-muted">
                <tr>
                  <th className="px-3 py-2 font-medium">指标</th>
                  <th className="px-3 py-2 font-medium">A · vector_only</th>
                  <th className="px-3 py-2 font-medium">B · hybrid_rerank</th>
                  <th className="px-3 py-2 font-medium">对照</th>
                </tr>
              </thead>
              <tbody>
                {report.metrics.map((metric) => {
                  const pending = Boolean(metric.pending);
                  return (
                    <tr key={metric.key} className="border-t border-border">
                      <td className="px-3 py-3 align-top">
                        <p className="font-medium text-ink">{metric.label}</p>
                      </td>
                      <td
                        className={`px-3 py-3 align-top font-mono text-xs ${
                          pending ? "text-faint" : "text-ink"
                        }`}
                      >
                        {formatMetricValue(metric, "a")}
                      </td>
                      <td
                        className={`px-3 py-3 align-top font-mono text-xs ${
                          pending ? "text-faint" : "text-ink"
                        }`}
                      >
                        {formatMetricValue(metric, "b")}
                      </td>
                      <td className="px-3 py-3 align-top text-xs text-muted">
                        {formatDelta(metric)}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
          <p className="text-xs text-faint">{report.footnote}</p>
        </section>

        <section className="space-y-3">
          <h2 className="text-sm font-semibold text-ink">按题型分组 · Judge 均分</h2>
          <div className="overflow-hidden rounded-xl border border-line bg-canvas shadow-[var(--shadow-card)]">
            <table className="w-full text-left text-sm">
              <thead className="bg-surface text-xs text-muted">
                <tr>
                  <th className="px-3 py-2 font-medium">题型</th>
                  <th className="px-3 py-2 font-medium">题量</th>
                  <th className="px-3 py-2 font-medium">A · vector_only</th>
                  <th className="px-3 py-2 font-medium">B · hybrid_rerank</th>
                </tr>
              </thead>
              <tbody>
                {report.categories.map((category) => {
                  const same = category.aMean === category.bMean;
                  const deltaText = same
                    ? formatScore(category.aMean)
                    : `${formatScore(category.aMean)} → ${formatScore(category.bMean)}`;
                  return (
                    <tr key={category.key} className="border-t border-border">
                      <td className="px-3 py-3 align-top">
                        <p className="font-medium text-ink">{category.label}</p>
                        <p className="font-mono text-[11px] text-faint">{category.key}</p>
                      </td>
                      <td className="px-3 py-3 align-top font-mono text-xs text-ink">
                        {category.count}
                      </td>
                      <td className="px-3 py-3 align-top font-mono text-xs text-ink">
                        {formatScore(category.aMean)}
                      </td>
                      <td className="px-3 py-3 align-top font-mono text-xs text-ink">
                        {deltaText}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </section>
      </div>
    </div>
  );
}
