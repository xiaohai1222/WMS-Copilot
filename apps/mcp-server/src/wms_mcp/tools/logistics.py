"""物流商轨迹与超期预警查询工具（get_logistics_tracking）及轨迹补拉（trigger_track_resync）。"""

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

    规则（防 OR 串单）：
    - 同时传入 tracking_no 和 order_no 时，必须严格 AND 同时匹配同一条记录；
      若二者分别指向不同记录或互相矛盾，返回 IDENTIFIER_MISMATCH。
    - 仅传 tracking_no 或仅传 order_no 时按单标识查询。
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
    if len(cleaned_tracking) > 64 or len(cleaned_order) > 40:
        return {
            "ok": False,
            "found": False,
            "error_code": "INVALID_IDENTIFIER",
            "message": "tracking_no 或 order_no 长度超出合法限制。",
        }

    if cleaned_tracking and cleaned_order:
        # 严禁 OR 串单：必须同时匹配同一运单与订单
        row = await db.fetch_one(
            """
            SELECT *
            FROM logistics_tracks
            WHERE tracking_no = %s AND order_no = %s
            ORDER BY updated_at DESC
            LIMIT 1
            """,
            (cleaned_tracking, cleaned_order),
        )
        if row is None:
            # 核查是否因传入冲突标识导致未命中
            by_track = await db.fetch_one(
                "SELECT order_no, tracking_no FROM logistics_tracks WHERE tracking_no = %s LIMIT 1",
                (cleaned_tracking,),
            )
            by_order = await db.fetch_one(
                "SELECT order_no, tracking_no FROM logistics_tracks WHERE order_no = %s LIMIT 1",
                (cleaned_order,),
            )
            if by_track is not None or by_order is not None:
                return {
                    "ok": False,
                    "found": False,
                    "error_code": "IDENTIFIER_MISMATCH",
                    "message": (
                        f"传入的运单号 [{cleaned_tracking}] 与订单号 [{cleaned_order}] 不属于同一条物流记录，"
                        "已拦截防串单返回，请核对单号对应关系。"
                    ),
                    "query": {"tracking_no": cleaned_tracking, "order_no": cleaned_order},
                }
    elif cleaned_tracking:
        # 仅传 tracking_no 时，先精确查 tracking_no，未命中再容错兼容 order_no
        row = await db.fetch_one(
            """
            SELECT *
            FROM logistics_tracks
            WHERE tracking_no = %s
            ORDER BY updated_at DESC
            LIMIT 1
            """,
            (cleaned_tracking,),
        )
        if row is None:
            row = await db.fetch_one(
                """
                SELECT *
                FROM logistics_tracks
                WHERE order_no = %s
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (cleaned_tracking,),
            )
    else:
        row = await db.fetch_one(
            """
            SELECT *
            FROM logistics_tracks
            WHERE order_no = %s
            ORDER BY updated_at DESC
            LIMIT 1
            """,
            (cleaned_order,),
        )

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
    """触发向承运商（如云途/燕文/4PX）异步补拉最新物流轨迹的模拟任务。

    内置防呆逻辑：
    - 运单不存在时返回 TRACKING_NOT_FOUND
    - 已妥投（DELIVERED）的运单拒绝无效重拉，避免浪费第三方物流商 API 配额
    """
    cleaned = tracking_no.strip()
    if not cleaned or len(cleaned) > 64:
        return {
            "ok": False,
            "error_code": "INVALID_TRACKING_NO",
            "message": "tracking_no 不能为空且长度不得超过 64 个字符",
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
        "simulated": True,
        "resync_job_id": job_id,
        "status": "QUEUED",
        "tracking_no": row["tracking_no"],
        "order_no": row["order_no"],
        "carrier_code": row["carrier_code"],
        "service_channel": row["service_channel"],
        "current_track_status": row["track_status"],
        "days_without_scan": row["days_without_scan"],
        "reason": (reason.strip()[:300] if reason else "轨迹补拉"),
        "estimated_sync_seconds": 30,
        "message": (
            f"已向承运商 [{row['carrier_code']}] 提交模拟异步轨迹补拉任务 [{job_id}]，"
            "预计 30 秒内完成最新节点回调；若补拉后仍无上网记录，建议进入超期赔付审核流程。"
        ),
    }
