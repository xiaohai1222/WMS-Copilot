import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from compare_ab import compare, main
from run_eval import summarize


def report(mode, latency, usage, score):
    rows = [{
        "id": "WMS-001",
        "observation": {"status": "done", "latency_ms": latency, "usage": usage},
        "scores": {"judge_score": score, "tool_call_accuracy": 0},
        "scoring_errors": {},
    }]
    return {"mode": mode, "requested_cases": 1, "results": rows, "summary": summarize(rows)}


class CompareTests(unittest.TestCase):
    def test_cli_reports_metrics_and_missing_scorers(self):
        a = report("vector_only", 100, {"prompt_tokens": 40, "completion_tokens": 10}, 0.5)
        b = report("hybrid_rerank", 80, {"prompt_tokens": 45, "completion_tokens": 15}, 1)
        with tempfile.TemporaryDirectory() as temp:
            a_path, b_path, output, table = (Path(temp) / name for name in ("a.json", "b.json", "out.json", "out.md"))
            for path, data in ((a_path, a), (b_path, b)):
                path.write_text(json.dumps(data), encoding="utf-8")
            with patch("sys.argv", ["compare_ab", str(a_path), str(b_path), "--json", str(output), "--markdown", str(table)]):
                main()
            metrics = json.loads(output.read_text(encoding="utf-8"))["metrics"]
            self.assertIn("| P95 延迟（ms） | 100（1） | 80（1） | +20.00% |", table.read_text(encoding="utf-8"))
        self.assertEqual(metrics["judge_score"]["relative_improvement_pct"], 100)
        self.assertEqual(metrics["avg_total_tokens"]["b"], {"value": 60, "n": 1})
        self.assertEqual(metrics["avg_total_tokens"]["relative_improvement_pct"], -20)
        self.assertIsNone(metrics["tool_call_accuracy"]["relative_improvement_pct"])
        for key in ("context_recall", "faithfulness", "answer_relevancy"):
            self.assertEqual(metrics[key]["a"], {"value": None, "n": 0})

    def test_rejects_mismatched_cases_and_leaves_partial_usage_missing(self):
        a = report("vector_only", 100, {"prompt_tokens": 40}, 0.5)
        b = report("hybrid_rerank", 80, None, 0.5)
        self.assertEqual(compare(a, b)["metrics"]["avg_total_tokens"]["a"], {"value": None, "n": 0})
        b["results"][0]["id"] = "WMS-002"
        with self.assertRaisesRegex(ValueError, "same ordered cases"):
            compare(a, b)
