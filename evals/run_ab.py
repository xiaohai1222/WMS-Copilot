"""Run both full evaluation groups using the repository's local .env."""

import argparse
import asyncio
import os
import subprocess
import sys
from importlib.util import find_spec

import httpx
from dotenv import dotenv_values

from run_eval import DEFAULT_CONCURRENCY, DEFAULT_DATASET, ROOT, Observation, load_cases, positive_int
from scoring import ModelScorers

REPORTS = ROOT / "evals" / "reports"
GATEWAY = "http://127.0.0.1:8100"
ENV_MAPPING = {
    "LLM_API_KEY": "WMS_EVAL_API_KEY",
    "LLM_BASE_URL": "WMS_EVAL_BASE_URL",
    "LLM_MODEL": "WMS_EVAL_MODEL",
    "EMBEDDING_API_KEY": "WMS_EVAL_EMBEDDING_API_KEY",
    "EMBEDDING_BASE_URL": "WMS_EVAL_EMBEDDING_BASE_URL",
    "EMBEDDING_MODEL": "WMS_EVAL_EMBEDDING_MODEL",
}


async def check_judge() -> None:
    case = load_cases(DEFAULT_DATASET)[0]
    scorer = ModelScorers(["judge"])
    try:
        await scorer.judge_answer(case, Observation(tokens=[case["reference"]]))
    finally:
        await scorer.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scorers", nargs="+", choices=("judge", "ragas"))
    parser.add_argument("--concurrency", type=positive_int, default=DEFAULT_CONCURRENCY)
    args = parser.parse_args()
    scorers = args.scorers or (["judge", "ragas"] if find_spec("ragas") else ["judge"])
    modes = ("vector_only", "hybrid_rerank")
    reports = [REPORTS / f"ab_{mode}.json" for mode in modes]
    if any(path.exists() for path in reports):
        parser.exit(2, "Archive existing A/B raw reports before running again.\n")

    config = dotenv_values(ROOT / ".env")
    for source, target in ENV_MAPPING.items():
        if config.get(source):
            os.environ[target] = config[source]
    if not os.environ.get("WMS_EVAL_API_KEY") or not os.environ.get("WMS_EVAL_MODEL"):
        parser.exit(2, "Missing Judge API key or model configuration.\n")

    try:
        response = httpx.get(f"{GATEWAY}/api/health", timeout=5, trust_env=False)
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        parser.exit(2, f"Gateway health probe returned HTTP {exc.response.status_code}.\n")
    except OSError as exc:
        parser.exit(2, f"Gateway health probe failed: {type(exc).__name__} ({exc.winerror if hasattr(exc, 'winerror') else exc.errno}).\n")
    except httpx.RequestError as exc:
        # Include only the Windows socket error code, never credentials or request data.
        cause = exc
        while cause.__cause__ is not None:
            cause = cause.__cause__
        code = getattr(cause, "winerror", None) or getattr(cause, "errno", None)
        parser.exit(2, f"Gateway health probe failed: {type(exc).__name__}, socket error {code}.\n")

    if "judge" in scorers:
        try:
            asyncio.run(check_judge())
        except Exception as exc:
            parser.exit(2, f"Judge probe failed: {type(exc).__name__}, HTTP {getattr(exc, 'status_code', None)}.\n")

    print(f"Evaluating with {', '.join(scorers)}", flush=True)
    status = 0
    for mode, report in zip(modes, reports):
        if status:
            print(f"Previous group exited {status}. Check {reports[0].name} for details.", flush=True)
        code = subprocess.call([
            sys.executable, "-B", str(ROOT / "evals" / "run_eval.py"), "--live",
            "--url", f"{GATEWAY}/api/chat/stream", "--mode", mode, "--mode-field", "mode",
            "--scorers", *scorers, "--output", str(report), "--concurrency", str(args.concurrency),
        ], cwd=ROOT)
        if not report.is_file():
            return code or 2
        status = max(status, code)

    code = subprocess.call([
        sys.executable, "-B", str(ROOT / "evals" / "compare_ab.py"), *(str(path) for path in reports),
        "--json", str(REPORTS / "ab_summary.json"),
        "--markdown", str(ROOT / "docs" / "review_eval_ab.md"),
    ], cwd=ROOT)
    return max(status, code)


if __name__ == "__main__":
    raise SystemExit(main())
