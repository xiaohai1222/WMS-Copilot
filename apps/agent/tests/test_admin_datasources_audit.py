"""Phase 2.3 后台数据源与 SQL 审计 API 单测：RBAC、数据源 CRUD、/test 与 /dry-run 代理、审计筛选与汇总。

零污染约定：
- 使用独立临时工作区 + 临时数据源，用例结束前先清理该工作区下的审计日志，再删除工作区（级联删除数据源）；
- MCP 调用全部用 AsyncMock 替换，不触达真实 MCP Server 与外部数据库。
"""

from __future__ import annotations

import json
import uuid
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from langchain_core.messages import AIMessage

from wms_agent.api.app import create_app
from wms_agent.api.auth import VerifiedOperator, get_optional_chat_user, get_verified_operator
from wms_agent.config import settings
from wms_agent.db import db
from wms_agent.graph import nodes
from wms_agent.mcp_client import DATASOURCE_TOOLS, MCPToolsetClient
from wms_agent.migrations import DEFAULT_DEMO_PASSWORD, run_pending_migrations
from wms_agent.security import create_access_token

SECRET_PASSWORD = "S3cretPw_ShouldNeverLeak"
PLAIN_DSN = f"postgresql://wms_ro:{SECRET_PASSWORD}@127.0.0.1:5432/wms_demo"
ENV_DSN = "env:DATABASE_URL"
CREATED_OK = (200, 201)


def test_datasource_config_readonly_is_registered() -> None:
    assert "test_datasource_config_readonly" in DATASOURCE_TOOLS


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
        # 本地库中 admin 可能已被改为自定义密码（升级逻辑会保留），此时只读取用户行并直接签发令牌，不写库。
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


def _ds_base(workspace_id: int) -> str:
    return f"/api/admin/workspaces/{workspace_id}/datasources"


@contextmanager
def _patch_mcp(side_effect: Any):
    """替换 MCP 数据源调用入口，无论路由以何种方式引用 mcp_client 单例都能生效。"""
    mock = AsyncMock(side_effect=side_effect)
    with patch.object(MCPToolsetClient, "call_datasource_tool", new=mock):
        yield mock


def _call_args(mock: AsyncMock) -> tuple[str, dict[str, Any]]:
    """取最近一次 MCP 调用的 (tool_name, arguments)，兼容位置参数与关键字参数。"""
    call = mock.await_args
    assert call is not None, "MCP 代理未被调用"
    args, kwargs = call.args, call.kwargs
    tool_name = args[0] if args else kwargs["tool_name"]
    arguments = args[1] if len(args) > 1 else kwargs["arguments"]
    return tool_name, arguments


async def _insert_audit(
    workspace_id: int,
    datasource_id: int | None,
    datasource_name: str,
    *,
    decision: str,
    guardrail_code: str | None,
    reason: str,
    sql: str,
    source: str = "mcp",
    actor: str = "ops_alice",
) -> int:
    row = await db.fetch_one(
        """
        INSERT INTO db_query_audit_logs (
            workspace_id, datasource_id, datasource_name, engine, actor_username, source,
            raw_sql, normalized_sql, decision, guardrail_code, reason,
            estimated_rows, returned_rows, result_bytes, duration_ms
        ) VALUES (%s, %s, %s, 'postgresql', %s, %s, %s, %s, %s, %s, %s, 10, %s, 20, 5)
        RETURNING id
        """,
        (
            workspace_id, datasource_id, datasource_name, actor, source, sql, sql,
            decision, guardrail_code, reason, 3 if decision == "allowed" else 0,
        ),
    )
    assert row is not None
    return int(row["id"])


async def _cleanup_workspace(workspace_id: int | None) -> None:
    """先删审计日志（工作区删除会使其 workspace_id 置空成孤儿），再删工作区（级联删数据源）。"""
    if workspace_id is None:
        return

    def _tx(conn: Any) -> None:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM db_query_audit_logs WHERE workspace_id = %s", (workspace_id,))
            cur.execute("DELETE FROM workspaces WHERE id = %s AND is_default = FALSE", (workspace_id,))

    await db.run_in_transaction(_tx)


def _find(items: list[dict[str, Any]], ds_id: int) -> dict[str, Any]:
    return next(item for item in items if int(item["id"]) == ds_id)


@pytest.mark.asyncio
async def test_non_admin_forbidden_on_datasource_and_audit_endpoints() -> None:
    """非 admin（运营 / 开发）访问全部数据源与审计接口均 403，匿名返回 401/403。"""
    run_pending_migrations()
    app = create_app()
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        alice = {"Authorization": f"Bearer {await _login_token(client, 'ops_alice')}"}
        dev = {"Authorization": f"Bearer {await _login_token(client, 'dev_li')}"}
        client.cookies.clear()

        base = _ds_base(1)
        for headers in (alice, dev):
            assert (await client.get(base, headers=headers)).status_code == 403
            assert (
                await client.post(
                    base,
                    json={"name": "x", "engine": "postgresql", "dsn": ENV_DSN},
                    headers=headers,
                )
            ).status_code == 403
            assert (await client.patch(f"{base}/1", json={"max_rows": 10}, headers=headers)).status_code == 403
            assert (await client.delete(f"{base}/1", headers=headers)).status_code == 403
            assert (await client.post(f"{base}/1/test", headers=headers)).status_code == 403
            assert (
                await client.post(f"{base}/1/dry-run", json={"sql": "SELECT 1"}, headers=headers)
            ).status_code == 403
            assert (await client.get("/api/admin/audit/db-queries", headers=headers)).status_code == 403

        # 匿名请求同样不可访问
        anon = await client.get("/api/admin/audit/db-queries")
        assert anon.status_code in (401, 403)
        anon_ds = await client.get(base)
        assert anon_ds.status_code in (401, 403)


@pytest.mark.asyncio
async def test_datasource_crud_masking_env_flag_and_field_alignment() -> None:
    """数据源 创建 / 列表 / 更新 / 删除：dsn_masked 不泄露密码、uses_env 标记、池/超时/行数字段对齐。"""
    run_pending_migrations()
    app = create_app()
    transport = httpx.ASGITransport(app=app)
    ws_id: int | None = None

    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            admin = {"Authorization": f"Bearer {await _login_token(client, 'admin')}"}
            client.cookies.clear()

            create_ws = await client.post(
                "/api/admin/workspaces",
                json={"slug": f"tmp-ds-{uuid.uuid4().hex[:6]}", "name": "数据源测试仓", "description": "单测临时工作区"},
                headers=admin,
            )
            assert create_ws.status_code == 200
            ws_id = int(create_ws.json()["id"])
            base = _ds_base(ws_id)

            # 初始为空列表
            empty = await client.get(base, headers=admin)
            assert empty.status_code == 200
            assert empty.json()["datasources"] == []

            # 1. 明文 DSN 创建：返回脱敏串，绝不含密码，uses_env=False
            plain = await client.post(
                base,
                json={
                    "name": "云仓只读库",
                    "engine": "postgresql",
                    "dsn": PLAIN_DSN,
                    "pool_max": 3,
                    "timeout_ms": 2000,
                    "max_rows": 30,
                    "sensitive_columns": ["phone", "address"],
                },
                headers=admin,
            )
            assert plain.status_code in CREATED_OK, plain.text
            plain_body = plain.json()
            plain_id = int(plain_body["id"])
            assert int(plain_body["workspace_id"]) == ws_id
            assert plain_body["name"] == "云仓只读库"
            assert plain_body["engine"] == "postgresql"
            assert plain_body["uses_env"] is False
            assert SECRET_PASSWORD not in plain.text
            assert SECRET_PASSWORD not in plain_body["dsn_masked"]
            assert "wms_demo" in plain_body["dsn_masked"] or "***" in plain_body["dsn_masked"]
            assert plain_body["pool_max"] == 3
            assert plain_body["timeout_ms"] == 2000
            assert plain_body["max_rows"] == 30
            assert plain_body["is_enabled"] is True
            assert plain_body["sensitive_columns"] == ["phone", "address"]
            assert "dsn" not in plain_body and "dsn_ref" not in plain_body

            # 2. 环境变量引用创建：uses_env=True，dsn_masked 保留引用名；字段取默认值且落在护栏范围内
            env_resp = await client.post(
                base,
                json={"name": "环境变量库", "engine": "mysql", "dsn": ENV_DSN},
                headers=admin,
            )
            assert env_resp.status_code in CREATED_OK, env_resp.text
            env_body = env_resp.json()
            env_id = int(env_body["id"])
            assert env_body["engine"] == "mysql"
            assert env_body["uses_env"] is True
            assert env_body["dsn_masked"] == ENV_DSN
            assert 1 <= env_body["pool_max"] <= 5
            assert 500 <= env_body["timeout_ms"] <= 10000
            assert 1 <= env_body["max_rows"] <= 50

            # 2.1 MySQL 合法连接串（mysql+pymysql://）应允许创建，且不泄露密码
            mysql_dsn = f"mysql+pymysql://wms_ro:{SECRET_PASSWORD}@127.0.0.1:3306/wms_demo"
            mysql_resp = await client.post(
                base,
                json={"name": "MySQL只读库", "engine": "mysql", "dsn": mysql_dsn},
                headers=admin,
            )
            assert mysql_resp.status_code in CREATED_OK, mysql_resp.text
            mysql_body = mysql_resp.json()
            mysql_id = int(mysql_body["id"])
            assert mysql_body["engine"] == "mysql"
            assert mysql_body["uses_env"] is False
            assert SECRET_PASSWORD not in mysql_resp.text
            assert (await client.delete(f"{base}/{mysql_id}", headers=admin)).status_code == 200

            # 2.2 空白名称与不合规/跨引擎 DSN 均返回 422，且绝不回显 DSN 明文或密码
            blank_name = await client.post(
                base,
                json={"name": "   ", "engine": "postgresql", "dsn": ENV_DSN},
                headers=admin,
            )
            assert blank_name.status_code == 422

            invalid_dsn_cases = [
                ("postgresql", f"mysql+pymysql://wms_ro:{SECRET_PASSWORD}@127.0.0.1:3306/wms_demo"),
                ("postgresql", f"mysql://wms_ro:{SECRET_PASSWORD}@127.0.0.1:3306/wms_demo"),
                ("mysql", f"postgresql://wms_ro:{SECRET_PASSWORD}@127.0.0.1:5432/wms_demo"),
                ("mysql", f"postgres://wms_ro:{SECRET_PASSWORD}@127.0.0.1:5432/wms_demo"),
                ("postgresql", f"postgresql://wms_ro:{SECRET_PASSWORD}@/wms_demo"),
                ("postgresql", f"postgresql://wms_ro:{SECRET_PASSWORD}@127.0.0.1:5432/"),
                ("postgresql", f"postgresql://wms_ro:{SECRET_PASSWORD}@127.0.0.1:5432"),
                ("postgresql", f"sqlite://wms_ro:{SECRET_PASSWORD}@127.0.0.1/wms_demo"),
            ]
            for engine_name, bad_dsn in invalid_dsn_cases:
                bad_dsn_resp = await client.post(
                    base,
                    json={"name": f"非法DSN-{uuid.uuid4().hex[:4]}", "engine": engine_name, "dsn": bad_dsn},
                    headers=admin,
                )
                assert bad_dsn_resp.status_code == 422, f"{engine_name} + {bad_dsn} 应被拒绝"
                assert SECRET_PASSWORD not in bad_dsn_resp.text
                assert bad_dsn not in bad_dsn_resp.text

            # PATCH 仅传 dsn 或仅传空白 name 时同样拦截且不回显密码
            patch_mismatch = await client.patch(
                f"{base}/{plain_id}",
                json={"dsn": mysql_dsn},
                headers=admin,
            )
            assert patch_mismatch.status_code == 422
            assert SECRET_PASSWORD not in patch_mismatch.text
            assert (
                await client.patch(f"{base}/{plain_id}", json={"name": "   "}, headers=admin)
            ).status_code == 422

            # 同名数据源冲突
            dup = await client.post(
                base,
                json={"name": "环境变量库", "engine": "mysql", "dsn": ENV_DSN},
                headers=admin,
            )
            assert dup.status_code in (400, 409)

            # 越界参数被拒（pool_max 1~5、timeout_ms 500~10000、max_rows 1~50）
            for bad in ({"pool_max": 99}, {"timeout_ms": 10}, {"max_rows": 500}):
                bad_resp = await client.post(
                    base,
                    json={"name": f"非法-{uuid.uuid4().hex[:4]}", "engine": "postgresql", "dsn": ENV_DSN, **bad},
                    headers=admin,
                )
                assert bad_resp.status_code in (400, 422), f"{bad} 应被拒绝: {bad_resp.text}"

            # 不支持的引擎被拒
            bad_engine = await client.post(
                base,
                json={"name": "非法引擎", "engine": "oracle", "dsn": ENV_DSN},
                headers=admin,
            )
            assert bad_engine.status_code in (400, 422)

            # 3. 列表：两条记录，均不泄露密码
            listed = await client.get(base, headers=admin)
            assert listed.status_code == 200
            assert SECRET_PASSWORD not in listed.text
            items = listed.json()["datasources"]
            assert {int(i["id"]) for i in items} == {plain_id, env_id}
            assert _find(items, plain_id)["uses_env"] is False
            assert _find(items, env_id)["uses_env"] is True

            # 4. 更新：改池/超时/行数/启停，不传 dsn 则保留原连接串
            upd = await client.patch(
                f"{base}/{plain_id}",
                json={"pool_max": 5, "timeout_ms": 4000, "max_rows": 10, "is_enabled": False},
                headers=admin,
            )
            assert upd.status_code == 200, upd.text
            upd_body = upd.json()
            assert upd_body["pool_max"] == 5
            assert upd_body["timeout_ms"] == 4000
            assert upd_body["max_rows"] == 10
            assert upd_body["is_enabled"] is False
            assert upd_body["uses_env"] is False
            assert SECRET_PASSWORD not in upd.text

            # 更新 dsn 为环境变量引用 -> uses_env 翻转为 True
            switch_env = await client.patch(
                f"{base}/{plain_id}",
                json={"dsn": ENV_DSN},
                headers=admin,
            )
            assert switch_env.status_code == 200
            assert switch_env.json()["uses_env"] is True
            assert switch_env.json()["dsn_masked"] == ENV_DSN

            # 越界更新被拒
            assert (
                await client.patch(f"{base}/{plain_id}", json={"max_rows": 51}, headers=admin)
            ).status_code in (400, 422)
            # 不存在的数据源 404
            assert (
                await client.patch(f"{base}/999999999", json={"max_rows": 5}, headers=admin)
            ).status_code == 404

            # 数据库落库字段与 API 字段对齐（pool_max->max_connections, timeout_ms->query_timeout_ms）
            row = await db.fetch_one(
                "SELECT max_connections, query_timeout_ms, max_rows, is_active, dsn_ref "
                "FROM workspace_datasources WHERE id = %s",
                (plain_id,),
            )
            assert row is not None
            assert row["max_connections"] == 5
            assert row["query_timeout_ms"] == 4000
            assert row["max_rows"] == 10
            assert row["is_active"] is False
            assert row["dsn_ref"] == ENV_DSN

            # 5. 删除：返回 deleted/id，重复删除 404，列表仅剩另一条
            deleted = await client.delete(f"{base}/{plain_id}", headers=admin)
            assert deleted.status_code == 200
            assert deleted.json()["deleted"] is True
            assert int(deleted.json()["id"]) == plain_id
            assert (await client.delete(f"{base}/{plain_id}", headers=admin)).status_code == 404

            after = await client.get(base, headers=admin)
            assert [int(i["id"]) for i in after.json()["datasources"]] == [env_id]
    finally:
        await _cleanup_workspace(ws_id)


@pytest.mark.asyncio
async def test_datasource_test_proxy_and_status_writeback() -> None:
    """/test 代理 MCP 只读体检，并把成功 / 失败状态回写到数据源。"""
    run_pending_migrations()
    app = create_app()
    transport = httpx.ASGITransport(app=app)
    ws_id: int | None = None

    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            admin = {"Authorization": f"Bearer {await _login_token(client, 'admin')}"}
            client.cookies.clear()

            ws = await client.post(
                "/api/admin/workspaces",
                json={"slug": f"tmp-dt-{uuid.uuid4().hex[:6]}", "name": "体检测试仓", "description": "单测临时工作区"},
                headers=admin,
            )
            assert ws.status_code == 200
            ws_id = int(ws.json()["id"])
            base = _ds_base(ws_id)

            created = await client.post(
                base,
                json={"name": "体检库", "engine": "postgresql", "dsn": ENV_DSN},
                headers=admin,
            )
            assert created.status_code in CREATED_OK, created.text
            ds_id = int(created.json()["id"])

            # 体检成功
            ok_payload = {
                "ok": True, "decision": "allowed", "readonly_verified": True,
                "table_count": 12, "warnings": [], "duration_ms": 18,
            }
            with _patch_mcp(lambda *_a, **_k: (ok_payload, 18)) as mock:
                resp = await client.post(f"{base}/{ds_id}/test", headers=admin)
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert body["ok"] is True
            assert body["read_only"] is True
            tool_name, arguments = _call_args(mock)
            assert tool_name == "test_datasource_readonly"
            assert int(arguments["workspace_id"]) == ws_id
            assert int(arguments["datasource_id"]) == ds_id

            items = (await client.get(base, headers=admin)).json()["datasources"]
            current = _find(items, ds_id)
            assert current["health_status"] == "ok"
            assert current["last_checked_at"]

            row = await db.fetch_one(
                "SELECT readonly_verified, last_checked_at FROM workspace_datasources WHERE id = %s",
                (ds_id,),
            )
            assert row is not None
            assert row["readonly_verified"] is True
            assert row["last_checked_at"] is not None

            # 体检失败：状态回写为 failed，错误原因可见，且不再标记只读已验证
            fail_payload = {
                "ok": False, "decision": "blocked", "guardrail_code": "G7_PROBE_FAILED",
                "error_code": "G7_PROBE_FAILED", "reason": "数据源连通性或权限检查失败",
                "message": "数据源连通性或权限检查失败", "readonly_verified": False,
                "table_count": 0, "warnings": [], "duration_ms": 5,
            }
            with _patch_mcp(lambda *_a, **_k: (fail_payload, 5)):
                bad = await client.post(f"{base}/{ds_id}/test", headers=admin)
            assert bad.status_code == 200, bad.text
            bad_body = bad.json()
            assert bad_body["ok"] is False
            assert "检查失败" in (bad_body.get("message") or "")

            current = _find((await client.get(base, headers=admin)).json()["datasources"], ds_id)
            assert current["health_status"] == "failed"
            assert "检查失败" in (current.get("health_message") or "")

            row = await db.fetch_one(
                "SELECT readonly_verified FROM workspace_datasources WHERE id = %s", (ds_id,)
            )
            assert row is not None and row["readonly_verified"] is False

            # 不存在的数据源 404，且不触发 MCP 调用
            with _patch_mcp(lambda *_a, **_k: (ok_payload, 1)) as untouched:
                missing = await client.post(f"{base}/999999999/test", headers=admin)
            assert missing.status_code == 404
            untouched.assert_not_awaited()
    finally:
        await _cleanup_workspace(ws_id)


@pytest.mark.asyncio
async def test_datasource_test_connection_without_writeback() -> None:
    run_pending_migrations()
    transport = httpx.ASGITransport(app=create_app())
    ws_id: int | None = None

    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            admin = {"Authorization": f"Bearer {await _login_token(client, 'admin')}"}
            client.cookies.clear()
            workspace = await client.post(
                "/api/admin/workspaces",
                json={"slug": f"tmp-dc-{uuid.uuid4().hex[:6]}", "name": "连接测试"},
                headers=admin,
            )
            assert workspace.status_code == 200
            ws_id = int(workspace.json()["id"])
            base = _ds_base(ws_id)
            endpoint = f"{base}/test-connection"
            payload = {
                "ok": True,
                "readonly_verified": True,
                "message": f"连接成功 {PLAIN_DSN}",
                "server_version": f"PostgreSQL {SECRET_PASSWORD}",
                "warnings": [f"警告 {SECRET_PASSWORD}"],
            }
            with _patch_mcp(lambda *_a, **_k: (payload, 18)) as mock:
                tested = await client.post(
                    endpoint,
                    json={"engine": "postgresql", "dsn": PLAIN_DSN, "query_timeout_ms": 1500},
                    headers=admin,
                )
                assert tested.status_code == 200, tested.text
                assert _call_args(mock) == (
                    "test_datasource_config_readonly",
                    {"engine": "postgresql", "dsn_ref": PLAIN_DSN, "timeout_ms": 1500},
                )
                assert tested.json() == {
                    "ok": True,
                    "datasource_id": None,
                    "read_only": True,
                    "latency_ms": 18,
                    "server_version": "PostgreSQL [密码已隐藏]",
                    "message": "连接成功 [连接串已隐藏]",
                    "warnings": ["警告 [密码已隐藏]"],
                    "table_count": None,
                    "checked_at": None,
                }
                assert (await client.get(base, headers=admin)).json()["datasources"] == []

                created = await client.post(
                    base, json={"name": "测试库", "engine": "postgresql", "dsn": ENV_DSN},
                    headers=admin,
                )
                assert created.status_code in CREATED_OK, created.text
                original = created.json()
                datasource_id = original["id"]
                edited = await client.post(
                    endpoint, json={"engine": "postgresql", "dsn": "", "datasource_id": datasource_id},
                    headers=admin,
                )
                assert edited.status_code == 200, edited.text
                assert edited.json()["datasource_id"] == datasource_id
                assert edited.json()["checked_at"] is None
                assert _call_args(mock) == (
                    "test_datasource_config_readonly",
                    {"engine": "postgresql", "dsn_ref": ENV_DSN, "timeout_ms": 3000},
                )
                assert (await client.get(base, headers=admin)).json()["datasources"] == [original]

                mock.reset_mock()
                missing = await client.post(endpoint, json={"engine": "postgresql"}, headers=admin)
                assert missing.status_code == 422
                assert missing.json()["detail"] == {"code": "DSN_REQUIRED", "message": "请先填写连接串。"}
                mock.assert_not_awaited()
    finally:
        await _cleanup_workspace(ws_id)


@pytest.mark.asyncio
async def test_datasource_dry_run_proxy_allowed_and_blocked_fields() -> None:
    """/dry-run 代理 MCP 查询，验证作用域参数、放行与拦截响应。"""
    run_pending_migrations()
    app = create_app()
    transport = httpx.ASGITransport(app=app)
    ws_id: int | None = None

    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            admin = {"Authorization": f"Bearer {await _login_token(client, 'admin')}"}
            client.cookies.clear()

            ws = await client.post(
                "/api/admin/workspaces",
                json={"slug": f"tmp-dr-{uuid.uuid4().hex[:6]}", "name": "试跑测试仓", "description": "单测临时工作区"},
                headers=admin,
            )
            assert ws.status_code == 200
            ws_id = int(ws.json()["id"])
            base = _ds_base(ws_id)

            created = await client.post(
                base,
                json={"name": "试跑库", "engine": "postgresql", "dsn": ENV_DSN},
                headers=admin,
            )
            assert created.status_code in CREATED_OK, created.text
            ds_id = int(created.json()["id"])

            contract_keys = {
                "allowed", "guard_codes", "reason", "explain_rows",
                "columns", "rows", "masked_columns",
            }

            # 放行：返回执行计划预估行数、列、脱敏列
            allowed_payload = {
                "ok": True, "decision": "allowed", "estimated_rows": 42,
                "reason": "查询通过护栏检查",
                "columns": ["sku", "phone"],
                "rows": [{"sku": "SKU-001", "phone": "***"}],
                "masked_columns": ["phone"], "returned_rows": 1, "result_bytes": 40,
                "dry_run": True, "cached": False, "audit_log_id": 1,
            }
            sql = "SELECT sku, phone FROM inventory_ledger LIMIT 5"
            with _patch_mcp(lambda *_a, **_k: (allowed_payload, 12)) as mock:
                ok_resp = await client.post(f"{base}/{ds_id}/dry-run", json={"sql": sql}, headers=admin)
            assert ok_resp.status_code == 200, ok_resp.text
            ok_body = ok_resp.json()
            assert contract_keys <= set(ok_body)
            assert ok_body["allowed"] is True
            assert ok_body["guard_codes"] == []
            assert ok_body["reason"] == allowed_payload["reason"]
            assert ok_body["audit_log_id"] == allowed_payload["audit_log_id"]
            assert ok_body["explain_rows"] == 42
            assert ok_body["masked_columns"] == ["phone"]
            assert ok_body["columns"] == ["sku", "phone"]
            assert len(ok_body["rows"]) == 1
            tool_name, arguments = _call_args(mock)
            assert tool_name == "safe_readonly_query"
            assert int(arguments["workspace_id"]) == ws_id
            assert int(arguments["datasource_id"]) == ds_id
            assert arguments["sql"] == sql
            # 后台试运行需返回结果行供管理员查看，故以 dry_run=False 执行并用 source 标记审计来源
            assert arguments["dry_run"] is False
            assert arguments["source"] == "admin_dry_run"
            assert arguments.get("actor_username") == "admin"
            assert "scope_context" not in arguments

            # 拦截：缺少仓库范围过滤条件。
            scope_context = {
                "scope_type": "warehouse",
                "tenant_id": "tenant-demo",
                "warehouse_ids": ["warehouse-demo"],
                "seller_ids": [],
            }
            blocked_payload = {
                "ok": False, "decision": "blocked", "guardrail_code": "G2_SCOPE_REQUIRED",
                "error_code": "G2_SCOPE_REQUIRED", "reason": "查询缺少仓库范围过滤条件",
                "estimated_rows": None,
                "returned_rows": 0, "result_bytes": 0, "cached": False,
                "rows": [], "masked_columns": [], "audit_log_id": 2,
            }
            with _patch_mcp(lambda *_a, **_k: (blocked_payload, 3)) as mock:
                bad_resp = await client.post(
                    f"{base}/{ds_id}/dry-run",
                    json={"sql": sql, "scope_context": scope_context},
                    headers=admin,
                )
            assert _call_args(mock)[1]["scope_context"] == scope_context
            multi_tenant_scope = {
                "scope_type": "seller",
                "tenant_ids": ["tenant-demo", "tenant-other"],
                "warehouse_ids": [],
                "seller_ids": ["seller-demo"],
            }
            with _patch_mcp(lambda *_a, **_k: (allowed_payload, 3)) as mock:
                multi = await client.post(
                    f"{base}/{ds_id}/dry-run",
                    json={"sql": sql, "scope_context": multi_tenant_scope},
                    headers=admin,
                )
            assert multi.status_code == 200, multi.text
            assert _call_args(mock)[1]["scope_context"] == multi_tenant_scope
            assert bad_resp.status_code == 200, bad_resp.text
            bad_body = bad_resp.json()
            assert contract_keys <= set(bad_body)
            assert bad_body["allowed"] is False
            assert bad_body["guard_codes"] == [blocked_payload["guardrail_code"]]
            assert bad_body["reason"] == blocked_payload["reason"]
            assert bad_body["audit_log_id"] == blocked_payload["audit_log_id"]
            assert bad_body["rows"] == []
            assert bad_body["masked_columns"] == []

            # 空 SQL / 缺少 sql 字段被参数校验拦截，不触发 MCP
            with _patch_mcp(lambda *_a, **_k: (allowed_payload, 1)) as untouched:
                empty = await client.post(f"{base}/{ds_id}/dry-run", json={"sql": ""}, headers=admin)
                missing_field = await client.post(f"{base}/{ds_id}/dry-run", json={}, headers=admin)
                invalid_scope = await client.post(
                    f"{base}/{ds_id}/dry-run",
                    json={"sql": sql, "scope_context": {**scope_context, "scope_type": "invalid"}},
                    headers=admin,
                )
            assert empty.status_code in (400, 422)
            assert missing_field.status_code in (400, 422)
            assert invalid_scope.status_code == 422
            untouched.assert_not_awaited()
    finally:
        await _cleanup_workspace(ws_id)


@pytest.mark.asyncio
async def test_audit_db_queries_filters_and_summary() -> None:
    """/api/admin/audit/db-queries：按工作区 / 数据源 / 决策筛选、分页，summary 汇总统计正确。"""
    run_pending_migrations()
    app = create_app()
    transport = httpx.ASGITransport(app=app)
    ws_id: int | None = None

    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            admin = {"Authorization": f"Bearer {await _login_token(client, 'admin')}"}
            client.cookies.clear()

            ws = await client.post(
                "/api/admin/workspaces",
                json={"slug": f"tmp-au-{uuid.uuid4().hex[:6]}", "name": "审计测试仓", "description": "单测临时工作区"},
                headers=admin,
            )
            assert ws.status_code == 200
            ws_id = int(ws.json()["id"])
            base = _ds_base(ws_id)

            ds_ids: list[int] = []
            for name in ("审计库A", "审计库B"):
                created = await client.post(
                    base,
                    json={"name": name, "engine": "postgresql", "dsn": ENV_DSN},
                    headers=admin,
                )
                assert created.status_code in CREATED_OK, created.text
                ds_ids.append(int(created.json()["id"]))
            ds_a, ds_b = ds_ids

            # 构造 A 库：2 放行 + 3 拦截（G1 x2, G2 x1）；B 库：1 拦截（G4）
            await _insert_audit(ws_id, ds_a, "审计库A", decision="allowed", guardrail_code=None,
                                reason="", sql="SELECT 1 FROM t_a1")
            await _insert_audit(ws_id, ds_a, "审计库A", decision="allowed", guardrail_code=None,
                                reason="", sql="SELECT 2 FROM t_a2", source="admin_dry_run", actor="admin")
            await _insert_audit(ws_id, ds_a, "审计库A", decision="blocked", guardrail_code="G1_NOT_READONLY",
                                reason="仅允许单条 SELECT 只读查询", sql="DELETE FROM t_a3")
            await _insert_audit(ws_id, ds_a, "审计库A", decision="blocked", guardrail_code="G1_NOT_READONLY",
                                reason="仅允许单条 SELECT 只读查询", sql="UPDATE t_a4 SET x = 1")
            await _insert_audit(ws_id, ds_a, "审计库A", decision="blocked", guardrail_code="G2_LIMIT_EXCEEDED",
                                reason="结果行数超过上限", sql="SELECT * FROM t_a5")
            await _insert_audit(ws_id, ds_b, "审计库B", decision="blocked", guardrail_code="G4_SENSITIVE",
                                reason="命中敏感表", sql="SELECT * FROM users")

            audit_url = "/api/admin/audit/db-queries"

            # 1. 全量（限定工作区）：total=6，summary 与明细一致
            all_resp = await client.get(
                audit_url, params={"workspace_id": ws_id, "limit": 50}, headers=admin
            )
            assert all_resp.status_code == 200, all_resp.text
            all_body = all_resp.json()
            assert all_body["total"] == 6
            assert len(all_body["items"]) == 6
            summary = all_body["summary"]
            assert summary["total"] == 6
            assert summary["allowed"] == 2
            assert summary["blocked"] == 4
            assert str(summary["top_guard"]).startswith("G1")
            assert summary["top_guard_count"] == 2

            # 明细字段对齐
            blocked_item = next(i for i in all_body["items"] if i["sql_text"] == "DELETE FROM t_a3")
            assert blocked_item["decision"] == "blocked"
            assert int(blocked_item["datasource_id"]) == ds_a
            assert blocked_item["datasource_name"] == "审计库A"
            assert blocked_item["actor"] == "ops_alice"
            assert blocked_item["source"] == "mcp"
            assert any(code.startswith("G1") for code in blocked_item["guard_codes"])
            assert "SELECT" in blocked_item["block_reason"]
            dry_item = next(i for i in all_body["items"] if i["sql_text"] == "SELECT 2 FROM t_a2")
            assert dry_item["source"] == "admin_dry_run"
            assert dry_item["actor"] == "admin"
            assert dry_item["decision"] == "allowed"

            # 2. 按 decision 筛选
            blocked_resp = await client.get(
                audit_url, params={"workspace_id": ws_id, "decision": "blocked"}, headers=admin
            )
            assert blocked_resp.status_code == 200
            blocked_body = blocked_resp.json()
            assert blocked_body["total"] == 4
            assert {i["decision"] for i in blocked_body["items"]} == {"blocked"}
            # summary 不受 decision 筛选影响：仍反映当前范围全量统计
            blocked_summary = blocked_body["summary"]
            assert blocked_summary["total"] == 6
            assert blocked_summary["allowed"] == 2
            assert blocked_summary["blocked"] == 4
            assert str(blocked_summary["top_guard"]).startswith("G1")
            assert blocked_summary["top_guard_count"] == 2

            allowed_resp = await client.get(
                audit_url, params={"workspace_id": ws_id, "decision": "allowed"}, headers=admin
            )
            assert allowed_resp.json()["total"] == 2
            allowed_summary = allowed_resp.json()["summary"]
            assert allowed_summary["total"] == 6
            assert allowed_summary["allowed"] == 2
            assert allowed_summary["blocked"] == 4
            assert str(allowed_summary["top_guard"]).startswith("G1")
            assert {i["decision"] for i in allowed_resp.json()["items"]} == {"allowed"}

            # decision=all 与空串参数均与不传等价，不报 422
            explicit_all = await client.get(
                audit_url, params={"workspace_id": ws_id, "decision": "all"}, headers=admin
            )
            assert explicit_all.json()["total"] == 6

            empty_decision = await client.get(
                audit_url, params={"workspace_id": ws_id, "decision": "", "status": ""}, headers=admin
            )
            assert empty_decision.status_code == 200, empty_decision.text
            assert empty_decision.json()["total"] == 6

            invalid_decision = await client.get(
                audit_url, params={"workspace_id": ws_id, "decision": "invalid"}, headers=admin
            )
            assert invalid_decision.status_code == 422

            # 3. 按数据源筛选：A=5 条，B=1 条；summary 随筛选范围变化
            a_resp = await client.get(
                audit_url, params={"workspace_id": ws_id, "datasource_id": ds_a}, headers=admin
            )
            a_body = a_resp.json()
            assert a_body["total"] == 5
            assert {int(i["datasource_id"]) for i in a_body["items"]} == {ds_a}
            assert a_body["summary"]["total"] == 5
            assert a_body["summary"]["blocked"] == 3

            b_resp = await client.get(
                audit_url, params={"workspace_id": ws_id, "datasource_id": ds_b}, headers=admin
            )
            b_body = b_resp.json()
            assert b_body["total"] == 1
            assert b_body["summary"]["blocked"] == 1
            assert b_body["summary"]["allowed"] == 0
            assert str(b_body["summary"]["top_guard"]).startswith("G4")

            # 4. 分页：limit/offset 不改变 total，且页间不重叠
            page1 = (
                await client.get(
                    audit_url, params={"workspace_id": ws_id, "limit": 4, "offset": 0}, headers=admin
                )
            ).json()
            page2 = (
                await client.get(
                    audit_url, params={"workspace_id": ws_id, "limit": 4, "offset": 4}, headers=admin
                )
            ).json()
            assert page1["total"] == page2["total"] == 6
            assert len(page1["items"]) == 4
            assert len(page2["items"]) == 2
            ids1 = {i["id"] for i in page1["items"]}
            ids2 = {i["id"] for i in page2["items"]}
            assert ids1.isdisjoint(ids2)

            # 5. 默认按时间倒序：created_at 单调不增
            stamps = [i["created_at"] for i in all_body["items"]]
            assert stamps == sorted(stamps, reverse=True)

            # 6. 无关工作区无数据：total=0 且 summary 全 0
            empty_resp = await client.get(
                audit_url, params={"workspace_id": 2_000_000_000}, headers=admin
            )
            assert empty_resp.status_code == 200
            empty_body = empty_resp.json()
            assert empty_body["total"] == 0
            assert empty_body["items"] == []
            assert (empty_body["summary"] or {}).get("total", 0) == 0
    finally:
        await _cleanup_workspace(ws_id)
