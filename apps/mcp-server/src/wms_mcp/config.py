"""MCP Server 运行配置（自动向上定位 Monorepo 根目录 .env）。"""

from pathlib import Path
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


def _find_env_file() -> str:
    """从当前文件向上查找项目根目录的 .env 文件。"""
    current = Path(__file__).resolve()
    for parent in current.parents:
        candidate = parent / ".env"
        if candidate.is_file():
            return str(candidate)
    return ".env"


class Settings(BaseSettings):
    """跨境云仓 MCP Server 配置项。"""

    model_config = SettingsConfigDict(
        env_file=_find_env_file(),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    database_url: str = Field(
        default="postgresql://wms_admin:wms_dev_password_change_me@127.0.0.1:5435/wms_copilot",
        alias="DATABASE_URL",
        description="PostgreSQL 连接串",
    )
    mcp_server_host: str = Field(
        default="127.0.0.1",
        alias="MCP_SERVER_HOST",
        description="MCP Server 监听地址",
    )
    mcp_server_port: int = Field(
        default=8101,
        alias="MCP_SERVER_PORT",
        description="MCP Server 监听端口",
    )
    db_pool_min_size: int = Field(default=1, alias="MCP_DB_POOL_MIN_SIZE")
    db_pool_max_size: int = Field(default=8, alias="MCP_DB_POOL_MAX_SIZE")
    max_ticket_amount_cny: float = Field(
        default=50000.0,
        alias="MCP_MAX_TICKET_AMOUNT_CNY",
        description="单笔赔付/调账工单安全上限（防异常大额写库）",
    )


settings = Settings()
