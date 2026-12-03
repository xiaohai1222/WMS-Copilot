"""订单查询与归档下钻诊断工具（get_order_detail）。"""

from __future__ import annotations

from typing import Any

from wms_mcp.db import db


async def get_order_detail(order_no: str) -> dict[str, Any]:
    """查询跨境云仓订单全链路详情（热表 orders 优先，未命中自动下钻历史归档表 orders_archive）。

    返回内容包含：
    - 订单主状态、仓库作业子状态、推单渠道、拦截原因（audit_block_reason）
    - 所属租户状态与账户余额/信用额度
    - 店铺 SKU -> 仓内 SKU 映射详情与组合 SKU 拆分明细
    - 若订单因 SKU 未映射卡在待审核，自动附带该租户已有映射列表供参考
    - 若订单已完成超过 6 个月迁移至归档库，自动标识 is_archived=True 并说明
    """
    cleaned_order_no = order_no.strip()
    if not cleaned_order_no:
        return {
            "ok": False,
            "found": False,
            "error_code": "INVALID_ORDER_NO",
            "message": "order_no 不能为空",
        }

    # 1. 优先查近 6 个月热表 orders
    hot_sql = """
        SELECT
            o.order_no,
            o.external_order_no,
            o.tenant_code,
            t.tenant_name,
            t.status AS tenant_status,
            t.balance_cny AS tenant_balance_cny,
            t.credit_limit_cny AS tenant_credit_limit_cny,
            o.source_channel,
            o.warehouse_code,
            o.shop_platform,
            o.shop_sku,
            o.warehouse_sku,
            o.quantity,
            o.order_status,
            o.warehouse_task_status,
            o.carrier_code,
            o.tracking_no,
            o.packaging_code,
            o.need_mes_processing,
            o.mes_task_type,
            o.audit_block_reason,
            o.total_fee_cny,
            o.created_at,
            o.shipped_at,
            o.completed_at
        FROM orders o
        LEFT JOIN tenants t ON o.tenant_code = t.tenant_code
        WHERE o.order_no = %s OR o.external_order_no = %s
        LIMIT 1
    """
    order_row = await db.fetch_one(hot_sql, (cleaned_order_no, cleaned_order_no))

    if order_row is not None:
        # 查询对应 SKU 映射状态
        mapping_sql = """
            SELECT
                shop_platform,
                shop_sku,
                warehouse_sku,
                is_combo,
                combo_components,
                mapping_status,
                updated_at
            FROM sku_mappings
            WHERE tenant_code = %s
              AND shop_platform = %s
              AND shop_sku = %s
            LIMIT 1
        """
        sku_mapping = await db.fetch_one(
            mapping_sql,
            (
                order_row["tenant_code"],
                order_row["shop_platform"],
                order_row["shop_sku"],
            ),
        )

        # 若发生 SKU 未映射卡单，查询该租户名下已有映射作为排查参考
        tenant_reference_mappings: list[dict[str, Any]] = []
        if order_row["warehouse_sku"] is None or (
            sku_mapping and sku_mapping.get("mapping_status") != "MATCHED"
        ):
            ref_sql = """
                SELECT shop_platform, shop_sku, warehouse_sku, is_combo, mapping_status
                FROM sku_mappings
                WHERE tenant_code = %s AND mapping_status = 'MATCHED'
                ORDER BY updated_at DESC
                LIMIT 10
            """
            tenant_reference_mappings = await db.fetch_all(
                ref_sql, (order_row["tenant_code"],)
            )

        return {
            "ok": True,
            "found": True,
            "is_archived": False,
            "data_source": "orders",
            "order": order_row,
            "sku_mapping": sku_mapping,
            "tenant_matched_sku_references": tenant_reference_mappings,
        }

    # 2. 热表未命中，自动下钻历史归档表 orders_archive（已完成满 6 个月归档库）
    archive_sql = """
        SELECT
            a.order_no,
            a.external_order_no,
            a.tenant_code,
            t.tenant_name,
            a.source_channel,
            a.warehouse_code,
            a.shop_sku,
            a.warehouse_sku,
            a.quantity,
            a.order_status,
            a.carrier_code,
            a.tracking_no,
            a.total_fee_cny,
            a.created_at,
            a.completed_at,
            a.archived_at
        FROM orders_archive a
        LEFT JOIN tenants t ON a.tenant_code = t.tenant_code
        WHERE a.order_no = %s OR a.external_order_no = %s
        LIMIT 1
    """
    archive_row = await db.fetch_one(archive_sql, (cleaned_order_no, cleaned_order_no))

    if archive_row is not None:
        return {
            "ok": True,
            "found": True,
            "is_archived": True,
            "data_source": "orders_archive",
            "archive_notice": (
                "热表 orders 未检索到此单，已自动下钻历史归档表 orders_archive 命中。"
                "该订单已完成超过 6 个月并按定时归档策略迁移，因此业务后台默认热表查询不可见。"
            ),
            "order": archive_row,
            "sku_mapping": None,
            "tenant_matched_sku_references": [],
        }

    return {
        "ok": True,
        "found": False,
        "is_archived": False,
        "data_source": "none",
        "message": f"在热表 orders 与历史归档表 orders_archive 中均未找到订单 [{cleaned_order_no}]，请核对订单号是否正确。",
    }
