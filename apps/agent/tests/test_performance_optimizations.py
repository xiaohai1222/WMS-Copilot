"""后端业务问答性能优化单测：MCP 连接池与代理绕过、多工具并发、Hybrid RAG 并行召回/TTL 缓存/预热合并。"""

from __future__ import annotations

import asyncio
from time import perf_counter
from typing import Any

import pytest
from langchain_core.messages import AIMessage, ToolMessage

from wms_agent.config import settings
from wms_agent.graph import nodes as graph_nodes
from wms_agent.mcp_client import MCPToolsetClient
from wms_agent.rag.clients import RerankItem
from wms_agent.rag.retriever import HybridRetriever


@pytest.mark.asyncio
async def test_mcp_client_trust_env_false_pooling_and_low_latency() -> None:
    """验证 MCP 客户端禁用系统代理、复用 HTTP 连接池，且本地调用 get_billing_diff 低于 200ms。"""
    client = MCPToolsetClient()
    try:
        hc1 = client._get_http_client()
        hc2 = client._get_http_client()
        assert hc1 is hc2, "同一事件循环下应复用同一个 httpx.AsyncClient 连接池"
        assert hc1._trust_env is False, "本地 MCP 客户端必须禁用系统代理 (trust_env=False)"

        health = await client.check_health()
        assert health.get("ok") is True, f"本地 MCP Server 8101 未健康在线: {health}"

        # 预热一次连接后连续实测，验证单次工具调用在毫秒级（<200ms）
        res1, dur1 = await client.call_tool(
            "get_billing_diff", {"order_no": "CB202611200002"}, allow_write=False
        )
        res2, dur2 = await client.call_tool(
            "get_billing_diff", {"order_no": "CB202611200002"}, allow_write=False
        )
        assert res1.get("ok") is True
        assert res2.get("ok") is True
        assert dur1 < 200, f"首次绕代理调用 get_billing_diff 耗时过高: {dur1}ms"
        assert dur2 < 200, f"复用连接池调用 get_billing_diff 耗时过高: {dur2}ms"
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_diagnose_agent_node_concurrent_tool_calls_preserves_order_and_sse_pairs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证单轮多 tool_calls 通过 asyncio.gather 并发执行，且 SSE 配对、ToolMessage 顺序与异常隔离完整保持。"""
    emitted: list[tuple[str, dict[str, Any]]] = []
    seen_convos: list[list[Any]] = []
    call_idx = 0

    class _FakeLLM:
        def bind_tools(self, _schemas: Any) -> "_FakeLLM":
            return self

        async def ainvoke(self, convo: list[Any], **_kwargs: Any) -> AIMessage:
            nonlocal call_idx
            call_idx += 1
            seen_convos.append(list(convo))
            if call_idx == 1:
                return AIMessage(
                    content="",
                    tool_calls=[
                        {"id": "call_1", "name": "get_order_detail", "args": {"order_no": "CB202611200002"}},
                        {"id": "call_2", "name": "get_billing_diff", "args": {"order_no": "CB202611200002"}},
                        {"id": "call_3", "name": "get_operation_logs", "args": {"order_no": "CB202611200002"}},
                    ],
                )
            return AIMessage(content="DONE")

    async def _fake_list_schemas() -> list[dict[str, Any]]:
        return []

    async def _fake_call_tool(
        tool_name: str, args: dict[str, Any], *, allow_write: bool = False
    ) -> tuple[dict[str, Any], int]:
        assert allow_write is False
        # 故意让第一个工具比第二个慢，验证仍按原顺序输出 tool_end 与 ToolMessage
        if tool_name == "get_order_detail":
            await asyncio.sleep(0.14)
            return {"ok": True, "tool": tool_name, "args": args}, 140
        if tool_name == "get_billing_diff":
            await asyncio.sleep(0.08)
            return {"ok": True, "tool": tool_name, "has_anomaly": True}, 80
        await asyncio.sleep(0.10)
        raise RuntimeError("simulated transient mcp error")

    monkeypatch.setattr(graph_nodes, "_emit", lambda ev, dt: emitted.append((ev, dt)))
    monkeypatch.setattr(graph_nodes, "_build_llm", lambda **_kw: _FakeLLM())
    monkeypatch.setattr(graph_nodes.mcp_client, "list_read_only_tool_schemas", _fake_list_schemas)
    monkeypatch.setattr(graph_nodes.mcp_client, "call_tool", _fake_call_tool)
    monkeypatch.setattr(settings, "rag_prefetch_enabled", False)

    t0 = perf_counter()
    result = await graph_nodes.diagnose_agent_node(
        {
            "user_query": "排查 CB202611200002",
            "retrieval_mode": "hybrid_rerank",
            "needs_rag": False,
            "allowed_tenants": [],
            "order_context": {},
        }
    )
    elapsed = perf_counter() - t0

    # 3 个工具睡眠之和为 0.32s，并发执行应明显小于串行时间
    assert elapsed < 0.28, f"多工具未并发执行，耗时 {elapsed:.3f}s"

    starts = [dt for ev, dt in emitted if ev == "tool_start"]
    ends = [dt for ev, dt in emitted if ev == "tool_end"]
    assert [s["call_id"] for s in starts] == ["call_1", "call_2", "call_3"]
    assert [e["call_id"] for e in ends] == ["call_1", "call_2", "call_3"]
    assert [t["call_id"] for t in result["tool_traces"]] == ["call_1", "call_2", "call_3"]

    # 校验单个工具异常被隔离，不影响另外两个并发工具成功返回
    assert result["order_context"]["get_order_detail"]["ok"] is True
    assert result["order_context"]["get_billing_diff"]["ok"] is True
    assert result["order_context"]["get_operation_logs"]["ok"] is False
    assert result["order_context"]["get_operation_logs"]["error_code"] == "TOOL_EXECUTION_ERROR"

    # 校验发给第 2 轮 LLM 的 ToolMessage 顺序与 tool_calls 严格一致
    assert len(seen_convos) == 2
    tool_msgs = [m for m in seen_convos[1] if isinstance(m, ToolMessage)]
    assert [m.tool_call_id for m in tool_msgs] == ["call_1", "call_2", "call_3"]


def _make_stub_row(uid: str, section: str, score_key: str, score: float) -> dict[str, Any]:
    return {
        "chunk_uid": uid,
        "document_id": 1,
        "doc_key": "02_billing_packaging_mes_sop",
        "doc_title": "包材与加工费计费 SOP",
        "section_title": section,
        "category": "billing",
        "parent_content": f"父段落-{section}",
        "child_content": f"子段落-{section}",
        "char_start": 0,
        "char_end": 10,
        score_key: score,
    }


@pytest.mark.asyncio
async def test_hybrid_retriever_parallel_recall_and_ttl_lru_cache() -> None:
    """验证 HybridRetriever 双路并行召回、TTL 内存缓存命中、LRU 淘汰与 clear_cache 隔离。"""
    vec_calls = 0
    bm25_calls = 0
    rerank_calls = 0

    class _StubReranker:
        async def rerank(
            self, query: str, documents: list[str], top_n: int = 5
        ) -> tuple[list[RerankItem], bool]:
            nonlocal rerank_calls
            rerank_calls += 1
            return [RerankItem(index=i, score=1.0 - i * 0.1) for i in range(min(top_n, len(documents)))], True

    retr = HybridRetriever(
        reranker=_StubReranker(),  # type: ignore[arg-type]
        cache_ttl_seconds=0.15,
        cache_max_size=2,
    )

    async def _stub_vec(query: str, top_k: int, category: str | None = None) -> list[dict[str, Any]]:
        nonlocal vec_calls
        vec_calls += 1
        await asyncio.sleep(0.08)
        return [_make_stub_row(f"v-{query[:4]}", "净差额调账", "vector_score", 0.91)]

    async def _stub_bm25(query: str, top_k: int, category: str | None = None) -> list[dict[str, Any]]:
        nonlocal bm25_calls
        bm25_calls += 1
        await asyncio.sleep(0.08)
        return [_make_stub_row(f"b-{query[:4]}", "包材费例外", "bm25_score", 5.2)]

    retr._search_vector = _stub_vec  # type: ignore[method-assign]
    retr._search_bm25 = _stub_bm25  # type: ignore[method-assign]

    try:
        # 1. 并行召回耗时应显著小于 0.16s（两路各 0.08s 串行之和）
        t0 = perf_counter()
        first = await retr.search("  包材费  重复扣  ", mode="hybrid_rerank", top_n=2)
        elapsed = perf_counter() - t0
        assert len(first) == 2
        assert elapsed < 0.14, f"pgvector 与 BM25 应并行执行，实际耗时 {elapsed:.3f}s"
        assert (vec_calls, bm25_calls, rerank_calls) == (1, 1, 1)

        # 2. 相同查询（不同空格/大小写）应命中 TTL 缓存，0 次重复打底层 API
        second = await retr.search("包材费 重复扣", mode="hybrid_rerank", top_n=2)
        assert [c.chunk_uid for c in second] == [c.chunk_uid for c in first]
        assert (vec_calls, bm25_calls, rerank_calls) == (1, 1, 1)
        assert retr.cache_hits == 1

        # 3. 不同 mode / top_n 隔离，触发新的检索并测试 max_size=2 的 LRU 淘汰
        await retr.search("查询B", mode="hybrid_rerank", top_n=2)
        await retr.search("查询C", mode="hybrid", top_n=2)
        assert len(retr._search_cache) == 2

        # 4. clear_cache() 彻底清空缓存
        retr.clear_cache()
        assert len(retr._search_cache) == 0
        await retr.search("查询C", mode="hybrid", top_n=2)
        assert vec_calls == 4

        # 5. TTL 过期后自动重新检索
        await asyncio.sleep(0.18)
        await retr.search("查询C", mode="hybrid", top_n=2)
        assert vec_calls == 5
    finally:
        await retr.aclose()


@pytest.mark.asyncio
async def test_hybrid_retriever_prefetch_singleflight_dedup() -> None:
    """验证 prefetch() 预热任务与紧随其后的 search() 通过 singleflight 合并，仅执行 1 次底层检索。"""
    vec_calls = 0

    class _StubReranker:
        async def rerank(
            self, query: str, documents: list[str], top_n: int = 5
        ) -> tuple[list[RerankItem], bool]:
            return [RerankItem(index=i, score=0.9) for i in range(min(top_n, len(documents)))], True

    retr = HybridRetriever(
        reranker=_StubReranker(),  # type: ignore[arg-type]
        cache_ttl_seconds=60.0,
        cache_max_size=16,
    )

    async def _stub_vec(query: str, top_k: int, category: str | None = None) -> list[dict[str, Any]]:
        nonlocal vec_calls
        vec_calls += 1
        await asyncio.sleep(0.10)
        return [_make_stub_row("sf-1", "净差额调账", "vector_score", 0.95)]

    async def _stub_bm25(query: str, top_k: int, category: str | None = None) -> list[dict[str, Any]]:
        await asyncio.sleep(0.02)
        return []

    retr._search_vector = _stub_vec  # type: ignore[method-assign]
    retr._search_bm25 = _stub_bm25  # type: ignore[method-assign]

    try:
        key = retr.prefetch("包材费重复扣与贴标漏扣", mode="hybrid_rerank", top_n=4)
        assert key is not None
        # 模拟第 2 轮 LLM 同时耗时 0.05s 后进入 rag_node
        await asyncio.sleep(0.05)
        t0 = perf_counter()
        chunks = await retr.search("包材费重复扣与贴标漏扣", mode="hybrid_rerank", top_n=4)
        wait_after_prefetch = perf_counter() - t0

        assert len(chunks) == 1
        assert chunks[0].chunk_uid == "sf-1"
        assert vec_calls == 1, "prefetch 与 search 必须合并为单次底层检索"
        assert wait_after_prefetch < 0.09, f"应复用进行中的预热任务剩余时间，实际等待 {wait_after_prefetch:.3f}s"
    finally:
        await retr.aclose()
