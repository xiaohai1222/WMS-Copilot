"""全链路订单/SKU 关键操作日志只读查询工具（get_operation_logs）。"""

from __future__ import annotations

from typing import Any

from wms_mcp.db import db


async def get_operation_logs(
    order_no: str | None = None,
    sku_code: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """按订单号或货号（SKU）查询跨境云仓全链路关键操作日志时间线（按时间升序）。

    约束：
    - 至少提供 order_no 或 sku_code 之一；
    - 同时提供两者时严格 AND 匹配防止串单；
    - 若仅传入外部平台单号，自动解析对应系统订单号再查日志。
    """
    cleaned_order = order_no.strip() if order_no else ""
    cleaned_sku = sku_code.strip() if sku_code else ""
    safe_limit = max(1, min(int(limit), 50))

    if not cleaned_order and not cleaned_sku:
        return {
            "ok": False,
            "found": False,
            "error_code": "MISSING_IDENTIFIER",
            "message": "order_no 与 sku_code 不能同时为空，请至少提供一个查询标识。",
        }
    if len(cleaned_order) > 40 or len(cleaned_sku) > 64:
        return {
            "ok": False,
            "found": False,
            "error_code": "INVALID_IDENTIFIER",
            "message": "order_no 或 sku_code 长度超出合法限制。",
        }

    # 若传入的是外部单号，先映射为系统订单号以便查全链路日志
    resolved_order = cleaned_order
    if cleaned_order:
        hit = await db.fetch_one(
            """
            SELECT order_no FROM orders WHERE order_no = %s OR external_order_no = %s
            UNION ALL
            SELECT order_no FROM orders_archive WHERE order_no = %s OR external_order_no = %s
            LIMIT 1
            """,
            (cleaned_order, cleaned_order, cleaned_order, cleaned_order),
        )
        if hit and hit.get("order_no"):
            resolved_order = str(hit["order_no"])

    conditions: list[str] = []
    params: list[Any] = []
    if resolved_order:
        conditions.append("order_no = %s")
        params.append(resolved_order)
    if cleaned_sku:
        # 若传了店铺 SKU，兼容同时匹配其映射的仓内 SKU
        sku_candidates = [cleaned_sku]
        map_row = await db.fetch_one(
            """
            SELECT warehouse_sku FROM sku_mappings
            WHERE shop_sku = %s AND warehouse_sku IS NOT NULL
            LIMIT 1
            """,
            (cleaned_sku,),
        )
        if map_row and map_row.get("warehouse_sku"):
            wh_sku = str(map_row["warehouse_sku"])
            if wh_sku not in sku_candidates:
                sku_candidates.append(wh_sku)
        conditions.append("sku_code = ANY(%s)")
        params.append(sku_candidates)

    where_clause = "WHERE " + " AND ".join(conditions)

    count_row = await db.fetch_one(
        f"SELECT COUNT(*) AS total_count FROM order_operation_logs {where_clause}",
        params,
    )
    rows = await db.fetch_all(
        f"""
        SELECT
            id,
            order_no,
            sku_code,
            action_title,
            content,
            operator,
            service_module,
            created_at
        FROM order_operation_logs
        {where_clause}
        ORDER BY created_at ASC, id ASC
        LIMIT %s
        """,
        [*params, safe_limit],
    )

    total_count = int(count_row["total_count"]) if count_row else 0
    if not rows:
        return {
            "ok": True,
            "found": False,
            "total_count": 0,
            "returned_count": 0,
            "query": {"order_no": resolved_order or None, "sku_code": cleaned_sku or None},
            "logs": [],
            "message": "未查到匹配的操作日志记录。",
        }

    return {
        "ok": True,
        "found": True,
        "total_count": total_count,
        "returned_count": len(rows),
        "query": {"order_no": resolved_order or None, "sku_code": cleaned_sku or None},
        "logs": rows,
    }
