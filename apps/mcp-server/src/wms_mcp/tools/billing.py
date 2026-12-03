"""订单计费账单与快照差异核对工具（get_billing_diff）。"""

from __future__ import annotations

from typing import Any

from wms_mcp.db import db


async def get_billing_diff(order_no: str) -> dict[str, Any]:
    """核对指定订单的应收/实收账单明细，定位包材费重复扣费、MES 加工费漏扣及尾程计费偏差。

    计算规则：
    - diff_amount_cny = charged_amount - expected_amount
    - 正数（OVERCHARGED）：多扣/重复扣费，应退还租户
    - 负数（UNDERCHARGED）：漏扣/少扣，需向租户补收
    - net_diff_cny > 0 表示净多扣应退还租户；< 0 表示净少扣需补收
    """
    cleaned_order_no = order_no.strip()
    if not cleaned_order_no:
        return {
            "ok": False,
            "found": False,
            "error_code": "INVALID_ORDER_NO",
            "message": "order_no 不能为空",
        }

    order_ctx = await db.fetch_one(
        """
        SELECT order_no, tenant_code, order_status, packaging_code,
               need_mes_processing, mes_task_type, total_fee_cny
        FROM orders
        WHERE order_no = %s
        LIMIT 1
        """,
        (cleaned_order_no,),
    )

    ledger_sql = """
        SELECT
            id,
            order_no,
            tenant_code,
            fee_type,
            expected_amount,
            charged_amount,
            charge_count,
            snapshot_meta,
            anomaly_flag,
            anomaly_note,
            created_at
        FROM billing_ledger
        WHERE order_no = %s
        ORDER BY id ASC
    """
    rows = await db.fetch_all(ledger_sql, (cleaned_order_no,))

    if not rows:
        return {
            "ok": True,
            "found": False,
            "order_no": cleaned_order_no,
            "order_context": order_ctx,
            "message": f"未查到订单 [{cleaned_order_no}] 的计费账单流水（订单可能尚未进入计费节点或已归档）。",
        }

    total_expected = 0.0
    total_charged = 0.0
    items: list[dict[str, Any]] = []
    anomalies: list[dict[str, Any]] = []

    for row in rows:
        expected = float(row["expected_amount"])
        charged = float(row["charged_amount"])
        diff = round(charged - expected, 2)
        total_expected = round(total_expected + expected, 2)
        total_charged = round(total_charged + charged, 2)

        if diff > 0:
            diff_direction = "OVERCHARGED"
        elif diff < 0:
            diff_direction = "UNDERCHARGED"
        else:
            diff_direction = "NORMAL"

        enriched = {
            **row,
            "diff_amount_cny": diff,
            "diff_direction": diff_direction,
        }
        items.append(enriched)
        if row.get("anomaly_flag") or diff != 0:
            anomalies.append(enriched)

    net_diff = round(total_charged - total_expected, 2)
    has_anomaly = len(anomalies) > 0

    if net_diff > 0:
        settlement_action = f"账单存在净多扣 {net_diff:.2f} 元，建议发起 BILLING_ADJUST 调账工单退还租户 {net_diff:.2f} 元。"
    elif net_diff < 0:
        settlement_action = f"账单存在净漏扣 {abs(net_diff):.2f} 元，建议发起 BILLING_ADJUST 调账工单补收 {abs(net_diff):.2f} 元。"
    elif has_anomaly:
        settlement_action = "多扣与漏扣金额相抵净差额为 0，但仍存在明细异常记录，建议发起账单冲正核对。"
    else:
        settlement_action = "该订单各项计费明细与预期完全一致，无资损或重复扣费异常。"

    return {
        "ok": True,
        "found": True,
        "order_no": cleaned_order_no,
        "tenant_code": rows[0]["tenant_code"],
        "order_context": order_ctx,
        "total_expected_cny": total_expected,
        "total_charged_cny": total_charged,
        "net_diff_cny": net_diff,
        "has_anomaly": has_anomaly,
        "anomaly_count": len(anomalies),
        "anomalies": anomalies,
        "items": items,
        "settlement_advice": settlement_action,
    }
