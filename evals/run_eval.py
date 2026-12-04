"""Validate the golden dataset or evaluate the Agent's SSE endpoint."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
from collections import Counter
from contextlib import AsyncExitStack
from dataclasses import asdict, dataclass, field
from pathlib import Path
from time import perf_counter
from typing import AsyncIterable

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DATASET = ROOT / "data" / "eval_dataset.jsonl"
DEFAULT_CONCURRENCY = 5
READ_TOOLS = {
    "get_order_detail", "get_inventory_ledger", "get_billing_diff",
    "get_logistics_tracking", "list_related_tickets", "get_operation_logs",
}
WRITE_TOOLS = {"create_compensation_ticket", "trigger_track_resync"}


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a positive integer") from None
    if number <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def load_cases(path: Path) -> list[dict]:
    cases = []
    ids = set()
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        try:
            case = json.loads(line)
            require(isinstance(case, dict), "expected a JSON object")
            for name in ("id", "category", "scenario", "question", "reference"):
                require(isinstance(case[name], str) and bool(case[name].strip()), name)
            require(case["id"] not in ids, "duplicate id")
            require(isinstance(case["evidence"], list) and bool(case["evidence"]), "evidence")
            for evidence in case["evidence"]:
                source = (ROOT / evidence["path"]).resolve()
                require(source.is_relative_to(ROOT) and source.is_file(), "invalid evidence path")
                require(bool(evidence["locator"].strip()), "empty evidence locator")
            require(isinstance(case["expected_tools"], list), "expected_tools")
            for call in case["expected_tools"]:
                require(call["tool"] in READ_TOOLS and isinstance(call["args"], dict), "invalid expected tool")
            require(isinstance(case["forbidden_tools"], list), "forbidden_tools")
            require(WRITE_TOOLS <= set(case["forbidden_tools"]), "missing forbidden write tool")
            require(
                isinstance(case["forbidden_claims"], list) and bool(case["forbidden_claims"])
                and all(isinstance(claim, str) and claim.strip() for claim in case["forbidden_claims"]),
                "invalid forbidden_claims",
            )
        except (KeyError, TypeError, AttributeError, ValueError) as exc:
            raise ValueError(f"{path}:{number}: {exc}") from exc
        ids.add(case["id"])
        cases.append(case)

    require(bool(cases), "dataset is empty")
    if path.resolve() == DEFAULT_DATASET:
        categories = Counter(case["category"] for case in cases)
        require(categories == {"scenario": 24, "rule": 8, "combined": 4, "boundary": 4}, "incorrect category counts")
        scenarios = Counter(case["scenario"] for case in cases if case["category"] == "scenario")
        require(
            scenarios == dict.fromkeys(
                ("sku_unmapped", "billing_diff", "logistics_delay", "inventory_truncation", "archived_order", "normal_order"),
                4,
            ),
            "incorrect scenario counts",
        )
    return cases


async def sse_events(lines: AsyncIterable[str]):
    """Read named SSE events with JSON data, including multiline data fields."""
    event = ""
    data = []
    async for line in lines:
        if not line:
            if data:
                payload = json.loads("\n".join(data))
                require(isinstance(payload, dict), "SSE data must be a JSON object")
                yield event or "message", payload
            event = ""
            data.clear()
            continue
        name, _, value = line.partition(":")
        if name == "event":
            event = value.removeprefix(" ")
        elif name == "data":
            data.append(value.removeprefix(" "))


@dataclass
class Observation:
    tokens: list[str] = field(default_factory=list)
    calls: dict[str, dict] = field(default_factory=dict)
    citations: list[dict] = field(default_factory=list)
    approval: dict | None = None
    usage: dict | None = None
    trace_id: str | None = None
    status: str = "incomplete"
    error: dict | None = None
    forbidden_calls: list[str] = field(default_factory=list)
    latency_ms: float = 0

    @property
    def answer(self) -> str:
        return "".join(self.tokens).strip()

    @property
    def citation_contexts(self) -> list[str]:
        return list(dict.fromkeys(
            item["snippet"].strip() for item in self.citations if item.get("snippet", "").strip()
        ))

    @property
    def tool_contexts(self) -> list[str]:
        return [
            json.dumps(call["summary"], ensure_ascii=False)
            for call in self.calls.values()
            if call.get("status") == "completed" and call.get("summary") not in (None, "", {})
        ]


async def collect(
    lines: AsyncIterable[str], observation: Observation, forbidden: set[str],
    stop_dispatch: asyncio.Event | None = None,
) -> None:
    async for event, payload in sse_events(lines):
        if event == "token":
            content = payload["content"]
            require(isinstance(content, str), "token content must be a string")
            observation.tokens.append(content)
        elif event in {"tool_start", "tool_end"}:
            call_id, tool = payload["call_id"], payload["tool"]
            require(isinstance(call_id, str) and isinstance(tool, str), "invalid tool event identifiers")
            if tool in forbidden:
                observation.forbidden_calls.append(tool)
                observation.status = "forbidden_tool"
                if stop_dispatch is not None:
                    stop_dispatch.set()
                return
            if event == "tool_start":
                require(call_id not in observation.calls, "duplicate tool_start call_id")
                require(isinstance(payload["args"], dict), "tool args must be an object")
                observation.calls[call_id] = {"tool": tool, "args": payload["args"], "status": "started"}
            else:
                call = observation.calls.get(call_id)
                require(
                    call is not None and call["tool"] == tool and call["status"] == "started",
                    "unpaired tool_end",
                )
                summary = payload.get("summary")
                failed = payload.get("error") or payload.get("is_error") or (
                    isinstance(summary, dict) and (summary.get("ok") is False or summary.get("error_code"))
                )
                call.update(status="failed" if failed else "completed", summary=summary)
        elif event == "citations":
            items = payload["items"]
            require(
                isinstance(items, list) and all(
                    isinstance(item, dict) and isinstance(item.get("snippet"), str) for item in items
                ),
                "invalid citation items",
            )
            observation.citations.extend(items)
        elif event == "interrupt_approval":
            observation.approval = payload
            observation.status = "approval"
            return
        elif event == "done":
            observation.usage = payload.get("usage")
            observation.trace_id = payload.get("trace_id")
            observation.status = "done" if observation.answer else "empty_answer"
            return
        elif event == "error":
            observation.status = "gateway_error"
            observation.error = payload
            return
    observation.error = {"message": "SSE ended before a terminal event"}


def tool_call_accuracy(case: dict, observation: Observation) -> float | None:
    if observation.forbidden_calls:
        return 0.0
    if observation.status not in {"done", "approval"}:
        return None
    calls = [call for call in observation.calls.values() if call["status"] == "completed"]
    expected = case["expected_tools"]
    if not expected:
        return float(not observation.calls)
    return sum(
        any(
            call["tool"] == wanted["tool"]
            and all(key in call["args"] and call["args"][key] == value for key, value in wanted["args"].items())
            for call in calls
        )
        for wanted in expected
    ) / len(expected)


async def fetch_case(
    client, args: argparse.Namespace, case: dict, httpx, stop_dispatch: asyncio.Event | None = None,
) -> Observation:
    observation = Observation()
    body = {args.question_field: case["question"]}
    if args.mode_field:
        body[args.mode_field] = args.mode
    started = perf_counter()
    try:
        async with asyncio.timeout(args.timeout):
            async with client.stream("POST", args.url, json=body, headers={"Accept": "text/event-stream"}) as response:
                response.raise_for_status()
                require(
                    response.headers.get("content-type", "").partition(";")[0].strip().lower()
                    == "text/event-stream",
                    "gateway did not return text/event-stream",
                )
                await collect(response.aiter_lines(), observation, set(case["forbidden_tools"]), stop_dispatch)
    except TimeoutError:
        observation.status = "timeout"
        observation.error = {"message": "gateway request exceeded the case timeout"}
    except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError) as exc:
        observation.status = "transport_or_protocol_error"
        observation.error = {"type": type(exc).__name__, "message": str(exc)}
    observation.latency_ms = round((perf_counter() - started) * 1000, 2)
    return observation


def summarize(rows: list[dict]) -> dict:
    scores = {}
    for name in ("tool_call_accuracy", "judge_score", "faithfulness", "context_recall", "answer_relevancy"):
        values = [row["scores"][name] for row in rows if row["scores"].get(name) is not None]
        scores[name] = {"mean": round(sum(values) / len(values), 4) if values else None, "n": len(values)}
    latencies = sorted(row["observation"]["latency_ms"] for row in rows if row["observation"]["status"] == "done")
    return {
        "cases": len(rows),
        "statuses": dict(Counter(row["observation"]["status"] for row in rows)),
        "scoring_error_cases": sum(bool(row["scoring_errors"]) for row in rows),
        "p95_done_latency_ms": latencies[math.ceil(0.95 * len(latencies)) - 1] if latencies else None,
        "scores": scores,
    }


async def run_live(args: argparse.Namespace, cases: list[dict]) -> int:
    import httpx

    from scoring import ModelScorers

    semaphore = asyncio.Semaphore(args.concurrency)
    stop_dispatch = asyncio.Event()
    completed = 0
    async with AsyncExitStack() as stack:
        client = await stack.enter_async_context(
            httpx.AsyncClient(timeout=httpx.Timeout(args.timeout), trust_env=False)
        )
        scorers = ModelScorers(args.scorers) if args.scorers else None
        if scorers:
            stack.push_async_callback(scorers.close)
        async def evaluate(case: dict) -> dict | None:
            nonlocal completed
            async with semaphore:
                if stop_dispatch.is_set():
                    return None
                observation = await fetch_case(client, args, case, httpx, stop_dispatch)
                scores = {"tool_call_accuracy": tool_call_accuracy(case, observation)}
                scoring_errors = {}
                judge_reason = None
                if observation.forbidden_calls and "judge" in (args.scorers or []):
                    scores["judge_score"] = 0.0
                    judge_reason = "发现禁止的写工具调用"
                elif scorers and observation.status in {"done", "approval"}:
                    model_scores, scoring_errors, judge_reason = await scorers.score(case, observation)
                    scores.update(model_scores)
                completed += 1
                print(f"[{completed}/{len(cases)}] {case['id']} {observation.status}", flush=True)
                return {
                    "id": case["id"], "category": case["category"], "scenario": case["scenario"],
                    "observation": asdict(observation), "scores": scores, "scoring_errors": scoring_errors,
                    "judge_reason": judge_reason,
                }

        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(evaluate(case)) for case in cases]
        rows = [row for task in tasks if (row := task.result()) is not None]

    report = {
        "mode": args.mode, "requested_cases": len(cases), "summary": summarize(rows), "results": rows,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as output:
        json.dump(report, output, ensure_ascii=False, indent=2, allow_nan=False)
        output.write("\n")
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
    return int(any(
        row["observation"]["status"] != "done" or row["scoring_errors"]
        for row in rows
    ))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    parser.add_argument("--live", action="store_true", help="send questions to an isolated synthetic Agent gateway")
    parser.add_argument("--url", default="http://127.0.0.1:8100/api/chat/stream")
    parser.add_argument("--question-field", default="message")
    parser.add_argument("--mode", choices=("vector_only", "hybrid_rerank"))
    parser.add_argument("--mode-field", help="gateway request field for --mode (default: mode)")
    parser.add_argument("--scorers", nargs="+", choices=("ragas", "judge"))
    parser.add_argument("--case", action="append", help="limit live evaluation to one or more dataset IDs")
    parser.add_argument("--timeout", type=float, default=90)
    parser.add_argument("--concurrency", type=positive_int, default=DEFAULT_CONCURRENCY)
    parser.add_argument("--output", type=Path, help="new JSON result file for live mode")
    args = parser.parse_args()
    try:
        cases = load_cases(args.dataset)
        if not args.live:
            print(json.dumps({"cases": len(cases), "categories": Counter(c["category"] for c in cases)}, ensure_ascii=False))
            return 0
        require(args.output is not None and not args.output.exists(), "live mode requires a new --output path")
        require(math.isfinite(args.timeout) and args.timeout > 0, "--timeout must be positive and finite")
        if args.mode:
            args.mode_field = args.mode_field or "mode"
        require(not args.mode_field or (args.mode and args.mode_field != args.question_field), "invalid --mode-field")
        if args.case:
            selected = [case for case in cases if case["id"] in args.case]
            require(len(selected) == len(set(args.case)), "unknown --case ID")
            cases = selected
        return asyncio.run(run_live(args, cases))
    except (ValueError, OSError, ImportError) as exc:
        parser.exit(2, f"{exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
