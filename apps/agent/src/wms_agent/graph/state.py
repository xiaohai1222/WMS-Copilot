"""LangGraph AgentState 与自定义 Reducer 定义。"""

from __future__ import annotations

from typing import Annotated, Any, TypedDict

from langchain_core.messages import AnyMessage
from langgraph.graph.message import add_messages


def _merge_usage(left: dict[str, int] | None, right: dict[str, int] | None) -> dict[str, int]:
    """累加多个 LLM 节点消耗的 Token 统计。"""
    base = dict(left or {"prompt_tokens": 0, "completion_tokens": 0})
    if not right:
        return base
    return {
        "prompt_tokens": int(base.get("prompt_tokens", 0)) + int(right.get("prompt_tokens", 0)),
        "completion_tokens": int(base.get("completion_tokens", 0))
        + int(right.get("completion_tokens", 0)),
    }


def _merge_tool_traces(
    left: list[dict[str, Any]] | None,
    right: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """按 call_id 去重合并工具调用轨迹，防止节点重试时产生重复记录。"""
    if right is None:
        return list(left or [])
    by_id: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for item in list(left or []) + list(right):
        cid = str(item.get("call_id", ""))
        if cid not in by_id:
            order.append(cid)
        by_id[cid] = item
    return [by_id[cid] for cid in order]


class AgentState(TypedDict, total=False):
    """跨境云仓 Copilot 有状态图核心 State。"""

    # 对话消息历史（LangGraph 原生 add_messages Reducer）
    messages: Annotated[list[AnyMessage], add_messages]

    # 请求与运行上下文
    thread_id: str
    turn_id: str
    user_query: str
    retrieval_mode: str  # hybrid_rerank | vector_only | hybrid

    # 服务端可信身份与租户范围（P1-#1 收口：只由网关注入，不信客户端伪造）
    workspace_id: int | None
    user_id: int | None
    bypass_l1: bool
    l1_hit_case: dict[str, Any] | None
    operator_id: str
    allowed_tenants: list[str]
    user_role: str
    data_scope: dict[str, Any]

    # 路由决策与显式写操作意图门控
    route_intent: str          # rule_only | ops_diagnose
    diagnose_mode: str         # full | code_only
    clarify_prompt: str | None
    route_decision: dict[str, Any] | None
    wants_ticket_action: bool  # 仅用户明确要求建单/发起调账/申请赔付/提交修复/工单提案时为 True
    needs_rag: bool
    rule_kb_short_circuit: bool  # 本轮是否因工作区未接入规则文档而短路
    missing_tenant_prompt: str | None

    # 排查上下文与知识库引用
    tool_traces: Annotated[list[dict[str, Any]], _merge_tool_traces]
    order_context: dict[str, Any]
    conversation_slots: dict[str, Any]  # 会话级槽位记忆：order_no, tenant_id, sku, tracking_no, pending_query
    citations: list[dict[str, Any]]

    # HITL 提案、审批决策与执行结果
    pending_action: dict[str, Any] | None
    approval_decision: dict[str, Any] | None
    execution_result: dict[str, Any] | None

    # 输出与 Token 计量
    final_answer: str
    dev_handoff: dict[str, Any] | None  # 随 checkpoint 恢复本轮研发交接
    usage: Annotated[dict[str, int], _merge_usage]
