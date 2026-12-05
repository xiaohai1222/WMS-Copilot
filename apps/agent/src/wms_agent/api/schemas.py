"""FastAPI 网关请求与响应契约模型（严格对齐 docs/architecture.md 与 evals/run_eval.py）。"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from wms_agent.security import validate_password_strength

from wms_agent.config import settings

UserRole = Literal["operator", "developer", "admin"]
RetrievalModeLiteral = Literal["vector_only", "hybrid", "hybrid_rerank"]


class ChatStreamRequest(BaseModel):
    """POST /api/chat/stream 请求体，同时兼容前端工作台与 evals/run_eval.py。"""

    model_config = ConfigDict(extra="ignore")

    message: str = Field(min_length=1, max_length=4000, description="用户提问内容")
    thread_id: str | None = Field(
        default=None,
        max_length=128,
        description="会话线程 ID（可选；evals 评测未传时由服务端自动生成）",
    )
    workspace_id: int | None = Field(
        default=None,
        ge=1,
        description="可选：会话所属工作区 ID（登录态下默认使用默认工作区）",
    )
    mode: RetrievalModeLiteral | None = Field(
        default=None,
        description="可选：RAG 检索模式覆盖（供 evals/run_eval.py A/B 实验使用）",
    )
    retrieval_mode: RetrievalModeLiteral | None = Field(
        default=None,
        description="可选：RAG 检索模式别名",
    )

    def resolved_retrieval_mode(self) -> str:
        if self.mode:
            return self.mode
        if self.retrieval_mode:
            return self.retrieval_mode
        default_mode = settings.default_retrieval_mode
        if default_mode in ("vector_only", "hybrid", "hybrid_rerank"):
            return default_mode
        return "hybrid_rerank"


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


# ============================================================
# V2.1 认证、工作区、会话管理与 /api/admin/** 契约模型
# ============================================================


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class RegisterRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    username: str = Field(min_length=3, max_length=64, pattern=r"^[A-Za-z0-9_.\-]+$")
    display_name: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=6, max_length=128)

    @field_validator("password")
    @classmethod
    def _validate_password(cls, value: str) -> str:
        return validate_password_strength(value)


class ThreadUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    title: str | None = Field(default=None, min_length=1, max_length=120)
    is_pinned: bool | None = None
    is_archived: bool | None = None
    group_id: int | None = None


class ChatGroupCreateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str
    workspace_id: int | None = Field(default=None, ge=1)


class ChatGroupUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str | None = None
    sort_order: int | None = None


class AdminCreateUserRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    username: str = Field(min_length=2, max_length=64, pattern=r"^[A-Za-z0-9_.\-]+$")
    display_name: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=6, max_length=128)
    role: UserRole
    allowed_tenants: list[str] = Field(default_factory=list)

    @field_validator("password")
    @classmethod
    def _validate_password(cls, value: str) -> str:
        return validate_password_strength(value)


class AdminUpdateUserRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    display_name: str | None = Field(default=None, min_length=1, max_length=64)
    role: UserRole | None = None
    is_active: bool | None = None
    password: str | None = Field(default=None, min_length=6, max_length=128)
    allowed_tenants: list[str] | None = None

    @field_validator("password")
    @classmethod
    def _validate_password(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_password_strength(value)


class AdminCreateWorkspaceRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    slug: str = Field(min_length=2, max_length=64, pattern=r"^[a-z0-9][a-z0-9_\-]*$")
    name: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=500)
    is_default: bool = False


class AdminUpdateWorkspaceRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str | None = Field(default=None, min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=500)
    is_default: bool | None = None


class AdminUpdateSettingsRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    llm_model: str | None = Field(default=None, min_length=1, max_length=128)
    llm_temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    llm_enable_thinking: bool | None = None
    default_retrieval_mode: RetrievalModeLiteral | None = None
    llm_timeout_seconds: float | None = Field(default=None, ge=5.0, le=300.0)
    request_timeout_seconds: float | None = Field(default=None, ge=10.0, le=600.0)


class AdminUpdateKbDocRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    content: str = Field(description="Markdown 文档完整正文")
