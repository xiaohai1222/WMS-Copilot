"""Agent 后端统一配置（自动向上定位 Monorepo 根目录 .env 与 data/kb_docs）。"""

from __future__ import annotations

from pathlib import Path
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


def find_repo_root() -> Path:
    """从当前文件向上定位项目根目录（包含 .env 或 docs/ 目录）。"""
    current = Path(__file__).resolve()
    for parent in current.parents:
        if (parent / ".env").is_file() or (parent / ".env.example").is_file():
            return parent
    return Path.cwd()


REPO_ROOT = find_repo_root()


class Settings(BaseSettings):
    """WMS-Copilot Agent 全局运行配置。"""

    model_config = SettingsConfigDict(
        env_file=str(REPO_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # ---------- LLM ----------
    llm_base_url: str = Field(default="https://api.deepseek.com/v1", alias="LLM_BASE_URL")
    llm_api_key: str = Field(default="", alias="LLM_API_KEY")
    llm_model: str = Field(default="deepseek-chat", alias="LLM_MODEL")
    llm_temperature: float = Field(default=0.1, alias="LLM_TEMPERATURE")
    llm_enable_thinking: bool = Field(default=False, alias="LLM_ENABLE_THINKING")

    # ---------- Embedding ----------
    embedding_provider: str = Field(default="api", alias="EMBEDDING_PROVIDER")
    embedding_base_url: str = Field(
        default="https://maas.qianwenaiapi.com/compatible-mode/v1",
        alias="EMBEDDING_BASE_URL",
    )
    embedding_api_key: str = Field(default="", alias="EMBEDDING_API_KEY")
    embedding_model: str = Field(default="text-embedding-v4", alias="EMBEDDING_MODEL")
    embedding_dim: int = Field(default=1024, alias="EMBEDDING_DIM")
    embedding_batch_size: int = Field(default=8, alias="EMBEDDING_BATCH_SIZE")

    # ---------- Rerank ----------
    rerank_provider: str = Field(default="api", alias="RERANK_PROVIDER")
    rerank_base_url: str = Field(
        default="https://maas.qianwenaiapi.com/compatible-api/v1/reranks",
        alias="RERANK_BASE_URL",
    )
    rerank_api_key: str = Field(default="", alias="RERANK_API_KEY")
    rerank_model: str = Field(default="qwen3.7-text-rerank", alias="RERANK_MODEL")

    # ---------- PostgreSQL + pgvector ----------
    database_url: str = Field(
        default="postgresql://wms_admin:wms_dev_password_change_me@127.0.0.1:5435/wms_copilot",
        alias="DATABASE_URL",
    )
    db_pool_min_size: int = Field(default=1, alias="AGENT_DB_POOL_MIN_SIZE")
    db_pool_max_size: int = Field(default=8, alias="AGENT_DB_POOL_MAX_SIZE")

    # ---------- MCP & API ----------
    mcp_server_url: str = Field(default="http://127.0.0.1:8101/mcp", alias="MCP_SERVER_URL")
    mcp_internal_auth_token: str = Field(default="", alias="MCP_INTERNAL_AUTH_TOKEN")
    agent_api_host: str = Field(default="127.0.0.1", alias="AGENT_API_HOST")
    agent_api_port: int = Field(default=8100, alias="AGENT_API_PORT")
    cors_allow_origins: str = Field(
        default="http://127.0.0.1:3001,http://localhost:3001",
        alias="CORS_ALLOW_ORIGINS",
    )
    trusted_default_operator: str = Field(
        default="ops_reviewer",
        alias="TRUSTED_DEFAULT_OPERATOR",
    )
    env_mode: str = Field(default="development", alias="ENV_MODE")
    demo_seed_enabled: bool = Field(default=True, alias="DEMO_SEED_ENABLED")
    admin_seed_password: str = Field(default="", alias="ADMIN_SEED_PASSWORD")
    jwt_secret: str = Field(default="", alias="JWT_SECRET")
    jwt_expire_hours: int = Field(default=72, alias="JWT_EXPIRE_HOURS")
    default_retrieval_mode: str = Field(
        default="hybrid_rerank",
        alias="DEFAULT_RETRIEVAL_MODE",
    )
    langfuse_host: str = Field(default="http://127.0.0.1:3100", alias="LANGFUSE_HOST")
    langfuse_public_key: str = Field(default="", alias="LANGFUSE_PUBLIC_KEY")
    langfuse_secret_key: str = Field(default="", alias="LANGFUSE_SECRET_KEY")

    # ---------- RAG 检索与分块超参 ----------
    kb_docs_dir: Path = Field(default=REPO_ROOT / "data" / "kb_docs")
    rag_child_max_chars: int = Field(default=280, alias="RAG_CHILD_MAX_CHARS")
    rag_child_overlap_chars: int = Field(default=40, alias="RAG_CHILD_OVERLAP_CHARS")
    rag_vector_top_k: int = Field(default=12, alias="RAG_VECTOR_TOP_K")
    rag_bm25_top_k: int = Field(default=12, alias="RAG_BM25_TOP_K")
    rag_rrf_k: int = Field(default=60, alias="RAG_RRF_K")
    rag_rerank_top_n: int = Field(default=5, alias="RAG_RERANK_TOP_N")
    rag_cache_ttl_seconds: float = Field(default=120.0, alias="RAG_CACHE_TTL_SECONDS")
    rag_cache_max_size: int = Field(default=128, alias="RAG_CACHE_MAX_SIZE")
    rag_prefetch_enabled: bool = Field(default=True, alias="RAG_PREFETCH_ENABLED")
    http_timeout_seconds: float = Field(default=30.0, alias="RAG_HTTP_TIMEOUT_SECONDS")

    # ---------- 生产防护与可观测 ----------
    llm_timeout_seconds: float = Field(default=45.0, alias="LLM_TIMEOUT_SECONDS")
    request_timeout_seconds: float = Field(default=120.0, alias="AGENT_REQUEST_TIMEOUT_SECONDS")
    log_format: str = Field(default="json", alias="LOG_FORMAT")
    log_level: str = Field(default="INFO", alias="LOG_LEVEL")
    langfuse_enabled: bool = Field(default=True, alias="LANGFUSE_ENABLED")

    # ---------- L1 案例库 / 发布与短路策略 ----------
    case_publish_mode: str = Field(default="direct", alias="CASE_PUBLISH_MODE")
    case_suggest_threshold: int = Field(default=3, alias="CASE_SUGGEST_THRESHOLD")
    l1_short_circuit_threshold: float = Field(default=0.82, alias="L1_SHORT_CIRCUIT_THRESHOLD")


settings = Settings()
