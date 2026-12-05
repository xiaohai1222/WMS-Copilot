"""Phase 2.1 全面集成测试：幂等迁移、多账号鉴权、A/B 会话严格隔离(IDOR 403)、管理后台权限与热配置、KB 防路径穿越。"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from langchain_core.messages import AIMessage, HumanMessage

from wms_agent.api.app import create_app
from wms_agent.config import settings
from wms_agent.db import db
from wms_agent.migrations import DEFAULT_DEMO_PASSWORD, run_pending_migrations
from wms_agent.rag.ingest import IngestSummary
from wms_agent.rag.retriever import retriever
from wms_agent.runtime_settings import load_runtime_settings_from_db


class _FakeGraph:
    """轻量伪造 LangGraph 实例，用于精确验证鉴权、IDOR 拦截与会话消息恢复，避免依赖外网 LLM。"""

    def __init__(self) -> None:
        self._store: dict[str, dict[str, Any]] = {}

    async def astream(
        self,
        initial_state: Any,
        config: dict[str, Any],
        stream_mode: list[str] | None = None,
    ):
        tid = config["configurable"]["thread_id"]
        if isinstance(initial_state, dict):
            user_msg = str(initial_state.get("user_query") or "")
            answer = f"模拟答复：{user_msg}"
            prev = self._store.get(tid, {"messages": []})
            msgs = list(prev["messages"])
            msgs.append(HumanMessage(content=user_msg))
            msgs.append(AIMessage(content="", tool_calls=[{"name": "get_order_detail", "args": {}, "id": "c1"}]))
            msgs.append(AIMessage(content=answer))
            self._store[tid] = {
                "messages": msgs,
                "final_answer": answer,
                "route_intent": "rule_only",
                "wants_ticket_action": False,
                "citations": [],
                "usage": {"prompt_tokens": 12, "completion_tokens": 18},
            }
            yield ("custom", {"event": "token", "data": {"content": answer}})

    async def aget_state(self, config: dict[str, Any]) -> Any:
        tid = config["configurable"]["thread_id"]
        values = self._store.get(tid, {})
        return SimpleNamespace(values=values, next=(), tasks=())


async def _login(client: httpx.AsyncClient, username: str, password: str = DEFAULT_DEMO_PASSWORD) -> dict[str, Any]:
    resp = await client.post(
        "/api/auth/login",
        json={"username": username, "password": password},
    )
    assert resp.status_code == 200, f"登录失败 {username}: {resp.status_code} {resp.text}"
    return resp.json()


def test_idempotent_migrations_twice() -> None:
    """1. 幂等迁移重复运行零报错，且默认演示账号与默认工作区均完整就绪。"""
    first = run_pending_migrations()
    second = run_pending_migrations()
    assert first["ok"] is True
    assert second["ok"] is True
    assert second["applied_migrations"] == []
    assert "001_v2_auth_threads" in second["skipped_migrations"]
    assert "002_v2_security_hardening" in second["skipped_migrations"]
    assert second["seeded_users"] == []
    assert int(second["default_workspace_id"]) >= 1


@pytest.mark.asyncio
async def test_demo_accounts_login_and_wrong_password() -> None:
    """2. 4 个演示账号均可正常登录并获取 /api/auth/me、Cookie 鉴权与登出；错误密码返回 401。"""
    run_pending_migrations()
    app = create_app()
    transport = httpx.ASGITransport(app=app)

    expected_roles = {
        "admin": "admin",
        "dev_li": "developer",
        "ops_alice": "operator",
        "ops_bob": "operator",
    }

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # 未登录访问受保护接口返回 401
        unauth_me = await client.get("/api/auth/me")
        assert unauth_me.status_code == 401

        # 错误密码 / 不存在用户均返回 401
        bad_pw = await client.post(
            "/api/auth/login",
            json={"username": "ops_alice", "password": "WrongPassword!"},
        )
        assert bad_pw.status_code == 401

        bad_user = await client.post(
            "/api/auth/login",
            json={"username": "not_exists_user", "password": DEFAULT_DEMO_PASSWORD},
        )
        assert bad_user.status_code == 401

        # 4 个演示账号全部登录成功，校验字段契约、Bearer 与 Cookie 双通路
        for uname, expected_role in expected_roles.items():
            login_resp = await client.post(
                "/api/auth/login",
                json={"username": uname, "password": DEFAULT_DEMO_PASSWORD},
            )
            assert login_resp.status_code == 200
            assert "wms_access_token" in login_resp.cookies
            data = login_resp.json()
            assert data["token_type"] == "bearer"
            assert isinstance(data["access_token"], str) and len(data["access_token"].split(".")) == 3
            user = data["user"]
            assert user["username"] == uname
            assert user["role"] == expected_role
            assert user["is_active"] is True
            assert isinstance(user["allowed_tenants"], list)
            assert "password_hash" not in user

            # Bearer Token 访问 /api/auth/me 与 /api/workspaces
            me_resp = await client.get(
                "/api/auth/me",
                headers={"Authorization": f"Bearer {data['access_token']}"},
            )
            assert me_resp.status_code == 200
            me_body = me_resp.json()
            assert me_body["user"]["username"] == uname
            assert len(me_body["workspaces"]) >= 1
            ws0 = me_body["workspaces"][0]
            for key in ("id", "slug", "name", "description", "is_default", "repo_count", "datasource_count", "created_at"):
                assert key in ws0

            ws_resp = await client.get(
                "/api/workspaces",
                headers={"Authorization": f"Bearer {data['access_token']}"},
            )
            assert ws_resp.status_code == 200
            assert len(ws_resp.json()["workspaces"]) >= 1

        # 登出清除 Cookie
        logout_resp = await client.post("/api/auth/logout")
        assert logout_resp.status_code == 200
        assert logout_resp.json() == {"ok": True}


@pytest.mark.asyncio
async def test_ab_thread_isolation_and_idor_403_protection() -> None:
    """3. A/B 会话严格隔离 & 全链路 IDOR 403 越权拦截（state / PATCH / DELETE / stream / resume）。"""
    run_pending_migrations()
    fake_graph = _FakeGraph()
    app = create_app()
    transport = httpx.ASGITransport(app=app)

    alice_tid = f"test-v2-alice-{uuid.uuid4().hex[:10]}"
    bob_tid = f"test-v2-bob-{uuid.uuid4().hex[:10]}"

    try:
        with patch("wms_agent.api.app.get_compiled_graph", return_value=fake_graph):
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                alice_token = (await _login(client, "ops_alice"))["access_token"]
                bob_token = (await _login(client, "ops_bob"))["access_token"]
                # 清除客户端自动保存的 Cookie，显式用 Authorization Bearer 精确区分 A/B/匿名
                client.cookies.clear()

                alice_headers = {"Authorization": f"Bearer {alice_token}"}
                bob_headers = {"Authorization": f"Bearer {bob_token}"}

                # 1. ops_alice 发起流式对话创建会话
                stream_resp = await client.post(
                    "/api/chat/stream",
                    json={"thread_id": alice_tid, "message": "请排查云途标快赔付上限是多少元？"},
                    headers=alice_headers,
                )
                assert stream_resp.status_code == 200
                assert "event: done" in stream_resp.text

                # ops_bob 创建自己的独立会话
                bob_stream = await client.post(
                    "/api/chat/stream",
                    json={"thread_id": bob_tid, "message": "Bob 自己的咨询"},
                    headers=bob_headers,
                )
                assert bob_stream.status_code == 200

                # 2. ops_alice 对自己的会话改名、置顶、归档、恢复归档
                patch_resp = await client.patch(
                    f"/api/threads/{alice_tid}",
                    json={"title": "Alice 的赔付核对", "is_pinned": True, "is_archived": True},
                    headers=alice_headers,
                )
                assert patch_resp.status_code == 200
                patched = patch_resp.json()
                assert patched["title"] == "Alice 的赔付核对"
                assert patched["is_pinned"] is True
                assert patched["is_archived"] is True

                # 默认 include_archived=false 不显示归档会话；include_archived=true 可看到
                alice_list_active = await client.get("/api/threads", headers=alice_headers)
                assert alice_list_active.status_code == 200
                assert alice_tid not in [t["thread_id"] for t in alice_list_active.json()["threads"]]

                alice_list_all = await client.get(
                    "/api/threads?include_archived=true",
                    headers=alice_headers,
                )
                assert alice_list_all.status_code == 200
                assert alice_tid in [t["thread_id"] for t in alice_list_all.json()["threads"]]
                assert bob_tid not in [t["thread_id"] for t in alice_list_all.json()["threads"]]

                # 取消归档便于后续核验
                unarchive = await client.patch(
                    f"/api/threads/{alice_tid}",
                    json={"is_archived": False},
                    headers=alice_headers,
                )
                assert unarchive.status_code == 200

                # 3. ops_alice 查询自己会话 state，返回 title / workspace_id / 清洗后的 messages（不含空 tool_calls 中间态）
                alice_state = await client.get(f"/api/threads/{alice_tid}/state", headers=alice_headers)
                assert alice_state.status_code == 200
                st_body = alice_state.json()
                assert st_body["title"] == "Alice 的赔付核对"
                assert isinstance(st_body["workspace_id"], int)
                assert len(st_body["messages"]) == 2
                assert st_body["messages"][0]["role"] == "user"
                assert st_body["messages"][1]["role"] == "assistant"

                # 4. ops_bob 拉列表绝看不到 ops_alice 的会话
                bob_list = await client.get("/api/threads?include_archived=true", headers=bob_headers)
                assert bob_list.status_code == 200
                bob_tids = [t["thread_id"] for t in bob_list.json()["threads"]]
                assert bob_tid in bob_tids
                assert alice_tid not in bob_tids

                # 5. ops_bob 越权操作 ops_alice 的 thread_id：5 个接口全部严格 403
                assert (await client.get(f"/api/threads/{alice_tid}/state", headers=bob_headers)).status_code == 403
                assert (
                    await client.patch(
                        f"/api/threads/{alice_tid}",
                        json={"title": "黑客篡改"},
                        headers=bob_headers,
                    )
                ).status_code == 403
                assert (await client.delete(f"/api/threads/{alice_tid}", headers=bob_headers)).status_code == 403
                assert (
                    await client.post(
                        "/api/chat/stream",
                        json={"thread_id": alice_tid, "message": "越权插话"},
                        headers=bob_headers,
                    )
                ).status_code == 403
                assert (
                    await client.post(
                        "/api/chat/resume",
                        json={"thread_id": alice_tid, "decision": "approve"},
                        headers=bob_headers,
                    )
                ).status_code == 403

                # 6. 匿名未登录请求越权访问 ops_alice 的私密会话：state / stream / resume 全部 403，且列表不泄露
                assert (await client.get(f"/api/threads/{alice_tid}/state")).status_code == 403
                assert (
                    await client.post(
                        "/api/chat/stream",
                        json={"thread_id": alice_tid, "message": "匿名插话"},
                    )
                ).status_code == 403
                assert (
                    await client.post(
                        "/api/chat/resume",
                        json={"thread_id": alice_tid, "decision": "reject"},
                    )
                ).status_code == 403
                anon_threads = await client.get("/api/threads")
                assert anon_threads.status_code == 200
                assert alice_tid not in [t["thread_id"] for t in anon_threads.json()["threads"]]

                # 7. ops_alice 软删除自己的会话后不可再见
                del_resp = await client.delete(f"/api/threads/{alice_tid}", headers=alice_headers)
                assert del_resp.status_code == 200
                assert del_resp.json() == {"ok": True, "thread_id": alice_tid}
                after_del = await client.get("/api/threads?include_archived=true", headers=alice_headers)
                assert alice_tid not in [t["thread_id"] for t in after_del.json()["threads"]]
    finally:
        def _cleanup(conn: Any) -> None:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM chat_threads WHERE thread_id = ANY(%s)",
                    ([alice_tid, bob_tid],),
                )

        await db.run_in_transaction(_cleanup)


@pytest.mark.asyncio
async def test_admin_rbac_users_workspaces_settings_and_kb_security() -> None:
    """4~6. 验证非 admin 403 拦截、admin 用户/工作区防误删保护、热配置不泄露 Key 且持久生效、KB 路径穿越拦截。"""
    run_pending_migrations()
    app = create_app()
    transport = httpx.ASGITransport(app=app)

    temp_username = f"tmp_user_{uuid.uuid4().hex[:6]}"
    temp_ws_slug = f"tmp-ws-{uuid.uuid4().hex[:6]}"
    temp_kb_filename = f"zz_test_v2_{uuid.uuid4().hex[:6]}.md"
    temp_kb_path = settings.kb_docs_dir / temp_kb_filename

    # 备份内存 settings 与 system_settings，用例结束后完整还原
    orig_snapshot = {
        "llm_model": settings.llm_model,
        "llm_temperature": settings.llm_temperature,
        "llm_enable_thinking": settings.llm_enable_thinking,
        "default_retrieval_mode": settings.default_retrieval_mode,
        "llm_timeout_seconds": settings.llm_timeout_seconds,
        "request_timeout_seconds": settings.request_timeout_seconds,
    }
    orig_db_rows = await db.fetch_all("SELECT key, value_json, updated_by FROM system_settings")

    created_user_id: int | None = None
    created_ws_id: int | None = None

    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            alice_token = (await _login(client, "ops_alice"))["access_token"]
            admin_login = await _login(client, "admin")
            admin_token = admin_login["access_token"]
            admin_id = int(admin_login["user"]["id"])
            client.cookies.clear()

            alice_headers = {"Authorization": f"Bearer {alice_token}"}
            admin_headers = {"Authorization": f"Bearer {admin_token}"}

            # ---- A. 非 admin (ops_alice) 访问全部 /api/admin/** 返回 403 ----
            assert (await client.get("/api/admin/users", headers=alice_headers)).status_code == 403
            assert (await client.get("/api/admin/workspaces", headers=alice_headers)).status_code == 403
            assert (await client.get("/api/admin/settings", headers=alice_headers)).status_code == 403
            assert (
                await client.patch(
                    "/api/admin/settings",
                    json={"llm_temperature": 0.3},
                    headers=alice_headers,
                )
            ).status_code == 403
            assert (await client.get("/api/admin/kb/docs", headers=alice_headers)).status_code == 403
            assert (await client.post("/api/admin/kb/reindex", headers=alice_headers)).status_code == 403

            # ---- B. admin 账号管理与自我/末位超管保护 ----
            users_resp = await client.get("/api/admin/users", headers=admin_headers)
            assert users_resp.status_code == 200
            assert len(users_resp.json()["users"]) >= 4

            # 禁止停用或降级自己
            assert (
                await client.patch(
                    f"/api/admin/users/{admin_id}",
                    json={"is_active": False},
                    headers=admin_headers,
                )
            ).status_code == 400
            assert (
                await client.patch(
                    f"/api/admin/users/{admin_id}",
                    json={"role": "operator"},
                    headers=admin_headers,
                )
            ).status_code == 400

            # 新建用户 -> 修改租户与停用 -> 校验停用后无法登录
            create_u = await client.post(
                "/api/admin/users",
                json={
                    "username": temp_username,
                    "display_name": "临时测试客服",
                    "password": "TempPass123!",
                    "role": "operator",
                    "allowed_tenants": ["tnt-star"],
                },
                headers=admin_headers,
            )
            assert create_u.status_code == 200
            u_body = create_u.json()
            created_user_id = int(u_body["id"])
            assert u_body["allowed_tenants"] == ["TNT-STAR"]

            # 停用该账号
            disable_u = await client.patch(
                f"/api/admin/users/{created_user_id}",
                json={"is_active": False},
                headers=admin_headers,
            )
            assert disable_u.status_code == 200
            assert disable_u.json()["is_active"] is False

            # 停用后登录被拒 403
            disabled_login = await client.post(
                "/api/auth/login",
                json={"username": temp_username, "password": "TempPass123!"},
            )
            assert disabled_login.status_code == 403

            # ---- C. admin 工作区管理与防删默认工作区保护 ----
            ws_list = await client.get("/api/admin/workspaces", headers=admin_headers)
            assert ws_list.status_code == 200
            default_ws = next(w for w in ws_list.json()["workspaces"] if w["is_default"])

            # 禁止删默认工作区
            assert (
                await client.delete(f"/api/admin/workspaces/{default_ws['id']}", headers=admin_headers)
            ).status_code == 400

            # 创建新工作区 -> 更新 -> 删除
            create_ws = await client.post(
                "/api/admin/workspaces",
                json={"slug": temp_ws_slug, "name": "临时压测仓", "description": "自动化测试工作区"},
                headers=admin_headers,
            )
            assert create_ws.status_code == 200
            created_ws_id = int(create_ws.json()["id"])

            patch_ws = await client.patch(
                f"/api/admin/workspaces/{created_ws_id}",
                json={"name": "临时压测仓-已改名"},
                headers=admin_headers,
            )
            assert patch_ws.status_code == 200
            assert patch_ws.json()["name"] == "临时压测仓-已改名"

            del_ws = await client.delete(f"/api/admin/workspaces/{created_ws_id}", headers=admin_headers)
            assert del_ws.status_code == 200
            assert del_ws.json() == {"ok": True}
            created_ws_id = None

            # ---- D. /api/admin/settings 热更新不泄露 api_key 且持久化生效 ----
            get_st = await client.get("/api/admin/settings", headers=admin_headers)
            assert get_st.status_code == 200
            st_json = get_st.json()
            assert "api_key_configured" in st_json
            raw_text = get_st.text
            assert "llm_api_key" not in st_json
            if settings.llm_api_key.strip():
                assert settings.llm_api_key.strip() not in raw_text

            patch_st = await client.patch(
                "/api/admin/settings",
                json={
                    "llm_temperature": 0.25,
                    "default_retrieval_mode": "hybrid",
                    "llm_timeout_seconds": 55.0,
                },
                headers=admin_headers,
            )
            assert patch_st.status_code == 200
            patched_st = patch_st.json()
            assert patched_st["llm_temperature"] == 0.25
            assert patched_st["default_retrieval_mode"] == "hybrid"
            assert patched_st["llm_timeout_seconds"] == 55.0
            assert settings.llm_temperature == 0.25
            assert settings.default_retrieval_mode == "hybrid"

            # 模拟重启：重置内存后再从 DB 加载，验证持久生效
            settings.llm_temperature = 0.99
            settings.default_retrieval_mode = "vector_only"
            await load_runtime_settings_from_db()
            assert settings.llm_temperature == 0.25
            assert settings.default_retrieval_mode == "hybrid"

            # ---- E. /api/admin/kb/docs 路径穿越拦截 + 合法 .md 读写 + reindex 清缓存 ----
            for malicious in ("../.env", "..%2F.env", "..%5C.env", "sub/hack.md", "secret.txt", "..md"):
                resp_get = await client.get(f"/api/admin/kb/docs/{malicious}", headers=admin_headers)
                assert resp_get.status_code in (400, 404), f"路径穿越未拦截 GET {malicious}: {resp_get.status_code}"
                resp_put = await client.put(
                    f"/api/admin/kb/docs/{malicious}",
                    json={"content": "hacked"},
                    headers=admin_headers,
                )
                assert resp_put.status_code in (400, 404), f"路径穿越未拦截 PUT {malicious}: {resp_put.status_code}"

            # 合法 .md 写入、读取、列表展示
            doc_content = "# 临时测试 SOP\n\n> 业务分类：TEST_SOP\n\n仅用于自动化测试验证。\n"
            put_ok = await client.put(
                f"/api/admin/kb/docs/{temp_kb_filename}",
                json={"content": doc_content},
                headers=admin_headers,
            )
            assert put_ok.status_code == 200
            assert put_ok.json()["ok"] is True
            assert put_ok.json()["filename"] == temp_kb_filename

            get_ok = await client.get(f"/api/admin/kb/docs/{temp_kb_filename}", headers=admin_headers)
            assert get_ok.status_code == 200
            assert get_ok.json()["content"] == doc_content

            list_ok = await client.get("/api/admin/kb/docs", headers=admin_headers)
            assert list_ok.status_code == 200
            matched = [d for d in list_ok.json()["docs"] if d["filename"] == temp_kb_filename]
            assert len(matched) == 1
            assert matched[0]["title"] == "临时测试 SOP"

            # 触发 reindex 并验证调用了 ingest_directory 与缓存清理
            fake_summary = IngestSummary(docs_processed=5, chunks_written=88, doc_details=[])
            with (
                patch("wms_agent.api.routes_v2.ingest_directory", new=AsyncMock(return_value=fake_summary)) as mock_ingest,
                patch.object(retriever, "invalidate_cache", wraps=retriever.invalidate_cache) as mock_invalidate,
            ):
                reindex_resp = await client.post("/api/admin/kb/reindex", headers=admin_headers)
                assert reindex_resp.status_code == 200
                assert reindex_resp.json() == {"ok": True, "doc_count": 5, "chunk_count": 88}
                mock_ingest.assert_awaited_once()
                mock_invalidate.assert_called_once()
    finally:
        # 清理临时文件与数据库变更，完整恢复现场
        if temp_kb_path.exists():
            temp_kb_path.unlink()

        for k, v in orig_snapshot.items():
            setattr(settings, k, v)

        def _restore_db(conn: Any) -> None:
            import json as _json
            with conn.cursor() as cur:
                if created_user_id is not None:
                    cur.execute("DELETE FROM users WHERE id = %s", (created_user_id,))
                if created_ws_id is not None:
                    cur.execute("DELETE FROM workspaces WHERE id = %s", (created_ws_id,))
                cur.execute("DELETE FROM system_settings")
                for row in orig_db_rows:
                    cur.execute(
                        """
                        INSERT INTO system_settings (key, value_json, updated_by, updated_at)
                        VALUES (%s, %s::jsonb, %s, NOW())
                        """,
                        (row["key"], _json.dumps(row["value_json"], ensure_ascii=False), row.get("updated_by")),
                    )

        await db.run_in_transaction(_restore_db)


@pytest.mark.asyncio
async def test_invalid_token_never_downgrades_and_token_version_revocation() -> None:
    """P0-01 & P1-01：失效/伪造凭证绝不降级(401)；登出、改密码、停用再启用均通过 token_version 使旧 JWT 立刻失效。"""
    run_pending_migrations()
    fake_graph = _FakeGraph()
    app = create_app()
    transport = httpx.ASGITransport(app=app)

    temp_username = f"tmp_tv_{uuid.uuid4().hex[:6]}"
    created_uid: int | None = None

    try:
        with patch("wms_agent.api.app.get_compiled_graph", return_value=fake_graph):
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                # 1. 携带失效 Bearer / 畸形头 / 伪造 Cookie 访问接口均立即返回 401，绝不静默降级
                bad_headers_list = [
                    {"Authorization": "Bearer invalid.jwt.token"},
                    {"Authorization": "Basic dXNlcjpwYXNz"},
                ]
                for hdr in bad_headers_list:
                    assert (await client.get("/api/threads", headers=hdr)).status_code == 401
                    assert (await client.get("/api/threads/any-tid/state", headers=hdr)).status_code == 401
                    assert (
                        await client.post(
                            "/api/chat/stream",
                            json={"message": "hello"},
                            headers=hdr,
                        )
                    ).status_code == 401
                    assert (
                        await client.post(
                            "/api/chat/resume",
                            json={"thread_id": "any-tid", "decision": "approve"},
                            headers=hdr,
                        )
                    ).status_code == 401

                # 伪造 Cookie 同样直接 401
                client.cookies.set("wms_access_token", "forged.cookie.value")
                assert (await client.get("/api/threads")).status_code == 401
                assert (
                    await client.post("/api/chat/stream", json={"message": "hello"})
                ).status_code == 401
                client.cookies.clear()

                # 2. 创建独立临时用户测试登出 / 改密 / 停用再启用撤销旧 JWT
                admin_token = (await _login(client, "admin"))["access_token"]
                client.cookies.clear()
                admin_headers = {"Authorization": f"Bearer {admin_token}"}

                cu = await client.post(
                    "/api/admin/users",
                    json={
                        "username": temp_username,
                        "display_name": "Token撤销测试员",
                        "password": "InitPass123!",
                        "role": "operator",
                    },
                    headers=admin_headers,
                )
                assert cu.status_code == 200
                created_uid = int(cu.json()["id"])

                # 登录拿到 token_1
                t1 = (await _login(client, temp_username, "InitPass123!"))["access_token"]
                client.cookies.clear()
                assert (await client.get("/api/auth/me", headers={"Authorization": f"Bearer {t1}"})).status_code == 200

                # 2a. 登出后 t1 立刻 401
                lo = await client.post("/api/auth/logout", headers={"Authorization": f"Bearer {t1}"})
                assert lo.status_code == 200
                assert (await client.get("/api/auth/me", headers={"Authorization": f"Bearer {t1}"})).status_code == 401
                assert (await client.get("/api/threads", headers={"Authorization": f"Bearer {t1}"})).status_code == 401

                # 2b. 重新登录拿到 t2 -> 管理员改密后 t2 立刻 401
                t2 = (await _login(client, temp_username, "InitPass123!"))["access_token"]
                client.cookies.clear()
                pw_chg = await client.patch(
                    f"/api/admin/users/{created_uid}",
                    json={"password": "NewPass456!"},
                    headers=admin_headers,
                )
                assert pw_chg.status_code == 200
                assert (await client.get("/api/auth/me", headers={"Authorization": f"Bearer {t2}"})).status_code == 401

                # 2c. 用新密码登录拿到 t3 -> 停用后再重新启用 -> t3 依然永久 401（绝不复活）
                t3 = (await _login(client, temp_username, "NewPass456!"))["access_token"]
                client.cookies.clear()
                assert (
                    await client.patch(
                        f"/api/admin/users/{created_uid}",
                        json={"is_active": False},
                        headers=admin_headers,
                    )
                ).status_code == 200
                assert (await client.get("/api/auth/me", headers={"Authorization": f"Bearer {t3}"})).status_code == 401
                assert (
                    await client.patch(
                        f"/api/admin/users/{created_uid}",
                        json={"is_active": True},
                        headers=admin_headers,
                    )
                ).status_code == 200
                assert (await client.get("/api/auth/me", headers={"Authorization": f"Bearer {t3}"})).status_code == 401
    finally:
        if created_uid is not None:
            def _del_u(conn: Any) -> None:
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM users WHERE id = %s", (created_uid,))

            await db.run_in_transaction(_del_u)


@pytest.mark.asyncio
async def test_unowned_legacy_thread_isolation_workspace_mismatch_and_patch_partial() -> None:
    """P0-01/P0-02/P1-08/P2-04：无归属历史会话禁止登录用户接管(403)、跨工作区续聊(400)、PATCH 仅更新显式字段且不 500。"""
    run_pending_migrations()
    fake_graph = _FakeGraph()
    app = create_app()
    transport = httpx.ASGITransport(app=app)

    legacy_tid = f"legacy-unowned-{uuid.uuid4().hex[:8]}"
    ws_tid = f"test-ws-bind-{uuid.uuid4().hex[:8]}"
    second_ws_slug = f"ws-second-{uuid.uuid4().hex[:6]}"
    second_ws_id: int | None = None

    # 预先在伪造 Checkpointer 中放入一个无归属历史线程
    fake_graph._store[legacy_tid] = {
        "messages": [HumanMessage(content="历史敏感提问"), AIMessage(content="历史敏感回答")],
        "final_answer": "历史敏感回答",
    }

    try:
        with (
            patch("wms_agent.api.app.get_compiled_graph", return_value=fake_graph),
            patch(
                "wms_agent.api.routes_v2.checkpoint_exists_for_thread",
                new=AsyncMock(side_effect=lambda tid: tid == legacy_tid),
            ),
        ):
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                admin_token = (await _login(client, "admin"))["access_token"]
                alice_token = (await _login(client, "ops_alice"))["access_token"]
                client.cookies.clear()
                admin_headers = {"Authorization": f"Bearer {admin_token}"}
                alice_headers = {"Authorization": f"Bearer {alice_token}"}

                # 1. 已登录用户试图读取/续聊/恢复无归属历史线程 -> 全部严格 403
                assert (await client.get(f"/api/threads/{legacy_tid}/state", headers=alice_headers)).status_code == 403
                assert (
                    await client.post(
                        "/api/chat/stream",
                        json={"thread_id": legacy_tid, "message": "试图接管历史会话"},
                        headers=alice_headers,
                    )
                ).status_code == 403
                assert (
                    await client.post(
                        "/api/chat/resume",
                        json={"thread_id": legacy_tid, "decision": "approve"},
                        headers=alice_headers,
                    )
                ).status_code == 403

                # 2. 创建第二个工作区，验证跨工作区续聊返回 400 WORKSPACE_MISMATCH
                cws = await client.post(
                    "/api/admin/workspaces",
                    json={"slug": second_ws_slug, "name": "欧美海外仓", "description": "工作区隔离测试"},
                    headers=admin_headers,
                )
                assert cws.status_code == 200
                second_ws_id = int(cws.json()["id"])

                default_ws_id = (await client.get("/api/workspaces", headers=alice_headers)).json()["workspaces"][0]["id"]
                assert default_ws_id != second_ws_id

                # 在默认工作区创建会话
                r1 = await client.post(
                    "/api/chat/stream",
                    json={"thread_id": ws_tid, "workspace_id": default_ws_id, "message": "默认工作区提问"},
                    headers=alice_headers,
                )
                assert r1.status_code == 200

                # 携带不同 workspace_id 续聊 -> 400 WORKSPACE_MISMATCH
                r_mismatch = await client.post(
                    "/api/chat/stream",
                    json={"thread_id": ws_tid, "workspace_id": second_ws_id, "message": "跨区串台"},
                    headers=alice_headers,
                )
                assert r_mismatch.status_code == 400
                assert r_mismatch.json()["code"] == "WORKSPACE_MISMATCH"

                # 3. PATCH 仅更新显式传入字段（先改标题，再仅置顶，标题必须保持不变）
                p1 = await client.patch(
                    f"/api/threads/{ws_tid}",
                    json={"title": "显式标题保留"},
                    headers=alice_headers,
                )
                assert p1.status_code == 200
                p2 = await client.patch(
                    f"/api/threads/{ws_tid}",
                    json={"is_pinned": True},
                    headers=alice_headers,
                )
                assert p2.status_code == 200
                assert p2.json()["title"] == "显式标题保留"
                assert p2.json()["is_pinned"] is True

                # 软删除后再次 PATCH / DELETE 返回 404，绝不 500
                assert (await client.delete(f"/api/threads/{ws_tid}", headers=alice_headers)).status_code == 200
                assert (
                    await client.patch(
                        f"/api/threads/{ws_tid}",
                        json={"is_pinned": False},
                        headers=alice_headers,
                    )
                ).status_code == 404
                assert (await client.delete(f"/api/threads/{ws_tid}", headers=alice_headers)).status_code == 404
    finally:
        def _cleanup(conn: Any) -> None:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM chat_threads WHERE thread_id = %s", (ws_tid,))
                if second_ws_id is not None:
                    cur.execute("DELETE FROM workspaces WHERE id = %s", (second_ws_id,))

        await db.run_in_transaction(_cleanup)


def test_production_jwt_gate_migration_lock_kb_size_and_url_sanitization() -> None:
    """P0-03/P0-04/P1-03/P1-04/P2-01：生产强密钥门控、缺失迁移目录报错、咨询锁并发双跑、URL 脱敏与 KB 2MB 上限。"""
    from concurrent.futures import ThreadPoolExecutor
    from pathlib import Path
    from wms_agent.runtime_settings import sanitize_base_url
    from wms_agent.security import validate_security_configuration

    # 1. URL 脱敏去除 userinfo / query / fragment
    assert (
        sanitize_base_url("https://user:topsecret@api.example.com:8443/v1/chat?api_key=sk-abc#frag")
        == "https://api.example.com:8443/v1/chat"
    )
    assert sanitize_base_url("https://api.deepseek.com/v1") == "https://api.deepseek.com/v1"

    # 2. production 模式下短/空/占位符 JWT_SECRET 必须拒绝启动
    orig_env_mode = settings.env_mode
    orig_jwt_secret = settings.jwt_secret
    try:
        settings.env_mode = "production"
        settings.jwt_secret = ""
        with pytest.raises(RuntimeError, match="JWT_SECRET"):
            validate_security_configuration()

        settings.jwt_secret = "too-short-secret"
        with pytest.raises(RuntimeError, match="JWT_SECRET"):
            validate_security_configuration()

        settings.jwt_secret = "a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6q7r8"
        validate_security_configuration()
    finally:
        settings.env_mode = orig_env_mode
        settings.jwt_secret = orig_jwt_secret

    # 3. 迁移目录缺失时必须显式报错，严禁静默跳过
    with pytest.raises(RuntimeError, match="不存在"):
        run_pending_migrations(Path("Z:/nonexistent_wms_migrations_dir_404"))

    # 4. 咨询锁保护下多线程并发双跑迁移零报错
    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(run_pending_migrations)
        f2 = pool.submit(run_pending_migrations)
        r1 = f1.result(timeout=20)
        r2 = f2.result(timeout=20)
        assert r1["ok"] is True and r2["ok"] is True


@pytest.mark.asyncio
async def test_kb_put_rejects_oversized_file() -> None:
    """P1-04：单篇知识库文档超过 2MB 返回 413 拒绝写入。"""
    run_pending_migrations()
    app = create_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        admin_token = (await _login(client, "admin"))["access_token"]
        client.cookies.clear()
        oversized = "A" * (2 * 1024 * 1024 + 10)
        resp = await client.put(
            "/api/admin/kb/docs/zz_oversized_test.md",
            json={"content": oversized},
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert resp.status_code == 413


@pytest.mark.asyncio
async def test_register_password_strength_and_role_lock() -> None:
    """自助注册：过短/含空格密码拦截(422) + 普通合规密码放行 + 强制普通客服角色(防越权) + 重复用户名(409)。"""
    run_pending_migrations()
    app = create_app()
    transport = httpx.ASGITransport(app=app)
    suffix = uuid.uuid4().hex[:8]
    username = f"reg_user_{suffix}"
    normal_pw = "z320459118"

    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            for invalid_pw in ("12345", "123456", "12345678", "abc 1234"):
                resp_bad = await client.post(
                    "/api/auth/register",
                    json={"username": username, "display_name": "测试客服", "password": invalid_pw},
                )
                assert resp_bad.status_code == 422

            resp_ok = await client.post(
                "/api/auth/register",
                json={
                    "username": username,
                    "display_name": "新注册客服",
                    "password": normal_pw,
                    "role": "admin",
                    "allowed_tenants": ["*"],
                },
            )
            assert resp_ok.status_code == 200
            body = resp_ok.json()
            assert body["user"]["username"] == username
            assert body["user"]["role"] == "operator"
            token = body["access_token"]
            assert token

            client.cookies.clear()
            me_resp = await client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
            assert me_resp.status_code == 200

            admin_resp = await client.get("/api/admin/users", headers={"Authorization": f"Bearer {token}"})
            assert admin_resp.status_code == 403

            dup_resp = await client.post(
                "/api/auth/register",
                json={"username": username, "display_name": "重复用户", "password": normal_pw},
            )
            assert dup_resp.status_code == 409
    finally:
        def _cleanup(conn: Any) -> None:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM users WHERE username = %s", (username,))

        await db.run_in_transaction(_cleanup)
