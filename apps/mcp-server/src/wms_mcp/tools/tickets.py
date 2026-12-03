"""关联工单查询（list_related_tickets）与高危工单创建写工具（create_compensation_ticket）。

已落实 Phase 1 审查关键加固：
- P1-#1：支持服务间可信审批凭证（MCP_INTERNAL_AUTH_TOKEN）校验
- P1-#2：数据库级部分唯一索引原子防重 + idempotency_key 幂等重试 + 无订单 biz_dedup_key 防重
- P2-#6：独立 EXISTS / COUNT(*) 查询全局活跃工单，不受 LIMIT 分页影响
- P2-#9：金额校验与落库全程采用有限两位 Decimal
"""

from __future__ import annotations

import hmac
import secrets
from datetime import datetime
from decimal import Decimal
from typing import Any

from psycopg.errors import UniqueViolation
from pydantic import ValidationError

from wms_mcp.config import settings
from wms_mcp.db import db
from wms_mcp.schemas import CreateTicketRequest, TicketType

_TICKET_RETURNING_COLS = """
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
    idempotency_key,
    biz_dedup_key,
    created_at
"""


async def list_related_tickets(
    order_no: str | None = None,
    tenant_code: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """查询历史关联的赔付/调账/核销工单列表。

    使用独立 COUNT(*) 与 EXISTS 查询全局活跃工单状态，确保分页截断不会漏报活跃工单。
    """
    safe_limit = max(1, min(int(limit), 100))
    conditions: list[str] = []
    filter_params: list[Any] = []

    if order_no and order_no.strip():
        conditions.append("order_no = %s")
        filter_params.append(order_no.strip())
    if tenant_code and tenant_code.strip():
        conditions.append("tenant_code = %s")
        filter_params.append(tenant_code.strip())

    where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    open_where = (
        f"{where_clause} AND status IN ('APPROVED', 'PROCESSING')"
        if where_clause
        else "WHERE status IN ('APPROVED', 'PROCESSING')"
    )

    # 1. 独立查询全量计数与全局是否存在活跃工单（不受 LIMIT 分页影响）
    count_row = await db.fetch_one(
        f"SELECT COUNT(*) AS total_count FROM compensation_tickets {where_clause}",
        filter_params,
    )
    exists_row = await db.fetch_one(
        f"SELECT EXISTS(SELECT 1 FROM compensation_tickets {open_where}) AS has_open",
        filter_params,
    )
    open_rows = await db.fetch_all(
        f"""
        SELECT ticket_no
        FROM compensation_tickets
        {open_where}
        ORDER BY created_at DESC
        LIMIT 50
        """,
        filter_params,
    )

    # 2. 查询当前分页明细
    page_params = [*filter_params, safe_limit]
    rows = await db.fetch_all(
        f"""
        SELECT {_TICKET_RETURNING_COLS}
        FROM compensation_tickets
        {where_clause}
        ORDER BY created_at DESC
        LIMIT %s
        """,
        page_params,
    )

    total_count = int(count_row["total_count"]) if count_row else 0
    has_open = bool(exists_row["has_open"]) if exists_row else False

    return {
        "ok": True,
        "total_count": total_count,
        "returned_count": len(rows),
        "has_open_ticket": has_open,
        "open_ticket_nos": [r["ticket_no"] for r in open_rows],
        "tickets": rows,
    }


async def create_compensation_ticket(
    order_no: str | None,
    ticket_type: str,
    amount: Decimal | str | int | float,
    reason: str,
    rule_citation: str,
    tenant_code: str | None = None,
    approved_by: str = "ops_reviewer",
    thread_id: str | None = None,
    idempotency_key: str | None = None,
    biz_dedup_key: str | None = None,
    approval_token: str | None = None,
) -> dict[str, Any]:
    """[HIGH-RISK WRITE TOOL] 落库创建赔付/调账/快照补数/SKU补配工单。

    安全与幂等保障：
    - 若服务端配置了 MCP_INTERNAL_AUTH_TOKEN，则强制校验 approval_token，防止绕过网关直连写库
    - Pydantic 强校验有限 2 位 Decimal 金额与单笔 50,000.00 元风控上限
    - 订单型工单核验订单归属租户一致性，杜绝跨租户错挂
    - 依托 PostgreSQL 部分唯一索引原子防重，彻底消除并发竞态；支持 idempotency_key 幂等重试
    """
    # 0. 服务间内部可信凭证校验（P1-#1 收口）
    expected_token = settings.internal_auth_token.strip()
    if expected_token:
        provided = (approval_token or "").strip()
        if not provided or not hmac.compare_digest(provided, expected_token):
            return {
                "ok": False,
                "error_code": "UNAUTHORIZED_APPROVAL",
                "message": "缺少有效的高危写操作可信审批凭证，拒绝直接写入工单。",
            }

    # 1. Pydantic 严格校验输入参数（含有限两位 Decimal 校验）
    try:
        req = CreateTicketRequest(
            order_no=order_no.strip() if order_no and order_no.strip() else None,
            ticket_type=TicketType(ticket_type.strip().upper()),
            amount=amount,  # type: ignore[arg-type]
            reason=reason.strip(),
            rule_citation=rule_citation.strip(),
            tenant_code=tenant_code.strip() if tenant_code and tenant_code.strip() else None,
            approved_by=approved_by.strip() if approved_by and approved_by.strip() else "ops_reviewer",
            thread_id=thread_id.strip() if thread_id and thread_id.strip() else None,
            idempotency_key=(
                idempotency_key.strip() if idempotency_key and idempotency_key.strip() else None
            ),
            biz_dedup_key=(
                biz_dedup_key.strip() if biz_dedup_key and biz_dedup_key.strip() else None
            ),
        )
    except (ValidationError, ValueError) as exc:
        return {
            "ok": False,
            "error_code": "VALIDATION_ERROR",
            "message": f"工单参数校验失败: {exc}",
        }

    # 2. 单笔金额风控上限校验（全程 Decimal 精准比较）
    if req.amount > settings.max_ticket_amount_cny:
        return {
            "ok": False,
            "error_code": "AMOUNT_LIMIT_EXCEEDED",
            "message": (
                f"工单金额 {req.amount:.2f} 元超过系统安全上限 "
                f"{settings.max_ticket_amount_cny:.2f} 元，已拦截写入，请走线下财务特批。"
            ),
        }

    # 3. 订单归属与租户交叉核验
    resolved_tenant_code = req.tenant_code
    if req.order_no:
        order_row = await db.fetch_one(
            """
            SELECT tenant_code FROM orders WHERE order_no = %s
            UNION ALL
            SELECT tenant_code FROM orders_archive WHERE order_no = %s
            LIMIT 1
            """,
            (req.order_no, req.order_no),
        )
        if order_row is None:
            return {
                "ok": False,
                "error_code": "ORDER_NOT_FOUND",
                "message": f"订单 [{req.order_no}] 在热表与归档表中均不存在，拒绝创建孤立工单。",
            }
        authoritative_tenant = str(order_row["tenant_code"])
        if resolved_tenant_code and resolved_tenant_code != authoritative_tenant:
            return {
                "ok": False,
                "error_code": "TENANT_MISMATCH",
                "message": (
                    f"传入租户 [{resolved_tenant_code}] 与订单 [{req.order_no}] 归属租户 "
                    f"[{authoritative_tenant}] 不一致，已拦截跨租户建单。"
                ),
            }
        resolved_tenant_code = authoritative_tenant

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

    # 非订单型工单（如仓位快照补数 INVENTORY_REPAIR）自动补全业务防重键
    effective_biz_dedup_key = req.biz_dedup_key
    if req.order_no is None and not effective_biz_dedup_key:
        effective_biz_dedup_key = f"{resolved_tenant_code}:{req.ticket_type.value}:NO_ORDER"

    # 4. 原子写入：直接依靠数据库部分唯一索引防并发竞态 + 幂等键重试回放
    ticket_no = f"TK{datetime.now().strftime('%Y%m%d')}{secrets.token_hex(3).upper()}"
    insert_sql = f"""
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
            thread_id,
            idempotency_key,
            biz_dedup_key
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, 'APPROVED', %s, %s, %s, %s)
        RETURNING {_TICKET_RETURNING_COLS}
    """

    try:
        created = await db.execute_returning(
            insert_sql,
            (
                ticket_no,
                req.order_no,
                resolved_tenant_code,
                req.ticket_type.value,
                req.amount,
                req.reason,
                req.rule_citation,
                req.approved_by,
                req.thread_id,
                req.idempotency_key,
                effective_biz_dedup_key,
            ),
        )
    except UniqueViolation as exc:
        constraint = exc.diag.constraint_name or ""

        # 4.1 命中幂等键冲突：安全回放此前已成功创建的工单
        if req.idempotency_key and (
            constraint == "uq_tickets_idempotency_key" or not constraint
        ):
            existing_idem = await db.fetch_one(
                f"SELECT {_TICKET_RETURNING_COLS} FROM compensation_tickets WHERE idempotency_key = %s LIMIT 1",
                (req.idempotency_key,),
            )
            if existing_idem is not None:
                return {
                    "ok": True,
                    "idempotent_replay": True,
                    "message": f"命中幂等键 [{req.idempotency_key}]，已返回原审批工单 [{existing_idem['ticket_no']}]。",
                    "ticket": existing_idem,
                }

        # 4.2 命中活跃业务唯一约束冲突：拦截并发重复建单
        existing_dup = None
        if req.order_no:
            existing_dup = await db.fetch_one(
                f"""
                SELECT {_TICKET_RETURNING_COLS}
                FROM compensation_tickets
                WHERE order_no = %s
                  AND ticket_type = %s
                  AND status IN ('APPROVED', 'PROCESSING')
                LIMIT 1
                """,
                (req.order_no, req.ticket_type.value),
            )
        elif effective_biz_dedup_key:
            existing_dup = await db.fetch_one(
                f"""
                SELECT {_TICKET_RETURNING_COLS}
                FROM compensation_tickets
                WHERE biz_dedup_key = %s
                  AND status IN ('APPROVED', 'PROCESSING')
                LIMIT 1
                """,
                (effective_biz_dedup_key,),
            )

        dup_no = existing_dup["ticket_no"] if existing_dup else "UNKNOWN"
        return {
            "ok": False,
            "error_code": "DUPLICATE_OPEN_TICKET",
            "message": f"已存在处理中的同类型活跃工单 [{dup_no}]，数据库唯一约束已原子拦截重复建单。",
            "existing_ticket": existing_dup,
        }

    if created is None:
        return {
            "ok": False,
            "error_code": "WRITE_RECEIPT_EMPTY",
            "message": "工单写入未返回确认回执，请通过 list_related_tickets 核实后再重试。",
        }

    return {
        "ok": True,
        "idempotent_replay": False,
        "message": f"工单 [{ticket_no}] 已审批落库成功。",
        "ticket": created,
    }
