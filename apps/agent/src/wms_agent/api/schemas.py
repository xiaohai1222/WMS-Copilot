"""FastAPI 网关请求与响应契约模型（严格对齐 apps/web 与 evals/run_eval.py）。"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class ChatStreamRequest(BaseModel):
    """POST /api/chat/stream 请求体，同时兼容前端工作台与 evals/run_eval.py。"""

    model_config = ConfigDict(extra="ignore")

    message: str = Field(min_length=1, max_length=4000, description="用户提问内容")
    thread_id: str | None = Field(
        default=None,
        max_length=128,
        description="会话线程 ID（可选；evals 评测未传时由服务端自动生成）",
    )
    mode: Literal["vector_only", "hybrid", "hybrid_rerank"] | None = Field(
        default=None,
        description="可选：RAG 检索模式覆盖（供 evals/run_eval.py A/B 实验使用）",
    )
    retrieval_mode: Literal["vector_only", "hybrid", "hybrid_rerank"] | None = Field(
        default=None,
        description="可选：RAG 检索模式别名",
    )

    def resolved_retrieval_mode(self) -> str:
        return self.mode or self.retrieval_mode or "hybrid_rerank"


class ResumeTicketPayload(BaseModel):
    """人工审批卡片提交的可编辑参数（严禁采信客户端传入的 approved_by）。"""

    model_config = ConfigDict(extra="ignore")

    order_no: str | None = Field(default=None, max_length=40)
    tenant_code: str | None = Field(default=None, max_length=32)
    ticket_type: str | None = Field(default=None, max_length=32)
    amount: Decimal | None = Field(default=None)
    reason: str | None = Field(default=None, max_length=1000)
    rule_citation: str | None = Field(default=None, max_length=500)

    @field_validator("amount", mode="before")
    @classmethod
    def _parse_amount(cls, raw: Any) -> Decimal | None:
        if raw is None or raw == "":
            return None
        if isinstance(raw, bool):
            raise ValueError("amount 必须是合法数字")
        try:
            dec = raw if isinstance(raw, Decimal) else Decimal(str(raw).strip())
        except (InvalidOperation, ValueError) as exc:
            raise ValueError("amount 无法解析为有效金额") from exc
        if not dec.is_finite() or dec < Decimal("0"):
            raise ValueError("amount 必须为有限非负数")
        normalized = dec.normalize()
        exp = normalized.as_tuple().exponent
        if isinstance(exp, int) and exp < -2:
            raise ValueError("amount 最多允许 2 位小数")
        return dec.quantize(Decimal("0.01"))


class ChatResumeRequest(BaseModel):
    """POST /api/chat/resume 请求体，严格对齐 apps/web/lib/sse/client.ts。"""

    model_config = ConfigDict(extra="ignore")

    thread_id: str = Field(min_length=1, max_length=128)
    decision: Literal["approve", "reject", "edit"]
    payload: ResumeTicketPayload | None = None
