"""端到端 MCP Client 联通与 6 大业务场景集成测试（基于官方 mcp.client.streamable_http）。"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from wms_mcp.db import db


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
                "get_operation_logs",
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


@pytest.mark.asyncio
async def test_p1_concurrent_ticket_dedup_and_idempotency(
    mcp_server_base_url: str, cleanup_test_tickets: list[str]
) -> None:
    """P1-#2：数据库部分唯一索引并发防重 + idempotency_key 重试回放 + 无订单号 biz_dedup_key 防重。"""
    mcp_url = f"{mcp_server_base_url}/mcp"

    async def _submit_once(idx: int) -> dict[str, Any]:
        async with streamable_http_client(mcp_url) as (read_stream, write_stream, _):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                res = await session.call_tool(
                    "create_compensation_ticket",
                    {
                        "order_no": "CB202611200002",
                        "ticket_type": "BILLING_ADJUST",
                        "amount": "1.50",
                        "reason": f"并发防重压测 #{idx}",
                        "rule_citation": "《云仓包材与MES加工费计费SOP》第3.2条",
                        "idempotency_key": f"idem-concurrent-{idx}",
                    },
                )
                return _parse_tool_result(res)

    # 1. 5 个并发请求同时提交同单同类型，严格只能成功 1 笔，其余 4 笔被数据库唯一约束原子拦截
    results = await asyncio.gather(*[_submit_once(i) for i in range(5)])
    succeeded = [r for r in results if r.get("ok") is True]
    rejected = [r for r in results if r.get("error_code") == "DUPLICATE_OPEN_TICKET"]

    assert len(succeeded) == 1, f"并发建单应仅成功 1 笔，实际: {results}"
    assert len(rejected) == 4
    created_ticket_no = succeeded[0]["ticket"]["ticket_no"]
    winner_idem = succeeded[0]["ticket"]["idempotency_key"]
    cleanup_test_tickets.append(created_ticket_no)

    # 2. 使用同一 idempotency_key 再次重试应安全回放原工单
    async with streamable_http_client(mcp_url) as (read_stream, write_stream, _):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            replay = _parse_tool_result(
                await session.call_tool(
                    "create_compensation_ticket",
                    {
                        "order_no": "CB202611200002",
                        "ticket_type": "BILLING_ADJUST",
                        "amount": "1.50",
                        "reason": "网络超时后使用相同幂等键重试",
                        "rule_citation": "《云仓包材与MES加工费计费SOP》第3.2条",
                        "idempotency_key": winner_idem,
                    },
                )
            )
            assert replay["ok"] is True
            assert replay["idempotent_replay"] is True
            assert replay["ticket"]["ticket_no"] == created_ticket_no

            # 3. 非订单型工单（order_no=None）走 biz_dedup_key 同样防重
            inv1 = _parse_tool_result(
                await session.call_tool(
                    "create_compensation_ticket",
                    {
                        "order_no": None,
                        "tenant_code": "TNT-NOVA",
                        "ticket_type": "INVENTORY_REPAIR",
                        "amount": "0.00",
                        "reason": "SZ-A01 仓 SKU-WH-9001 历史截断快照补数核销",
                        "rule_citation": "《仓位占用与进销存每日快照偏差排查SOP》第3.1条",
                        "biz_dedup_key": "TNT-NOVA:SZ-A01:SKU-WH-9001:INVENTORY_REPAIR",
                    },
                )
            )
            assert inv1["ok"] is True
            cleanup_test_tickets.append(inv1["ticket"]["ticket_no"])

            inv2 = _parse_tool_result(
                await session.call_tool(
                    "create_compensation_ticket",
                    {
                        "order_no": None,
                        "tenant_code": "TNT-NOVA",
                        "ticket_type": "INVENTORY_REPAIR",
                        "amount": "0.00",
                        "reason": "重复提交同一快照补数工单",
                        "rule_citation": "《仓位占用与进销存每日快照偏差排查SOP》第3.1条",
                        "biz_dedup_key": "TNT-NOVA:SZ-A01:SKU-WH-9001:INVENTORY_REPAIR",
                    },
                )
            )
            assert inv2["ok"] is False
            assert inv2["error_code"] == "DUPLICATE_OPEN_TICKET"


@pytest.mark.asyncio
async def test_p2_logistics_no_or_mismatch_and_ticket_pagination(
    mcp_server_base_url: str, cleanup_test_tickets: list[str]
) -> None:
    """P2-#6：同时传冲突订单号与运单号不得 OR 串单；工单 has_open_ticket 不受 LIMIT 分页截断影响。"""
    mcp_url = f"{mcp_server_base_url}/mcp"
    async with streamable_http_client(mcp_url) as (read_stream, write_stream, _):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()

            # 1. 冲突单号（CB202611150003 对应 YT263190088123456，故意混传另一单的运单号）
            mismatch = _parse_tool_result(
                await session.call_tool(
                    "get_logistics_tracking",
                    {
                        "order_no": "CB202611150003",
                        "tracking_no": "YT263320099887766",
                    },
                )
            )
            assert mismatch["ok"] is False
            assert mismatch["error_code"] == "IDENTIFIER_MISMATCH"

            # 2. 跨页活跃工单：插入 1 条较早的 APPROVED 工单和 1 条较新的 CLOSED 工单，查 limit=1
            pool = db._get_pool()
            with pool.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO compensation_tickets (
                            ticket_no, order_no, tenant_code, ticket_type, amount_cny,
                            reason, rule_citation, status, approved_by, created_at
                        ) VALUES
                        ('TKTEST_OLD_OPEN', 'CB202611150003', 'TNT-STAR', 'LOGISTICS_CLAIM', 10.00,
                         '旧的活跃工单', '测试规则', 'APPROVED', 'ops_reviewer', NOW() - INTERVAL '2 days'),
                        ('TKTEST_NEW_CLOSED', 'CB202611150003', 'TNT-STAR', 'BILLING_ADJUST', 0.00,
                         '新的已关闭工单', '测试规则', 'CLOSED', 'ops_reviewer', NOW())
                        """
                    )
                conn.commit()
            cleanup_test_tickets.extend(["TKTEST_OLD_OPEN", "TKTEST_NEW_CLOSED"])

            paged = _parse_tool_result(
                await session.call_tool(
                    "list_related_tickets",
                    {"order_no": "CB202611150003", "limit": 1},
                )
            )
            assert paged["returned_count"] == 1
            assert paged["total_count"] >= 2
            assert paged["tickets"][0]["ticket_no"] == "TKTEST_NEW_CLOSED"
            assert paged["has_open_ticket"] is True
            assert "TKTEST_OLD_OPEN" in paged["open_ticket_nos"]


@pytest.mark.asyncio
async def test_p2_inventory_non_truncated_discrepancy_and_decimal_validation(
    mcp_server_base_url: str,
) -> None:
    """P2-#7 与 P2-#9：未标记截断但有库存差额不得误判一致；金额严格 Decimal 两位小数校验。"""
    pool = db._get_pool()
    with pool.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO inventory_snapshots (
                    snapshot_date, tenant_code, warehouse_code, warehouse_sku,
                    ledger_stock_qty, snapshot_stock_qty, bin_volume_cbm, expected_volume_cbm,
                    raw_bin_detail, is_truncated_corrupted, note
                ) VALUES (
                    '2026-11-29', 'TNT-STAR', 'SZ-A01', 'SKU-WH-TEST-DIFF',
                    500, 450, 4.500, 5.000, 'B01-01:450', FALSE, '模拟非截断差异测试'
                )
                ON CONFLICT (snapshot_date, tenant_code, warehouse_code, warehouse_sku) DO NOTHING
                """
            )
        conn.commit()

    mcp_url = f"{mcp_server_base_url}/mcp"
    try:
        async with streamable_http_client(mcp_url) as (read_stream, write_stream, _):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()

                # P2-#7：非截断差额不得报“一致”
                inv = _parse_tool_result(
                    await session.call_tool(
                        "get_inventory_ledger",
                        {"sku": "SKU-WH-TEST-DIFF", "warehouse_code": "SZ-A01"},
                    )
                )
                assert inv["has_snapshots"] is True
                assert inv["has_truncation_corruption"] is False
                assert inv["has_discrepancy"] is True
                assert "非截断" in inv["diagnosis_summary"]
                assert "完全一致" not in inv["diagnosis_summary"]

                # P2-#9：超过 2 位小数与 NaN 拦截 + 账单 Decimal 字符串精度校验
                bad_scale = _parse_tool_result(
                    await session.call_tool(
                        "create_compensation_ticket",
                        {
                            "order_no": "CB202611200002",
                            "ticket_type": "BILLING_ADJUST",
                            "amount": "1.234",
                            "reason": "三位小数精度拦截测试",
                            "rule_citation": "精度测试",
                        },
                    )
                )
                assert bad_scale["ok"] is False
                assert bad_scale["error_code"] == "VALIDATION_ERROR"

                bad_nan = _parse_tool_result(
                    await session.call_tool(
                        "create_compensation_ticket",
                        {
                            "order_no": "CB202611200002",
                            "ticket_type": "BILLING_ADJUST",
                            "amount": "NaN",
                            "reason": "非有限数字拦截测试",
                            "rule_citation": "精度测试",
                        },
                    )
                )
                assert bad_nan["ok"] is False
                assert bad_nan["error_code"] == "VALIDATION_ERROR"

                billing = _parse_tool_result(
                    await session.call_tool(
                        "get_billing_diff", {"order_no": "CB202611200002"}
                    )
                )
                assert billing["total_expected_cny_str"] == "57.10"
                assert billing["total_charged_cny_str"] == "58.60"
                assert billing["net_diff_cny_str"] == "1.50"
    finally:
        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM inventory_snapshots WHERE warehouse_sku = 'SKU-WH-TEST-DIFF'"
                )
            conn.commit()


@pytest.mark.asyncio
async def test_get_operation_logs_tool(mcp_server_base_url: str) -> None:
    """验证只读操作日志工具 get_operation_logs 按订单号、外部单号与 SKU 查询及空参拦截。"""
    mcp_url = f"{mcp_server_base_url}/mcp"
    async with streamable_http_client(mcp_url) as (read_stream, write_stream, _):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()

            # 1. 按系统订单号查场景 2 全链路日志（含 wms-api / wms-exe / wms-run）
            res_order = _parse_tool_result(
                await session.call_tool(
                    "get_operation_logs", {"order_no": "CB202611200002"}
                )
            )
            assert res_order["ok"] is True
            assert res_order["found"] is True
            assert res_order["total_count"] >= 4
            modules = {item["service_module"] for item in res_order["logs"]}
            assert {"wms-api", "wms-exe", "wms-run"}.issubset(modules)

            # 2. 按外部单号查场景 1 日志（自动映射系统订单号）
            res_ext = _parse_tool_result(
                await session.call_tool(
                    "get_operation_logs", {"order_no": "TT-20261120-88412"}
                )
            )
            assert res_ext["found"] is True
            assert res_ext["logs"][0]["order_no"] == "CB202611200001"

            # 3. 按仓内 SKU 查场景 4 快照截断日志
            res_sku = _parse_tool_result(
                await session.call_tool(
                    "get_operation_logs", {"sku_code": "SKU-WH-9001"}
                )
            )
            assert res_sku["found"] is True
            assert res_sku["total_count"] >= 3

            # 4. 两个标识均为空 -> 拦截报错
            bad = _parse_tool_result(
                await session.call_tool("get_operation_logs", {})
            )
            assert bad["ok"] is False
            assert bad["error_code"] == "MISSING_IDENTIFIER"
