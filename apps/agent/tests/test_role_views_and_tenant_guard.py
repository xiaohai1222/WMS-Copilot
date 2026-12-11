from __future__ import annotations

from pathlib import Path
from typing import get_args

import pytest

from wms_agent.api.app import _chat_event_data
from wms_agent.api.schemas import UserRole
from wms_agent.graph.builder import _route_after_router
from wms_agent.graph.nodes import (
    _DEVELOPER_SYNTHESIS_RULE,
    _OPERATOR_SYNTHESIS_RULE,
    _SUPPORT_SYNTHESIS_RULE,
    _TECHNICAL_SYNTHESIS_RULE,
    _check_missing_tenant_prompt,
    detect_route_intent,
    router_node,
)
from wms_agent.migrations import DEFAULT_DEMO_USERS


def test_migration_007_and_demo_users() -> None:
    sql_path = Path(__file__).resolve().parents[3] / "infra" / "migrations" / "007_support_role_and_seed.sql"
    assert sql_path.exists()
    sql_text = sql_path.read_text(encoding="utf-8")
    assert "users_role_check" in sql_text
    assert "'support'" in sql_text
    assert "ops_alice" in sql_text
    assert "ops_bob" in sql_text

    by_user = {u["username"]: u for u in DEFAULT_DEMO_USERS}
    assert by_user["ops_alice"]["display_name"] == "运营 Alice"
    assert by_user["ops_alice"]["allowed_tenants"] == ["1008", "1009"]
    assert by_user["ops_bob"]["display_name"] == "运营 Bob"
    assert by_user["ops_bob"]["allowed_tenants"] == ["1008"]
    assert by_user["support_chen"]["role"] == "support"
    assert by_user["support_chen"]["allowed_tenants"] == []


def test_user_role_literal_and_sse_masking() -> None:
    assert set(get_args(UserRole)) == {"operator", "support", "developer", "admin"}
    raw = {"call_id": "c1", "tool": "search_code_symbol", "args": {"symbol": "OrderService"}}
    for role in ("admin", "developer", "support"):
        assert _chat_event_data("tool_start", raw, role) == raw
    masked = _chat_event_data("tool_start", raw, "operator")
    assert masked["hidden_details"] is True
    assert masked["args"] == {}


def test_detect_route_intent_with_real_order_no() -> None:
    assert detect_route_intent("请帮我查下 订单: SO202612110001 为什么卡住") == "ops_diagnose"
    assert detect_route_intent("运费计费规则是什么") == "rule_only"


def test_missing_tenant_prompt_rules() -> None:
    assert _check_missing_tenant_prompt("运费规则", "operator", None, [], "rule_only") is None
    assert _check_missing_tenant_prompt("查下 CB202611200001", "operator", None, [], "ops_diagnose") is None
    assert _check_missing_tenant_prompt("查下 服务商 1008 订单 SO202612110001", "support", None, [], "ops_diagnose") is None
    assert _check_missing_tenant_prompt("排查公用配置和SOP流程", "developer", None, [], "ops_diagnose") is None
    assert _check_missing_tenant_prompt("查下 订单 SO202612110001", "operator", {"tenant_ids": ["1008"]}, [], "ops_diagnose") is None

    multi_prompt = _check_missing_tenant_prompt(
        "查下 订单 SO202612110001", "operator", {"tenant_ids": ["1008", "1009"]}, [], "ops_diagnose"
    )
    assert multi_prompt is not None and "1008" in multi_prompt and "1009" in multi_prompt

    zero_prompt = _check_missing_tenant_prompt("查下 订单 SO202612110001", "operator", None, [], "ops_diagnose")
    assert zero_prompt is not None and "联系管理员" in zero_prompt

    tech_prompt = _check_missing_tenant_prompt("查下 订单 SO202612110001", "support", None, [], "ops_diagnose")
    assert tech_prompt is not None and "服务商/租户 ID" in tech_prompt


@pytest.mark.asyncio
async def test_router_node_and_builder_short_circuit() -> None:
    res = await router_node(
        {
            "user_query": "查下 订单 SO202612110001",
            "user_role": "support",
            "data_scope": {},
            "allowed_tenants": [],
        },
        config={"metadata": {"user_role": "support"}},
    )
    assert res["missing_tenant_prompt"]
    assert res["final_answer"] == res["missing_tenant_prompt"]
    assert _route_after_router(res) == "__end__"


def test_synthesis_rules_and_alias() -> None:
    assert _TECHNICAL_SYNTHESIS_RULE == _DEVELOPER_SYNTHESIS_RULE
    assert "严禁直接向运营承认系统缺陷" in _OPERATOR_SYNTHESIS_RULE
    assert "## 内部排查结论" in _SUPPORT_SYNTHESIS_RULE
    assert "## 对运营/卖家回复话术" in _SUPPORT_SYNTHESIS_RULE
    assert "## 转研发排查单" in _SUPPORT_SYNTHESIS_RULE
    assert "## 关键库表与日志证据" in _DEVELOPER_SYNTHESIS_RULE
    assert "## 代码分支与根因判断" in _DEVELOPER_SYNTHESIS_RULE
