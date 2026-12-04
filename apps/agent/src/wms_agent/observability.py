"""Phase 4 可观测与生产日志模块：结构化 JSON 日志 + Langfuse v2/v3 兼容 Trace 追踪。"""

from __future__ import annotations

import json
import logging
import sys
import types
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

import httpx

from wms_agent.config import settings


def _ensure_langchain_v2_compat_shim() -> None:
    """为 Langfuse v2 SDK 适配 langchain-core 1.x（补齐已移除的旧 langchain.callbacks/schema 路径）。

    说明：本地基础设施使用 langfuse/langfuse:2（v2 ingestion API），对应 langfuse 2.x Python SDK；
    而 LangGraph 1.x 已升级至 langchain-core 1.x，移除了历史 langchain.callbacks.base 等模块别名。
    此处仅在缺少旧模块路径时注册轻量只读代理到 langchain_core，避免引入重型/冲突的旧版 langchain 包。
    """
    try:
        import langchain.callbacks.base  # type: ignore[import-not-found]  # noqa: F401
        return
    except ImportError:
        pass

    from langchain_core.agents import AgentAction, AgentFinish
    from langchain_core.callbacks.base import BaseCallbackHandler
    from langchain_core.documents import Document

    if "langchain" not in sys.modules:
        pkg = types.ModuleType("langchain")
        pkg.__path__ = []  # type: ignore[attr-defined]
        sys.modules["langchain"] = pkg

    if "langchain.callbacks" not in sys.modules:
        cb_pkg = types.ModuleType("langchain.callbacks")
        cb_pkg.__path__ = []  # type: ignore[attr-defined]
        sys.modules["langchain.callbacks"] = cb_pkg

    if "langchain.callbacks.base" not in sys.modules:
        cb_base = types.ModuleType("langchain.callbacks.base")
        cb_base.BaseCallbackHandler = BaseCallbackHandler  # type: ignore[attr-defined]
        sys.modules["langchain.callbacks.base"] = cb_base

    if "langchain.schema" not in sys.modules:
        schema_pkg = types.ModuleType("langchain.schema")
        schema_pkg.__path__ = []  # type: ignore[attr-defined]
        sys.modules["langchain.schema"] = schema_pkg

    if "langchain.schema.agent" not in sys.modules:
        schema_agent = types.ModuleType("langchain.schema.agent")
        schema_agent.AgentAction = AgentAction  # type: ignore[attr-defined]
        schema_agent.AgentFinish = AgentFinish  # type: ignore[attr-defined]
        sys.modules["langchain.schema.agent"] = schema_agent

    if "langchain.schema.document" not in sys.modules:
        schema_doc = types.ModuleType("langchain.schema.document")
        schema_doc.Document = Document  # type: ignore[attr-defined]
        sys.modules["langchain.schema.document"] = schema_doc

# 请求级上下文（自动注入每条结构化 JSON 日志）
_LOG_CONTEXT: ContextVar[dict[str, Any]] = ContextVar("wms_log_context", default={})

_SENSITIVE_KEY_PARTS = ("api_key", "secret", "password", "token", "authorization")


def _sanitize_value(key: str, value: Any) -> Any:
    lower_k = key.lower()
    if any(part in lower_k for part in _SENSITIVE_KEY_PARTS):
        return "***REDACTED***"
    if isinstance(value, dict):
        return {str(k): _sanitize_value(str(k), v) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_value(key, item) for item in value]
    return value


class StructuredJsonFormatter(logging.Formatter):
    """统一 JSON 结构化日志格式器（便于 ELK / Loki / Docker 日志采集检索）。"""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        ctx = _LOG_CONTEXT.get()
        if ctx:
            for k, v in ctx.items():
                if v is not None:
                    payload[k] = _sanitize_value(k, v)

        extra_fields = getattr(record, "structured_fields", None)
        if isinstance(extra_fields, dict):
            for k, v in extra_fields.items():
                if v is not None:
                    payload[k] = _sanitize_value(k, v)

        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)

        return json.dumps(payload, ensure_ascii=False, default=str)


def configure_structured_logging() -> None:
    """按配置初始化根日志器（默认 JSON 格式，支持 LOG_FORMAT=text 切换）。"""
    level_name = (settings.log_level or "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    use_json = (settings.log_format or "json").strip().lower() != "text"

    root = logging.getLogger()
    root.setLevel(level)

    # 避免重复挂载多个 handler
    for handler in list(root.handlers):
        root.removeHandler(handler)

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setLevel(level)
    if use_json:
        stream_handler.setFormatter(StructuredJsonFormatter())
    else:
        stream_handler.setFormatter(
            logging.Formatter("%(asctime)s | %(levelname)s | %(name)s | %(message)s")
        )
    root.addHandler(stream_handler)

    # 降低高频第三方库噪声日志
    for noisy in ("httpx", "httpcore", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def bind_log_context(**fields: Any) -> Any:
    """绑定当前异步上下文的 thread_id / trace_id / operator_id 等追踪字段。"""
    merged = dict(_LOG_CONTEXT.get() or {})
    for k, v in fields.items():
        if v is not None:
            merged[k] = v
    return _LOG_CONTEXT.set(merged)


def reset_log_context(token: Any) -> None:
    """恢复上一层日志上下文。"""
    try:
        _LOG_CONTEXT.reset(token)
    except Exception:
        pass


def log_event(
    logger: logging.Logger,
    event: str,
    *,
    level: int = logging.INFO,
    message: str | None = None,
    **fields: Any,
) -> None:
    """输出带标准 event 名称与业务字段的结构化日志。"""
    payload = {"event": event, **fields}
    logger.log(level, message or event, extra={"structured_fields": payload})


logger = logging.getLogger("wms_agent.observability")


class LangfuseTracker:
    """Langfuse v2（兼容本地 langfuse/langfuse:2）全链路可观测管理器。

    关键设计：
    - 使用客户端显式创建 Trace（指定与 SSE done 事件一致的 trace_id），再派生 LangChain CallbackHandler，
      确保前端展示的 trace_id 与 Langfuse Web UI 中的 Trace ID 100% 精确对齐。
    - 任何 Langfuse 网络/认证异常均降级为结构化告警日志，绝不阻塞主业务 SSE 流。
    """

    def __init__(self) -> None:
        self._client: Any = None
        self._httpx_client: httpx.Client | None = None
        self._sdk_version: str = "unavailable"
        self._init_error: str | None = None
        self._initialized: bool = False

    @staticmethod
    def _is_local_host(host_url: str) -> bool:
        try:
            hostname = (urlparse(host_url).hostname or "").strip().lower()
            return hostname in {"127.0.0.1", "localhost", "::1"}
        except Exception:
            return False

    def _has_valid_credentials(self) -> bool:
        if not settings.langfuse_enabled:
            return False
        pub = settings.langfuse_public_key.strip()
        sec = settings.langfuse_secret_key.strip()
        host = settings.langfuse_host.strip()
        if not pub or not sec or not host:
            return False
        lowered = f"{pub} {sec}".lower()
        if "placeholder" in lowered or "changeme" in lowered or "your_" in lowered:
            return False
        return True

    def _ensure_client(self) -> Any:
        if self._initialized:
            return self._client
        self._initialized = True

        if not self._has_valid_credentials():
            self._init_error = "Langfuse 密钥未配置或为占位符，已自动跳过"
            return None

        try:
            import langfuse  # type: ignore[import-untyped]
            from langfuse import Langfuse  # type: ignore[import-untyped]

            self._sdk_version = str(getattr(langfuse, "__version__", "unknown"))
            host_clean = settings.langfuse_host.strip().rstrip("/")
            lf_kwargs: dict[str, Any] = {
                "public_key": settings.langfuse_public_key.strip(),
                "secret_key": settings.langfuse_secret_key.strip(),
                "host": host_clean,
                "timeout": 10,
                "flush_at": 10,
                "flush_interval": 1.0,
            }
            if self._is_local_host(host_clean):
                self._httpx_client = httpx.Client(trust_env=False, timeout=10.0)
                lf_kwargs["httpx_client"] = self._httpx_client
            self._client = Langfuse(**lf_kwargs)
            self._init_error = None
            log_event(
                logger,
                "langfuse.initialized",
                host=host_clean,
                sdk_version=self._sdk_version,
            )
            return self._client
        except Exception as exc:
            self._init_error = f"{type(exc).__name__}: {exc}"
            self._client = None
            log_event(
                logger,
                "langfuse.init_failed",
                level=logging.WARNING,
                error=self._init_error,
            )
            return None

    def reset(self) -> None:
        """关闭并重置客户端（用于配置热更新或测试清理）。"""
        if self._client is not None:
            try:
                self._client.flush()
            except Exception:
                pass
        if self._httpx_client is not None:
            try:
                self._httpx_client.close()
            except Exception:
                pass
            self._httpx_client = None
        self._client = None
        self._initialized = False
        self._init_error = None

    def check_health(self) -> dict[str, Any]:
        """返回 Langfuse 接入健康状态（供 /api/health 展示）。"""
        host = settings.langfuse_host.strip().rstrip("/")
        if not self._has_valid_credentials():
            return {
                "enabled": False,
                "host": host,
                "reason": "credentials_not_configured",
            }
        client = self._ensure_client()
        if client is None:
            return {
                "enabled": False,
                "host": host,
                "sdk_version": self._sdk_version,
                "error": self._init_error,
            }
        auth_ok = False
        auth_error: str | None = None
        try:
            auth_ok = bool(client.auth_check())
        except Exception as exc:
            auth_error = f"{type(exc).__name__}: {exc}"
        return {
            "enabled": True,
            "auth_ok": auth_ok,
            "host": host,
            "sdk_version": self._sdk_version,
            **({"error": auth_error} if auth_error else {}),
        }

    def start_trace(
        self,
        *,
        trace_id: str,
        name: str,
        thread_id: str,
        operator_id: str,
        input_payload: dict[str, Any],
        tags: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> tuple[Any | None, list[Any]]:
        """创建 Langfuse Trace 并返回 (trace_handle, langchain_callbacks)。"""
        client = self._ensure_client()
        if client is None:
            return None, []
        try:
            # Langfuse v2：client.trace(...).get_langchain_handler() 支持自定义 trace_id 与完整嵌套 Span
            if hasattr(client, "trace"):
                _ensure_langchain_v2_compat_shim()
                trace = client.trace(
                    id=trace_id,
                    name=name,
                    session_id=thread_id,
                    user_id=operator_id,
                    input=input_payload,
                    tags=tags or [],
                    metadata=metadata or {},
                )
                handler = trace.get_langchain_handler()
                if handler is None:
                    log_event(
                        logger,
                        "langfuse.handler_unavailable",
                        level=logging.WARNING,
                        trace_id=trace_id,
                    )
                    return trace, []
                return trace, [handler]

            # 兜底：若未来升级为 Langfuse v3+ 服务端与 SDK
            from langfuse.langchain import CallbackHandler  # type: ignore[import-untyped]

            return None, [CallbackHandler()]
        except Exception as exc:
            log_event(
                logger,
                "langfuse.start_trace_failed",
                level=logging.WARNING,
                trace_id=trace_id,
                thread_id=thread_id,
                error=f"{type(exc).__name__}: {exc}",
            )
            return None, []

    def finish_trace(
        self,
        trace: Any | None,
        *,
        output_payload: dict[str, Any] | None = None,
        level: str = "DEFAULT",
        status_message: str | None = None,
    ) -> None:
        """回写 Trace 最终输出与状态并触发异步安全 flush。"""
        if trace is not None:
            try:
                update_kwargs: dict[str, Any] = {}
                if output_payload is not None:
                    update_kwargs["output"] = output_payload
                if status_message:
                    update_kwargs["metadata"] = {"status_message": status_message, "level": level}
                if update_kwargs and hasattr(trace, "update"):
                    trace.update(**update_kwargs)
            except Exception as exc:
                log_event(
                    logger,
                    "langfuse.finish_trace_failed",
                    level=logging.WARNING,
                    error=f"{type(exc).__name__}: {exc}",
                )
        self.flush()

    def flush(self) -> None:
        """将缓冲的 Trace/Span 立即刷入本地 Langfuse 服务。"""
        if self._client is None:
            return
        try:
            self._client.flush()
        except Exception as exc:
            log_event(
                logger,
                "langfuse.flush_failed",
                level=logging.WARNING,
                error=f"{type(exc).__name__}: {exc}",
            )


langfuse_tracker = LangfuseTracker()
