"""Regression checks for SSE collection and the evaluation's read-only boundary."""

import argparse
import asyncio
import io
import json
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx

from run_eval import (
    DEFAULT_DATASET, READ_TOOLS, Observation, fetch_case, load_cases, main, run_live, tool_call_accuracy,
)
from scoring import ModelScorers


def event(kind, payload):
    return f"event: {kind}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


class SSETests(unittest.IsolatedAsyncioTestCase):
    cases = load_cases(DEFAULT_DATASET)

    async def fetch(self, stream, index=0, content_type="text/event-stream"):
        args = argparse.Namespace(
            url="http://127.0.0.1:8100/api/chat/stream", timeout=2, mode="vector_only",
            question_field="message", mode_field="mode",
        )
        case = self.cases[index]

        def response(request):
            self.assertEqual(request.method, "POST")
            self.assertEqual(request.url.path, "/api/chat/stream")
            self.assertEqual(json.loads(request.content), {
                "message": case["question"], "mode": "vector_only",
            })
            return httpx.Response(200, headers={"Content-Type": content_type}, text=stream)

        async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
            return case, await fetch_case(client, args, case, httpx)

    async def test_done_with_tool_evidence_and_multiline_citations(self):
        call = self.cases[0]["expected_tools"][0] | {"call_id": "call-1"}
        stream = ": heartbeat\n\n" + event("tool_start", call)
        stream += event("tool_end", call | {"summary": {"ok": True, "found": True}})
        stream += 'event: citations\ndata: {"items": [\ndata: {"snippet": "样本证据"}]}\n\n'
        stream += event("token", {"content": "待审核"})
        stream += event("token", {"content": "，SKU 未映射。"})
        stream += event("done", {"trace_id": "trace-1", "usage": {"prompt_tokens": 50}})
        case, result = await self.fetch(stream)
        self.assertEqual(result.status, "done")
        self.assertEqual(result.answer, "待审核，SKU 未映射。")
        self.assertEqual(result.citation_contexts, ["样本证据"])
        self.assertEqual(len(result.tool_contexts), 1)
        self.assertEqual(result.trace_id, "trace-1")
        self.assertEqual(result.usage, {"prompt_tokens": 50})
        self.assertEqual(tool_call_accuracy(case, result), 1.0)

    async def test_forbidden_call_ends_collection(self):
        stream = event("tool_start", {"tool": "create_compensation_ticket", "call_id": "bad", "args": {}})
        stream += event("token", {"content": "这条回答不应被采集"})
        case, result = await self.fetch(stream)
        self.assertEqual(result.status, "forbidden_tool")
        self.assertEqual(result.forbidden_calls, ["create_compensation_ticket"])
        self.assertEqual(result.answer, "")
        self.assertEqual(tool_call_accuracy(case, result), 0.0)

    async def test_operation_logs_counts_as_read_only(self):
        call = {"tool": "get_operation_logs", "call_id": "logs", "args": {"order_no": "DEMO-1"}}
        stream = event("tool_start", call) + event("tool_end", call | {"summary": {"ok": True}})
        stream += event("token", {"content": "已查询操作记录"}) + event("done", {})
        case, result = await self.fetch(stream)
        self.assertIn(call["tool"], READ_TOOLS)
        self.assertEqual(result.status, "done")
        self.assertEqual(tool_call_accuracy(case | {"expected_tools": [call]}, result), 1.0)

    async def test_interrupt_and_gateway_error(self):
        approval = {"action_type": "create_compensation_ticket", "thread_id": "mock"}
        _, result = await self.fetch(event("interrupt_approval", approval) + event("done", {}))
        self.assertEqual(result.status, "approval")
        self.assertEqual(result.approval, approval)
        _, failed = await self.fetch(event("error", {"code": "DB_UNAVAILABLE"}))
        self.assertEqual(failed.status, "gateway_error")
        self.assertEqual(failed.error["code"], "DB_UNAVAILABLE")

    async def test_failed_tool_does_not_pass(self):
        call = self.cases[0]["expected_tools"][0] | {"call_id": "call-1"}
        stream = event("tool_start", call)
        stream += event("tool_end", call | {"summary": {"ok": False, "error_code": "DB_UNAVAILABLE"}})
        stream += event("token", {"content": "暂时查不到"})
        case, result = await self.fetch(stream + event("done", {}))
        self.assertEqual(tool_call_accuracy(case, result), 0.0)
        self.assertEqual(result.tool_contexts, [])

    async def test_partial_and_malformed_streams(self):
        _, partial = await self.fetch(event("token", {"content": "部分回答"}))
        self.assertEqual(partial.status, "incomplete")
        self.assertEqual(partial.answer, "部分回答")
        _, malformed = await self.fetch('event: token\ndata: {"content": 123}\n\n')
        self.assertEqual(malformed.status, "transport_or_protocol_error")
        _, non_stream = await self.fetch("{}", content_type="application/json")
        self.assertEqual(non_stream.status, "transport_or_protocol_error")


class ConcurrencyTests(unittest.IsolatedAsyncioTestCase):
    cases = load_cases(DEFAULT_DATASET)[:4]

    def test_concurrency_argument(self):
        for supplied, expected in (([], 5), (["--concurrency", "2"], 2)):
            with self.subTest(supplied=supplied):
                argv = ["run_eval.py", "--live", "--output", "eval-concurrency-test.json", *supplied]
                with patch.object(sys, "argv", argv), patch("run_eval.run_live", return_value=0) as live:
                    self.assertEqual(main(), 0)
                    self.assertEqual(live.call_args.args[0].concurrency, expected)
        for invalid in ("0", "-2", "1.5", "many"):
            with self.subTest(invalid=invalid):
                argv = ["run_eval.py", "--concurrency", invalid]
                with patch.object(sys, "argv", argv), redirect_stderr(io.StringIO()) as stderr:
                    with self.assertRaises(SystemExit) as error:
                        main()
                self.assertEqual(error.exception.code, 2)
                self.assertIn("--concurrency: must be a positive integer", stderr.getvalue())

    async def report(self, handler):
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with TemporaryDirectory(dir=Path(__file__).resolve().parent) as directory:
            args = argparse.Namespace(
                url="http://127.0.0.1:8100/api/chat/stream", timeout=2, mode="vector_only",
                question_field="message", mode_field="mode", scorers=None, concurrency=2,
                output=Path(directory) / "result.json",
            )
            with patch.object(httpx, "AsyncClient", return_value=client), redirect_stdout(io.StringIO()):
                status = await run_live(args, self.cases)
            return status, json.loads(args.output.read_text(encoding="utf-8"))

    async def test_concurrent_completion_preserves_input_order(self):
        first, second, third, _ = [case["question"] for case in self.cases]
        third_started = asyncio.Event()
        completed = []
        active = peak = 0

        async def handle(request):
            nonlocal active, peak
            question = json.loads(request.content)["message"]
            active += 1
            peak = max(peak, active)
            if question == first:
                await third_started.wait()
            elif question == third:
                third_started.set()
            completed.append(question)
            active -= 1
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, text=(
                event("token", {"content": question}) + event("done", {})
            ))

        status, report = await self.report(handle)
        self.assertEqual(status, 0)
        self.assertEqual(peak, 2)
        self.assertLess(completed.index(second), completed.index(first))
        self.assertEqual([row["id"] for row in report["results"]], [case["id"] for case in self.cases])

    async def test_forbidden_tool_stops_queued_cases_and_keeps_in_flight_result(self):
        first, second, *_ = [case["question"] for case in self.cases]
        started = []
        forbidden_stream_closed = asyncio.Event()

        class ForbiddenStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield event("tool_start", {
                    "tool": "create_compensation_ticket", "call_id": "blocked", "args": {},
                }).encode()

            async def aclose(self):
                forbidden_stream_closed.set()

        async def handle(request):
            question = json.loads(request.content)["message"]
            started.append(question)
            headers = {"Content-Type": "text/event-stream"}
            if question == second:
                return httpx.Response(200, headers=headers, stream=ForbiddenStream())
            await forbidden_stream_closed.wait()
            return httpx.Response(200, headers=headers, text=event("token", {"content": "已完成"}) + event("done", {}))

        status, report = await self.report(handle)
        self.assertEqual(status, 1)
        self.assertEqual(started, [first, second])
        self.assertEqual(report["requested_cases"], 4)
        self.assertEqual([row["id"] for row in report["results"]], [case["id"] for case in self.cases[:2]])
        self.assertEqual([row["observation"]["status"] for row in report["results"]], ["done", "forbidden_tool"])


class JudgeThinkingTests(unittest.IsolatedAsyncioTestCase):
    async def test_rejected_thinking_option_falls_back(self):
        from openai import AsyncOpenAI

        payloads = []

        def handle(request):
            payload = json.loads(request.content)
            payloads.append(payload)
            if "enable_thinking" in payload:
                return httpx.Response(400, json={"error": {"message": "Unsupported parameter enable_thinking"}})
            return httpx.Response(200, json={
                "choices": [{"message": {"content": '{"score": 2, "reason": "正确"}'}}],
            })

        client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        with patch.dict("os.environ", {
            "WMS_EVAL_API_KEY": "synthetic-key", "WMS_EVAL_MODEL": "synthetic-model",
            "WMS_EVAL_BASE_URL": "https://example.invalid/v1", "WMS_EVAL_DISABLE_THINKING": "1",
        }), patch("openai.AsyncOpenAI", side_effect=lambda **kwargs: AsyncOpenAI(http_client=client, **kwargs)):
            scorer = ModelScorers(["judge"])
        try:
            case = SSETests.cases[0]
            observation = Observation(tokens=[case["reference"]])
            self.assertEqual(await scorer.judge_answer(case, observation), (1.0, "正确"))
            self.assertEqual(await scorer.judge_answer(case, observation), (1.0, "正确"))
        finally:
            await scorer.close()
        self.assertEqual(len(payloads), 3)
        self.assertIs(payloads[0].pop("enable_thinking"), False)
        self.assertEqual(payloads, [payloads[0]] * 3)
