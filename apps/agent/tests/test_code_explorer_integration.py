import json
from unittest.mock import AsyncMock, Mock, call

import pytest
from langchain_core.messages import AIMessage

from wms_agent.graph import nodes
from wms_agent.mcp_client import (
    CODE_CHAT_TOOL_SCHEMAS,
    CODE_READ_TOOLS,
    MCPToolsetClient,
    _normalize_code_tool_args,
)


TRACE_TOOL = "trace_cross_repo_flow"

# 契约 C9：与 MCP server.py 真实签名对齐的参数名集合（不含 workspace_id / ctx）
_MCP_CODE_TOOL_PARAM_NAMES = {
    "search_code_symbol": {"query", "repo_id", "max_results"},
    "read_code_slice": {"repo_id", "rel_path", "start_line", "end_line"},
    "locate_symbol_definition": {"symbol_name", "repo_id", "max_definitions", "body_lines"},
    "trace_cross_repo_flow": {"symbol", "max_repos", "max_hits_per_repo"},
}


@pytest.fixture
def diagnosis(monkeypatch):
    repos = AsyncMock(return_value=[])
    llm = Mock()
    llm.bind_tools.return_value = llm
    llm.ainvoke = AsyncMock()
    monkeypatch.setattr(nodes.db, "fetch_all", repos)
    monkeypatch.setattr(nodes.mcp_client, "list_read_only_tool_schemas", AsyncMock(return_value=[]))
    monkeypatch.setattr(nodes, "_build_llm", Mock(return_value=llm))
    monkeypatch.setattr(nodes, "_emit", Mock())
    monkeypatch.setattr(nodes.settings, "rag_prefetch_enabled", False)
    return repos, llm


def test_code_chat_tool_schemas_match_mcp_signatures():
    schema_by_name = {
        entry["function"]["name"]: entry["function"]["parameters"]
        for entry in CODE_CHAT_TOOL_SCHEMAS
    }
    assert set(schema_by_name) == set(_MCP_CODE_TOOL_PARAM_NAMES)
    for tool_name, expected_params in _MCP_CODE_TOOL_PARAM_NAMES.items():
        params = schema_by_name[tool_name]
        assert set(params["properties"]) == expected_params
    read_slice = schema_by_name["read_code_slice"]
    assert set(read_slice["required"]) == {"repo_id", "rel_path", "start_line", "end_line"}


def test_call_code_tool_alias_fallback():
    assert _normalize_code_tool_args(
        "search_code_symbol", {"query": "x", "limit": 3}
    ) == {"query": "x", "max_results": 3}
    assert _normalize_code_tool_args(
        "read_code_slice", {"repo_id": 1, "file_path": "src/A.java"}
    ) == {"repo_id": 1, "rel_path": "src/A.java", "start_line": 1, "end_line": 150}
    assert _normalize_code_tool_args(
        "read_code_slice", {"repo_id": 1, "rel_path": "src/A.java", "start_line": 20}
    ) == {"repo_id": 1, "rel_path": "src/A.java", "start_line": 20, "end_line": 169}


@pytest.mark.asyncio
async def test_call_code_tool_forwards_normalized_args(monkeypatch):
    client = MCPToolsetClient(mcp_url="http://127.0.0.1:8101/mcp", internal_token="test-token")
    captured: list[tuple[str, dict]] = []

    async def fake_trusted(tool_name: str, arguments: dict, *, timeout_seconds: float):
        captured.append((tool_name, dict(arguments)))
        return {"ok": True}, 1

    monkeypatch.setattr(client, "_call_trusted_tool", fake_trusted)

    await client.call_code_tool(
        "search_code_symbol",
        {"workspace_id": 1, "query": "OrderService", "limit": 5},
    )
    await client.call_code_tool(
        "read_code_slice",
        {"workspace_id": 1, "repo_id": 7, "file_path": "a/Order.java"},
    )
    await client.call_code_tool(
        "read_code_slice",
        {"workspace_id": 1, "repo_id": 7, "rel_path": "b/X.java", "start_line": 10},
    )

    assert captured == [
        ("search_code_symbol", {"workspace_id": 1, "query": "OrderService", "max_results": 5}),
        (
            "read_code_slice",
            {
                "workspace_id": 1,
                "repo_id": 7,
                "rel_path": "a/Order.java",
                "start_line": 1,
                "end_line": 150,
            },
        ),
        (
            "read_code_slice",
            {
                "workspace_id": 1,
                "repo_id": 7,
                "rel_path": "b/X.java",
                "start_line": 10,
                "end_line": 159,
            },
        ),
    ]


def test_trace_cross_repo_flow_schema():
    assert TRACE_TOOL in CODE_READ_TOOLS
    schema = next(
        entry["function"]["parameters"]
        for entry in CODE_CHAT_TOOL_SCHEMAS
        if entry["function"]["name"] == TRACE_TOOL
    )
    assert schema["required"] == ["symbol"]
    assert {name: value["type"] for name, value in schema["properties"].items()} == {
        "symbol": "string",
        "max_repos": "integer",
        "max_hits_per_repo": "integer",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(("has_repos", "max_steps"), [(False, 4), (True, 10)])
async def test_diagnosis_round_limit_and_rag_prefetch(monkeypatch, diagnosis, has_repos, max_steps):
    repos, llm = diagnosis
    if has_repos:
        repos.return_value = [{"id": 7, "name": "orders"}]

    llm.ainvoke.return_value = AIMessage(
        content="", tool_calls=[{"name": "get_order_detail", "args": {}, "id": "order"}]
    )
    tool = AsyncMock(side_effect=[({"round": step}, 1) for step in range(1, max_steps + 1)])
    monkeypatch.setattr(nodes.mcp_client, "call_tool", tool)
    monkeypatch.setattr(nodes.settings, "rag_prefetch_enabled", True)
    monkeypatch.setattr(
        nodes, "_build_rag_query", lambda query, context: str(context["get_order_detail"]["round"])
    )
    prefetch = Mock(return_value=None)
    monkeypatch.setattr(nodes.retriever, "prefetch", prefetch)

    result = await nodes.diagnose_agent_node({"workspace_id": 12, "user_role": "developer", "user_query": "排查订单流转"})
    assert result["order_context"]["_diagnose_step_limit_reached"] == {
        "reached": True,
        "max_steps": max_steps,
        "collected_tools": max_steps,
    }

    assert llm.ainvoke.await_count == tool.await_count == max_steps
    # 挂仓/挂库场景关闭 RAG prefetch，避免与真实数据源排查抢窗口
    expected_prefetch = [] if has_repos else [str(step) for step in range(1, max_steps)]
    assert [entry.kwargs["query"] for entry in prefetch.call_args_list] == expected_prefetch
    schemas = llm.bind_tools.call_args.args[0]
    assert (TRACE_TOOL in [entry["function"]["name"] for entry in schemas]) == has_repos
    prompt = llm.ainvoke.call_args.args[0][0].content
    if has_repos:
        assert "跨仓库、后台定时任务或队列流转" in prompt
        assert f"优先调用 {TRACE_TOOL}" in prompt
        assert "再用 read_code_slice" in prompt
    else:
        assert TRACE_TOOL not in prompt


@pytest.mark.asyncio
async def test_diagnosis_preserves_cross_repo_trace_and_both_slices(monkeypatch, diagnosis):
    repos, llm = diagnosis
    repos.return_value = [{"id": 7, "name": "orders"}, {"id": 8, "name": "jobs"}]
    trace_args = {"symbol": "dispatch_order", "max_hits_per_repo": 2}
    first_slice = {"repo_id": 7, "rel_path": "dispatch.py", "start_line": 2, "end_line": 8}
    second_slice = {"repo_id": 8, "rel_path": "jobs.py", "start_line": 4, "end_line": 9}
    llm.ainvoke.side_effect = [
        AIMessage(content="", tool_calls=[{"name": TRACE_TOOL, "args": trace_args, "id": "trace"}]),
        AIMessage(
            content="",
            tool_calls=[
                {"name": "read_code_slice", "args": first_slice, "id": "slice-1"},
                {"name": "read_code_slice", "args": second_slice, "id": "slice-2"},
            ],
        ),
        AIMessage(content="完成"),
    ]
    summaries = [{"ok": True, "repos": [7, 8]}, {"content": "publish()"}, {"content": "consume()"}]
    tool = AsyncMock(side_effect=[(summary, 1) for summary in summaries])
    monkeypatch.setattr(nodes.mcp_client, "call_code_tool", tool)
    existing_evidences = [{"tool": "search_code_symbol", "args": {}, "summary": {}}]

    result = await nodes.diagnose_agent_node(
        {
            "workspace_id": 12,
            "user_role": "developer",
            "user_query": "定位订单队列流转",
            "order_context": {"code_evidences": existing_evidences},
        }
    )

    names = [TRACE_TOOL, "read_code_slice", "read_code_slice"]
    args = [trace_args, first_slice, second_slice]
    assert tool.await_args_list == [
        call(name, {**tool_args, "workspace_id": 12})
        for name, tool_args in zip(names, args, strict=True)
    ]
    context = result["order_context"]
    assert "_diagnose_step_limit_reached" not in context
    assert len(existing_evidences) == 1
    assert context["code_evidences"] == [
        *existing_evidences,
        *[
            {"tool": name, "args": tool_args, "summary": summary}
            for name, tool_args, summary in zip(names, args, summaries, strict=True)
        ],
    ]
    assert context[TRACE_TOOL] == summaries[0]
    assert context["read_code_slice"] == summaries[-1]


@pytest.mark.asyncio
async def test_diagnosis_follows_business_method_definition(monkeypatch, diagnosis):
    repos, llm = diagnosis
    repos.return_value = [{"id": 7, "name": "orders"}]
    name = "locate_symbol_definition"
    args = {"symbol_name": "OrderService.validateOrder", "repo_id": 7}
    summary = {"ok": True, "definitions": [{"content": "@Transactional\nvoid validateOrder() {}"}]}
    tool = AsyncMock(return_value=(summary, 1))
    monkeypatch.setattr(nodes.mcp_client, "call_code_tool", tool)
    llm.ainvoke.side_effect = [
        AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": "definition"}]),
        AIMessage(content="完成"),
    ]
    existing = {"tool": "search_code_symbol", "args": {}, "summary": {}}

    result = await nodes.diagnose_agent_node(
        {
            "workspace_id": 12,
            "user_role": "developer",
            "user_query": "继续追踪订单校验方法",
            "order_context": {"code_evidences": [existing]},
        }
    )

    tool.assert_awaited_once_with(name, {**args, "workspace_id": 12})
    assert result["order_context"]["code_evidences"] == [
        existing,
        {"tool": name, "args": args, "summary": summary},
    ]
    schema = next(
        entry["function"]["parameters"]
        for entry in llm.bind_tools.call_args.args[0]
        if entry["function"]["name"] == name
    )
    assert schema["required"] == ["symbol_name"]
    assert {key: prop["type"] for key, prop in schema["properties"].items()} == {
        "symbol_name": "string",
        "repo_id": "integer",
        "max_definitions": "integer",
        "body_lines": "integer",
    }
    prompt = llm.ainvoke.call_args.args[0][0].content
    assert f"优先调用 {name}" in prompt
    assert "ClassName.methodName、方法名、类名或 MyBatis SQL id" in prompt
    assert "获取含注解的方法体" in prompt


def test_compact_tool_message_preserves_6000_character_slice():
    summary = {"ok": True, "content": "x" * 6000}
    assert json.loads(nodes._compact_tool_message(summary)) == summary


@pytest.mark.asyncio
async def test_datasource_evidence_accumulates_and_operator_prompt_omits_metadata(
    monkeypatch, diagnosis
):
    fetch_all, llm = diagnosis
    datasource_name = "fixture_log_source"
    table_name = "fixture_internal_log"
    fetch_all.side_effect = [
        [{"id": 4, "name": datasource_name, "engine": "mysql", "sharding_rules": {}}],
        [{"id": 7, "name": "orders"}],
    ]
    statements = [f"SELECT id FROM {table_name} WHERE id = {idx}" for idx in range(11)]
    calls = [
        {"name": "safe_readonly_query", "args": {"datasource_id": 4, "sql": sql}, "id": str(idx)}
        for idx, sql in enumerate(statements)
    ]
    llm.ainvoke.side_effect = [
        AIMessage(content="", tool_calls=calls[:2]),
        AIMessage(content="", tool_calls=calls[2:]),
        AIMessage(content="完成"),
    ]
    summaries = [{"ok": True, "rows": [{"单号": idx}]} for idx in range(11)]
    monkeypatch.setattr(
        nodes.mcp_client, "call_datasource_tool",
        AsyncMock(side_effect=[(summary, 1) for summary in summaries]),
    )
    previous = [{"summary": {"ok": False}, "sql": "old query"}]
    result = await nodes.diagnose_agent_node({
        "workspace_id": 12,
        "user_id": 9,
        "user_role": "developer",
        "data_scope": {},
        "user_query": "排查订单流转",
        "order_context": {"datasource_evidences": previous},
    })
    assert len(previous) == 1
    context = result["order_context"]
    assert context["datasource_evidences"] == [
        {
            "datasource_id": 4,
            "datasource_name": datasource_name,
            "sql": sql,
            "summary": {**summary, "datasource_name": datasource_name},
        }
        for sql, summary in zip(statements[1:], summaries[1:], strict=True)
    ]
    assert context["safe_readonly_query"] == context["datasource_evidences"][-1]["summary"]

    diagnose_prompt = llm.ainvoke.call_args.args[0][0].content
    for rule in (
        "大表/日志库查询铁律", "索引列、时间列与分表规则", "LIKE '%...%'",
        "LEFT(col, 800)", "服务重启导致状态悬挂", "Redis 或本地缓存脏数据",
        "外部入参异常", "异步队列积压或多数据源切库",
    ):
        assert rule in diagnose_prompt

    async def stream(messages, *, config):
        system_prompt, user_prompt = [message.content for message in messages]
        assert "待人工补查项" in system_prompt
        assert "当前挂载的本地代码版本" in system_prompt
        assert "当前深度上限" in system_prompt
        for private in ("SELECT", table_name, datasource_name, "datasource_evidences"):
            assert private not in user_prompt
        payload = json.loads(user_prompt.split("```json\n", 1)[1].split("```", 1)[0])
        facts = payload["mcp_tool_facts"]
        assert facts["工作区业务查询记录"] == summaries[1:]
        assert facts["工作区业务查询"] == summaries[-1]
        yield AIMessage(content="已核查订单记录。")

    llm.astream = stream
    response = await nodes.synthesize_node({"user_query": "排查订单流转", "order_context": context})
    assert response["final_answer"] == "已核查订单记录。"


@pytest.mark.asyncio
async def test_inspect_datasource_schema_table_pattern_forwarding_and_sharding_prompt(
    monkeypatch, diagnosis
):
    from wms_agent.mcp_client import DATASOURCE_CHAT_TOOL_SCHEMAS

    schema = next(
        entry["function"]["parameters"]
        for entry in DATASOURCE_CHAT_TOOL_SCHEMAS
        if entry["function"]["name"] == "inspect_datasource_schema"
    )
    assert schema["properties"]["table_pattern"]["type"] == "string"

    fetch_all, llm = diagnosis
    fetch_all.side_effect = [
        [{"id": 4, "name": "wms_shard_db", "engine": "mysql", "sharding_rules": {}}],
    ]
    llm.ainvoke.side_effect = [
        AIMessage(
            content="",
            tool_calls=[
                {
                    "id": "call_schema",
                    "name": "inspect_datasource_schema",
                    "args": {"datasource_id": 4, "table_pattern": " tb_task_order% "},
                }
            ],
        ),
        AIMessage(content="DONE"),
    ]
    ds_tool = AsyncMock(return_value=({"ok": True, "tables": ["tb_task_order8"], "table_count": 100}, 5))
    monkeypatch.setattr(nodes.mcp_client, "call_datasource_tool", ds_tool)

    await nodes.diagnose_agent_node({
        "workspace_id": 12,
        "user_id": 9,
        "user_role": "operator",
        "data_scope": {},
        "user_query": "查一下分表任务日志",
    })

    ds_tool.assert_awaited_once_with(
        "inspect_datasource_schema",
        {"workspace_id": 12, "datasource_id": 4, "table_pattern": "tb_task_order%"},
    )
    prompt = llm.ainvoke.call_args.args[0][0].content
    assert "supplierId % 100" in prompt
    assert "supplierId % 10" in prompt
    assert "tb_task_order8" in prompt
    assert "table_pattern" in prompt


@pytest.mark.asyncio
async def test_operator_role_hides_repos_and_scrubs_repo_and_system_terms(monkeypatch, diagnosis):
    fetch_all, llm = diagnosis
    fetch_all.return_value = [{"id": 7, "name": "wms-api", "language_stack": "java"}]
    llm.ainvoke.return_value = AIMessage(content="DONE")

    await nodes.diagnose_agent_node({
        "workspace_id": 12,
        "user_role": "operator",
        "user_query": "订单为什么一直卡住",
    })

    # operator 角色不查询代码仓，不绑定 CODE_CHAT_TOOL_SCHEMAS，不注入代码仓清单
    fetch_all.assert_not_awaited()
    bound_names = [entry["function"]["name"] for entry in llm.bind_tools.call_args.args[0]]
    for code_tool in CODE_READ_TOOLS:
        assert code_tool not in bound_names
    diagnose_prompt = llm.ainvoke.call_args.args[0][0].content
    assert "【当前工作区已启用的代码仓库】" not in diagnose_prompt
    assert "wms-api" not in diagnose_prompt

    # synthesize_node 对 operator 启用运营视图与兜底脱敏
    captured_prompts: dict[str, str] = {}

    async def stream(messages, *, config):
        captured_prompts["system"] = messages[0].content
        yield AIMessage(
            content=(
                "疑似 wms-api、wms-exe、wms-run、wms-web、wms-other-run、"
                "wms-trackInfo-run、wms-zipLabel-run 模块异常，"
                "且本次自动排查已到步数上限，未检索到代码版本。"
            )
        )

    llm.astream = stream
    result = await nodes.synthesize_node(
        {
            "user_query": "订单为什么卡住",
            "user_role": "operator",
            "order_context": {"get_order_detail": {"ok": True}},
        }
    )
    assert "运营 → 客服 → 技术" in captured_prompts["system"]
    assert "运营自查" in captured_prompts["system"]
    assert "联系客服跟进" in captured_prompts["system"]
    assert "客服参考回复" not in captured_prompts["system"]

    answer = result["final_answer"]
    for forbidden in (
        "wms-api",
        "wms-exe",
        "wms-run",
        "wms-web",
        "wms-other-run",
        "wms-trackInfo-run",
        "wms-zipLabel-run",
        "本次自动排查已到步数上限",
        "步数上限",
        "未检索到代码版本",
    ):
        assert forbidden not in answer


def test_app_chat_event_data_operator_tool_labels():
    from wms_agent.api.app import _chat_event_data

    expected_actions = {
        "inspect_datasource_schema": "核对业务数据结构",
        "safe_readonly_query": "查询订单与操作记录",
        "get_order_detail": "查询订单详情",
        "get_operation_logs": "查询操作轨迹",
        "get_billing_diff": "核对账单费用",
        "get_logistics_tracking": "查询物流轨迹",
        "get_inventory_ledger": "核对库存流水",
        "list_related_tickets": "查询关联工单",
        "some_unknown_tool": "核查业务信息",
    }
    for tool_name, action in expected_actions.items():
        start_ev = _chat_event_data(
            "tool_start",
            {"call_id": "c1", "tool": tool_name, "args": {"order_no": "CB1"}},
            "operator",
        )
        assert start_ev["display_label"] == f"正在{action}"
        assert start_ev["hidden_details"] is True
        assert start_ev["args"] == {}

        end_ev = _chat_event_data(
            "tool_end",
            {"call_id": "c1", "tool": tool_name, "duration_ms": 12, "summary": {"ok": True}},
            "operator",
        )
        assert end_ev["display_label"] == f"已{action}"
        if tool_name == "safe_readonly_query":
            assert end_ev["summary"] == {"ok": True, "row_count": 0, "rows": []}
        else:
            assert end_ev["summary"] == {"ok": True}

    raw = {"call_id": "c2", "tool": "get_order_detail", "args": {"order_no": "CB1"}}
    assert _chat_event_data("tool_start", raw, "developer") == {**raw, "hidden_details": False}
    assert _chat_event_data("tool_start", raw, "admin") == {**raw, "hidden_details": False}
