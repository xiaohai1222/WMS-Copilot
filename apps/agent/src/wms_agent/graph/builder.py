"""LangGraph StateGraph 装配、条件边定义与 PostgreSQL Checkpointer 挂载。"""

from __future__ import annotations

from typing import Any

from langgraph.graph import END, START, StateGraph

from wms_agent.graph.checkpointer import checkpointer_manager
from wms_agent.graph.nodes import (
    action_proposal_node,
    case_short_circuit_node,
    diagnose_agent_node,
    execute_action_node,
    human_approval_node,
    rag_node,
    router_node,
    synthesize_node,
)
from wms_agent.graph.state import AgentState


def _route_after_router(state: AgentState) -> str:
    if state.get("missing_tenant_prompt") or state.get("clarify_prompt"):
        return END
    if state.get("route_intent") == "rule_only":
        return "rag_node"
    return "diagnose_agent_node"


def _route_after_rag(state: AgentState) -> str:
    if state.get("rule_kb_short_circuit"):
        return END
    return "action_proposal_node"


def _route_after_proposal(state: AgentState) -> str:
    if state.get("pending_action"):
        return "human_approval_node"
    return "synthesize_node"


def _route_after_approval(state: AgentState) -> str:
    approval = state.get("approval_decision") or {}
    decision = str(approval.get("decision", "reject")).lower()
    if decision in ("approve", "edit"):
        return "execute_action_node"
    return "synthesize_node"


def build_wms_graph(*, checkpointer: Any | None = None) -> Any:
    """构建并编译 8 节点跨境云仓 Copilot 状态机。"""
    builder: StateGraph[AgentState] = StateGraph(AgentState)

    builder.add_node("case_short_circuit_node", case_short_circuit_node)
    builder.add_node("router_node", router_node)
    builder.add_node("diagnose_agent_node", diagnose_agent_node)
    builder.add_node("rag_node", rag_node)
    builder.add_node("action_proposal_node", action_proposal_node)
    builder.add_node("human_approval_node", human_approval_node)
    builder.add_node("execute_action_node", execute_action_node)
    builder.add_node("synthesize_node", synthesize_node)

    builder.add_edge(START, "case_short_circuit_node")
    builder.add_conditional_edges(
        "case_short_circuit_node",
        lambda state: END if state.get("l1_hit_case") else "router_node",
        {END: END, "router_node": "router_node"},
    )
    builder.add_conditional_edges(
        "router_node",
        _route_after_router,
        {
            END: END,
            "rag_node": "rag_node",
            "diagnose_agent_node": "diagnose_agent_node",
        },
    )
    builder.add_edge("diagnose_agent_node", "rag_node")
    builder.add_conditional_edges(
        "rag_node",
        _route_after_rag,
        {END: END, "action_proposal_node": "action_proposal_node"},
    )
    builder.add_conditional_edges(
        "action_proposal_node",
        _route_after_proposal,
        {
            "human_approval_node": "human_approval_node",
            "synthesize_node": "synthesize_node",
        },
    )
    builder.add_conditional_edges(
        "human_approval_node",
        _route_after_approval,
        {
            "execute_action_node": "execute_action_node",
            "synthesize_node": "synthesize_node",
        },
    )
    builder.add_edge("execute_action_node", "synthesize_node")
    builder.add_edge("synthesize_node", END)

    saver = checkpointer if checkpointer is not None else checkpointer_manager.get_saver()
    return builder.compile(checkpointer=saver)


_compiled_graph: Any | None = None


def get_compiled_graph() -> Any:
    """获取默认挂载 PostgreSQL Checkpointer 的编译图单例。"""
    global _compiled_graph
    if _compiled_graph is None:
        _compiled_graph = build_wms_graph()
    return _compiled_graph


def reset_compiled_graph() -> None:
    """重置编译图缓存（便于测试中模拟服务进程重启后从 PostgreSQL Checkpointer 断点恢复）。"""
    global _compiled_graph
    _compiled_graph = None
