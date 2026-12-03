"""MCP 工具共享的 Pydantic 校验与返回结构定义。"""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


class TicketType(StrEnum):
    """跨境云仓运维/赔付工单类型枚举。"""

    BILLING_ADJUST = "BILLING_ADJUST"        # 账单调账（包材费重复扣/MES 加工费漏扣补算）
    LOGISTICS_CLAIM = "LOGISTICS_CLAIM"      # 物流超期/丢件赔付工单
    INVENTORY_REPAIR = "INVENTORY_REPAIR"    # 仓位/进销存快照截断补数核销
    SKU_MAPPING_FIX = "SKU_MAPPING_FIX"      # 店铺 SKU -> 仓内 SKU 映射补配


class CreateTicketRequest(BaseModel):
    """高危写工具 create_compensation_ticket 的严格入参校验模型。"""

    order_no: str | None = Field(
        default=None,
        max_length=40,
        description="关联订单号；如为非单笔订单的仓位快照补数场景可为空（但必须提供 tenant_code）",
    )
    ticket_type: TicketType = Field(
        description="工单类型：BILLING_ADJUST / LOGISTICS_CLAIM / INVENTORY_REPAIR / SKU_MAPPING_FIX",
    )
    amount: float = Field(
        ge=0.0,
        description="涉及调账/赔付金额（人民币 CNY，>= 0）",
    )
    reason: str = Field(
        min_length=5,
        max_length=1000,
        description="工单创建原因与排查结论摘要",
    )
    rule_citation: str = Field(
        min_length=2,
        max_length=500,
        description="命中的计费/赔付/排查规则条款依据",
    )
    tenant_code: str | None = Field(
        default=None,
        max_length=32,
        description="租户编码（传入 order_no 时可自动反查；无 order_no 时必填）",
    )
    approved_by: str = Field(
        default="ops_reviewer",
        min_length=1,
        max_length=64,
        description="人工审批确认人标识",
    )
    thread_id: str | None = Field(
        default=None,
        max_length=128,
        description="关联的 LangGraph 会话 thread_id，用于全链路审计回溯",
    )


class ToolError(BaseModel):
    """统一业务错误输出（避免直接抛未捕获异常中断 Agent 状态机）。"""

    ok: bool = False
    error_code: str
    message: str
    details: dict[str, Any] = Field(default_factory=dict)
