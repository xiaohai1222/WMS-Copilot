"""FastAPI 网关请求与响应契约模型（严格对齐 docs/architecture.md 与 evals/run_eval.py）。"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, SecretStr, field_validator

from wms_agent.security import validate_password_strength

from wms_agent.config import settings

UserRole = Literal["operator", "support", "developer", "admin"]
RetrievalModeLiteral = Literal["vector_only", "hybrid", "hybrid_rerank"]
CasePublishModeLiteral = Literal["direct", "review"]
CaseFeedbackActionLiteral = Literal["confirm", "bypass"]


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
    bypass_l1: bool = Field(
        default=False,
        description="可选：跳过 L1 案例库短路，强制走完整检索链路",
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
    action_id: str | None = Field(default=None, min_length=1, max_length=64)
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


class UserDataScope(BaseModel):
    scope_type: Literal["all", "warehouse", "seller"] = "all"
    tenant_ids: list[str] = Field(default_factory=list)
    tenant_id: str | None = None
    warehouse_ids: list[str] = Field(default_factory=list)
    seller_ids: list[str] = Field(default_factory=list)


class AdminCreateUserRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    username: str = Field(min_length=2, max_length=64, pattern=r"^[A-Za-z0-9_.\-]+$")
    display_name: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=6, max_length=128)
    role: UserRole
    allowed_tenants: list[str] = Field(default_factory=list)
    data_scope: UserDataScope | None = None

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
    data_scope: UserDataScope | None = None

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
    case_publish_mode: CasePublishModeLiteral | None = None
    case_suggest_threshold: int | None = Field(default=None, ge=2, le=10)
    l1_short_circuit_threshold: float | None = Field(default=None, ge=0.50, le=0.98)


class AdminUpdateKbDocRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    content: str = Field(description="Markdown 文档完整正文")


# ============================================================
# V2.2 案例库 / L1 短路与分析契约模型
# ============================================================


class CaseCreateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    title: str = Field(min_length=1, max_length=200)
    symptom: str = Field(min_length=1)
    resolution: str = Field(min_length=1)
    category: str = Field(default="general", min_length=1, max_length=64)
    pattern_key: str | None = Field(default=None, max_length=128)
    tags: list[str] = Field(default_factory=list)
    source_thread_id: str | None = Field(default=None, max_length=128)
    workspace_id: int | None = Field(default=None, ge=1)
    status: str | None = Field(default=None, max_length=32)


class CaseUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    title: str | None = Field(default=None, min_length=1, max_length=200)
    symptom: str | None = Field(default=None, min_length=1)
    resolution: str | None = Field(default=None, min_length=1)
    category: str | None = Field(default=None, min_length=1, max_length=64)
    pattern_key: str | None = Field(default=None, max_length=128)
    tags: list[str] | None = None
    status: str | None = Field(default=None, max_length=32)


class CaseDraftFromChatRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    thread_id: str = Field(min_length=1, max_length=128)
    title: str | None = Field(default=None, min_length=1, max_length=200)
    category: str | None = Field(default=None, min_length=1, max_length=64)
    workspace_id: int | None = Field(default=None, ge=1)


class CaseNoteCreateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    note_type: str = Field(min_length=1, max_length=32)
    content: str = Field(min_length=1)
    author_role: str = Field(min_length=1, max_length=32)
    author_name: str = Field(default="", max_length=64)


class CaseFeedbackRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    action: CaseFeedbackActionLiteral
    query_log_id: int | None = None


DatasourceEngine = Literal["postgresql", "mysql"]
DbQueryDecision = Literal["allowed", "blocked"]
DbQueryDecisionFilter = Literal["all", "allowed", "blocked"]


class WorkspaceDatasourceUpdateIn(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    engine: DatasourceEngine | None = None
    dsn: SecretStr | None = None
    dsn_ref: SecretStr | None = None
    is_enabled: bool | None = Field(
        default=None, validation_alias=AliasChoices("is_enabled", "is_active"),
    )
    pool_max: int | None = Field(
        default=None, ge=1, le=5, validation_alias=AliasChoices("pool_max", "max_connections"),
    )
    timeout_ms: int | None = Field(
        default=None, ge=500, le=10000, validation_alias=AliasChoices("timeout_ms", "query_timeout_ms"),
    )
    max_rows: int | None = Field(default=None, ge=1, le=50)
    shard_rule: dict[str, Any] | None = Field(
        default=None, validation_alias=AliasChoices("shard_rule", "sharding_rules"),
    )
    sensitive_columns: list[str] | None = None


class WorkspaceDatasourceCreateIn(WorkspaceDatasourceUpdateIn):
    name: str = Field(min_length=1, max_length=100)
    engine: DatasourceEngine


class WorkspaceDatasourceOut(BaseModel):
    id: int
    workspace_id: int
    name: str
    engine: DatasourceEngine
    dsn_masked: str
    uses_env: bool
    is_enabled: bool
    pool_max: int
    timeout_ms: int
    max_rows: int
    shard_rule: dict[str, Any] | None
    sensitive_columns: list[str] | None
    health_status: Literal["ok", "failed", "unknown"]
    health_message: str | None
    last_checked_at: datetime | None
    created_at: datetime
    updated_at: datetime


class WorkspaceDatasourceListOut(BaseModel):
    datasources: list[WorkspaceDatasourceOut]


class WorkspaceDatasourceTestConfigIn(BaseModel):
    engine: DatasourceEngine
    dsn: SecretStr | None = None
    dsn_ref: SecretStr | None = None
    timeout_ms: int = Field(
        default=3000, ge=500, le=10000, validation_alias=AliasChoices("timeout_ms", "query_timeout_ms"),
    )
    datasource_id: int | None = Field(default=None, ge=1)


class DatasourceHealthCheckOut(BaseModel):
    ok: bool
    datasource_id: int | None = None
    read_only: bool
    latency_ms: int
    server_version: str | None = None
    message: str
    warnings: list[str] = Field(default_factory=list)
    table_count: int | None = None
    checked_at: datetime | None


class SqlDryRunScopeContext(BaseModel):
    scope_type: Literal["all", "warehouse", "seller"]
    tenant_id: str | None = None
    tenant_ids: list[str] = Field(default_factory=list)
    warehouse_ids: list[str]
    seller_ids: list[str]


class SqlDryRunIn(BaseModel):
    sql: str = Field(min_length=1)
    scope_context: SqlDryRunScopeContext | None = None


class SqlDryRunOut(BaseModel):
    allowed: bool
    guard_codes: list[str] = Field(default_factory=list)
    reason: str | None = None
    explain_rows: int | None = None
    elapsed_ms: int | None = None
    cache_hit: bool = False
    masked_columns: list[str] = Field(default_factory=list)
    columns: list[str] = Field(default_factory=list)
    rows: list[dict[str, Any] | list[Any]] = Field(default_factory=list)
    row_count: int = 0
    truncated: bool = False
    audit_log_id: int | None = None


class DbQueryAuditLogOut(BaseModel):
    id: int
    created_at: datetime
    workspace_id: int | None
    workspace_name: str | None
    datasource_id: int | None
    datasource_name: str
    actor: str
    source: str
    decision: DbQueryDecision
    guard_codes: list[str]
    block_reason: str | None
    sql_text: str
    explain_rows: int | None
    row_count: int
    elapsed_ms: int
    cache_hit: bool


class DbQueryAuditSummaryOut(BaseModel):
    total: int
    allowed: int
    blocked: int
    top_guard: str | None
    top_guard_count: int


class DbQueryAuditListOut(BaseModel):
    items: list[DbQueryAuditLogOut]
    total: int
    summary: DbQueryAuditSummaryOut


class WorkspaceRepoUpdateIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str | None = Field(default=None, min_length=1, max_length=100)
    root_path: str | None = Field(default=None, min_length=1, max_length=500)
    language_stack: str | None = Field(default=None, min_length=1, max_length=64)
    ignore_patterns: list[str] | None = None
    description: str | None = Field(default=None, max_length=500)
    is_active: bool | None = None


class WorkspaceRepoCreateIn(WorkspaceRepoUpdateIn):
    name: str = Field(min_length=1, max_length=100)
    root_path: str = Field(min_length=1, max_length=500)
    language_stack: str = Field(default="auto", min_length=1, max_length=64)
    ignore_patterns: list[str] = Field(default_factory=list)
    description: str = Field(default="", max_length=500)
    is_active: bool = True


class WorkspaceRepoOut(BaseModel):
    id: int
    workspace_id: int
    name: str
    root_path: str
    language_stack: str
    ignore_patterns: list[str]
    description: str = ""
    is_active: bool
    last_indexed_at: datetime | None = None
    index_meta: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    updated_at: datetime


class WorkspaceRepoListOut(BaseModel):
    items: list[WorkspaceRepoOut]


class WorkspaceRepoReindexOut(BaseModel):
    ok: bool
    repo: WorkspaceRepoOut
    message: str = ""
