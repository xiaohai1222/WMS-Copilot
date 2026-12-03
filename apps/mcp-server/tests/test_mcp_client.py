"""端到端 MCP Client 联通与 6 大业务场景集成测试（基于官方 mcp.client.streamable_http）。"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


def _parse_tool_result(result: Any) -> dict[str, Any]:
    """解析 MCP call_tool 返回的文本内容为字典。"""
    assert not result.isError, f"MCP tool 返回错误标记: {result}"
    assert result.content, "MCP tool 返回内容为空"
    text = result.content[0].text
    return json.loads(text)


@pytest.mark.asyncio
async def test_health_endpoint(mcp_server_base_url: str) -> None:
    """验证 /health 探活与 PostgreSQL 数据库连通状态。"""
    async with httpx.AsyncClient() as client:
        resp = await client.get(f"{mcp_server_base_url}/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["database"] == "connected"


@pytest.mark.asyncio
async def test_mcp_discovery_tools_and_resources(mcp_server_base_url: str) -> None:
    """验证官方 MCP Client 能通过 Streamable HTTP 动态发现全部 6 个工具与领域 Resource。"""
    mcp_url = f"{mcp_server_base_url}/mcp"
    async with streamable_http_client(mcp_url) as (read_stream, write_stream, _):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()

            tools_resp = await session.list_tools()
            tool_names = {t.name for t in tools_resp.tools}
            expected_tools = {
                "get_order_detail",
                "get_inventory_ledger",
                "get_billing_diff",
                "get_logistics_tracking",
                "list_related_tickets",
                "create_compensation_ticket",
                "trigger_track_resync",
            }
            assert expected_tools.issubset(tool_names), (
                f"缺少预期工具: {expected_tools - tool_names}"
            )

            # 校验 Resource 可读
            resources_resp = await session.list_resources()
            uris = {str(r.uri) for r in resources_resp.resources}
            assert "wms://schema/overview" in uris

            res_content = await session.read_resource("wms://schema/overview")
            overview = json.loads(res_content.contents[0].text)
            assert "create_compensation_ticket" in overview["hitl_write_tools"]


@pytest.mark.asyncio
async def test_scenario_1_unmapped_sku_order(mcp_server_base_url: str) -> None:
    """场景 1：CB202611200001 - 店铺 SKU 未映射导致订单卡在待审核，返回阻断原因与租户参考映射。"""
    mcp_url = f"{mcp_server_base_url}/mcp"
    async with streamable_http_client(mcp_url) as (read_stream, write_stream, _):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            res = await session.call_tool(
                "get_order_detail", {"order_no": "CB202611200001"}
            )
            data = _parse_tool_result(res)

            assert data["ok"] is True
            assert data["found"] is True
            assert data["is_archived"] is False
            assert data["order"]["order_status"] == "PENDING_AUDIT"
            assert data["order"]["warehouse_sku"] is None
            assert "SKU_UNMAPPED" in data["order"]["audit_block_reason"]
            assert data["sku_mapping"]["mapping_status"] == "UNMAPPED"
            assert len(data["tenant_matched_sku_references"]) >= 1


@pytest.mark.asyncio
async def test_scenario_2_billing_diff_anomaly(mcp_server_base_url: str) -> None:
    """场景 2：CB202611200002 - 包材费重复扣 2 次 (+4.50) + MES 贴标加工费漏扣 (-3.00) -> 净多扣 1.50 元。"""
    mcp_url = f"{mcp_server_base_url}/mcp"
    async with streamable_http_client(mcp_url) as (read_stream, write_stream, _):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            res = await session.call_tool(
                "get_billing_diff", {"order_no": "CB202611200002"}
            )
            data = _parse_tool_result(res)

            assert data["ok"] is True
            assert data["found"] is True
            assert data["has_anomaly"] is True
            assert data["anomaly_count"] == 2
            assert data["net_diff_cny"] == 1.5
            fee_types = {item["fee_type"]: item for item in data["items"]}
            assert fee_types["PACKAGING"]["charge_count"] == 2
            assert fee_types["PACKAGING"]["diff_amount_cny"] == 4.5
            assert fee_types["MES_PROCESS"]["charged_amount"] == 0.0
            assert fee_types["MES_PROCESS"]["diff_amount_cny"] == -3.0


@pytest.mark.asyncio
async def test_scenario_3_logistics_overdue(mcp_server_base_url: str) -> None:
    """场景 3：CB202611150003 / YT263190088123456 - 云途专线连续 8 天无上网扫描，触发超期预警。"""
    mcp_url = f"{mcp_server_base_url}/mcp"
    async with streamable_http_client(mcp_url) as (read_stream, write_stream, _):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            res = await session.call_tool(
                "get_logistics_tracking", {"tracking_no": "YT263190088123456"}
            )
            data = _parse_tool_result(res)

            assert data["ok"] is True
            assert data["found"] is True
            assert data["is_overdue_alert"] is True
            assert data["tracking"]["days_without_scan"] == 8
            assert data["tracking"]["carrier_code"] == "YUNTU"
            assert data["tracking"]["declared_value_usd"] == 28.0


@pytest.mark.asyncio
async def test_scenario_4_inventory_truncation_corruption(
    mcp_server_base_url: str,
) -> None:
    """场景 4：SKU-WH-9001 / SZ-A01 - 识别历史字段截断导致连续 2 期仓位与库存快照少算。"""
    mcp_url = f"{mcp_server_base_url}/mcp"
    async with streamable_http_client(mcp_url) as (read_stream, write_stream, _):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            res = await session.call_tool(
                "get_inventory_ledger",
                {"sku": "SKU-WH-9001", "warehouse_code": "SZ-A01"},
            )
            data = _parse_tool_result(res)

            assert data["ok"] is True
            assert data["found"] is True
            assert data["has_truncation_corruption"] is True
            assert data["corrupted_snapshot_count"] == 2
            assert data["latest_snapshot"]["stock_diff_qty"] == 710
            assert data["latest_snapshot"]["volume_diff_cbm"] == 7.1


@pytest.mark.asyncio
async def test_scenario_5_archived_order_fallback(mcp_server_base_url: str) -> None:
    """场景 5：CB202603100088 - 热表查无此单时自动下钻半年历史归档表 orders_archive。"""
    mcp_url = f"{mcp_server_base_url}/mcp"
    async with streamable_http_client(mcp_url) as (read_stream, write_stream, _):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            res = await session.call_tool(
                "get_order_detail", {"order_no": "CB202603100088"}
            )
            data = _parse_tool_result(res)

            assert data["ok"] is True
            assert data["found"] is True
            assert data["is_archived"] is True
            assert data["data_source"] == "orders_archive"
            assert data["order"]["carrier_code"] == "4PX"


@pytest.mark.asyncio
async def test_scenario_6_normal_order_and_tickets(mcp_server_base_url: str) -> None:
    """场景 6：CB202611280006 - 正常已完成对照组，无账单异常、无超期预警，且能查到历史已关闭工单。"""
    mcp_url = f"{mcp_server_base_url}/mcp"
    async with streamable_http_client(mcp_url) as (read_stream, write_stream, _):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()

            billing = _parse_tool_result(
                await session.call_tool(
                    "get_billing_diff", {"order_no": "CB202611280006"}
                )
            )
            assert billing["has_anomaly"] is False
            assert billing["net_diff_cny"] == 0.0

            tickets = _parse_tool_result(
                await session.call_tool(
                    "list_related_tickets", {"order_no": "CB202611280006"}
                )
            )
            assert tickets["total_count"] >= 1
            assert tickets["has_open_ticket"] is False
            assert any(t["ticket_no"] == "TK202611100001" for t in tickets["tickets"])


@pytest.mark.asyncio
async def test_write_tool_create_ticket_and_dedup(
    mcp_server_base_url: str, cleanup_test_tickets: list[str]
) -> None:
    """高危写工具验证：正常落库 + 同订单同类型防重复建单 + 超上限风控拦截。"""
    mcp_url = f"{mcp_server_base_url}/mcp"
    async with streamable_http_client(mcp_url) as (read_stream, write_stream, _):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()

            # 1. 首次创建应成功落库，并自动反查 tenant_code = TNT-STAR
            created = _parse_tool_result(
                await session.call_tool(
                    "create_compensation_ticket",
                    {
                        "order_no": "CB202611200002",
                        "ticket_type": "BILLING_ADJUST",
                        "amount": 1.50,
                        "reason": "包材费重复扣 4.50 元且 MES 贴标费漏扣 3.00 元，净退还 1.50 元",
                        "rule_citation": "《云仓包材与MES加工费计费SOP》第3.2条",
                        "approved_by": "pytest_reviewer",
                        "thread_id": "test-thread-001",
                    },
                )
            )
            assert created["ok"] is True
            ticket_no = created["ticket"]["ticket_no"]
            cleanup_test_tickets.append(ticket_no)
            assert created["ticket"]["tenant_code"] == "TNT-STAR"
            assert created["ticket"]["amount_cny"] == 1.5

            # 2. 二次重复提交同单同类型工单应被防重拦截
            dup = _parse_tool_result(
                await session.call_tool(
                    "create_compensation_ticket",
                    {
                        "order_no": "CB202611200002",
                        "ticket_type": "BILLING_ADJUST",
                        "amount": 1.50,
                        "reason": "重复提交测试",
                        "rule_citation": "《云仓包材与MES加工费计费SOP》第3.2条",
                    },
                )
            )
            assert dup["ok"] is False
            assert dup["error_code"] == "DUPLICATE_OPEN_TICKET"

            # 3. 超过风控安全上限的大额工单应被拦截
            over_limit = _parse_tool_result(
                await session.call_tool(
                    "create_compensation_ticket",
                    {
                        "order_no": "CB202611150003",
                        "ticket_type": "LOGISTICS_CLAIM",
                        "amount": 99999.0,
                        "reason": "异常超大额赔付风控拦截测试",
                        "rule_citation": "《云途赔付规则》第1条",
                    },
                )
            )
            assert over_limit["ok"] is False
            assert over_limit["error_code"] == "AMOUNT_LIMIT_EXCEEDED"


@pytest.mark.asyncio
async def test_trigger_track_resync_tool(mcp_server_base_url: str) -> None:
    """低风险异步工具验证：超期运单成功排队补拉、已妥投运单防呆拦截、不存在运单报错。"""
    mcp_url = f"{mcp_server_base_url}/mcp"
    async with streamable_http_client(mcp_url) as (read_stream, write_stream, _):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()

            # 1. 云途超期延误运单 -> 成功生成异步补拉任务
            queued = _parse_tool_result(
                await session.call_tool(
                    "trigger_track_resync",
                    {"tracking_no": "YT263190088123456"},
                )
            )
            assert queued["ok"] is True
            assert queued["status"] == "QUEUED"
            assert queued["resync_job_id"].startswith("RESYNC-")
            assert queued["carrier_code"] == "YUNTU"

            # 2. 已妥投运单 -> 拦截防浪费第三方 API 配额
            delivered = _parse_tool_result(
                await session.call_tool(
                    "trigger_track_resync",
                    {"tracking_no": "YT263320099887766"},
                )
            )
            assert delivered["ok"] is False
            assert delivered["error_code"] == "ALREADY_DELIVERED"

            # 3. 不存在的运单 -> 规范返回错误
            missing = _parse_tool_result(
                await session.call_tool(
                    "trigger_track_resync",
                    {"tracking_no": "YT-NOT-EXIST-999"},
                )
            )
            assert missing["ok"] is False
            assert missing["error_code"] == "TRACKING_NOT_FOUND"
