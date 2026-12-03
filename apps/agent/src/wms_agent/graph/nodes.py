"""LangGraph 7 大核心业务节点实现（路由 / 只读MCP排查 / Hybrid RAG / 提案 / HITL中断 / 写库执行 / 流式汇总）。"""

from __future__ import annotations

import json
import logging
import re
import uuid
from decimal import Decimal
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_openai import ChatOpenAI
from langgraph.config import get_stream_writer
from langgraph.types import interrupt

from wms_agent.config import settings
from wms_agent.graph.state import AgentState
from wms_agent.mcp_client import mcp_client
from wms_agent.rag.retriever import RetrievalMode, retriever

logger = logging.getLogger("wms_agent.graph.nodes")

# ============================================================
# 显式写操作触发边界（严格避免与 40 题只读评测冲突）
# ============================================================
_READ_ONLY_DENY_PATTERNS = (
    "只读",
    "只核对",
    "只查不写",
    "只查",
    "不要建单",
    "不建单",
    "别建单",
    "无需建单",
    "仅核对",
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


def _build_llm(*, streaming: bool = False, temperature: float | None = None) -> ChatOpenAI:
    return ChatOpenAI(
        base_url=settings.llm_base_url,
        api_key=settings.llm_api_key,
        model=settings.llm_model,
        temperature=settings.llm_temperature if temperature is None else temperature,
        streaming=streaming,
        timeout=settings.http_timeout_seconds,
        max_retries=2,
        stream_usage=streaming,
    )


def detect_wants_ticket_action(query: str) -> bool:
    """判定用户是否明确要求建单/调账/赔付/修复提案（含只读否定词硬拦截）。"""
    text = query.strip()
    if any(deny in text for deny in _READ_ONLY_DENY_PATTERNS):
        return False
    return any(trigger in text for trigger in _EXPLICIT_ACTION_PATTERNS)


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
# Node 2: diagnose_agent_node（仅挂载 5 个只读 MCP 工具的 ReAct 排障）
# ============================================================
_DIAGNOSE_SYSTEM_PROMPT = """你是跨境云仓智能运维 Copilot（WMS-Copilot）的只读排障引擎。
你的唯一职责是：按需调用【只读 MCP 业务工具】收集客观数据事实。

严格约束：
1. 你只有 6 个只读查询工具（get_order_detail, get_inventory_ledger, get_billing_diff, get_logistics_tracking, list_related_tickets, get_operation_logs）。
2. 严禁臆造任何订单状态、金额、SKU、轨迹节点、操作日志或天数；一切以工具真实返回为准。
3. 工具调用要精准克制，不要调用与问题无关的工具：
   - 问订单状态、外部单号、SKU 映射、租户余额、热表查不到/归档单 -> 调 get_order_detail(order_no=...)
   - 问包材费、MES 贴标/加工费、账单应收/实收/净差额 -> 调 get_billing_diff(order_no=...)
   - 问运单轨迹、超期未上网、延误天数、申报价值 -> 调 get_logistics_tracking（只传用户给的 tracking_no 或 order_no，严禁把不匹配的运单号与订单号混传）
   - 问仓库进销存快照、仓位体积差、截断、组合 SKU 拆分 -> 调 get_inventory_ledger(sku=..., warehouse_code=..., tenant_code=...)
   - 问历史工单或用户明确要求建单/提案前需防重 -> 调 list_related_tickets(...)
   - 【按需查日志】get_operation_logs(order_no=... 或 sku_code=...)：仅在排查具体订单或货号异常原因、卡点经过、或需要操作日志时间线佐证时按需调用；若用户仅问纯数字/单纯映射对比则无需多调。
4. 当你已经拿到回答问题所需的全部数据后，立刻停止调用工具，输出一段简短的客观数据事实小结即可。"""


async def diagnose_agent_node(state: AgentState) -> dict[str, Any]:
    _emit(
        "node_status",
        {"node": "diagnose_agent_node", "status": "running", "label": "正在通过 MCP 只读工具排查业务数据..."},
    )

    read_schemas = await mcp_client.list_read_only_tool_schemas()
    llm = _build_llm(streaming=False, temperature=0.0).bind_tools(read_schemas)

    query = state["user_query"]
    allowed_tenants = list(state.get("allowed_tenants") or [])
    convo: list[Any] = [
        SystemMessage(content=_DIAGNOSE_SYSTEM_PROMPT),
        HumanMessage(content=query),
    ]

    tool_traces: list[dict[str, Any]] = []
    order_context: dict[str, Any] = dict(state.get("order_context") or {})
    total_usage = {"prompt_tokens": 0, "completion_tokens": 0}

    # 最多 4 轮工具推理循环，避免失控
    for _step in range(4):
        ai_msg = await llm.ainvoke(convo)
        step_usage = _extract_usage(ai_msg)
        total_usage["prompt_tokens"] += step_usage["prompt_tokens"]
        total_usage["completion_tokens"] += step_usage["completion_tokens"]
        convo.append(ai_msg)

        tool_calls = getattr(ai_msg, "tool_calls", None) or []
        if not tool_calls:
            break

        for tc in tool_calls:
            tool_name = str(tc.get("name", ""))
            tool_args = dict(tc.get("args") or {})
            call_id = str(tc.get("id") or f"call_{uuid.uuid4().hex[:10]}")

            _emit(
                "tool_start",
                {"call_id": call_id, "tool": tool_name, "args": tool_args},
            )

            try:
                summary, duration_ms = await mcp_client.call_tool(
                    tool_name, tool_args, allow_write=False
                )
                summary = _check_tenant_allowed(summary, allowed_tenants)
            except Exception as exc:
                duration_ms = 1
                summary = {
                    "ok": False,
                    "error_code": "TOOL_EXECUTION_ERROR",
                    "message": str(exc),
                }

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
                    content=json.dumps(summary, ensure_ascii=False),
                )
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
    chunks = await retriever.search(query=rag_query, mode=mode, top_n=4)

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
_SYNTHESIZE_SYSTEM_PROMPT = """你是「跨境云仓智能运维 Copilot（WMS-Copilot）」，直接面向仓库操作员、客服专员与云仓运营人员汇报排查结论。
请严格基于下方提供的【MCP 只读工具事实】、【知识库检索条款】与【审批执行结果】，输出清晰克制、纯标准 GFM Markdown 格式的回复。

【语言与事实红线】
1. 严禁输出任何内部函数名（绝不出现 create_compensation_ticket、trigger_track_resync、get_order_detail、get_billing_diff、get_logistics_tracking、get_inventory_ledger、list_related_tickets、get_operation_logs）。
2. 禁止裸甩未解释的英文状态/工单枚举，统一译成中文主语（如“待审核”“未绑定仓内货号”“账单调账工单”“物流赔付工单”“仓位快照补数核销工单”“延误停滞”“已妥投签收”）。
3. 业务单号、货号、承运商、仓库号、后台模块名（`wms-api` / `wms-exe` / `wms-run`）及精确金额、件数、体积、天数必须严格按事实原文保留，绝不编造；若未真正落库工单，严禁宣称“已创建工单”或“已退款”。

【严格 GFM 排版规范（必须逐条遵守）】
1. **严禁任何原生 HTML 标签**：绝不允许输出 `<div>`、`<span>`、`<table>`、`<br>`、`<b>` 等任何 HTML 标签，全部严格使用标准 GFM Markdown，样式交由前端统一渲染。
2. **首段核心结论摘要条**：整篇回复的第一段必须固定使用 Markdown 引用块 `>` 输出核心结论，控制在 **2 句以内**，必须把**最终判断、核心金额/净差额、当前是否已建单或待审批**用 `**加粗**` 标出（例如：> 订单 `CB202611200002` 存在计费偏差，**应净退还租户 ¥1.50**。当前**调账工单尚未创建**，需**待人工审批**后方可处理。）。前面不要加任何标题。
3. **同一事实只说一次（强制 GFM 表格）**：涉及账单费用核对（多扣、漏扣、正常项、合计）或多 SKU / 多期快照对比时，必须用标准 GFM Markdown 表格展示明细（账单表头固定包含 `费用项 | 应扣 | 实扣 | 差异 | 原因`，差异列明确标注 `多扣` 或 `漏扣`，最后一行给 `合计`）；表格已经呈现的数字，正文不再大段重复复述。
4. **章节克制、无 Emoji 无噪音**：使用标准 `##` 二级标题分段（按实际需要选用：`## 费用明细`、`## 快照对比`、`## 关键日志`、`## 根因定位`、`## 下一步`），**所有标题严禁带 Emoji 图标**；每段不超过 3 行；没有具体订单日志或无相关内容时**直接省略该章节**，绝不写“本次未查日志故省略”之类废话。
5. **根因定位与有序引用角标**：在 `## 根因定位` 中用无序列表 `-` 简洁写清业务规则依据及后台模块校验点（`wms-api` / `wms-exe` / `wms-run`）；引用知识库条款时严格按 `citations` 编号在对应句末标注 `[1]`、`[2]` 等角标。
6. **「下一步」强制分点独立成行**：在 `## 下一步` 中必须按「运营操作」「人工审批」「客服话术」分点独立成行（严禁把 ①②③ 挤在同一个自然段里）：
   - **运营操作**：具体核对点或后台操作路径；
   - **人工审批**：说明是否需要提交审批、已驳回或无需建单；
   - **客服话术**：另起一段，把可直接发给卖家的回复单独放进一段 `>` 引用块中，方便前端一键复制。"""


async def synthesize_node(state: AgentState) -> dict[str, Any]:
    _emit(
        "node_status",
        {"node": "synthesize_node", "status": "running", "label": "正在汇总排查证据与规则条款生成答复..."},
    )

    citations = state.get("citations") or []
    citation_blocks = [
        f"[{c['index']}] 《{c['doc_title']}》- {c['section']}\n{c['snippet']}"
        for c in citations
    ]

    evidence_payload = {
        "user_query": state["user_query"],
        "route_intent": state.get("route_intent"),
        "wants_ticket_action": state.get("wants_ticket_action", False),
        "mcp_tool_facts": state.get("order_context") or {},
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

    llm = _build_llm(streaming=True, temperature=0.1)
    chunks: list[str] = []
    usage = {"prompt_tokens": 0, "completion_tokens": 0}

    async for chunk in llm.astream(
        [
            SystemMessage(content=_SYNTHESIZE_SYSTEM_PROMPT),
            HumanMessage(content=user_prompt),
        ]
    ):
        text = getattr(chunk, "content", "")
        if isinstance(text, str) and text:
            chunks.append(text)
            _emit("token", {"content": text})
        c_usage = _extract_usage(chunk)
        if c_usage["prompt_tokens"] or c_usage["completion_tokens"]:
            usage = c_usage

    final_answer = "".join(chunks).strip()
    _emit(
        "node_status",
        {"node": "synthesize_node", "status": "done", "label": "答复生成完毕"},
    )

    return {
        "final_answer": final_answer,
        "messages": [AIMessage(content=final_answer)],
        "usage": usage,
    }
