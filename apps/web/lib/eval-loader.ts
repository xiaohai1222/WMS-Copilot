import fs from "node:fs";
import path from "node:path";

export type EvalMetricUnit = "score" | "ms" | "tokens";

export interface EvalMetricSide {
  value: number | null;
  n: number;
}

export interface EvalMetricRow {
  key: string;
  label: string;
  unit: EvalMetricUnit;
  higherIsBetter: boolean;
  a: EvalMetricSide;
  b: EvalMetricSide;
  relativeImprovementPct: number | null;
  pending?: boolean;
}

export interface EvalCategoryRow {
  key: "scenario" | "rule" | "combined" | "boundary";
  label: string;
  count: number;
  aMean: number;
  bMean: number;
}

export interface EvalAbReport {
  source: "live" | "snapshot";
  sourceLabel: string;
  dataset: string;
  title: string;
  groups: {
    a: {
      mode: string;
      label: string;
      requestedCases: number;
      doneCases: number;
      scoringErrorCases: number;
    };
    b: {
      mode: string;
      label: string;
      requestedCases: number;
      doneCases: number;
      scoringErrorCases: number;
    };
  };
  metrics: EvalMetricRow[];
  categories: EvalCategoryRow[];
  footnote: string;
}

interface RawMetricSide {
  value: number | null;
  n: number;
}

interface RawMetric {
  label: string;
  unit: string;
  higher_is_better: boolean;
  a: RawMetricSide;
  b: RawMetricSide;
  relative_improvement_pct: number | null;
}

interface RawSummary {
  groups: {
    a: {
      mode: string;
      requested_cases: number;
      attempted_cases: number;
      statuses: Record<string, number>;
      scoring_error_cases: number;
    };
    b: {
      mode: string;
      requested_cases: number;
      attempted_cases: number;
      statuses: Record<string, number>;
      scoring_error_cases: number;
    };
  };
  metrics: Record<string, RawMetric>;
}

interface RawDetailResult {
  category?: string;
  scores?: {
    judge_score?: number | null;
  };
}

interface RawDetailReport {
  results?: RawDetailResult[];
}

const CATEGORY_META: Array<{
  key: EvalCategoryRow["key"];
  label: string;
}> = [
  { key: "scenario", label: "场景排障" },
  { key: "rule", label: "规则咨询" },
  { key: "combined", label: "组合查询" },
  { key: "boundary", label: "防幻觉边界" },
];

const METRIC_ORDER = [
  "tool_call_accuracy",
  "judge_score",
  "p95_latency_ms",
  "avg_total_tokens",
  "context_recall",
  "faithfulness",
  "answer_relevancy",
] as const;

const RAGAS_KEYS = new Set(["context_recall", "faithfulness", "answer_relevancy"]);

/** 与本次 `evals/reports/ab_summary.json` 实测一致的内置快照（容器未挂载报表时回退）。 */
const SNAPSHOT_SUMMARY: RawSummary = {
  groups: {
    a: {
      mode: "vector_only",
      requested_cases: 40,
      attempted_cases: 40,
      statuses: { done: 40 },
      scoring_error_cases: 0,
    },
    b: {
      mode: "hybrid_rerank",
      requested_cases: 40,
      attempted_cases: 40,
      statuses: { done: 40 },
      scoring_error_cases: 0,
    },
  },
  metrics: {
    context_recall: {
      label: "Context Recall",
      unit: "score",
      higher_is_better: true,
      a: { value: null, n: 0 },
      b: { value: null, n: 0 },
      relative_improvement_pct: null,
    },
    faithfulness: {
      label: "Faithfulness",
      unit: "score",
      higher_is_better: true,
      a: { value: null, n: 0 },
      b: { value: null, n: 0 },
      relative_improvement_pct: null,
    },
    answer_relevancy: {
      label: "Answer Relevancy",
      unit: "score",
      higher_is_better: true,
      a: { value: null, n: 0 },
      b: { value: null, n: 0 },
      relative_improvement_pct: null,
    },
    tool_call_accuracy: {
      label: "Tool Call Accuracy",
      unit: "score",
      higher_is_better: true,
      a: { value: 1.0, n: 40 },
      b: { value: 1.0, n: 40 },
      relative_improvement_pct: 0.0,
    },
    judge_score: {
      label: "Judge Score",
      unit: "score",
      higher_is_better: true,
      a: { value: 0.925, n: 40 },
      b: { value: 0.9375, n: 40 },
      relative_improvement_pct: 1.35,
    },
    p95_latency_ms: {
      label: "P95 延迟",
      unit: "ms",
      higher_is_better: false,
      a: { value: 32696.24, n: 40 },
      b: { value: 34186.58, n: 40 },
      relative_improvement_pct: -4.56,
    },
    avg_total_tokens: {
      label: "平均 Token 用量",
      unit: "tokens",
      higher_is_better: false,
      a: { value: 7447.32, n: 40 },
      b: { value: 7645.85, n: 40 },
      relative_improvement_pct: -2.67,
    },
  },
};

const SNAPSHOT_CATEGORIES: EvalCategoryRow[] = [
  { key: "scenario", label: "场景排障", count: 24, aMean: 0.875, bMean: 0.8958333333333334 },
  { key: "rule", label: "规则咨询", count: 8, aMean: 1, bMean: 1 },
  { key: "combined", label: "组合查询", count: 4, aMean: 1, bMean: 1 },
  { key: "boundary", label: "防幻觉边界", count: 4, aMean: 1, bMean: 1 },
];

function resolveUnit(unit: string, key: string): EvalMetricUnit {
  if (unit === "ms" || key.includes("latency")) return "ms";
  if (unit === "tokens" || key.includes("token")) return "tokens";
  return "score";
}

function readJsonFile<T>(filePath: string): T | null {
  try {
    if (!fs.existsSync(filePath)) return null;
    const raw = fs.readFileSync(filePath, "utf8");
    return JSON.parse(raw) as T;
  } catch {
    return null;
  }
}

function resolveSummaryPath(): string | null {
  const candidates = [
    process.env.EVAL_SUMMARY_PATH,
    path.resolve(process.cwd(), "../../evals/reports/ab_summary.json"),
    path.resolve(process.cwd(), "evals/reports/ab_summary.json"),
  ].filter((item): item is string => Boolean(item && item.trim()));

  for (const candidate of candidates) {
    if (fs.existsSync(candidate)) return candidate;
  }
  return null;
}

function meanJudgeByCategory(detail: RawDetailReport | null): Map<string, { sum: number; n: number }> {
  const map = new Map<string, { sum: number; n: number }>();
  if (!detail?.results?.length) return map;

  for (const row of detail.results) {
    const category = row.category;
    const score = row.scores?.judge_score;
    if (!category || typeof score !== "number" || Number.isNaN(score)) continue;
    const bucket = map.get(category) ?? { sum: 0, n: 0 };
    bucket.sum += score;
    bucket.n += 1;
    map.set(category, bucket);
  }
  return map;
}

function loadCategoriesFromDetails(summaryDir: string): EvalCategoryRow[] | null {
  const aDetail = readJsonFile<RawDetailReport>(path.join(summaryDir, "ab_vector_only.json"));
  const bDetail = readJsonFile<RawDetailReport>(path.join(summaryDir, "ab_hybrid_rerank.json"));
  if (!aDetail?.results?.length || !bDetail?.results?.length) return null;

  const aMap = meanJudgeByCategory(aDetail);
  const bMap = meanJudgeByCategory(bDetail);

  return CATEGORY_META.map(({ key, label }) => {
    const a = aMap.get(key);
    const b = bMap.get(key);
    return {
      key,
      label,
      count: a?.n ?? b?.n ?? 0,
      aMean: a && a.n > 0 ? a.sum / a.n : 0,
      bMean: b && b.n > 0 ? b.sum / b.n : 0,
    };
  });
}

function toMetricRows(metrics: Record<string, RawMetric>): EvalMetricRow[] {
  const keys = [
    ...METRIC_ORDER.filter((key) => key in metrics),
    ...Object.keys(metrics).filter((key) => !METRIC_ORDER.includes(key as (typeof METRIC_ORDER)[number])),
  ];

  return keys.map((key) => {
    const metric = metrics[key];
    const pending =
      RAGAS_KEYS.has(key) ||
      (metric.a.value === null && metric.b.value === null && metric.a.n === 0 && metric.b.n === 0);

    return {
      key,
      label: metric.label,
      unit: resolveUnit(metric.unit, key),
      higherIsBetter: metric.higher_is_better,
      a: { value: metric.a.value, n: metric.a.n },
      b: { value: metric.b.value, n: metric.b.n },
      relativeImprovementPct: metric.relative_improvement_pct,
      pending,
    };
  });
}

function buildReport(
  summary: RawSummary,
  categories: EvalCategoryRow[],
  source: EvalAbReport["source"],
  sourceLabel: string,
): EvalAbReport {
  return {
    source,
    sourceLabel,
    dataset: "data/eval_dataset.jsonl",
    title: "检索方案 A/B 实测对比",
    groups: {
      a: {
        mode: summary.groups.a.mode,
        label: "A 组 · vector_only",
        requestedCases: summary.groups.a.requested_cases,
        doneCases: summary.groups.a.statuses.done ?? summary.groups.a.attempted_cases,
        scoringErrorCases: summary.groups.a.scoring_error_cases,
      },
      b: {
        mode: summary.groups.b.mode,
        label: "B 组 · hybrid_rerank",
        requestedCases: summary.groups.b.requested_cases,
        doneCases: summary.groups.b.statuses.done ?? summary.groups.b.attempted_cases,
        scoringErrorCases: summary.groups.b.scoring_error_cases,
      },
    },
    metrics: toMetricRows(summary.metrics),
    categories,
    footnote: "当前轮次启用 LLM-as-a-Judge 评分，Ragas 细项按需开启",
  };
}

/** 仅限 Server Component 调用：读取 A/B 汇总报表，失败时回退内置实测快照。 */
export function loadEvalAbReport(): EvalAbReport {
  const summaryPath = resolveSummaryPath();
  if (summaryPath) {
    const summary = readJsonFile<RawSummary>(summaryPath);
    if (summary?.groups && summary?.metrics) {
      const categories =
        loadCategoriesFromDetails(path.dirname(summaryPath)) ?? SNAPSHOT_CATEGORIES;
      return buildReport(
        summary,
        categories,
        "live",
        "实时读取 `evals/reports/ab_summary.json`",
      );
    }
  }

  return buildReport(
    SNAPSHOT_SUMMARY,
    SNAPSHOT_CATEGORIES,
    "snapshot",
    "内置实测快照",
  );
}
