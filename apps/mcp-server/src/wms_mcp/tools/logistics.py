"""物流商轨迹与超期预警查询工具（get_logistics_tracking）。"""

from __future__ import annotations

import secrets
from datetime import datetime
from typing import Any

from wms_mcp.db import db

# 连续无新轨迹扫描达到该天数即触发超期预警
OVERDUE_SCAN_THRESHOLD_DAYS = 5


async def get_logistics_tracking(
    tracking_no: str | None = None,
    order_no: str | None = None,
) -> dict[str, Any]:
    """查询物流商交运与尾程轨迹明细，自动识别超期未上网、延误或疑似丢件节点。

    支持传入 tracking_no（运单号）或 order_no（订单号）任一字段查询。
    """
    cleaned_tracking = tracking_no.strip() if tracking_no else ""
    cleaned_order = order_no.strip() if order_no else ""

    if not cleaned_tracking and not cleaned_order:
        return {
            "ok": False,
            "found": False,
            "error_code": "MISSING_IDENTIFIER",
            "message": "tracking_no 与 order_no 不能同时为空，请至少提供一个查询标识。",
        }

    if cleaned_tracking and cleaned_order:
        sql = """
            SELECT *
            FROM logistics_tracks
            WHERE tracking_no = %s OR order_no = %s
            ORDER BY updated_at DESC
            LIMIT 1
        """
        row = await db.fetch_one(sql, (cleaned_tracking, cleaned_order))
    elif cleaned_tracking:
        # 兼容模型偶尔把订单号传到 tracking_no 参数的情况
        sql = """
            SELECT *
            FROM logistics_tracks
            WHERE tracking_no = %s OR order_no = %s
            ORDER BY updated_at DESC
            LIMIT 1
        """
        row = await db.fetch_one(sql, (cleaned_tracking, cleaned_tracking))
    else:
        sql = """
            SELECT *
            FROM logistics_tracks
            WHERE order_no = %s
            ORDER BY updated_at DESC
            LIMIT 1
        """
        row = await db.fetch_one(sql, (cleaned_order,))

    if row is None:
        return {
            "ok": True,
            "found": False,
            "query": {"tracking_no": cleaned_tracking or None, "order_no": cleaned_order or None},
            "message": "未找到对应的物流轨迹记录（订单可能尚未交运拉面单，或运单号有误）。",
        }

    days_without_scan = int(row.get("days_without_scan", 0))
    track_status = str(row.get("track_status", ""))
    is_overdue_alert = (
        days_without_scan >= OVERDUE_SCAN_THRESHOLD_DAYS
        or track_status in {"DELAYED", "LOST"}
    )

    if is_overdue_alert:
        alert_reason = (
            f"运单 [{row['tracking_no']}]（{row['service_channel']}）状态为 {track_status}，"
            f"已连续 {days_without_scan} 天无新轨迹扫描（超过 {OVERDUE_SCAN_THRESHOLD_DAYS} 天预警阈值），"
            f"申报价值 ${row['declared_value_usd']} USD，建议核查对应物流商超期/丢件赔付规则。"
        )
    else:
        alert_reason = (
            f"运单 [{row['tracking_no']}] 当前状态 {track_status}，"
            f"连续无扫描天数 {days_without_scan} 天，轨迹正常。"
        )

    return {
        "ok": True,
        "found": True,
        "is_overdue_alert": is_overdue_alert,
        "overdue_threshold_days": OVERDUE_SCAN_THRESHOLD_DAYS,
        "alert_summary": alert_reason,
        "tracking": row,
    }


async def trigger_track_resync(
    tracking_no: str,
    reason: str = "运维排查发现轨迹停滞，发起物流商轨迹补拉",
) -> dict[str, Any]:
    """触发向承运商（如云途/燕文/4PX）异步补拉最新物流轨迹的任务。

    内置防呆逻辑：
    - 运单不存在时返回 TRACKING_NOT_FOUND
    - 已妥投（DELIVERED）的运单拒绝无效重拉，避免浪费第三方物流商 API 配额
    """
    cleaned = tracking_no.strip()
    if not cleaned:
        return {
            "ok": False,
            "error_code": "INVALID_TRACKING_NO",
            "message": "tracking_no 不能为空",
        }

    row = await db.fetch_one(
        """
        SELECT order_no, tracking_no, carrier_code, service_channel,
               track_status, days_without_scan, last_event_time
        FROM logistics_tracks
        WHERE tracking_no = %s OR order_no = %s
        ORDER BY updated_at DESC
        LIMIT 1
        """,
        (cleaned, cleaned),
    )

    if row is None:
        return {
            "ok": False,
            "error_code": "TRACKING_NOT_FOUND",
            "message": f"未找到运单/订单 [{cleaned}] 对应的物流轨迹记录，无法发起补拉。",
        }

    if row.get("track_status") == "DELIVERED":
        return {
            "ok": False,
            "error_code": "ALREADY_DELIVERED",
            "message": f"运单 [{row['tracking_no']}] 已妥投签收（DELIVERED），无需重复触发物流商轨迹补拉。",
            "tracking_no": row["tracking_no"],
            "order_no": row["order_no"],
        }

    job_id = f"RESYNC-{datetime.now().strftime('%Y%m%d')}-{secrets.token_hex(3).upper()}"
    return {
        "ok": True,
        "resync_job_id": job_id,
        "status": "QUEUED",
        "tracking_no": row["tracking_no"],
        "order_no": row["order_no"],
        "carrier_code": row["carrier_code"],
        "service_channel": row["service_channel"],
        "current_track_status": row["track_status"],
        "days_without_scan": row["days_without_scan"],
        "reason": reason.strip() if reason else "轨迹补拉",
        "estimated_sync_seconds": 30,
        "message": (
            f"已向承运商 [{row['carrier_code']}] 提交异步轨迹补拉任务 [{job_id}]，"
            "预计 30 秒内完成最新节点回调；若补拉后仍无上网记录，建议进入超期赔付审核流程。"
        ),
    }
