"""官方 MCP Streamable HTTP 异步客户端封装（强制读写工具隔离与内部凭证注入）。"""

from __future__ import annotations

import asyncio
import hmac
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
        "inspect_datasource_schema",
        "safe_readonly_query",
    }
)

# 仅允许经由 HITL 审批后由 execute_action_node 显式调用的高危写工具
HIGH_RISK_WRITE_TOOLS: frozenset[str] = frozenset({"create_compensation_ticket"})
DATASOURCE_READ_TOOLS = frozenset({"inspect_datasource_schema", "safe_readonly_query"})
DATASOURCE_TOOLS = DATASOURCE_READ_TOOLS | {
    "test_datasource_readonly",
    "test_datasource_config_readonly",
    "export_datasource_catalog",
}
CODE_READ_TOOLS = frozenset(
    {
        "search_code_symbol",
        "read_code_slice",
        "trace_cross_repo_flow",
        "locate_symbol_definition",
        "trace_table_code_lineage",
        "query_call_graph",
    }
)
CODE_TOOLS = CODE_READ_TOOLS | {"index_workspace_repo", "build_repo_code_graph"}
DATASOURCE_CHAT_TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "inspect_datasource_schema",
            "description": "两阶段查看当前工作区已启用数据源的表和字段：1) 先不传 table_pattern 获取全库逻辑表目录；2) 再传入 table_pattern 精准查看目标表的字段结构。",
            "parameters": {
                "type": "object",
                "properties": {
                    "datasource_id": {"type": "integer"},
                    "table_pattern": {
                        "type": "string",
                        "description": "可选：按表名关键词或通配符过滤（如 tb_ordertask_log 或 tb_task_order%）。首次探索全库目录时留空不传，定位到目标表后再传以精准查字段",
                    },
                },
                "required": ["datasource_id"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "safe_readonly_query",
            "description": "在当前工作区已启用的数据源执行受账号权限约束的只读 SELECT 查询。",
            "parameters": {
                "type": "object",
                "properties": {"datasource_id": {"type": "integer"}, "sql": {"type": "string"}},
                "required": ["datasource_id", "sql"],
                "additionalProperties": False,
            },
        },
    },
]
CODE_CHAT_TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "trace_table_code_lineage",
            "description": "沿代码图谱中的表引用（table_refs）与调用边（call_edges）反向追踪数据库表的读写代码血缘路径。",
            "parameters": {
                "type": "object",
                "properties": {
                    "table_name": {"type": "string", "description": "要追踪血缘的数据库表名或逻辑表名"},
                    "rw_mode": {
                        "type": "string",
                        "enum": ["all", "read", "write"],
                        "description": "可选：读写模式过滤（all 全部 / read 仅读 / write 仅写，默认 all）",
                    },
                    "repo_id": {"type": "integer", "description": "可选：限定查询的目标仓库 ID"},
                    "max_depth": {"type": "integer", "description": "可选：沿调用链向上追溯的最大深度（1-4，默认 3）"},
                    "max_paths": {"type": "integer", "description": "可选：返回血缘路径数量上限（1-20，默认 15）"},
                },
                "required": ["table_name"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "query_call_graph",
            "description": "基于代码图谱查询指定代码符号的上下游调用链关系图（支持入度、出度或双向 BFS 展开）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol_name": {"type": "string", "description": "目标方法名、类名.方法名或全限定符号名"},
                    "direction": {
                        "type": "string",
                        "enum": ["both", "in", "out"],
                        "description": "可选：调用方向（both 上下游 / in 上游调用方 / out 下游被调方，默认 both）",
                    },
                    "repo_id": {"type": "integer", "description": "可选：限定查询的目标仓库 ID"},
                    "max_depth": {"type": "integer", "description": "可选：调用链展开深度上限（1-4，默认 2）"},
                    "max_nodes": {"type": "integer", "description": "可选：返回节点数量上限（1-40，默认 30）"},
                },
                "required": ["symbol_name"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "locate_symbol_definition",
            "description": "直接定位代码符号的定义，返回包含注解的方法体片段。",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol_name": {"type": "string", "description": "类名.方法名、方法名、类名或 MyBatis SQL id"},
                    "repo_id": {"type": "integer", "description": "限定搜索的目标仓库 ID"},
                    "max_definitions": {"type": "integer", "description": "返回定义数量上限"},
                    "body_lines": {"type": "integer", "description": "返回定义正文的行数上限"},
                },
                "required": ["symbol_name"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_code_slice",
            "description": "读取当前工作区已绑定代码仓库中指定文件的指定行号切片。",
            "parameters": {
                "type": "object",
                "properties": {
                    "repo_id": {"type": "integer", "description": "目标仓库 ID"},
                    "rel_path": {"type": "string", "description": "仓库内相对文件路径"},
                    "start_line": {"type": "integer", "description": "起始行号（从 1 开始）"},
                    "end_line": {"type": "integer", "description": "结束行号"},
                },
                "required": ["repo_id", "rel_path", "start_line", "end_line"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "trace_cross_repo_flow",
            "description": "在当前工作区的代码仓库中追踪同一符号，定位跨仓库流转的关键位置。",
            "parameters": {
                "type": "object",
                "properties": {
                    "symbol": {"type": "string"},
                    "max_repos": {"type": "integer"},
                    "max_hits_per_repo": {"type": "integer"},
                },
                "required": ["symbol"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_code_symbol",
            "description": "兜底全文符号检索（优先使用表血缘、调用图或符号定义定位）；优先输入英文类名、方法名、表名或错误码，禁止连续重复搜索中文报错原文。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "要搜索的符号名、函数名、类名或关键词"},
                    "repo_id": {"type": "integer", "description": "可选：限定搜索的目标仓库 ID"},
                    "max_results": {"type": "integer", "description": "可选：返回匹配条数上限"},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        },
    },
]


def _normalize_code_tool_args(tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """将历史别名参数对齐 MCP 真实签名，并为缺行号的 read_code_slice 补默认区间。"""
    args = dict(arguments)
    if "rel_path" not in args and "file_path" in args:
        args["rel_path"] = args.pop("file_path")
    elif "file_path" in args:
        args.pop("file_path")
    if "max_results" not in args and "limit" in args:
        args["max_results"] = args.pop("limit")
    elif "limit" in args:
        args.pop("limit")
    if tool_name == "read_code_slice":
        has_start = "start_line" in args
        has_end = "end_line" in args
        if not has_start and not has_end:
            args["start_line"] = 1
            args["end_line"] = 150
        elif has_start and not has_end:
            args["end_line"] = int(args["start_line"]) + 149
    return args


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
            if (
                tool.name not in READ_ONLY_TOOLS
                or tool.name in DATASOURCE_READ_TOOLS
                or tool.name in CODE_READ_TOOLS
            ):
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
        if tool_name in DATASOURCE_TOOLS:
            raise PermissionError("数据源工具需要通过受信任的数据源调用入口")
        if tool_name in CODE_TOOLS:
            raise PermissionError("代码工具需要通过受信任的代码工具调用入口")
        if not allow_write and tool_name not in READ_ONLY_TOOLS:
            raise PermissionError(
                f"工具 [{tool_name}] 不在只读排查白名单中，禁止在未经人工审批（HITL）的路径调用。"
            )
        if allow_write and tool_name not in (READ_ONLY_TOOLS | HIGH_RISK_WRITE_TOOLS):
            raise PermissionError(f"工具 [{tool_name}] 不在允许执行的工具白名单中。")

        effective_args = dict(arguments)
        if allow_write and tool_name in HIGH_RISK_WRITE_TOOLS and self.internal_token:
            effective_args["approval_token"] = self.internal_token

        return await self._call_tool(tool_name, effective_args, self._get_http_client())

    def _resolve_internal_token(self) -> str:
        token = self.internal_token.strip()
        if not token:
            token = hmac.digest(settings.database_url.encode(), b"wms-datasource-mcp", "sha256").hex()
        return token

    async def _call_trusted_tool(
        self, tool_name: str, arguments: dict[str, Any], *, timeout_seconds: float
    ) -> tuple[dict[str, Any], int]:
        token = self._resolve_internal_token()
        async with httpx.AsyncClient(
            trust_env=False,
            timeout=httpx.Timeout(timeout_seconds, connect=5.0),
            headers={"X-WMS-Datasource-Token": token},
            follow_redirects=False,
        ) as client:
            return await self._call_tool(tool_name, arguments, client)

    async def call_datasource_tool(self, tool_name: str, arguments: dict[str, Any]) -> tuple[dict[str, Any], int]:
        if tool_name not in DATASOURCE_TOOLS:
            raise PermissionError("工具不在数据源白名单内")
        return await self._call_trusted_tool(tool_name, arguments, timeout_seconds=45.0)

    async def call_code_tool(self, tool_name: str, arguments: dict[str, Any]) -> tuple[dict[str, Any], int]:
        if tool_name not in CODE_TOOLS:
            raise PermissionError("工具不在代码工具白名单内")
        timeout_seconds = 180.0 if tool_name in {"build_repo_code_graph", "index_workspace_repo"} else 30.0
        return await self._call_trusted_tool(
            tool_name,
            _normalize_code_tool_args(tool_name, arguments),
            timeout_seconds=timeout_seconds,
        )

    async def _call_tool(
        self, tool_name: str, arguments: dict[str, Any], http_client: httpx.AsyncClient,
    ) -> tuple[dict[str, Any], int]:
        started = perf_counter()
        async with streamable_http_client(
            self.mcp_url, http_client=http_client
        ) as (read_stream, write_stream, _):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                result = await session.call_tool(tool_name, arguments)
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
