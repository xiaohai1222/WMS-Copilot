"""仓位与进销存快照偏差诊断工具（get_inventory_ledger）。"""

from __future__ import annotations

from typing import Any

from wms_mcp.db import db


async def get_inventory_ledger(
    sku: str,
    warehouse_code: str = "SZ-A01",
    tenant_code: str | None = None,
) -> dict[str, Any]:
    """查询指定 SKU 在目标仓库的进销存理论库存、每日快照记录、仓位占用偏差与组合 SKU 结构。

    支持直接传入仓内 SKU（如 SKU-WH-9001）或店铺 SKU（如 EB-LED-LAMP-9001），
    自动关联 sku_mappings 反查仓内 SKU 与组合拆分明细，并识别因历史字段截断导致的快照损坏。
    """
    cleaned_sku = sku.strip()
    cleaned_wh = warehouse_code.strip()
    if not cleaned_sku:
        return {
            "ok": False,
            "found": False,
            "error_code": "INVALID_SKU",
            "message": "sku 不能为空",
        }

    # 1. 解析 SKU 映射关系（兼容直接传 warehouse_sku 或 shop_sku）
    mapping_sql = """
        SELECT
            tenant_code,
            shop_platform,
            shop_sku,
            warehouse_sku,
            is_combo,
            combo_components,
            mapping_status
        FROM sku_mappings
        WHERE (warehouse_sku = %s OR shop_sku = %s)
        ORDER BY mapping_status = 'MATCHED' DESC, updated_at DESC
    """
    mappings = await db.fetch_all(mapping_sql, (cleaned_sku, cleaned_sku))

    resolved_warehouse_sku = cleaned_sku
    for m in mappings:
        if m.get("warehouse_sku"):
            resolved_warehouse_sku = m["warehouse_sku"]
            break

    # 2. 查询仓位与进销存每日快照表
    params: list[Any] = [resolved_warehouse_sku, cleaned_wh]
    tenant_filter = ""
    if tenant_code and tenant_code.strip():
        tenant_filter = " AND tenant_code = %s"
        params.append(tenant_code.strip())

    snapshot_sql = f"""
        SELECT
            snapshot_date,
            tenant_code,
            warehouse_code,
            warehouse_sku,
            ledger_stock_qty,
            snapshot_stock_qty,
            bin_volume_cbm,
            expected_volume_cbm,
            raw_bin_detail,
            is_truncated_corrupted,
            note
        FROM inventory_snapshots
        WHERE warehouse_sku = %s
          AND warehouse_code = %s
          {tenant_filter}
        ORDER BY snapshot_date DESC
        LIMIT 12
    """
    snapshots = await db.fetch_all(snapshot_sql, params)

    enriched_snapshots: list[dict[str, Any]] = []
    corrupted_count = 0
    for row in snapshots:
        stock_diff = int(row["ledger_stock_qty"]) - int(row["snapshot_stock_qty"])
        volume_diff = round(
            float(row["expected_volume_cbm"]) - float(row["bin_volume_cbm"]), 3
        )
        if row.get("is_truncated_corrupted"):
            corrupted_count += 1
        enriched_snapshots.append(
            {
                **row,
                "stock_diff_qty": stock_diff,
                "volume_diff_cbm": volume_diff,
            }
        )

    is_combo = any(bool(m.get("is_combo")) for m in mappings)
    combo_components = next(
        (m.get("combo_components") for m in mappings if m.get("is_combo")),
        [],
    )

    if not enriched_snapshots and not mappings:
        return {
            "ok": True,
            "found": False,
            "query": {"sku": cleaned_sku, "warehouse_code": cleaned_wh},
            "message": f"未找到 SKU [{cleaned_sku}] 在仓库 [{cleaned_wh}] 的库存快照或映射记录。",
        }

    latest = enriched_snapshots[0] if enriched_snapshots else None
    has_truncation = corrupted_count > 0

    if has_truncation and latest is not None:
        diagnosis_summary = (
            f"检测到 {corrupted_count} 期仓位/库存快照存在历史字段截断损坏（is_truncated_corrupted=True）。"
            f"最新一期（{latest['snapshot_date']}）理论流水库存 {latest['ledger_stock_qty']} 件，"
            f"快照仅记录 {latest['snapshot_stock_qty']} 件（少算 {latest['stock_diff_qty']} 件）；"
            f"仓位体积少算 {latest['volume_diff_cbm']} CBM，建议按仓位增长拟合规则发起快照补数核销工单。"
        )
    elif latest is not None:
        diagnosis_summary = (
            f"最新一期（{latest['snapshot_date']}）理论库存与快照一致，无截断损坏异常。"
        )
    else:
        diagnosis_summary = "已匹配到 SKU 映射信息，但该仓库暂无历史库存快照记录。"

    return {
        "ok": True,
        "found": True,
        "query_sku": cleaned_sku,
        "resolved_warehouse_sku": resolved_warehouse_sku,
        "warehouse_code": cleaned_wh,
        "is_combo_sku": is_combo,
        "combo_components": combo_components,
        "sku_mappings": mappings,
        "snapshot_count": len(enriched_snapshots),
        "has_truncation_corruption": has_truncation,
        "corrupted_snapshot_count": corrupted_count,
        "latest_snapshot": latest,
        "snapshots": enriched_snapshots,
        "diagnosis_summary": diagnosis_summary,
    }
