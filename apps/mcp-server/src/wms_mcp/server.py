"""WMS-Copilot 跨境云仓业务 MCP Server 主入口（FastMCP + Streamable HTTP）。"""

from __future__ import annotations

import hmac
import json
import logging
from typing import Annotated, Any

from mcp.server.fastmcp import Context, FastMCP
from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse

from wms_mcp.config import settings
from wms_mcp.db import db
from wms_mcp.tools.billing import get_billing_diff as _get_billing_diff
from wms_mcp.tools.code_explorer import (
    index_workspace_repo as _index_workspace_repo,
    locate_symbol_definition as _locate_symbol_definition,
    read_code_slice as _read_code_slice,
    search_code_symbol as _search_code_symbol,
    trace_cross_repo_flow as _trace_cross_repo_flow,
)
from wms_mcp.tools.code_graph import (
    build_repo_code_graph as _build_repo_code_graph,
    query_call_graph as _query_call_graph,
    trace_table_code_lineage as _trace_table_code_lineage,
)
from wms_mcp.tools.inventory import get_inventory_ledger as _get_inventory_ledger
from wms_mcp.tools.logistics import (
    get_logistics_tracking as _get_logistics_tracking,
    trigger_track_resync as _trigger_track_resync,
)
from wms_mcp.tools.logs import get_operation_logs as _get_operation_logs
from wms_mcp.tools.orders import get_order_detail as _get_order_detail
from wms_mcp.tools.safe_db import (
    close_datasource_pools,
    export_datasource_catalog as _export_datasource_catalog,
    inspect_datasource_schema as _inspect_datasource_schema,
    safe_readonly_query as _safe_readonly_query,
    test_datasource_config_readonly as _test_datasource_config_readonly,
    test_datasource_readonly as _test_datasource_readonly,
)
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
            "并区分历史字段截断损坏与非截断库存差异。"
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
            "核对指定订单的费用账单快照与实扣明细（全程 Decimal 精确到分），"
            "自动暴露包材费重复扣费、MES 贴标/换标加工费漏扣及尾程计费差额。"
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
            "同时传入运单号与订单号时严格 AND 校验，防止串单。"
        ),
    )
    async def get_logistics_tracking(
        tracking_no: Annotated[
            str | None,
            Field(description="物流运单号（如 YT263190088123456），可与 order_no 二选一或同时传入"),
        ] = None,
        order_no: Annotated[
            str | None,
            Field(description="订单号（如 CB202611150003），可与 tracking_no 二选一或同时传入"),
        ] = None,
    ) -> dict[str, Any]:
        return await _get_logistics_tracking(
            tracking_no=tracking_no,
            order_no=order_no,
        )

    @mcp.tool(
        name="list_related_tickets",
        description=(
            "查询订单或租户的历史关联运维/赔付/调账工单列表，独立核验全局在途工单防重（不受分页限制）。"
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

    @mcp.tool(
        name="get_operation_logs",
        description=(
            "按需查询具体订单号或货号（SKU）在云仓各后台模块（wms-api/wms-exe/wms-run）的全链路关键操作日志时间线。"
            "适用于具体单据或货号异常排障佐证；纯流程/规则咨询无需调用。"
        ),
    )
    async def get_operation_logs(
        order_no: Annotated[
            str | None,
            Field(description="可选：系统订单号（如 CB202611200001）或外部平台单号"),
        ] = None,
        sku_code: Annotated[
            str | None,
            Field(description="可选：仓内货号（如 SKU-WH-9001）或店铺货号"),
        ] = None,
        limit: Annotated[
            int,
            Field(ge=1, le=50, description="返回日志条数上限，默认 20"),
        ] = 20,
    ) -> dict[str, Any]:
        return await _get_operation_logs(
            order_no=order_no,
            sku_code=sku_code,
            limit=limit,
        )

    @mcp.tool(
        name="create_compensation_ticket",
        description=(
            "[HIGH-RISK WRITE TOOL] 落库创建赔付/调账/快照补数/SKU补配工单。"
            "必须经由人工审批（HITL）确认金额、原因与规则依据后，由受信任网关携带幂等键与审批身份执行。"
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
            str | float | int,
            Field(description="赔付或调账金额（人民币 CNY，有限非负且最多 2 位小数）"),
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
            Field(description="租户编码（传了有效 order_no 时强制核验归属一致；无 order_no 时必填）"),
        ] = None,
        approved_by: Annotated[
            str,
            Field(description="可信人工审批确认人标识"),
        ] = "ops_reviewer",
        thread_id: Annotated[
            str | None,
            Field(description="可选：关联的 LangGraph 会话 thread_id"),
        ] = None,
        idempotency_key: Annotated[
            str | None,
            Field(description="可选：稳定幂等重试键，同键重试安全返回原工单"),
        ] = None,
        biz_dedup_key: Annotated[
            str | None,
            Field(description="可选：无订单工单的业务去重键"),
        ] = None,
        approval_token: Annotated[
            str | None,
            Field(description="可选：服务间内部可信审批凭证"),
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
            idempotency_key=idempotency_key,
            biz_dedup_key=biz_dedup_key,
            approval_token=approval_token,
        )

    @mcp.tool(
        name="trigger_track_resync",
        description=(
            "向承运商（云途/燕文/4PX）发起单票运单的模拟异步轨迹补拉任务。"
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

    def authorize_datasource_call(ctx: Context) -> None:
        request = ctx.request_context.request
        expected = settings.internal_auth_token.strip()
        if not expected and request and request.client and request.client.host in {"127.0.0.1", "::1"}:
            expected = hmac.digest(settings.database_url.encode(), b"wms-datasource-mcp", "sha256").hex()
        supplied = request.headers.get("x-wms-datasource-token", "") if request else ""
        if not expected or not hmac.compare_digest(supplied.encode(), expected.encode()):
            raise PermissionError("数据源工具需要内部服务授权")

    @mcp.tool(name="inspect_datasource_schema", description="读取已配置数据源的表和列结构")
    async def inspect_datasource_schema(
        workspace_id: int,
        datasource_id: int,
        ctx: Context,
        table_pattern: str | None = None,
    ) -> dict[str, Any]:
        authorize_datasource_call(ctx)
        return await _inspect_datasource_schema(
            workspace_id,
            datasource_id,
            table_pattern=table_pattern,
        )

    @mcp.tool(name="export_datasource_catalog", description="分页导出已配置数据源的逻辑表目录与代表表列摘要")
    async def export_datasource_catalog(
        workspace_id: int,
        datasource_id: int,
        ctx: Context,
        cursor: int = 0,
        page_size: int = 200,
    ) -> dict[str, Any]:
        authorize_datasource_call(ctx)
        return await _export_datasource_catalog(
            workspace_id,
            datasource_id,
            cursor=cursor,
            page_size=page_size,
        )

    @mcp.tool(description="在指定工作区的数据源上审核并执行限量只读查询，支持仅检查执行计划")
    async def safe_readonly_query(
        workspace_id: int, datasource_id: int, sql: str, ctx: Context,
        thread_id: str | None = None, dry_run: bool = False,
        actor_user_id: int | None = None, actor_username: str = "system",
        source: str = "mcp",
        scope_context: dict[str, Any] | None = None,
        turn_id: str | None = None,
    ) -> dict[str, Any]:
        authorize_datasource_call(ctx)
        return await _safe_readonly_query(
            workspace_id, datasource_id, sql, thread_id, dry_run, actor_user_id, actor_username, source,
            scope_context=scope_context,
            turn_id=turn_id,
        )

    @mcp.tool(description="检查数据源的连通性、可见表数量和账号只读权限")
    async def test_datasource_readonly(workspace_id: int, datasource_id: int, ctx: Context) -> dict[str, Any]:
        authorize_datasource_call(ctx)
        return await _test_datasource_readonly(workspace_id, datasource_id)

    @mcp.tool(description="按草稿连接配置临时探测连通性与只读权限，不读写已保存数据源")
    async def test_datasource_config_readonly(
        engine: str, dsn_ref: str, ctx: Context, timeout_ms: int = 3000,
    ) -> dict[str, Any]:
        authorize_datasource_call(ctx)
        return await _test_datasource_config_readonly(engine, dsn_ref, timeout_ms)

    @mcp.tool(description="在工作区已接入的代码沙箱仓库中检索符号或关键字")
    async def search_code_symbol(
        workspace_id: int,
        query: str,
        ctx: Context,
        repo_id: int | None = None,
        max_results: int = 15,
    ) -> dict[str, Any]:
        authorize_datasource_call(ctx)
        return await _search_code_symbol(
            workspace_id=workspace_id,
            query=query,
            repo_id=repo_id,
            max_results=max_results,
        )

    @mcp.tool(name="locate_symbol_definition", description="定位工作区代码中的符号定义及其上下文")
    async def locate_symbol_definition(
        workspace_id: int,
        symbol_name: str,
        ctx: Context,
        repo_id: int | None = None,
        max_definitions: int = 3,
        body_lines: int = 120,
    ) -> dict[str, Any]:
        authorize_datasource_call(ctx)
        if workspace_id < 1:
            return {"ok": False, "error_code": "INVALID_WORKSPACE_ID", "message": "工作区 ID 必须为正整数"}
        return await _locate_symbol_definition(
            workspace_id, symbol_name, repo_id, max_definitions, body_lines,
        )

    @mcp.tool(description="在沙箱边界内按行切片读取工作区代码文件（单次最多 80 行 / 4000 字符）")
    async def read_code_slice(
        workspace_id: int,
        repo_id: int,
        rel_path: str,
        start_line: int,
        end_line: int,
        ctx: Context,
    ) -> dict[str, Any]:
        authorize_datasource_call(ctx)
        return await _read_code_slice(
            workspace_id=workspace_id,
            repo_id=repo_id,
            rel_path=rel_path,
            start_line=start_line,
            end_line=end_line,
        )

    @mcp.tool(description="扫描工作区代码仓库摘要（文件数、语言分布、接口入口与表引用）并更新索引")
    async def index_workspace_repo(
        workspace_id: int,
        repo_id: int,
        ctx: Context,
    ) -> dict[str, Any]:
        authorize_datasource_call(ctx)
        return await _index_workspace_repo(workspace_id=workspace_id, repo_id=repo_id)

    @mcp.tool(name="trace_cross_repo_flow", description="按阶段汇总同一符号在工作区各仓库中的代码线索")
    async def trace_cross_repo_flow(
        workspace_id: int,
        symbol: str,
        ctx: Context,
        max_repos: int = 7,
        max_hits_per_repo: int = 8,
    ) -> dict[str, Any]:
        authorize_datasource_call(ctx)
        return await _trace_cross_repo_flow(workspace_id, symbol, max_repos, max_hits_per_repo)

    @mcp.tool(name="build_repo_code_graph", description="扫描工作区代码仓库源码并构建版本化 SQLite 代码图谱")
    async def build_repo_code_graph(
        workspace_id: int,
        repo_id: int,
        ctx: Context,
    ) -> dict[str, Any]:
        authorize_datasource_call(ctx)
        if workspace_id < 1:
            return {"ok": False, "error_code": "INVALID_WORKSPACE_ID", "message": "工作区 ID 必须为正整数"}
        return await _build_repo_code_graph(workspace_id=workspace_id, repo_id=repo_id)

    @mcp.tool(name="trace_table_code_lineage", description="沿表引用与调用边反向追踪指定数据表的读写代码血缘")
    async def trace_table_code_lineage(
        workspace_id: int,
        table_name: str,
        ctx: Context,
        rw_mode: str = "all",
        repo_id: int | None = None,
        max_depth: int = 3,
        max_paths: int = 15,
    ) -> dict[str, Any]:
        authorize_datasource_call(ctx)
        if workspace_id < 1:
            return {"ok": False, "error_code": "INVALID_WORKSPACE_ID", "message": "工作区 ID 必须为正整数"}
        return await _trace_table_code_lineage(
            workspace_id=workspace_id,
            table_name=table_name,
            rw_mode=rw_mode,
            repo_id=repo_id,
            max_depth=max_depth,
            max_paths=max_paths,
        )

    @mcp.tool(name="query_call_graph", description="查询代码图谱中指定符号的上下游调用链")
    async def query_call_graph(
        workspace_id: int,
        symbol_name: str,
        ctx: Context,
        direction: str = "both",
        repo_id: int | None = None,
        max_depth: int = 2,
        max_nodes: int = 30,
    ) -> dict[str, Any]:
        authorize_datasource_call(ctx)
        if workspace_id < 1:
            return {"ok": False, "error_code": "INVALID_WORKSPACE_ID", "message": "工作区 ID 必须为正整数"}
        return await _query_call_graph(
            workspace_id=workspace_id,
            symbol_name=symbol_name,
            direction=direction,
            repo_id=repo_id,
            max_depth=max_depth,
            max_nodes=max_nodes,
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
        close_datasource_pools()
        db.close()


if __name__ == "__main__":
    main()
