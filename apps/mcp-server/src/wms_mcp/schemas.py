"""MCP 工具共享的 Pydantic 校验与返回结构定义（财务金额严格使用有限两位 Decimal）。"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, field_validator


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
    amount: Decimal = Field(
        description="涉及调账/赔付金额（人民币 CNY，有限非负且最多 2 位小数）",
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
        description="租户编码（传入 order_no 时自动核验订单归属；无 order_no 时必填）",
    )
    approved_by: str = Field(
        default="ops_reviewer",
        min_length=1,
        max_length=64,
        description="可信审批人标识（网关层覆盖注入）",
    )
    thread_id: str | None = Field(
        default=None,
        max_length=128,
        description="关联的 LangGraph 会话 thread_id，用于全链路审计回溯",
    )
    idempotency_key: str | None = Field(
        default=None,
        max_length=128,
        description="稳定审批幂等键，网络重试时返回已落库的原工单",
    )
    biz_dedup_key: str | None = Field(
        default=None,
        max_length=128,
        description="非订单型工单（如仓位快照补数）的业务去重键",
    )

    @field_validator("amount", mode="before")
    @classmethod
    def _validate_decimal_amount(cls, raw: Any) -> Decimal:
        if isinstance(raw, bool) or raw is None:
            raise ValueError("amount 必须是有效的非负数字")
        try:
            # 将 float 先通过 str 转换避免二进制浮渣，Decimal/str/int 直接构造
            dec = raw if isinstance(raw, Decimal) else Decimal(str(raw).strip())
        except (InvalidOperation, ValueError) as exc:
            raise ValueError("amount 格式非法，无法解析为十进制金额") from exc

        if not dec.is_finite():
            raise ValueError("amount 必须是有限数字（不允许 NaN/Infinity）")
        if dec < Decimal("0"):
            raise ValueError("amount 不能为负数")
        if dec > Decimal("99999999.99"):
            raise ValueError("amount 超出数据库 NUMERIC(10, 2) 最大量程")

        # 检查有效小数位不超过 2 位（例如拒绝 1.234）
        normalized = dec.normalize()
        exponent = normalized.as_tuple().exponent
        if isinstance(exponent, int) and exponent < -2:
            raise ValueError("amount 最多允许 2 位小数（精确到分）")

        return dec.quantize(Decimal("0.01"))


class ToolError(BaseModel):
    """统一业务错误输出（避免直接抛未捕获异常中断 Agent 状态机）。"""

    ok: bool = False
    error_code: str
    message: str
    details: dict[str, Any] = Field(default_factory=dict)
