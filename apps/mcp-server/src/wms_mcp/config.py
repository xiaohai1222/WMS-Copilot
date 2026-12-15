"""MCP Server 运行配置（自动向上定位 Monorepo 根目录 .env）。"""

from decimal import Decimal
from pathlib import Path

from pydantic import Field, field_validator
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
    max_ticket_amount_cny: Decimal = Field(
        default=Decimal("50000.00"),
        alias="MCP_MAX_TICKET_AMOUNT_CNY",
        description="单笔赔付/调账工单安全上限（有限两位 Decimal）",
    )
    internal_auth_token: str = Field(
        default="",
        alias="MCP_INTERNAL_AUTH_TOKEN",
        description="可选：服务间可信审批凭证（配置后写工具必须携带匹配的 approval_token）",
    )
    code_graph_dir: str = Field(
        default="",
        alias="WMS_CODE_GRAPH_DIR",
        description="代码知识图谱持久化目录（留空则默认仓库根目录下 data/code_graphs）",
    )

    def get_code_graph_dir(self) -> Path:
        """返回代码知识图谱目录路径。"""
        if self.code_graph_dir.strip():
            return Path(self.code_graph_dir).resolve()
        current = Path(__file__).resolve()
        for parent in current.parents:
            if (parent / ".env").is_file() or (parent / ".git").exists():
                return parent / "data" / "code_graphs"
        return Path.cwd() / "data" / "code_graphs"

    @field_validator("max_ticket_amount_cny", mode="after")
    @classmethod
    def _validate_max_ticket_amount(cls, value: Decimal) -> Decimal:
        if not value.is_finite() or value < Decimal("0.00") or value > Decimal("99999999.99"):
            raise ValueError("MCP_MAX_TICKET_AMOUNT_CNY 必须是 [0.00, 99999999.99] 范围内的有限金额")
        return value.quantize(Decimal("0.01"))


settings = Settings()
