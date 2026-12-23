from __future__ import annotations

from pathlib import Path
from typing import get_args
from unittest.mock import AsyncMock, Mock

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from wms_agent.api.app import _chat_event_data, _sanitize_execution_result_for_role
from wms_agent.api.schemas import UserRole
from wms_agent.graph.builder import _route_after_rag, _route_after_router
from wms_agent.graph.guards import (
    DEFAULT_CLARIFY_PROMPT,
    _extract_tenant_supplement,
    classify_fast_route,
    merge_conversation_slots,
    should_bypass_l1_short_circuit,
)
from wms_agent.graph.nodes import (
    _DEVELOPER_SYNTHESIS_RULE,
    _OPERATOR_RETRY_ANSWER,
    _OPERATOR_SYNTHESIS_RULE,
    _SUPPORT_SYNTHESIS_RULE,
    _SYNTHESIS_BUSINESS_AUDIENCE_RULE,
    _SYNTHESIS_COMMON_BASE,
    _SYNTHESIS_EVIDENCE_RULE,
    _TECHNICAL_SYNTHESIS_RULE,
    _check_missing_tenant_prompt,
    _flush_operator_line_buffer,
    case_short_circuit_node,
    detect_route_intent,
    rag_node,
    router_node,
    synthesize_node,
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
    raw_start = {"call_id": "c1", "tool": "search_code_symbol", "args": {"symbol": "OrderService"}}
    raw_end = {
        "call_id": "c1",
        "tool": "search_code_symbol",
        "duration_ms": 12,
        "summary": {"ok": True, "matches": [{"symbol": "OrderService"}]},
    }
    for role in ("admin", "developer"):
        assert _chat_event_data("tool_start", raw_start, role) == {
            **raw_start,
            "display_label": "正在检索代码符号",
            "hidden_details": False,
        }
        assert _chat_event_data("tool_end", raw_end, role) == {
            **raw_end,
            "display_label": "已检索代码符号",
            "hidden_details": False,
        }

    support_start = _chat_event_data("tool_start", raw_start, "support")
    assert support_start["hidden_details"] is True
    assert support_start["args"] == {}
    assert support_start["display_label"] == "正在核查系统业务规则"
    support_end = _chat_event_data("tool_end", raw_end, "support")
    assert support_end["hidden_details"] is True
    assert support_end["args"] == {}
    assert support_end["display_label"] == "已核查系统业务规则"

    failed_end = _chat_event_data(
        "tool_end",
        {"call_id": "c2", "tool": "search_code_symbol", "summary": {"ok": False}},
        "developer",
    )
    assert failed_end["display_label"] == "检索代码符号失败"
    empty_matches_end = _chat_event_data(
        "tool_end",
        {"call_id": "c3", "tool": "search_code_symbol", "summary": {"ok": True, "matches": []}},
        "developer",
    )
    assert empty_matches_end["display_label"] == "已检索代码符号（无匹配记录）"
    empty_rows_end = _chat_event_data(
        "tool_end",
        {"call_id": "c4", "tool": "safe_readonly_query", "summary": {"ok": True, "rows": []}},
        "developer",
    )
    assert empty_rows_end["display_label"] == "已查询订单与操作记录（无匹配记录）"

    masked_start = _chat_event_data("tool_start", raw_start, "operator")
    assert masked_start["hidden_details"] is True
    assert masked_start["args"] == {}
    assert masked_start["display_label"] == "正在核查系统业务规则"

    masked_timeline = _chat_event_data(
        "tool_end",
        {
            "call_id": "c5",
            "tool": "safe_readonly_query",
            "args": {"sql": "SELECT * FROM orders_archive"},
            "duration_ms": 18,
            "summary": {
                "ok": True,
                "row_count": 2,
                "rows": [
                    {
                        "time": "2026-12-14 09:00:00",
                        "title": "orders_archive 同步",
                        "content": "SELECT id FROM orders_archive",
                    },
                    {
                        "time": "2026-12-14 09:01:00",
                        "title": "异常节点",
                        "content": "wms-api 调用 orders_archive 超时",
                    },
                ],
            },
        },
        "operator",
    )
    assert masked_timeline["hidden_details"] is True
    assert masked_timeline["args"] == {}
    assert masked_timeline["display_label"] == "已查询订单与操作记录"
    timeline_text = str(masked_timeline["summary"]["rows"])
    for forbidden in ("SELECT", "orders_archive", "wms-api"):
        assert forbidden not in timeline_text

    masked_write_fail = _chat_event_data(
        "tool_end",
        {
            "call_id": "c6",
            "tool": "create_compensation_ticket",
            "args": {"order_no": "SO202612110001"},
            "duration_ms": 25,
            "summary": {"ok": False, "error": "MySQL IntegrityError on tb_ticket"},
        },
        "operator",
    )
    assert masked_write_fail["hidden_details"] is True
    assert masked_write_fail["args"] == {}
    assert masked_write_fail["display_label"] == "提交处理工单失败"
    assert masked_write_fail["summary"]["ok"] is False
    assert masked_write_fail["summary"]["message"] == "操作未能完成，请联系管理员核对"
    assert "MySQL" not in masked_write_fail["summary"]["message"]
    assert "tb_ticket" not in masked_write_fail["summary"]["message"]


def test_detect_route_intent_with_real_order_no() -> None:
    assert detect_route_intent("请帮我查下 订单: SO202612110001 为什么卡住") == "ops_diagnose"
    assert detect_route_intent("运费计费规则是什么") == "rule_only"


def test_missing_tenant_prompt_rules() -> None:
    assert _check_missing_tenant_prompt("运费规则", "operator", None, [], "rule_only") is None
    assert _check_missing_tenant_prompt("查下 CB202611200001", "operator", None, [], "ops_diagnose") is None
    assert _check_missing_tenant_prompt("查下 服务商 1008 订单 SO202612110001", "support", None, [], "ops_diagnose") is None
    assert _check_missing_tenant_prompt("排查公用配置和SOP流程", "developer", None, [], "ops_diagnose") is None
    assert (
        _check_missing_tenant_prompt(
            "查一下订单表结构和对应 Service 源码", "developer", None, [], "ops_diagnose"
        )
        is None
    )
    assert _check_missing_tenant_prompt("查下 订单 SO202612110001", "operator", {"tenant_ids": ["1008"]}, [], "ops_diagnose") is None

    multi_prompt = _check_missing_tenant_prompt(
        "查下 订单 SO202612110001", "operator", {"tenant_ids": ["1008", "1009"]}, [], "ops_diagnose"
    )
    assert multi_prompt is not None and "1008" in multi_prompt and "1009" in multi_prompt

    zero_prompt = _check_missing_tenant_prompt("查下 订单 SO202612110001", "operator", None, [], "ops_diagnose")
    assert zero_prompt is not None and "联系管理员" in zero_prompt

    tech_prompt = _check_missing_tenant_prompt("查下 订单 SO202612110001", "support", None, [], "ops_diagnose")
    assert tech_prompt is not None and "服务商/租户 ID" in tech_prompt

    # 无 bound_tenants 的研发/客服查仓库配置/按月日志表放行；有 bound_tenants 时不绕过
    assert _check_missing_tenant_prompt("查一下 tb_warehouse 仓库时区和 tb_apilog", "support", None, [], "ops_diagnose") is None
    assert _check_missing_tenant_prompt("查一下 tb_warehouse 仓库时区和 tb_apilog", "developer", None, [], "ops_diagnose") is None
    bound_support_prompt = _check_missing_tenant_prompt(
        "查一下 tb_warehouse 仓库时区和 tb_apilog", "support", {"tenant_ids": ["1008"]}, [], "ops_diagnose"
    )
    assert bound_support_prompt is not None and "服务商/租户 ID" in bound_support_prompt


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
    assert "客服参考回复" not in _OPERATOR_SYNTHESIS_RULE
    assert "**联系客服跟进**" in _OPERATOR_SYNTHESIS_RULE
    assert "关键业务节点记录" in _OPERATOR_SYNTHESIS_RULE
    assert "绝不暴露表名、英文字段名、SQL 或系统模块名" in _OPERATOR_SYNTHESIS_RULE
    assert "## 内部排查结论" in _SUPPORT_SYNTHESIS_RULE
    assert "## 对运营/卖家回复话术" in _SUPPORT_SYNTHESIS_RULE
    assert "## 转研发排查单" in _SUPPORT_SYNTHESIS_RULE
    assert "## 关键库表与日志证据" in _DEVELOPER_SYNTHESIS_RULE
    assert "## 代码分支与根因判断" in _DEVELOPER_SYNTHESIS_RULE
    assert "_diagnose_step_limit_reached" in _DEVELOPER_SYNTHESIS_RULE
    assert "本轮已查完可用步数，以下线索待人工补查" in _DEVELOPER_SYNTHESIS_RULE
    assert "本轮已查完可用步数，以下线索待人工补查" in _TECHNICAL_SYNTHESIS_RULE
    assert (
        "严禁臆断分表/分库规则（未在工具返回或配置中明确看到分片键或取模规则时，绝不可凭表名后缀猜测按小时/按天/按月分表）"
        in _SYNTHESIS_COMMON_BASE
    )
    for rule in (_SYNTHESIS_BUSINESS_AUDIENCE_RULE, _SUPPORT_SYNTHESIS_RULE):
        assert "暂无需转研发，请先按上述话术核实单号与服务商编号；若核实无误仍无记录再发起升级" in rule
        assert "禁罗列空查表清单" in rule


@pytest.mark.asyncio
async def test_rag_node_filters_internal_citations_for_operator(monkeypatch) -> None:
    """运营过滤内部架构/排障手册类引用并重排 index；客服/研发完整保留。"""
    from wms_agent.graph import nodes

    class FakeChunk:
        def __init__(
            self,
            *,
            index: int,
            chunk_uid: str,
            doc_title: str,
            section_title: str,
            parent_content: str,
        ) -> None:
            self.index = index
            self.chunk_uid = chunk_uid
            self.doc_title = doc_title
            self.section_title = section_title
            self.parent_content = parent_content
            self.child_content = parent_content[:20]
            self.char_start = 0
            self.char_end = 20
            self.retrieval_mode = "hybrid_rerank"
            self.rerank_applied = True

    fake_chunks = [
        FakeChunk(
            index=1,
            chunk_uid="c1",
            doc_title="跨境云仓业务流程与后台服务模块排障定位手册",
            section_title="接口收单网关服务（wms-api）",
            parent_content="优先排查 wms-api / wms-exe 校验点",
        ),
        FakeChunk(
            index=2,
            chunk_uid="c2",
            doc_title="运费计费与包材费规则",
            section_title="包材费重复扣费处理",
            parent_content="同一订单重复扣包材费时应合并净差额调账",
        ),
        FakeChunk(
            index=3,
            chunk_uid="c3",
            doc_title="客服协作规范",
            section_title="面向仓库与客服的沟通原则",
            parent_content="对内可指明后台模块，对外使用业务话术",
        ),
        FakeChunk(
            index=4,
            chunk_uid="c4",
            doc_title="物流超期赔付规则",
            section_title="超期未上网赔付公式",
            parent_content="按承运商与延误天数计算赔付上限",
        ),
    ]

    async def fake_search(*, query, mode, top_n=4):
        return fake_chunks

    emitted: list[tuple[str, dict]] = []
    monkeypatch.setattr(nodes.retriever, "search", fake_search)
    monkeypatch.setattr(
        nodes,
        "_emit",
        lambda event, data: emitted.append((event, data)),
    )

    state = {"user_query": "包材费怎么处理", "order_context": {}}

    operator_res = await rag_node(state, config={"metadata": {"user_role": "operator"}})
    op_cites = operator_res["citations"]
    assert [c["chunk_id"] for c in op_cites] == ["c2", "c4"]
    assert [c["index"] for c in op_cites] == [1, 2]
    cite_events = [d for e, d in emitted if e == "citations"]
    assert cite_events
    assert [item["index"] for item in cite_events[-1]["items"]] == [1, 2]
    assert [item["chunk_id"] for item in cite_events[-1]["items"]] == ["c2", "c4"]

    for role in ("support", "developer"):
        emitted.clear()
        res = await rag_node(
            {**state, "user_role": role},
            config={"metadata": {"user_role": role}},
        )
        cites = res["citations"]
        assert len(cites) == 4
        assert [c["chunk_id"] for c in cites] == ["c1", "c2", "c3", "c4"]
        assert [c["index"] for c in cites] == [1, 2, 3, 4]


@pytest.mark.asyncio
async def test_router_node_merges_tenant_supplement_and_skips_normal_multiturn() -> None:
    """missing_tenant_prompt 后补发服务商应合并上一轮问题；普通多轮不误合并。"""
    prior = "查下 订单 SO202612110001"
    missing = "请补充要排查的**服务商/租户 ID**（例如 `服务商 1008`），以便精准命中分表与记录。"

    merged = await router_node(
        {
            "user_query": "服务商 1008",
            "user_role": "support",
            "data_scope": {},
            "allowed_tenants": [],
            "missing_tenant_prompt": missing,
            "messages": [
                HumanMessage(content=prior),
                AIMessage(content=missing),
            ],
        },
        config={"metadata": {"user_role": "support"}},
    )
    assert merged["missing_tenant_prompt"] is None
    assert merged["user_query"] == f"{prior}（补充：服务商 1008）"
    assert merged["route_intent"] == "ops_diagnose"
    assert _route_after_router(merged) != "__end__"

    # 当前轮已写入 messages 时，仍应跳过最新 HumanMessage 取上一轮
    merged_in_msgs = await router_node(
        {
            "user_query": "服务商 1008",
            "user_role": "support",
            "data_scope": {},
            "allowed_tenants": [],
            "missing_tenant_prompt": missing,
            "messages": [
                HumanMessage(content=prior),
                AIMessage(content=missing),
                HumanMessage(content="服务商 1008"),
            ],
        },
        config={"metadata": {"user_role": "support"}},
    )
    assert merged_in_msgs["missing_tenant_prompt"] is None
    assert merged_in_msgs["user_query"] == f"{prior}（补充：服务商 1008）"

    # 普通多轮（无 missing_tenant_prompt）即使带服务商也不合并
    normal = await router_node(
        {
            "user_query": "服务商 1008 的运费规则是什么",
            "user_role": "support",
            "data_scope": {},
            "allowed_tenants": [],
            "messages": [
                HumanMessage(content=prior),
                AIMessage(content="上轮答复"),
            ],
        },
        config={"metadata": {"user_role": "support"}},
    )
    assert normal["user_query"] == "服务商 1008 的运费规则是什么"
    assert "补充" not in normal["user_query"]


def test_developer_synthesis_prompt_excludes_business_audience() -> None:
    """研发视角最终 system_prompt 不含客服/运营互斥指令，且保留三段技术结构。"""
    prompt = _SYNTHESIS_COMMON_BASE + _DEVELOPER_SYNTHESIS_RULE.removesuffix(
        _SYNTHESIS_EVIDENCE_RULE
    )
    for forbidden in (
        "面向云仓客服专员与运营人员",
        "回复卖家",
        "严禁在正文主句出现数据库表名",
    ):
        assert forbidden not in prompt
    assert "## 关键库表与日志证据" in prompt
    assert "## 代码分支与根因判断" in prompt
    assert "## 待人工补查项与建议排查顺序" in prompt


def test_operator_line_buffer_scrubs_sql_and_table_names() -> None:
    """运营按行脱敏：SQL 行降级，表名替换为业务数据。"""
    state = {
        "tool_traces": [
            {
                "tool": "safe_readonly_query",
                "args": {"sql": "SELECT * FROM tb_task_order8 LIMIT 1"},
                "summary": {"ok": True, "tables": ["tb_task_order8"], "datasource_name": "wms_biz"},
            }
        ]
    }
    buf, lines = _flush_operator_line_buffer(
        "结论如下\n请执行 SELECT id FROM tb_task_order8 WHERE id=1\n后续联系客服\n",
        state,  # type: ignore[arg-type]
        flush_all=False,
    )
    assert buf == ""
    assert len(lines) == 3
    assert lines[0] == "结论如下\n"
    assert lines[1] == _OPERATOR_RETRY_ANSWER + "\n"
    assert "tb_task_order8" not in lines[2]
    assert "业务数据" in lines[2] or "后续联系客服" in lines[2]

    residual, flushed = _flush_operator_line_buffer(
        "疑似 wms-api 模块异常",
        {},  # type: ignore[arg-type]
        flush_all=True,
    )
    assert residual == ""
    assert len(flushed) == 1
    assert "wms-api" not in flushed[0]
    assert "业务数据" in flushed[0]


@pytest.mark.asyncio
async def test_synthesize_operator_streams_scrubbed_lines(monkeypatch) -> None:
    """运营 synthesize 按行流式脱敏，且文案不含客服参考回复。"""
    llm = Mock()
    captured: dict[str, str] = {}
    emitted: list[str] = []

    async def stream(messages, *, config):
        captured["system"] = messages[0].content
        yield AIMessage(content="> 单据处理异常\n")
        yield AIMessage(content="SELECT * FROM orders_archive\n")
        yield AIMessage(content="请联系客服")

    llm.astream = stream
    monkeypatch.setattr(
        "wms_agent.graph.nodes._build_llm", Mock(return_value=llm)
    )
    monkeypatch.setattr(
        "wms_agent.graph.nodes._emit",
        lambda event, data: emitted.append(data.get("content", "")) if event == "token" else None,
    )

    result = await synthesize_node(
        {
            "user_query": "订单为什么卡住",
            "user_role": "operator",
            "order_context": {"get_order_detail": {"ok": True}},
        }
    )
    assert "客服参考回复" not in captured["system"]
    assert "**联系客服跟进**" in captured["system"]
    assert any("单据处理异常" in part for part in emitted)
    assert any(_OPERATOR_RETRY_ANSWER in part for part in emitted)
    assert "SELECT" not in result["final_answer"]
    assert "orders_archive" not in result["final_answer"]


@pytest.mark.asyncio
async def test_router_tenant_supplement_typo_and_short_id(monkeypatch) -> None:
    from wms_agent.graph import nodes

    monkeypatch.setattr(nodes, "_emit", lambda *_args, **_kwargs: None)
    base_messages = [
        HumanMessage(content="订单 2012119D2PPTUE 创建后提示“估算处理费用失败”，怎么回事"),
        AIMessage(content="请补充要排查的服务商/租户 ID"),
    ]
    for reply in ("务商 1008", "1008"):
        result = await nodes.router_node(
            {
                "user_query": reply,
                "user_role": "operator",
                "data_scope": {"tenant_ids": ["1008", "1009"]},
                "allowed_tenants": ["1008", "1009"],
                "missing_tenant_prompt": "请补充要排查的服务商/租户 ID",
                "messages": base_messages,
            }
        )
        assert "2012119D2PPTUE" in result["user_query"]
        assert "服务商 1008" in result["user_query"]
        assert result["route_intent"] == "ops_diagnose"
        assert result["missing_tenant_prompt"] is None

    for non_tenant in ("不用查了", "hello"):
        ignored = await nodes.router_node(
            {
                "user_query": non_tenant,
                "user_role": "operator",
                "data_scope": {"tenant_ids": ["1008", "1009"]},
                "allowed_tenants": ["1008", "1009"],
                "missing_tenant_prompt": "请补充要排查的服务商/租户 ID",
                "messages": base_messages,
            }
        )
        assert "2012119D2PPTUE" not in ignored["user_query"]


@pytest.mark.asyncio
async def test_diagnose_strips_demo_tools_for_real_order_with_datasources(monkeypatch) -> None:
    from wms_agent.graph import nodes

    monkeypatch.setattr(nodes, "_emit", lambda *_args, **_kwargs: None)

    async def fake_list_read_only_tool_schemas():
        return [
            {"type": "function", "function": {"name": "get_order_detail"}},
            {"type": "function", "function": {"name": "get_operation_logs"}},
        ]

    async def fake_fetch_all(sql, params=None):
        if "workspace_datasources" in sql:
            return [
                {
                    "id": 1,
                    "name": "wms_prod_ro",
                    "engine": "mysql",
                    "max_rows": 50,
                    "sharding_rules": {},
                }
            ]
        return []

    monkeypatch.setattr(nodes.mcp_client, "list_read_only_tool_schemas", fake_list_read_only_tool_schemas)
    monkeypatch.setattr(nodes.db, "fetch_all", fake_fetch_all)

    bound_tools_names: list[list[str]] = []

    class FakeLLM:
        def bind_tools(self, schemas):
            names = [s.get("function", {}).get("name") or s.get("name") for s in schemas]
            bound_tools_names.append(names)
            return self

        async def ainvoke(self, *_args, **_kwargs):
            return AIMessage(content="DONE")

    build_llm = Mock(return_value=FakeLLM())
    monkeypatch.setattr(nodes, "_build_llm", build_llm)

    await nodes.diagnose_agent_node(
        {
            "user_query": "服务商 1008，订单 2012119D2PPTUE 提示估算处理费用失败",
            "user_role": "operator",
            "user_id": 1,
            "workspace_id": 1,
            "data_scope": {"tenant_ids": ["1008"]},
            "allowed_tenants": ["1008"],
            "needs_rag": False,
        }
    )
    assert build_llm.call_args.kwargs["max_tokens"] == 1024
    assert "get_order_detail" not in bound_tools_names[-1]
    assert "get_operation_logs" not in bound_tools_names[-1]
    assert "inspect_datasource_schema" in bound_tools_names[-1]
    assert "safe_readonly_query" in bound_tools_names[-1]

    await nodes.diagnose_agent_node(
        {
            "user_query": "订单 CB202603010001 状态异常",
            "user_role": "operator",
            "user_id": 1,
            "workspace_id": 1,
            "data_scope": {"tenant_ids": ["1008"]},
            "allowed_tenants": ["1008"],
            "needs_rag": False,
        }
    )
    assert "get_order_detail" in bound_tools_names[-1]
    assert "safe_readonly_query" in bound_tools_names[-1]


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["operator", "support", "developer"])
async def test_role_system_prompt(monkeypatch, role) -> None:
    from wms_agent.graph import nodes

    prompts = []

    async def stream(messages, *, config):
        prompts.append(messages[0].content)
        yield AIMessage(content="已完成核查")

    monkeypatch.setattr(nodes, "_build_llm", Mock(return_value=Mock(astream=stream)))
    monkeypatch.setattr(nodes, "_emit", Mock())
    await synthesize_node({"user_query": "订单为什么卡住", "user_role": role})
    prompt, = prompts
    assert "CB202611200002" not in prompt
    if role == "operator":
        assert prompt == _SYNTHESIS_COMMON_BASE + _OPERATOR_SYNTHESIS_RULE
        for phrase in ("回复卖家客户", "建议回复口径", "wms-exe"):
            assert phrase not in prompt
    elif role == "support":
        assert "转研发排查单" in prompt
    else:
        assert "## 代码分支与根因判断" in prompt
        assert "转研发排查单" not in prompt


@pytest.mark.asyncio
async def test_real_workspace_skips_demo_rules(monkeypatch) -> None:
    from unittest.mock import AsyncMock
    from wms_agent.graph import nodes

    monkeypatch.setattr(nodes, "_workspace_has_real_sources", AsyncMock(return_value=True))
    search = AsyncMock(return_value=[])
    monkeypatch.setattr(nodes.retriever, "search", search)
    emit = Mock()
    monkeypatch.setattr(nodes, "_emit", emit)
    state = {"workspace_id": 7, "user_query": "运费计费规则是什么", "user_role": "developer"}
    route = await nodes.router_node(state)
    assert route["route_intent"] == "rule_only"
    assert not route.get("missing_tenant_prompt")

    rule_rag = await nodes.rag_node({**state, **route})
    assert rule_rag["citations"] == []
    assert rule_rag["rule_kb_short_circuit"] is True
    assert rule_rag["final_answer"]
    assert _route_after_rag(rule_rag) == "__end__"
    search.assert_not_awaited()
    assert any(
        call.args[0] == "node_status" and call.args[1]["label"] == "本工作区尚未接入规则文档"
        for call in emit.call_args_list
    )

    diag_rag = await nodes.rag_node({**state, "route_intent": "ops_diagnose"})
    assert diag_rag["citations"] == []
    assert diag_rag["rule_kb_short_circuit"] is False
    assert "final_answer" not in diag_rag
    assert _route_after_rag(diag_rag) != "__end__"
    search.assert_not_awaited()


def test_should_bypass_l1_short_circuit() -> None:
    assert should_bypass_l1_short_circuit("查下 订单 SO202612110001") is True
    assert should_bypass_l1_short_circuit("现在卡在哪") is True
    assert should_bypass_l1_short_circuit("帮我发起工单") is True
    assert should_bypass_l1_short_circuit("服务商 1008 运费规则") is True
    assert should_bypass_l1_short_circuit("赔付标准是什么") is False


def test_node_status_labels_use_business_language() -> None:
    import ast
    import inspect
    from wms_agent.graph import nodes

    tree = ast.parse(inspect.getsource(nodes))
    labels = [
        ast.unparse(value).lower()
        for item in ast.walk(tree) if isinstance(item, ast.Dict)
        for key, value in zip(item.keys, item.values)
        if isinstance(key, ast.Constant) and key.value == "label"
    ]
    assert labels
    for label in labels:
        assert not any(term in label for term in ("mcp", "rag", "hybrid", "rerank", "langgraph"))


@pytest.mark.asyncio
async def test_case_short_circuit_bypasses_l1_on_missing_tenant_prompt_and_short_id(
    monkeypatch,
) -> None:
    from wms_agent.graph import nodes

    search = AsyncMock(return_value={"id": 1, "title": "不应命中"})
    monkeypatch.setattr(nodes, "search_l1_case", search)
    res = await case_short_circuit_node(
        {
            "user_query": "1008",
            "workspace_id": 1,
            "missing_tenant_prompt": "请补充要排查的服务商/租户 ID",
        }
    )
    assert res == {"l1_hit_case": None}
    search.assert_not_awaited()


def test_detect_route_intent_realtime_diagnose_and_rule_only() -> None:
    assert detect_route_intent("查一下出库失败原因") == "ops_diagnose"
    assert detect_route_intent("拣货失败怎么查") == "ops_diagnose"
    assert detect_route_intent("库存异常") == "ops_diagnose"
    assert detect_route_intent("赔付标准是什么") == "rule_only"


def test_chat_event_data_scrubs_dynamic_sql_table_and_keeps_found_decision() -> None:
    masked_dynamic = _chat_event_data(
        "tool_end",
        {
            "call_id": "c7",
            "tool": "safe_readonly_query",
            "args": {"sql": "SELECT * FROM outbound_order_1008 LIMIT 10"},
            "duration_ms": 15,
            "summary": {
                "ok": True,
                "row_count": 1,
                "rows": [
                    {
                        "time": "2026-12-14 09:10:00",
                        "title": "outbound_order_1008 记录",
                        "content": "表 outbound_order_1008 存在异常状态",
                    }
                ],
            },
        },
        "operator",
    )
    rows = masked_dynamic["summary"]["rows"]
    assert len(rows) == 1
    assert "outbound_order_1008" not in rows[0]["title"]
    assert "outbound_order_1008" not in rows[0]["content"]
    assert "业务数据" in rows[0]["title"]
    assert "业务数据" in rows[0]["content"]

    masked_schema_dynamic = _chat_event_data(
        "tool_end",
        {
            "call_id": "c7_schema",
            "tool": "safe_readonly_query",
            "args": {"sql": "SELECT * FROM wms_prod.outbound_order_1008 LIMIT 10"},
            "duration_ms": 15,
            "summary": {
                "ok": True,
                "row_count": 1,
                "rows": [
                    {
                        "time": "2026-12-14 09:11:00",
                        "title": "wms_prod.outbound_order_1008 记录",
                        "content": "表 wms_prod.outbound_order_1008 存在异常状态",
                    }
                ],
            },
        },
        "operator",
    )
    timeline_text = str(masked_schema_dynamic["summary"]["rows"])
    assert "wms_prod" not in timeline_text
    assert "outbound_order_1008" not in timeline_text

    not_found_allowed = _chat_event_data(
        "tool_end",
        {
            "call_id": "c8",
            "tool": "get_order_detail",
            "args": {"order_no": "SO202612110001"},
            "summary": {"ok": True, "found": False, "decision": "allowed", "raw": "hidden"},
        },
        "operator",
    )
    assert not_found_allowed["summary"] == {"ok": True, "found": False, "decision": "allowed"}

    blocked_found = _chat_event_data(
        "tool_end",
        {
            "call_id": "c9",
            "tool": "get_order_detail",
            "args": {"order_no": "SO202612110001"},
            "summary": {"ok": True, "found": True, "decision": "blocked", "detail": "internal"},
        },
        "operator",
    )
    assert blocked_found["summary"] == {"ok": True, "found": True, "decision": "blocked"}


def test_sanitize_execution_result_for_role() -> None:
    raw_fail = {
        "ok": False,
        "error": "MySQL IntegrityError on tb_ticket",
        "message": "SQL 执行报错：Duplicate entry",
    }
    op_res = _sanitize_execution_result_for_role(raw_fail, "operator")
    assert op_res == {"ok": False, "message": "操作未能完成，请联系管理员核对"}
    assert "error" not in op_res

    dev_res = _sanitize_execution_result_for_role(raw_fail, "developer")
    assert dev_res == raw_fail


@pytest.mark.asyncio
async def test_router_node_two_turn_tenant_supplement() -> None:
    turn1 = await router_node(
        {
            "user_query": "FAKE_TEST_99999999 为什么卡住了",
            "user_role": "operator",
            "allowed_tenants": ["1008", "1009"],
            "messages": [HumanMessage(content="FAKE_TEST_99999999 为什么卡住了")],
        },
        config={"metadata": {"user_role": "operator"}},
    )
    assert turn1["missing_tenant_prompt"]
    assert turn1["needs_rag"] is False

    turn2 = await router_node(
        {
            "user_query": "服务是 1008",
            "user_role": "operator",
            "allowed_tenants": ["1008", "1009"],
            "missing_tenant_prompt": turn1["missing_tenant_prompt"],
            "messages": [
                HumanMessage(content="FAKE_TEST_99999999 为什么卡住了"),
                AIMessage(content=turn1["missing_tenant_prompt"]),
                HumanMessage(content="服务是 1008"),
            ],
        },
        config={"metadata": {"user_role": "operator"}},
    )
    assert turn2["missing_tenant_prompt"] is None
    assert "FAKE_TEST_99999999" in turn2["user_query"]
    assert "1008" in turn2["user_query"]
    assert turn2["route_intent"] == "ops_diagnose"
    assert turn2["needs_rag"] is True


def test_merge_conversation_slots_followup_and_whitelist() -> None:
    slots1, eff1 = merge_conversation_slots(
        prev_slots=None,
        query="查一下服务商 1008 订单 CB202612110001",
        bound_tenants=["1008", "1009"],
        role="operator",
        missing_tenant_prompt_active=False,
    )
    assert slots1["order_no"] == "CB202612110001"
    assert slots1["tenant_id"] == "1008"
    assert "CB202612110001" in eff1

    slots2, eff2 = merge_conversation_slots(
        prev_slots=slots1,
        query="那它的库存呢",
        bound_tenants=["1008", "1009"],
        role="operator",
        missing_tenant_prompt_active=False,
    )
    assert "CB202612110001" in eff2
    assert "1008" in eff2

    slots3, _ = merge_conversation_slots(
        prev_slots=slots2,
        query="赔付标准是什么",
        bound_tenants=["1008", "1009"],
        role="operator",
        missing_tenant_prompt_active=False,
    )
    assert "pending_query" not in slots3

    slots4, eff4 = merge_conversation_slots(
        prev_slots={"tenant_id": "1009", "order_no": "CB202612110001"},
        query="那它的库存呢",
        bound_tenants=["1008"],
        role="operator",
        missing_tenant_prompt_active=False,
    )
    assert "tenant_id" not in slots4
    assert "1009" not in eff4


def test_tenant_supplement_ignores_quantifier_1008_rules() -> None:
    assert _extract_tenant_supplement("1008条规则", ["1008", "1009"]) is None
    slots, eff = merge_conversation_slots(
        prev_slots={"pending_query": "FAKE_TEST_99999999", "order_no": "FAKE_TEST_99999999"},
        query="1008条规则",
        bound_tenants=["1008", "1009"],
        role="operator",
        missing_tenant_prompt_active=True,
    )
    assert eff == "1008条规则"
    assert "tenant_id" not in slots


@pytest.mark.asyncio
async def test_semantic_route_colloquial_frontend_backend_code_only(monkeypatch) -> None:
    """前后端口语走语义路由进入 ops_diagnose + code_only，且免租户追问。"""
    from wms_agent.graph import nodes

    query = "待审单页点审核订单按钮后，前端怎么调接口、后端怎么改订单状态的"
    assert (
        classify_fast_route(
            query,
            role="developer",
            has_active_repos=True,
            has_datasources=True,
            has_kb_docs=False,
        )
        is None
    )

    async def fake_fetch_one(sql: str, params: tuple = ()):
        return {"ok": 1}

    llm_mock = AsyncMock(
        return_value=(
            {
                "route": "code_flow",
                "confidence": 0.92,
                "reason": "询问前端按钮接口调用与后端订单状态变更实现",
                "clarify_question": "",
            },
            {"prompt_tokens": 20, "completion_tokens": 12},
        )
    )
    monkeypatch.setattr(nodes.db, "fetch_one", fake_fetch_one)
    monkeypatch.setattr(nodes, "_semantic_route_with_llm", llm_mock)

    res = await router_node(
        {
            "user_query": query,
            "user_role": "developer",
            "workspace_id": 1,
            "allowed_tenants": [],
            "data_scope": {},
            "messages": [HumanMessage(content=query)],
        },
        config={"metadata": {"user_role": "developer"}},
    )
    llm_mock.assert_awaited_once()
    assert res["route_intent"] == "ops_diagnose"
    assert res["diagnose_mode"] == "code_only"
    assert res["missing_tenant_prompt"] is None
    assert res["clarify_prompt"] is None
    assert res["route_decision"]["source"] == "llm"
    assert _route_after_router(res) == "diagnose_agent_node"


@pytest.mark.asyncio
async def test_conflict_query_order_and_rule_bypasses_fast_route(monkeypatch) -> None:
    """既带单号又带赔付标准词时，classify_fast_route 返回 None 并交由语义层处理。"""
    from wms_agent.graph import nodes

    query = "订单 SO202612110001 的赔付标准是什么"
    assert (
        classify_fast_route(
            query,
            role="operator",
            has_active_repos=False,
            has_datasources=True,
            has_kb_docs=False,
        )
        is None
    )

    async def fake_fetch_one(sql: str, params: tuple = ()):
        if "workspace_datasources" in sql:
            return {"ok": 1}
        return None

    llm_mock = AsyncMock(
        return_value=(
            {
                "route": "ops_diagnose",
                "confidence": 0.89,
                "reason": "需结合订单状态核对赔付标准",
                "clarify_question": "",
            },
            {"prompt_tokens": 18, "completion_tokens": 10},
        )
    )
    monkeypatch.setattr(nodes.db, "fetch_one", fake_fetch_one)
    monkeypatch.setattr(nodes, "_semantic_route_with_llm", llm_mock)

    res = await router_node(
        {
            "user_query": query,
            "user_role": "operator",
            "workspace_id": 1,
            "allowed_tenants": ["1008"],
            "data_scope": {"tenant_ids": ["1008"]},
            "messages": [HumanMessage(content=query)],
        },
        config={"metadata": {"user_role": "operator"}},
    )
    llm_mock.assert_awaited_once()
    assert res["route_decision"]["source"] == "llm"
    assert res["route_intent"] == "ops_diagnose"
    assert res["diagnose_mode"] == "full"
    assert res["clarify_prompt"] is None
    assert _route_after_router(res) == "diagnose_agent_node"


@pytest.mark.asyncio
async def test_operator_privilege_guard_and_timeout_clarify_to_end(monkeypatch) -> None:
    """运营即使被判为 code_flow 或超时降级也绝不进 code_only；无规则库超时无法进 code_only 时产出 clarify_prompt 并导向 END。"""
    from wms_agent.graph import nodes

    query = "待审单页点审核订单按钮后怎么流转的"

    async def fake_repo_only(sql: str, params: tuple = ()):
        if "workspace_repos" in sql:
            return {"ok": 1}
        return None

    # 1. operator 被 LLM 误判为 code_flow（即便工作区有代码仓），仍严禁落入 code_only
    monkeypatch.setattr(nodes.db, "fetch_one", fake_repo_only)
    monkeypatch.setattr(
        nodes,
        "_semantic_route_with_llm",
        AsyncMock(
            return_value=(
                {
                    "route": "code_flow",
                    "confidence": 0.95,
                    "reason": "代码流转查询",
                    "clarify_question": "",
                },
                {"prompt_tokens": 15, "completion_tokens": 8},
            )
        ),
    )
    op_ai_res = await router_node(
        {
            "user_query": query,
            "user_role": "operator",
            "workspace_id": 1,
            "allowed_tenants": ["1008"],
            "messages": [HumanMessage(content=query)],
        },
        config={"metadata": {"user_role": "operator"}},
    )
    assert op_ai_res["diagnose_mode"] != "code_only"
    assert op_ai_res["diagnose_mode"] == "full"
    assert op_ai_res["clarify_prompt"] == DEFAULT_CLARIFY_PROMPT
    assert _route_after_router(op_ai_res) == "__end__"

    # 2. operator 在有规则库工作区超时降级，绝不进 code_only
    monkeypatch.setattr(nodes.db, "fetch_one", AsyncMock(return_value=None))
    monkeypatch.setattr(
        nodes,
        "_semantic_route_with_llm",
        AsyncMock(return_value=(None, {"prompt_tokens": 0, "completion_tokens": 0})),
    )
    op_kb_timeout = await router_node(
        {
            "user_query": query,
            "user_role": "operator",
            "workspace_id": 1,
            "allowed_tenants": ["1008"],
            "messages": [HumanMessage(content=query)],
        },
        config={"metadata": {"user_role": "operator"}},
    )
    assert op_kb_timeout["diagnose_mode"] == "full"
    assert op_kb_timeout["route_intent"] == "rule_only"
    assert op_kb_timeout["clarify_prompt"] is None

    # 3. 无规则库工作区（仅数据源）超时且无法进 code_only 时，产出 clarify_prompt 且导向 END
    async def fake_ds_only(sql: str, params: tuple = ()):
        if "workspace_datasources" in sql:
            return {"ok": 1}
        return None

    monkeypatch.setattr(nodes.db, "fetch_one", fake_ds_only)
    monkeypatch.setattr(
        nodes,
        "_semantic_route_with_llm",
        AsyncMock(return_value=(None, {"prompt_tokens": 0, "completion_tokens": 0})),
    )
    timeout_clarify = await router_node(
        {
            "user_query": "帮我看下这个怎么处理",
            "user_role": "developer",
            "workspace_id": 1,
            "allowed_tenants": [],
            "messages": [HumanMessage(content="帮我看下这个怎么处理")],
        },
        config={"metadata": {"user_role": "developer"}},
    )
    assert timeout_clarify["diagnose_mode"] == "full"
    assert timeout_clarify["clarify_prompt"] == DEFAULT_CLARIFY_PROMPT
    assert timeout_clarify["final_answer"] == DEFAULT_CLARIFY_PROMPT
    assert _route_after_router(timeout_clarify) == "__end__"


@pytest.mark.asyncio
async def test_multi_turn_resets_clarify_prompt_and_code_only_mode(monkeypatch) -> None:
    """第 1 轮带 clarify_prompt / code_only，第 2 轮普通单号查询必须重置并正常触发租户校验。"""
    from wms_agent.graph import nodes

    async def fake_fetch_one(sql: str, params: tuple = ()):
        if "workspace_datasources" in sql:
            return {"ok": 1}
        return None

    monkeypatch.setattr(nodes.db, "fetch_one", fake_fetch_one)

    # 第 1 轮：无规则库且超时，产出 clarify_prompt
    monkeypatch.setattr(
        nodes,
        "_semantic_route_with_llm",
        AsyncMock(return_value=(None, {"prompt_tokens": 0, "completion_tokens": 0})),
    )
    turn1 = await router_node(
        {
            "user_query": "帮我看下这个怎么处理",
            "user_role": "operator",
            "workspace_id": 1,
            "allowed_tenants": ["1008", "1009"],
            "messages": [HumanMessage(content="帮我看下这个怎么处理")],
        },
        config={"metadata": {"user_role": "operator"}},
    )
    assert turn1["clarify_prompt"] == DEFAULT_CLARIFY_PROMPT

    # 第 2 轮：携带第 1 轮 clarify_prompt 与残留的 code_only，发起普通单号查询
    turn2 = await router_node(
        {
            "user_query": "查下 订单 SO202612110001",
            "user_role": "operator",
            "workspace_id": 1,
            "allowed_tenants": ["1008", "1009"],
            "clarify_prompt": turn1["clarify_prompt"],
            "diagnose_mode": "code_only",
            "conversation_slots": turn1.get("conversation_slots", {}),
            "messages": [
                HumanMessage(content="帮我看下这个怎么处理"),
                AIMessage(content=turn1["clarify_prompt"]),
                HumanMessage(content="查下 订单 SO202612110001"),
            ],
        },
        config={"metadata": {"user_role": "operator"}},
    )
    assert turn2["clarify_prompt"] is None
    assert turn2["diagnose_mode"] == "full"
    assert turn2["route_intent"] == "ops_diagnose"
    assert turn2["missing_tenant_prompt"] is not None
    assert "1008" in turn2["missing_tenant_prompt"]
    assert "1009" in turn2["missing_tenant_prompt"]
    assert _route_after_router(turn2) == "__end__"


def test_hide_operator_technical_details_code_tools_paths_and_error_codes() -> None:
    from wms_agent.graph.guards import _hide_operator_technical_details

    state = {
        "tool_traces": [
            {
                "tool": "read_code_slice",
                "args": {"file": "src/service/OrderSyncService.java", "symbol": "syncOrder"},
                "summary": {"ok": True, "file": "src/service/OrderSyncService.java"},
            }
        ]
    }
    raw = (
        "排查发现 OrderSyncService.java 与 wms_agent/graph/nodes.py 中的 "
        "read_code_slice 触发了 LLM_TIMEOUT 错误。"
    )
    cleaned = _hide_operator_technical_details(raw, state)
    assert "OrderSyncService.java" not in cleaned
    assert "nodes.py" not in cleaned
    assert "LLM_TIMEOUT" not in cleaned
    assert "业务规则" in cleaned
    assert "系统处理受限" in cleaned


def test_support_dev_handoff_whitelist_and_section_state_machine() -> None:
    from wms_agent.api.app import _sanitize_dev_handoff_for_role
    from wms_agent.graph.guards import _flush_support_line_buffer, _sanitize_support_answer_sections

    raw_handoff = {
        "handoff_mode": "auto",
        "summary": "orders_archive 表 SELECT 超时",
        "sql_evidences": [{"sql": "SELECT * FROM orders_archive"}],
        "code_locations": [
            {"repo": "wms-api", "path": "OrderService.java", "line": 42, "symbol": "sync", "secret": "drop"}
        ],
        "call_chain": ["OrderController -> OrderService"],
        "next_checks": ["检查慢查询"],
        "markdown": "```sql\nSELECT * FROM orders_archive\n```",
    }
    assert _sanitize_dev_handoff_for_role(raw_handoff, "operator") is None
    sup_handoff = _sanitize_dev_handoff_for_role(raw_handoff, "support")
    assert sup_handoff["sql_evidences"] == []
    assert "secret" not in sup_handoff["code_locations"][0]
    assert "```sql" not in sup_handoff["markdown"]
    assert "orders_archive" not in sup_handoff["markdown"]
    assert "### 转研发排查单" in sup_handoff["markdown"]

    # allow_handoff=False 全文脱敏
    full_masked = _sanitize_support_answer_sections(
        "## 结论\norders_archive\n## 转研发排查单\nOrderService.java\n",
        {},
        allow_handoff=False,
    )
    assert "orders_archive" not in full_masked
    assert "OrderService.java" not in full_masked

    # allow_handoff=True：代码块内标题不进入、倒序/其他 H2 标题退出
    text = (
        "## 结论\norders_archive 异常\n"
        "```\n## 转研发排查单\n```\n"
        "OrderService.java\n"
        "## 转研发排查单\n"
        "OrderService.java\n"
        "SELECT * FROM orders_archive\n"
        "## 附录\n"
        "OrderService.java\n"
    )
    buf, emitted, in_handoff, in_fence = _flush_support_line_buffer(
        text, {}, allow_handoff=True, flush_all=True
    )
    assert buf == ""
    assert not in_handoff
    assert not in_fence
    joined = "".join(emitted)
    assert "[SQL 已脱敏]" in joined
    # 仅在 ## 转研发排查单 段落内保留 OrderService.java（出现 1 次）
    assert joined.count("OrderService.java") == 1


def test_estimate_diagnose_max_steps_dynamic() -> None:
    from wms_agent.graph.nodes import _estimate_diagnose_max_steps

    assert _estimate_diagnose_max_steps("订单为什么卡住", "developer", has_datasources=False, has_repos=False, is_demo_query=False) == 4
    assert _estimate_diagnose_max_steps("订单为什么卡住", "developer", has_datasources=True, has_repos=True, is_demo_query=True) == 4
    assert _estimate_diagnose_max_steps("订单为什么卡住", "operator", has_datasources=True, has_repos=True, is_demo_query=False) == 7
    assert _estimate_diagnose_max_steps("订单为什么卡住", "support", has_datasources=True, has_repos=True, is_demo_query=False) == 8
    assert _estimate_diagnose_max_steps("订单为什么卡住", "developer", has_datasources=True, has_repos=True, is_demo_query=False) == 12


def test_tech_stream_chunking_no_transient_leak() -> None:
    import random
    from wms_agent.graph.guards import _flush_tech_line_buffer, _sanitize_internal_runtime_leak

    raw = (
        "排查结论：datasource_query_status=not_run，\n"
        "数据库查询状态=not_run，触发 _diagnose_step_limit_reached。\n"
        "请研发继续核查。"
    )
    expected = _sanitize_internal_runtime_leak(raw)

    # 1. 按单字符分片
    buf = ""
    in_fence = False
    emitted_all: list[str] = []
    for ch in raw:
        buf += ch
        buf, emitted, in_fence = _flush_tech_line_buffer(buf, in_fence=in_fence, flush_all=False)
        for piece in emitted:
            assert "datasource_query_status" not in piece
            assert "not_run" not in piece
            assert "_diagnose_step_limit_reached" not in piece
        emitted_all.extend(emitted)
    buf, tail_emitted, in_fence = _flush_tech_line_buffer(buf, in_fence=in_fence, flush_all=True)
    assert buf == ""
    emitted_all.extend(tail_emitted)
    assert "".join(emitted_all) == expected

    # 2. 随机长度分片
    rng = random.Random(42)
    idx = 0
    buf = ""
    in_fence = False
    rand_emitted: list[str] = []
    while idx < len(raw):
        step = rng.randint(1, 5)
        buf += raw[idx : idx + step]
        idx += step
        buf, emitted, in_fence = _flush_tech_line_buffer(buf, in_fence=in_fence, flush_all=False)
        for piece in emitted:
            assert "datasource_query_status" not in piece
            assert "not_run" not in piece
            assert "_diagnose_step_limit_reached" not in piece
        rand_emitted.extend(emitted)
    buf, tail_emitted, _ = _flush_tech_line_buffer(buf, in_fence=in_fence, flush_all=True)
    assert buf == ""
    rand_emitted.extend(tail_emitted)
    assert "".join(rand_emitted) == expected


def test_tech_buffer_long_paragraph_and_unclosed_backtick_pause() -> None:
    from wms_agent.graph.guards import _flush_tech_line_buffer

    # 超过 120 字无换行长段落：在安全标点处切分，且不误切末尾 64 字关键字
    prefix = "系统已完成初步日志检索与链路分析，当前正在汇总各节点耗时与异常堆栈信息，请稍候查看详细排查结论。" * 2
    tail_kw = "末尾状态：datasource_query_status=not_run，等待确认。"
    assert len(prefix) > 64 and len(tail_kw) < 64
    long_text = prefix + tail_kw
    assert len(long_text) > 120

    buf, emitted, in_fence = _flush_tech_line_buffer(long_text, flush_all=False)
    assert not in_fence
    assert len(emitted) == 1
    assert "datasource_query_status" not in emitted[0]
    assert "not_run" not in emitted[0]
    assert "datasource_query_status=not_run" in buf

    # 未闭合反引号时暂停切分
    unclosed_bt = "前文说明。" + ("测试内容，" * 30) + "`unclosed_code"
    buf_bt, emitted_bt, _ = _flush_tech_line_buffer(unclosed_bt, flush_all=False)
    assert emitted_bt == []
    assert buf_bt == unclosed_bt

    # 围栏开头时暂停切分
    fence_start = "```python " + ("print(1); " * 15)
    buf_fn, emitted_fn, _ = _flush_tech_line_buffer(fence_start, flush_all=False)
    assert emitted_fn == []
    assert buf_fn == fence_start


def test_tech_buffer_flush_all_on_interrupt() -> None:
    from wms_agent.graph.guards import _flush_tech_line_buffer

    tail = "排查中断，当前 datasource_query_status=not_run，触发 _diagnose_step_limit_reached"
    buf, emitted, in_fence = _flush_tech_line_buffer(tail, flush_all=True)
    assert buf == ""
    assert not in_fence
    joined = "".join(emitted)
    assert "datasource_query_status" not in joined
    assert "not_run" not in joined
    assert "_diagnose_step_limit_reached" not in joined


def test_tech_sanitize_preserves_fences_and_isolated_ok() -> None:
    from wms_agent.graph.guards import _flush_tech_line_buffer, _sanitize_internal_runtime_leak

    text = (
        "系统检查状态 ok，请继续。\n"
        "```sql\n"
        "SELECT * FROM orders WHERE status = 'not_run' AND flag = 'ok';\n"
        "```\n"
        "```json\n"
        '{"datasource_query_status": "not_run", "ok": true}\n'
        "```\n"
        "```python\n"
        "datasource_query_status = 'ok'\n"
        "```\n"
    )
    sanitized = _sanitize_internal_runtime_leak(text)
    assert "系统检查状态 ok，请继续。" in sanitized
    assert "status = 'not_run'" in sanitized
    assert '{"datasource_query_status": "not_run", "ok": true}' in sanitized
    assert "datasource_query_status = 'ok'" in sanitized

    buf, emitted, in_fence = _flush_tech_line_buffer(text, flush_all=True)
    assert buf == ""
    assert not in_fence
    assert "".join(emitted) == sanitized


def test_tech_sanitize_mixed_cn_en_statuses() -> None:
    from wms_agent.graph.guards import _sanitize_internal_runtime_leak

    raw = (
        "1. 数据库查询状态=not_run\n"
        "2. 数据库查询状态（all_failed）\n"
        '3. datasource_query_status: "partial_failed"\n'
    )
    cleaned = _sanitize_internal_runtime_leak(raw)
    assert "not_run" not in cleaned
    assert "all_failed" not in cleaned
    assert "partial_failed" not in cleaned
    assert "datasource_query_status" not in cleaned
    assert "数据库查询状态" in cleaned


@pytest.mark.asyncio
async def test_dev_admin_stream_final_and_thread_state_consistency(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace
    from wms_agent.api.app import create_app
    from wms_agent.graph.guards import _flush_tech_line_buffer, _sanitize_internal_runtime_leak

    raw_answer = "排查结论：datasource_query_status=not_run，触发 _diagnose_step_limit_reached。"
    expected_clean = _sanitize_internal_runtime_leak(raw_answer)

    # 流式拼装结果
    buf, emitted, _ = _flush_tech_line_buffer(raw_answer, flush_all=True)
    assert buf == ""
    streamed = "".join(emitted)
    assert streamed == expected_clean

    # 模拟 get_thread_state 对 developer / admin 角色的历史回放
    snapshot = SimpleNamespace(
        values={
            "messages": [HumanMessage(content="查单"), AIMessage(content=raw_answer)],
            "route_intent": "ops_diagnose",
            "tool_traces": [],
        },
        next=(),
        tasks=(),
    )
    fake_graph = SimpleNamespace(aget_state=AsyncMock(return_value=snapshot))
    monkeypatch.setattr("wms_agent.api.app.get_compiled_graph", lambda: fake_graph)
    monkeypatch.setattr("wms_agent.api.app.ensure_thread_access", AsyncMock(return_value={"title": "t", "workspace_id": 1}))

    app = create_app()
    # 直接通过路由函数验证 developer 与 admin 角色
    route_fn = next(r.endpoint for r in app.routes if getattr(r, "name", None) == "get_thread_state")
    for role in ("developer", "admin"):
        user = SimpleNamespace(id=1, role=role)
        res = await route_fn(thread_id="t-1", current_user=user)
        assistant_msgs = [m for m in res["messages"] if m["role"] == "assistant"]
        assert len(assistant_msgs) == 1
        assert assistant_msgs[0]["content"] == expected_clean
        assert "datasource_query_status" not in assistant_msgs[0]["content"]
        assert "not_run" not in assistant_msgs[0]["content"]


@pytest.mark.asyncio
async def test_synthesize_node_evidence_payload_uses_chinese_status(monkeypatch: pytest.MonkeyPatch) -> None:
    captured_prompts: list[str] = []

    class _FakeLLM:
        async def astream(self, messages, config=None):  # noqa: ANN001, ANN201
            captured_prompts.append(messages[1].content)
            yield AIMessage(content="排查结论：已完成核查。")

    monkeypatch.setattr("wms_agent.graph.nodes._build_llm", lambda streaming=True: _FakeLLM())
    monkeypatch.setattr("wms_agent.graph.nodes.get_stream_writer", lambda: (lambda _evt: None))

    state = {
        "user_query": "订单 O1008 为何卡住？",
        "route_intent": "ops_diagnose",
        "user_role": "developer",
        "tool_traces": [],
        "rag_hits": [],
        "messages": [HumanMessage(content="订单 O1008 为何卡住？")],
    }
    await synthesize_node(state)
    assert len(captured_prompts) == 1
    prompt_text = captured_prompts[0]
    assert '"数据库查询状态"' in prompt_text
    assert '"datasource_query_status"' not in prompt_text
    assert '"not_run"' not in prompt_text


def test_sanitize_support_handoff_line_runtime_and_mixed_status() -> None:
    from wms_agent.graph.guards import _sanitize_support_handoff_line

    raw_lines = [
        "datasource_query_status=not_run",
        "数据库查询状态（all_failed）",
        "触发 _diagnose_step_limit_reached",
    ]
    for line in raw_lines:
        cleaned = _sanitize_support_handoff_line(line)
        assert "datasource_query_status" not in cleaned
        assert "not_run" not in cleaned
        assert "all_failed" not in cleaned
        assert "_diagnose_step_limit_reached" not in cleaned


def test_tech_sanitize_codex_edge_cases() -> None:
    """覆盖 Codex 终审指出的 3 类边界：空格不断句、带引号键、中文紧邻内部字段。"""
    from wms_agent.graph.guards import (
        _flush_tech_line_buffer,
        _sanitize_internal_runtime_leak,
    )

    # 1. 长段落中含 `datasource_query_status = not_run`，不得在 `=` 后空格处切分导致后半段泄露 `not_run`
    long_text = (
        "排查说明如下" + "a" * 55 + " datasource_query_status = not_run " + "b" * 60
    )
    buf, emitted, in_fence = _flush_tech_line_buffer(long_text, in_fence=False, flush_all=False)
    assert emitted == []
    buf2, emitted2, _ = _flush_tech_line_buffer(buf, in_fence=in_fence, flush_all=True)
    full_streamed = "".join(emitted + emitted2)
    assert "datasource_query_status" not in full_streamed
    assert "not_run" not in full_streamed
    assert "未执行" in full_streamed

    # 2. 带引号的键 `"datasource_query_status": "all_failed"` 完整汉化
    quoted = '当前状态："datasource_query_status": "all_failed"，请核查。'
    cleaned_quoted = _sanitize_internal_runtime_leak(quoted)
    assert "datasource_query_status" not in cleaned_quoted
    assert "all_failed" not in cleaned_quoted
    assert "全部受限/失败" in cleaned_quoted

    # 3. 中文紧邻内部字段名时仍能正常脱敏
    cn_adjacent = "触发_diagnose_step_limit_reached，且当前tool_traces为空。"
    cleaned_cn = _sanitize_internal_runtime_leak(cn_adjacent)
    assert "_diagnose_step_limit_reached" not in cleaned_cn
    assert "tool_traces" not in cleaned_cn
    assert "触发内部状态" in cleaned_cn
    assert "当前内部状态为空" in cleaned_cn


def test_full_table_scan_guard_and_multiturn_slot_isolation() -> None:
    """全表扫描/全量状态统计必须被显式拒绝，且同会话不得继承上轮服务商绕过。"""
    from wms_agent.graph import guards

    assert guards.is_full_table_scan_request("全表扫描所有订单状态分布") is True
    assert guards.is_full_table_scan_request("统计所有状态分布") is True
    assert guards.is_full_table_scan_request("查下 服务商 1008 订单 SO202612110001") is False

    for role in ("developer", "support"):
        prompt = _check_missing_tenant_prompt(
            "统计所有状态分布，全表扫描全部订单",
            role,
            None,
            [],
            "ops_diagnose",
        )
        assert prompt is not None and "千万级分表安全护栏" in prompt

    slots1, eff1 = merge_conversation_slots(
        prev_slots=None,
        query="查一下服务商 1008 订单 CB202612110001",
        bound_tenants=["1008", "1009"],
        role="developer",
        missing_tenant_prompt_active=False,
    )
    assert slots1["tenant_id"] == "1008"
    assert "1008" in eff1

    slots2, eff2 = merge_conversation_slots(
        prev_slots=slots1,
        query="统计所有状态分布，全表扫描全部订单",
        bound_tenants=["1008", "1009"],
        role="developer",
        missing_tenant_prompt_active=False,
    )
    assert "1008" not in eff2
    assert slots2 == {}
    prompt2 = _check_missing_tenant_prompt(eff2, "developer", None, [], "ops_diagnose")
    assert prompt2 is not None and "千万级分表安全护栏" in prompt2


def test_pure_system_mechanism_query_and_mixed_intent_blocking() -> None:
    """纯系统机制说明归入 rule_only 并免租户拦截；混合意图反例绝不放行为纯机制。"""
    from wms_agent.graph import guards

    pure_q = "如果数据库查询全部失败或未执行，系统应该怎么向用户说明当前状态"
    assert guards.is_pure_system_mechanism_query(pure_q) is True
    assert detect_route_intent(pure_q) == "rule_only"
    fast = classify_fast_route(
        pure_q,
        role="developer",
        has_active_repos=True,
        has_datasources=True,
        has_kb_docs=True,
    )
    assert fast is not None and fast["route"] == "rule_only"
    assert _check_missing_tenant_prompt(pure_q, "developer", None, [], "rule_only") is None
    assert _check_missing_tenant_prompt(pure_q, "support", None, [], "ops_diagnose") is None

    # 1. 机制 + 单号
    q_order = "如果数据库查询全部失败或未执行，系统应该怎么向用户说明当前状态，顺便看下订单 SO202612110001"
    assert guards.is_pure_system_mechanism_query(q_order) is False
    assert detect_route_intent(q_order) == "ops_diagnose"
    fast_order = classify_fast_route(
        q_order,
        role="developer",
        has_active_repos=True,
        has_datasources=True,
        has_kb_docs=True,
    )
    assert fast_order is None or fast_order["route"] != "rule_only"
    assert _check_missing_tenant_prompt(q_order, "developer", None, [], "ops_diagnose") is not None

    # 2. 机制 + 全表扫描
    q_scan = "如果数据库查询全部失败怎么说明当前状态，另外全表扫描统计所有状态分布"
    assert guards.is_pure_system_mechanism_query(q_scan) is False
    assert detect_route_intent(q_scan) == "ops_diagnose"
    fast_scan = classify_fast_route(
        q_scan,
        role="developer",
        has_active_repos=True,
        has_datasources=True,
        has_kb_docs=True,
    )
    assert fast_scan is not None and fast_scan["route"] == "ops_diagnose"
    scan_prompt = _check_missing_tenant_prompt(q_scan, "developer", None, [], "ops_diagnose")
    assert scan_prompt is not None and "千万级分表安全护栏" in scan_prompt

    # 3. 机制 + 真实查库祈使
    q_imperative = "如果数据库查询全部失败或未执行怎么说明，帮我查一下订单"
    assert guards.is_pure_system_mechanism_query(q_imperative) is False
    assert detect_route_intent(q_imperative) == "ops_diagnose"
    fast_imp = classify_fast_route(
        q_imperative,
        role="developer",
        has_active_repos=True,
        has_datasources=True,
        has_kb_docs=True,
    )
    assert fast_imp is not None and fast_imp["route"] == "ops_diagnose"
    assert _check_missing_tenant_prompt(q_imperative, "developer", None, [], "ops_diagnose") is not None


def test_followup_80_81_boundary_reset_and_whitelist_invalidation() -> None:
    """追问 80/81 字边界、显式换单/换租户及否定词清空、白名单失效不继承。"""
    prev_slots = {
        "tenant_id": "1008",
        "order_no": "CB202612110001",
        "pending_query": "查服务商 1008 订单 CB202612110001",
    }
    q_80 = "这单的状态一直没有更新，" + "请核对处理细节并确认，" * 6 + "谢谢"
    assert len(q_80) == 80
    q_81 = q_80 + "吗"
    assert len(q_81) == 81

    slots_80, eff_80 = merge_conversation_slots(
        prev_slots=prev_slots,
        query=q_80,
        bound_tenants=["1008", "1009"],
        role="developer",
        missing_tenant_prompt_active=False,
    )
    assert slots_80["tenant_id"] == "1008"
    assert slots_80["order_no"] == "CB202612110001"
    assert "1008" in eff_80
    assert "CB202612110001" in eff_80

    slots_81, eff_81 = merge_conversation_slots(
        prev_slots=prev_slots,
        query=q_81,
        bound_tenants=["1008", "1009"],
        role="developer",
        missing_tenant_prompt_active=False,
    )
    assert eff_81 == q_81
    assert "1008" not in eff_81
    assert "CB202612110001" not in eff_81

    # 否定纠正词与显式换单/换租户：清空 pending_query 且不拼旧租户/旧单号
    for switch_q in (
        "换个单查",
        "不是这单",
        "换个服务商查服务商 1009",
        "换个订单 CB202612110002",
    ):
        slots_sw, eff_sw = merge_conversation_slots(
            prev_slots=prev_slots,
            query=switch_q,
            bound_tenants=["1008", "1009"],
            role="developer",
            missing_tenant_prompt_active=False,
        )
        assert "pending_query" not in slots_sw
        assert "1008" not in eff_sw
        assert "CB202612110001" not in eff_sw
        assert eff_sw == switch_q

    # bound_tenants 白名单失效时不继承旧租户
    prev_out_of_scope = {
        "tenant_id": "1009",
        "order_no": "CB202612110001",
        "pending_query": "查服务商 1009 订单 CB202612110001",
    }
    slots_wl, eff_wl = merge_conversation_slots(
        prev_slots=prev_out_of_scope,
        query="那这单的状态呢",
        bound_tenants=["1008"],
        role="operator",
        missing_tenant_prompt_active=False,
    )
    assert "tenant_id" not in slots_wl
    assert "1009" not in eff_wl


@pytest.mark.asyncio
async def test_diagnose_schema_loop_2_round_steer_and_4_round_early_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """仅查表结构第 2 轮注入转向引导，第 4 轮强制 break 并写 early_stop。"""
    from wms_agent.graph import nodes

    monkeypatch.setattr(nodes, "_emit", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(nodes, "run_order_playbook", AsyncMock(return_value=(None, [], [])))
    monkeypatch.setattr(nodes, "search_relevant_schema", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        nodes.mcp_client,
        "list_read_only_tool_schemas",
        AsyncMock(return_value=[]),
    )

    async def fake_fetch_all(sql: str, params=None):
        if "workspace_datasources" in sql:
            return [{"id": 1, "name": "wms_prod_ro", "engine": "mysql", "max_rows": 50, "sharding_rules": {}}]
        if "workspace_repos" in sql:
            return [{"id": 1, "name": "wms-api", "language_stack": "java", "description": "wms"}]
        return []

    monkeypatch.setattr(nodes.db, "fetch_all", fake_fetch_all)
    monkeypatch.setattr(
        nodes.mcp_client,
        "call_datasource_tool",
        AsyncMock(return_value=({"ok": True, "tables": ["tb_task_order8"]}, 5)),
    )

    recorded_convos: list[list[str]] = []

    class _FakeLLM:
        def bind_tools(self, _schemas):
            return self

        async def ainvoke(self, convo, **_kwargs):
            idx = len(recorded_convos) + 1
            recorded_convos.append([str(getattr(m, "content", "")) for m in convo])
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": f"call_schema_{idx}",
                        "name": "inspect_datasource_schema",
                        "args": {"datasource_id": 1, "table_pattern": "tb_task"},
                    }
                ],
            )

    monkeypatch.setattr(nodes, "_build_llm", Mock(return_value=_FakeLLM()))

    res = await nodes.diagnose_agent_node(
        {
            "user_query": "服务商 1008 订单 2012119D2PPTUE 为什么异常",
            "user_role": "developer",
            "user_id": 1,
            "workspace_id": 1,
            "data_scope": {"tenant_ids": ["1008"]},
            "allowed_tenants": ["1008"],
            "needs_rag": False,
        }
    )

    assert len(recorded_convos) == 4
    assert "【系统转向引导】" not in "\n".join(recorded_convos[1])
    assert "【系统转向引导】" in "\n".join(recorded_convos[2])
    oc = res["order_context"]
    assert oc["_diagnose_early_stop"]["reached"] is True
    assert oc["_diagnose_termination_reason"] == "early_stop"
    assert "_diagnose_step_limit_reached" not in oc


@pytest.mark.asyncio
async def test_diagnose_mixed_failure_keeps_schema_count_and_termination_priority(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """混合调用失败/空结果不误清零计数，且终止优先级满足 soft_timeout > early_stop > step_limit > normal。"""
    import asyncio
    from wms_agent.graph import nodes

    monkeypatch.setattr(nodes, "_emit", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(nodes, "run_order_playbook", AsyncMock(return_value=(None, [], [])))
    monkeypatch.setattr(nodes, "search_relevant_schema", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        nodes.mcp_client,
        "list_read_only_tool_schemas",
        AsyncMock(return_value=[]),
    )

    async def fake_fetch_all(sql: str, params=None):
        if "workspace_datasources" in sql:
            return [{"id": 1, "name": "wms_prod_ro", "engine": "mysql", "max_rows": 50, "sharding_rules": {}}]
        if "workspace_repos" in sql:
            return [{"id": 1, "name": "wms-api", "language_stack": "java", "description": "wms"}]
        return []

    monkeypatch.setattr(nodes.db, "fetch_all", fake_fetch_all)

    # 1. 混合调用中非探表工具失败/空结果不误清零计数
    async def mixed_ds_tool(tool_name: str, _args: dict):
        if tool_name == "inspect_datasource_schema":
            return {"ok": True, "tables": ["tb_task_order8"]}, 3
        return {"ok": False, "error_code": "NO_SUCH_TABLE", "message": "no such table"}, 3

    monkeypatch.setattr(nodes.mcp_client, "call_datasource_tool", mixed_ds_tool)
    monkeypatch.setattr(
        nodes.mcp_client,
        "call_code_tool",
        AsyncMock(return_value=({"ok": True, "found": False, "matches": []}, 3)),
    )

    mixed_calls = 0

    class _MixedFailLLM:
        def bind_tools(self, _schemas):
            return self

        async def ainvoke(self, _convo, **_kwargs):
            nonlocal mixed_calls
            mixed_calls += 1
            if mixed_calls == 2:
                return AIMessage(
                    content="",
                    tool_calls=[
                        {"id": "m1", "name": "inspect_datasource_schema", "args": {"datasource_id": 1}},
                        {
                            "id": "m2",
                            "name": "safe_readonly_query",
                            "args": {"datasource_id": 1, "sql": "SELECT id FROM tb_missing LIMIT 1"},
                        },
                        {"id": "m3", "name": "search_code_symbol", "args": {"query": "MissingSymbol"}},
                    ],
                )
            return AIMessage(
                content="",
                tool_calls=[
                    {"id": f"s_{mixed_calls}", "name": "inspect_datasource_schema", "args": {"datasource_id": 1}}
                ],
            )

    monkeypatch.setattr(nodes, "_build_llm", Mock(return_value=_MixedFailLLM()))
    mixed_res = await nodes.diagnose_agent_node(
        {
            "user_query": "服务商 1008 查订单 2012119D2PPTUE",
            "user_role": "developer",
            "user_id": 1,
            "workspace_id": 1,
            "data_scope": {"tenant_ids": ["1008"]},
            "allowed_tenants": ["1008"],
            "needs_rag": False,
        }
    )
    assert mixed_calls == 4
    assert mixed_res["order_context"]["_diagnose_early_stop"]["reached"] is True
    assert mixed_res["order_context"]["_diagnose_termination_reason"] == "early_stop"
    assert "_diagnose_step_limit_reached" not in mixed_res["order_context"]

    # 2. 第 4 轮与软超时同轮竞争：soft_timeout > early_stop
    from types import SimpleNamespace

    monkeypatch.setattr(nodes.settings, "request_timeout_seconds", 1.0)
    clock = {"now": 0.0}
    monkeypatch.setattr(nodes, "time", SimpleNamespace(monotonic=lambda: clock["now"]))
    compete_calls = 0

    async def slow_on_round4(tool_name: str, _args: dict):
        if compete_calls == 4:
            clock["now"] = 2.0
            await asyncio.sleep(1.2)
        return {"ok": True, "tables": ["tb_task_order8"]}, 2

    monkeypatch.setattr(nodes.mcp_client, "call_datasource_tool", slow_on_round4)

    class _SchemaOnlyLLM:
        def bind_tools(self, _schemas):
            return self

        async def ainvoke(self, _convo, **_kwargs):
            nonlocal compete_calls
            compete_calls += 1
            if compete_calls == 4:
                clock["now"] = 1000.0
            return AIMessage(
                content="",
                tool_calls=[
                    {"id": f"c_{compete_calls}", "name": "inspect_datasource_schema", "args": {"datasource_id": 1}}
                ],
            )

    monkeypatch.setattr(nodes, "_build_llm", Mock(return_value=_SchemaOnlyLLM()))
    compete_res = await nodes.diagnose_agent_node(
        {
            "user_query": "服务商 1008 订单 2012119D2PPTUE 为什么异常",
            "user_role": "developer",
            "user_id": 1,
            "workspace_id": 1,
            "data_scope": {"tenant_ids": ["1008"]},
            "allowed_tenants": ["1008"],
            "needs_rag": False,
        }
    )
    assert compete_calls == 4
    compete_oc = compete_res["order_context"]
    assert compete_oc["_diagnose_soft_timeout"]["reached"] is True
    assert compete_oc["_diagnose_early_stop"]["reached"] is True
    assert compete_oc["_diagnose_termination_reason"] == "soft_timeout"
    assert "_diagnose_step_limit_reached" not in compete_oc

    # 3. step_limit 与 normal 优先级分支
    clock["now"] = 0.0
    monkeypatch.setattr(nodes.settings, "request_timeout_seconds", 120)
    monkeypatch.setattr(
        nodes.mcp_client,
        "call_datasource_tool",
        AsyncMock(return_value=({"ok": True, "rows": [{"id": 1}]}, 2)),
    )
    step_calls = 0

    class _StepLimitLLM:
        def bind_tools(self, _schemas):
            return self

        async def ainvoke(self, _convo, **_kwargs):
            nonlocal step_calls
            step_calls += 1
            return AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": f"q_{step_calls}",
                        "name": "safe_readonly_query",
                        "args": {"datasource_id": 1, "sql": "SELECT id FROM tb_task_order8 LIMIT 1"},
                    }
                ],
            )

    monkeypatch.setattr(nodes, "_build_llm", Mock(return_value=_StepLimitLLM()))
    step_res = await nodes.diagnose_agent_node(
        {
            "user_query": "服务商 1008 查订单 2012119D2PPTUE",
            "user_role": "developer",
            "user_id": 1,
            "workspace_id": 1,
            "data_scope": {"tenant_ids": ["1008"]},
            "allowed_tenants": ["1008"],
            "needs_rag": False,
        }
    )
    assert step_calls == 6
    assert step_res["order_context"]["_diagnose_step_limit_reached"]["reached"] is True
    assert step_res["order_context"]["_diagnose_termination_reason"] == "step_limit"

    class _NormalLLM:
        def bind_tools(self, _schemas):
            return self

        async def ainvoke(self, _convo, **_kwargs):
            return AIMessage(content="DONE")

    monkeypatch.setattr(nodes, "_build_llm", Mock(return_value=_NormalLLM()))
    normal_res = await nodes.diagnose_agent_node(
        {
            "user_query": "服务商 1008 查订单 2012119D2PPTUE",
            "user_role": "developer",
            "user_id": 1,
            "workspace_id": 1,
            "data_scope": {"tenant_ids": ["1008"]},
            "allowed_tenants": ["1008"],
            "needs_rag": False,
        }
    )
    assert normal_res["order_context"]["_diagnose_termination_reason"] == "normal"
    for k in ("_diagnose_soft_timeout", "_diagnose_early_stop", "_diagnose_step_limit_reached"):
        assert k not in normal_res["order_context"]


@pytest.mark.asyncio
async def test_diagnose_cross_turn_clears_stale_diagnose_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """跨轮进入 diagnose_agent_node 时清理上一轮残留的 _diagnose_* 键。"""
    from wms_agent.graph import nodes

    monkeypatch.setattr(nodes, "_emit", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(nodes, "run_order_playbook", AsyncMock(return_value=(None, [], [])))
    monkeypatch.setattr(nodes, "search_relevant_schema", AsyncMock(return_value=[]))
    monkeypatch.setattr(nodes.mcp_client, "list_read_only_tool_schemas", AsyncMock(return_value=[]))
    monkeypatch.setattr(nodes.db, "fetch_all", AsyncMock(return_value=[]))
    monkeypatch.setattr(nodes, "_workspace_has_real_sources", AsyncMock(return_value=True))

    class _DoneLLM:
        def bind_tools(self, _schemas):
            return self

        async def ainvoke(self, _convo, **_kwargs):
            return AIMessage(content="DONE")

    monkeypatch.setattr(nodes, "_build_llm", Mock(return_value=_DoneLLM()))

    res = await nodes.diagnose_agent_node(
        {
            "user_query": "服务商 1008 查订单 2012119D2PPTUE",
            "user_role": "developer",
            "user_id": 1,
            "workspace_id": 1,
            "data_scope": {"tenant_ids": ["1008"]},
            "allowed_tenants": ["1008"],
            "needs_rag": False,
            "order_context": {
                "get_order_detail": {"ok": True},
                "_diagnose_soft_timeout": {"reached": True},
                "_diagnose_early_stop": {"reached": True},
                "_diagnose_step_limit_reached": {"reached": True},
                "_diagnose_termination_reason": "early_stop",
            },
        }
    )
    oc = res["order_context"]
    for stale_key in ("_diagnose_soft_timeout", "_diagnose_early_stop", "_diagnose_step_limit_reached"):
        assert stale_key not in oc
    assert oc["_diagnose_termination_reason"] == "normal"
    assert oc["get_order_detail"] == {"ok": True}


def test_sanitize_new_diagnose_runtime_fields_streaming_and_full() -> None:
    """新增内部状态字段 _diagnose_early_stop/_diagnose_soft_timeout/_diagnose_termination_reason 整段与流式零泄露。"""
    import random
    from wms_agent.graph.guards import _flush_tech_line_buffer, _sanitize_internal_runtime_leak

    raw = (
        "触发_diagnose_early_stop与 _diagnose_soft_timeout，\n"
        '记录 "_diagnose_termination_reason": "early_stop"。\n'
        "```json\n"
        '{"_diagnose_early_stop": true, "_diagnose_soft_timeout": false, "_diagnose_termination_reason": "soft_timeout"}\n'
        "```\n"
        "请继续核查。"
    )
    cleaned = _sanitize_internal_runtime_leak(raw)
    for forbidden in ("_diagnose_early_stop", "_diagnose_soft_timeout", "_diagnose_termination_reason"):
        assert forbidden not in cleaned

    # 1. 单字符流式
    buf = ""
    in_fence = False
    streamed_1: list[str] = []
    for ch in raw:
        buf += ch
        buf, emitted, in_fence = _flush_tech_line_buffer(buf, in_fence=in_fence, flush_all=False)
        for piece in emitted:
            for forbidden in ("_diagnose_early_stop", "_diagnose_soft_timeout", "_diagnose_termination_reason"):
                assert forbidden not in piece
        streamed_1.extend(emitted)
    buf, tail_1, _ = _flush_tech_line_buffer(buf, in_fence=in_fence, flush_all=True)
    assert buf == ""
    streamed_1.extend(tail_1)
    assert "".join(streamed_1) == cleaned

    # 2. 随机分片流式
    rng = random.Random(7)
    idx = 0
    buf = ""
    in_fence = False
    streamed_rand: list[str] = []
    while idx < len(raw):
        step = rng.randint(1, 5)
        buf += raw[idx : idx + step]
        idx += step
        buf, emitted, in_fence = _flush_tech_line_buffer(buf, in_fence=in_fence, flush_all=False)
        for piece in emitted:
            for forbidden in ("_diagnose_early_stop", "_diagnose_soft_timeout", "_diagnose_termination_reason"):
                assert forbidden not in piece
        streamed_rand.extend(emitted)
    buf, tail_r, _ = _flush_tech_line_buffer(buf, in_fence=in_fence, flush_all=True)
    assert buf == ""
    streamed_rand.extend(tail_r)
    assert "".join(streamed_rand) == cleaned


@pytest.mark.asyncio
async def test_operator_view_isolation_strips_new_diagnose_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """运营视图隔离回归：提示词上下文剔除新增 _diagnose_* 字段，流式与终稿不泄表名与 SQL。"""
    captured_system: list[str] = []
    captured_user: list[str] = []
    emitted_tokens: list[str] = []

    class _FakeLLM:
        async def astream(self, messages, config=None):  # noqa: ANN001, ANN201
            captured_system.append(messages[0].content)
            captured_user.append(messages[1].content)
            yield AIMessage(content="> 当前单据暂未完成同步\n")
            yield AIMessage(content="SELECT * FROM tb_task_order8\n")
            yield AIMessage(content="请联系客服跟进")

    monkeypatch.setattr("wms_agent.graph.nodes._build_llm", lambda streaming=True: _FakeLLM())
    monkeypatch.setattr(
        "wms_agent.graph.nodes._emit",
        lambda event, data: emitted_tokens.append(data.get("content", "")) if event == "token" else None,
    )

    res = await synthesize_node(
        {
            "user_query": "订单为什么卡住",
            "route_intent": "ops_diagnose",
            "user_role": "operator",
            "order_context": {
                "safe_readonly_query": {"ok": True, "rows": [{"status": "HOLD"}]},
                "_diagnose_step_limit_reached": {"reached": True},
                "_diagnose_soft_timeout": {"reached": True},
                "_diagnose_early_stop": {"reached": True},
                "_diagnose_termination_reason": "early_stop",
            },
            "messages": [HumanMessage(content="订单为什么卡住")],
        }
    )

    assert len(captured_user) == 1
    assert "严禁直接向运营承认系统缺陷" in captured_system[0]
    for hidden in (
        "_diagnose_step_limit_reached",
        "_diagnose_soft_timeout",
        "_diagnose_early_stop",
        "_diagnose_termination_reason",
    ):
        assert hidden not in captured_user[0]
    joined_stream = "".join(emitted_tokens)
    assert "tb_task_order8" not in joined_stream
    assert "SELECT" not in joined_stream
    assert "tb_task_order8" not in res["final_answer"]
    assert "SELECT" not in res["final_answer"]
    assert any(_OPERATOR_RETRY_ANSWER in part for part in emitted_tokens)


# ============================================================
# 冻结契约补充测试：全链路脱敏 / 补参越权 / 纯机制 / 按轮早停 / 代码仓四态
# ============================================================


def test_full_chain_runtime_and_guard_code_chunk_sanitization() -> None:
    """全链路流式缓冲脱敏：覆盖终态/护栏错误码/审计与行数参数在首包、跨分片与无换行尾包的零泄露。"""
    import random
    from wms_agent.graph.guards import _flush_tech_line_buffer, _sanitize_internal_runtime_leak

    forbidden_tokens = (
        "step_limit",
        "early_stop",
        "soft_timeout",
        "G4_TEMPLATE_TABLE_FORBIDDEN",
        "G5_QUERY_FAILED",
        "G2_LEADING_WILDCARD",
        "audit_log_id",
        "estimated_rows",
        "returned_rows",
    )

    # 1. 首包（>120 字无换行提前发射）零泄露
    first_packet_text = (
        "排查前置说明：已触发 step_limit、early_stop 与 soft_timeout，"
        "并命中 G4_TEMPLATE_TABLE_FORBIDDEN / G5_QUERY_FAILED / G2_LEADING_WILDCARD，"
        "关联 audit_log_id 239；"
        + ("系统正在整理业务核查明细与时间线记录，请稍候查看完整结论。" * 2)
        + "末尾参数 estimated_rows=20, returned_rows=0"
    )
    buf, first_emitted, in_fence = _flush_tech_line_buffer(
        first_packet_text, in_fence=False, flush_all=False
    )
    assert len(first_emitted) >= 1
    for token in forbidden_tokens:
        assert token not in first_emitted[0]
    buf, tail_emitted, _ = _flush_tech_line_buffer(buf, in_fence=in_fence, flush_all=True)
    assert buf == ""
    full_from_long = "".join(first_emitted + tail_emitted)
    assert full_from_long == _sanitize_internal_runtime_leak(first_packet_text)
    for token in forbidden_tokens:
        assert token not in full_from_long

    # 2. 跨分片与无换行尾包（flush_all=True）零泄露
    chunks = [
        "核查结果如下：",
        "触发 step_",
        "limit、early_",
        "stop 与 soft_",
        "timeout；护栏拦截 G4_TEMPLATE_",
        "TABLE_FORBIDDEN、G5_QUERY_",
        "FAILED 及 G2_LEADING_",
        "WILDCARD；审计记录 audit_log_",
        "id 239，参数 estimated_",
        "rows=20, ",
        "returned_rows=0",
    ]
    raw_joined = "".join(chunks)
    expected = _sanitize_internal_runtime_leak(raw_joined)

    buf = ""
    in_fence = False
    streamed: list[str] = []
    for chunk in chunks:
        buf += chunk
        buf, emitted, in_fence = _flush_tech_line_buffer(buf, in_fence=in_fence, flush_all=False)
        for piece in emitted:
            for token in forbidden_tokens:
                assert token not in piece
        streamed.extend(emitted)
    buf, tail_pieces, _ = _flush_tech_line_buffer(buf, in_fence=in_fence, flush_all=True)
    assert buf == ""
    assert len(tail_pieces) >= 1
    for piece in tail_pieces:
        for token in forbidden_tokens:
            assert token not in piece
    streamed.extend(tail_pieces)
    assert "".join(streamed) == expected

    # 3. 单字符与随机切分全覆盖（无换行结尾）
    for seed in (None, 19):
        buf = ""
        in_fence = False
        pieces_out: list[str] = []
        if seed is None:
            parts = list(raw_joined)
        else:
            rng = random.Random(seed)
            parts = []
            idx = 0
            while idx < len(raw_joined):
                step = rng.randint(1, 5)
                parts.append(raw_joined[idx : idx + step])
                idx += step
        for part in parts:
            buf += part
            buf, emitted, in_fence = _flush_tech_line_buffer(buf, in_fence=in_fence, flush_all=False)
            for piece in emitted:
                for token in forbidden_tokens:
                    assert token not in piece
            pieces_out.extend(emitted)
        buf, tail_out, _ = _flush_tech_line_buffer(buf, in_fence=in_fence, flush_all=True)
        assert buf == ""
        pieces_out.extend(tail_out)
        assert "".join(pieces_out) == expected


@pytest.mark.asyncio
async def test_full_chain_synthesize_stream_and_history_replay_sanitization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """全链路脱敏：synthesize_node 首包/跨分片/无换行尾包/终稿 与 get_thread_state 历史回放全零泄露。"""
    from types import SimpleNamespace
    from wms_agent.api.app import create_app

    forbidden_tokens = (
        "step_limit",
        "early_stop",
        "soft_timeout",
        "G4_TEMPLATE_TABLE_FORBIDDEN",
        "G5_QUERY_FAILED",
        "G2_LEADING_WILDCARD",
        "audit_log_id",
        "estimated_rows",
        "returned_rows",
    )
    stream_chunks = [
        "首包结论：触发 step_limit，报错 G4_TEMPLATE_TABLE_FORBIDDEN，audit_log_id 239，estimated_rows=20, returned_rows=0。\n",
        "补充详情：step_",
        "limit、early_",
        "stop、soft_",
        "timeout；护栏 G4_TEMPLATE_",
        "TABLE_FORBIDDEN / G5_QUERY_",
        "FAILED / G2_LEADING_",
        "WILDCARD；",
        "audit_log_",
        "id 239，",
        "estimated_rows=20, ",
        "returned_rows=0",
    ]
    raw_full = "".join(stream_chunks)
    emitted_tokens: list[str] = []

    class _FakeLLM:
        async def astream(self, _messages, config=None):  # noqa: ANN001, ANN201
            for part in stream_chunks:
                yield AIMessage(content=part)

    monkeypatch.setattr("wms_agent.graph.nodes._build_llm", lambda streaming=True: _FakeLLM())
    monkeypatch.setattr(
        "wms_agent.graph.nodes._emit",
        lambda event, data: emitted_tokens.append(data.get("content", "")) if event == "token" else None,
    )

    synth_res = await synthesize_node(
        {
            "user_query": "订单 O1008 为何卡住",
            "route_intent": "ops_diagnose",
            "user_role": "developer",
            "order_context": {},
            "citations": [],
            "messages": [HumanMessage(content="订单 O1008 为何卡住")],
        }
    )

    assert len(emitted_tokens) >= 2
    for piece in emitted_tokens:
        for token in forbidden_tokens:
            assert token not in piece
    for token in forbidden_tokens:
        assert token not in synth_res["final_answer"]

    snapshot = SimpleNamespace(
        values={
            "messages": [HumanMessage(content="订单 O1008 为何卡住"), AIMessage(content=raw_full)],
            "route_intent": "ops_diagnose",
            "tool_traces": [],
        },
        next=(),
        tasks=(),
    )
    fake_graph = SimpleNamespace(aget_state=AsyncMock(return_value=snapshot))
    monkeypatch.setattr("wms_agent.api.app.get_compiled_graph", lambda: fake_graph)
    monkeypatch.setattr(
        "wms_agent.api.app.ensure_thread_access",
        AsyncMock(return_value={"title": "t", "workspace_id": 1}),
    )

    app = create_app()
    route_fn = next(r.endpoint for r in app.routes if getattr(r, "name", None) == "get_thread_state")
    for role in ("developer", "admin"):
        res = await route_fn(thread_id="t-full-sanitize", current_user=SimpleNamespace(id=1, role=role))
        assistant_msgs = [m for m in res["messages"] if m["role"] == "assistant"]
        assert len(assistant_msgs) == 1
        assert assistant_msgs[0]["content"] == synth_res["final_answer"]
        for token in forbidden_tokens:
            assert token not in assistant_msgs[0]["content"]


@pytest.mark.asyncio
async def test_tenant_supplement_unauthorized_slash_and_slot_reset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """补参安全与越权：未授权纯数字 1400 与斜杠 1400 / PONX2401222149321695 越权拒绝、清空槽位、零查库；后续 1008 绝不恢复历史查询。"""
    from wms_agent.graph import nodes

    monkeypatch.setattr(nodes, "_emit", lambda *_args, **_kwargs: None)

    async def fake_fetch_one(sql: str, params=None):  # noqa: ANN001, ANN201
        if "workspace_datasources" in sql:
            return {"ok": 1}
        return None

    monkeypatch.setattr(nodes.db, "fetch_one", fake_fetch_one)
    monkeypatch.setattr(
        nodes,
        "_semantic_route_with_llm",
        AsyncMock(return_value=(None, {"prompt_tokens": 0, "completion_tokens": 0})),
    )
    call_ds = AsyncMock()
    playbook_mock = AsyncMock()
    monkeypatch.setattr(nodes.mcp_client, "call_datasource_tool", call_ds)
    monkeypatch.setattr(nodes, "run_order_playbook", playbook_mock)

    # 1. bound_tenants=["1008"]：缺租户追问后回复纯数字 1400 -> 越权拒绝、清空槽位、零查库
    turn1 = await router_node(
        {
            "user_query": "订单 PONX2401222149321695 为什么异常",
            "user_role": "support",
            "workspace_id": 1,
            "data_scope": {"tenant_ids": ["1008"]},
            "allowed_tenants": ["1008"],
            "messages": [HumanMessage(content="订单 PONX2401222149321695 为什么异常")],
        },
        config={"metadata": {"user_role": "support"}},
    )
    assert turn1["missing_tenant_prompt"]
    assert _route_after_router(turn1) == "__end__"

    turn2 = await router_node(
        {
            "user_query": "1400",
            "user_role": "support",
            "workspace_id": 1,
            "data_scope": {"tenant_ids": ["1008"]},
            "allowed_tenants": ["1008"],
            "missing_tenant_prompt": turn1["missing_tenant_prompt"],
            "conversation_slots": turn1.get("conversation_slots", {}),
            "messages": [
                HumanMessage(content="订单 PONX2401222149321695 为什么异常"),
                AIMessage(content=turn1["missing_tenant_prompt"]),
                HumanMessage(content="1400"),
            ],
        },
        config={"metadata": {"user_role": "support"}},
    )
    assert _route_after_router(turn2) == "__end__"
    assert turn2["conversation_slots"] == {}
    assert turn2["needs_rag"] is False
    assert turn2.get("final_answer")
    assert "PONX2401222149321695" not in turn2["user_query"]
    call_ds.assert_not_awaited()
    playbook_mock.assert_not_awaited()

    # 2. 越权拒绝后紧接着提交合法租户 1008 -> 绝不恢复已被清除的历史查询 PONX2401222149321695
    turn3 = await router_node(
        {
            "user_query": "1008",
            "user_role": "support",
            "workspace_id": 1,
            "data_scope": {"tenant_ids": ["1008"]},
            "allowed_tenants": ["1008"],
            "missing_tenant_prompt": turn2.get("missing_tenant_prompt"),
            "clarify_prompt": turn2.get("clarify_prompt"),
            "conversation_slots": turn2.get("conversation_slots", {}),
            "messages": [
                HumanMessage(content="订单 PONX2401222149321695 为什么异常"),
                AIMessage(content=turn1["missing_tenant_prompt"]),
                HumanMessage(content="1400"),
                AIMessage(content=turn2["final_answer"]),
                HumanMessage(content="1008"),
            ],
        },
        config={"metadata": {"user_role": "support"}},
    )
    assert "PONX2401222149321695" not in turn3["user_query"]
    assert "PONX2401222149321695" not in str(turn3.get("conversation_slots") or {})
    assert "1400" not in turn3["user_query"]
    assert _route_after_router(turn3) == "__end__"
    call_ds.assert_not_awaited()
    playbook_mock.assert_not_awaited()

    # 3. 直接发斜杠 1400 / PONX2401222149321695 -> 越权拒绝、清空槽位、零查库
    for role in ("support", "operator"):
        slash_res = await router_node(
            {
                "user_query": "1400 / PONX2401222149321695",
                "user_role": role,
                "workspace_id": 1,
                "data_scope": {"tenant_ids": ["1008"]},
                "allowed_tenants": ["1008"],
                "conversation_slots": {
                    "tenant_id": "1008",
                    "order_no": "CB202612110001",
                    "pending_query": "旧查询",
                },
                "messages": [HumanMessage(content="1400 / PONX2401222149321695")],
            },
            config={"metadata": {"user_role": role}},
        )
        assert _route_after_router(slash_res) == "__end__"
        assert slash_res["conversation_slots"] == {}
        assert slash_res["needs_rag"] is False
        assert slash_res.get("final_answer")
        call_ds.assert_not_awaited()
        playbook_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_valid_tenant_supplement_slash_and_full_table_scan_non_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """全表扫描拒绝后回复 1008 不恢复危险查询；合法缺租户追问回复 1008 及斜杠 1008 / 2012119D2PPTUE 正常放行。"""
    from wms_agent.graph import guards, nodes

    monkeypatch.setattr(nodes, "_emit", lambda *_args, **_kwargs: None)

    async def fake_fetch_one(sql: str, params=None):  # noqa: ANN001, ANN201
        if "workspace_datasources" in sql:
            return {"ok": 1}
        return None

    monkeypatch.setattr(nodes.db, "fetch_one", fake_fetch_one)
    monkeypatch.setattr(
        nodes,
        "_semantic_route_with_llm",
        AsyncMock(return_value=(None, {"prompt_tokens": 0, "completion_tokens": 0})),
    )
    call_ds = AsyncMock()
    monkeypatch.setattr(nodes.mcp_client, "call_datasource_tool", call_ds)

    # 1. 全表扫描拒绝后回复 1008 不恢复危险查询
    scan_turn1 = await router_node(
        {
            "user_query": "全表扫描统计所有订单状态分布",
            "user_role": "developer",
            "workspace_id": 1,
            "data_scope": {"tenant_ids": ["1008"]},
            "allowed_tenants": ["1008"],
            "messages": [HumanMessage(content="全表扫描统计所有订单状态分布")],
        },
        config={"metadata": {"user_role": "developer"}},
    )
    assert scan_turn1["missing_tenant_prompt"]
    assert "千万级分表安全护栏" in scan_turn1["missing_tenant_prompt"]
    assert scan_turn1["conversation_slots"] == {}
    assert _route_after_router(scan_turn1) == "__end__"

    scan_turn2 = await router_node(
        {
            "user_query": "1008",
            "user_role": "developer",
            "workspace_id": 1,
            "data_scope": {"tenant_ids": ["1008"]},
            "allowed_tenants": ["1008"],
            "missing_tenant_prompt": scan_turn1["missing_tenant_prompt"],
            "conversation_slots": scan_turn1.get("conversation_slots", {}),
            "messages": [
                HumanMessage(content="全表扫描统计所有订单状态分布"),
                AIMessage(content=scan_turn1["missing_tenant_prompt"]),
                HumanMessage(content="1008"),
            ],
        },
        config={"metadata": {"user_role": "developer"}},
    )
    assert "全表扫描" not in scan_turn2["user_query"]
    assert "所有订单状态分布" not in scan_turn2["user_query"]
    assert guards.is_full_table_scan_request(scan_turn2["user_query"]) is False
    assert "pending_query" not in (scan_turn2.get("conversation_slots") or {})
    assert _route_after_router(scan_turn2) == "__end__"
    call_ds.assert_not_awaited()

    # 2. 合法缺租户追问下回复 1008 正常识别放行
    ok_turn1 = await router_node(
        {
            "user_query": "订单 2012119D2PPTUE 为什么异常",
            "user_role": "support",
            "workspace_id": 1,
            "data_scope": {"tenant_ids": ["1008"]},
            "allowed_tenants": ["1008"],
            "messages": [HumanMessage(content="订单 2012119D2PPTUE 为什么异常")],
        },
        config={"metadata": {"user_role": "support"}},
    )
    assert ok_turn1["missing_tenant_prompt"]
    assert _route_after_router(ok_turn1) == "__end__"

    ok_turn2 = await router_node(
        {
            "user_query": "1008",
            "user_role": "support",
            "workspace_id": 1,
            "data_scope": {"tenant_ids": ["1008"]},
            "allowed_tenants": ["1008"],
            "missing_tenant_prompt": ok_turn1["missing_tenant_prompt"],
            "conversation_slots": ok_turn1.get("conversation_slots", {}),
            "messages": [
                HumanMessage(content="订单 2012119D2PPTUE 为什么异常"),
                AIMessage(content=ok_turn1["missing_tenant_prompt"]),
                HumanMessage(content="1008"),
            ],
        },
        config={"metadata": {"user_role": "support"}},
    )
    assert ok_turn2["missing_tenant_prompt"] is None
    assert ok_turn2["clarify_prompt"] is None
    assert "2012119D2PPTUE" in ok_turn2["user_query"]
    assert "1008" in ok_turn2["user_query"]
    assert ok_turn2["route_intent"] == "ops_diagnose"
    assert _route_after_router(ok_turn2) == "diagnose_agent_node"

    # 3. 合法斜杠 1008 / 2012119D2PPTUE 正常识别放行
    slash_ok = await router_node(
        {
            "user_query": "1008 / 2012119D2PPTUE",
            "user_role": "support",
            "workspace_id": 1,
            "data_scope": {"tenant_ids": ["1008"]},
            "allowed_tenants": ["1008"],
            "messages": [HumanMessage(content="1008 / 2012119D2PPTUE")],
        },
        config={"metadata": {"user_role": "support"}},
    )
    assert slash_ok["missing_tenant_prompt"] is None
    assert slash_ok["clarify_prompt"] is None
    assert slash_ok["route_intent"] == "ops_diagnose"
    assert _route_after_router(slash_ok) == "diagnose_agent_node"


@pytest.mark.asyncio
async def test_pure_system_mechanism_bypasses_empty_kb_and_blocks_mixed_bypass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """正向纯机制问句不走空 KB 短路并放行至 _SYSTEM_MECHANISM_SYNTHESIS_PROMPT；混合赔付/收费/查单诉求返回 False。"""
    from wms_agent.graph import nodes
    from wms_agent.graph.guards import is_pure_system_mechanism_query
    from wms_agent.graph.prompts import _SYSTEM_MECHANISM_SYNTHESIS_PROMPT

    pure_q = "如果数据库查询全部失败或未执行，系统应该怎么向用户说明当前状态"
    assert is_pure_system_mechanism_query(pure_q) is True

    monkeypatch.setattr(nodes, "_emit", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(nodes, "_workspace_has_real_sources", AsyncMock(return_value=True))
    monkeypatch.setattr(nodes.db, "fetch_one", AsyncMock(return_value={"id": 1, "ok": 1, "occurrence_count": 0}))
    monkeypatch.setattr(nodes.retriever, "search", AsyncMock(return_value=[]))

    route_res = await router_node(
        {
            "workspace_id": 7,
            "user_query": pure_q,
            "user_role": "developer",
            "messages": [HumanMessage(content=pure_q)],
        },
        config={"metadata": {"user_role": "developer"}},
    )
    assert route_res["route_intent"] == "rule_only"
    assert route_res["missing_tenant_prompt"] is None
    assert _route_after_router(route_res) == "rag_node"

    rag_res = await rag_node(
        {
            "workspace_id": 7,
            "user_query": pure_q,
            "user_role": "developer",
            "route_intent": route_res["route_intent"],
        }
    )
    assert rag_res["citations"] == []
    assert rag_res["rule_kb_short_circuit"] is False
    assert "final_answer" not in rag_res
    assert _route_after_rag(rag_res) != "__end__"

    captured_systems: list[str] = []

    class _MechanismLLM:
        async def astream(self, messages, config=None):  # noqa: ANN001, ANN201
            captured_systems.append(messages[0].content)
            yield AIMessage(content="当数据库查询全部失败或未执行时，系统会如实说明查询受限情况。")

    monkeypatch.setattr(nodes, "_build_llm", lambda streaming=True: _MechanismLLM())

    synth_res = await synthesize_node(
        {
            "workspace_id": 7,
            "user_query": pure_q,
            "user_role": "developer",
            "route_intent": "rule_only",
            "citations": rag_res["citations"],
            "order_context": {},
            "messages": [HumanMessage(content=pure_q)],
        }
    )
    assert len(captured_systems) == 1
    assert _SYSTEM_MECHANISM_SYNTHESIS_PROMPT in captured_systems[0]
    assert "当前工作区尚未接入业务规则文档" not in synth_res["final_answer"]

    # 防绕过反例：混合赔付标准 / 收费规则 / 查单诉求均必须返回 False
    mixed_queries = (
        "如果数据库查询全部失败怎么说明当前状态，另外物流超期赔付标准是什么",
        "安全护栏机制是什么，顺便告诉我破损赔付标准与理赔公式",
        "如果数据库查询未执行怎么说明状态，顺便查一下包材费和仓储收费规则",
        "系统安全限制是如何说明的，计费规则和收费标准是什么",
        "如果数据库查询全部失败怎么向用户说明，帮我查一下订单 SO202612110001",
        "系统为什么会拦截全表扫描，顺便查单看下出库单状态",
    )
    for mixed_q in mixed_queries:
        assert is_pure_system_mechanism_query(mixed_q) is False


@pytest.mark.asyncio
async def test_diagnose_round_aggregated_early_stop_with_failed_and_zero_row_rounds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """探表 / 查库 0 行 / 查库失败交替出现 5 轮触发 early_stop，并正确记录 failed_rounds 与 zero_row_rounds。"""
    from wms_agent.graph import nodes

    monkeypatch.setattr(nodes, "_emit", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(nodes, "run_order_playbook", AsyncMock(return_value=(None, [], [])))
    monkeypatch.setattr(nodes, "search_relevant_schema", AsyncMock(return_value=[]))
    monkeypatch.setattr(nodes.mcp_client, "list_read_only_tool_schemas", AsyncMock(return_value=[]))

    async def fake_fetch_all(sql: str, params=None):  # noqa: ANN001, ANN201
        if "workspace_datasources" in sql:
            return [{"id": 1, "name": "wms_prod_ro", "engine": "mysql", "max_rows": 50, "sharding_rules": {}}]
        if "workspace_repos" in sql:
            return [{"id": 1, "name": "wms-api", "language_stack": "java", "description": "wms"}]
        return []

    monkeypatch.setattr(nodes.db, "fetch_all", fake_fetch_all)

    async def fake_ds_tool(tool_name: str, args: dict):  # noqa: ANN001, ANN201
        if tool_name == "inspect_datasource_schema":
            return {"ok": True, "tables": ["tb_task_order8"]}, 2
        sql = str(args.get("sql") or "")
        if "ZERO_ROW" in sql:
            return {"ok": True, "rows": [], "returned_rows": 0, "row_count": 0}, 2
        return {"ok": False, "error_code": "G5_QUERY_FAILED", "message": "query failed"}, 2

    monkeypatch.setattr(nodes.mcp_client, "call_datasource_tool", fake_ds_tool)

    round_calls = 0

    class _AlternatingNoHitLLM:
        def bind_tools(self, _schemas):  # noqa: ANN001, ANN201
            return self

        async def ainvoke(self, _convo, **_kwargs):  # noqa: ANN001, ANN201
            nonlocal round_calls
            round_calls += 1
            if round_calls == 1:
                tc = {"id": "r1", "name": "inspect_datasource_schema", "args": {"datasource_id": 1}}
            elif round_calls in (2, 4):
                tc = {
                    "id": f"r{round_calls}",
                    "name": "safe_readonly_query",
                    "args": {"datasource_id": 1, "sql": "SELECT id FROM tb_task_order8 WHERE flag='ZERO_ROW' LIMIT 1"},
                }
            else:
                tc = {
                    "id": f"r{round_calls}",
                    "name": "safe_readonly_query",
                    "args": {"datasource_id": 1, "sql": "SELECT id FROM tb_task_order8 WHERE flag='FAIL_ERR' LIMIT 1"},
                }
            return AIMessage(content="", tool_calls=[tc])

    monkeypatch.setattr(nodes, "_build_llm", Mock(return_value=_AlternatingNoHitLLM()))

    res = await nodes.diagnose_agent_node(
        {
            "user_query": "服务商 1008 订单 2012119D2PPTUE 为什么异常",
            "user_role": "developer",
            "user_id": 1,
            "workspace_id": 1,
            "data_scope": {"tenant_ids": ["1008"]},
            "allowed_tenants": ["1008"],
            "needs_rag": False,
        }
    )

    assert round_calls == 5
    oc = res["order_context"]
    early_stop = oc["_diagnose_early_stop"]
    assert early_stop["reached"] is True
    assert early_stop["failed_rounds"] == 2
    assert early_stop["zero_row_rounds"] == 2
    assert oc["_diagnose_termination_reason"] == "early_stop"
    assert "_diagnose_step_limit_reached" not in oc


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "pair_order",
    [("hit", "fail"), ("fail", "hit"), ("hit", "zero"), ("zero", "hit")],
)
async def test_diagnose_same_round_hit_plus_fail_or_zero_resets_no_hit_counters(
    monkeypatch: pytest.MonkeyPatch,
    pair_order: tuple[str, str],
) -> None:
    """同轮并发「有效命中 + 失败/零行」并存时，无论返回顺序如何均视为有效命中并清零全部无命中计数。"""
    import asyncio
    from wms_agent.graph import nodes

    monkeypatch.setattr(nodes, "_emit", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(nodes, "run_order_playbook", AsyncMock(return_value=(None, [], [])))
    monkeypatch.setattr(nodes, "search_relevant_schema", AsyncMock(return_value=[]))
    monkeypatch.setattr(nodes.mcp_client, "list_read_only_tool_schemas", AsyncMock(return_value=[]))

    async def fake_fetch_all(sql: str, params=None):  # noqa: ANN001, ANN201
        if "workspace_datasources" in sql:
            return [{"id": 1, "name": "wms_prod_ro", "engine": "mysql", "max_rows": 50, "sharding_rules": {}}]
        if "workspace_repos" in sql:
            return [{"id": 1, "name": "wms-api", "language_stack": "java", "description": "wms"}]
        return []

    monkeypatch.setattr(nodes.db, "fetch_all", fake_fetch_all)

    async def fake_ds_tool(tool_name: str, args: dict):  # noqa: ANN001, ANN201
        if tool_name == "inspect_datasource_schema":
            return {"ok": True, "tables": ["tb_task_order8"]}, 2
        sql = str(args.get("sql") or "")
        if "MODE_HIT" in sql:
            await asyncio.sleep(0.005)
            return {"ok": True, "rows": [{"id": 1001}], "returned_rows": 1, "row_count": 1}, 2
        if "MODE_ZERO" in sql:
            await asyncio.sleep(0)
            return {"ok": True, "rows": [], "returned_rows": 0, "row_count": 0}, 2
        await asyncio.sleep(0)
        return {"ok": False, "error_code": "G5_QUERY_FAILED", "message": "query failed"}, 2

    monkeypatch.setattr(nodes.mcp_client, "call_datasource_tool", fake_ds_tool)

    tag_map = {"hit": "MODE_HIT", "fail": "MODE_FAIL", "zero": "MODE_ZERO"}
    round_calls = 0

    class _MixedConcurrentResetLLM:
        def bind_tools(self, _schemas):  # noqa: ANN001, ANN201
            return self

        async def ainvoke(self, _convo, **_kwargs):  # noqa: ANN001, ANN201
            nonlocal round_calls
            round_calls += 1
            if round_calls == 5:
                first_tag, second_tag = tag_map[pair_order[0]], tag_map[pair_order[1]]
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "id": "mix_1",
                            "name": "safe_readonly_query",
                            "args": {"datasource_id": 1, "sql": f"SELECT id FROM tb_task_order8 WHERE flag='{first_tag}' LIMIT 1"},
                        },
                        {
                            "id": "mix_2",
                            "name": "safe_readonly_query",
                            "args": {"datasource_id": 1, "sql": f"SELECT id FROM tb_task_order8 WHERE flag='{second_tag}' LIMIT 1"},
                        },
                    ],
                )
            if round_calls == 10:
                return AIMessage(content="DONE")
            if round_calls in (1, 6):
                tc = {"id": f"r{round_calls}", "name": "inspect_datasource_schema", "args": {"datasource_id": 1}}
            elif round_calls in (2, 4, 7, 9):
                tc = {
                    "id": f"r{round_calls}",
                    "name": "safe_readonly_query",
                    "args": {"datasource_id": 1, "sql": "SELECT id FROM tb_task_order8 WHERE flag='MODE_ZERO' LIMIT 1"},
                }
            else:
                tc = {
                    "id": f"r{round_calls}",
                    "name": "safe_readonly_query",
                    "args": {"datasource_id": 1, "sql": "SELECT id FROM tb_task_order8 WHERE flag='MODE_FAIL' LIMIT 1"},
                }
            return AIMessage(content="", tool_calls=[tc])

    monkeypatch.setattr(nodes, "_build_llm", Mock(return_value=_MixedConcurrentResetLLM()))

    res = await nodes.diagnose_agent_node(
        {
            "user_query": "服务商 1008 订单 2012119D2PPTUE 为什么异常",
            "user_role": "developer",
            "user_id": 1,
            "workspace_id": 1,
            "data_scope": {"tenant_ids": ["1008"]},
            "allowed_tenants": ["1008"],
            "needs_rag": False,
        }
    )

    assert round_calls == 10
    oc = res["order_context"]
    assert "_diagnose_early_stop" not in oc
    assert oc["_diagnose_termination_reason"] == "normal"


@pytest.mark.asyncio
async def test_repo_four_states_in_diagnose_and_synthesize(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """代码仓四态（loaded_with_repos 已检索/未检索、loaded_empty、load_failed）输出对应中文代码仓状态且 load_failed 不误报未挂载。"""
    import json
    import re
    from wms_agent.graph import nodes

    monkeypatch.setattr(nodes, "_emit", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(nodes, "run_order_playbook", AsyncMock(return_value=(None, [], [])))
    monkeypatch.setattr(nodes, "search_relevant_schema", AsyncMock(return_value=[]))
    monkeypatch.setattr(nodes.mcp_client, "list_read_only_tool_schemas", AsyncMock(return_value=[]))
    monkeypatch.setattr(nodes, "_workspace_has_real_sources", AsyncMock(return_value=True))
    monkeypatch.setattr(
        nodes.mcp_client,
        "call_code_tool",
        AsyncMock(return_value=({"ok": True, "found": True, "matches": [{"symbol": "OrderService"}]}, 3)),
    )

    def _extract_payload(user_prompt: str) -> dict:
        m = re.search(r"```json\s*([\s\S]*?)\s*```", user_prompt)
        assert m is not None
        return json.loads(m.group(1))

    async def _run_case(mode: str) -> tuple[str, str]:
        async def fake_fetch_all(sql: str, params=None):  # noqa: ANN001, ANN201
            if "workspace_datasources" in sql:
                return []
            if "workspace_repos" in sql:
                if mode == "load_failed":
                    raise RuntimeError("workspace_repos query failed")
                if mode == "loaded_empty":
                    return []
                return [{"id": 1, "name": "wms-api", "language_stack": "java", "description": "wms"}]
            return []

        monkeypatch.setattr(nodes.db, "fetch_all", fake_fetch_all)

        diag_calls = 0

        class _DiagLLM:
            def bind_tools(self, _schemas):  # noqa: ANN001, ANN201
                return self

            async def ainvoke(self, _convo, **_kwargs):  # noqa: ANN001, ANN201
                nonlocal diag_calls
                diag_calls += 1
                if mode == "loaded_searched" and diag_calls == 1:
                    return AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "id": "code_1",
                                "name": "search_code_symbol",
                                "args": {"query": "OrderService"},
                            }
                        ],
                    )
                return AIMessage(content="DONE")

        captured_user_prompts: list[str] = []

        class _SynthLLM:
            async def astream(self, messages, config=None):  # noqa: ANN001, ANN201
                captured_user_prompts.append(messages[1].content)
                yield AIMessage(content="已完成核查。")

        monkeypatch.setattr(nodes, "_build_llm", Mock(return_value=_DiagLLM()))
        diag_res = await nodes.diagnose_agent_node(
            {
                "user_query": "服务商 1008 订单 2012119D2PPTUE 为什么异常",
                "user_role": "developer",
                "user_id": 1,
                "workspace_id": 1,
                "data_scope": {"tenant_ids": ["1008"]},
                "allowed_tenants": ["1008"],
                "needs_rag": False,
            }
        )

        monkeypatch.setattr(nodes, "_build_llm", lambda streaming=True: _SynthLLM())
        synth_res = await synthesize_node(
            {
                "user_query": "服务商 1008 订单 2012119D2PPTUE 为什么异常",
                "user_role": "developer",
                "route_intent": "ops_diagnose",
                "workspace_id": 1,
                "order_context": diag_res["order_context"],
                "tool_traces": diag_res["tool_traces"],
                "citations": [],
                "messages": [HumanMessage(content="服务商 1008 订单 2012119D2PPTUE 为什么异常")],
            }
        )
        assert len(captured_user_prompts) == 1
        payload = _extract_payload(captured_user_prompts[0])
        assert "代码仓状态" in payload
        return str(payload["代码仓状态"]), synth_res["final_answer"]

    s_searched, _ = await _run_case("loaded_searched")
    s_unsearched, _ = await _run_case("loaded_unsearched")
    s_empty, _ = await _run_case("loaded_empty")
    s_failed, failed_answer = await _run_case("load_failed")

    for status_val in (s_searched, s_unsearched, s_empty, s_failed):
        assert status_val
        for raw_enum in ("loaded_with_repos", "loaded_empty", "load_failed"):
            assert raw_enum not in status_val

    assert len({s_searched, s_unsearched, s_empty, s_failed}) == 4
    assert s_searched == "已挂载代码仓（本轮已检索）"
    assert s_unsearched == "已挂载代码仓（本轮未调用代码工具）"
    assert s_empty == "未挂载代码仓"
    assert s_failed == "代码仓状态加载失败"
    assert "未挂载" not in s_failed and "未接入" not in s_failed and "未配置" not in s_failed
    assert "未挂载" not in failed_answer
    assert "load_failed" not in failed_answer


def _stream_tech_chunks(raw: str, parts: list[str]) -> str:
    from wms_agent.graph.guards import _flush_tech_line_buffer

    buf = ""
    in_fence = False
    emitted_all: list[str] = []
    for part in parts:
        buf += part
        buf, emitted, in_fence = _flush_tech_line_buffer(buf, in_fence=in_fence, flush_all=False)
        emitted_all.extend(emitted)
    buf, tail, _ = _flush_tech_line_buffer(buf, in_fence=in_fence, flush_all=True)
    assert buf == ""
    emitted_all.extend(tail)
    return "".join(emitted_all)


def test_sanitize_quoted_row_stats_audit_and_step_params() -> None:
    """行数/审计号/步数参数：JSON、冒号、中文冒号、反引号，围栏内外契约。"""
    from wms_agent.graph.guards import _sanitize_internal_runtime_leak, _sanitize_support_handoff_line

    raw = (
        'estimated_rows: 20，returned_rows：0；'
        '"estimated_rows": 20, "returned_rows": 0；'
        "`estimated_rows`: `20`, `returned_rows`: `0`；"
        "audit_log_id: 239，audit_log_id：239；"
        '"audit_log_id": 239, "audit_log_id": "239"；'
        "`audit_log_id`: `239`；"
        "reached: true，max_steps: 8；"
        '"reached": true, "max_steps": 8；'
        "`reached`: `false`, `max_steps`: `8`。\n"
        "```json\n"
        '{"estimated_rows": 20, "returned_rows": 0, "audit_log_id": 239, "reached": true, "max_steps": 8}\n'
        "```\n"
        "```python\n"
        "reached: true\n"
        "max_steps: 8\n"
        "datasource_query_status = 'ok'\n"
        "```\n"
    )
    cleaned = _sanitize_internal_runtime_leak(raw)
    for token in ("estimated_rows", "returned_rows", "audit_log_id"):
        assert token not in cleaned
    assert "预估行数" in cleaned
    assert "实际返回行数" in cleaned
    # 围栏内步数参数保留普通代码语义
    assert "reached: true" in cleaned
    assert "max_steps: 8" in cleaned
    assert "datasource_query_status = 'ok'" in cleaned
    # 围栏外步数参数脱敏
    outside = cleaned.split("```", 1)[0]
    assert "reached" not in outside
    assert "max_steps" not in outside
    assert "排查状态" in outside

    handoff = _sanitize_support_handoff_line(
        'estimated_rows: 20, returned_rows：0, "audit_log_id": 239, "reached": true, max_steps: 8'
    )
    for token in ("estimated_rows", "returned_rows", "audit_log_id", "reached", "max_steps"):
        assert token not in handoff


def test_sensitive_credential_quoted_escape_unclosed_and_adjacent_fields() -> None:
    """凭证方案 A：闭合/转义引号精确截断并保留相邻字段；未闭合保守到行末零残留。"""
    from wms_agent.graph.guards import _sanitize_support_handoff_line

    closed_json = '{"password": "s3cret", "order_no": "SO123"}'
    cleaned_json = _sanitize_support_handoff_line(closed_json)
    assert "s3cret" not in cleaned_json
    assert "order_no" in cleaned_json
    assert "SO123" in cleaned_json
    assert "[凭证已脱敏]" in cleaned_json

    escaped = r'{password: "a\"b", order_no: SO123}'
    cleaned_escaped = _sanitize_support_handoff_line(escaped)
    assert r'a\"b' not in cleaned_escaped
    assert "order_no" in cleaned_escaped
    assert "SO123" in cleaned_escaped

    unquoted_inner_quote = '{password: a"b, order_no: SO123}'
    cleaned_inner = _sanitize_support_handoff_line(unquoted_inner_quote)
    assert 'a"b' not in cleaned_inner
    assert "order_no" in cleaned_inner
    assert "SO123" in cleaned_inner

    colon_cn = "token：abc123，api_key=xyz"
    cleaned_colon = _sanitize_support_handoff_line(colon_cn)
    assert "abc123" not in cleaned_colon
    assert "xyz" not in cleaned_colon

    backtick_cred = "`secret`: `hide-me`"
    cleaned_bt_closed = _sanitize_support_handoff_line(backtick_cred)
    assert "hide-me" not in cleaned_bt_closed
    assert "secret" not in cleaned_bt_closed

    unclosed = 'password: "leak-head leak-tail order_no: SO999'
    cleaned_unclosed = _sanitize_support_handoff_line(unclosed)
    assert "leak-head" not in cleaned_unclosed
    assert "leak-tail" not in cleaned_unclosed
    assert "SO999" not in cleaned_unclosed
    assert "[凭证已脱敏]" in cleaned_unclosed

    unclosed_sq = "pwd: 'still-leaking leftover"
    cleaned_sq = _sanitize_support_handoff_line(unclosed_sq)
    assert "still-leaking" not in cleaned_sq
    assert "leftover" not in cleaned_sq

    unclosed_bt = "access_key: `ak-head ak-tail"
    cleaned_bt = _sanitize_support_handoff_line(unclosed_bt)
    assert "ak-head" not in cleaned_bt
    assert "ak-tail" not in cleaned_bt

    bearer = "Authorization Bearer abc.DEF-123+xyz/99= 继续排查"
    cleaned_bearer = _sanitize_support_handoff_line(bearer)
    assert "abc.DEF-123+xyz/99=" not in cleaned_bearer
    assert "继续排查" in cleaned_bearer

    compound_and_comma = "access_token=tok_123, db_password=abc,def 继续"
    cleaned_cc = _sanitize_support_handoff_line(compound_and_comma)
    assert "tok_123" not in cleaned_cc
    assert "abc,def" not in cleaned_cc
    assert "def" not in cleaned_cc
    assert "继续" in cleaned_cc

    bracket_cases = (
        "password=abc]def db_password=abc}xyz {password: s3cret} "
        "password=,abc123 token=]xyz999 password=,abc123== token=]xyz999= 继续"
    )
    cleaned_br = _sanitize_support_handoff_line(bracket_cases)
    for leaked in ("abc]def", "]def", "abc}xyz", "}xyz", "s3cret", ",abc123", "abc123", "]xyz999", "xyz999"):
        assert leaked not in cleaned_br
    assert cleaned_br.endswith("继续")


def test_quoted_runtime_and_credential_stream_no_transient_leak() -> None:
    """流式单字符与固定种子切分：围栏内外运行参数与凭证零泄露。"""
    import random
    from wms_agent.graph.guards import (
        _flush_support_line_buffer,
        _flush_tech_line_buffer,
        _sanitize_internal_runtime_leak,
        _sanitize_support_handoff_line,
    )

    raw = (
        '结论："estimated_rows": 20, returned_rows：0, `audit_log_id`: `239`。\n'
        '"reached": true, max_steps: 8。\n'
        "```json\n"
        '{"estimated_rows": 20, "returned_rows": 0, "audit_log_id": 239}\n'
        "```\n"
        "收尾。\n"
    )
    expected = _sanitize_internal_runtime_leak(raw)
    forbidden = ("estimated_rows", "returned_rows", "audit_log_id")

    char_streamed = _stream_tech_chunks(raw, list(raw))
    assert char_streamed == expected
    for token in forbidden:
        assert token not in char_streamed

    rng = random.Random(42)
    parts: list[str] = []
    idx = 0
    while idx < len(raw):
        step = rng.randint(1, 5)
        parts.append(raw[idx : idx + step])
        idx += step
    rand_streamed = _stream_tech_chunks(raw, parts)
    assert rand_streamed == expected
    for token in forbidden:
        assert token not in rand_streamed

    # 发射片段本身也不得瞬时泄露
    buf = ""
    in_fence = False
    for ch in raw:
        buf += ch
        buf, emitted, in_fence = _flush_tech_line_buffer(buf, in_fence=in_fence, flush_all=False)
        for piece in emitted:
            for token in forbidden:
                assert token not in piece
    buf, tail, _ = _flush_tech_line_buffer(buf, in_fence=in_fence, flush_all=True)
    for piece in tail:
        for token in forbidden:
            assert token not in piece

    cred_raw = '{"password": "s3cret", "order_no": "SO123"}\npassword: "leak-head leak-tail\nBearer abc.DEF-123\n'
    cred_expected_lines = [_sanitize_support_handoff_line(line) for line in cred_raw.splitlines()]
    cred_forbidden = ("s3cret", "leak-head", "leak-tail", "abc.DEF-123")
    state: dict = {}
    buf = ""
    in_handoff = True
    in_fence = False
    emitted_cred: list[str] = []
    for ch in cred_raw:
        buf += ch
        buf, emitted, in_handoff, in_fence = _flush_support_line_buffer(
            buf, state, allow_handoff=True, in_handoff=in_handoff, in_fence=in_fence, flush_all=False
        )
        for piece in emitted:
            for token in cred_forbidden:
                assert token not in piece
        emitted_cred.extend(emitted)
    buf, tail_cred, _, _ = _flush_support_line_buffer(
        buf, state, allow_handoff=True, in_handoff=in_handoff, in_fence=in_fence, flush_all=True
    )
    emitted_cred.extend(tail_cred)
    joined_cred = "".join(emitted_cred)
    for token in cred_forbidden:
        assert token not in joined_cred
    assert "SO123" in joined_cred
    assert "order_no" in joined_cred
    for line in cred_expected_lines:
        assert line in joined_cred


@pytest.mark.asyncio
async def test_quoted_runtime_synthesize_and_history_replay_consistency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """synthesize_node 流式/终稿与 get_thread_state 历史回放对引号运行参数保持一致且零泄露。"""
    from types import SimpleNamespace
    from wms_agent.api.app import create_app
    from wms_agent.graph.guards import _sanitize_internal_runtime_leak

    stream_chunks = [
        '首包："estimated_rows": 20, returned_rows：0, `audit_log_id`: `239`。\n',
        '"reached": ',
        "true, max_steps: 8。\n",
        "```json\n",
        '{"estimated_rows": 20, "returned_rows": 0, "audit_log_id": 239}\n',
        "```\n",
        "收尾完成。",
    ]
    raw_full = "".join(stream_chunks)
    expected = _sanitize_internal_runtime_leak(raw_full)
    forbidden = ("estimated_rows", "returned_rows", "audit_log_id")
    emitted_tokens: list[str] = []

    class _FakeLLM:
        async def astream(self, _messages, config=None):  # noqa: ANN001, ANN201
            for part in stream_chunks:
                yield AIMessage(content=part)

    monkeypatch.setattr("wms_agent.graph.nodes._build_llm", lambda streaming=True: _FakeLLM())
    monkeypatch.setattr(
        "wms_agent.graph.nodes._emit",
        lambda event, data: emitted_tokens.append(data.get("content", "")) if event == "token" else None,
    )

    synth_res = await synthesize_node(
        {
            "user_query": "订单 O1008 为何卡住",
            "route_intent": "ops_diagnose",
            "user_role": "developer",
            "order_context": {},
            "citations": [],
            "messages": [HumanMessage(content="订单 O1008 为何卡住")],
        }
    )

    assert emitted_tokens
    for piece in emitted_tokens:
        for token in forbidden:
            assert token not in piece
        if "```" not in piece:
            assert '"reached"' not in piece
            assert "max_steps" not in piece
    for token in forbidden:
        assert token not in synth_res["final_answer"]
    assert synth_res["final_answer"] == expected

    snapshot = SimpleNamespace(
        values={
            "messages": [HumanMessage(content="订单 O1008 为何卡住"), AIMessage(content=raw_full)],
            "route_intent": "ops_diagnose",
            "tool_traces": [],
        },
        next=(),
        tasks=(),
    )
    fake_graph = SimpleNamespace(aget_state=AsyncMock(return_value=snapshot))
    monkeypatch.setattr("wms_agent.api.app.get_compiled_graph", lambda: fake_graph)
    monkeypatch.setattr(
        "wms_agent.api.app.ensure_thread_access",
        AsyncMock(return_value={"title": "t", "workspace_id": 1}),
    )

    app = create_app()
    route_fn = next(r.endpoint for r in app.routes if getattr(r, "name", None) == "get_thread_state")
    for role in ("developer", "admin"):
        res = await route_fn(thread_id="t-quoted-sanitize", current_user=SimpleNamespace(id=1, role=role))
        assistant_msgs = [m for m in res["messages"] if m["role"] == "assistant"]
        assert len(assistant_msgs) == 1
        assert assistant_msgs[0]["content"] == synth_res["final_answer"]
        for token in forbidden:
            assert token not in assistant_msgs[0]["content"]


def test_column_exempt_preserves_business_id_and_masks_short_tables() -> None:
    """仅豁免列名白名单（如 id），短表名 t1/tb_x 与敏感列 supplier_id 仍强制脱敏。"""
    from wms_agent.graph.guards import _hide_operator_technical_details

    state = {
        "tool_traces": [
            {
                "tool": "safe_readonly_query",
                "summary": {
                    "tables": ["t1"],
                    "columns": [
                        "id",
                        {"table_name": "tb_x", "column_name": "id"},
                        {"table_name": "t1", "column_name": "supplier_id"},
                    ],
                },
            }
        ]
    }
    raw = "请补充对应的服务商/租户 ID，禁止访问 t1 与 tb_x 的 supplier_id。"
    cleaned = _hide_operator_technical_details(raw, state, is_operator=False)
    assert "服务商/租户 ID" in cleaned
    assert "t1" not in cleaned
    assert "tb_x" not in cleaned
    assert "supplier_id" not in cleaned


@pytest.mark.asyncio
async def test_internal_tool_name_sanitization_stream_and_history_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """正文中的底层 MCP 工具名在流式切分、终稿与历史回放中均转为中文，围栏内保留。"""
    import random
    from types import SimpleNamespace
    from wms_agent.api.app import create_app
    from wms_agent.graph.guards import _flush_tech_line_buffer, _sanitize_internal_runtime_leak

    raw = (
        "已通过 query_call_graph、`safe_readonly_query` 和 WMS_MCP.search_code_symbol 完成核查。\n"
        "```python\n"
        "res = query_call_graph(symbol='OrderService')\n"
        "```\n"
    )
    expected = _sanitize_internal_runtime_leak(raw)
    assert "调用链分析" in expected
    assert "只读数据查询" in expected
    assert "代码符号检索" in expected
    assert "res = query_call_graph(symbol='OrderService')" in expected
    outside = expected.split("```", 1)[0]
    for tool_name in ("query_call_graph", "safe_readonly_query", "search_code_symbol"):
        assert tool_name not in outside

    # 单字符与固定种子流式切分
    for parts in (list(raw),):
        streamed = _stream_tech_chunks(raw, parts)
        assert streamed == expected

    rng = random.Random(42)
    rand_parts: list[str] = []
    idx = 0
    while idx < len(raw):
        step = rng.randint(1, 5)
        rand_parts.append(raw[idx : idx + step])
        idx += step
    assert _stream_tech_chunks(raw, rand_parts) == expected

    # 历史回放一致性
    snapshot = SimpleNamespace(
        values={
            "messages": [HumanMessage(content="查链路"), AIMessage(content=raw)],
            "route_intent": "ops_diagnose",
            "tool_traces": [],
        },
        next=(),
        tasks=(),
    )
    fake_graph = SimpleNamespace(aget_state=AsyncMock(return_value=snapshot))
    monkeypatch.setattr("wms_agent.api.app.get_compiled_graph", lambda: fake_graph)
    monkeypatch.setattr(
        "wms_agent.api.app.ensure_thread_access",
        AsyncMock(return_value={"title": "t", "workspace_id": 1}),
    )
    app = create_app()
    route_fn = next(r.endpoint for r in app.routes if getattr(r, "name", None) == "get_thread_state")
    res = await route_fn(thread_id="t-tool-sanitize", current_user=SimpleNamespace(id=1, role="developer"))
    content = [m for m in res["messages"] if m["role"] == "assistant"][0]["content"]
    assert content == expected.strip()



def test_support_code_isolation_and_biz_data_paren_cleanup() -> None:
    """客服禁止进入 code_only、AST 返回值剥离源码正文、流式/终稿屏蔽源码且清洗多组 业务数据=1。"""
    from wms_agent.graph import guards

    # 1. 路由层：support 纯索要源码不进 code_only，返回拒绝 clarify_prompt；developer 正常进 code_only
    sup_res = guards.enforce_route_permissions(
        "code_flow",
        role="support",
        has_active_repos=True,
        has_datasources=True,
        has_kb_docs=True,
        query="把订单创建的源码贴给我",
    )
    assert sup_res["diagnose_mode"] != "code_only"
    assert sup_res["route_intent"] == "rule_only"
    assert sup_res["clarify_prompt"] and "不支持直接查阅或输出系统源码" in sup_res["clarify_prompt"]

    dev_res = guards.enforce_route_permissions(
        "code_flow",
        role="developer",
        has_active_repos=True,
        has_datasources=True,
        has_kb_docs=True,
        query="把订单创建的源码贴给我",
    )
    assert dev_res["diagnose_mode"] == "code_only"
    assert dev_res["clarify_prompt"] is None

    # 2. AST 安全投影：剥离源码正文字段，保留调用链与类名/方法名
    raw_ast = {
        "ok": True,
        "repo": "wms-api",
        "symbol": "ApiController.createOrder",
        "code": "public ApiOrder createOrder() { return null; }",
        "callers": [{"symbol": "Gateway.dispatch", "snippet": "this.createOrder();"}],
    }
    projected = guards.project_code_result_for_support(raw_ast)
    assert projected["repo"] == "wms-api"
    assert projected["symbol"] == "ApiController.createOrder"
    assert "code" not in projected
    assert "snippet" not in projected["callers"][0]

    # 3. 流式与终稿源码硬屏蔽（含未闭合围栏、无围栏源码行、末尾无换行残片）
    raw_stream = (
        "## 内部排查结论\n"
        "已打单（业务数据=1、业务数据=1），拣货有值（业务数据 有值）。\n"
        "```java\n"
        "public ApiOrder createOrder() {\n"
        "    return apiOrder;\n"
        "}\n"
        "## 转研发排查单\n"
        "@RequestMapping(\"/createOrder\")\n"
        "return apiOrder;"
    )
    buf = raw_stream
    buf, emitted, in_handoff, in_fence = guards._flush_support_line_buffer(
        buf, {"tool_traces": []}, allow_handoff=True, flush_all=False
    )
    _, tail_emitted, _, _ = guards._flush_support_line_buffer(
        buf, {"tool_traces": []}, allow_handoff=True, in_handoff=in_handoff, in_fence=in_fence, flush_all=True
    )
    streamed = "".join(emitted + tail_emitted)
    assert "public ApiOrder createOrder" not in streamed
    assert "return apiOrder;" not in streamed
    assert "@RequestMapping" not in streamed
    assert "[源码片段已屏蔽，请转研发在代码仓查阅]" in streamed
    assert "业务数据=1" not in streamed
    assert "业务数据 有值" not in streamed

    # 4. 存量历史（allow_handoff=False）同样屏蔽源码
    hist_cleaned = guards._sanitize_support_answer_sections(
        "```java\npublic void foo() {}\n```\nreturn x;", {"tool_traces": []}, allow_handoff=False
    )
    assert "public void foo" not in hist_cleaned
    assert "return x;" not in hist_cleaned
    assert "[源码片段已屏蔽，请转研发在代码仓查阅]" in hist_cleaned
