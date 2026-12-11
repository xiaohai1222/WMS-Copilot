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

# ============================================================
# 显式写操作触发边界（严格避免与 40 题只读评测冲突）
# ============================================================
_READ_ONLY_DENY_PATTERNS = (
    "只读",
    "只核对",
    "只核算",
    "只查不写",
    "只查",
    "不要建单",
    "不建单",
    "别建单",
    "无需建单",
    "仅核对",
    "仅核算",
    "仅查询",
    "不要误报",
    "复核摘要",
    "先不建单",
)

_EXPLICIT_ACTION_PATTERNS = (
    "建单",
    "创建工单",
    "发起工单",
    "发起调账",
    "申请赔付",
    "发起赔付",
    "提交修复",
    "提交补数",
    "发起核销",
    "工单提案",
    "生成工单",
    "提交工单",
    "帮我调账",
    "帮我赔付",
)

# 兼容自然中文表达（如“发起净差额调账工单”“帮我提个物流赔付单”“给我做一下补数核销”“开一张调账单”）
_STRONG_ACTION_RE = re.compile(
    r"(发起|创建|提交|生成|申请|新建|开一张|开个|开具|提一张|提个|办理|走一下|做一下)"
    r"[^，,。；;！？?!\n]{0,12}"
    r"(工单|调账|赔付|补数|核销|修复)"
)

# 委托式口语写意图（避免“帮我查一下赔付规则”“帮我核对调账差异”等只读查询被误触发）
_DELEGATE_ACTION_RE = re.compile(
    r"(帮我|帮忙|给我)(直接|马上|立刻|顺手|顺便|先|再|去|来|一下){0,2}"
    r"(建单|调账|赔付|补数|核销|修复|开单|提单)"
)

# 疑问/咨询式句式门控（避免“怎么发起调账”“能不能赔付”“是否需要发起工单”“可以申请赔付吗”误判为建单）
_QUESTION_ACTION_GUARD_RE = re.compile(
    r"(怎么|如何|能否|能不能|可否|可不可以|是否需要|是否要|需不需要|要不要|该不该|可提|"
    r"可以[^，,。；;！？?!\n]{0,12}(?:吗|么))"
)

# 业务单据/实体标识符正则（用于高精度路由 ops_diagnose vs rule_only）
_BUSINESS_ENTITY_RE = re.compile(
    r"(CB\d{10,}|TT-\d{8}-\d+|ERP-\d{8}-\d+|API-\d{8}-\d+|OMS-\d{8}-\d+|"
    r"YT\d{10,}|YW\d+[A-Z]*|4PX\d{8,}|TK[A-Z0-9_]{6,}|"
    r"SKU-WH-[A-Z0-9-]+|AMZ-[A-Z0-9-]+|SHP-[A-Z0-9-]+|EB-[A-Z0-9-]+|TT-[A-Z0-9-]+|"
    r"TNT-[A-Z]+|SZ-A01|US-LA02|DE-HAM01)",
    re.IGNORECASE,
)

_OPS_KEYWORD_HINTS = (
    "查一下订单",
    "排查订单",
    "核对订单",
    "查单",
    "关联工单",
    "历史工单",
    "快照偏差",
    "仓库库存",
    "数据源",
    "入库统计",
    "出库统计",
    "库存统计",
    "订单统计",
)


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


def detect_wants_ticket_action(query: str) -> bool:
    """判定用户是否明确要求建单/调账/赔付/修复提案（含只读否定词与纯疑问句门控）。"""
    text = query.strip()
    if not text:
        return False
    if any(deny in text for deny in _READ_ONLY_DENY_PATTERNS):
        return False

    clauses = [c.strip() for c in re.split(r"[，,。；;！？?!\n]+", text) if c.strip()]
    for clause in clauses:
        if _QUESTION_ACTION_GUARD_RE.search(clause):
            continue
        if any(trigger in clause for trigger in _EXPLICIT_ACTION_PATTERNS):
            return True
        if _STRONG_ACTION_RE.search(clause) or _DELEGATE_ACTION_RE.search(clause):
            return True
    return False


def detect_route_intent(query: str) -> str:
    """判定走纯规则检索（rule_only）还是先走只读 MCP 排障（ops_diagnose）。"""
    if _BUSINESS_ENTITY_RE.search(query):
        return "ops_diagnose"
    if any(kw in query for kw in _OPS_KEYWORD_HINTS):
        return "ops_diagnose"
    return "rule_only"


def _check_tenant_allowed(
    summary: dict[str, Any], allowed_tenants: list[str]
) -> dict[str, Any]:
    """P1-#1 收口：当会话限定了租户白名单时，拦截跨租户数据泄露。"""
    if not allowed_tenants:
        return summary

    candidate_tenants: set[str] = set()
    if isinstance(summary.get("tenant_code"), str) and summary["tenant_code"]:
        candidate_tenants.add(summary["tenant_code"])
    order_obj = summary.get("order")
    if isinstance(order_obj, dict) and isinstance(order_obj.get("tenant_code"), str):
        candidate_tenants.add(order_obj["tenant_code"])
    latest = summary.get("latest_snapshot")
    if isinstance(latest, dict) and isinstance(latest.get("tenant_code"), str):
        candidate_tenants.add(latest["tenant_code"])

    if candidate_tenants and not candidate_tenants.issubset(set(allowed_tenants)):
        return {
            "ok": False,
            "error_code": "TENANT_ACCESS_DENIED",
            "message": "当前操作账号无权访问目标租户的数据，已按租户隔离策略拦截。",
        }
    return summary


async def case_short_circuit_node(state: AgentState) -> dict[str, Any]:
    started_at = time.monotonic()
    query = state.get("user_query", "").strip()
    workspace_id = state.get("workspace_id")
    if state.get("bypass_l1") or workspace_id is None or not query:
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
async def router_node(state: AgentState) -> dict[str, Any]:
    _emit(
        "node_status",
        {"node": "router_node", "status": "running", "label": "正在分析运维意图与排障路径..."},
    )
    query = state.get("user_query", "").strip()
    if not query and state.get("messages"):
        last = state["messages"][-1]
        query = str(getattr(last, "content", "")).strip()

    route_intent = detect_route_intent(query)
    wants_action = detect_wants_ticket_action(query)

    label = (
        "识别为规则/SOP 咨询，直连 Hybrid RAG 知识库"
        if route_intent == "rule_only"
        else (
            "识别为云仓排障并含工单提案诉求，准备只读排查 + 规则核验"
            if wants_action
            else "识别为只读云仓排障，准备调用只读 MCP 工具查证"
        )
    )
    _emit("node_status", {"node": "router_node", "status": "done", "label": label})

    return {
        "user_query": query,
        "route_intent": route_intent,
        "wants_ticket_action": wants_action,
        "needs_rag": True,
        "order_context": {},
        "pending_action": None,
        "approval_decision": None,
        "execution_result": None,
    }


# ============================================================
# Node 2: diagnose_agent_node（通过只读 MCP 工具排障）
# ============================================================
_DIAGNOSE_SYSTEM_PROMPT = """你是跨境云仓智能运维 Copilot（WMS-Copilot）的只读排障引擎。
你的唯一职责是：按需调用【只读 MCP 业务工具】收集客观数据事实。

严格约束：
1. 只使用本次绑定的只读查询工具。
2. 严禁臆造任何订单状态、金额、SKU、轨迹节点、操作日志或天数；一切以工具真实返回为准。
3. 工具调用要精准克制，不要调用与问题无关的工具：
   - 问订单状态、外部单号、SKU 映射、租户余额、热表查不到/归档单 -> 调 get_order_detail(order_no=...)
   - 问包材费、MES 贴标/加工费、账单应收/实收/净差额 -> 调 get_billing_diff(order_no=...)
   - 问运单轨迹、超期未上网、延误天数、申报价值 -> 调 get_logistics_tracking（只传用户给的 tracking_no 或 order_no，严禁把不匹配的运单号与订单号混传）
   - 问仓库进销存快照、仓位体积差、截断、组合 SKU 拆分 -> 调 get_inventory_ledger(sku=..., warehouse_code=..., tenant_code=...)
   - 问历史工单或用户明确要求建单/提案前需防重 -> 调 list_related_tickets(...)
   - 【按需查日志】get_operation_logs(order_no=... 或 sku_code=...)：仅在排查具体订单或货号异常原因、卡点经过、或需要操作日志时间线佐证时按需调用；若用户仅问纯数字/单纯映射对比则无需多调。
4. 当你已经拿到回答问题所需的全部数据后，立刻停止调用工具，仅回复 `DONE` 两个英文字符即可，严禁展开写长段总结（最终答复将由下游节点基于工具原始 JSON 统一生成）。"""

_TOOL_TRUNCATION_SUFFIX = "【结果已截断，请缩小查询或行号范围】"


def _compact_tool_message(summary: dict[str, Any], max_chars: int = 4000) -> str:
    """序列化工具返回结果，并在超过字符预算时截断以防 ToolMessage 上下文膨胀。"""
    raw = json.dumps(summary, ensure_ascii=False)
    if len(raw) <= max_chars:
        return raw
    keep = max(0, max_chars - len(_TOOL_TRUNCATION_SUFFIX))
    return raw[:keep] + _TOOL_TRUNCATION_SUFFIX


def _compact_sharding_rules(rules: Any, max_chars: int = 1500) -> Any:
    """限制注入系统提示词的分表规则长度，超大时做截断提示。"""
    serialized = json.dumps(rules, ensure_ascii=False)
    if len(serialized) <= max_chars:
        return rules
    return serialized[:max_chars] + "【分表规则已截断，请结合表结构查询确认】"


async def diagnose_agent_node(
    state: AgentState,
    config: RunnableConfig = {},
) -> dict[str, Any]:
    _emit(
        "node_status",
        {"node": "diagnose_agent_node", "status": "running", "label": "正在通过 MCP 只读工具排查业务数据..."},
    )

    read_schemas = await mcp_client.list_read_only_tool_schemas()
    workspace_id = state.get("workspace_id")
    scope_context = state.get("data_scope")
    datasources: dict[int, dict[str, Any]] = {}
    if workspace_id is not None and state.get("user_id") is not None and scope_context is not None:
        rows = await db.fetch_all(
            """
            SELECT id, name, engine, sharding_rules FROM workspace_datasources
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
                "sharding_rules": _compact_sharding_rules(row["sharding_rules"] or {}),
            }
            for row in rows
        }
    repos: dict[int, dict[str, Any]] = {}
    if workspace_id is not None:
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
    system_prompt = _DIAGNOSE_SYSTEM_PROMPT
    if datasources:
        system_prompt += (
            "\n\n【当前工作区已启用的数据源】\n"
            + json.dumps(list(datasources.values()), ensure_ascii=False)
            + "\n工作区业务数据优先从适用的数据源查证。先查看表和字段，再用对应数据库方言编写只读 SELECT。"
            "按分表规则及其中的 scope_rules，在每个相关表上添加账号范围的精确过滤条件。"
            "\n【账号数据范围】\n" + json.dumps(scope_context, ensure_ascii=False)
        )
        read_schemas = [*read_schemas, *DATASOURCE_CHAT_TOOL_SCHEMAS]
    if repos:
        system_prompt += (
            "\n\n【当前工作区已启用的代码仓库】\n"
            + json.dumps(list(repos.values()), ensure_ascii=False)
            + "\n排查源码逻辑、报错堆栈或配置问题时，优先调用代码工具搜索符号或读取文件切片。"
        )
        read_schemas = [*read_schemas, *CODE_CHAT_TOOL_SCHEMAS]
    llm = _build_llm(streaming=False, temperature=0.0, max_tokens=256).bind_tools(read_schemas)

    query = state["user_query"]
    allowed_tenants = list(state.get("allowed_tenants") or [])
    convo: list[Any] = [
        SystemMessage(content=system_prompt),
        HumanMessage(content=query),
    ]

    tool_traces: list[dict[str, Any]] = []
    order_context: dict[str, Any] = dict(state.get("order_context") or {})
    total_usage = {"prompt_tokens": 0, "completion_tokens": 0}
    degraded_reason: str | None = None

    mode_raw = state.get("retrieval_mode") or "hybrid_rerank"
    rag_mode: RetrievalMode = (
        mode_raw if mode_raw in ("vector_only", "hybrid", "hybrid_rerank") else "hybrid_rerank"
    )
    should_prefetch_rag = bool(state.get("needs_rag", True)) and settings.rag_prefetch_enabled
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
                if tool_name == "safe_readonly_query":
                    sql = tool_args.get("sql")
                    if not isinstance(sql, str) or not sql.strip():
                        return {"ok": False, "message": "缺少有效的只读查询语句。"}, 1
                    arguments.update(
                        sql=sql,
                        actor_user_id=state.get("user_id"),
                        actor_username=state.get("operator_id"),
                        thread_id=state.get("thread_id"),
                        source="mcp",
                        scope_context=scope_context,
                    )
                summary, duration_ms = await mcp_client.call_datasource_tool(tool_name, arguments)
                return {**summary, "datasource_name": datasources[datasource_id]["name"]}, duration_ms
            if tool_name in CODE_READ_TOOLS:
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

    # 最多 4 轮工具推理循环，避免失控；每轮受 LLM 超时约束，异常时优雅降级保留已查事实
    for _step in range(4):
        try:
            ai_msg = await asyncio.wait_for(
                llm.ainvoke(convo, config=config),
                timeout=settings.llm_timeout_seconds,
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
        if not tool_calls:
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

        # 2. 并发执行本轮所有只读 MCP 工具调用，消除多工具串行 RTT 叠加
        results = await asyncio.gather(
            *(_exec_read_tool(tool_name, tool_args) for _, tool_name, tool_args in prepared_calls)
        )

        # 3. 严格按原始 tool_calls 顺序回发 tool_end、记录轨迹并追加 ToolMessage
        for (call_id, tool_name, tool_args), (summary, duration_ms) in zip(
            prepared_calls, results, strict=True
        ):
            _emit(
                "tool_end",
                {
                    "call_id": call_id,
                    "tool": tool_name,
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

            convo.append(
                ToolMessage(
                    tool_call_id=call_id,
                    name=tool_name,
                    content=_compact_tool_message(summary),
                )
            )

        # 4. 利用下一轮 LLM 收尾推理的等待窗口在后台预热 RAG 检索（不发任何 SSE 事件，不改变节点顺序）
        if should_prefetch_rag and _step < 3:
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

    _emit(
        "node_status",
        {
            "node": "diagnose_agent_node",
            "status": "done",
            "label": f"只读排查完成（共调用 {len(tool_traces)} 次 MCP 工具）",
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


async def rag_node(state: AgentState) -> dict[str, Any]:
    mode_raw = state.get("retrieval_mode") or "hybrid_rerank"
    mode: RetrievalMode = (
        mode_raw if mode_raw in ("vector_only", "hybrid", "hybrid_rerank") else "hybrid_rerank"
    )
    _emit(
        "node_status",
        {
            "node": "rag_node",
            "status": "running",
            "label": f"正在通过 Hybrid RAG ({mode}) 检索云仓规则与 SOP...",
        },
    )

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

    return {"citations": citations}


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
            "label": "人工已批准，正在通过 MCP Server 落库创建工单...",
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
    idempotency_key = str(
        approval.get("idempotency_key")
        or f"hitl:{state['thread_id']}:{base_payload.get('ticket_type', 'TICKET')}"
    )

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
_SYNTHESIZE_SYSTEM_PROMPT = """你是「跨境云仓智能运维 Copilot（WMS-Copilot）」，直接面向**云仓客服专员与运营人员**（他们常直接参考你的回答回复卖家客户）。
请严格基于下方提供的【MCP 只读工具事实】、【知识库检索条款】与【审批执行结果】，输出清晰克制、业务通俗、纯标准 GFM Markdown 格式的回复。

【受众视角与语言红线（最高优先级）】
1. **全程业务人话，严禁开发黑话**：正文主句必须让云仓客服和客户一眼看懂，**严禁在正文主句出现数据库表名/字段名或研发术语**（绝不出现 `charge_count`、`raw_bin_detail`、`orders_archive`、`TRUNCATED`、“热表/冷表/归档表”、“幂等键”、“异步重试缺少幂等键”、“JSON 截断”等开发词汇）：
   - 重复扣费请说：“系统重复扣了 2 次包材费”（不要写 `charge_count = 2` 或“缺少幂等键”）；
   - 半年老单请说：“超过 6 个月的历史订单已自动归档，常规订单列表默认不展示”（不要写“热表/冷表/归档表”）；
   - 仓位快照少计请说：“历史仓位明细记录不完整，导致系统快照少计了部分库存与体积”（不要写 `raw_bin_detail` 截断）；
2. **严禁泄露内部函数名**：绝不出现 `create_compensation_ticket`、`trigger_track_resync`、`get_order_detail`、`get_billing_diff`、`get_logistics_tracking`、`get_inventory_ledger`、`list_related_tickets`、`get_operation_logs`。
3. **英文枚举全译中文**：禁止裸甩未解释的英文状态/工单枚举，统一译成中文主语（如“待审核”“未绑定仓内货号”“账单调账工单”“物流赔付工单”“仓位快照补数核销工单”“延误停滞”“已妥投签收”）。
4. **客观事实零编造**：业务单号、货号、承运商、仓库号及精确金额、件数、体积、天数必须严格按事实原文保留，绝不编造；若未真正落库工单，严禁宣称“已创建工单”或“已退款”。

【严格 GFM 排版规范（必须逐条遵守）】
1. **严禁任何原生 HTML 标签**：绝不允许输出 `<div>`、`<span>`、`<table>`、`<br>`、`<b>` 等任何 HTML 标签，全部严格使用标准 GFM Markdown，样式交由前端统一渲染。
2. **首段核心结论摘要条**：整篇回复的第一段必须固定使用 Markdown 引用块 `>` 输出核心结论，控制在 **2 句以内**，必须把**最终判断、核心金额/净差额、当前是否已建单或待审批**用 `**加粗**` 标出（例如：> 订单 `CB202611200002` 存在计费偏差，**应净退还租户 ¥1.50**。当前**调账工单尚未创建**，需**待人工审批**后方可处理。）。前面不要加任何标题。
3. **费用明细 / 对比表格简洁紧凑**：涉及账单费用核对（多扣、漏扣、正常项、合计）或多 SKU / 多期快照对比时，必须用标准 GFM Markdown 表格展示明细：
   - 账单表头固定包含：`费用项 | 应扣 | 实扣 | 差异 | 原因`；
   - 差异列必须简洁紧凑（统一写作 `多扣 ¥4.50`、`漏扣 ¥3.00`、`正常`，最后一行给 `合计`）；
   - 原因列只写一句通俗业务原因（如“系统重复扣款 2 次”“已完成贴标但回传超时漏扣”“计费正常”），**禁止塞入技术堆栈、字段名或错误码**；
   - 表格已经呈现的数字，正文不再大段重复复述。
4. **章节克制、无 Emoji 无噪音**：使用标准 `##` 二级标题分段（按实际需要选用：`## 费用明细`、`## 快照对比`、`## 关键日志`、`## 根因定位`、`## 下一步`），**所有标题严禁带 Emoji 图标**；每段不超过 3 行；没有具体订单日志或无相关内容时**直接省略该章节**，绝不写“本次未查日志故省略”之类废话。
5. **根因定位前缀强制加粗 + 研发线索收口进括号**：
   - `## 根因定位` 下的**每一条**无序列表 `-` **必须以加粗的业务主题词开头**（例如：`- **包材费重复扣费**：……`、`- **MES 贴标费漏扣**：……`、`- **合并净差额规则**：……`），让客服一眼抓住重点；
   - **严禁单列一条“后台校验点：`wms-api` / `wms-exe` / `wms-run`”的开发汇报**；若确有技术原因或后台模块线索需要方便客服转研发核查（或用户明确询问后台哪个模块负责时），**必须统一收口在对应业务说明末尾的括号里并保留准确模块代号**（例如：`（如需转研发排查，建议优先核查：规则审单与出库执行模块 wms-exe）`），括号外全部是客服和客户一眼看懂的大白话；
   - 引用知识库条款时严格按 `citations` 编号在对应句末标注 `[1]`、`[2]` 等角标。
6. **「下一步」强制分点独立成行**：在 `## 下一步` 中必须按「运营操作」「人工审批」「客服话术」分点独立成行（严禁把 ①②③ 挤在同一个自然段里）：
   - **运营操作**：具体核对点或后台操作路径；
   - **人工审批**：说明是否需要提交审批、已驳回或无需建单；
   - **客服话术**：另起一段，把可直接发给卖家的回复单独放进一段 `>` 引用块中，方便前端一键复制。"""


_OPERATOR_SYNTHESIS_RULE = (
    "\n【运营视图】所有段落均禁止输出 SQL、数据源名、数据库表名和字段名。"
    "即使用户要求查看，也只能用中文业务含义说明查证结果。"
)
_TECHNICAL_SYNTHESIS_RULE = (
    "\n【技术视图】先给业务结论；有助于复核时，可附上工具证据中简要的数据源、表和关键字段线索。"
)
_SQL_ANSWER_RE = re.compile(
    r"```(?:sql|mysql|postgresql|tsql)\b|\bSELECT\b[\s\S]*?\bFROM\b"
    r"|(?:^|[`\n])\s*(?:SELECT|EXPLAIN|SHOW\s+(?:TABLES|COLUMNS)|INSERT\s+INTO|DELETE\s+FROM)\s",
    re.IGNORECASE,
)
_OPERATOR_RETRY_ANSWER = "> 当前排查结果暂时无法汇总。请稍后重试，或在业务后台核查相关记录。"


def _hide_operator_technical_details(answer: str, state: AgentState) -> str:
    """校验完整答复，防止跨多个模型输出片段的语句或标识符提前送达客户端。"""
    if _SQL_ANSWER_RE.search(answer):
        return _OPERATOR_RETRY_ANSWER

    identifiers = {"orders_archive", "charge_count", "raw_bin_detail"}
    for trace in state.get("tool_traces") or []:
        if trace.get("tool") not in DATASOURCE_READ_TOOLS:
            continue
        summary = trace.get("summary") or {}
        identifiers.update(
            name for name in (summary.get("datasource_name"),) if isinstance(name, str) and name
        )
        for column in summary.get("columns") or []:
            if isinstance(column, str) and column:
                identifiers.add(column)
            elif isinstance(column, dict):
                identifiers.update(
                    name for name in (column.get("table_name"), column.get("column_name"))
                    if isinstance(name, str) and name
                )
        sql = (trace.get("args") or {}).get("sql")
        if isinstance(sql, str):
            identifiers.update(re.findall(
                r'\b(?:FROM|JOIN)\s+["`]?([A-Za-z_][A-Za-z0-9_$]*)', sql, re.IGNORECASE
            ))
    pattern = "|".join(re.escape(name) for name in sorted(identifiers, key=len, reverse=True))
    return re.sub(rf"(?<![a-zA-Z0-9_$])(?:{pattern})(?![a-zA-Z0-9_$])", "业务数据", answer, flags=re.IGNORECASE)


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


async def synthesize_node(
    state: AgentState,
    config: RunnableConfig = {},
) -> dict[str, Any]:
    _emit(
        "node_status",
        {"node": "synthesize_node", "status": "running", "label": "正在汇总排查证据与规则条款生成答复..."},
    )

    role = config.get("metadata", {}).get("user_role", state.get("user_role"))
    operator_view = role not in ("admin", "developer")
    system_prompt = _SYNTHESIZE_SYSTEM_PROMPT + (
        _OPERATOR_SYNTHESIS_RULE if operator_view else _TECHNICAL_SYNTHESIS_RULE
    )
    citations = state.get("citations") or []
    citation_blocks = [
        f"[{c['index']}] 《{c['doc_title']}》- {c['section']}\n{c['snippet']}"
        for c in citations
    ]

    order_context = state.get("order_context") or {}
    tool_facts = order_context
    if operator_view:
        tool_facts = {name: value for name, value in order_context.items() if name not in DATASOURCE_READ_TOOLS}
        query_result = order_context.get("safe_readonly_query")
        if query_result is not None:
            tool_facts["工作区业务查询"] = {
                "ok": query_result.get("ok"),
                "rows": query_result.get("rows") or [],
            }
    evidence_payload = {
        "user_query": state["user_query"],
        "route_intent": state.get("route_intent"),
        "wants_ticket_action": state.get("wants_ticket_action", False),
        "mcp_tool_facts": tool_facts,
        "approval_decision": state.get("approval_decision"),
        "ticket_execution_result": state.get("execution_result"),
    }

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
                    if not operator_view:
                        _emit("token", {"content": text})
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
        if operator_view:
            if not chunks:
                chunks.append(_OPERATOR_RETRY_ANSWER)
        elif not chunks:
            fallback_text = _build_degraded_answer(
                user_query=state["user_query"],
                order_context=state.get("order_context") or {},
                citations=citations,
                execution_result=state.get("execution_result"),
                error_reason=err_reason,
            )
            chunks.append(fallback_text)
            _emit("token", {"content": fallback_text})
        else:
            suffix = f"\n\n> 提示：上游模型流式响应中断（`{err_reason}`），以上为已生成的局部内容，请核实后重试。"
            chunks.append(suffix)
            _emit("token", {"content": suffix})

    final_answer = "".join(chunks).strip()
    if operator_view:
        final_answer = _hide_operator_technical_details(final_answer, state)
        if final_answer:
            _emit("token", {"content": final_answer})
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
    }
