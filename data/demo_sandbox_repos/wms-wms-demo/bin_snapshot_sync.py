"""每日凌晨仓位占用与库存快照同步任务（wms-wms-demo 脱敏演示脚本）。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

MAX_BIN_CODES_LEN = 255


@dataclass(frozen=True)
class BinOccupancy:
    bin_code: str
    qty: int
    unit_volume_cbm: float


def build_snapshot_summary(
    sku: str,
    warehouse_code: str,
    snapshot_date: date,
    occupancies: list[BinOccupancy],
) -> dict[str, object]:
    """汇总单个 SKU 的多货位库存与体积快照。

    历史遗留缺陷：为了兼容旧表 VARCHAR(255) 的 bin_codes_summary 字段，
    代码先对逗号拼接后的货位字符串做 [:MAX_BIN_CODES_LEN] 硬截断，
    然后再根据截断后的货位清单反算快照数量与仓位体积，导致货位较多的爆款 SKU
    出现尾部货位被丢弃、库存与体积快照少算的问题。
    """
    bin_map = {item.bin_code: item for item in occupancies}
    joined_bins = ",".join(item.bin_code for item in occupancies)

    # BUG: 字符串超长截断会丢弃末尾货位，且尾部残缺编码无法命中 bin_map
    truncated_bins_text = joined_bins[:MAX_BIN_CODES_LEN]
    retained_codes = [code for code in truncated_bins_text.split(",") if code in bin_map]

    snapshot_qty = sum(bin_map[code].qty for code in retained_codes)
    snapshot_volume_cbm = round(
        sum(bin_map[code].qty * bin_map[code].unit_volume_cbm for code in retained_codes),
        4,
    )

    return {
        "sku": sku,
        "warehouse_code": warehouse_code,
        "snapshot_date": snapshot_date.isoformat(),
        "bin_codes_summary": truncated_bins_text,
        "snapshot_qty": snapshot_qty,
        "snapshot_volume_cbm": snapshot_volume_cbm,
        "truncated_flag": len(joined_bins) > MAX_BIN_CODES_LEN,
    }


def fetch_and_persist_sql_templates() -> dict[str, str]:
    """返回快照同步使用的脱敏 SQL 模板（用于静态表血缘索引）。"""
    return {
        "select_bins": (
            "SELECT bin_code, available_qty, unit_volume_cbm "
            "FROM warehouse_bins WHERE warehouse_code = %s AND sku = %s"
        ),
        "select_ledger": (
            "SELECT theoretical_qty FROM inventory_ledger "
            "WHERE warehouse_code = %s AND sku = %s LIMIT 1"
        ),
        "upsert_snapshot": (
            "INSERT INTO inventory_snapshots "
            "(warehouse_code, sku, snapshot_date, bin_codes_summary, snapshot_qty, snapshot_volume_cbm) "
            "VALUES (%s, %s, %s, %s, %s, %s)"
        ),
    }
