"""Phase 4 验收测试：Langfuse v2 嵌套 Span 实测 + LLM 超时/异常优雅降级 + 结构化 JSON 日志。"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from typing import Any

import httpx
import pytest

from wms_agent.api.app import create_app
from wms_agent.config import settings
from wms_agent.graph import nodes as graph_nodes
from wms_agent.observability import (
    StructuredJsonFormatter,
    bind_log_context,
    langfuse_tracker,
    reset_log_context,
)


def _parse_sse_text(raw_text: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    event_name = ""
    data_lines: list[str] = []
    for line in raw_text.splitlines():
        if not line:
            if data_lines:
                events.append((event_name or "message", json.loads("\n".join(data_lines))))
            event_name = ""
            data_lines.clear()
            continue
        k, _, v = line.partition(":")
        if k == "event":
            event_name = v.removeprefix(" ")
        elif k == "data":
            data_lines.append(v.removeprefix(" "))
    return events


def test_structured_json_formatter_and_redaction() -> None:
    """验证结构化 JSON 日志格式合法、自动注入上下文，且敏感字段自动脱敏。"""
    formatter = StructuredJsonFormatter()
    token = bind_log_context(thread_id="thread-json-01", trace_id="trace-json-01")
    try:
        record = logging.LogRecord(
            name="wms_agent.test",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="chat.stream.start",
            args=(),
            exc_info=None,
        )
        record.structured_fields = {
            "event": "chat.stream.start",
            "api_key": "sk-super-secret-value",
            "nested": {"secret_token": "tok-123", "safe": "ok"},
            "duration_ms": 42,
        }
        line = formatter.format(record)
        parsed = json.loads(line)
        assert parsed["level"] == "INFO"
        assert parsed["thread_id"] == "thread-json-01"
        assert parsed["trace_id"] == "trace-json-01"
        assert parsed["event"] == "chat.stream.start"
        assert parsed["duration_ms"] == 42
        assert parsed["api_key"] == "***REDACTED***"
        assert parsed["nested"]["secret_token"] == "***REDACTED***"
        assert parsed["nested"]["safe"] == "ok"
    finally:
        reset_log_context(token)


@pytest.mark.asyncio
async def test_synthesize_llm_timeout_graceful_degradation(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证上游 LLM 汇总超时时，synthesize_node 优雅降级输出结构化事实而非抛异常崩流。"""

    class _TimeoutLLM:
        async def astream(self, *_args: Any, **_kwargs: Any):
            raise TimeoutError("simulated upstream llm timeout")
            yield  # pragma: no cover

    monkeypatch.setattr(graph_nodes, "_build_llm", lambda **_kw: _TimeoutLLM())

    result = await graph_nodes.synthesize_node(
        {
            "thread_id": "thread-degrade-01",
            "user_role": "developer",  # 运营视角降级为重试提示；结构化事实降级仅面向内部角色
            "user_query": "排查 CB202611200002 账单差异",
            "route_intent": "ops_diagnose",
            "wants_ticket_action": False,
            "order_context": {
                "get_billing_diff": {"ok": True, "net_diff": "1.50", "has_anomaly": True}
            },
            "citations": [
                {
                    "index": 1,
                    "chunk_id": "chunk-1",
                    "doc_title": "计费SOP",
                    "section": "净差额调账",
                    "snippet": "多扣与漏扣并存时合并净差额调账。",
                    "highlight": "多扣与漏扣并存时合并净差额调账。",
                }
            ],
            "messages": [],
        }
    )

    answer = result["final_answer"]
    assert "结构化事实降级输出" in answer
    assert "LLM_TIMEOUT" in answer
    assert "1.50" in answer
    assert "[1]" in answer


@pytest.mark.asyncio
async def test_gateway_request_timeout_emits_standard_sse_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证网关整体请求超时时发送标准 SSE REQUEST_TIMEOUT 事件而不悬挂连接。"""

    class _SlowGraph:
        async def astream(self, *_args: Any, **_kwargs: Any):
            await asyncio.sleep(1.5)
            yield ("custom", {"event": "token", "data": {"content": "late"}})

        async def aget_state(self, *_args: Any, **_kwargs: Any):
            return None

    import wms_agent.api.app as api_app

    monkeypatch.setattr(api_app, "get_compiled_graph", lambda: _SlowGraph())
    monkeypatch.setattr(settings, "request_timeout_seconds", 0.2)

    app = create_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.post(
            "/api/chat/stream",
            json={"message": "测试超时保护"},
        )
        assert resp.status_code == 200
        events = _parse_sse_text(resp.text)
        err_events = [data for name, data in events if name == "error"]
        assert len(err_events) == 1
        assert err_events[0]["code"] == "REQUEST_TIMEOUT"


@pytest.mark.asyncio
async def test_langfuse_v2_live_trace_and_nested_spans() -> None:
    """联调实测：向本地 Langfuse v2 上报完整嵌套 Span 树并通过 Public API 查回核验。"""
    health = langfuse_tracker.check_health()
    assert health.get("enabled") is True, f"Langfuse 未启用: {health}"
    assert health.get("auth_ok") is True, f"Langfuse 认证失败: {health}"

    app = create_app()
    thread_id = f"thread-lf-{uuid.uuid4().hex[:8]}"
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver", timeout=90.0) as client:
        # 1. 核验 /api/health 返回 langfuse 状态
        health_resp = await client.get("/api/health")
        assert health_resp.status_code == 200
        health_body = health_resp.json()
        assert health_body["langfuse"]["enabled"] is True
        assert health_body["langfuse"]["auth_ok"] is True

        # 2. 跑一轮纯规则问答，拿到真实 trace_id
        stream_resp = await client.post(
            "/api/chat/stream",
            json={
                "thread_id": thread_id,
                "message": "包材费重复扣费和 MES 贴标加工费漏扣同时发生时怎么调账？",
                "mode": "hybrid_rerank",
            },
        )
        assert stream_resp.status_code == 200
        events = _parse_sse_text(stream_resp.text)
        done_events = [data for name, data in events if name == "done"]
        assert len(done_events) == 1, f"未收到 done 事件: {events}"
        trace_id = done_events[0]["trace_id"]
        assert trace_id.startswith("trace-")

    # 3. 轮询本地 Langfuse v2 Public API 核验 Trace 与嵌套 Observations 已落盘
    lf_host = settings.langfuse_host.strip().rstrip("/")
    auth = (settings.langfuse_public_key.strip(), settings.langfuse_secret_key.strip())
    trace_data: dict[str, Any] | None = None
    for _ in range(12):
        r = httpx.get(
            f"{lf_host}/api/public/traces/{trace_id}",
            auth=auth,
            timeout=5.0,
            trust_env=False,
        )
        if r.status_code == 200:
            candidate = r.json()
            if candidate.get("observations"):
                trace_data = candidate
                break
        time.sleep(0.5)

    assert trace_data is not None, f"未在本地 Langfuse ({lf_host}) 查到 trace_id={trace_id} 及嵌套 Span"
    assert trace_data["id"] == trace_id
    assert trace_data.get("sessionId") == thread_id
    observations = trace_data.get("observations") or []
    assert len(observations) >= 2, f"期望至少包含嵌套节点/LLM Observation，实际仅 {len(observations)}"
    gen_obs = [obs for obs in observations if obs.get("type") == "GENERATION"]
    assert len(gen_obs) >= 1, f"期望包含 LLM GENERATION 记录，实际类型: {[o.get('type') for o in observations]}"
