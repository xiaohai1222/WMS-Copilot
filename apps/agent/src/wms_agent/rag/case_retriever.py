"""已发布案例检索与查询分析。"""

from __future__ import annotations

import hashlib
import logging
import math
import re
import unicodedata
from typing import Any

from wms_agent.db import db, to_pgvector_literal
from wms_agent.rag.clients import embedding_client

logger = logging.getLogger(__name__)

_IDENTIFIER = re.compile(
    r"\b(?:[a-z][a-z0-9]*(?:[-_][a-z0-9]+)*[-_]\d[a-z0-9_-]*|"
    r"[a-z]{1,8}\d{5,}[a-z0-9]*|\d{6,})\b",
    re.ASCII,
)
_CATEGORIES = {
    "logistics": ("物流", "轨迹", "运单", "签收", "未上网", "tracking"),
    "inventory": ("库存", "仓位", "盘点", "出入库", "inventory"),
    "billing": ("账单", "计费", "扣费", "调账", "差额", "billing"),
    "order": ("订单", "下单", "order"),
}
_CASE_COLUMNS = """
    id, workspace_id, source_thread_id, title, category, pattern_key, symptom,
    resolution, tags, status, hit_count, confirmed_hit_count,
    created_by, reviewed_by, created_at, updated_at
"""


def normalize_query_pattern(query: str) -> tuple[str, str, str]:
    """归并单号和标点差异，生成可稳定聚合的问题模式。"""
    text = unicodedata.normalize("NFKC", query).casefold()
    text = _IDENTIFIER.sub(" entity ", text)
    normalized = " ".join(re.findall(r"[^\W_]+", text))
    category = next(
        (name for name, hints in _CATEGORIES.items() if any(hint in normalized for hint in hints)),
        "general",
    )
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    return normalized, f"{category}:{digest}", category


def _terms(text: str) -> set[str]:
    # 中文按相邻字切分，英文保留完整词。编号占位符不参与打分。
    terms = set()
    for token in re.findall(r"[\u3400-\u9fff]+|[a-z0-9]+", text):
        if token == "entity":
            continue
        if len(token) > 1 and "\u3400" <= token[0] <= "\u9fff":
            terms.update(token[i:i + 2] for i in range(len(token) - 1))
        else:
            terms.add(token)
    return terms


def _lexical_score(query_terms: set[str], text: str) -> float:
    terms = _terms(normalize_query_pattern(text)[0])
    return len(query_terms & terms) / len(query_terms | terms)


async def _published_cases(workspace_id: int, query: str) -> list[dict[str, Any]]:
    scope = "FROM resolved_cases WHERE workspace_id = %s AND status = 'published'"
    try:
        vector = await embedding_client.embed_query(query)
        if vector and all(math.isfinite(value) for value in vector) and any(vector):
            return await db.fetch_all(
                f"SELECT {_CASE_COLUMNS}, 1 - (embedding <=> %s::vector) AS vector_score {scope}",
                (to_pgvector_literal(vector), workspace_id),
            )
    except Exception:
        logger.warning("案例向量检索失败，降级为词法检索", exc_info=True)
    return await db.fetch_all(f"SELECT {_CASE_COLUMNS} {scope}", (workspace_id,))


async def search_l1_case(
    query: str, workspace_id: int | None, threshold: float
) -> dict[str, Any] | None:
    if workspace_id is None:
        return None
    normalized, _, _ = normalize_query_pattern(query)
    query_terms = _terms(normalized)
    if not query_terms:
        return None

    try:
        cases = await _published_cases(workspace_id, query.strip())
        for case in cases:
            lexical = max(_lexical_score(query_terms, case[field]) for field in ("title", "symptom"))
            vector = case.pop("vector_score", None)
            case["score"] = (
                0.85 * min(1.0, max(0.0, vector)) + 0.15 * lexical
                if vector is not None and math.isfinite(vector)
                else lexical
            )
        best = max(cases, key=lambda case: (case["score"], case["id"]), default=None)
        if best is None or best["score"] < threshold:
            return None
        best["notes_preview"] = await db.fetch_all(
            """
            SELECT id, author_name, author_role, note_type, content, created_at
            FROM case_notes WHERE case_id = %s
            ORDER BY created_at DESC, id DESC LIMIT 3
            """,
            (best["id"],),
        )
        return best
    except Exception:
        logger.warning("案例检索失败，继续常规处理", exc_info=True)
        return None


async def record_query_analytics(
    *,
    workspace_id: int | None,
    query: str,
    thread_id: str | None = None,
    user_id: int | None = None,
    hit_case_id: int | None = None,
    l1_short_circuited: bool = False,
    bypass_l1: bool = False,
    latency_ms: int = 0,
) -> int | None:
    if workspace_id is None:
        return None
    normalized, pattern_key, category = normalize_query_pattern(query)
    try:
        row = await db.fetch_one(
            """
            INSERT INTO query_analytics_logs (
                workspace_id, thread_id, user_id, raw_query, normalized_query, pattern_key,
                category, hit_case_id, l1_short_circuited, bypass_l1, latency_ms
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id
            """,
            (
                workspace_id, thread_id, user_id, query, normalized, pattern_key,
                category, hit_case_id, l1_short_circuited, bypass_l1, latency_ms,
            ),
        )
    except Exception:
        logger.warning("写入查询分析失败", exc_info=True)
        return None
    return int(row["id"]) if row else None


async def check_case_capture_suggestion(
    workspace_id: int | None,
    pattern_key: str,
    category: str,
    query: str,
    answer: str,
    threshold: int,
) -> dict[str, Any] | None:
    if workspace_id is None:
        return None
    try:
        row = await db.fetch_one(
            """
            SELECT COUNT(*) AS occurrence_count
            FROM query_analytics_logs
            WHERE workspace_id = %(workspace_id)s AND pattern_key = %(pattern_key)s
              AND created_at >= NOW() - INTERVAL '30 days'
            HAVING COUNT(*) >= %(threshold)s AND NOT EXISTS (
                SELECT 1 FROM resolved_cases
                WHERE workspace_id = %(workspace_id)s AND pattern_key = %(pattern_key)s
                  AND status = 'published'
            )
            """,
            {"workspace_id": workspace_id, "pattern_key": pattern_key, "threshold": threshold},
        )
    except Exception:
        logger.warning("检查案例沉淀提示失败", exc_info=True)
        return None
    if row is None:
        return None
    return {
        "pattern_key": pattern_key,
        "category": category,
        "repeat_count": row["occurrence_count"],
        "threshold": threshold,
        "suggested_title": query.strip()[:200],
        "suggested_symptom": query,
        "suggested_resolution": answer,
    }
