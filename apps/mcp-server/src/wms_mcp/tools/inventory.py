"""仓位与进销存快照偏差诊断工具（get_inventory_ledger）。"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from wms_mcp.db import db

_VOL_QUANT = Decimal("0.001")
_VOL_ZERO = Decimal("0.000")


def _to_vol(val: Any) -> Decimal:
    if isinstance(val, Decimal):
        return val.quantize(_VOL_QUANT)
    return Decimal(str(val)).quantize(_VOL_QUANT)


async def get_inventory_ledger(
    sku: str,
    warehouse_code: str = "SZ-A01",
    tenant_code: str | None = None,
) -> dict[str, Any]:
    """查询指定 SKU 在目标仓库的进销存理论库存、每日快照记录、仓位占用偏差与组合 SKU 结构。

    严格区分：
    - 映射命中 vs 快照命中（has_mappings / has_snapshots）
    - 历史字段截断损坏（has_truncation_corruption）vs 非截断库存/仓位差异（has_discrepancy）
    绝不将“有差额但未标记 [TRUNCATED]”误判为库存一致。
    """
    cleaned_sku = sku.strip()
    cleaned_wh = warehouse_code.strip()
    cleaned_tenant = tenant_code.strip() if tenant_code and tenant_code.strip() else None

    if not cleaned_sku or len(cleaned_sku) > 64:
        return {
            "ok": False,
            "found": False,
            "error_code": "INVALID_SKU",
            "message": "sku 不能为空且长度不得超过 64 个字符",
        }
    if not cleaned_wh or len(cleaned_wh) > 24:
        return {
            "ok": False,
            "found": False,
            "error_code": "INVALID_WAREHOUSE_CODE",
            "message": "warehouse_code 不能为空且长度不得超过 24 个字符",
        }

    # 1. 解析 SKU 映射关系（支持租户隔离过滤，限制最大返回条数）
    map_params: list[Any] = [cleaned_sku, cleaned_sku]
    map_tenant_clause = ""
    if cleaned_tenant:
        map_tenant_clause = " AND tenant_code = %s"
        map_params.append(cleaned_tenant)

    mapping_sql = f"""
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
          {map_tenant_clause}
        ORDER BY mapping_status = 'MATCHED' DESC, updated_at DESC
        LIMIT 50
    """
    mappings = await db.fetch_all(mapping_sql, map_params)

    resolved_warehouse_sku = cleaned_sku
    for m in mappings:
        if m.get("warehouse_sku"):
            resolved_warehouse_sku = m["warehouse_sku"]
            break

    # 2. 查询仓位与进销存每日快照表（保留原生 Decimal 精准计算体积差）
    snap_params: list[Any] = [resolved_warehouse_sku, cleaned_wh]
    snap_tenant_clause = ""
    if cleaned_tenant:
        snap_tenant_clause = " AND tenant_code = %s"
        snap_params.append(cleaned_tenant)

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
          {snap_tenant_clause}
        ORDER BY snapshot_date DESC
        LIMIT 12
    """
    snapshots = await db.fetch_all(snapshot_sql, snap_params, preserve_decimal=True)

    enriched_snapshots: list[dict[str, Any]] = []
    corrupted_count = 0
    discrepancy_count = 0
    for row in snapshots:
        stock_diff = int(row["ledger_stock_qty"]) - int(row["snapshot_stock_qty"])
        expected_vol = _to_vol(row["expected_volume_cbm"])
        bin_vol = _to_vol(row["bin_volume_cbm"])
        volume_diff = (expected_vol - bin_vol).quantize(_VOL_QUANT)
        has_row_diff = stock_diff != 0 or volume_diff != _VOL_ZERO

        if row.get("is_truncated_corrupted"):
            corrupted_count += 1
        if has_row_diff:
            discrepancy_count += 1

        enriched_snapshots.append(
            {
                **row,
                "bin_volume_cbm": float(bin_vol),
                "expected_volume_cbm": float(expected_vol),
                "stock_diff_qty": stock_diff,
                "volume_diff_cbm": float(volume_diff),
                "volume_diff_cbm_str": f"{volume_diff:.3f}",
                "has_discrepancy": has_row_diff,
            }
        )

    is_combo = any(bool(m.get("is_combo")) for m in mappings)
    combo_components = next(
        (m.get("combo_components") for m in mappings if m.get("is_combo")),
        [],
    )

    has_mappings = len(mappings) > 0
    has_snapshots = len(enriched_snapshots) > 0

    if not has_snapshots and not has_mappings:
        return {
            "ok": True,
            "found": False,
            "has_mappings": False,
            "has_snapshots": False,
            "has_discrepancy": False,
            "has_truncation_corruption": False,
            "query": {"sku": cleaned_sku, "warehouse_code": cleaned_wh, "tenant_code": cleaned_tenant},
            "message": f"未找到 SKU [{cleaned_sku}] 在仓库 [{cleaned_wh}] 的库存快照或映射记录。",
        }

    latest = enriched_snapshots[0] if enriched_snapshots else None
    has_truncation = corrupted_count > 0
    has_discrepancy = discrepancy_count > 0

    if has_truncation and latest is not None:
        diagnosis_summary = (
            f"检测到 {corrupted_count} 期仓位/库存快照存在历史字段截断损坏（is_truncated_corrupted=True）。"
            f"最新一期（{latest['snapshot_date']}）理论流水库存 {latest['ledger_stock_qty']} 件，"
            f"快照仅记录 {latest['snapshot_stock_qty']} 件（差额 {latest['stock_diff_qty']} 件）；"
            f"仓位体积差额 {latest['volume_diff_cbm_str']} CBM，建议按仓位增长拟合规则发起快照补数核销工单。"
        )
    elif has_discrepancy and latest is not None:
        diagnosis_summary = (
            f"未检测到历史字段截断标记，但发现 {discrepancy_count} 期快照存在非截断类库存/仓位差异。"
            f"最新一期（{latest['snapshot_date']}）理论流水库存 {latest['ledger_stock_qty']} 件，"
            f"快照记录 {latest['snapshot_stock_qty']} 件（差额 {latest['stock_diff_qty']} 件，"
            f"仓位体积差额 {latest['volume_diff_cbm_str']} CBM），请人工盘点或核查漏记出入库流水。"
        )
    elif latest is not None:
        diagnosis_summary = (
            f"最新一期（{latest['snapshot_date']}）理论库存与快照完全一致，无截断损坏或仓位偏差。"
        )
    else:
        diagnosis_summary = "已匹配到 SKU 映射信息，但该仓库暂无历史库存快照记录（has_snapshots=False）。"

    return {
        "ok": True,
        "found": True,
        "has_mappings": has_mappings,
        "has_snapshots": has_snapshots,
        "query_sku": cleaned_sku,
        "resolved_warehouse_sku": resolved_warehouse_sku,
        "warehouse_code": cleaned_wh,
        "is_combo_sku": is_combo,
        "combo_components": combo_components,
        "sku_mappings": mappings,
        "snapshot_count": len(enriched_snapshots),
        "has_discrepancy": has_discrepancy,
        "discrepancy_snapshot_count": discrepancy_count,
        "has_truncation_corruption": has_truncation,
        "corrupted_snapshot_count": corrupted_count,
        "latest_snapshot": latest,
        "snapshots": enriched_snapshots,
        "diagnosis_summary": diagnosis_summary,
    }
