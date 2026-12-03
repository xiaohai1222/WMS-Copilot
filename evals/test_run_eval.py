"""Regression checks for SSE collection and the evaluation's read-only boundary."""

import argparse
import json
import unittest

import httpx

from run_eval import DEFAULT_DATASET, fetch_case, load_cases, tool_call_accuracy


def event(kind, payload):
    return f"event: {kind}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


class SSETests(unittest.IsolatedAsyncioTestCase):
    cases = load_cases(DEFAULT_DATASET)

    async def fetch(self, stream, index=0, content_type="text/event-stream"):
        args = argparse.Namespace(
            url="http://127.0.0.1:8100/api/chat/stream", timeout=2, mode="vector_only",
            question_field="message", mode_field="retrieval_mode",
        )
        case = self.cases[index]

        def response(request):
            self.assertEqual(request.method, "POST")
            self.assertEqual(request.url.path, "/api/chat/stream")
            self.assertEqual(json.loads(request.content), {
                "message": case["question"], "retrieval_mode": "vector_only",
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
