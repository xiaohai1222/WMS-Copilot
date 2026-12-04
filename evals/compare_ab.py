"""Compare vector_only and hybrid_rerank evaluation reports."""

import argparse
import json
from pathlib import Path
from statistics import mean


METRICS = (
    ("context_recall", "Context Recall", "score", True),
    ("faithfulness", "Faithfulness", "score", True),
    ("answer_relevancy", "Answer Relevancy", "score", True),
    ("tool_call_accuracy", "Tool Call Accuracy", "score", True),
    ("judge_score", "Judge Score", "score", True),
    ("p95_latency_ms", "P95 延迟", "ms", False),
    ("avg_total_tokens", "平均 Token 用量", "tokens", False),
)


def token_totals(done_rows: list[dict]) -> list[int]:
    totals = []
    for row in done_rows:
        usage = row["observation"].get("usage")
        if not isinstance(usage, dict):
            continue
        parts = (usage.get("prompt_tokens"), usage.get("completion_tokens"))
        if all(type(value) is int and value >= 0 for value in parts):
            totals.append(sum(parts))
    return totals


def compare(baseline: dict, treatment: dict) -> dict:
    if (baseline["mode"], treatment["mode"]) != ("vector_only", "hybrid_rerank"):
        raise ValueError("A must be vector_only and B must be hybrid_rerank")
    requested = baseline["requested_cases"]
    if requested != treatment["requested_cases"]:
        raise ValueError("reports must have the same requested case count")
    ids_a, ids_b = ([row["id"] for row in report["results"]] for report in (baseline, treatment))
    shorter, longer = sorted((ids_a, ids_b), key=len)
    if shorter != longer[:len(shorter)] or len(set(longer)) != len(longer) or len(longer) > requested:
        raise ValueError("reports must contain the same ordered cases, allowing an interrupted prefix")

    groups = {}
    measurements = []
    for group, report in zip(("a", "b"), (baseline, treatment)):
        rows = report["results"]
        summary = report["summary"]
        done = [row for row in rows if row["observation"]["status"] == "done"]
        totals = token_totals(done)
        groups[group] = {
            "mode": report["mode"],
            "requested_cases": requested,
            "attempted_cases": len(rows),
            "statuses": summary["statuses"],
            "scoring_error_cases": summary["scoring_error_cases"],
        }
        measurements.append(summary["scores"] | {
            "p95_latency_ms": {"mean": summary["p95_done_latency_ms"], "n": len(done)},
            "avg_total_tokens": {"mean": round(mean(totals), 2) if totals else None, "n": len(totals)},
        })

    metrics = {}
    for key, label, unit, higher in METRICS:
        a, b = (values.get(key, {"mean": None, "n": 0}) for values in measurements)
        a_value, b_value = a["mean"], b["mean"]
        improvement = None
        if a_value not in (None, 0) and b_value is not None:
            direction = 1 if higher else -1
            improvement = round(direction * (b_value - a_value) / abs(a_value) * 100, 2)
        metrics[key] = {
            "label": label, "unit": unit, "higher_is_better": higher,
            "a": {"value": a_value, "n": a["n"]},
            "b": {"value": b_value, "n": b["n"]},
            "relative_improvement_pct": improvement,
        }
    return {"groups": groups, "metrics": metrics}


def markdown(summary: dict) -> str:
    def format_sample(sample: dict) -> str:
        value = sample["value"]
        return f"{value:.4g}（{sample['n']}）" if value is not None else "—"

    lines = ["# 黄金评测集 A/B 对比", ""]
    for label, group in summary["groups"].items():
        statuses = "、".join(f"`{name}` {count}" for name, count in group["statuses"].items())
        lines.append(
            f"- {label.upper()} 组 `{group['mode']}` 尝试了 "
            f"{group['attempted_cases']}/{group['requested_cases']} 题（{statuses or '无结果'}），"
            f"{group['scoring_error_cases']} 题出现评分错误。"
        )
    lines += [
        "", "| 指标 | A 值（样本数） | B 值（样本数） | B 相对改善 |",
        "| --- | ---: | ---: | ---: |",
    ]
    for metric in summary["metrics"].values():
        improvement = metric["relative_improvement_pct"]
        delta = f"{improvement:+.2f}%" if improvement is not None else "—"
        label = metric["label"] + ("（ms）" if metric["unit"] == "ms" else "")
        lines.append(f"| {label} | {format_sample(metric['a'])} | {format_sample(metric['b'])} | {delta} |")
    lines += [
        "", "正值代表改善。质量以分数升高为改善，延迟和 Token 以减少为改善。",
        "缺测或 A 组为零时，相对改善留空。仅启用 Judge 时，三项 Ragas 指标留空。",
        "P95 和平均 Token 只统计正常完成的回答。Token 为网关上报的输入与输出之和。",
        "两组有效样本可能不同，解读均值时请同时查看样本数和运行状态。", "",
    ]
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("treatment", type=Path)
    parser.add_argument("--json", required=True, type=Path)
    parser.add_argument("--markdown", required=True, type=Path)
    args = parser.parse_args()
    try:
        if len({path.resolve() for path in vars(args).values()}) != 4:
            raise ValueError("input and output paths must be distinct")
        reports = [json.loads(path.read_text(encoding="utf-8")) for path in (args.baseline, args.treatment)]
        summary = compare(*reports)
        serialized = json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        table = markdown(summary)
        for path, content in ((args.json, serialized), (args.markdown, table)):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
    except (OSError, KeyError, TypeError, ValueError) as exc:
        parser.exit(2, f"{exc}\n")


if __name__ == "__main__":
    main()
