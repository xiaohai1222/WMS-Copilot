export interface EvalMetric {
  key: string;
  label: string;
  hint: string;
  unit: "ratio" | "ms" | "cny";
  vectorOnly: number;
  hybridRerank: number;
  better: "higher" | "lower";
}

export const EVAL_REPORT = {
  title: "检索方案对比",
  generatedAt: "2026-12-03",
  notice:
    "Phase 6 评测流水线尚未产出 JSON。下表是前端占位结构，用来对齐 Context Recall、Faithfulness、Answer Relevancy、Tool Call Accuracy、P95 与单次成本，不能当作实测结论。",
  dataset: "data/eval_dataset.jsonl（尚未入库，本页不读取 evals/）",
  experiments: [
    {
      id: "vector_only",
      label: "实验 A · 纯向量",
      detail: "vector_only + 基础 Prompt",
    },
    {
      id: "hybrid_rerank",
      label: "实验 B · 混合检索 + Rerank",
      detail: "pgvector + BM25 + RRF + Rerank",
    },
  ],
  metrics: [
    {
      key: "context_recall",
      label: "Context Recall",
      hint: "条款是否被检索到",
      unit: "ratio",
      vectorOnly: 0.72,
      hybridRerank: 0.91,
      better: "higher",
    },
    {
      key: "faithfulness",
      label: "Faithfulness",
      hint: "回答是否忠于原文",
      unit: "ratio",
      vectorOnly: 0.68,
      hybridRerank: 0.88,
      better: "higher",
    },
    {
      key: "answer_relevancy",
      label: "Answer Relevancy",
      hint: "回答是否扣题",
      unit: "ratio",
      vectorOnly: 0.74,
      hybridRerank: 0.86,
      better: "higher",
    },
    {
      key: "tool_call_accuracy",
      label: "Tool Call Accuracy",
      hint: "工具名与参数是否正确",
      unit: "ratio",
      vectorOnly: 0.81,
      hybridRerank: 0.93,
      better: "higher",
    },
    {
      key: "p95_ms",
      label: "P95 延迟",
      hint: "重排会增加耗时",
      unit: "ms",
      vectorOnly: 2400,
      hybridRerank: 2800,
      better: "lower",
    },
    {
      key: "cost_cny",
      label: "单次 Token 成本",
      hint: "演示币种为人民币",
      unit: "cny",
      vectorOnly: 0.042,
      hybridRerank: 0.061,
      better: "lower",
    },
  ] satisfies EvalMetric[],
};
