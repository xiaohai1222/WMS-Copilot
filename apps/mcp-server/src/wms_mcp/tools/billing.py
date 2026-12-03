"""订单计费账单与快照差异核对工具（get_billing_diff，全程使用 Decimal 精准财务聚合）。"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from wms_mcp.db import db

_ZERO = Decimal("0.00")
_CENT = Decimal("0.01")


def _to_dec(val: Any) -> Decimal:
    if isinstance(val, Decimal):
        return val.quantize(_CENT)
    return Decimal(str(val)).quantize(_CENT)


async def get_billing_diff(order_no: str) -> dict[str, Any]:
    """核对指定订单的应收/实收账单明细，定位包材费重复扣费、MES 加工费漏扣及尾程计费偏差。

    计算规则（全程 Decimal 精确到分）：
    - diff_amount_cny = charged_amount - expected_amount
    - 正数（OVERCHARGED）：多扣/重复扣费，应退还租户
    - 负数（UNDERCHARGED）：漏扣/少扣，需向租户补收
    - net_diff_cny > 0 表示净多扣应退还租户；< 0 表示净少扣需补收
    """
    cleaned_order_no = order_no.strip()
    if not cleaned_order_no or len(cleaned_order_no) > 40:
        return {
            "ok": False,
            "found": False,
            "error_code": "INVALID_ORDER_NO",
            "message": "order_no 不能为空且长度不得超过 40 个字符",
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
        LIMIT 200
    """
    rows = await db.fetch_all(ledger_sql, (cleaned_order_no,), preserve_decimal=True)

    if not rows:
        return {
            "ok": True,
            "found": False,
            "order_no": cleaned_order_no,
            "order_context": order_ctx,
            "message": f"未查到订单 [{cleaned_order_no}] 的计费账单流水（订单可能尚未进入计费节点或已归档）。",
        }

    total_expected = _ZERO
    total_charged = _ZERO
    items: list[dict[str, Any]] = []
    anomalies: list[dict[str, Any]] = []

    for row in rows:
        expected = _to_dec(row["expected_amount"])
        charged = _to_dec(row["charged_amount"])
        diff = (charged - expected).quantize(_CENT)
        total_expected = (total_expected + expected).quantize(_CENT)
        total_charged = (total_charged + charged).quantize(_CENT)

        if diff > _ZERO:
            diff_direction = "OVERCHARGED"
        elif diff < _ZERO:
            diff_direction = "UNDERCHARGED"
        else:
            diff_direction = "NORMAL"

        enriched = {
            **row,
            "expected_amount": float(expected),
            "expected_amount_str": f"{expected:.2f}",
            "charged_amount": float(charged),
            "charged_amount_str": f"{charged:.2f}",
            "diff_amount_cny": float(diff),
            "diff_amount_cny_str": f"{diff:.2f}",
            "diff_direction": diff_direction,
        }
        items.append(enriched)
        if row.get("anomaly_flag") or diff != _ZERO:
            anomalies.append(enriched)

    net_diff = (total_charged - total_expected).quantize(_CENT)
    has_anomaly = len(anomalies) > 0

    if net_diff > _ZERO:
        settlement_action = (
            f"账单存在净多扣 {net_diff:.2f} 元，建议发起 BILLING_ADJUST 调账工单退还租户 {net_diff:.2f} 元。"
        )
    elif net_diff < _ZERO:
        settlement_action = (
            f"账单存在净漏扣 {abs(net_diff):.2f} 元，建议发起 BILLING_ADJUST 调账工单补收 {abs(net_diff):.2f} 元。"
        )
    elif has_anomaly:
        settlement_action = "多扣与漏扣金额相抵净差额为 0.00 元，但仍存在明细异常记录，建议发起账单冲正核对。"
    else:
        settlement_action = "该订单各项计费明细与预期完全一致，无资损或重复扣费异常。"

    return {
        "ok": True,
        "found": True,
        "order_no": cleaned_order_no,
        "tenant_code": rows[0]["tenant_code"],
        "order_context": order_ctx,
        "total_expected_cny": float(total_expected),
        "total_expected_cny_str": f"{total_expected:.2f}",
        "total_charged_cny": float(total_charged),
        "total_charged_cny_str": f"{total_charged:.2f}",
        "net_diff_cny": float(net_diff),
        "net_diff_cny_str": f"{net_diff:.2f}",
        "has_anomaly": has_anomaly,
        "anomaly_count": len(anomalies),
        "anomalies": anomalies,
        "items": items,
        "settlement_advice": settlement_action,
    }
