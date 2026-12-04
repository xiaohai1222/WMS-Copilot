"""官方 MCP Streamable HTTP 异步客户端封装（强制读写工具隔离与内部凭证注入）。"""

from __future__ import annotations

import asyncio
import json
from time import perf_counter
from typing import Any

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from wms_agent.config import settings

# 诊断节点允许自主调用的 6 个纯只读业务工具（严格排除写工具与补拉工具）
READ_ONLY_TOOLS: frozenset[str] = frozenset(
    {
        "get_order_detail",
        "get_inventory_ledger",
        "get_billing_diff",
        "get_logistics_tracking",
        "list_related_tickets",
        "get_operation_logs",
    }
)

# 仅允许经由 HITL 审批后由 execute_action_node 显式调用的高危写工具
HIGH_RISK_WRITE_TOOLS: frozenset[str] = frozenset({"create_compensation_ticket"})


class MCPToolsetClient:
    """连接独立 MCP Server（Streamable HTTP）的业务工具客户端。"""

    def __init__(self, mcp_url: str | None = None, internal_token: str | None = None) -> None:
        self.mcp_url = (mcp_url or settings.mcp_server_url).rstrip("/")
        self.internal_token = (
            internal_token if internal_token is not None else settings.mcp_internal_auth_token
        )
        self._cached_read_tools: list[dict[str, Any]] | None = None
        self._http_client: httpx.AsyncClient | None = None
        self._http_client_loop: asyncio.AbstractEventLoop | None = None

    @property
    def health_url(self) -> str:
        if self.mcp_url.endswith("/mcp"):
            return self.mcp_url[:-4] + "/health"
        return self.mcp_url + "/health"

    def _get_http_client(self) -> httpx.AsyncClient:
        """获取按事件循环隔离的持久 HTTP 连接池（强制 trust_env=False 绕开本地代理）。"""
        loop = asyncio.get_running_loop()
        if (
            self._http_client is None
            or self._http_client.is_closed
            or self._http_client_loop is not loop
        ):
            self._http_client = httpx.AsyncClient(
                trust_env=False,
                timeout=httpx.Timeout(20.0, connect=5.0),
                limits=httpx.Limits(
                    max_connections=32,
                    max_keepalive_connections=16,
                    keepalive_expiry=60.0,
                ),
            )
            self._http_client_loop = loop
        return self._http_client

    async def aclose(self) -> None:
        """优雅关闭当前事件循环下复用的 HTTP 连接池。"""
        client = self._http_client
        loop = self._http_client_loop
        self._http_client = None
        self._http_client_loop = None
        if client is not None and not client.is_closed:
            try:
                if loop is asyncio.get_running_loop():
                    await client.aclose()
            except Exception:
                pass

    def invalidate_cache(self) -> None:
        self._cached_read_tools = None

    async def check_health(self) -> dict[str, Any]:
        """探测 MCP Server 健康状态。"""
        try:
            client = self._get_http_client()
            resp = await client.get(self.health_url, timeout=5.0)
            if resp.status_code == 200:
                return {"ok": True, "url": self.health_url, "detail": resp.json()}
            return {"ok": False, "url": self.health_url, "status_code": resp.status_code}
        except Exception as exc:
            return {"ok": False, "url": self.health_url, "error": str(exc)}

    async def list_read_only_tool_schemas(self) -> list[dict[str, Any]]:
        """通过 MCP 协议动态发现工具列表，并强制过滤仅返回只读排查工具的 OpenAI Function Schema。"""
        if self._cached_read_tools is not None:
            return self._cached_read_tools

        http_client = self._get_http_client()
        async with streamable_http_client(
            self.mcp_url, http_client=http_client
        ) as (read_stream, write_stream, _):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                tools_resp = await session.list_tools()

        schemas: list[dict[str, Any]] = []
        for tool in tools_resp.tools:
            if tool.name not in READ_ONLY_TOOLS:
                continue
            input_schema = tool.inputSchema or {"type": "object", "properties": {}}
            schemas.append(
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description or tool.name,
                        "parameters": input_schema,
                    },
                }
            )

        self._cached_read_tools = schemas
        return schemas

    async def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        allow_write: bool = False,
    ) -> tuple[dict[str, Any], int]:
        """执行指定 MCP 工具并返回 (解析后的字典结果, 耗时毫秒)。

        安全边界：
        - allow_write=False 时只允许调用 READ_ONLY_TOOLS，任何写工具直接硬拦截抛出 PermissionError。
        - 调用高危写工具时自动注入服务端内部可信凭证（MCP_INTERNAL_AUTH_TOKEN）。
        """
        if not allow_write and tool_name not in READ_ONLY_TOOLS:
            raise PermissionError(
                f"工具 [{tool_name}] 不在只读排查白名单中，禁止在未经人工审批（HITL）的路径调用。"
            )
        if allow_write and tool_name not in (READ_ONLY_TOOLS | HIGH_RISK_WRITE_TOOLS):
            raise PermissionError(f"工具 [{tool_name}] 不在允许执行的工具白名单中。")

        effective_args = dict(arguments)
        if allow_write and tool_name in HIGH_RISK_WRITE_TOOLS and self.internal_token:
            effective_args["approval_token"] = self.internal_token

        started = perf_counter()
        http_client = self._get_http_client()
        async with streamable_http_client(
            self.mcp_url, http_client=http_client
        ) as (read_stream, write_stream, _):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                result = await session.call_tool(tool_name, effective_args)
        duration_ms = max(1, int(round((perf_counter() - started) * 1000)))

        if result.isError:
            raw_text = result.content[0].text if result.content else "MCP 工具执行失败"
            return {
                "ok": False,
                "error_code": "MCP_TOOL_ERROR",
                "message": raw_text,
            }, duration_ms

        if not result.content:
            return {"ok": True}, duration_ms

        raw_text = result.content[0].text
        try:
            parsed = json.loads(raw_text)
            if isinstance(parsed, dict):
                return parsed, duration_ms
            return {"ok": True, "data": parsed}, duration_ms
        except json.JSONDecodeError:
            return {"ok": True, "text": raw_text}, duration_ms


mcp_client = MCPToolsetClient()
