"""关联工单查询（list_related_tickets）与高危工单创建写工具（create_compensation_ticket）。"""

from __future__ import annotations

import secrets
from datetime import datetime
from typing import Any

from pydantic import ValidationError

from wms_mcp.config import settings
from wms_mcp.db import db
from wms_mcp.schemas import CreateTicketRequest, TicketType


async def list_related_tickets(
    order_no: str | None = None,
    tenant_code: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """查询历史关联的赔付/调账/核销工单列表，防止重复建单引发二次资损。"""
    safe_limit = max(1, min(limit, 100))
    conditions: list[str] = []
    params: list[Any] = []

    if order_no and order_no.strip():
        conditions.append("order_no = %s")
        params.append(order_no.strip())
    if tenant_code and tenant_code.strip():
        conditions.append("tenant_code = %s")
        params.append(tenant_code.strip())

    where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    params.append(safe_limit)

    sql = f"""
        SELECT
            ticket_no,
            order_no,
            tenant_code,
            ticket_type,
            amount_cny,
            reason,
            rule_citation,
            status,
            approved_by,
            thread_id,
            created_at
        FROM compensation_tickets
        {where_clause}
        ORDER BY created_at DESC
        LIMIT %s
    """
    rows = await db.fetch_all(sql, params)
    open_tickets = [r for r in rows if r.get("status") in {"APPROVED", "PROCESSING"}]

    return {
        "ok": True,
        "total_count": len(rows),
        "has_open_ticket": len(open_tickets) > 0,
        "open_ticket_nos": [r["ticket_no"] for r in open_tickets],
        "tickets": rows,
    }


async def create_compensation_ticket(
    order_no: str | None,
    ticket_type: str,
    amount: float,
    reason: str,
    rule_citation: str,
    tenant_code: str | None = None,
    approved_by: str = "ops_reviewer",
    thread_id: str | None = None,
) -> dict[str, Any]:
    """[HIGH-RISK WRITE TOOL] 落库创建赔付/调账/快照补数/SKU补配工单。

    安全约定：
    - 本工具会直接写入数据库 compensation_tickets 表并影响财务/运维流程。
    - 在 LangGraph 编排层必须经由 Human-in-the-Loop（interrupt()）人工审批确认后方可调用。
    - 内置 Pydantic 强类型校验、金额安全上限防呆、以及同单同类型在途工单防重保护。
    """
    # 1. Pydantic 严格校验输入参数
    try:
        req = CreateTicketRequest(
            order_no=order_no.strip() if order_no and order_no.strip() else None,
            ticket_type=TicketType(ticket_type.strip().upper()),
            amount=amount,
            reason=reason.strip(),
            rule_citation=rule_citation.strip(),
            tenant_code=tenant_code.strip() if tenant_code and tenant_code.strip() else None,
            approved_by=approved_by.strip() if approved_by else "ops_reviewer",
            thread_id=thread_id.strip() if thread_id and thread_id.strip() else None,
        )
    except (ValidationError, ValueError) as exc:
        return {
            "ok": False,
            "error_code": "VALIDATION_ERROR",
            "message": f"工单参数校验失败: {exc}",
        }

    # 2. 单笔金额风控上限校验
    if req.amount > settings.max_ticket_amount_cny:
        return {
            "ok": False,
            "error_code": "AMOUNT_LIMIT_EXCEEDED",
            "message": (
                f"工单金额 {req.amount:.2f} 元超过系统安全上限 "
                f"{settings.max_ticket_amount_cny:.2f} 元，已拦截写入，请走线下财务特批。"
            ),
        }

    # 3. 解析并验证租户编码（优先从订单热表/归档表反查）
    resolved_tenant_code = req.tenant_code
    if req.order_no and not resolved_tenant_code:
        order_row = await db.fetch_one(
            """
            SELECT tenant_code FROM orders WHERE order_no = %s
            UNION ALL
            SELECT tenant_code FROM orders_archive WHERE order_no = %s
            LIMIT 1
            """,
            (req.order_no, req.order_no),
        )
        if order_row is not None:
            resolved_tenant_code = order_row["tenant_code"]

    if not resolved_tenant_code:
        return {
            "ok": False,
            "error_code": "TENANT_REQUIRED",
            "message": "无法从 order_no 自动识别租户，请显式传入有效的 tenant_code。",
        }

    tenant_exists = await db.fetch_one(
        "SELECT tenant_code, tenant_name FROM tenants WHERE tenant_code = %s LIMIT 1",
        (resolved_tenant_code,),
    )
    if tenant_exists is None:
        return {
            "ok": False,
            "error_code": "TENANT_NOT_FOUND",
            "message": f"租户编码 [{resolved_tenant_code}] 不存在，无法创建工单。",
        }

    # 4. 幂等/防重校验：同订单 + 同工单类型若已有活跃工单则拦截
    if req.order_no:
        dup_row = await db.fetch_one(
            """
            SELECT ticket_no, status, amount_cny, created_at
            FROM compensation_tickets
            WHERE order_no = %s
              AND ticket_type = %s
              AND status IN ('APPROVED', 'PROCESSING')
            LIMIT 1
            """,
            (req.order_no, req.ticket_type.value),
        )
        if dup_row is not None:
            return {
                "ok": False,
                "error_code": "DUPLICATE_OPEN_TICKET",
                "message": (
                    f"订单 [{req.order_no}] 已存在处理中的同类型工单 [{dup_row['ticket_no']}]，"
                    "已拦截重复建单。"
                ),
                "existing_ticket": dup_row,
            }

    # 5. 生成唯一工单号并落库
    ticket_no = f"TK{datetime.now().strftime('%Y%m%d')}{secrets.token_hex(3).upper()}"
    insert_sql = """
        INSERT INTO compensation_tickets (
            ticket_no,
            order_no,
            tenant_code,
            ticket_type,
            amount_cny,
            reason,
            rule_citation,
            status,
            approved_by,
            thread_id
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, 'APPROVED', %s, %s)
        RETURNING
            ticket_no,
            order_no,
            tenant_code,
            ticket_type,
            amount_cny,
            reason,
            rule_citation,
            status,
            approved_by,
            thread_id,
            created_at
    """
    created = await db.execute_returning(
        insert_sql,
        (
            ticket_no,
            req.order_no,
            resolved_tenant_code,
            req.ticket_type.value,
            round(req.amount, 2),
            req.reason,
            req.rule_citation,
            req.approved_by,
            req.thread_id,
        ),
    )

    return {
        "ok": True,
        "message": f"工单 [{ticket_no}] 已审批落库成功。",
        "ticket": created,
    }
