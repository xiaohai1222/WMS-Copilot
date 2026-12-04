import { EvalDashboard } from "@/components/evals/eval-dashboard";
import { loadEvalAbReport } from "@/lib/eval-loader";

export default function EvalsPage() {
  const report = loadEvalAbReport();
  return <EvalDashboard report={report} />;
}
