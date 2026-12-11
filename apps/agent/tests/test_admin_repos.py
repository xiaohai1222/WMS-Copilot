"""Wave 2.3-B 后台代码仓库 CRUD、reindex、Agent 动态读码绑定与 ToolMessage 防膨胀单测。

零污染约定：
- 使用独立临时工作区 + pytest tmp_path 目录，用例结束前清理临时工作区（级联删除 workspace_repos）；
- MCP 调用全部用 AsyncMock 替换，不触达真实 MCP Server。
"""

from __future__ import annotations

import json
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from langchain_core.messages import AIMessage, SystemMessage, ToolMessage

from wms_agent.api.app import create_app
from wms_agent.config import settings
from wms_agent.db import db
from wms_agent.graph import nodes as graph_nodes
from wms_agent.mcp_client import CODE_CHAT_TOOL_SCHEMAS, CODE_READ_TOOLS, CODE_TOOLS, MCPToolsetClient
from wms_agent.migrations import DEFAULT_DEMO_PASSWORD, run_pending_migrations
from wms_agent.security import create_access_token


def _demo_password(username: str) -> str:
    if username == "admin":
        return settings.admin_seed_password.strip() or DEFAULT_DEMO_PASSWORD
    return DEFAULT_DEMO_PASSWORD


async def _login_token(client: httpx.AsyncClient, username: str) -> str:
    resp = await client.post(
        "/api/auth/login",
        json={"username": username, "password": _demo_password(username)},
    )
    if resp.status_code == 401 and username == "admin":
        row = await db.fetch_one(
            "SELECT id, username, role, token_version FROM users WHERE username = %s LIMIT 1",
            (username,),
        )
        assert row is not None, "本地库缺少 admin 账号"
        return create_access_token(
            user_id=int(row["id"]),
            username=str(row["username"]),
            role=str(row["role"]),
            token_version=int(row["token_version"] or 0),
        )
    assert resp.status_code == 200, f"登录失败 {username}: {resp.status_code} {resp.text}"
    return resp.json()["access_token"]


def _repo_base(workspace_id: int) -> str:
    return f"/api/admin/workspaces/{workspace_id}/repos"


@contextmanager
def _patch_code_mcp(side_effect: Any):
    mock = AsyncMock(side_effect=side_effect)
    with patch.object(MCPToolsetClient, "call_code_tool", new=mock):
        yield mock


async def _cleanup_workspace(workspace_id: int | None) -> None:
    if workspace_id is None:
        return

    def _tx(conn: Any) -> None:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM workspaces WHERE id = %s AND is_default = FALSE",
                (workspace_id,),
            )

    await db.run_in_transaction(_tx)


@pytest.mark.asyncio
async def test_code_tools_and_schemas_contract() -> None:
    assert CODE_READ_TOOLS == frozenset(
        {"search_code_symbol", "read_code_slice", "trace_cross_repo_flow", "locate_symbol_definition"}
    )
    assert CODE_TOOLS == frozenset(
        {
            "search_code_symbol",
            "read_code_slice",
            "trace_cross_repo_flow",
            "locate_symbol_definition",
            "index_workspace_repo",
        }
    )

    schema_names = [item["function"]["name"] for item in CODE_CHAT_TOOL_SCHEMAS]
    assert schema_names == [
        "search_code_symbol",
        "read_code_slice",
        "trace_cross_repo_flow",
        "locate_symbol_definition",
    ]
    for item in CODE_CHAT_TOOL_SCHEMAS:
        props = item["function"]["parameters"]["properties"]
        assert "workspace_id" not in props

    client = MCPToolsetClient(internal_token="unit-test-token")
    with pytest.raises(PermissionError):
        await client.call_tool("search_code_symbol", {"query": "foo"}, allow_write=False)
    with pytest.raises(PermissionError):
        await client.call_code_tool("create_compensation_ticket", {})

    captured: dict[str, Any] = {}

    class _FakeAsyncClient:
        def __init__(self, **kwargs: Any) -> None:
            captured["client_kwargs"] = kwargs

        async def __aenter__(self) -> "_FakeAsyncClient":
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

    async def _fake_call_tool(
        _self: MCPToolsetClient, tool_name: str, arguments: dict[str, Any], _http_client: Any
    ) -> tuple[dict[str, Any], int]:
        captured["tool_name"] = tool_name
        captured["arguments"] = arguments
        return {"ok": True, "hits": []}, 12

    with (
        patch("wms_agent.mcp_client.httpx.AsyncClient", _FakeAsyncClient),
        patch.object(MCPToolsetClient, "_call_tool", new=_fake_call_tool),
    ):
        res, dur = await client.call_code_tool("search_code_symbol", {"workspace_id": 1, "query": "orders"})

    assert res["ok"] is True
    assert dur == 12
    assert captured["tool_name"] == "search_code_symbol"
    assert captured["client_kwargs"]["headers"] == {"X-WMS-Datasource-Token": "unit-test-token"}
    assert captured["client_kwargs"]["timeout"].read == 30.0


@pytest.mark.asyncio
async def test_repo_crud_invalid_path_and_reindex(tmp_path: Path) -> None:
    run_pending_migrations()
    app = create_app()
    transport = httpx.ASGITransport(app=app)
    ws_id: int | None = None

    repo_dir = tmp_path / "wms-core"
    repo_dir.mkdir()
    other_dir = tmp_path / "wms-billing"
    other_dir.mkdir()
    file_instead_of_dir = tmp_path / "not_a_dir.py"
    file_instead_of_dir.write_text("print('hi')\n", encoding="utf-8")

    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            alice = {"Authorization": f"Bearer {await _login_token(client, 'ops_alice')}"}
            dev = {"Authorization": f"Bearer {await _login_token(client, 'dev_li')}"}
            admin = {"Authorization": f"Bearer {await _login_token(client, 'admin')}"}
            client.cookies.clear()

            # 1. RBAC 校验
            for headers in (alice, dev):
                assert (await client.get(_repo_base(1), headers=headers)).status_code == 403
                assert (
                    await client.post(
                        _repo_base(1),
                        json={"name": "r", "root_path": str(repo_dir)},
                        headers=headers,
                    )
                ).status_code == 403
                assert (
                    await client.patch(f"{_repo_base(1)}/1", json={"is_active": False}, headers=headers)
                ).status_code == 403
                assert (await client.delete(f"{_repo_base(1)}/1", headers=headers)).status_code == 403
                assert (await client.post(f"{_repo_base(1)}/1/reindex", headers=headers)).status_code == 403
            assert (await client.get(_repo_base(1))).status_code in (401, 403)

            # 创建临时工作区
            ws_resp = await client.post(
                "/api/admin/workspaces",
                json={"slug": f"tmp-repo-{uuid.uuid4().hex[:6]}", "name": "仓库测试工作区"},
                headers=admin,
            )
            assert ws_resp.status_code == 200
            ws_id = int(ws_resp.json()["id"])
            base = _repo_base(ws_id)

            # 初始为空
            empty_list = await client.get(base, headers=admin)
            assert empty_list.status_code == 200
            assert empty_list.json() == {"items": []}

            # 2. 非法路径均返回 422 INVALID_REPO_PATH
            for bad_path in (
                str(tmp_path / "does_not_exist"),
                str(file_instead_of_dir),
                "   ",
            ):
                bad_resp = await client.post(
                    base,
                    json={"name": "bad-repo", "root_path": bad_path},
                    headers=admin,
                )
                assert bad_resp.status_code == 422, bad_resp.text
                assert bad_resp.json()["detail"]["code"] == "INVALID_REPO_PATH"

            # 3. 正常创建 (201)，description 存入 index_meta.description
            create_resp = await client.post(
                base,
                json={
                    "name": "wms-core",
                    "root_path": str(repo_dir),
                    "language_stack": "python",
                    "ignore_patterns": [".venv", "__pycache__"],
                    "description": "核心履约与计费服务源码",
                    "is_active": True,
                },
                headers=admin,
            )
            assert create_resp.status_code == 201, create_resp.text
            created = create_resp.json()
            repo_id = int(created["id"])
            assert created["workspace_id"] == ws_id
            assert created["name"] == "wms-core"
            assert created["root_path"] == str(repo_dir)
            assert created["language_stack"] == "python"
            assert created["ignore_patterns"] == [".venv", "__pycache__"]
            assert created["description"] == "核心履约与计费服务源码"
            assert created["is_active"] is True

            row = await db.fetch_one("SELECT index_meta FROM workspace_repos WHERE id = %s", (repo_id,))
            assert row is not None
            assert row["index_meta"].get("description") == "核心履约与计费服务源码"

            # 同名冲突 409
            dup_resp = await client.post(
                base,
                json={"name": "wms-core", "root_path": str(other_dir)},
                headers=admin,
            )
            assert dup_resp.status_code == 409

            # 列表返回
            list_resp = await client.get(base, headers=admin)
            assert list_resp.status_code == 200
            assert len(list_resp.json()["items"]) == 1
            assert list_resp.json()["items"][0]["id"] == repo_id

            # 模拟已有索引统计，确认 PATCH description 不丢失原有 index_meta 字段
            await db.fetch_one(
                "UPDATE workspace_repos SET index_meta = index_meta || %s::jsonb WHERE id = %s RETURNING id",
                (json.dumps({"file_count": 42, "symbol_count": 128}), repo_id),
            )

            # PATCH 非法路径 422
            bad_patch = await client.patch(
                f"{base}/{repo_id}",
                json={"root_path": str(tmp_path / "missing_dir")},
                headers=admin,
            )
            assert bad_patch.status_code == 422
            assert bad_patch.json()["detail"]["code"] == "INVALID_REPO_PATH"

            # PATCH 正常更新
            patch_resp = await client.patch(
                f"{base}/{repo_id}",
                json={
                    "name": "wms-core-v2",
                    "root_path": str(other_dir),
                    "description": "更新后的仓储描述",
                    "ignore_patterns": ["node_modules"],
                    "is_active": False,
                },
                headers=admin,
            )
            assert patch_resp.status_code == 200, patch_resp.text
            patched = patch_resp.json()
            assert patched["name"] == "wms-core-v2"
            assert patched["root_path"] == str(other_dir)
            assert patched["description"] == "更新后的仓储描述"
            assert patched["ignore_patterns"] == ["node_modules"]
            assert patched["is_active"] is False
            assert patched["index_meta"].get("file_count") == 42
            assert patched["index_meta"].get("symbol_count") == 128

            # 4. reindex 代理
            with _patch_code_mcp(
                lambda *_a, **_k: ({"ok": True, "message": "已索引 42 个文件，128 个符号"}, 25)
            ) as mock:
                reindex_resp = await client.post(f"{base}/{repo_id}/reindex", headers=admin)
            assert reindex_resp.status_code == 200, reindex_resp.text
            reindex_body = reindex_resp.json()
            assert reindex_body["ok"] is True
            assert reindex_body["repo"]["id"] == repo_id
            assert "42" in reindex_body["message"]
            mock.assert_awaited_once_with(
                "index_workspace_repo",
                {"workspace_id": ws_id, "repo_id": repo_id},
            )

            # 不存在 repo_id 返回 404 且不触发 MCP
            with _patch_code_mcp(lambda *_a, **_k: ({"ok": True}, 1)) as untouched:
                missing_reindex = await client.post(f"{base}/999999999/reindex", headers=admin)
            assert missing_reindex.status_code == 404
            untouched.assert_not_awaited()

            # 5. DELETE 删除
            del_resp = await client.delete(f"{base}/{repo_id}", headers=admin)
            assert del_resp.status_code == 200
            assert del_resp.json() == {"deleted": True, "id": repo_id}
            assert (await client.delete(f"{base}/{repo_id}", headers=admin)).status_code == 404
            assert (await client.get(base, headers=admin)).json() == {"items": []}
    finally:
        await _cleanup_workspace(ws_id)


def test_compact_tool_message_and_sharding_rules_truncation() -> None:
    small = {"ok": True, "lines": ["a", "b"]}
    small_out = graph_nodes._compact_tool_message(small, max_chars=4000)
    assert json.loads(small_out) == small
    assert "【结果已截断" not in small_out

    huge = {"ok": True, "content": "X" * 6000}
    huge_out = graph_nodes._compact_tool_message(huge, max_chars=4000)
    assert len(huge_out) <= 4000
    assert huge_out.endswith("【结果已截断，请缩小查询或行号范围】")

    small_rules = {"orders": {"shard_by": "tenant_code"}}
    assert graph_nodes._compact_sharding_rules(small_rules) == small_rules

    huge_rules = {"tables": [f"table_{i}" for i in range(400)]}
    compacted_rules = graph_nodes._compact_sharding_rules(huge_rules)
    assert isinstance(compacted_rules, str)
    assert "已截断" in compacted_rules
    assert len(compacted_rules) < 1600


@pytest.mark.asyncio
async def test_diagnose_agent_node_dynamic_repo_binding_and_tool_message_compaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bound_tool_names: list[list[str]] = []
    seen_convos: list[list[Any]] = []
    code_calls: list[tuple[str, dict[str, Any]]] = []

    class _FakeLLM:
        def __init__(self, *, trigger_code_tools: bool) -> None:
            self._trigger = trigger_code_tools
            self._turn = 0

        def bind_tools(self, schemas: list[dict[str, Any]]) -> "_FakeLLM":
            bound_tool_names.append([s["function"]["name"] for s in schemas])
            return self

        async def ainvoke(self, convo: list[Any], **_kwargs: Any) -> AIMessage:
            self._turn += 1
            seen_convos.append(list(convo))
            if self._trigger and self._turn == 1:
                return AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "id": "call_ok",
                            "name": "read_code_slice",
                            "args": {
                                "workspace_id": 9999,
                                "repo_id": 7,
                                "file_path": "src/orders.py",
                                "start_line": 1,
                                "end_line": 200,
                            },
                        },
                        {
                            "id": "call_bad_repo",
                            "name": "read_code_slice",
                            "args": {
                                "repo_id": 88,
                                "file_path": "src/secret.py",
                            },
                        },
                    ],
                )
            return AIMessage(content="DONE")

    async def _fake_list_schemas() -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {"name": "get_order_detail", "description": "desc", "parameters": {}},
            }
        ]

    async def _fake_call_code_tool(tool_name: str, arguments: dict[str, Any]) -> tuple[dict[str, Any], int]:
        code_calls.append((tool_name, arguments))
        return {"ok": True, "file_path": arguments["file_path"], "content": "Z" * 7000}, 15

    repo_rows_holder: list[list[dict[str, Any]]] = [[]]

    async def _fake_fetch_all(query: str, _params: Any = None) -> list[dict[str, Any]]:
        if "FROM workspace_repos" in query:
            return repo_rows_holder[0]
        return []

    monkeypatch.setattr(graph_nodes, "_emit", lambda *_a, **_k: None)
    monkeypatch.setattr(graph_nodes.mcp_client, "list_read_only_tool_schemas", _fake_list_schemas)
    monkeypatch.setattr(graph_nodes.mcp_client, "call_code_tool", _fake_call_code_tool)
    monkeypatch.setattr(graph_nodes.db, "fetch_all", _fake_fetch_all)
    monkeypatch.setattr(settings, "rag_prefetch_enabled", False)

    # 场景 A：工作区无活跃仓库时，不绑定代码工具、不注入仓库清单
    monkeypatch.setattr(graph_nodes, "_build_llm", lambda **_kw: _FakeLLM(trigger_code_tools=False))
    await graph_nodes.diagnose_agent_node(
        {
            "workspace_id": 12,
            "user_role": "developer",
            "user_query": "排查订单状态",
            "retrieval_mode": "hybrid_rerank",
            "needs_rag": False,
            "allowed_tenants": [],
            "order_context": {},
        }
    )
    assert bound_tool_names[-1] == ["get_order_detail"]
    sys_a = next(m for m in seen_convos[-1] if isinstance(m, SystemMessage))
    assert "【当前工作区已启用的代码仓库】" not in sys_a.content

    # 场景 B：有活跃仓库时动态绑定 CODE_CHAT_TOOL_SCHEMAS，仅注入极简清单，不塞整坨 index_meta
    repo_rows_holder[0] = [
        {
            "id": 7,
            "name": "wms-orders-svc",
            "language_stack": "python",
            "description": "订单履约核心仓库",
            "index_meta": {"description": "订单履约核心仓库", "huge_ast_blob": "SHOULD_NOT_APPEAR"},
        }
    ]
    seen_convos.clear()
    monkeypatch.setattr(graph_nodes, "_build_llm", lambda **_kw: _FakeLLM(trigger_code_tools=True))
    result = await graph_nodes.diagnose_agent_node(
        {
            "workspace_id": 12,
            "user_role": "developer",
            "user_query": "查一下 orders.py 源码逻辑",
            "retrieval_mode": "hybrid_rerank",
            "needs_rag": False,
            "allowed_tenants": [],
            "order_context": {},
        }
    )
    assert bound_tool_names[-1] == [
        "get_order_detail",
        "search_code_symbol",
        "read_code_slice",
        "trace_cross_repo_flow",
        "locate_symbol_definition",
    ]
    sys_b = next(m for m in seen_convos[0] if isinstance(m, SystemMessage))
    assert "【当前工作区已启用的代码仓库】" in sys_b.content
    assert "wms-orders-svc" in sys_b.content
    assert "订单履约核心仓库" in sys_b.content
    assert "SHOULD_NOT_APPEAR" not in sys_b.content

    # 验证可信 workspace_id 注入（覆盖恶意 9999 -> 12）且未启用的 repo_id=88 被拦截不调用 MCP
    assert len(code_calls) == 1
    assert code_calls[0][0] == "read_code_slice"
    assert code_calls[0][1]["workspace_id"] == 12
    assert code_calls[0][1]["repo_id"] == 7

    # 验证超 6500 字符的 ToolMessage 被截断并附带提示
    tool_msgs = [m for m in seen_convos[1] if isinstance(m, ToolMessage)]
    ok_msg = next(m for m in tool_msgs if m.tool_call_id == "call_ok")
    assert len(ok_msg.content) <= 6500
    assert ok_msg.content.endswith("【结果已截断，请缩小查询或行号范围】")

    bad_msg = next(m for m in tool_msgs if m.tool_call_id == "call_bad_repo")
    assert json.loads(bad_msg.content)["ok"] is False
    assert len(result["tool_traces"]) == 2

    # 场景 C：operator 非技术角色即使工作区有活跃仓库，也不绑定代码仓工具、不注入仓库名称
    seen_convos.clear()
    monkeypatch.setattr(graph_nodes, "_build_llm", lambda **_kw: _FakeLLM(trigger_code_tools=False))
    await graph_nodes.diagnose_agent_node(
        {
            "workspace_id": 12,
            "user_role": "operator",
            "user_query": "查一下订单为什么卡住了",
            "retrieval_mode": "hybrid_rerank",
            "needs_rag": False,
            "allowed_tenants": [],
            "order_context": {},
        }
    )
    assert bound_tool_names[-1] == ["get_order_detail"]
    sys_c = next(m for m in seen_convos[-1] if isinstance(m, SystemMessage))
    assert "【当前工作区已启用的代码仓库】" not in sys_c.content
    assert "wms-orders-svc" not in sys_c.content
