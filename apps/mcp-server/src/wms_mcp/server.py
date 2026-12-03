"""WMS-Copilot 跨境云仓业务 MCP Server 主入口（FastMCP + Streamable HTTP）。"""

from __future__ import annotations

import json
import logging
from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse

from wms_mcp.config import settings
from wms_mcp.db import db
from wms_mcp.tools.billing import get_billing_diff as _get_billing_diff
from wms_mcp.tools.inventory import get_inventory_ledger as _get_inventory_ledger
from wms_mcp.tools.logistics import (
    get_logistics_tracking as _get_logistics_tracking,
    trigger_track_resync as _trigger_track_resync,
)
from wms_mcp.tools.orders import get_order_detail as _get_order_detail
from wms_mcp.tools.tickets import (
    create_compensation_ticket as _create_compensation_ticket,
    list_related_tickets as _list_related_tickets,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("wms_mcp")


def create_mcp_server(
    host: str | None = None,
    port: int | None = None,
) -> FastMCP:
    """工厂函数：构建并注册所有跨境云仓 MCP Tools、Resources 与健康检查路由。"""
    mcp = FastMCP(
        name="wms-copilot-mcp",
        instructions=(
            "跨境云仓智能运维 Copilot 业务工具服务（WMS-Copilot）。"
            "提供订单热表/归档库查询、仓位与进销存快照诊断、账单计费核对、物流轨迹查询、关联工单检索，"
            "以及需经人工审批（HITL）后方可调用的赔付/调账工单创建工具。"
        ),
        host=host or settings.mcp_server_host,
        port=port or settings.mcp_server_port,
    )

    # ============================================================
    # 1. 只读健康检查端点（供 FastAPI 网关 /api/health 与运维探活）
    # ============================================================
    @mcp.custom_route("/health", methods=["GET"])
    async def health_check(_request: Request) -> JSONResponse:
        db_ok = await db.check_health()
        status_code = 200 if db_ok else 503
        return JSONResponse(
            {
                "status": "ok" if db_ok else "degraded",
                "service": "wms-copilot-mcp",
                "database": "connected" if db_ok else "disconnected",
            },
            status_code=status_code,
        )

    # ============================================================
    # 2. MCP Resource：暴露只读领域模型概览（供 Agent/IDE 了解系统语义）
    # ============================================================
    @mcp.resource(
        "wms://schema/overview",
        name="wms_domain_overview",
        description="跨境云仓核心状态机、账单费用类型、工单类型与归档策略概览",
        mime_type="application/json",
    )
    def get_domain_overview() -> str:
        overview = {
            "service": "wms-copilot-mcp",
            "order_status_flow": [
                "PENDING_AUDIT",
                "PENDING_DISPATCH",
                "PENDING_SHIP",
                "SHIPPING",
                "COMPLETED",
            ],
            "warehouse_task_substatus": [
                "ALLOCATING",
                "PICKING",
                "VERIFYING",
                "PACKING",
                "DONE",
            ],
            "archive_policy": "已完成超过 6 个月的订单定时从热表 orders 迁移至历史归档表 orders_archive",
            "billing_fee_types": ["HANDLING", "PACKAGING", "MES_PROCESS", "LAST_MILE"],
            "ticket_types": [
                "BILLING_ADJUST",
                "LOGISTICS_CLAIM",
                "INVENTORY_REPAIR",
                "SKU_MAPPING_FIX",
            ],
            "low_risk_async_tools": ["trigger_track_resync"],
            "hitl_write_tools": ["create_compensation_ticket"],
        }
        return json.dumps(overview, ensure_ascii=False, indent=2)

    # ============================================================
    # 3. 5 个只读业务排查 MCP Tools
    # ============================================================
    @mcp.tool(
        name="get_order_detail",
        description=(
            "查询跨境云仓订单详情（含履约状态、仓库子状态、租户余额、SKU映射与拦截原因）。"
            "若热表 orders 未命中，会自动下钻半年历史归档表 orders_archive。"
        ),
    )
    async def get_order_detail(
        order_no: Annotated[
            str,
            Field(description="系统订单号（如 CB202611200001）或外部平台单号"),
        ],
    ) -> dict[str, Any]:
        return await _get_order_detail(order_no=order_no)

    @mcp.tool(
        name="get_inventory_ledger",
        description=(
            "查询指定 SKU 在目标仓库的进销存理论库存、仓位占用快照偏差、组合 SKU 拆分明细，"
            "并诊断是否存在历史字段截断导致的快照数据损坏。"
        ),
    )
    async def get_inventory_ledger(
        sku: Annotated[
            str,
            Field(description="仓内 SKU（如 SKU-WH-9001）或店铺 SKU（如 EB-LED-LAMP-9001）"),
        ],
        warehouse_code: Annotated[
            str,
            Field(description="仓库编码，默认 SZ-A01"),
        ] = "SZ-A01",
        tenant_code: Annotated[
            str | None,
            Field(description="可选：租户编码过滤（如 TNT-NOVA）"),
        ] = None,
    ) -> dict[str, Any]:
        return await _get_inventory_ledger(
            sku=sku,
            warehouse_code=warehouse_code,
            tenant_code=tenant_code,
        )

    @mcp.tool(
        name="get_billing_diff",
        description=(
            "核对指定订单的费用账单快照与实扣明细，自动暴露包材费重复扣费、MES 贴标/换标加工费漏扣及尾程计费差额。"
        ),
    )
    async def get_billing_diff(
        order_no: Annotated[
            str,
            Field(description="订单号，例如 CB202611200002"),
        ],
    ) -> dict[str, Any]:
        return await _get_billing_diff(order_no=order_no)

    @mcp.tool(
        name="get_logistics_tracking",
        description=(
            "查询物流商交运与尾程轨迹明细、连续无扫描天数与申报价值，自动识别超期未上网或延误预警。"
        ),
    )
    async def get_logistics_tracking(
        tracking_no: Annotated[
            str | None,
            Field(description="物流运单号（如 YT263190088123456），可与 order_no 二选一"),
        ] = None,
        order_no: Annotated[
            str | None,
            Field(description="订单号（如 CB202611150003），可与 tracking_no 二选一"),
        ] = None,
    ) -> dict[str, Any]:
        return await _get_logistics_tracking(
            tracking_no=tracking_no,
            order_no=order_no,
        )

    @mcp.tool(
        name="list_related_tickets",
        description=(
            "查询订单或租户的历史关联运维/赔付/调账工单列表，用于在新建工单前核查防重。"
        ),
    )
    async def list_related_tickets(
        order_no: Annotated[
            str | None,
            Field(description="可选：按订单号筛选历史工单"),
        ] = None,
        tenant_code: Annotated[
            str | None,
            Field(description="可选：按租户编码筛选历史工单"),
        ] = None,
        limit: Annotated[
            int,
            Field(ge=1, le=100, description="返回条数上限，默认 20"),
        ] = 20,
    ) -> dict[str, Any]:
        return await _list_related_tickets(
            order_no=order_no,
            tenant_code=tenant_code,
            limit=limit,
        )

    # ============================================================
    # 4. 1 个高危写操作 MCP Tool（LangGraph HITL 人工审批后执行）
    # ============================================================
    @mcp.tool(
        name="create_compensation_ticket",
        description=(
            "[HIGH-RISK WRITE TOOL] 落库创建赔付/调账/快照补数/SKU补配工单。"
            "在编排层必须经过人工审批（Human-in-the-Loop）确认金额、原因与规则依据后才允许执行。"
        ),
    )
    async def create_compensation_ticket(
        order_no: Annotated[
            str | None,
            Field(description="关联订单号；如为非单笔订单的仓位快照补数工单可传 null，但必须传 tenant_code"),
        ],
        ticket_type: Annotated[
            str,
            Field(
                description="工单类型枚举：BILLING_ADJUST | LOGISTICS_CLAIM | INVENTORY_REPAIR | SKU_MAPPING_FIX"
            ),
        ],
        amount: Annotated[
            float,
            Field(ge=0.0, description="赔付或调账金额（人民币 CNY，>= 0）"),
        ],
        reason: Annotated[
            str,
            Field(min_length=5, description="工单原因与核查事实摘要"),
        ],
        rule_citation: Annotated[
            str,
            Field(min_length=2, description="命中的业务规则或赔付条款依据"),
        ],
        tenant_code: Annotated[
            str | None,
            Field(description="租户编码（传了有效 order_no 时可留空自动反查；无 order_no 时必填）"),
        ] = None,
        approved_by: Annotated[
            str,
            Field(description="人工审批确认人标识，默认 ops_reviewer"),
        ] = "ops_reviewer",
        thread_id: Annotated[
            str | None,
            Field(description="可选：关联的 LangGraph 会话 thread_id"),
        ] = None,
    ) -> dict[str, Any]:
        return await _create_compensation_ticket(
            order_no=order_no,
            ticket_type=ticket_type,
            amount=amount,
            reason=reason,
            rule_citation=rule_citation,
            tenant_code=tenant_code,
            approved_by=approved_by,
            thread_id=thread_id,
        )

    # ============================================================
    # 5. 1 个低风险异步运维触发 MCP Tool（轨迹补拉）
    # ============================================================
    @mcp.tool(
        name="trigger_track_resync",
        description=(
            "向承运商（云途/燕文/4PX）发起单票运单的异步轨迹补拉任务。"
            "适用于尾程轨迹停滞、疑似漏回调场景；已妥投运单会自动拦截防无效刷接口。"
        ),
    )
    async def trigger_track_resync(
        tracking_no: Annotated[
            str,
            Field(description="物流运单号（如 YT263190088123456）或关联订单号"),
        ],
        reason: Annotated[
            str,
            Field(description="触发补拉的运维原因说明"),
        ] = "运维排查发现轨迹停滞，发起物流商轨迹补拉",
    ) -> dict[str, Any]:
        return await _trigger_track_resync(
            tracking_no=tracking_no,
            reason=reason,
        )

    return mcp


mcp = create_mcp_server()


def main() -> None:
    """以 Streamable HTTP 模式独立启动 MCP Server。"""
    logger.info(
        "启动 WMS-Copilot MCP Server (Streamable HTTP) -> http://%s:%s/mcp",
        settings.mcp_server_host,
        settings.mcp_server_port,
    )
    try:
        mcp.run(transport="streamable-http")
    finally:
        db.close()


if __name__ == "__main__":
    main()
