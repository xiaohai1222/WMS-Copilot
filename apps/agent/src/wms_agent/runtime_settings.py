"""系统运行策略热配置（持久化到 PostgreSQL system_settings 并热更新内存 settings）。"""

from __future__ import annotations

import json
import logging
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from psycopg import Connection

from wms_agent.config import settings
from wms_agent.db import db

logger = logging.getLogger("wms_agent.runtime_settings")

ALLOWED_RETRIEVAL_MODES = ("vector_only", "hybrid", "hybrid_rerank")
ALLOWED_CASE_PUBLISH_MODES = ("direct", "review")

# 允许通过 /api/admin/settings 热更新并持久化的受控字段白名单（绝不含任何密钥字段）
MUTABLE_SETTING_FIELDS = (
    "llm_model",
    "llm_temperature",
    "llm_enable_thinking",
    "default_retrieval_mode",
    "llm_timeout_seconds",
    "request_timeout_seconds",
    "case_publish_mode",
    "case_suggest_threshold",
    "l1_short_circuit_threshold",
)


def sanitize_base_url(raw_url: str) -> str:
    """去除服务地址中潜在的 userinfo（用户名/密码）、query 参数与 fragment，防止凭证外泄。"""
    text = (raw_url or "").strip()
    if not text:
        return ""
    try:
        parts = urlsplit(text)
        if not parts.scheme or not parts.hostname:
            return text.split("?", 1)[0].split("#", 1)[0]
        host = parts.hostname
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        netloc = f"{host}:{parts.port}" if parts.port else host
        return urlunsplit((parts.scheme, netloc, parts.path, "", ""))
    except Exception:
        return ""


def _is_api_key_configured() -> bool:
    raw = (settings.llm_api_key or "").strip()
    if not raw:
        return False
    lower = raw.lower()
    if lower.startswith("sk-your-") or lower in {"placeholder", "changeme"}:
        return False
    return True


def build_public_settings_view() -> dict[str, Any]:
    """返回脱敏后的运行配置视图（严禁包含任何明文 api_key 或 URL 凭证/查询串）。"""
    mode = settings.default_retrieval_mode
    if mode not in ALLOWED_RETRIEVAL_MODES:
        mode = "hybrid_rerank"
    publish_mode = settings.case_publish_mode
    if publish_mode not in ALLOWED_CASE_PUBLISH_MODES:
        publish_mode = "direct"
    return {
        "llm_model": settings.llm_model,
        "llm_temperature": float(settings.llm_temperature),
        "llm_enable_thinking": bool(settings.llm_enable_thinking),
        "default_retrieval_mode": mode,
        "llm_timeout_seconds": float(settings.llm_timeout_seconds),
        "request_timeout_seconds": float(settings.request_timeout_seconds),
        "case_publish_mode": publish_mode,
        "case_suggest_threshold": int(settings.case_suggest_threshold),
        "l1_short_circuit_threshold": float(settings.l1_short_circuit_threshold),
        "llm_base_url": sanitize_base_url(settings.llm_base_url),
        "embedding_model": settings.embedding_model,
        "rerank_model": settings.rerank_model,
        "api_key_configured": _is_api_key_configured(),
    }


def apply_runtime_setting_in_memory(key: str, value: Any) -> bool:
    """按白名单将单条配置安全热更新到全局 settings 内存对象。"""
    if key not in MUTABLE_SETTING_FIELDS:
        return False
    if key == "llm_model":
        text = str(value or "").strip()
        if not text:
            return False
        settings.llm_model = text
        return True
    if key == "llm_temperature":
        val = float(value)
        if not (0.0 <= val <= 2.0):
            return False
        settings.llm_temperature = val
        return True
    if key == "llm_enable_thinking":
        settings.llm_enable_thinking = bool(value)
        return True
    if key == "default_retrieval_mode":
        mode = str(value or "").strip()
        if mode not in ALLOWED_RETRIEVAL_MODES:
            return False
        settings.default_retrieval_mode = mode
        return True
    if key == "llm_timeout_seconds":
        val = float(value)
        if not (5.0 <= val <= 300.0):
            return False
        settings.llm_timeout_seconds = val
        return True
    if key == "request_timeout_seconds":
        val = float(value)
        if not (10.0 <= val <= 600.0):
            return False
        settings.request_timeout_seconds = val
        return True
    if key == "case_publish_mode":
        mode = str(value or "").strip()
        if mode not in ALLOWED_CASE_PUBLISH_MODES:
            return False
        settings.case_publish_mode = mode
        return True
    if key == "case_suggest_threshold":
        val = int(value)
        if not (2 <= val <= 10):
            return False
        settings.case_suggest_threshold = val
        return True
    if key == "l1_short_circuit_threshold":
        val = float(value)
        if not (0.50 <= val <= 0.98):
            return False
        settings.l1_short_circuit_threshold = val
        return True
    return False


async def load_runtime_settings_from_db() -> dict[str, Any]:
    """启动时从 system_settings 加载持久化热配置并覆盖内存 settings。"""
    rows = await db.fetch_all(
        "SELECT key, value_json FROM system_settings WHERE key = ANY(%s)",
        (list(MUTABLE_SETTING_FIELDS),),
    )
    applied: dict[str, Any] = {}
    for row in rows:
        k = str(row["key"])
        v = row.get("value_json")
        if apply_runtime_setting_in_memory(k, v):
            applied[k] = v
    if applied:
        logger.info("已从 system_settings 加载 %d 项运行时热配置: %s", len(applied), list(applied.keys()))
    return applied


async def persist_runtime_settings(
    updates: dict[str, Any],
    *,
    updated_by: int | None = None,
) -> dict[str, Any]:
    """持久化受控配置项到 system_settings 并立即热更新内存 settings。"""
    clean_updates: dict[str, Any] = {}
    for key, value in updates.items():
        if key not in MUTABLE_SETTING_FIELDS or value is None:
            continue
        clean_updates[key] = value

    if clean_updates:
        def _upsert_tx(conn: Connection[Any]) -> None:
            with conn.cursor() as cur:
                for k, v in clean_updates.items():
                    cur.execute(
                        """
                        INSERT INTO system_settings (key, value_json, updated_by, updated_at)
                        VALUES (%s, %s::jsonb, %s, NOW())
                        ON CONFLICT (key) DO UPDATE SET
                            value_json = EXCLUDED.value_json,
                            updated_by = EXCLUDED.updated_by,
                            updated_at = NOW()
                        """,
                        (k, json.dumps(v, ensure_ascii=False), updated_by),
                    )

        await db.run_in_transaction(_upsert_tx)
        for k, v in clean_updates.items():
            apply_runtime_setting_in_memory(k, v)

    return build_public_settings_view()
