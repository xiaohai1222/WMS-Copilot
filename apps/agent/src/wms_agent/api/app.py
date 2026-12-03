"""WMS-Copilot FastAPI SSE 流式网关主应用（监听 127.0.0.1:8100）。"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import anyio
import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from langchain_core.messages import HumanMessage
from langgraph.types import Command

from wms_agent.api.auth import (
    VerifiedOperator,
    get_verified_operator,
    verify_resume_authorization,
)
from wms_agent.api.schemas import ChatResumeRequest, ChatStreamRequest
from wms_agent.config import settings
from wms_agent.db import db
from wms_agent.graph.builder import get_compiled_graph
from wms_agent.graph.checkpointer import checkpointer_manager
from wms_agent.mcp_client import mcp_client
from wms_agent.rag.store import get_chunk_detail

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("wms_agent.api")


def _format_sse(event: str, data: dict[str, Any]) -> str:
    """编码标准 SSE 帧（严格对齐 apps/web 与 evals/run_eval.py 解析器）。"""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _build_langfuse_callbacks(thread_id: str, trace_id: str) -> list[Any]:
    """若本地 .env 已配置有效 Langfuse 密钥，尝试挂载观测 CallbackHandler（失败静默降级）。"""
    pub = settings.langfuse_public_key.strip()
    sec = settings.langfuse_secret_key.strip()
    if not pub or not sec or "placeholder" in pub or "placeholder" in sec:
        return []
    try:
        from langfuse.langchain import CallbackHandler  # type: ignore[import-untyped]

        return [CallbackHandler()]
    except Exception:
        return []


def _extract_interrupt_payload(updates_chunk: dict[str, Any]) -> dict[str, Any] | None:
    """从 LangGraph updates 流块中提取 __interrupt__ 暂停数据。"""
    interrupts = updates_chunk.get("__interrupt__")
    if not interrupts:
        return None
    first = interrupts[0]
    val = getattr(first, "value", first)
    if isinstance(val, dict):
        return val
    return None


@asynccontextmanager
async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
    logger.info(
        "WMS-Copilot Agent 网关启动 -> http://%s:%s (MCP=%s)",
        settings.agent_api_host,
        settings.agent_api_port,
        settings.mcp_server_url,
    )
    # 预热 Checkpointer 建表与编译图
    get_compiled_graph()
    try:
        yield
    finally:
        checkpointer_manager.close()
        db.close()


def create_app() -> FastAPI:
    """构建 FastAPI 应用实例（支持测试直接挂载与生产 uvicorn 启动）。"""
    app = FastAPI(
        title="WMS-Copilot Agent API",
        version="0.1.0",
        description="跨境云仓智能运维 Copilot（LangGraph + Hybrid RAG + MCP + HITL SSE 网关）",
        lifespan=_lifespan,
    )

    allow_origins = [
        o.strip() for o in settings.cors_allow_origins.split(",") if o.strip()
    ]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allow_origins or ["http://127.0.0.1:3001", "http://localhost:3001"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.exception_handler(HTTPException)
    async def _http_exc_handler(_request: Request, exc: HTTPException) -> JSONResponse:
        if isinstance(exc.detail, dict):
            return JSONResponse(
                status_code=exc.status_code,
                content={
                    "code": exc.detail.get("code", f"HTTP_{exc.status_code}"),
                    "message": exc.detail.get("message", str(exc.detail)),
                    "detail": exc.detail,
                },
            )
        return JSONResponse(
            status_code=exc.status_code,
            content={"code": f"HTTP_{exc.status_code}", "message": str(exc.detail), "detail": exc.detail},
        )

    # ============================================================
    # 1. 健康探活（检查 PostgreSQL + MCP Server 连通性）
    # ============================================================
    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        db_ok = await db.check_health()
        mcp_status = await mcp_client.check_health()
        overall_ok = db_ok and bool(mcp_status.get("ok"))
        return {
            "status": "ok" if overall_ok else "degraded",
            "service": "wms-copilot-agent",
            "database": "connected" if db_ok else "disconnected",
            "mcp_server": mcp_status,
            "llm_model": settings.llm_model,
            "embedding_model": settings.embedding_model,
            "rerank_model": settings.rerank_model,
        }

    # ============================================================
    # 2. 原文溯源抽屉接口（复用 Phase 2 store.get_chunk_detail）
    # ============================================================
    @app.get("/api/kb/chunks/{chunk_id}")
    async def kb_chunk_detail(chunk_id: str) -> dict[str, Any]:
        detail = await get_chunk_detail(chunk_id)
        if detail is None:
            raise HTTPException(status_code=404, detail=f"未找到知识库切片 [{chunk_id}]")
        return detail

    # ============================================================
    # 3. 会话历史与 Checkpointer 状态查询（支持断点恢复与状态核验）
    # ============================================================
    @app.get("/api/threads")
    async def list_threads(limit: int = 30) -> dict[str, Any]:
        rows = await anyio.to_thread.run_sync(
            checkpointer_manager.list_recent_threads, limit
        )
        return {"threads": rows, "count": len(rows)}

    @app.get("/api/threads/{thread_id}/state")
    async def get_thread_state(thread_id: str) -> dict[str, Any]:
        graph = get_compiled_graph()
        snapshot = await graph.aget_state({"configurable": {"thread_id": thread_id}})
        values = dict(snapshot.values or {}) if snapshot else {}
        next_nodes = list(snapshot.next) if snapshot and snapshot.next else []
        pending_interrupts = []
        if snapshot and getattr(snapshot, "tasks", None):
            for task in snapshot.tasks:
                for intr in getattr(task, "interrupts", None) or []:
                    pending_interrupts.append(getattr(intr, "value", intr))

        return {
            "thread_id": thread_id,
            "exists": bool(values),
            "next_nodes": next_nodes,
            "awaiting_approval": len(pending_interrupts) > 0,
            "interrupts": pending_interrupts,
            "route_intent": values.get("route_intent"),
            "wants_ticket_action": values.get("wants_ticket_action"),
            "pending_action": values.get("pending_action"),
            "execution_result": values.get("execution_result"),
            "citations_count": len(values.get("citations") or []),
            "usage": values.get("usage") or {"prompt_tokens": 0, "completion_tokens": 0},
        }

    # ============================================================
    # 4. 流式对话主接口（POST /api/chat/stream）
    # ============================================================
    @app.post("/api/chat/stream")
    async def chat_stream(
        req: ChatStreamRequest,
        operator: VerifiedOperator = Depends(get_verified_operator),
    ) -> StreamingResponse:
        thread_id = (req.thread_id or "").strip() or f"thread-{uuid.uuid4().hex[:12]}"
        trace_id = f"trace-{uuid.uuid4().hex[:12]}"
        retrieval_mode = req.resolved_retrieval_mode()

        async def _event_generator() -> AsyncIterator[str]:
            graph = get_compiled_graph()
            config: dict[str, Any] = {
                "configurable": {"thread_id": thread_id},
                "metadata": {"thread_id": thread_id, "trace_id": trace_id},
            }
            callbacks = _build_langfuse_callbacks(thread_id, trace_id)
            if callbacks:
                config["callbacks"] = callbacks

            initial_state: dict[str, Any] = {
                "messages": [HumanMessage(content=req.message)],
                "thread_id": thread_id,
                "user_query": req.message,
                "retrieval_mode": retrieval_mode,
                "operator_id": operator.operator_id,
                "allowed_tenants": operator.allowed_tenants,
            }

            interrupted = False
            try:
                async for mode_name, payload in graph.astream(
                    initial_state,
                    config=config,
                    stream_mode=["custom", "updates"],
                ):
                    if mode_name == "custom" and isinstance(payload, dict):
                        ev = payload.get("event")
                        dt = payload.get("data")
                        if isinstance(ev, str) and isinstance(dt, dict):
                            yield _format_sse(ev, dt)
                    elif mode_name == "updates" and isinstance(payload, dict):
                        intr = _extract_interrupt_payload(payload)
                        if intr is not None and not interrupted:
                            interrupted = True
                            yield _format_sse("interrupt_approval", intr)

                if not interrupted:
                    final_state = await graph.aget_state(config)
                    values = dict(final_state.values or {}) if final_state else {}
                    usage = values.get("usage") or {
                        "prompt_tokens": 0,
                        "completion_tokens": 0,
                    }
                    yield _format_sse(
                        "done",
                        {
                            "thread_id": thread_id,
                            "trace_id": trace_id,
                            "usage": {
                                "prompt_tokens": int(usage.get("prompt_tokens", 0)),
                                "completion_tokens": int(usage.get("completion_tokens", 0)),
                            },
                        },
                    )
            except Exception as exc:
                logger.exception("SSE /api/chat/stream 执行异常 (thread_id=%s)", thread_id)
                yield _format_sse(
                    "error",
                    {
                        "code": "AGENT_EXECUTION_ERROR",
                        "message": f"编排执行异常：{type(exc).__name__}: {exc}",
                    },
                )

        return StreamingResponse(
            _event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    # ============================================================
    # 5. HITL 人工审批恢复接口（POST /api/chat/resume）
    # ============================================================
    @app.post("/api/chat/resume")
    async def chat_resume(
        req: ChatResumeRequest,
        operator: VerifiedOperator = Depends(get_verified_operator),
    ) -> StreamingResponse:
        trace_id = f"trace-{uuid.uuid4().hex[:12]}"
        graph = get_compiled_graph()
        config: dict[str, Any] = {
            "configurable": {"thread_id": req.thread_id},
            "metadata": {"thread_id": req.thread_id, "trace_id": trace_id},
        }
        callbacks = _build_langfuse_callbacks(req.thread_id, trace_id)
        if callbacks:
            config["callbacks"] = callbacks

        # 前置核验 Checkpointer 中的权威挂起提案与操作人权限（P1-#1 收口）
        snapshot = await graph.aget_state(config)
        values = dict(snapshot.values or {}) if snapshot else {}
        pending_action = values.get("pending_action")
        has_interrupt = bool(
            snapshot
            and getattr(snapshot, "tasks", None)
            and any(getattr(t, "interrupts", None) for t in snapshot.tasks)
        )
        submitted = req.payload.model_dump(exclude_none=True) if req.payload else None

        ok, err_code, err_msg = verify_resume_authorization(
            pending_action=pending_action if has_interrupt else None,
            submitted_payload=submitted,
            operator=operator,
        )
        if not ok:
            status_code = 403 if err_code in {"TENANT_ACCESS_DENIED", "TENANT_TAMPERED", "ORDER_TAMPERED"} else 409
            raise HTTPException(
                status_code=status_code,
                detail={"code": err_code, "message": err_msg},
            )

        assert pending_action is not None
        auth_ticket_type = str(pending_action["payload"].get("ticket_type", "TICKET"))
        sanitized_payload = dict(submitted or {})
        # 将 Decimal 转为字符串便于 LangGraph Checkpointer msgpack 序列化
        if "amount" in sanitized_payload and sanitized_payload["amount"] is not None:
            sanitized_payload["amount"] = f"{sanitized_payload['amount']:.2f}"

        resume_command = Command(
            resume={
                "decision": req.decision,
                "payload": sanitized_payload,
                # P1-#1：强制注入网关可信操作人，彻底阻断请求体伪造 approved_by
                "approved_by": operator.operator_id,
                "idempotency_key": f"hitl:{req.thread_id}:{auth_ticket_type}",
            }
        )

        async def _resume_generator() -> AsyncIterator[str]:
            try:
                async for mode_name, payload in graph.astream(
                    resume_command,
                    config=config,
                    stream_mode=["custom", "updates"],
                ):
                    if mode_name == "custom" and isinstance(payload, dict):
                        ev = payload.get("event")
                        dt = payload.get("data")
                        if isinstance(ev, str) and isinstance(dt, dict):
                            yield _format_sse(ev, dt)

                final_state = await graph.aget_state(config)
                final_vals = dict(final_state.values or {}) if final_state else {}
                usage = final_vals.get("usage") or {
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                }
                yield _format_sse(
                    "done",
                    {
                        "thread_id": req.thread_id,
                        "trace_id": trace_id,
                        "usage": {
                            "prompt_tokens": int(usage.get("prompt_tokens", 0)),
                            "completion_tokens": int(usage.get("completion_tokens", 0)),
                        },
                    },
                )
            except Exception as exc:
                logger.exception("SSE /api/chat/resume 执行异常 (thread_id=%s)", req.thread_id)
                yield _format_sse(
                    "error",
                    {
                        "code": "RESUME_EXECUTION_ERROR",
                        "message": f"审批恢复执行异常：{type(exc).__name__}: {exc}",
                    },
                )

        return StreamingResponse(
            _resume_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    return app


app = create_app()


def main() -> None:
    """启动 FastAPI Agent SSE 网关。"""
    uvicorn.run(
        "wms_agent.api.app:app",
        host=settings.agent_api_host,
        port=settings.agent_api_port,
        reload=False,
    )


if __name__ == "__main__":
    main()
