"""LangGraph 核心业务节点实现（路由 / 只读MCP排查 / Hybrid RAG / 提案 / HITL中断 / 写库执行 / 流式汇总）。"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from decimal import Decimal
from typing import Any

import httpx
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_openai import ChatOpenAI
from langgraph.config import get_stream_writer
from langgraph.types import interrupt

from wms_agent.config import settings
from wms_agent.db import db
from wms_agent.graph.state import AgentState
from wms_agent.graph.order_playbook import run_order_playbook, sanitize_playbook_for_operator
from wms_agent.graph.guards import (
    _BUSINESS_ENTITY_RE,
    _CODE_DIAGNOSE_HINTS,
    _DELEGATE_ACTION_RE,
    _DEMO_ENTITY_RE,
    _EXPLICIT_ACTION_PATTERNS,
    _EXPLICIT_TENANT_RE,
    _OPS_KEYWORD_HINTS,
    _PUBLIC_TOPIC_RE,
    _QUESTION_ACTION_GUARD_RE,
    _READ_ONLY_DENY_PATTERNS,
    _REAL_ORDER_NO_RE,
    _SQL_ANSWER_RE,
    _STRONG_ACTION_RE,
    _TOOL_TRUNCATION_SUFFIX,
    _check_missing_tenant_prompt,
    _check_tenant_allowed,
    _compact_sharding_rules,
    _compact_tool_message,
    _extract_tenant_supplement,
    _flush_operator_line_buffer,
    _flush_support_line_buffer,
    _flush_tech_line_buffer,
    _hide_operator_technical_details,
    _prev_human_query,
    _resolve_bound_tenants,
    _sanitize_internal_runtime_leak,
    _sanitize_support_answer_sections,
    SOURCE_BODY_CODE_TOOLS,
    SUPPORT_ALLOWED_CODE_TOOLS,
    project_code_result_for_support,
    classify_fast_route,
    detect_route_intent,
    detect_wants_ticket_action,
    enforce_route_permissions,
    is_code_flow_query,
    is_followup_live_query,
    is_pure_system_mechanism_query,
    merge_conversation_slots,
    should_bypass_l1_short_circuit,
)
from wms_agent.rag.schema_catalog import (
    format_schema_hints_for_prompt,
    search_relevant_schema,
)
from wms_agent.graph.prompts import (
    _DEVELOPER_SYNTHESIS_RULE,
    _DIAGNOSE_SYSTEM_PROMPT,
    _OPERATOR_RETRY_ANSWER,
    _OPERATOR_SYNTHESIS_RULE,
    _OPERATOR_SYSTEM_PHRASES,
    _SUPPORT_SYNTHESIS_RULE,
    _SYNTHESIS_BUSINESS_AUDIENCE_RULE,
    _SYNTHESIS_COMMON_BASE,
    _SYNTHESIS_EVIDENCE_RULE,
    _SYNTHESIZE_SYSTEM_PROMPT,
    _SYSTEM_MECHANISM_SYNTHESIS_PROMPT,
    _TECHNICAL_SYNTHESIS_RULE,
)
from wms_agent.mcp_client import (
    CODE_CHAT_TOOL_SCHEMAS,
    CODE_READ_TOOLS,
    DATASOURCE_CHAT_TOOL_SCHEMAS,
    DATASOURCE_READ_TOOLS,
    mcp_client,
)
from wms_agent.observability import log_event
from wms_agent.rag.case_retriever import (
    check_case_capture_suggestion,
    normalize_query_pattern,
    record_query_analytics,
    search_l1_case,
)
from wms_agent.rag.retriever import RetrievalMode, retriever

logger = logging.getLogger("wms_agent.graph.nodes")


def _emit(event: str, data: dict[str, Any]) -> None:
    """通过 LangGraph custom stream 向 FastAPI SSE 网关实时推送结构化事件。"""
    try:
        writer = get_stream_writer()
        writer({"event": event, "data": data})
    except Exception:
        # 单元测试直接调用节点函数而未经过 stream 时静默跳过
        pass


def _extract_usage(message: Any) -> dict[str, int]:
    """从 LangChain AIMessage 中兼容提取 Token 统计。"""
    prompt_t = 0
    completion_t = 0
    usage_meta = getattr(message, "usage_metadata", None)
    if isinstance(usage_meta, dict):
        prompt_t = int(usage_meta.get("input_tokens", 0) or 0)
        completion_t = int(usage_meta.get("output_tokens", 0) or 0)
    else:
        resp_meta = getattr(message, "response_metadata", None) or {}
        tok = resp_meta.get("token_usage") or {}
        if isinstance(tok, dict):
            prompt_t = int(tok.get("prompt_tokens", 0) or 0)
            completion_t = int(tok.get("completion_tokens", 0) or 0)
    return {"prompt_tokens": prompt_t, "completion_tokens": completion_t}


_llm_http_client: httpx.AsyncClient | None = None
_llm_http_client_loop: asyncio.AbstractEventLoop | None = None


def _get_llm_http_client() -> httpx.AsyncClient | None:
    """获取按事件循环隔离的 LLM 持久 HTTPS 连接池（复用 Keep-Alive 减少 TLS 握手耗时）。"""
    global _llm_http_client, _llm_http_client_loop
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    if (
        _llm_http_client is None
        or _llm_http_client.is_closed
        or _llm_http_client_loop is not loop
    ):
        _llm_http_client = httpx.AsyncClient(
            timeout=httpx.Timeout(settings.llm_timeout_seconds, connect=10.0),
            limits=httpx.Limits(
                max_connections=32,
                max_keepalive_connections=16,
                keepalive_expiry=60.0,
            ),
        )
        _llm_http_client_loop = loop
    return _llm_http_client


async def close_llm_http_client() -> None:
    """优雅关闭当前事件循环下复用的 LLM HTTP 连接池。"""
    global _llm_http_client, _llm_http_client_loop
    client = _llm_http_client
    loop = _llm_http_client_loop
    _llm_http_client = None
    _llm_http_client_loop = None
    if client is not None and not client.is_closed:
        try:
            if loop is asyncio.get_running_loop():
                await client.aclose()
        except Exception:
            pass


def _build_llm(
    *,
    streaming: bool = False,
    temperature: float | None = None,
    max_tokens: int | None = None,
) -> ChatOpenAI:
    extra_body: dict[str, Any] = {}
    if not settings.llm_enable_thinking:
        extra_body["enable_thinking"] = False
    kwargs: dict[str, Any] = {
        "base_url": settings.llm_base_url,
        "api_key": settings.llm_api_key,
        "model": settings.llm_model,
        "temperature": settings.llm_temperature if temperature is None else temperature,
        "streaming": streaming,
        "timeout": settings.llm_timeout_seconds,
        "max_retries": 1,
        "stream_usage": streaming,
    }
    http_async_client = _get_llm_http_client()
    if http_async_client is not None:
        kwargs["http_async_client"] = http_async_client
    if extra_body:
        kwargs["extra_body"] = extra_body
    if max_tokens is not None:
        kwargs["max_tokens"] = max_tokens
    return ChatOpenAI(**kwargs)


_LIVE_ORDER_NO_RE = re.compile(
    r"[A-Za-z0-9_-]*[A-Za-z][A-Za-z0-9_-]*\d[A-Za-z0-9_-]{3,}|"
    r"[A-Za-z0-9_-]*\d[A-Za-z0-9_-]*[A-Za-z][A-Za-z0-9_-]{3,}"
)
_LIVE_TENANT_RE = re.compile(
    r"(?:服务商|租户|supplierId|supplier_id)\s*[:：=]?\s*\d+"
)
_LIVE_STATUS_KEYWORDS = (
    "现在",
    "当前",
    "最新",
    "查一下",
    "重新查",
    "再查",
    "还是不对",
    "为什么没",
    "为什么失败",
    "处理进度",
    "卡在",
    "这单",
)


def _should_bypass_l1_for_live_query(query: str) -> bool:
    """实时订单/状态追问应绕过 L1 案例短路，走活数据排查。"""
    if not query:
        return False
    if _LIVE_ORDER_NO_RE.search(query):
        return True
    if _LIVE_TENANT_RE.search(query):
        return True
    if any(kw in query for kw in _LIVE_STATUS_KEYWORDS):
        return True
    if _CODE_DIAGNOSE_HINTS.search(query):
        return True
    if detect_wants_ticket_action(query):
        return True
    return False


async def case_short_circuit_node(state: AgentState) -> dict[str, Any]:
    started_at = time.monotonic()
    query = state.get("user_query", "").strip()
    workspace_id = state.get("workspace_id")
    if state.get("bypass_l1") or state.get("missing_tenant_prompt") or workspace_id is None or not query or should_bypass_l1_short_circuit(query):
        return {"l1_hit_case": None}
    if _should_bypass_l1_for_live_query(query):
        return {"l1_hit_case": None}

    case = await search_l1_case(query, workspace_id, settings.l1_short_circuit_threshold)
    if case is None:
        return {"l1_hit_case": None}

    try:
        updated = await db.fetch_one(
            """
            UPDATE resolved_cases SET hit_count = hit_count + 1
            WHERE id = %s AND workspace_id = %s AND status = 'published'
            RETURNING hit_count
            """,
            (case["id"], workspace_id),
        )
    except Exception:
        logger.warning("更新案例命中次数失败，继续常规处理", exc_info=True)
        return {"l1_hit_case": None}
    if updated is None:
        return {"l1_hit_case": None}

    log_id = await record_query_analytics(
        workspace_id=workspace_id,
        query=query,
        thread_id=state.get("thread_id"),
        user_id=state.get("user_id"),
        hit_case_id=case["id"],
        l1_short_circuited=True,
        latency_ms=int((time.monotonic() - started_at) * 1000),
    )
    notes = case["notes_preview"]
    hit = {
        "case_id": case["id"],
        "title": case["title"],
        "category": case["category"],
        "similarity": case["score"],
        "hit_count": updated["hit_count"],
        "query_log_id": log_id,
        "notes_preview": notes,
    }
    _emit(
        "node_status",
        {"node": "case_short_circuit_node", "status": "done", "label": "已匹配已发布案例"},
    )
    _emit("case_hit", hit)
    chunks = [case["resolution"]]
    if notes:
        chunks.append("\n\n**最新批注**\n")
        chunks.extend(f"\n- {note['content']}" for note in notes)
    for chunk in chunks:
        _emit("token", {"content": chunk})

    answer = "".join(chunks)
    return {
        "final_answer": answer,
        "messages": [AIMessage(content=answer)],
        "l1_hit_case": hit,
        "citations": [],
        "pending_action": None,
        "approval_decision": None,
        "execution_result": None,
    }


# ============================================================
# Node 1: router_node（意图路由与写提案门控）
# ============================================================


async def _workspace_has_real_sources(workspace_id: int | None) -> bool:
    if workspace_id is None:
        return False
    rows = await db.fetch_all(
        """
        SELECT 1 FROM workspace_repos WHERE workspace_id = %s AND is_active = TRUE
        UNION ALL
        SELECT 1 FROM workspace_datasources WHERE workspace_id = %s AND is_active = TRUE
        LIMIT 1
        """,
        (workspace_id, workspace_id),
    )
    return bool(rows)


_SEMANTIC_ROUTES = ("code_flow", "ops_diagnose", "rule_only", "clarify")


def _extract_recent_history(messages: Any, *, limit: int = 4, max_chars: int = 120) -> list[str]:
    """取最近 4 条消息里的简短文本，覆盖近两轮对话。"""
    try:
        recent = list(messages or [])[-limit:]
    except TypeError:
        return []
    texts: list[str] = []
    for msg in recent:
        content = getattr(msg, "content", None)
        if content is None and isinstance(msg, dict):
            content = msg.get("content")
        if isinstance(content, list):
            chunks: list[str] = []
            for part in content:
                if isinstance(part, str):
                    chunks.append(part)
                elif isinstance(part, dict):
                    chunks.append(str(part.get("text") or part.get("content") or ""))
            text = " ".join(chunks)
        else:
            text = str(content or "")
        text = " ".join(text.split()).strip()
        if not text:
            continue
        if len(text) > max_chars:
            text = text[:max_chars]
        texts.append(text)
    return texts


def _loads_route_json(text: str) -> Any:
    """剥离 ```json 代码块后解析路由 JSON。"""
    raw = (text or "").strip()
    fenced = re.search(r"```(?:json)?\s*([\s\S]*?)```", raw, flags=re.IGNORECASE)
    if fenced:
        raw = fenced.group(1).strip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        start = raw.find("{")
        end = raw.rfind("}")
        if start >= 0 and end > start:
            return json.loads(raw[start : end + 1])
        raise


def _message_text(message: Any) -> str:
    content = getattr(message, "content", "")
    if isinstance(content, list):
        chunks: list[str] = []
        for part in content:
            if isinstance(part, str):
                chunks.append(part)
            elif isinstance(part, dict):
                chunks.append(str(part.get("text") or part.get("content") or ""))
        return "".join(chunks).strip()
    return str(content or "").strip()


async def _get_workspace_capabilities(workspace_id: int | None) -> tuple[bool, bool, bool]:
    """返回 (has_active_repos, has_datasources, has_kb_docs)。查询失败时对应能力降级为 False。"""
    if workspace_id is None:
        return (False, False, True)
    has_active_repos = False
    has_datasources = False
    try:
        repo_row = await db.fetch_one(
            "SELECT 1 FROM workspace_repos WHERE workspace_id = %s AND is_active = TRUE LIMIT 1",
            (workspace_id,),
        )
        has_active_repos = bool(repo_row)
    except Exception:
        logger.warning("查询工作区代码仓失败，按未接入处理", exc_info=True)
        has_active_repos = False
    try:
        datasource_row = await db.fetch_one(
            "SELECT 1 FROM workspace_datasources WHERE workspace_id = %s AND is_active = TRUE LIMIT 1",
            (workspace_id,),
        )
        has_datasources = bool(datasource_row)
    except Exception:
        logger.warning("查询工作区数据源失败，按未接入处理", exc_info=True)
        has_datasources = False
    has_kb_docs = not (has_active_repos or has_datasources)
    return (has_active_repos, has_datasources, has_kb_docs)


async def _semantic_route_with_llm(
    query: str,
    recent_history: list[str],
    *,
    role: str,
    has_active_repos: bool,
    has_datasources: bool,
    has_kb_docs: bool,
) -> tuple[dict[str, Any] | None, dict[str, int]]:
    """用低温度短输出做语义路由。超时或 JSON 不合法时返回 (None, usage)，不向外抛异常。"""
    usage = {"prompt_tokens": 0, "completion_tokens": 0}
    history_text = "\n".join(f"{idx}. {item}" for idx, item in enumerate(recent_history, start=1)) or "（无）"
    capability = (
        f"代码仓={'已接入' if has_active_repos else '未接入'}；"
        f"业务数据源={'已接入' if has_datasources else '未接入'}；"
        f"规章知识库={'可用' if has_kb_docs else '不可用'}"
    )
    system_prompt = (
        "你是跨境云仓运维助手的意图路由器。只输出一个 JSON 对象，不要输出解释或其他文字。\n"
        "route 只能是以下 4 个值之一：\n"
        "- code_flow：查前端/后端代码实现、按钮接口调用、状态流转逻辑\n"
        "- ops_diagnose：排查具体单据/数据异常/查库+查码\n"
        "- rule_only：纯业务规章/赔付标准/SOP\n"
        "- clarify：信息不足需追问澄清\n"
        "输出字段：route、confidence（0 到 1 的小数）、reason（简短中文）、"
        'clarify_question（仅 clarify 时填写追问，否则空字符串）。\n'
        '示例：{"route":"ops_diagnose","confidence":0.86,"reason":"用户在查具体单据异常","clarify_question":""}'
    )
    user_content = (
        f"用户角色：{role}\n"
        f"工作区能力画像：{capability}\n"
        f"近轮对话：\n{history_text}\n"
        f"当前问题：{query}"
    )
    try:
        llm = _build_llm(streaming=False, temperature=0.0, max_tokens=180)
        ai_msg = await asyncio.wait_for(
            llm.ainvoke(
                [
                    SystemMessage(content=system_prompt),
                    HumanMessage(content=user_content),
                ]
            ),
            timeout=4.5,
        )
        usage = _extract_usage(ai_msg)
        parsed = _loads_route_json(_message_text(ai_msg))
        if not isinstance(parsed, dict):
            logger.warning("语义路由返回的不是 JSON 对象")
            return None, usage
        route = parsed.get("route")
        if route not in _SEMANTIC_ROUTES:
            logger.warning("语义路由 route 不在允许范围内: %s", route)
            return None, usage
        confidence = float(parsed.get("confidence", 0.0))
        raw_clarify = parsed.get("clarify_question")
        clarify_q = raw_clarify.strip() if isinstance(raw_clarify, str) and raw_clarify.strip() else None
        return {
            "route": route,
            "confidence": confidence,
            "reason": str(parsed.get("reason") or ""),
            "clarify_question": clarify_q,
        }, usage
    except TimeoutError:
        logger.warning("语义路由超时，改为降级路由")
        return None, usage
    except Exception:
        logger.warning("语义路由解析失败，改为降级路由", exc_info=True)
        return None, usage


async def router_node(
    state: AgentState,
    config: RunnableConfig = {},
) -> dict[str, Any]:
    _emit(
        "node_status",
        {"node": "router_node", "status": "running", "label": "正在分析运维意图与排障路径..."},
    )
    query = state.get("user_query", "").strip()
    if not query and state.get("messages"):
        last = state["messages"][-1]
        query = str(getattr(last, "content", "")).strip()

    # 多轮补租户与会话槽位继承：合并服务商/单号等上下文，避免“服务是 1008”掉入 rule_only。
    role = str((config.get("metadata") or {}).get("user_role") or state.get("user_role") or "operator")
    bound_tenants = _resolve_bound_tenants(state.get("data_scope"), state.get("allowed_tenants"))
    prev_slots = dict(state.get("conversation_slots") or {})
    if state.get("missing_tenant_prompt") and not prev_slots.get("pending_query"):
        prev_q = _prev_human_query(state.get("messages"), current_query=query)
        if prev_q:
            prev_slots["pending_query"] = prev_q
    next_slots, query = merge_conversation_slots(
        prev_slots,
        query,
        bound_tenants,
        role,
        bool(state.get("missing_tenant_prompt")),
    )
    unauthorized_tenant = next_slots.pop("_unauthorized_tenant", None)
    if unauthorized_tenant:
        next_slots.clear()
        allowed_text = (
            "、".join(f"`{t}`" for t in bound_tenants) if bound_tenants else "已授权范围"
        )
        reject_msg = (
            f"当前账号无权查询服务商/租户 `{unauthorized_tenant}` 的数据，已按租户隔离策略拦截。"
            f"请仅使用已授权服务商（{allowed_text}）重试。"
        )
        _emit(
            "node_status",
            {"node": "router_node", "status": "done", "label": "已拦截未授权租户访问"},
        )
        _emit("token", {"content": reject_msg})
        return {
            "user_query": query,
            "final_answer": reject_msg,
            "messages": [AIMessage(content=reject_msg)],
            "clarify_prompt": reject_msg,
            "missing_tenant_prompt": None,
            "diagnose_mode": "full",
            "route_intent": "rule_only",
            "route_decision": {
                "route": "clarify",
                "source": "tenant_guard",
                "confidence": 1.0,
                "reason": "未授权租户越权拦截",
            },
            "wants_ticket_action": False,
            "needs_rag": False,
            "rule_kb_short_circuit": False,
            "conversation_slots": {},
            "order_context": {},
            "pending_action": None,
            "approval_decision": None,
            "execution_result": None,
        }

    if is_followup_live_query(query):
        prev_query = _prev_human_query(state.get("messages"), current_query=query)
        if prev_query and detect_route_intent(prev_query) == "ops_diagnose":
            query = f"{prev_query}（追问：{query}）"

    recent_history = _extract_recent_history(state.get("messages"))
    has_active_repos, has_datasources, has_kb_docs = await _get_workspace_capabilities(
        state.get("workspace_id")
    )
    llm_usage: dict[str, int] | None = None
    fast = classify_fast_route(
        query,
        role=role,
        has_active_repos=has_active_repos,
        has_datasources=has_datasources,
        has_kb_docs=has_kb_docs,
    )
    if fast is not None:
        decision = fast
    else:
        result, llm_usage = await _semantic_route_with_llm(
            query,
            recent_history,
            role=role,
            has_active_repos=has_active_repos,
            has_datasources=has_datasources,
            has_kb_docs=has_kb_docs,
        )
        if result is not None and float(result.get("confidence", 0.0)) >= 0.6:
            decision = {
                "route": result.get("route"),
                "source": "llm",
                "confidence": float(result.get("confidence", 0.0)),
                "reason": result.get("reason") or "",
                "clarify_question": result.get("clarify_question"),
            }
        else:
            if (
                role in ("admin", "developer")
                and has_active_repos
                and is_code_flow_query(query)
            ):
                raw_route = "code_flow"
            elif has_kb_docs:
                raw_route = "rule_only"
            else:
                raw_route = "clarify"
            decision = {
                "route": raw_route,
                "source": "fallback",
                "confidence": 0.0,
                "reason": "语义路由降级",
            }

    enforced = enforce_route_permissions(
        decision["route"],
        role=role,
        has_active_repos=has_active_repos,
        has_datasources=has_datasources,
        has_kb_docs=has_kb_docs,
        query=query,
        clarify_question=decision.get("clarify_question"),
    )
    route_intent = enforced["route_intent"]
    diagnose_mode = enforced["diagnose_mode"]
    clarify_prompt = enforced["clarify_prompt"]
    wants_action = detect_wants_ticket_action(query)

    if clarify_prompt:
        _emit(
            "node_status",
            {"node": "router_node", "status": "done", "label": "需要补充排查信息"},
        )
        _emit("token", {"content": clarify_prompt})
        clarify_state: dict[str, Any] = {
            "user_query": query,
            "final_answer": clarify_prompt,
            "messages": [AIMessage(content=clarify_prompt)],
            "clarify_prompt": clarify_prompt,
            "missing_tenant_prompt": None,
            "diagnose_mode": "full",
            "route_intent": route_intent,
            "route_decision": decision,
            "wants_ticket_action": False,
            "needs_rag": False,
            "rule_kb_short_circuit": False,
            "conversation_slots": next_slots,
            "order_context": {},
            "pending_action": None,
            "approval_decision": None,
            "execution_result": None,
        }
        if llm_usage is not None:
            clarify_state["usage"] = llm_usage
        return clarify_state

    missing_tenant_prompt = _check_missing_tenant_prompt(
        query=query,
        role=role,
        data_scope=state.get("data_scope"),
        allowed_tenants=state.get("allowed_tenants"),
        route_intent=route_intent,
        diagnose_mode=diagnose_mode,
    )
    if missing_tenant_prompt:
        _emit(
            "node_status",
            {"node": "router_node", "status": "done", "label": "需要补充服务商/租户 ID 后再继续排查"},
        )
        _emit("token", {"content": missing_tenant_prompt})
        missing_state: dict[str, Any] = {
            "user_query": query,
            "route_intent": route_intent,
            "diagnose_mode": diagnose_mode,
            "clarify_prompt": None,
            "route_decision": decision,
            "wants_ticket_action": wants_action,
            "needs_rag": False,
            "rule_kb_short_circuit": False,
            "missing_tenant_prompt": missing_tenant_prompt,
            "conversation_slots": next_slots,
            "final_answer": missing_tenant_prompt,
            "messages": [AIMessage(content=missing_tenant_prompt)],
            "order_context": {},
            "pending_action": None,
            "approval_decision": None,
            "execution_result": None,
        }
        if llm_usage is not None:
            missing_state["usage"] = llm_usage
        return missing_state

    if diagnose_mode == "code_only":
        label = "准备追踪代码逻辑与调用链"
    elif route_intent == "rule_only":
        label = "准备检索规则文档"
    elif wants_action:
        label = "识别为云仓排障并含工单提案诉求，准备只读排查 + 规则核验"
    else:
        label = "准备查询业务数据"
    _emit("node_status", {"node": "router_node", "status": "done", "label": label})

    routed_state: dict[str, Any] = {
        "user_query": query,
        "route_intent": route_intent,
        "diagnose_mode": diagnose_mode,
        "clarify_prompt": None,
        "route_decision": decision,
        "wants_ticket_action": wants_action,
        "needs_rag": True,
        "rule_kb_short_circuit": False,
        "missing_tenant_prompt": None,
        "conversation_slots": next_slots,
        "order_context": {},
        "pending_action": None,
        "approval_decision": None,
        "execution_result": None,
    }
    if llm_usage is not None:
        routed_state["usage"] = llm_usage
    return routed_state


# ============================================================
# Node 2: diagnose_agent_node（通过只读 MCP 工具排障）
# ============================================================


def _estimate_diagnose_max_steps(
    query: str,
    role: str | None,
    *,
    has_datasources: bool,
    has_repos: bool,
    is_demo_query: bool,
) -> int:
    """按问题复杂度、角色权限与可用数据源/代码仓动态估算排查最大步数。"""
    if (not has_datasources and not has_repos) or is_demo_query:
        return 4

    q = query or ""
    complex_keywords = (
        "原因",
        "为什么",
        "怎么算",
        "异常",
        "失败",
        "报错",
        "卡单",
        "未同步",
        "日志",
        "时区",
        "跨仓",
        "链路",
        "排查",
    )
    entity_groups = (
        ("订单", "单号", "出库单", "入库单"),
        ("运单", "物流", "轨迹", "面单", "承运商"),
        ("仓库", "库位", "库存", "波次", "拣货"),
        ("费用", "账单", "计费", "结算", "赔付"),
        ("租户", "客户", "货主"),
    )
    entity_hits = sum(1 for group in entity_groups if any(k in q for k in group))

    if any(k in q for k in complex_keywords) or entity_hits >= 2:
        if role == "operator":
            return 7
        if role == "support":
            return 8
        if role in ("admin", "developer"):
            return 12
        return 6

    medium_keywords = (
        "仓库",
        "物流",
        "运单",
        "费用",
        "账单",
        "库存",
        "明细",
        "对比",
        "核对",
    )
    if any(k in q for k in medium_keywords):
        if role == "operator":
            return 6
        if role == "support":
            return 7
        if role in ("admin", "developer"):
            return 9
        return 5

    if role == "operator":
        return 4
    if role == "support":
        if has_datasources and _REAL_ORDER_NO_RE.search(q):
            return 6
        return 5
    if role in ("admin", "developer"):
        return 6
    return 4


async def diagnose_agent_node(
    state: AgentState,
    config: RunnableConfig = {},
) -> dict[str, Any]:
    started_at = time.monotonic()
    soft_deadline = started_at + max(25.0, float(settings.request_timeout_seconds) - 25.0)
    _emit(
        "node_status",
        {"node": "diagnose_agent_node", "status": "running", "label": "正在查询业务数据…"},
    )

    query = state["user_query"]
    is_demo_query = bool(_DEMO_ENTITY_RE.search(query))
    read_schemas = await mcp_client.list_read_only_tool_schemas()
    workspace_id = state.get("workspace_id")
    scope_context = state.get("data_scope")
    role = (config.get("metadata") or {}).get("user_role", state.get("user_role"))
    can_direct_code_only = role in ("admin", "developer")
    can_internal_code_read = (
        role in ("admin", "developer", "support", "operator")
        and workspace_id is not None
        and state.get("user_id") is not None
        and scope_context is not None
    )
    diagnose_mode = state.get("diagnose_mode")
    if diagnose_mode == "code_only":
        # 路由已判纯代码追踪；这里只保留角色硬权限，避免无读码权限被上一轮状态带入。
        code_only_mode = can_direct_code_only
    elif diagnose_mode == "full":
        code_only_mode = False
    else:
        # 未传 diagnose_mode 时沿用原问句判定，兼容直接调用本节点的旧单测。
        code_only_mode = (
            can_direct_code_only
            and is_code_flow_query(query)
            and not _BUSINESS_ENTITY_RE.search(query)
            and not _REAL_ORDER_NO_RE.search(query)
            and not _EXPLICIT_TENANT_RE.search(query)
        )
    datasources: dict[int, dict[str, Any]] = {}
    if (
        not code_only_mode
        and workspace_id is not None
        and state.get("user_id") is not None
        and scope_context is not None
    ):
        rows = await db.fetch_all(
            """
            SELECT id, name, engine, max_rows, sharding_rules FROM workspace_datasources
            WHERE workspace_id = %s AND is_active = TRUE
            ORDER BY id
            """,
            (workspace_id,),
        )
        datasources = {
            row["id"]: {
                "id": row["id"],
                "name": row["name"],
                "engine": row["engine"],
                "max_rows": row.get("max_rows"),
                "sharding_rules": _compact_sharding_rules(row["sharding_rules"] or {}),
                "raw_sharding_rules": row["sharding_rules"] or {},
            }
            for row in rows
        }
        if not is_demo_query:
            datasources = {
                k: v
                for k, v in datasources.items()
                if "demo" not in str(v.get("name") or "").lower()
            }
    repos: dict[int, dict[str, Any]] = {}
    workspace_repos_state = "loaded_empty"
    if can_internal_code_read and workspace_id is not None:
        try:
            repo_rows = await db.fetch_all(
                """
                SELECT id, name, language_stack, COALESCE(index_meta->>'description', '') AS description
                FROM workspace_repos
                WHERE workspace_id = %s AND is_active = TRUE
                ORDER BY id
                """,
                (workspace_id,),
            )
            repos = {
                int(row["id"]): {
                    "id": int(row["id"]),
                    "name": row["name"],
                    "language_stack": row.get("language_stack") or "auto",
                    "description": str(
                        row.get("description")
                        if row.get("description") is not None
                        else ((row.get("index_meta") or {}).get("description") or "")
                    ),
                }
                for row in repo_rows
            }
            workspace_repos_state = "loaded_with_repos" if repos else "loaded_empty"
        except Exception:
            logger.warning("查询工作区代码仓失败，标记为 load_failed", exc_info=True)
            repos = {}
            workspace_repos_state = "load_failed"
    system_prompt = _DIAGNOSE_SYSTEM_PROMPT
    if datasources:
        datasources_for_prompt = [
            {k: v for k, v in ds.items() if k != "raw_sharding_rules"}
            for ds in datasources.values()
        ]
        system_prompt += (
            "\n\n【当前工作区已启用的数据源】\n"
            + json.dumps(datasources_for_prompt, ensure_ascii=False)
            + "\n严禁使用 `SELECT *`（必须显式列出必要字段，避免触发 `G2_SELECT_STAR`）。"
            "\n工作区业务数据优先从适用的数据源查证。先查看表和字段，再用对应数据库方言编写只读 SELECT。"
            "SQL 中的 `LIMIT` 严禁超过对应数据源的 `max_rows` 上限（建议默认 `LIMIT 10~20`），避免触发 `G2_LIMIT_EXCEEDED`。"
            "按分表规则及其中的 scope_rules，在每个相关表上添加账号范围的精确过滤条件。"
            "\n【分表与查表规则】"
            "严禁手写 `SELECT ... FROM information_schema`（会被安全护栏拦截）；"
            "查大库或分表前，必须调用 `inspect_datasource_schema(datasource_id, table_pattern=\"表名前缀\")` 精准定位目标表与字段。"
            "分表取余规则：业务表常按 `supplierId` 分表——分 100 张表的按 `supplierId % 100` 取余"
            "（如 `supplierId=1008` 对应后缀 `8`，即 `tb_task_order8` / `tb_ordertask_log8`），"
            "只分 10 张表的按 `supplierId % 10` 取余（后缀 `0..9`）；"
            "必须先用 `inspect_datasource_schema` 带 `table_pattern` 确认该表是 100 分表、10 分表还是单表，再精准查询命中的那张表。"
            "\n【大表/日志库查询铁律】查询 wms_log、wms_queue、wms_task、wms_stock、wms_report、wms_timer 等库前，"
            "先查表结构确认索引列、时间列与分表规则。严禁无条件全表扫描或 LIKE '%...%' 前导通配符扫描，"
            "必须用精确索引列（单号、业务 ID、主键）过滤，或限定明确时间窗口并设置小 LIMIT（如 10~20）。"
            "大文本报文只选必要字段，或用 LEFT(col, 800) 截断，严禁用 SELECT * 拉取巨型报文。"
            "优先从日志库核对外部请求入参与执行步骤，用真实数据缩小分支范围，再读对应源码。"
            "\n【真实单号查证优先级】真实业务单号（非 CB2026.../YT.../SKU-WH- 等 Demo 单号）严禁先调用内置 Demo 工具，"
            "直接查已启用的真实业务数据源；主订单表返回 0 条时，第二步必须优先查 `wms-log` 日志库对应分表（如 `tb_ordertask_log{supplierId % 100}`），再按需查历史归档表，避免在历史表母表或未知字段上空耗步数，"
            "查询物流轨迹/签收/退回状态时，若订单主表或历史表（`tb_trackinfo*`）返回 0 条，必须优先查 `wms-log` 的轨迹日志分表 `tb_get_trackinfo_log{supplierId % 100}`（严格携带 `supplierId` 租户精确过滤与单号/运单号精确条件），"
            "绝不可未查日志表就直接下结论“订单不存在”，更不可在没查明真实表/日志前盲目去代码仓搜无关中文词；"
            "研发/技术角色明确要求“结合代码仓定位方法分支”时，查完日志/库表拿到事实后，应继续按代码定位规则"
            "调用代码工具定位真实方法分支，不要查完日志就直接 DONE。"
            "\n【账号数据范围】\n" + json.dumps(scope_context, ensure_ascii=False)
        )
        bound_tenants = _resolve_bound_tenants(scope_context, state.get("allowed_tenants"))
        if role == "operator" and len(bound_tenants) == 1:
            system_prompt += (
                f"\n当前运营仅绑定唯一租户 `{bound_tenants[0]}`，用户未显式提及租户时默认按该租户过滤。"
            )
        if not is_demo_query:
            read_schemas = [*DATASOURCE_CHAT_TOOL_SCHEMAS]
        else:
            read_schemas = [*read_schemas, *DATASOURCE_CHAT_TOOL_SCHEMAS]
    if repos:
        system_prompt += (
            "\n\n【当前工作区已启用的代码仓库】\n"
            + json.dumps(list(repos.values()), ensure_ascii=False)
            + "\n排查源码逻辑、报错堆栈或配置问题时，优先调用代码工具搜索符号或读取文件切片。"
        )
        system_prompt += (
            "\n接口触发链、纯后台定时抽历史表链、多任务接力链均可能独立成立，不能预设入口是 web/api。"
            "先查业务库或日志库确认事实与实际分支。"
            "查哪些业务代码读写某张表时，优先调用 trace_table_code_lineage，动态分表时留意 ${ordertables} 等占位符。"
            "查方法的上游调用方或下游被调方法时，优先调用 query_call_graph。"
            "若上述图谱工具返回 not_built、corrupted 或空结果，自动改用 trace_cross_repo_flow 追踪表读写或用 search_code_symbol 搜索方法。"
            "排查其他跨仓库、后台定时任务或队列流转问题时，"
            "优先调用 trace_cross_repo_flow，按目标表名、字段或错误码逆向定位跨仓读写方，"
            "再用 read_code_slice 精读，以表名、MQ Topic、URL 为线索逐层追踪。"
            "需要查看业务方法（如 orderService.validateOrder、checkStock）的定义时，"
            "优先调用 locate_symbol_definition，传入 ClassName.methodName、方法名、类名或 MyBatis SQL id，"
            "一步直达定义并获取含注解的方法体，避免先用 search_code_symbol 再用 read_code_slice。"
            "切片返回 has_more=true 时按 next_start_line 连续翻页，留意多数据源切换注解（如 @DS）、AOP 切面、事务与拦截器。"
            "综合核查五类根因：代码逻辑、外部入参异常、服务重启导致状态悬挂、Redis 或本地缓存脏数据、"
            "异步队列积压或多数据源切库。无证据不得归咎于代码缺陷。"
            "\n【代码定位硬约束】日志 title 是代码写死的文案，content 往往由拼接生成，严禁原地连搜中文报错文案。"
            "\n按输入条件选工具："
            "① 有单号/业务异常时，先查库或日志拿到真实表名/字段，再调用 `trace_table_code_lineage`、`query_call_graph` 或 `locate_symbol_definition`；"
            "② 纯问流程且暂无表名时，可先用模块名或英文入口关键词定位；"
            "③ 连续 2 次搜索返回空结果时必须立即切换搜索维度（真实表名 → 英文类名/方法名 → 接口路径/错误码），严禁原地重复搜同类中文耗尽步数。"
        )
        visible_code_schemas = (
            [*CODE_CHAT_TOOL_SCHEMAS]
            if role in ("admin", "developer")
            else (
                [
                    s
                    for s in CODE_CHAT_TOOL_SCHEMAS
                    if (s.get("function") or {}).get("name") in SUPPORT_ALLOWED_CODE_TOOLS
                ]
                if role == "support"
                else []
            )
        )
        if code_only_mode:
            read_schemas = visible_code_schemas
        else:
            read_schemas = [*read_schemas, *visible_code_schemas]
    llm = _build_llm(streaming=False, temperature=0.0, max_tokens=1024).bind_tools(read_schemas)

    allowed_tenants = list(state.get("allowed_tenants") or [])
    convo: list[Any] = [
        SystemMessage(content=system_prompt),
        HumanMessage(content=query),
    ]

    tool_traces: list[dict[str, Any]] = []
    order_context: dict[str, Any] = dict(state.get("order_context") or {})
    for _stale_key in (
        "_diagnose_soft_timeout",
        "_diagnose_early_stop",
        "_diagnose_step_limit_reached",
        "_diagnose_termination_reason",
        "_workspace_repos_state",
    ):
        order_context.pop(_stale_key, None)
    order_context["_workspace_repos_state"] = workspace_repos_state
    if "code_evidences" in order_context:
        order_context["code_evidences"] = list(order_context["code_evidences"])
    if order_context.get("datasource_evidences") is not None:
        order_context["datasource_evidences"] = list(order_context["datasource_evidences"])
    total_usage = {"prompt_tokens": 0, "completion_tokens": 0}
    degraded_reason: str | None = None

    mode_raw = state.get("retrieval_mode") or "hybrid_rerank"
    rag_mode: RetrievalMode = (
        mode_raw if mode_raw in ("vector_only", "hybrid", "hybrid_rerank") else "hybrid_rerank"
    )
    should_prefetch_rag = (
        bool(state.get("needs_rag", True))
        and settings.rag_prefetch_enabled
        and not (datasources or repos or await _workspace_has_real_sources(workspace_id))
    )
    last_prefetch_query: str | None = None
    last_prefetch_key: Any = None

    async def _exec_read_tool(
        tool_name: str, tool_args: dict[str, Any]
    ) -> tuple[dict[str, Any], int]:
        try:
            if tool_name in DATASOURCE_READ_TOOLS:
                datasource_id = tool_args.get("datasource_id")
                if type(datasource_id) is not int or datasource_id not in datasources:
                    return {"ok": False, "message": "该数据源未在当前工作区启用。"}, 1
                arguments = {"workspace_id": workspace_id, "datasource_id": datasource_id}
                if tool_name == "inspect_datasource_schema":
                    table_pattern = tool_args.get("table_pattern")
                    if isinstance(table_pattern, str) and table_pattern.strip():
                        arguments["table_pattern"] = table_pattern.strip()
                elif tool_name == "safe_readonly_query":
                    sql = tool_args.get("sql")
                    if not isinstance(sql, str) or not sql.strip():
                        return {"ok": False, "message": "缺少有效的只读查询语句。"}, 1
                    arguments.update(
                        sql=sql,
                        actor_user_id=state.get("user_id"),
                        actor_username=state.get("operator_id"),
                        thread_id=state.get("thread_id"),
                        turn_id=state.get("turn_id"),
                        source="mcp",
                        scope_context=scope_context,
                    )
                summary, duration_ms = await mcp_client.call_datasource_tool(tool_name, arguments)
                return {**summary, "datasource_name": datasources[datasource_id]["name"]}, duration_ms
            if tool_name in CODE_READ_TOOLS:
                if role == "operator":
                    return {"ok": False, "message": "当前角色不支持代码检索。"}, 1
                if role == "support" and tool_name in SOURCE_BODY_CODE_TOOLS:
                    return {
                        "ok": False,
                        "message": "当前角色仅允许使用调用链与符号定位，不支持读取源码正文。",
                    }, 1
                if workspace_id is None or not repos:
                    return {"ok": False, "message": "当前工作区未启用代码仓库。"}, 1
                arguments = {
                    key: value for key, value in tool_args.items() if key != "workspace_id"
                }
                repo_id = arguments.get("repo_id")
                if repo_id is not None and (type(repo_id) is not int or repo_id not in repos):
                    return {"ok": False, "message": "该代码仓库未在当前工作区启用。"}, 1
                if tool_name == "read_code_slice" and (type(repo_id) is not int or repo_id not in repos):
                    return {"ok": False, "message": "该代码仓库未在当前工作区启用。"}, 1
                arguments["workspace_id"] = workspace_id
                summary, duration_ms = await mcp_client.call_code_tool(tool_name, arguments)
                if role == "support":
                    summary = project_code_result_for_support(summary)
                return summary, duration_ms
            summary, duration_ms = await mcp_client.call_tool(
                tool_name, tool_args, allow_write=False
            )
            summary = _check_tenant_allowed(summary, allowed_tenants)
            return summary, duration_ms
        except Exception as exc:
            return {
                "ok": False,
                "error_code": "TOOL_EXECUTION_ERROR",
                "message": str(exc),
            }, 1

    if datasources and not is_demo_query:
        playbook_result, pb_traces, pb_evidences = await run_order_playbook(
            query=query,
            datasources=datasources,
            scope_context=scope_context,
            allowed_tenants=list(state.get("allowed_tenants") or []),
            workspace_id=workspace_id,
            actor_user_id=state.get("user_id"),
            actor_username=state.get("operator_id"),
            thread_id=state.get("thread_id"),
            turn_id=state.get("turn_id"),
            call_datasource_tool=mcp_client.call_datasource_tool,
            emit=_emit,
            is_demo_query=is_demo_query,
        )
        if playbook_result is not None:
            tool_traces.extend(pb_traces)
            order_context.setdefault("datasource_evidences", []).extend(pb_evidences)
            order_context["playbook_result"] = playbook_result
            convo.append(
                SystemMessage(
                    content=(
                        "【A2 确定性订单排查剧本前置结果】\n"
                        f"{json.dumps(playbook_result, ensure_ascii=False)}\n"
                        "约束：当 status 为 permission_denied / timeout / shard_unknown / connection_failed / query_failed 时，"
                        "严禁下“订单不存在”结论；严禁绕过归档前置条件盲查归档表。"
                        "请根据 role_statuses 区分处理：unconfigured 表示未配置该类数据源（无需重试查不存在的日志库），"
                        "permission_denied 表示无权限（严禁绕权），empty 表示真实无记录。"
                    )
                )
            )

        # 前置 Schema Linking：未命中 A2 或 A2 未能完整覆盖时，按 2.0s 超时检索相关表结构并注入 system_prompt
        if playbook_result is None or not playbook_result.get("scope_complete"):
            try:
                schema_items = await asyncio.wait_for(
                    search_relevant_schema(
                        workspace_id,
                        query,
                        list(datasources.keys()),
                        top_k=8,
                    ),
                    timeout=2.0,
                )
            except Exception:
                schema_items = []
            if schema_items:
                schema_hints = format_schema_hints_for_prompt(schema_items, max_chars=2800)
                if schema_hints and convo and isinstance(convo[0], SystemMessage):
                    convo[0] = SystemMessage(content=f"{system_prompt}\n\n{schema_hints}")

    # 按角色、复杂度与是否挂载数据源/代码仓动态控制排查步数，避免空转。
    max_steps = _estimate_diagnose_max_steps(
        query,
        role,
        has_datasources=bool(datasources),
        has_repos=bool(repos),
        is_demo_query=is_demo_query,
    )
    sql_repair_count = 0
    consecutive_empty_code_searches = 0
    consecutive_schema_only_rounds = 0
    consecutive_no_hit_rounds = 0
    failed_rounds = 0
    zero_row_rounds = 0
    schema_steer_reminded = False
    no_hit_steer_reminded = False
    last_had_tool_calls = False
    for _step in range(max_steps):
        remaining = soft_deadline - time.monotonic()
        if remaining <= 1.0:
            order_context["_diagnose_soft_timeout"] = {
                "reached": True,
                "collected_tools": len(tool_traces),
            }
            break
        try:
            ai_msg = await asyncio.wait_for(
                llm.ainvoke(convo, config=config),
                timeout=min(settings.llm_timeout_seconds, remaining),
            )
        except Exception as exc:
            degraded_reason = f"{type(exc).__name__}: {exc}"
            log_event(
                logger,
                "diagnose.llm_degraded",
                level=logging.WARNING,
                step=_step + 1,
                collected_tools=len(tool_traces),
                error=degraded_reason,
            )
            order_context["_diagnose_degraded"] = {
                "degraded": True,
                "reason": degraded_reason,
                "collected_tools": len(tool_traces),
            }
            break

        step_usage = _extract_usage(ai_msg)
        total_usage["prompt_tokens"] += step_usage["prompt_tokens"]
        total_usage["completion_tokens"] += step_usage["completion_tokens"]
        convo.append(ai_msg)

        tool_calls = getattr(ai_msg, "tool_calls", None) or []
        last_had_tool_calls = bool(tool_calls)
        if not last_had_tool_calls:
            break

        # 1. 按模型返回顺序登记并发送所有 tool_start 事件（确保 SSE 成对契约）
        prepared_calls: list[tuple[str, str, dict[str, Any]]] = []
        for tc in tool_calls:
            tool_name = str(tc.get("name", ""))
            tool_args = dict(tc.get("args") or {})
            call_id = str(tc.get("id") or f"call_{uuid.uuid4().hex[:10]}")
            prepared_calls.append((call_id, tool_name, tool_args))
            _emit(
                "tool_start",
                {"call_id": call_id, "tool": tool_name, "args": tool_args},
            )

        # 2. 并发执行本轮所有只读 MCP 工具调用，消除多工具串行 RTT 叠加（保留已完成结果，仅对未完成项补发超时）
        async def _short_circuit_empty_search() -> tuple[dict[str, Any], int]:
            return {
                "ok": False,
                "error_code": "EMPTY_SEARCH_SWITCH_REQUIRED",
                "message": "已连续多次中文搜索无命中，本次拦截以保留排查步数，请改用表名、英文类名/方法名或查库获取线索。",
            }, 1

        tool_tasks = [
            asyncio.create_task(
                _short_circuit_empty_search()
                if (
                    consecutive_empty_code_searches >= 2
                    and tool_name == "search_code_symbol"
                    and re.search(r"[\u4e00-\u9fff]", str(tool_args.get("query") or ""))
                )
                else _exec_read_tool(tool_name, tool_args)
            )
            for _, tool_name, tool_args in prepared_calls
        ]
        done_tasks, pending_tasks = await asyncio.wait(
            tool_tasks,
            timeout=max(1.0, soft_deadline - time.monotonic()),
        )
        soft_timed_out = bool(pending_tasks)
        for task in pending_tasks:
            task.cancel()
        if pending_tasks:
            await asyncio.gather(*pending_tasks, return_exceptions=True)

        results: list[tuple[dict[str, Any], int]] = []
        for task in tool_tasks:
            if task in done_tasks and not task.cancelled():
                exc = task.exception()
                if exc is None:
                    results.append(task.result())
                else:
                    results.append(
                        (
                            {
                                "ok": False,
                                "error_code": "TOOL_EXECUTION_ERROR",
                                "message": str(exc),
                            },
                            1,
                        )
                    )
            else:
                results.append(
                    (
                        {
                            "ok": False,
                            "error_code": "G5_QUERY_TIMEOUT",
                            "message": "工具调用达到软超时上限，已安全收口。",
                        },
                        0,
                    )
                )

        # 3. 严格按原始 tool_calls 顺序回发 tool_end、记录轨迹并追加 ToolMessage
        round_has_schema = False
        round_has_effective_hit = False
        round_has_query_failed = False
        round_has_query_zero_rows = False
        for (call_id, tool_name, tool_args), (summary, duration_ms) in zip(
            prepared_calls, results, strict=True
        ):
            _emit(
                "tool_end",
                {
                    "call_id": call_id,
                    "tool": tool_name,
                    "args": tool_args,
                    "duration_ms": duration_ms,
                    "summary": summary,
                },
            )

            tool_traces.append(
                {
                    "call_id": call_id,
                    "tool": tool_name,
                    "args": tool_args,
                    "duration_ms": duration_ms,
                    "summary": summary,
                }
            )
            order_context[tool_name] = summary
            if tool_name == "safe_readonly_query":
                evidences = order_context.setdefault("datasource_evidences", [])
                evidences.append(
                    {
                        "datasource_id": tool_args.get("datasource_id"),
                        "datasource_name": summary.get("datasource_name"),
                        "sql": tool_args.get("sql"),
                        "summary": summary,
                    }
                )
                del evidences[:-10]
            if tool_name in CODE_READ_TOOLS:
                order_context.setdefault("code_evidences", []).append(
                    {"tool": tool_name, "args": tool_args, "summary": summary}
                )
            if tool_name == "inspect_datasource_schema":
                round_has_schema = True
            elif tool_name == "safe_readonly_query":
                if isinstance(summary, dict) and summary.get("ok") is True:
                    if _safe_query_row_count(summary) > 0:
                        round_has_effective_hit = True
                    else:
                        round_has_query_zero_rows = True
                else:
                    round_has_query_failed = True
            elif tool_name in CODE_READ_TOOLS:
                if _is_effective_code_hit(summary):
                    round_has_effective_hit = True

            tool_content = _compact_tool_message(summary)
            if (
                tool_name == "search_code_symbol"
                and isinstance(summary, dict)
                and summary.get("ok") is not False
                and (not summary.get("matches") or summary.get("found") is False)
            ):
                consecutive_empty_code_searches += 1
                if consecutive_empty_code_searches == 2:
                    tool_content += (
                        "\n\n【系统硬提醒】连续 2 次符号搜索均无命中，禁止继续搜索中文文案，"
                        "请立即改用真实表名/英文符号调用 `trace_table_code_lineage`、`query_call_graph`、"
                        "`locate_symbol_definition` 或先查业务库/日志。"
                    )
            elif isinstance(summary, dict) and summary.get("error_code") != "EMPTY_SEARCH_SWITCH_REQUIRED":
                consecutive_empty_code_searches = 0
            if (
                tool_name == "safe_readonly_query"
                and isinstance(summary, dict)
                and summary.get("ok") is False
            ):
                err_code = str(summary.get("error_code") or "").upper()
                err_msg = str(summary.get("message") or "").lower()
                is_denied = err_code in {
                    "G7_SCOPE_DENIED",
                    "TENANT_ACCESS_DENIED",
                    "PERMISSION_DENIED",
                }
                is_repairable = not is_denied and (
                    err_code in ("G2_LIMIT_EXCEEDED", "G2_SELECT_STAR")
                    or any(k in err_code for k in ("UNKNOWN_COLUMN", "NO_SUCH_TABLE", "SHARD", "SCOPE"))
                    or any(
                        k in err_msg
                        for k in (
                            "unknown column",
                            "doesn't exist",
                            "no such table",
                            "limit",
                            "分表",
                            "分片",
                            "作用域",
                        )
                    )
                )
                if is_repairable and sql_repair_count < 1:
                    sql_repair_count += 1
                    tool_content += (
                        "\n\n【SQL 限次自愈提示（仅限 1 次）】"
                        "请根据真实表名/列名、数据源 max_rows 上限（建议 LIMIT 10~20）及分片/租户作用域条件修正后，"
                        "重新调用 safe_readonly_query（重试仍走完整 8 道安全护栏并计入预算）。"
                    )

            convo.append(
                ToolMessage(
                    tool_call_id=call_id,
                    name=tool_name,
                    content=tool_content,
                )
            )

        if round_has_effective_hit:
            consecutive_no_hit_rounds = 0
            consecutive_schema_only_rounds = 0
            failed_rounds = 0
            zero_row_rounds = 0
            schema_steer_reminded = False
            no_hit_steer_reminded = False
        else:
            consecutive_no_hit_rounds += 1
            if round_has_query_failed:
                failed_rounds += 1
            if round_has_query_zero_rows:
                zero_row_rounds += 1
            if round_has_schema:
                consecutive_schema_only_rounds += 1
            else:
                consecutive_schema_only_rounds = 0
                schema_steer_reminded = False

        if consecutive_schema_only_rounds == 2 and not schema_steer_reminded:
            schema_steer_reminded = True
            convo.append(
                HumanMessage(
                    content=(
                        "【系统转向引导】已连续 2 轮探查表结构且未取得有效业务数据或代码命中。"
                        "若当前已有服务商编号、单号或表线索，请立即改查合规业务数据或读代码定位，勿继续枚举表结构；"
                        "若系统未提供对应配置或确认无法定位，请直接回复 `DONE` 收口。"
                    )
                )
            )
        if consecutive_no_hit_rounds == 3 and not no_hit_steer_reminded:
            no_hit_steer_reminded = True
            convo.append(
                HumanMessage(
                    content=(
                        f"【系统转向引导】已连续 {consecutive_no_hit_rounds} 轮未获得有效业务数据或代码命中"
                        f"（其中查询失败 {failed_rounds} 轮、查询返回 0 行 {zero_row_rounds} 轮）。"
                        "请切换未排查的日志分表、归档线索或准确代码入口；"
                        "若已穷尽当前可查线索或受护栏限制无法继续，请直接回复 `DONE` 收口，避免空转。"
                    )
                )
            )

        if consecutive_schema_only_rounds >= 4 or consecutive_no_hit_rounds >= 5:
            early_stop_reason = (
                "consecutive_schema_only"
                if consecutive_schema_only_rounds >= 4
                else "consecutive_no_hit"
            )
            order_context["_diagnose_early_stop"] = {
                "reached": True,
                "reason": early_stop_reason,
                "no_hit_rounds": consecutive_no_hit_rounds,
                "failed_rounds": failed_rounds,
                "zero_row_rounds": zero_row_rounds,
                "collected_tools": len(tool_traces),
            }
            if soft_timed_out:
                order_context["_diagnose_soft_timeout"] = {
                    "reached": True,
                    "collected_tools": len(tool_traces),
                }
            break

        if soft_timed_out:
            order_context["_diagnose_soft_timeout"] = {
                "reached": True,
                "collected_tools": len(tool_traces),
            }
            break

        # 4. 利用下一轮 LLM 收尾推理的等待窗口在后台预热 RAG 检索（不发任何 SSE 事件，不改变节点顺序）
        if should_prefetch_rag and _step < max_steps - 1:
            candidate_rag_query = _build_rag_query(query, order_context)
            if candidate_rag_query != last_prefetch_query:
                if last_prefetch_key is not None:
                    retriever.cancel_inflight(last_prefetch_key)
                last_prefetch_query = candidate_rag_query
                last_prefetch_key = retriever.prefetch(
                    query=candidate_rag_query,
                    mode=rag_mode,
                    top_n=4,
                )
    else:
        if last_had_tool_calls:
            order_context["_diagnose_step_limit_reached"] = {
                "reached": True,
                "max_steps": max_steps,
                "collected_tools": len(tool_traces),
            }

    if (order_context.get("_diagnose_soft_timeout") or {}).get("reached"):
        termination_reason = "soft_timeout"
    elif (order_context.get("_diagnose_early_stop") or {}).get("reached"):
        termination_reason = "early_stop"
    elif (order_context.get("_diagnose_step_limit_reached") or {}).get("reached"):
        termination_reason = "step_limit"
    else:
        termination_reason = "normal"

    if termination_reason in ("soft_timeout", "early_stop"):
        order_context.pop("_diagnose_step_limit_reached", None)
    order_context["_diagnose_termination_reason"] = termination_reason

    _emit(
        "node_status",
        {
            "node": "diagnose_agent_node",
            "status": "done",
            "label": f"查询完成（共 {len(tool_traces)} 次）",
        },
    )

    return {
        "tool_traces": tool_traces,
        "order_context": order_context,
        "usage": total_usage,
    }


# ============================================================
# Node 3: rag_node（Hybrid RAG + Rerank 规则检索引擎）
# ============================================================
def _build_rag_query(user_query: str, order_context: dict[str, Any]) -> str:
    """结合原始问题与排查出的业务异常信号构造高信噪比 RAG 检索串。"""
    hints: list[str] = [user_query]

    order_detail = order_context.get("get_order_detail") or {}
    if isinstance(order_detail, dict):
        if order_detail.get("is_archived"):
            hints.append("历史归档表 orders_archive 超过6个月 归档查询规范")
        order_obj = order_detail.get("order") or {}
        if isinstance(order_obj, dict) and order_obj.get("order_status") == "PENDING_AUDIT":
            hints.append("PENDING_AUDIT SKU_UNMAPPED 店铺SKU未映射留存 SKU_MAPPING_FIX")

    billing = order_context.get("get_billing_diff") or {}
    if isinstance(billing, dict) and billing.get("has_anomaly"):
        hints.append("包材费重复扣 MES_PROCESS 贴标加工费漏扣 合并净差额调账 BILLING_ADJUST")

    tracking = order_context.get("get_logistics_tracking") or {}
    if isinstance(tracking, dict) and tracking.get("is_overdue_alert"):
        carrier = str((tracking.get("tracking") or {}).get("carrier_code") or "")
        hints.append(f"{carrier} 超期未上网 赔付公式 固定理赔汇率 赔付上限 LOGISTICS_CLAIM")

    inventory = order_context.get("get_inventory_ledger") or {}
    if isinstance(inventory, dict) and (
        inventory.get("has_truncation_corruption") or inventory.get("has_discrepancy")
    ):
        hints.append("raw_bin_detail TRUNCATED 仓位快照偏差 仓位增长线性拟合补数 INVENTORY_REPAIR")

    return " ".join(hints)


# 运营视角需过滤的内部研发/客服技术架构与排障手册线索
_OPERATOR_INTERNAL_CITATION_MARKERS: tuple[str, ...] = (
    "后台服务模块排障",
    "面向仓库与客服的沟通原则",
    "wms-api",
    "wms-exe",
    "wms-run",
    "wms-web",
    "wms-other-run",
)


def _is_operator_internal_citation(item: dict[str, Any]) -> bool:
    """判断 citation 是否属于面向内部研发/客服的技术架构或排障手册。"""
    haystack = " ".join(
        str(item.get(key) or "") for key in ("doc_title", "section", "snippet")
    ).lower()
    return any(marker.lower() in haystack for marker in _OPERATOR_INTERNAL_CITATION_MARKERS)


def _filter_citations_for_role(citations: list[dict[str, Any]], role: str) -> list[dict[str, Any]]:
    """运营角色过滤内部技术手册类引用，并按 1..N 连续重编号。"""
    if role != "operator":
        return citations
    kept = [item for item in citations if not _is_operator_internal_citation(item)]
    for idx, item in enumerate(kept, start=1):
        item["index"] = idx
    return kept


async def rag_node(
    state: AgentState,
    config: RunnableConfig = {},
) -> dict[str, Any]:
    mode_raw = state.get("retrieval_mode") or "hybrid_rerank"
    is_system_mechanism_q = is_pure_system_mechanism_query(str(state.get("user_query") or ""))
    if await _workspace_has_real_sources(state.get("workspace_id")):
        if is_system_mechanism_q:
            _emit(
                "node_status",
                {
                    "node": "rag_node",
                    "status": "done",
                    "label": "识别为平台内置机制说明，跳过私有规则库检索",
                },
            )
            return {"citations": [], "rule_kb_short_circuit": False}
        _emit(
            "node_status",
            {"node": "rag_node", "status": "done", "label": "本工作区尚未接入规则文档"},
        )
        if state.get("route_intent") == "rule_only":
            msg = (
                "当前工作区尚未接入业务规则文档，暂无法依据规则库直接回答该问题。"
                "如需排查具体订单或系统异常，请补充单号与服务商 ID；"
                "如需接入本工作区专属规则文档，请联系管理员在管理台配置。"
            )
            _emit("token", {"content": msg})
            return {
                "citations": [],
                "rule_kb_short_circuit": True,
                "final_answer": msg,
                "messages": [AIMessage(content=msg)],
                "pending_action": None,
                "approval_decision": None,
                "execution_result": None,
            }
        return {"citations": [], "rule_kb_short_circuit": False}
    mode: RetrievalMode = (
        mode_raw if mode_raw in ("vector_only", "hybrid", "hybrid_rerank") else "hybrid_rerank"
    )
    _emit(
        "node_status",
        {
            "node": "rag_node",
            "status": "running",
            "label": "正在检索规则文档…",
        },
    )

    role = str((config.get("metadata") or {}).get("user_role") or state.get("user_role") or "operator")
    rag_query = _build_rag_query(state["user_query"], state.get("order_context") or {})
    try:
        chunks = await asyncio.wait_for(
            retriever.search(query=rag_query, mode=mode, top_n=4),
            timeout=settings.http_timeout_seconds,
        )
    except Exception as exc:
        log_event(
            logger,
            "rag.search_degraded",
            level=logging.WARNING,
            mode=mode,
            error=f"{type(exc).__name__}: {exc}",
        )
        chunks = []

    citations: list[dict[str, Any]] = [
        {
            "index": c.index,
            "chunk_id": c.chunk_uid,
            "doc_title": c.doc_title,
            "section": c.section_title,
            "snippet": c.parent_content,
            "highlight": c.child_content,
            "char_start": c.char_start,
            "char_end": c.char_end,
            "retrieval_mode": c.retrieval_mode,
            "rerank_applied": c.rerank_applied,
        }
        for c in chunks
    ]
    citations = _filter_citations_for_role(citations, role)

    if citations:
        _emit(
            "citations",
            {
                "items": [
                    {
                        "index": item["index"],
                        "chunk_id": item["chunk_id"],
                        "doc_title": item["doc_title"],
                        "section": item["section"],
                        "snippet": item["snippet"],
                        "highlight": item["highlight"],
                    }
                    for item in citations
                ]
            },
        )

    _emit(
        "node_status",
        {
            "node": "rag_node",
            "status": "done",
            "label": f"规则检索完成，命中 {len(citations)} 条高相关条款",
        },
    )

    return {"citations": citations, "rule_kb_short_circuit": False}


# ============================================================
# Node 4: action_proposal_node（严格按显式写意图与客观异常生成工单提案）
# ============================================================
async def action_proposal_node(state: AgentState) -> dict[str, Any]:
    if not state.get("wants_ticket_action"):
        _emit(
            "node_status",
            {
                "node": "action_proposal_node",
                "status": "skipped",
                "label": "只读排查/咨询模式，跳过工单写入提案",
            },
        )
        return {"pending_action": None}

    _emit(
        "node_status",
        {
            "node": "action_proposal_node",
            "status": "running",
            "label": "正在核验异常事实、工单防重与规则条款生成审批提案...",
        },
    )

    order_ctx = dict(state.get("order_context") or {})
    citations = state.get("citations") or []
    allowed_tenants = list(state.get("allowed_tenants") or [])
    top_rule = (
        f"{citations[0]['doc_title']}（{citations[0]['section']}）"
        if citations
        else "《跨境云仓运维处理 SOP》"
    )

    proposal: dict[str, Any] | None = None

    # 1. 账单净差额调账提案（BILLING_ADJUST）
    billing = order_ctx.get("get_billing_diff") or {}
    if (
        isinstance(billing, dict)
        and billing.get("ok") is True
        and billing.get("has_anomaly") is True
    ):
        net_dec = Decimal(str(billing.get("net_diff_cny_str", billing.get("net_diff_cny", "0"))))
        if net_dec != Decimal("0.00"):
            order_no = str(billing.get("order_no") or "")
            tenant_code = str(billing.get("tenant_code") or "")
            amount_abs = abs(net_dec).quantize(Decimal("0.01"))
            direction = "退还租户余额" if net_dec > 0 else "向租户补收"
            proposal = {
                "action_type": "create_compensation_ticket",
                "payload": {
                    "order_no": order_no,
                    "tenant_code": tenant_code,
                    "ticket_type": "BILLING_ADJUST",
                    "amount": float(amount_abs),
                    "reason": (
                        f"订单 {order_no} 账单异常核对：应收 {billing.get('total_expected_cny_str')} 元、"
                        f"实扣 {billing.get('total_charged_cny_str')} 元，按合并净差额 {amount_abs:.2f} 元{direction}。"
                    ),
                    "rule_citation": top_rule,
                },
                "rule_basis": top_rule,
                "biz_dedup_key": None,
            }

    # 2. 物流超期赔付提案（LOGISTICS_CLAIM）
    tracking_resp = order_ctx.get("get_logistics_tracking") or {}
    if (
        proposal is None
        and isinstance(tracking_resp, dict)
        and tracking_resp.get("ok") is True
        and tracking_resp.get("is_overdue_alert") is True
    ):
        trk = tracking_resp.get("tracking") or {}
        days = int(trk.get("days_without_scan", 0))
        carrier = str(trk.get("carrier_code") or "").upper()
        order_no = str(trk.get("order_no") or "")
        tracking_no = str(trk.get("tracking_no") or "")

        # 核查是否达到各承运商赔付门槛（YUNTU >=7, 4PX >=8, YANWEN >=10）
        thresholds = {"YUNTU": (7, Decimal("300.00")), "4PX": (8, Decimal("350.00")), "YANWEN": (10, Decimal("250.00"))}
        min_days, cap_cny = thresholds.get(carrier, (7, Decimal("300.00")))

        if days >= min_days and order_no:
            # 补充查账单以获得真实已扣尾程运费（LAST_MILE）和租户编码
            last_mile = Decimal("0.00")
            tenant_code = ""
            if isinstance(billing, dict) and billing.get("order_no") == order_no:
                b_data = billing
            else:
                b_data, dur_b = await mcp_client.call_tool(
                    "get_billing_diff", {"order_no": order_no}, allow_write=False
                )
                b_data = _check_tenant_allowed(b_data, allowed_tenants)
                cid = f"call_{uuid.uuid4().hex[:10]}"
                _emit("tool_start", {"call_id": cid, "tool": "get_billing_diff", "args": {"order_no": order_no}})
                _emit("tool_end", {"call_id": cid, "tool": "get_billing_diff", "duration_ms": dur_b, "summary": b_data})
                order_ctx["get_billing_diff"] = b_data

            if isinstance(b_data, dict) and b_data.get("ok") is True:
                tenant_code = str(b_data.get("tenant_code") or "")
                for item in b_data.get("items") or []:
                    if item.get("fee_type") == "LAST_MILE":
                        last_mile = Decimal(str(item.get("charged_amount_str", item.get("charged_amount", "0"))))

            if not tenant_code:
                od = order_ctx.get("get_order_detail") or {}
                tenant_code = str((od.get("order") or {}).get("tenant_code") or "TNT-STAR")

            declared_usd = Decimal(str(trk.get("declared_value_usd", "0")))
            raw_claim = (declared_usd * Decimal("7.2") + last_mile).quantize(Decimal("0.01"))
            claim_cny = min(raw_claim, cap_cny).quantize(Decimal("0.01"))

            proposal = {
                "action_type": "create_compensation_ticket",
                "payload": {
                    "order_no": order_no,
                    "tenant_code": tenant_code,
                    "ticket_type": "LOGISTICS_CLAIM",
                    "amount": float(claim_cny),
                    "reason": (
                        f"订单 {order_no}（运单 {tracking_no}，{trk.get('service_channel')}）"
                        f"已连续 {days} 天无上网扫描（达到 {min_days} 天赔付门槛）。"
                        f"按申报价值 ${declared_usd:.2f} USD × 7.2 + 退还尾程运费 {last_mile:.2f} 元 = {raw_claim:.2f} 元"
                        f"（单票封顶 {cap_cny:.2f} 元），拟赔付 {claim_cny:.2f} 元。"
                    ),
                    "rule_citation": top_rule,
                },
                "rule_basis": top_rule,
                "biz_dedup_key": None,
            }

    # 3. 仓位快照截断/差异补数核销提案（INVENTORY_REPAIR）
    inv = order_ctx.get("get_inventory_ledger") or {}
    if (
        proposal is None
        and isinstance(inv, dict)
        and inv.get("ok") is True
        and (inv.get("has_truncation_corruption") or inv.get("has_discrepancy"))
    ):
        latest = inv.get("latest_snapshot") or {}
        tenant_code = str(latest.get("tenant_code") or "")
        wh = str(inv.get("warehouse_code") or "SZ-A01")
        sku = str(inv.get("resolved_warehouse_sku") or inv.get("query_sku") or "")
        if tenant_code and sku:
            proposal = {
                "action_type": "create_compensation_ticket",
                "payload": {
                    "order_no": None,
                    "tenant_code": tenant_code,
                    "ticket_type": "INVENTORY_REPAIR",
                    "amount": 0.0,
                    "reason": (
                        f"仓库 {wh} SKU {sku}（租户 {tenant_code}）最新快照（{latest.get('snapshot_date')}）"
                        f"存在库存差额 {latest.get('stock_diff_qty')} 件 / 仓位差额 {latest.get('volume_diff_cbm_str')} CBM，"
                        "申请按仓位增长线性拟合口径执行历史快照补数与仓储费核销。"
                    ),
                    "rule_citation": top_rule,
                },
                "rule_basis": top_rule,
                "biz_dedup_key": f"{tenant_code}:{wh}:{sku}:INVENTORY_REPAIR",
            }

    # 4. SKU 未映射补配提案（SKU_MAPPING_FIX）
    order_detail = order_ctx.get("get_order_detail") or {}
    if (
        proposal is None
        and isinstance(order_detail, dict)
        and order_detail.get("ok") is True
        and order_detail.get("found") is True
        and not order_detail.get("is_archived")
    ):
        ord_obj = order_detail.get("order") or {}
        if ord_obj.get("order_status") == "PENDING_AUDIT" and ord_obj.get("warehouse_sku") is None:
            order_no = str(ord_obj.get("order_no") or "")
            tenant_code = str(ord_obj.get("tenant_code") or "")
            proposal = {
                "action_type": "create_compensation_ticket",
                "payload": {
                    "order_no": order_no,
                    "tenant_code": tenant_code,
                    "ticket_type": "SKU_MAPPING_FIX",
                    "amount": 0.0,
                    "reason": (
                        f"订单 {order_no} 因 {ord_obj.get('shop_platform')} 店铺 SKU [{ord_obj.get('shop_sku')}] "
                        "尚未绑定仓内 SKU 卡在 PENDING_AUDIT，申请人工确认映射关系后重新审核放行。"
                    ),
                    "rule_citation": top_rule,
                },
                "rule_basis": top_rule,
                "biz_dedup_key": None,
            }

    # 5. 提案前置校验：租户授权校验 + 历史活跃工单防重检查
    if proposal is not None:
        p_payload = proposal["payload"]
        p_tenant = str(p_payload.get("tenant_code") or "")
        if allowed_tenants and p_tenant not in allowed_tenants:
            proposal = None
        else:
            p_order = p_payload.get("order_no")
            existing_tickets = order_ctx.get("list_related_tickets")
            if not isinstance(existing_tickets, dict):
                t_args = {"order_no": p_order} if p_order else {"tenant_code": p_tenant}
                cid = f"call_{uuid.uuid4().hex[:10]}"
                _emit("tool_start", {"call_id": cid, "tool": "list_related_tickets", "args": t_args})
                existing_tickets, dur_t = await mcp_client.call_tool(
                    "list_related_tickets", t_args, allow_write=False
                )
                _emit(
                    "tool_end",
                    {
                        "call_id": cid,
                        "tool": "list_related_tickets",
                        "duration_ms": dur_t,
                        "summary": existing_tickets,
                    },
                )
                order_ctx["list_related_tickets"] = existing_tickets

            # 若已有同订单同类型在途工单，不弹出重复建单审批
            if isinstance(existing_tickets, dict) and existing_tickets.get("has_open_ticket"):
                for tk in existing_tickets.get("tickets") or []:
                    if (
                        tk.get("ticket_type") == p_payload["ticket_type"]
                        and tk.get("status") in ("APPROVED", "PROCESSING")
                        and (not p_order or tk.get("order_no") == p_order)
                    ):
                        proposal = None
                        break

    if proposal is not None:
        proposal["action_id"] = f"act_{uuid.uuid4().hex[:12]}"

    label = (
        f"已生成待审批工单提案（{proposal['payload']['ticket_type']}，金额 {proposal['payload']['amount']:.2f} 元）"
        if proposal is not None
        else "核查完毕，当前无需发起写库工单"
    )
    _emit("node_status", {"node": "action_proposal_node", "status": "done", "label": label})

    return {
        "order_context": order_ctx,
        "pending_action": proposal,
    }


# ============================================================
# Node 5: human_approval_node（LangGraph interrupt() 暂停挂起）
# ============================================================
async def human_approval_node(state: AgentState) -> dict[str, Any]:
    pending = state.get("pending_action")
    if not pending:
        return {"approval_decision": None}

    _emit(
        "node_status",
        {
            "node": "human_approval_node",
            "status": "running",
            "label": "等待运营/财务人工审批确认工单参数...",
        },
    )

    # 在暂停前，推送一段清晰可读的排查摘要 token，让前端审批卡片上方有完整上下文说明
    p = pending["payload"]
    ticket_type_zh = {
        "BILLING_ADJUST": "账单调账工单",
        "LOGISTICS_CLAIM": "物流赔付工单",
        "INVENTORY_REPAIR": "仓位快照补数核销工单",
        "SKU_MAPPING_FIX": "店铺货号补配工单",
    }.get(str(p.get("ticket_type", "")), "运维处理工单")
    citation_tag = " [1]" if state.get("citations") else ""
    pre_approval_text = (
        f"### 1. 一句话结论\n"
        f"已核实该单存在可处理异常，现为您拟定 **{ticket_type_zh}**（拟定金额 **{float(p['amount']):.2f} 元**），等待人工审批确认后即可正式提交。{citation_tag}\n\n"
        f"- **关联单号 / 租户**：{p.get('order_no') or '无单号（仓位级）'} / {p['tenant_code']}\n"
        f"- **核查事实与规则依据**：{p['reason']}\n\n"
        f"> 该操作涉及资金或业务单据写入，系统已自动暂停等待确认。请在下方审批卡片核对金额与原因后，点击 **批准执行** 或 **驳回**。\n\n"
    )
    _emit("token", {"content": pre_approval_text})

    # 核心：触发 LangGraph 原生 interrupt()，持久化断点至 PostgreSQL Checkpointer
    resume_value = interrupt(
        {
            "thread_id": state["thread_id"],
            "action_id": pending.get("action_id"),
            "action_type": pending["action_type"],
            "payload": pending["payload"],
            "rule_basis": pending["rule_basis"],
        }
    )

    decision_dict = dict(resume_value) if isinstance(resume_value, dict) else {"decision": "reject"}
    decision = str(decision_dict.get("decision", "reject")).lower()

    _emit(
        "node_status",
        {
            "node": "human_approval_node",
            "status": "done",
            "label": f"人工审批已完成（决策：{decision}，审批人：{decision_dict.get('approved_by', 'verified_ops')}）",
        },
    )

    return {"approval_decision": decision_dict}


# ============================================================
# Node 6: execute_action_node（审批通过后执行 MCP 高危写工具）
# ============================================================
async def execute_action_node(state: AgentState) -> dict[str, Any]:
    _emit(
        "node_status",
        {
            "node": "execute_action_node",
            "status": "running",
            "label": "人工已批准，正在创建工单…",
        },
    )

    pending = state.get("pending_action") or {}
    approval = state.get("approval_decision") or {}
    # 合并提案原字段与人工 edit 后的金额/原因/条款，但强制保留原始权威 order_no / tenant_code 防止越权篡改
    base_payload = dict(pending.get("payload") or {})
    edited_payload = dict(approval.get("payload") or {})

    final_amount = edited_payload.get("amount", base_payload.get("amount", 0.0))
    final_reason = edited_payload.get("reason") or base_payload.get("reason") or "人工审批确认建单"
    final_citation = (
        edited_payload.get("rule_citation")
        or base_payload.get("rule_citation")
        or pending.get("rule_basis")
        or "《跨境云仓运维 SOP》"
    )
    # P1-#1：审批人必须采用网关注入的可信身份，严禁采信客户端伪造字段
    trusted_operator = str(
        approval.get("approved_by") or state.get("operator_id") or settings.trusted_default_operator
    )
    auth_key = pending.get("action_id") or base_payload.get("ticket_type", "TICKET")
    idempotency_key = str(approval.get("idempotency_key") or f"hitl:{state['thread_id']}:{auth_key}")

    tool_args: dict[str, Any] = {
        "order_no": base_payload.get("order_no"),
        "tenant_code": base_payload.get("tenant_code"),
        "ticket_type": base_payload.get("ticket_type"),
        "amount": f"{Decimal(str(final_amount)):.2f}",
        "reason": final_reason,
        "rule_citation": final_citation,
        "approved_by": trusted_operator,
        "thread_id": state["thread_id"],
        "idempotency_key": idempotency_key,
    }
    if pending.get("biz_dedup_key"):
        tool_args["biz_dedup_key"] = pending["biz_dedup_key"]

    call_id = f"call_{uuid.uuid4().hex[:10]}"
    _emit(
        "tool_start",
        {"call_id": call_id, "tool": "create_compensation_ticket", "args": tool_args},
    )

    try:
        result, duration_ms = await mcp_client.call_tool(
            "create_compensation_ticket", tool_args, allow_write=True
        )
    except Exception as exc:
        duration_ms = 1
        result = {
            "ok": False,
            "error_code": "MCP_WRITE_ERROR",
            "message": str(exc),
        }

    _emit(
        "tool_end",
        {
            "call_id": call_id,
            "tool": "create_compensation_ticket",
            "duration_ms": duration_ms,
            "summary": result,
        },
    )

    status_label = (
        f"工单落库成功（{result.get('ticket', {}).get('ticket_no', '')}）"
        if result.get("ok") is True
        else f"工单创建被拦截：{result.get('error_code', 'FAILED')}"
    )
    _emit(
        "node_status",
        {"node": "execute_action_node", "status": "done", "label": status_label},
    )

    return {
        "execution_result": result,
        "tool_traces": [
            {
                "call_id": call_id,
                "tool": "create_compensation_ticket",
                "args": tool_args,
                "duration_ms": duration_ms,
                "summary": result,
            }
        ],
    }


# ============================================================
# Node 7: synthesize_node（对齐前端极简 UI 的纯 GFM Markdown 排版流式汇总）
# ============================================================


def _build_degraded_answer(
    *,
    user_query: str,
    order_context: dict[str, Any],
    citations: list[dict[str, Any]],
    execution_result: dict[str, Any] | None,
    error_reason: str,
) -> str:
    """当上游 LLM 汇总超时或异常时，基于已查实的 MCP 事实与规则条款生成安全降级答复。"""
    lines: list[str] = [
        f"> 上游大模型汇总服务暂时不可用（`{error_reason}`），系统已自动切换为**结构化事实降级输出**；请结合下方已查证数据人工复核，**请勿凭推测直接退款或建单**。",
        "",
        "## 已查证客观事实",
    ]
    fact_keys = [k for k in order_context if not k.startswith("_")]
    if fact_keys:
        for k in fact_keys:
            val = order_context.get(k)
            brief = json.dumps(val, ensure_ascii=False)[:320]
            lines.append(f"- 业务查证项（`{len(brief)} 字符`）：{brief}")
    else:
        lines.append(f"- 提问内容：{user_query}")
        lines.append("- 本次尚未采集到可展示的业务查证记录，建议稍后重试或直接进入后台核对。")

    if execution_result:
        lines.extend(
            [
                "",
                "## 工单执行回执",
                f"- 执行结果：`{json.dumps(execution_result, ensure_ascii=False)[:320]}`",
            ]
        )

    if citations:
        lines.extend(["", "## 命中规则条款摘要"])
        for c in citations[:3]:
            snippet = str(c.get("highlight") or c.get("snippet") or "").strip().replace("\n", " ")[:180]
            lines.append(f"- 《{c.get('doc_title', '规则文档')}》- {c.get('section', '')}：{snippet} [{c.get('index', 1)}]")

    lines.extend(
        [
            "",
            "## 下一步",
            "- **运营操作**：请稍后点击重试获取完整 AI 汇总，或根据上方已查实数据及引用条款直接核对后台记录。",
            "- **人工审批**：降级模式下不会自动发起任何写操作。",
        ]
    )
    return "\n".join(lines)


_INTERNAL_ORDER_CONTEXT_KEYS: tuple[str, ...] = (
    "_diagnose_step_limit_reached",
    "_diagnose_soft_timeout",
    "_diagnose_early_stop",
    "_diagnose_termination_reason",
    "_workspace_repos_state",
)

_GUARDRAIL_ERROR_CODE_ZH: dict[str, str] = {
    "G1_INVALID_DSN": "数据源连接配置无效或不可用",
    "G1_DATASOURCE_UNAVAILABLE": "数据源未启用或不可用",
    "G1_POOL_SATURATED": "数据源连接繁忙，请稍后重试",
    "G1_CONNECTION_FAILED": "数据源连接失败",
    "G2_NON_SELECT": "查询结构不合法，仅允许安全只读查询",
    "G2_MULTI_STATEMENT": "不允许一次执行多条查询语句",
    "G2_SELECT_STAR": "禁止使用通配符全列查询，请显式指定必要字段",
    "G2_LEADING_WILDCARD": "禁止使用前导通配符模糊匹配",
    "G2_UNCONSTRAINED_JOIN": "关联查询缺少有效关联条件",
    "G2_MISSING_OR_TRIVIAL_WHERE": "查询缺少有效过滤条件",
    "G2_SENSITIVE_COLUMN_FORBIDDEN": "禁止访问敏感凭证列",
    "G2_LIMIT_EXCEEDED": "返回条数限制缺失或超出数据源上限",
    "G2_SCOPE_REQUIRED": "查询未限定账号授权范围",
    "G3_EXPLAIN_FAILED": "无法生成或读取查询执行计划",
    "G3_EXPLAIN_HIGH_COST": "查询估算扫描行数过高，已被护栏拦截",
    "G3_EXPLAIN_FULL_SCAN": "检测到高风险全表或全索引扫描，已被护栏拦截",
    "G3_EXPLAIN_TEMP_TABLE": "查询触发大规模临时表操作，已被护栏拦截",
    "G4_SHARD_ROUTING_REQUIRED": "分表查询未限定分片键或时间范围",
    "G4_TOO_MANY_SHARDS": "单次查询涉及过多物理分表",
    "G4_SHARD_TABLE_NOT_FOUND": "目标物理分表不存在",
    "G4_TEMPLATE_TABLE_FORBIDDEN": "禁止直接查询未指定分表后缀的模板母表",
    "G5_RESULT_TOO_LARGE": "查询返回数据体积超出上限",
    "G5_QUERY_TIMEOUT": "查询执行超时，已安全终止",
    "G5_QUERY_FAILED": "数据库查询执行失败",
    "G6_TURN_BUDGET_EXCEEDED": "本轮自动查询次数或耗时已达上限",
    "G7_PROBE_FAILED": "数据源连通性或权限检查失败",
    "G7_SCHEMA_FAILED": "表结构读取失败",
    "G7_SCOPE_DENIED": "无权访问目标数据范围",
    "G8_AUDIT_UNAVAILABLE": "查询审计服务暂不可用，已安全拦截",
    "TENANT_ACCESS_DENIED": "无权访问目标租户数据",
    "PERMISSION_DENIED": "权限不足，查询被拒绝",
    "TOOL_EXECUTION_ERROR": "查询工具执行异常",
    "EMPTY_SEARCH_SWITCH_REQUIRED": "连续多次搜索无命中，已提示切换检索维度",
}


def _safe_query_row_count(summary: dict[str, Any]) -> int:
    """读取只读查询返回行数（兼容 returned_rows 或 rows）。"""
    returned = summary.get("returned_rows")
    if isinstance(returned, int) and not isinstance(returned, bool) and returned > 0:
        return returned
    rows = summary.get("rows")
    if isinstance(rows, list):
        return len(rows)
    return 0


def _is_effective_code_hit(summary: Any) -> bool:
    """判断代码工具返回是否为有效非空命中。"""
    if not isinstance(summary, dict):
        return False
    if summary.get("ok") is False or summary.get("found") is False:
        return False
    if summary.get("matches") or summary.get("definitions"):
        return True
    content = summary.get("content")
    if isinstance(content, str):
        return bool(content.strip())
    return bool(content)


def _sanitize_query_summary_for_llm(summary: Any) -> Any:
    """浅拷贝清洗查询摘要：剥离 audit_log_id 并将 error_code 映射为中文说明。"""
    if not isinstance(summary, dict):
        return summary
    cleaned = dict(summary)
    cleaned.pop("audit_log_id", None)
    raw_code = cleaned.get("error_code")
    if isinstance(raw_code, str) and raw_code.strip():
        code_upper = raw_code.strip().upper()
        zh_reason = _GUARDRAIL_ERROR_CODE_ZH.get(code_upper)
        if zh_reason:
            cleaned["error_code"] = zh_reason
        elif re.fullmatch(r"G[1-8]_[A-Z0-9_]+", code_upper):
            cleaned["error_code"] = "安全护栏拦截或查询受限"
    return cleaned


def _sanitize_evidence_list_for_llm(raw_evidences: list[Any]) -> list[Any]:
    """浅拷贝清洗数据源证据列表中的摘要副本。"""
    cleaned_evidences: list[Any] = []
    for ev in raw_evidences:
        if isinstance(ev, dict):
            ev_copy = dict(ev)
            if isinstance(ev_copy.get("summary"), dict):
                ev_copy["summary"] = _sanitize_query_summary_for_llm(ev_copy["summary"])
            elif "audit_log_id" in ev_copy or "error_code" in ev_copy:
                ev_copy = _sanitize_query_summary_for_llm(ev_copy)
            cleaned_evidences.append(ev_copy)
        else:
            cleaned_evidences.append(ev)
    return cleaned_evidences


async def synthesize_node(
    state: AgentState,
    config: RunnableConfig = {},
) -> dict[str, Any]:
    _emit(
        "node_status",
        {"node": "synthesize_node", "status": "running", "label": "正在汇总排查证据与规则条款生成答复..."},
    )

    role = config.get("metadata", {}).get("user_role", state.get("user_role"))
    operator_view = role == "operator"
    support_view = role == "support"
    tech_view = role in ("admin", "developer")
    if not (support_view or tech_view):
        operator_view = True
    is_system_mechanism_q = is_pure_system_mechanism_query(str(state.get("user_query") or ""))
    if is_system_mechanism_q:
        system_prompt = _SYSTEM_MECHANISM_SYNTHESIS_PROMPT
    elif support_view:
        system_prompt = _SYNTHESIZE_SYSTEM_PROMPT + _SUPPORT_SYNTHESIS_RULE
    elif tech_view:
        # 研发/管理员：只拼公共底座 + 技术视角，彻底避开客服/运营互斥指令
        system_prompt = (
            _SYNTHESIS_COMMON_BASE
            + _DEVELOPER_SYNTHESIS_RULE.removesuffix(_SYNTHESIS_EVIDENCE_RULE)
        )
    else:
        operator_view = True
        system_prompt = _SYNTHESIS_COMMON_BASE + _OPERATOR_SYNTHESIS_RULE
    citations = state.get("citations") or []
    if (
        not is_system_mechanism_q
        and state.get("route_intent") == "rule_only"
        and not citations
        and await _workspace_has_real_sources(state.get("workspace_id"))
    ):
        msg = (
            "当前工作区尚未接入业务规则文档，无法依据内部规则直接提供标准或金额，"
            "请联系管理员在知识库中上传对应规则文档后再查询。"
        )
        _emit("token", {"content": msg})
        _emit(
            "node_status",
            {"node": "synthesize_node", "status": "done", "label": "答复生成完毕"},
        )
        return {
            "final_answer": msg,
            "messages": [AIMessage(content=msg)],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0},
            "dev_handoff": None,
        }

    citation_blocks = [
        f"[{c['index']}] 《{c['doc_title']}》- {c['section']}\n{c['snippet']}"
        for c in citations
    ]

    order_context = state.get("order_context") or {}
    tool_facts = order_context
    if operator_view:
        tool_facts = {
            name: value for name, value in order_context.items()
            if name not in DATASOURCE_READ_TOOLS
            and name not in CODE_READ_TOOLS
            and name not in (
                "datasource_evidences",
                "code_evidences",
                *_INTERNAL_ORDER_CONTEXT_KEYS,
                "playbook_result",
            )
        }
        tool_facts["工作区业务查询记录"] = [
            {"ok": ev["summary"].get("ok"), "rows": ev["summary"].get("rows") or []}
            for ev in (order_context.get("datasource_evidences") or [])
            if isinstance(ev, dict) and isinstance(ev.get("summary"), dict)
        ]
        query_result = order_context.get("safe_readonly_query")
        if query_result is not None:
            tool_facts["工作区业务查询"] = {
                "ok": query_result.get("ok"),
                "rows": query_result.get("rows") or [],
            }
        if order_context.get("playbook_result"):
            tool_facts["订单排查结论"] = sanitize_playbook_for_operator(
                order_context["playbook_result"]
            )
        raw_code_evidences = order_context.get("code_evidences") or []
        if raw_code_evidences:
            stripped_keys = {"snippet", "content", "path", "repo", "file_path", "symbol"}
            cleaned_rules: list[dict[str, Any]] = []
            for ev in raw_code_evidences:
                if not isinstance(ev, dict):
                    continue
                summary_obj = ev.get("summary")
                if not isinstance(summary_obj, dict):
                    continue
                sanitized_entry: dict[str, Any] = {}
                for k, v in summary_obj.items():
                    if k in stripped_keys:
                        continue
                    if isinstance(v, str):
                        sanitized_entry[k] = _hide_operator_technical_details(v, state)
                    else:
                        sanitized_entry[k] = v
                if sanitized_entry:
                    cleaned_rules.append(sanitized_entry)
            if cleaned_rules:
                tool_facts["业务规则说明"] = cleaned_rules
    else:
        tool_facts = {
            name: value
            for name, value in order_context.items()
            if name not in _INTERNAL_ORDER_CONTEXT_KEYS
        }
        if isinstance(tool_facts.get("safe_readonly_query"), dict):
            tool_facts["safe_readonly_query"] = _sanitize_query_summary_for_llm(
                tool_facts["safe_readonly_query"]
            )
        raw_ds_evidences = tool_facts.get("datasource_evidences")
        if isinstance(raw_ds_evidences, list):
            tool_facts["datasource_evidences"] = _sanitize_evidence_list_for_llm(
                raw_ds_evidences
            )
        raw_playbook = tool_facts.get("playbook_result")
        if isinstance(raw_playbook, dict) and isinstance(raw_playbook.get("evidence"), list):
            playbook_copy = dict(raw_playbook)
            playbook_copy["evidence"] = _sanitize_evidence_list_for_llm(
                raw_playbook["evidence"]
            )
            tool_facts["playbook_result"] = playbook_copy
    ds_evidences = [
        ev for ev in (order_context.get("datasource_evidences") or [])
        if isinstance(ev, dict) and isinstance(ev.get("summary"), dict)
    ]
    if not ds_evidences:
        datasource_query_status = "not_run"
    elif all(ev["summary"].get("ok") is not True for ev in ds_evidences):
        datasource_query_status = "all_failed"
    elif any(ev["summary"].get("ok") is not True for ev in ds_evidences):
        datasource_query_status = "partial_failed"
    else:
        datasource_query_status = "ok"

    termination_status_map = {
        "soft_timeout": "超时收口",
        "early_stop": "主动提前收口",
        "step_limit": "步数耗尽",
        "normal": "正常完成",
    }
    raw_termination_reason = order_context.get("_diagnose_termination_reason")
    if raw_termination_reason in termination_status_map:
        termination_reason = str(raw_termination_reason)
    elif (order_context.get("_diagnose_soft_timeout") or {}).get("reached"):
        termination_reason = "soft_timeout"
    elif (order_context.get("_diagnose_early_stop") or {}).get("reached"):
        termination_reason = "early_stop"
    elif (order_context.get("_diagnose_step_limit_reached") or {}).get("reached"):
        termination_reason = "step_limit"
    else:
        termination_reason = "normal"

    repos_state = order_context.get("_workspace_repos_state")
    if repos_state == "load_failed":
        repo_status_zh = "代码仓状态加载失败"
    elif repos_state == "loaded_with_repos" and bool(order_context.get("code_evidences")):
        repo_status_zh = "已挂载代码仓（本轮已检索）"
    elif repos_state == "loaded_with_repos":
        repo_status_zh = "已挂载代码仓（本轮未调用代码工具）"
    else:
        repo_status_zh = "未挂载代码仓"

    evidence_payload: dict[str, Any] = {
        "user_query": state["user_query"],
        "route_intent": state.get("route_intent"),
        "wants_ticket_action": state.get("wants_ticket_action", False),
        "数据库查询状态": {
            "not_run": "未执行",
            "all_failed": "全部受限/失败",
            "partial_failed": "部分失败",
            "ok": "正常",
        }.get(datasource_query_status, datasource_query_status),
        "排查终止状态": termination_status_map[termination_reason],
        "代码仓状态": repo_status_zh,
        "mcp_tool_facts": tool_facts,
        "approval_decision": state.get("approval_decision"),
        "ticket_execution_result": state.get("execution_result"),
    }
    if datasource_query_status == "all_failed":
        evidence_payload["system_notice"] = (
            "本轮数据库查询全部因安全护栏或执行异常未成功，尚未核实单据是否存在，"
            "严禁归因为单号或服务商编号录入有误。"
        )
    if termination_reason == "early_stop":
        early_stop_meta = order_context.get("_diagnose_early_stop") or {}
        if early_stop_meta.get("reason") == "consecutive_no_hit":
            failed_r = int(early_stop_meta.get("failed_rounds") or 0)
            zero_r = int(early_stop_meta.get("zero_row_rounds") or 0)
            early_stop_notice = (
                f"本轮因连续多轮未获得有效业务数据或代码命中而主动提前收口"
                f"（其中查询失败 {failed_r} 轮、查询返回 0 行 {zero_r} 轮），"
                "严禁表述为“本轮已查完可用步数”。"
            )
            if failed_r > 0 and zero_r == 0 and datasource_query_status != "all_failed":
                early_stop_notice += " 失败轮次尚未核实单据是否存在，严禁直接判定单据不存在。"
        else:
            early_stop_notice = (
                "本轮因连续探查表结构未定位到目标业务数据而主动提前收口，"
                "严禁表述为“本轮已查完可用步数”。"
            )
        if evidence_payload.get("system_notice"):
            evidence_payload["system_notice"] = (
                f"{evidence_payload['system_notice']} {early_stop_notice}"
            )
        else:
            evidence_payload["system_notice"] = early_stop_notice

    user_prompt = (
        "## 一、用户问题与系统排查事实（JSON）\n"
        f"```json\n{json.dumps(evidence_payload, ensure_ascii=False, indent=2)}\n```\n\n"
        "## 二、知识库检索条款（引用时请使用 [编号] 角标）\n"
        + ("\n\n".join(citation_blocks) if citation_blocks else "（无命中知识库条款）")
        + "\n\n请给出简洁清晰、结论先行的最终回复。"
    )

    llm = _build_llm(streaming=True)
    chunks: list[str] = []
    usage = {"prompt_tokens": 0, "completion_tokens": 0}
    degraded = False
    op_line_buf = ""
    support_line_buf = ""
    support_in_handoff = False
    support_in_fence = False
    tech_line_buf = ""
    tech_in_fence = False
    allow_support_handoff = (
        state.get("route_intent") == "ops_diagnose"
        and (bool(ds_evidences) or bool(order_context.get("code_evidences")))
    )

    try:
        async with asyncio.timeout(settings.llm_timeout_seconds):
            async for chunk in llm.astream(
                [
                    SystemMessage(content=system_prompt),
                    HumanMessage(content=user_prompt),
                ],
                config=config,
            ):
                text = getattr(chunk, "content", "")
                if isinstance(text, str) and text:
                    chunks.append(text)
                    if operator_view:
                        op_line_buf += text
                        op_line_buf, ready_lines = _flush_operator_line_buffer(
                            op_line_buf, state, flush_all=False
                        )
                        for piece in ready_lines:
                            _emit("token", {"content": piece})
                    elif support_view:
                        support_line_buf += text
                        support_line_buf, ready_lines, support_in_handoff, support_in_fence = _flush_support_line_buffer(
                            support_line_buf,
                            state,
                            allow_handoff=allow_support_handoff,
                            in_handoff=support_in_handoff,
                            in_fence=support_in_fence,
                            flush_all=False,
                        )
                        for piece in ready_lines:
                            _emit("token", {"content": piece})
                    else:
                        tech_line_buf += text
                        tech_line_buf, ready_lines, tech_in_fence = _flush_tech_line_buffer(
                            tech_line_buf, in_fence=tech_in_fence, flush_all=False
                        )
                        for piece in ready_lines:
                            _emit("token", {"content": piece})
                c_usage = _extract_usage(chunk)
                if c_usage["prompt_tokens"] or c_usage["completion_tokens"]:
                    usage = c_usage
    except Exception as exc:
        degraded = True
        err_reason = "LLM_TIMEOUT" if isinstance(exc, TimeoutError) else type(exc).__name__
        log_event(
            logger,
            "synthesize.llm_degraded",
            level=logging.WARNING,
            error_type=type(exc).__name__,
            error=str(exc),
            partial_chunks=len(chunks),
        )
        if operator_view and op_line_buf:
            op_line_buf, ready_lines = _flush_operator_line_buffer(
                op_line_buf, state, flush_all=True
            )
            for piece in ready_lines:
                _emit("token", {"content": piece})
        if support_view and support_line_buf:
            support_line_buf, ready_lines, support_in_handoff, support_in_fence = _flush_support_line_buffer(
                support_line_buf,
                state,
                allow_handoff=allow_support_handoff,
                in_handoff=support_in_handoff,
                in_fence=support_in_fence,
                flush_all=True,
            )
            for piece in ready_lines:
                _emit("token", {"content": piece})
        if tech_view and tech_line_buf:
            tech_line_buf, ready_lines, tech_in_fence = _flush_tech_line_buffer(
                tech_line_buf, in_fence=tech_in_fence, flush_all=True
            )
            for piece in ready_lines:
                _emit("token", {"content": piece})
        if operator_view or support_view:
            if not chunks:
                chunks.append(_OPERATOR_RETRY_ANSWER)
                _emit("token", {"content": _OPERATOR_RETRY_ANSWER})
                op_line_buf = ""
                support_line_buf = ""
            else:
                suffix = "\n\n> 提示：本次内容生成中途中断，请稍后重试。"
                chunks.append(suffix)
                _emit("token", {"content": suffix})
        elif not chunks:
            fallback_text = _build_degraded_answer(
                user_query=state["user_query"],
                order_context=state.get("order_context") or {},
                citations=citations,
                execution_result=state.get("execution_result"),
                error_reason=err_reason,
            )
            fallback_text = _sanitize_internal_runtime_leak(fallback_text)
            chunks.append(fallback_text)
            _emit("token", {"content": fallback_text})
        else:
            suffix = f"\n\n> 提示：上游模型流式响应中断（`{err_reason}`），以上为已生成的局部内容，请核实后重试。"
            chunks.append(suffix)
            _emit("token", {"content": suffix})

    if operator_view and op_line_buf:
        op_line_buf, ready_lines = _flush_operator_line_buffer(
            op_line_buf, state, flush_all=True
        )
        for piece in ready_lines:
            _emit("token", {"content": piece})
    if support_view and support_line_buf:
        support_line_buf, ready_lines, support_in_handoff, support_in_fence = _flush_support_line_buffer(
            support_line_buf,
            state,
            allow_handoff=allow_support_handoff,
            in_handoff=support_in_handoff,
            in_fence=support_in_fence,
            flush_all=True,
        )
        for piece in ready_lines:
            _emit("token", {"content": piece})
    if tech_view and tech_line_buf:
        tech_line_buf, ready_lines, tech_in_fence = _flush_tech_line_buffer(
            tech_line_buf, in_fence=tech_in_fence, flush_all=True
        )
        for piece in ready_lines:
            _emit("token", {"content": piece})

    final_answer = "".join(chunks).strip()
    if operator_view:
        final_answer = _hide_operator_technical_details(final_answer, state)
    elif support_view:
        final_answer = _sanitize_support_answer_sections(
            final_answer, state, allow_handoff=allow_support_handoff
        )
    elif tech_view:
        final_answer = _sanitize_internal_runtime_leak(final_answer)
    workspace_id = state.get("workspace_id")
    if final_answer and not degraded and workspace_id is not None:
        query = state["user_query"]
        log_id = await record_query_analytics(
            workspace_id=workspace_id,
            query=query,
            thread_id=state.get("thread_id"),
            user_id=state.get("user_id"),
            l1_short_circuited=False,
            bypass_l1=state.get("bypass_l1", False),
        )
        if log_id is not None:
            _, pattern_key, category = normalize_query_pattern(query)
            suggestion = await check_case_capture_suggestion(
                workspace_id, pattern_key, category, query, final_answer,
                settings.case_suggest_threshold,
            )
            if suggestion is not None:
                _emit("case_suggestion", suggestion)

    dev_handoff: dict[str, Any] | None = None
    if not operator_view:
        from wms_agent.graph.handoff import build_dev_handoff

        dev_handoff = build_dev_handoff(
            order_context=state.get("order_context"),
            tool_traces=state.get("tool_traces"),
            final_answer=final_answer,
        )
        if dev_handoff:
            _emit("dev_handoff", dev_handoff)

    _emit(
        "node_status",
        {
            "node": "synthesize_node",
            "status": "done",
            "label": "答复已降级输出（上游模型异常）" if degraded else "答复生成完毕",
        },
    )

    return {
        "final_answer": final_answer,
        "messages": [AIMessage(content=final_answer)],
        "usage": usage,
        "dev_handoff": dev_handoff,
    }
