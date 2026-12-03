import { EVAL_REPORT } from "@/lib/mock/eval-report";

function formatMetric(value: number, unit: "ratio" | "ms" | "cny"): string {
  if (unit === "ratio") return `${Math.round(value * 100)}%`;
  if (unit === "ms") return `${value} ms`;
  return `¥${value.toFixed(3)}`;
}

export function EvalDashboard() {
  return (
    <div className="h-full overflow-auto">
      <div className="mx-auto max-w-5xl space-y-6 px-4 py-6">
        <header>
          <p className="text-xs font-medium text-primary">/evals</p>
          <h1 className="mt-1 text-2xl font-semibold">{EVAL_REPORT.title}</h1>
          <p className="mt-2 max-w-3xl text-sm leading-6 text-muted-foreground">{EVAL_REPORT.notice}</p>
          <p className="mt-2 text-xs text-muted-foreground">
            占位日期 {EVAL_REPORT.generatedAt} · {EVAL_REPORT.dataset}
          </p>
        </header>
        <div className="grid gap-3 sm:grid-cols-2">
          {EVAL_REPORT.experiments.map((experiment) => (
            <article key={experiment.id} className="rounded-xl border border-border bg-card p-4">
              <h2 className="text-sm font-semibold">{experiment.label}</h2>
              <p className="mt-1 font-mono text-xs text-muted-foreground">{experiment.id}</p>
              <p className="mt-2 text-sm text-muted-foreground">{experiment.detail}</p>
            </article>
          ))}
        </div>
        <div className="overflow-hidden rounded-xl border border-border bg-card">
          <table className="w-full text-left text-sm">
            <thead className="bg-muted text-xs text-muted-foreground">
              <tr>
                <th className="px-3 py-2 font-medium">指标</th>
                <th className="px-3 py-2 font-medium">纯向量</th>
                <th className="px-3 py-2 font-medium">混合 + Rerank</th>
                <th className="px-3 py-2 font-medium">对照</th>
              </tr>
            </thead>
            <tbody>
              {EVAL_REPORT.metrics.map((metric) => {
                const max = Math.max(metric.vectorOnly, metric.hybridRerank);
                const vectorWidth = max === 0 ? 0 : (metric.vectorOnly / max) * 100;
                const hybridWidth = max === 0 ? 0 : (metric.hybridRerank / max) * 100;
                const hybridWins =
                  metric.better === "higher"
                    ? metric.hybridRerank > metric.vectorOnly
                    : metric.hybridRerank < metric.vectorOnly;
                return (
                  <tr key={metric.key} className="border-t border-border">
                    <td className="px-3 py-3 align-top">
                      <p className="font-medium">{metric.label}</p>
                      <p className="text-xs text-muted-foreground">{metric.hint}</p>
                    </td>
                    <td className="px-3 py-3 align-top font-mono text-xs">
                      {formatMetric(metric.vectorOnly, metric.unit)}
                    </td>
                    <td className="px-3 py-3 align-top font-mono text-xs">
                      {formatMetric(metric.hybridRerank, metric.unit)}
                    </td>
                    <td className="w-[34%] px-3 py-3 align-top">
                      <div className="space-y-1">
                        <div className="h-1.5 rounded-full bg-muted">
                          <div className="h-1.5 rounded-full bg-slate-400" style={{ width: `${vectorWidth}%` }} />
                        </div>
                        <div className="h-1.5 rounded-full bg-muted">
                          <div className="h-1.5 rounded-full bg-primary" style={{ width: `${hybridWidth}%` }} />
                        </div>
                      </div>
                      <p className="mt-1 text-[11px] text-muted-foreground">
                        {hybridWins ? "混合方案在该指标上更好" : "混合方案在该指标上更高成本或更慢"}
                      </p>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  );
}
