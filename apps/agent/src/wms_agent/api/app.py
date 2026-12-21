"""WMS-Copilot FastAPI SSE 流式网关主应用（监听 127.0.0.1:8100）。"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from time import perf_counter
from typing import Any

import anyio
import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.types import Command, Overwrite

from wms_agent.api.auth import (
    AuthenticatedUser,
    VerifiedOperator,
    get_optional_chat_user,
    get_verified_operator,
    verify_resume_authorization,
)
from wms_agent.api.routes_cases import router as cases_router
from wms_agent.api.routes_resources import resources_router
from wms_agent.api.routes_v2 import (
    claim_or_update_user_thread,
    ensure_thread_access,
    resolve_workspace_id,
    router as v2_router,
    serialize_thread_meta,
    touch_thread_preview,
)
from wms_agent.api.schemas import ChatResumeRequest, ChatStreamRequest
from wms_agent.config import settings
from wms_agent.db import db
from wms_agent.graph.builder import get_compiled_graph
from wms_agent.graph.checkpointer import checkpointer_manager
from wms_agent.graph.guards import (
    _hide_operator_technical_details,
    _sanitize_internal_runtime_leak,
    _sanitize_support_answer_sections,
)
from wms_agent.graph.nodes import close_llm_http_client
from wms_agent.mcp_client import mcp_client
from wms_agent.migrations import run_pending_migrations
from wms_agent.observability import (
    bind_log_context,
    configure_structured_logging,
    langfuse_tracker,
    log_event,
    reset_log_context,
)
from wms_agent.rag.clients import embedding_client, rerank_client
from wms_agent.rag.retriever import retriever
from wms_agent.rag.store import get_chunk_detail
from wms_agent.runtime_settings import load_runtime_settings_from_db
from wms_agent.security import validate_security_configuration

configure_structured_logging()
logger = logging.getLogger("wms_agent.api")


def _format_sse(event: str, data: dict[str, Any]) -> str:
    """编码标准 SSE 帧（严格对齐 apps/web 与 evals/run_eval.py 解析器）。"""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


_TOOL_DISPLAY_LABELS: dict[str, str] = {
    "inspect_datasource_schema": "核对业务数据结构",
    "safe_readonly_query": "查询订单与操作记录",
    "get_order_detail": "查询订单详情",
    "get_operation_logs": "查询操作轨迹",
    "get_billing_diff": "核对账单费用",
    "get_logistics_tracking": "查询物流轨迹",
    "get_inventory_ledger": "核对库存流水",
    "list_related_tickets": "查询关联工单",
    "create_compensation_ticket": "提交处理工单",
    "trigger_track_resync": "同步物流轨迹",
    "list_datasources": "列出可用数据源",
    "search_code_symbol": "检索代码符号",
    "locate_symbol_definition": "定位方法与定义",
    "extract_sql_tables": "解析 SQL 表映射",
    "trace_code_clues": "追踪跨仓代码线索",
    "trace_cross_repo_flow": "追踪跨仓调用链",
    "list_workspace_repos": "列出关联代码仓",
    "read_code_slice": "阅读源码片段",
    "trace_table_code_lineage": "追踪库表代码血缘",
    "query_call_graph": "查询方法调用图",
}
_BUSINESS_TOOL_DISPLAY_LABELS: dict[str, str] = {
    "inspect_datasource_schema": "核对业务数据结构",
    "safe_readonly_query": "查询订单与操作记录",
    "get_order_detail": "查询订单详情",
    "get_operation_logs": "查询操作轨迹",
    "get_billing_diff": "核对账单费用",
    "get_logistics_tracking": "查询物流轨迹",
    "get_inventory_ledger": "核对库存流水",
    "list_related_tickets": "查询关联工单",
    "create_compensation_ticket": "提交处理工单",
    "trigger_track_resync": "同步物流轨迹",
    "list_datasources": "核查可用业务数据",
    "search_code_symbol": "核查系统业务规则",
    "locate_symbol_definition": "核查系统业务规则",
    "extract_sql_tables": "核对业务数据关联",
    "trace_code_clues": "核对业务处理流程",
    "trace_cross_repo_flow": "核对业务处理流程",
    "list_workspace_repos": "核查系统业务模块",
    "read_code_slice": "核查系统业务规则",
    "trace_table_code_lineage": "核对业务数据关联",
    "query_call_graph": "核对业务处理流程",
}
_OPERATOR_TOOL_LABELS = _BUSINESS_TOOL_DISPLAY_LABELS

_OPERATOR_SQL_RE = re.compile(
    r"```(?:sql|mysql|postgresql|tsql)(?![A-Za-z0-9_])"
    r"|(?<![A-Za-z0-9_])SELECT(?![A-Za-z0-9_])[\s\S]*?(?<![A-Za-z0-9_])FROM(?![A-Za-z0-9_])"
    r"|(?<![A-Za-z0-9_])UPDATE(?![A-Za-z0-9_])[\s\S]*?(?<![A-Za-z0-9_])SET(?![A-Za-z0-9_])"
    r"|(?<![A-Za-z0-9_])INSERT\s+INTO(?![A-Za-z0-9_])"
    r"|(?<![A-Za-z0-9_])DELETE\s+FROM(?![A-Za-z0-9_])"
    r"|(?<![A-Za-z0-9_])EXPLAIN(?![A-Za-z0-9_])"
    r"|(?<![A-Za-z0-9_])SHOW\s+(?:TABLES|COLUMNS)(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_OPERATOR_CODE_CALL_RE = re.compile(
    r"(?<![A-Za-z0-9_])[A-Za-z_][A-Za-z0-9_]*\.[A-Za-z_][A-Za-z0-9_]*\([^()\n]{0,80}\)"
)
_OPERATOR_INTERNAL_ID_RE = re.compile(
    r"(?<![a-zA-Z0-9_$])"
    r"(?:tb_[a-z0-9_]+|orders_archive|charge_count|raw_bin_detail|wms-[a-z-]+)"
    r"(?![a-zA-Z0-9_$])",
    re.IGNORECASE,
)
_OPERATOR_CODE_PATH_RE = re.compile(
    r"(?<![a-zA-Z0-9_$])"
    r"(?:[A-Za-z]:)?[/\\]?[A-Za-z0-9_.-]+(?:[/\\][A-Za-z0-9_.-]+)*\.(?:java|py|xml)\b",
    re.IGNORECASE,
)


def _sanitize_operator_text(text: str | None) -> str | None:
    """运营视图文本脱敏：隐藏 SQL / 内部表名 / 仓代号 / 代码路径。"""
    if text is None or text == "":
        return text
    if _OPERATOR_SQL_RE.search(text):
        return "系统处理记录（技术细节已隐藏）"
    cleaned = _OPERATOR_INTERNAL_ID_RE.sub("业务数据", text)
    cleaned = _OPERATOR_CODE_PATH_RE.sub("业务数据", cleaned)
    cleaned = _OPERATOR_CODE_CALL_RE.sub("业务处理", cleaned)
    return cleaned


def _build_tool_display_label(
    event: str, tool_name: str, data: dict[str, Any], role: str = "operator"
) -> str:
    """根据事件类型与工具返回摘要构建面向前端展示的状态标签。"""
    labels = _TOOL_DISPLAY_LABELS if role in ("admin", "developer") else _BUSINESS_TOOL_DISPLAY_LABELS
    action = labels.get(tool_name, "核查业务信息")
    if event == "tool_start":
        return f"正在{action}"
    summary = data.get("summary")
    if not isinstance(summary, dict):
        summary = {}
    graph_status = summary.get("graph_status")
    if graph_status == "not_built":
        return f"已{action}（尚未建图）"
    if graph_status == "corrupted":
        return f"已{action}（图谱异常）"
    if summary.get("ok") is False or str(summary.get("decision") or "").lower() == "blocked":
        return f"{action}失败"
    row_count = summary.get("row_count")
    total_matches = summary.get("total_matches")
    is_empty = (
        summary.get("found") is False
        or (not isinstance(row_count, bool) and row_count == 0)
        or (not isinstance(total_matches, bool) and total_matches == 0)
        or (isinstance(summary.get("rows"), list) and len(summary["rows"]) == 0)
        or (isinstance(summary.get("matches"), list) and len(summary["matches"]) == 0)
        or (isinstance(summary.get("definitions"), list) and len(summary["definitions"]) == 0)
        or (isinstance(summary.get("paths"), list) and len(summary["paths"]) == 0)
        or (isinstance(summary.get("nodes"), list) and len(summary["nodes"]) == 0)
    )
    if is_empty:
        return f"已{action}（无匹配记录）"
    return f"已{action}"


def _timeline_row(
    row: dict[str, Any],
    trace_state: dict[str, Any] | None = None,
) -> dict[str, str | None]:
    def first(*keys: str) -> str | None:
        for key in keys:
            if row.get(key) is not None:
                return str(row[key])
        return None

    raw_title = first("title", "action", "status")
    raw_content = first("content", "remark", "message")
    state = trace_state or {}
    title = _sanitize_operator_text(_hide_operator_technical_details(raw_title, state)) if raw_title else raw_title
    content = _sanitize_operator_text(_hide_operator_technical_details(raw_content, state)) if raw_content else raw_content
    return {
        "time": first("operTime", "createTime", "create_time", "updateTime", "update_time", "time"),
        "title": title[:200] if title else title,
        "content": content[:200] if content else content,
    }


def _tool_display_label(event: str, tool_name: str, summary: dict[str, Any], role: str) -> str:
    """全角色统一业务中文标签；仅 admin/developer 可附加数据源名。"""
    action = _OPERATOR_TOOL_LABELS.get(tool_name, "核查业务信息")
    if event == "tool_start":
        label = f"正在{action}"
    elif summary.get("ok") is False or summary.get("decision") == "blocked":
        label = f"{action}（已拦截/失败）"
    elif (
        tool_name == "safe_readonly_query"
        and len(summary.get("rows") or []) == 0
        and summary.get("returned_rows", 0) == 0
    ):
        label = f"{action}（无记录）"
    else:
        label = f"已{action}"

    if role in ("admin", "developer"):
        datasource_name = summary.get("datasource_name")
        if isinstance(datasource_name, str) and datasource_name:
            label = f"{label} · {datasource_name}"
    return label


_DEV_HANDOFF_ROLES = ("support", "developer", "admin")


def _sanitize_dev_handoff_for_role(handoff: Any, role: str) -> Any:
    """按角色脱敏研发排查单：operator 返回 None，support 仅保留白名单字段并重生成无源码/SQL 的 markdown。"""
    if role in ("admin", "developer"):
        return handoff
    if role != "support" or not isinstance(handoff, dict):
        return None
    summary = _sanitize_operator_text(handoff.get("summary")) if isinstance(handoff.get("summary"), str) else handoff.get("summary")
    raw_locs = handoff.get("code_locations") or []
    code_locations = [
        {k: loc[k] for k in ("repo", "path", "line", "symbol") if k in loc}
        for loc in raw_locs
        if isinstance(loc, dict)
    ]
    call_chain = list(handoff.get("call_chain") or []) if isinstance(handoff.get("call_chain"), list) else []
    next_checks = list(handoff.get("next_checks") or []) if isinstance(handoff.get("next_checks"), list) else []
    md_lines: list[str] = ["### 转研发排查单"]
    if summary:
        md_lines.append(f"\n**问题摘要**：{summary}")
    if code_locations:
        md_lines.append("\n**相关位置**：")
        for loc in code_locations:
            repo = loc.get("repo") or "-"
            path = loc.get("path") or "-"
            line = loc.get("line")
            symbol = loc.get("symbol") or ""
            loc_str = f"`{repo}:{path}`" + (f":{line}" if line is not None else "") + (f" ({symbol})" if symbol else "")
            md_lines.append(f"- {loc_str}")
    if call_chain:
        md_lines.append("\n**调用链路**：")
        for step in call_chain:
            md_lines.append(f"- {step}")
    if next_checks:
        md_lines.append("\n**建议核查**：")
        for item in next_checks:
            md_lines.append(f"- {item}")
    return {
        "handoff_mode": handoff.get("handoff_mode"),
        "summary": summary,
        "sql_evidences": [],
        "code_locations": code_locations,
        "call_chain": call_chain,
        "next_checks": next_checks,
        "markdown": "\n".join(md_lines),
    }


def _chat_event_data(event: str, data: dict[str, Any], role: str) -> dict[str, Any]:
    if event not in ("tool_start", "tool_end"):
        return data
    tool_name = str(data.get("tool") or "")
    source = data.get("summary") if isinstance(data.get("summary"), dict) else {}
    label = _build_tool_display_label(event, tool_name, data, role=role)
    if role in ("admin", "developer"):
        datasource_name = source.get("datasource_name")
        if isinstance(datasource_name, str) and datasource_name:
            label = f"{label} · {datasource_name}"
        return {**data, "display_label": label, "hidden_details": False}

    # operator：严格脱敏，不暴露库名 / SQL / 代码路径
    visible: dict[str, Any] = {
        "call_id": data["call_id"],
        "tool": data["tool"],
        "display_label": label,
        "hidden_details": True,
        "args": {},
    }
    if event == "tool_end":
        visible["duration_ms"] = data.get("duration_ms", 0)
        summary: dict[str, Any] = {"ok": source.get("ok") is True}
        if isinstance(source.get("found"), bool):
            summary["found"] = source["found"]
        if source.get("decision") in ("blocked", "allowed"):
            summary["decision"] = source["decision"]
        trace_state = {"tool_traces": [data]}
        if tool_name == "safe_readonly_query":
            rows = source.get("rows") or []
            count = source.get("row_count")
            summary["row_count"] = count if isinstance(count, int) else len(rows)
            summary["rows"] = [_timeline_row(row, trace_state) for row in rows[:20] if isinstance(row, dict)]
        elif tool_name == "create_compensation_ticket" and summary["ok"] and isinstance(source.get("ticket"), dict):
            # 运营审批建单成功后需在前端展示工单卡片：仅保留业务可读字段
            ticket = {
                key: source["ticket"][key]
                for key in ("ticket_no", "order_no", "tenant_code", "ticket_type", "amount_cny", "amount", "reason", "status")
                if key in source["ticket"]
            }
            if isinstance(ticket.get("reason"), str):
                ticket["reason"] = _hide_operator_technical_details(ticket["reason"], trace_state)
            summary["ticket"] = ticket
        elif tool_name in ("create_compensation_ticket", "trigger_track_resync") and not summary["ok"]:
            summary["message"] = "操作未能完成，请联系管理员核对"
        visible["summary"] = summary
    return visible


def _sanitize_execution_result_for_role(
    execution_result: Any,
    role: str,
    tool_traces: list[Any] | None = None,
) -> Any:
    """按角色脱敏审批/执行结果，避免向运营角色透出原始技术异常或内部字段。"""
    if role in ("admin", "developer") or not isinstance(execution_result, dict):
        return execution_result
    ok = execution_result.get("ok") is True
    if not ok:
        return {"ok": False, "message": "操作未能完成，请联系管理员核对"}
    trace_state = {"tool_traces": tool_traces or []}
    sanitized: dict[str, Any] = {"ok": True}
    raw_ticket = execution_result.get("ticket")
    if isinstance(raw_ticket, dict):
        ticket = {
            key: raw_ticket[key]
            for key in ("ticket_no", "order_no", "tenant_code", "ticket_type", "amount_cny", "amount", "reason", "status")
            if key in raw_ticket
        }
        if isinstance(ticket.get("reason"), str):
            ticket["reason"] = _hide_operator_technical_details(ticket["reason"], trace_state)
        sanitized["ticket"] = ticket
    message = execution_result.get("message")
    if isinstance(message, str):
        sanitized["message"] = _hide_operator_technical_details(message, trace_state)
    return sanitized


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


def _extract_dialog_messages(raw_messages: Any) -> list[dict[str, str]]:
    """从 LangGraph Checkpointer 的 messages 列表中提取简洁对话历史（仅 user/assistant 文本）。"""
    if not isinstance(raw_messages, list):
        return []
    result: list[dict[str, str]] = []
    for msg in raw_messages:
        role: str | None = None
        if isinstance(msg, HumanMessage):
            role = "user"
        elif isinstance(msg, AIMessage):
            # 跳过仅发起工具调用、无文本回复的中间态消息
            if getattr(msg, "tool_calls", None) and not str(getattr(msg, "content", "") or "").strip():
                continue
            role = "assistant"
        elif isinstance(msg, dict):
            msg_type = str(msg.get("type") or msg.get("role") or "").lower()
            if msg_type in {"human", "user"}:
                role = "user"
            elif msg_type in {"ai", "assistant"}:
                role = "assistant"
        if role is None:
            continue

        raw_content = getattr(msg, "content", None) if not isinstance(msg, dict) else msg.get("content")
        if isinstance(raw_content, str):
            text = raw_content.strip()
        elif isinstance(raw_content, list):
            parts = [
                str(block.get("text") or "")
                if isinstance(block, dict)
                else str(block)
                for block in raw_content
            ]
            text = "".join(parts).strip()
        else:
            text = ""

        if text:
            result.append({"role": role, "content": text})
    return result


@asynccontextmanager
async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
    started = perf_counter()
    # 0. 生产环境安全配置门控（production 模式强制校验强随机 JWT_SECRET）
    validate_security_configuration()

    # 1. 自动执行版本化幂等数据库迁移、默认种子数据补齐与持久化热配置加载
    try:
        migration_summary = await anyio.to_thread.run_sync(run_pending_migrations)
        migrated = perf_counter()
        await load_runtime_settings_from_db()
        log_event(
            logger,
            "gateway.migrations_ready",
            migration_ms=round((migrated - started) * 1000),
            settings_ms=round((perf_counter() - migrated) * 1000),
            applied=migration_summary.get("applied_migrations", []),
            skipped=migration_summary.get("skipped_migrations", []),
            seeded_users=migration_summary.get("seeded_users", []),
        )
    except Exception as exc:
        log_event(
            logger,
            "gateway.migrations_error",
            level=logging.ERROR,
            error=f"{type(exc).__name__}: {exc}",
        )
        raise

    log_event(
        logger,
        "gateway.startup",
        host=settings.agent_api_host,
        port=settings.agent_api_port,
        mcp_url=settings.mcp_server_url,
        llm_model=settings.llm_model,
        default_retrieval_mode=settings.default_retrieval_mode,
        log_format=settings.log_format,
    )
    # 2. 预热 Checkpointer 建表与编译图（阻塞就绪门控）；Langfuse、BM25 内存索引与只读 MCP 工具 Schema 转为后台异步预热
    graph_start = perf_counter()
    get_compiled_graph()
    log_event(logger, "gateway.graph_ready",
              graph_ms=round((perf_counter() - graph_start) * 1000),
              lifespan_ms=round((perf_counter() - started) * 1000))

    _app.state.tracing = "warming"

    async def _warmup_tracing() -> None:
        try:
            result = await anyio.to_thread.run_sync(langfuse_tracker.check_health)
            _app.state.tracing = "ok" if result.get("auth_ok") else "unavailable"
        except Exception:
            _app.state.tracing = "unavailable"
            raise

    async def _warmup_background() -> None:
        try:
            results = await asyncio.gather(
                _warmup_tracing(),
                retriever._ensure_bm25_index(),
                mcp_client.list_read_only_tool_schemas(),
                return_exceptions=True,
            )
            for item in results:
                if isinstance(item, Exception):
                    logger.debug(
                        "background warmup item failed: %s: %s",
                        type(item).__name__,
                        item,
                    )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("background warmup failed: %s: %s", type(exc).__name__, exc)

    warmup_task = asyncio.create_task(_warmup_background())
    try:
        yield
    finally:
        if not warmup_task.done():
            warmup_task.cancel()
        await asyncio.gather(warmup_task, return_exceptions=True)
        await retriever.aclose()
        await mcp_client.aclose()
        await embedding_client.aclose()
        await rerank_client.aclose()
        await close_llm_http_client()
        langfuse_tracker.flush()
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

    @app.middleware("http")
    async def _structured_access_log(request: Request, call_next: Any) -> Any:
        started = perf_counter()
        request_id = request.headers.get("x-request-id") or f"req-{uuid.uuid4().hex[:10]}"
        token = bind_log_context(request_id=request_id)
        try:
            response = await call_next(request)
            duration_ms = int(round((perf_counter() - started) * 1000))
            log_event(
                logger,
                "http.request",
                method=request.method,
                path=request.url.path,
                status_code=response.status_code,
                duration_ms=duration_ms,
            )
            response.headers["X-Request-Id"] = request_id
            return response
        except Exception as exc:
            duration_ms = int(round((perf_counter() - started) * 1000))
            log_event(
                logger,
                "http.request_error",
                level=logging.ERROR,
                method=request.method,
                path=request.url.path,
                duration_ms=duration_ms,
                error=f"{type(exc).__name__}: {exc}",
            )
            raise
        finally:
            reset_log_context(token)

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
    @app.get("/api/ready")
    async def ready() -> JSONResponse:
        """只检查业务依赖，避免启动轮询反复触发 Langfuse 认证。"""
        db_ok, mcp = await asyncio.gather(db.check_health(), mcp_client.check_health())
        ok = db_ok and bool(mcp.get("ok"))
        return JSONResponse({
            "service": "wms-copilot-agent",
            "status": "ok" if ok else "degraded",
            "database": bool(db_ok),
            "mcp": bool(mcp.get("ok")),
            "tracing": getattr(app.state, "tracing", "warming"),
        }, status_code=200 if ok else 503)

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        db_ok = await db.check_health()
        mcp_status = await mcp_client.check_health()
        langfuse_status = await anyio.to_thread.run_sync(langfuse_tracker.check_health)
        app.state.tracing = "ok" if langfuse_status.get("auth_ok") else "unavailable"
        overall_ok = db_ok and bool(mcp_status.get("ok"))
        return {
            "status": "ok" if overall_ok else "degraded",
            "service": "wms-copilot-agent",
            "database": "connected" if db_ok else "disconnected",
            "mcp_server": mcp_status,
            "langfuse": langfuse_status,
            "llm_model": settings.llm_model,
            "embedding_model": settings.embedding_model,
            "rerank_model": settings.rerank_model,
            "timeouts": {
                "llm_seconds": settings.llm_timeout_seconds,
                "request_seconds": settings.request_timeout_seconds,
            },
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

    # 挂载 V2.1 认证、工作区、会话元数据变更与 /api/admin/** 管理后台路由
    app.include_router(v2_router)
    app.include_router(cases_router)
    app.include_router(resources_router)

    # ============================================================
    # 3. 会话历史与 Checkpointer 状态查询（支持多账号 A/B 严格隔离与断点恢复）
    # ============================================================
    @app.get("/api/threads")
    async def list_threads(
        workspace_id: int | None = None,
        include_archived: bool = False,
        limit: int = 50,
        current_user: AuthenticatedUser | None = Depends(get_optional_chat_user),
    ) -> dict[str, Any]:
        safe_limit = max(1, min(int(limit), 200))
        if current_user is not None:
            conditions = ["user_id = %s", "is_deleted = FALSE"]
            params: list[Any] = [current_user.id]
            if workspace_id is not None:
                conditions.append("workspace_id = %s")
                params.append(workspace_id)
            if not include_archived:
                conditions.append("is_archived = FALSE")
            params.append(safe_limit)
            sql = f"""
                SELECT thread_id, workspace_id, group_id, title, is_pinned, is_archived,
                       last_message_preview, created_at, updated_at
                FROM chat_threads
                WHERE {' AND '.join(conditions)}
                ORDER BY is_pinned DESC, updated_at DESC
                LIMIT %s
            """
            rows = await db.fetch_all(sql, params)
            threads = [serialize_thread_meta(r) for r in rows]
            return {"threads": threads, "count": len(threads)}

        # 未登录兼容 V1.0：仅返回不属于任何登录账号且未被软删的 Checkpointer 线程，杜绝私密会话泄露
        raw_rows = await anyio.to_thread.run_sync(
            checkpointer_manager.list_recent_threads, safe_limit
        )
        if not raw_rows:
            return {"threads": [], "count": 0}
        tids = [str(r["thread_id"]) for r in raw_rows]
        hidden_rows = await db.fetch_all(
            """
            SELECT thread_id FROM chat_threads
            WHERE thread_id = ANY(%s) AND (user_id IS NOT NULL OR is_deleted = TRUE)
            """,
            (tids,),
        )
        hidden_set = {str(r["thread_id"]) for r in hidden_rows}
        filtered = [r for r in raw_rows if str(r["thread_id"]) not in hidden_set]
        return {"threads": filtered, "count": len(filtered)}

    @app.get("/api/threads/{thread_id}/state")
    async def get_thread_state(
        thread_id: str,
        current_user: AuthenticatedUser | None = Depends(get_optional_chat_user),
    ) -> dict[str, Any]:
        thread_meta = await ensure_thread_access(
            thread_id,
            current_user_id=current_user.id if current_user else None,
            require_exists=False,
        )
        graph = get_compiled_graph()
        snapshot = await graph.aget_state({"configurable": {"thread_id": thread_id}})
        values = dict(snapshot.values or {}) if snapshot else {}

        # P0-01：已登录用户禁止访问已存在于 Checkpointer 但无归属元数据的历史会话
        if current_user is not None and thread_meta is None and bool(values):
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "UNOWNED_THREAD_FORBIDDEN",
                    "message": "无权访问无归属历史会话。",
                },
            )

        next_nodes = list(snapshot.next) if snapshot and snapshot.next else []
        pending_interrupts = []
        if snapshot and getattr(snapshot, "tasks", None):
            for task in snapshot.tasks:
                for intr in getattr(task, "interrupts", None) or []:
                    pending_interrupts.append(getattr(intr, "value", intr))

        dialog_messages = _extract_dialog_messages(values.get("messages"))
        role = current_user.role if current_user else "operator"
        if role in ("admin", "developer"):
            for msg in dialog_messages:
                if msg.get("role") == "assistant" and isinstance(msg.get("content"), str):
                    msg["content"] = _sanitize_internal_runtime_leak(msg["content"])
        else:
            trace_state = {"tool_traces": values.get("tool_traces") or []}
            allow_handoff = values.get("route_intent") == "ops_diagnose" and bool(values.get("tool_traces"))
            for msg in dialog_messages:
                if msg.get("role") == "assistant" and isinstance(msg.get("content"), str):
                    if role == "support":
                        msg["content"] = _sanitize_support_answer_sections(
                            msg["content"], trace_state, allow_handoff=allow_handoff
                        )
                    else:
                        msg["content"] = _hide_operator_technical_details(msg["content"], trace_state)
        citation_keys = ("index", "chunk_id", "doc_title", "section", "snippet", "highlight")
        trace_keys = ("call_id", "tool", "args", "duration_ms", "summary")
        return {
            "thread_id": thread_id,
            "exists": bool(values) or thread_meta is not None,
            "title": str(thread_meta["title"]) if thread_meta else None,
            "workspace_id": int(thread_meta["workspace_id"]) if thread_meta else None,
            "messages": dialog_messages,
            "next_nodes": next_nodes,
            "awaiting_approval": len(pending_interrupts) > 0,
            "interrupts": pending_interrupts,
            "route_intent": values.get("route_intent"),
            "wants_ticket_action": values.get("wants_ticket_action"),
            "pending_action": values.get("pending_action"),
            "execution_result": _sanitize_execution_result_for_role(
                values.get("execution_result"),
                role,
                values.get("tool_traces"),
            ),
            "dev_handoff": _sanitize_dev_handoff_for_role(values.get("dev_handoff"), role),
            "citations_count": len(values.get("citations") or []),
            "citations": [
                {key: citation.get(key) for key in citation_keys}
                for citation in values.get("citations") or []
            ],
            "tool_traces": [
                _chat_event_data("tool_end", {key: trace.get(key) for key in trace_keys}, role)
                for trace in values.get("tool_traces") or []
            ],
            "usage": values.get("usage") or {"prompt_tokens": 0, "completion_tokens": 0},
        }

    # ============================================================
    # 4. 流式对话主接口（POST /api/chat/stream）
    # ============================================================
    @app.post("/api/chat/stream")
    async def chat_stream(
        req: ChatStreamRequest,
        _chat_user: AuthenticatedUser | None = Depends(get_optional_chat_user),
        operator: VerifiedOperator = Depends(get_verified_operator),
    ) -> StreamingResponse:
        thread_id = (req.thread_id or "").strip() or f"thread-{uuid.uuid4().hex[:12]}"
        trace_id = f"trace-{uuid.uuid4().hex[:12]}"
        turn_id = f"turn-{uuid.uuid4().hex[:12]}"
        retrieval_mode = req.resolved_retrieval_mode()
        workspace_id = req.workspace_id
        if workspace_id is None or operator.user_id is None:
            workspace_id = await resolve_workspace_id(workspace_id)

        if operator.user_id is not None:
            # P0-02 + P1-08 + P0-01：原子认领/续聊（防并发抢占、防接管历史无归属线程、强校验工作区一致）
            thread = await claim_or_update_user_thread(
                thread_id=thread_id,
                user_id=operator.user_id,
                owner_operator_id=operator.operator_id,
                requested_workspace_id=workspace_id,
                message=req.message,
            )
            workspace_id = thread["workspace_id"]
        else:
            # 匿名兼容路径：严禁触碰任何已有归属或已软删会话
            await ensure_thread_access(
                thread_id,
                current_user_id=None,
                require_exists=False,
            )

        async def _event_generator() -> AsyncIterator[str]:
            started = perf_counter()
            log_token = bind_log_context(
                thread_id=thread_id,
                trace_id=trace_id,
                operator_id=operator.operator_id,
                retrieval_mode=retrieval_mode,
            )
            log_event(
                logger,
                "chat.stream.start",
                query_len=len(req.message),
                retrieval_mode=retrieval_mode,
            )
            graph = get_compiled_graph()
            lf_trace, callbacks = langfuse_tracker.start_trace(
                trace_id=trace_id,
                name="wms_copilot.chat_stream",
                thread_id=thread_id,
                operator_id=operator.operator_id,
                input_payload={
                    "message": req.message,
                    "retrieval_mode": retrieval_mode,
                },
                tags=["chat_stream", retrieval_mode],
                metadata={
                    "thread_id": thread_id,
                    "trace_id": trace_id,
                    "retrieval_mode": retrieval_mode,
                    "llm_model": settings.llm_model,
                },
            )
            config: dict[str, Any] = {
                "configurable": {"thread_id": thread_id},
                "run_name": "wms_copilot_chat_stream",
                "metadata": {
                    "thread_id": thread_id,
                    "trace_id": trace_id,
                    "retrieval_mode": retrieval_mode,
                },
            }
            if callbacks:
                config["callbacks"] = callbacks

            initial_state: dict[str, Any] = {
                "messages": [HumanMessage(content=req.message)],
                # 新提问覆盖跨节点累积的轨迹，审批续跑仍沿用本轮状态。
                "tool_traces": Overwrite([]),
                "citations": [],
                "thread_id": thread_id,
                "turn_id": turn_id,
                "user_query": req.message,
                "retrieval_mode": retrieval_mode,
                "operator_id": operator.operator_id,
                "allowed_tenants": operator.allowed_tenants,
                "workspace_id": workspace_id,
                "user_id": operator.user_id,
                "user_role": operator.role,
                "data_scope": operator.data_scope,
                "bypass_l1": bool(req.bypass_l1),
            }

            interrupted = False
            final_output_for_trace: dict[str, Any] | None = None
            trace_level = "DEFAULT"
            trace_status_msg: str | None = None
            try:
                async with asyncio.timeout(settings.request_timeout_seconds):
                    async for mode_name, payload in graph.astream(
                        initial_state,
                        config=config,
                        stream_mode=["custom", "updates"],
                    ):
                        if mode_name == "custom" and isinstance(payload, dict):
                            ev = payload.get("event")
                            dt = payload.get("data")
                            if ev == "dev_handoff":
                                if operator.role not in _DEV_HANDOFF_ROLES:
                                    continue
                                dt = _sanitize_dev_handoff_for_role(dt, operator.role)
                                if dt is None:
                                    continue
                            if isinstance(ev, str) and isinstance(dt, dict):
                                yield _format_sse(ev, _chat_event_data(ev, dt, operator.role))
                        elif mode_name == "updates" and isinstance(payload, dict):
                            intr = _extract_interrupt_payload(payload)
                            if intr is not None and not interrupted:
                                interrupted = True
                                final_output_for_trace = {
                                    "status": "interrupted_for_approval",
                                    "action_type": intr.get("action_type"),
                                }
                                yield _format_sse("interrupt_approval", intr)

                if not interrupted:
                    final_state = await graph.aget_state(config)
                    values = dict(final_state.values or {}) if final_state else {}
                    usage = values.get("usage") or {
                        "prompt_tokens": 0,
                        "completion_tokens": 0,
                    }
                    usage_clean = {
                        "prompt_tokens": int(usage.get("prompt_tokens", 0)),
                        "completion_tokens": int(usage.get("completion_tokens", 0)),
                    }
                    final_output_for_trace = {
                        "status": "completed",
                        "route_intent": values.get("route_intent"),
                        "citations_count": len(values.get("citations") or []),
                        "answer_preview": str(values.get("final_answer") or "")[:400],
                        "usage": usage_clean,
                    }
                    if operator.user_id is not None:
                        try:
                            await touch_thread_preview(
                                thread_id,
                                operator.user_id,
                                str(values.get("final_answer") or "")[:120] or None,
                            )
                        except Exception:
                            pass
                    yield _format_sse(
                        "done",
                        {
                            "thread_id": thread_id,
                            "trace_id": trace_id,
                            "usage": usage_clean,
                        },
                    )
                log_event(
                    logger,
                    "chat.stream.finish",
                    interrupted=interrupted,
                    duration_ms=int(round((perf_counter() - started) * 1000)),
                )
            except TimeoutError:
                trace_level = "ERROR"
                trace_status_msg = f"request_timeout>{settings.request_timeout_seconds}s"
                log_event(
                    logger,
                    "chat.stream.timeout",
                    level=logging.WARNING,
                    timeout_seconds=settings.request_timeout_seconds,
                    duration_ms=int(round((perf_counter() - started) * 1000)),
                )
                yield _format_sse(
                    "error",
                    {
                        "code": "REQUEST_TIMEOUT",
                        "message": f"本次排查耗时超过 {int(settings.request_timeout_seconds)} 秒已触发超时保护，请精简单号或稍后重试。",
                        "thread_id": thread_id,
                    },
                )
            except Exception as exc:
                trace_level = "ERROR"
                trace_status_msg = f"{type(exc).__name__}: {exc}"
                log_event(
                    logger,
                    "chat.stream.error",
                    level=logging.ERROR,
                    error_type=type(exc).__name__,
                    error=str(exc),
                    duration_ms=int(round((perf_counter() - started) * 1000)),
                )
                err_msg = (
                    f"编排执行异常：{type(exc).__name__}: {exc}"
                    if operator.role in ("admin", "developer")
                    else "系统处理异常，请稍后重试或联系管理员核对。"
                )
                yield _format_sse(
                    "error",
                    {
                        "code": "AGENT_EXECUTION_ERROR",
                        "message": err_msg,
                        "thread_id": thread_id,
                    },
                )
            finally:
                await anyio.to_thread.run_sync(
                    lambda: langfuse_tracker.finish_trace(
                        lf_trace,
                        output_payload=final_output_for_trace,
                        level=trace_level,
                        status_message=trace_status_msg,
                    )
                )
                reset_log_context(log_token)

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
        _chat_user: AuthenticatedUser | None = Depends(get_optional_chat_user),
        operator: VerifiedOperator = Depends(get_verified_operator),
    ) -> StreamingResponse:
        # 强 IDOR 与历史会话隔离校验：
        # - 跨账号或匿名操作他人会话 -> 403；
        # - 已登录用户试图恢复无归属历史会话（chat_threads 无记录或 user_id IS NULL）-> 403！
        thread_meta = await ensure_thread_access(
            req.thread_id,
            current_user_id=operator.user_id,
            require_exists=False,
        )
        if operator.user_id is not None and thread_meta is None:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "UNOWNED_THREAD_FORBIDDEN",
                    "message": "无权恢复无归属历史会话的审批请求。",
                },
            )

        trace_id = f"trace-{uuid.uuid4().hex[:12]}"
        graph = get_compiled_graph()
        base_config: dict[str, Any] = {
            "configurable": {"thread_id": req.thread_id},
            "run_name": "wms_copilot_chat_resume",
            "metadata": {
                "thread_id": req.thread_id, "trace_id": trace_id,
                "decision": req.decision, "user_role": operator.role,
            },
        }

        # 前置核验 Checkpointer 中的权威挂起提案与操作人权限（P1-#1 收口）
        snapshot = await graph.aget_state(base_config)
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
            submitted_action_id=req.action_id,
            operator=operator,
        )
        if not ok:
            log_event(
                logger,
                "chat.resume.denied",
                level=logging.WARNING,
                thread_id=req.thread_id,
                operator_id=operator.operator_id,
                error_code=err_code,
            )
            status_code = 403 if err_code in {"TENANT_ACCESS_DENIED", "TENANT_TAMPERED", "ORDER_TAMPERED"} else 409
            raise HTTPException(
                status_code=status_code,
                detail={"code": err_code, "message": err_msg},
            )

        assert pending_action is not None
        auth_ticket_type = str(pending_action["payload"].get("ticket_type", "TICKET"))
        auth_action_id = str(pending_action.get("action_id") or auth_ticket_type)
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
                "idempotency_key": f"hitl:{req.thread_id}:{auth_action_id}",
            }
        )

        async def _resume_generator() -> AsyncIterator[str]:
            started = perf_counter()
            log_token = bind_log_context(
                thread_id=req.thread_id,
                trace_id=trace_id,
                operator_id=operator.operator_id,
                decision=req.decision,
            )
            log_event(
                logger,
                "chat.resume.start",
                decision=req.decision,
                ticket_type=auth_ticket_type,
            )
            lf_trace, callbacks = langfuse_tracker.start_trace(
                trace_id=trace_id,
                name="wms_copilot.chat_resume",
                thread_id=req.thread_id,
                operator_id=operator.operator_id,
                input_payload={
                    "decision": req.decision,
                    "ticket_type": auth_ticket_type,
                    "payload": sanitized_payload,
                },
                tags=["chat_resume", req.decision],
                metadata={
                    "thread_id": req.thread_id,
                    "trace_id": trace_id,
                    "decision": req.decision,
                },
            )
            run_config = dict(base_config)
            if callbacks:
                run_config["callbacks"] = callbacks

            final_output_for_trace: dict[str, Any] | None = None
            trace_level = "DEFAULT"
            trace_status_msg: str | None = None
            try:
                async with asyncio.timeout(settings.request_timeout_seconds):
                    async for mode_name, payload in graph.astream(
                        resume_command,
                        config=run_config,
                        stream_mode=["custom", "updates"],
                    ):
                        if mode_name == "custom" and isinstance(payload, dict):
                            ev = payload.get("event")
                            dt = payload.get("data")
                            if ev == "dev_handoff":
                                if operator.role not in _DEV_HANDOFF_ROLES:
                                    continue
                                dt = _sanitize_dev_handoff_for_role(dt, operator.role)
                                if dt is None:
                                    continue
                            if isinstance(ev, str) and isinstance(dt, dict):
                                yield _format_sse(ev, _chat_event_data(ev, dt, operator.role))

                final_state = await graph.aget_state(run_config)
                final_vals = dict(final_state.values or {}) if final_state else {}
                usage = final_vals.get("usage") or {
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                }
                usage_clean = {
                    "prompt_tokens": int(usage.get("prompt_tokens", 0)),
                    "completion_tokens": int(usage.get("completion_tokens", 0)),
                }
                final_output_for_trace = {
                    "status": "resumed",
                    "decision": req.decision,
                    "execution_result": final_vals.get("execution_result"),
                    "usage": usage_clean,
                }
                yield _format_sse(
                    "done",
                    {
                        "thread_id": req.thread_id,
                        "trace_id": trace_id,
                        "usage": usage_clean,
                    },
                )
                log_event(
                    logger,
                    "chat.resume.finish",
                    decision=req.decision,
                    duration_ms=int(round((perf_counter() - started) * 1000)),
                )
            except TimeoutError:
                trace_level = "ERROR"
                trace_status_msg = f"resume_timeout>{settings.request_timeout_seconds}s"
                log_event(
                    logger,
                    "chat.resume.timeout",
                    level=logging.WARNING,
                    timeout_seconds=settings.request_timeout_seconds,
                )
                yield _format_sse(
                    "error",
                    {
                        "code": "REQUEST_TIMEOUT",
                        "message": f"审批恢复耗时超过 {int(settings.request_timeout_seconds)} 秒，请刷新工单状态后再核对。",
                    },
                )
            except Exception as exc:
                trace_level = "ERROR"
                trace_status_msg = f"{type(exc).__name__}: {exc}"
                log_event(
                    logger,
                    "chat.resume.error",
                    level=logging.ERROR,
                    error_type=type(exc).__name__,
                    error=str(exc),
                )
                err_msg = (
                    f"审批恢复执行异常：{type(exc).__name__}: {exc}"
                    if operator.role in ("admin", "developer")
                    else "审批恢复异常，请刷新工单状态或联系管理员核对。"
                )
                yield _format_sse(
                    "error",
                    {
                        "code": "RESUME_EXECUTION_ERROR",
                        "message": err_msg,
                    },
                )
            finally:
                await anyio.to_thread.run_sync(
                    lambda: langfuse_tracker.finish_trace(
                        lf_trace,
                        output_payload=final_output_for_trace,
                        level=trace_level,
                        status_message=trace_status_msg,
                    )
                )
                reset_log_context(log_token)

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
