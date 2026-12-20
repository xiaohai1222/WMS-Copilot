"""数据源表级语义目录同步、混合检索与 Prompt 提示词格式化。"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
from typing import Any, Sequence

from psycopg.types.json import Jsonb

from wms_agent.config import settings
from wms_agent.db import db, to_pgvector_literal
from wms_agent.mcp_client import mcp_client
from wms_agent.rag.clients import EmbeddingClient

logger = logging.getLogger("wms_agent.rag.schema_catalog")

_SYNC_LOCKS: dict[int, asyncio.Lock] = {}

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_INJECTION_PATTERNS_RE = re.compile(
    r"(?i)(ignore\s+(all\s+)?previous\s+instructions?|system\s*:|<\|[^|]+\|>|</?(?:system|assistant|user)>)"
)
_TOKEN_RE = re.compile(r"[a-zA-Z0-9_]+|[\u4e00-\u9fff]+")
_CHINESE_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
_CAMEL_SPLIT_RE = re.compile(r"([a-z0-9])([A-Z])")
_CORE_COLUMN_EXACT_ROOTS = frozenset(
    {
        "id",
        "no",
        "code",
        "status",
        "state",
        "time",
        "date",
        "zone",
        "warehouse",
        "supplier",
        "company",
        "order",
        "sku",
        "fee",
        "amount",
        "cost",
        "track",
        "log",
        "type",
    }
)
_CORE_COLUMN_SUBSTR_ROOTS = (
    "code",
    "status",
    "state",
    "time",
    "date",
    "zone",
    "warehouse",
    "supplier",
    "company",
    "order",
    "sku",
    "fee",
    "amount",
    "cost",
    "track",
    "log",
    "type",
)
_EMBEDDING_TEXT_MAX_CHARS = 900


def _get_sync_lock(datasource_id: int) -> asyncio.Lock:
    lock = _SYNC_LOCKS.get(datasource_id)
    if lock is None:
        lock = asyncio.Lock()
        _SYNC_LOCKS[datasource_id] = lock
    return lock


def _is_valid_embedding(vec: Sequence[float] | None, expected_dim: int) -> bool:
    if vec is None or len(vec) != expected_dim:
        return False
    return all(isinstance(x, (int, float)) and math.isfinite(float(x)) for x in vec)


def _sanitize_text(value: Any, max_len: int = 200) -> str:
    if value is None:
        return ""
    text = str(value)
    text = _CONTROL_CHARS_RE.sub(" ", text)
    text = _INJECTION_PATTERNS_RE.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > max_len:
        return text[: max_len - 1].rstrip() + "…"
    return text


def _is_core_column(name: str) -> bool:
    if not name:
        return False
    snake = _CAMEL_SPLIT_RE.sub(r"\1_\2", name).lower()
    tokens = [tok for tok in snake.split("_") if tok]
    if any(tok in _CORE_COLUMN_EXACT_ROOTS for tok in tokens):
        return True
    lower_name = name.lower()
    return any(root in lower_name for root in _CORE_COLUMN_SUBSTR_ROOTS)


def _normalize_columns_summary(raw_cols: Any) -> list[dict[str, str]]:
    """清洗并标准化全量非敏感列元数据，仅保留 name/type/comment。"""
    if not isinstance(raw_cols, list):
        return []
    normalized: list[dict[str, str]] = []
    for col in raw_cols:
        if isinstance(col, dict):
            name = _sanitize_text(col.get("name") or col.get("column_name") or "", 80)
            if not name:
                continue
            col_type = _sanitize_text(col.get("type") or col.get("data_type") or "", 64)
            comment = _sanitize_text(col.get("comment"), 80)
            normalized.append({"name": name, "type": col_type, "comment": comment})
        elif isinstance(col, str):
            name = _sanitize_text(col, 80)
            if name:
                normalized.append({"name": name, "type": "", "comment": ""})
    return normalized


def _select_priority_columns(raw_cols: Any, limit: int) -> list[dict[str, str]]:
    """按中文注释与核心业务词根分层挑选列，组内保持原序。"""
    if limit <= 0:
        return []
    cols = _normalize_columns_summary(raw_cols)
    if not cols:
        return []

    tiers: tuple[list[dict[str, str]], ...] = ([], [], [], [], [])
    for col in cols:
        comment = col["comment"]
        has_cn = bool(_CHINESE_CHAR_RE.search(comment))
        is_core = _is_core_column(col["name"])
        if has_cn and is_core:
            tiers[0].append(col)
        elif has_cn:
            tiers[1].append(col)
        elif is_core:
            tiers[2].append(col)
        elif comment:
            tiers[3].append(col)
        else:
            tiers[4].append(col)

    selected: list[dict[str, str]] = []
    for bucket in tiers:
        for col in bucket:
            selected.append(col)
            if len(selected) >= limit:
                return selected
    return selected


def _format_column_label(col: dict[str, str], comment_max_len: int = 80) -> str:
    name = col["name"]
    comment = _sanitize_text(col.get("comment"), comment_max_len) if col.get("comment") else ""
    if comment and comment != name:
        return f"{name}({comment})"
    return name


def _build_embedding_text(item: dict[str, Any]) -> str:
    table_schema = _sanitize_text(item.get("table_schema") or "public", 40) or "public"
    logical_table = _sanitize_text(item.get("logical_table") or "", 80)
    table_comment = _sanitize_text(item.get("table_comment"), 200)
    cols = item.get("columns_summary") or item.get("columns_summary_json") or []
    selected_cols = _select_priority_columns(cols, limit=30)

    parts = [f"{table_schema}.{logical_table}"]
    if table_comment:
        parts.append(table_comment)
    base_text = " | ".join(parts)

    if selected_cols:
        prefix = f"{base_text} | columns: "
        budget = _EMBEDDING_TEXT_MAX_CHARS - len(prefix)
        if budget > 0:
            col_labels: list[str] = []
            used = 0
            for col in selected_cols:
                label = _format_column_label(col, comment_max_len=80)
                sep_len = 2 if col_labels else 0
                if used + sep_len + len(label) > budget:
                    break
                col_labels.append(label)
                used += sep_len + len(label)
            if col_labels:
                return prefix + ", ".join(col_labels)

    return base_text[:_EMBEDDING_TEXT_MAX_CHARS]


async def sync_datasource_catalog(workspace_id: int, datasource_id: int) -> dict[str, Any]:
    """从 MCP 导出数据源表级目录并增量同步至 datasource_table_catalog。"""
    lock = _get_sync_lock(datasource_id)
    async with lock:
        all_items: list[dict[str, Any]] = []
        cursor: int = 0
        seen_cursors: set[int] = {0}

        while True:
            payload: dict[str, Any] = {
                "workspace_id": workspace_id,
                "datasource_id": datasource_id,
                "cursor": cursor,
                "page_size": 200,
            }
            resp, _ = await mcp_client.call_datasource_tool("export_datasource_catalog", payload)
            if not isinstance(resp, dict) or resp.get("ok") is False:
                err_msg = (
                    (resp.get("message") or resp.get("error") or "export_datasource_catalog 返回失败")
                    if isinstance(resp, dict)
                    else "export_datasource_catalog 返回非对象"
                )
                raise RuntimeError(str(err_msg))
            page_items = resp.get("items") or resp.get("tables") or []
            if isinstance(page_items, list):
                all_items.extend(item for item in page_items if isinstance(item, dict))

            has_more = bool(resp.get("has_more"))
            next_cursor = resp.get("next_cursor")
            if not has_more or next_cursor is None:
                break
            next_cursor_int = int(next_cursor)
            if next_cursor_int in seen_cursors:
                break
            seen_cursors.add(next_cursor_int)
            cursor = next_cursor_int

        # 按 (table_schema, logical_table) 去重，保留最后一条
        deduped: dict[tuple[str, str], dict[str, Any]] = {}
        for item in all_items:
            schema_name = str(item.get("table_schema") or "public").strip() or "public"
            logical_table = str(item.get("logical_table") or "").strip()
            if not logical_table:
                continue
            deduped[(schema_name, logical_table)] = item

        records = list(deduped.values())
        sharded_groups = sum(1 for r in records if int(r.get("shard_count") or 1) > 1)

        # 生成 Embedding，异常或维度不合法时降级为 None
        embeddings: list[list[float] | None] = [None] * len(records)
        embedding_degraded = False
        if records:
            embed_texts = [_build_embedding_text(r) for r in records]
            client = EmbeddingClient()
            try:
                raw_vectors = await client.embed_texts(embed_texts)
                if len(raw_vectors) != len(records):
                    raise RuntimeError("Embedding 返回数量与表数量不一致")
                for idx, vec in enumerate(raw_vectors):
                    if _is_valid_embedding(vec, settings.embedding_dim):
                        embeddings[idx] = [float(x) for x in vec]
                    else:
                        embedding_degraded = True
            except Exception as exc:
                logger.warning(
                    "数据源 %s 目录同步 Embedding 降级为纯元数据: %s",
                    datasource_id,
                    exc,
                )
                embedding_degraded = True
            finally:
                await client.aclose()

        def _sync_tx(conn: Any) -> int:
            upsert_sql = """
                INSERT INTO datasource_table_catalog (
                    workspace_id,
                    datasource_id,
                    table_schema,
                    logical_table,
                    sample_table,
                    shard_count,
                    shard_pattern_candidate,
                    shard_rule_hint,
                    table_comment,
                    columns_summary_json,
                    embedding,
                    updated_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::vector, NOW())
                ON CONFLICT (datasource_id, table_schema, logical_table)
                DO UPDATE SET
                    workspace_id = EXCLUDED.workspace_id,
                    sample_table = EXCLUDED.sample_table,
                    shard_count = EXCLUDED.shard_count,
                    shard_pattern_candidate = EXCLUDED.shard_pattern_candidate,
                    shard_rule_hint = COALESCE(
                        NULLIF(datasource_table_catalog.shard_rule_hint, ''),
                        EXCLUDED.shard_rule_hint
                    ),
                    table_comment = EXCLUDED.table_comment,
                    columns_summary_json = EXCLUDED.columns_summary_json,
                    embedding = COALESCE(EXCLUDED.embedding, datasource_table_catalog.embedding),
                    updated_at = NOW()
            """
            active_keys: list[str] = []
            with conn.cursor() as cur:
                for idx, item in enumerate(records):
                    table_schema = str(item.get("table_schema") or "public").strip() or "public"
                    logical_table = str(item.get("logical_table") or "").strip()
                    sample_table = str(item.get("sample_table") or logical_table).strip()
                    shard_count = max(1, int(item.get("shard_count") or 1))
                    shard_pattern = item.get("shard_pattern_candidate")
                    raw_shard_rule_hint = item.get("shard_rule_hint")
                    shard_rule_hint = (
                        (_sanitize_text(raw_shard_rule_hint, 200) or None)
                        if raw_shard_rule_hint is not None
                        else None
                    )
                    table_comment = item.get("table_comment")
                    cols_summary = _normalize_columns_summary(
                        item.get("columns_summary") or item.get("columns_summary_json") or []
                    )
                    vec = embeddings[idx]
                    vec_literal = to_pgvector_literal(vec) if vec is not None else None

                    cur.execute(
                        upsert_sql,
                        (
                            workspace_id,
                            datasource_id,
                            table_schema,
                            logical_table,
                            sample_table,
                            shard_count,
                            shard_pattern,
                            shard_rule_hint,
                            table_comment,
                            Jsonb(cols_summary),
                            vec_literal,
                        ),
                    )
                    active_keys.append(f"{table_schema}::{logical_table}")

                if active_keys:
                    cur.execute(
                        """
                        DELETE FROM datasource_table_catalog
                        WHERE datasource_id = %s
                          AND NOT ((table_schema || '::' || logical_table) = ANY(%s))
                        """,
                        (datasource_id, active_keys),
                    )
                else:
                    cur.execute(
                        "DELETE FROM datasource_table_catalog WHERE datasource_id = %s",
                        (datasource_id,),
                    )
                return int(cur.rowcount or 0)

        deleted_stale = await db.run_in_transaction(_sync_tx)
        return {
            "ok": True,
            "datasource_id": datasource_id,
            "logical_tables": len(records),
            "sharded_groups": sharded_groups,
            "deleted_stale": deleted_stale,
            "embedding_degraded": embedding_degraded,
        }


def _lexical_score(query_tokens: list[str], row: dict[str, Any]) -> float:
    if not query_tokens:
        return 0.0
    haystack = " ".join(
        [
            str(row.get("logical_table") or ""),
            str(row.get("table_comment") or ""),
            str(row.get("business_meaning") or ""),
        ]
    ).lower()
    hits = sum(1 for tok in query_tokens if tok in haystack)
    return hits / max(1, len(query_tokens))


async def search_relevant_schema(
    workspace_id: int,
    query: str,
    datasource_ids: list[int],
    top_k: int = 8,
) -> list[dict[str, Any]]:
    """按工作区与授权数据源检索最相关的表级语义目录。"""
    if not datasource_ids or top_k <= 0:
        return []

    query_vec: list[float] | None = None
    if query.strip():
        client = EmbeddingClient()
        try:
            vecs = await client.embed_texts([query.strip()])
            if vecs and _is_valid_embedding(vecs[0], settings.embedding_dim):
                query_vec = [float(x) for x in vecs[0]]
        except Exception as exc:
            logger.debug("search_relevant_schema Embedding 不可用，降级词法检索: %s", exc)
        finally:
            await client.aclose()

    rows: list[dict[str, Any]] = []
    if query_vec is not None:
        vec_literal = to_pgvector_literal(query_vec)
        try:
            rows = await db.fetch_all(
                """
                SELECT
                    id,
                    workspace_id,
                    datasource_id,
                    table_schema,
                    logical_table,
                    sample_table,
                    shard_count,
                    shard_pattern_candidate,
                    shard_rule_hint,
                    table_comment,
                    business_meaning,
                    join_hints_json,
                    columns_summary_json,
                    is_core_table,
                    CASE
                        WHEN embedding IS NOT NULL
                        THEN 1.0 - (embedding <=> %s::vector)
                        ELSE 0.0
                    END AS vector_score
                FROM datasource_table_catalog
                WHERE workspace_id = %s
                  AND datasource_id = ANY(%s)
                ORDER BY
                    (CASE WHEN embedding IS NOT NULL THEN 1.0 - (embedding <=> %s::vector) ELSE 0.0 END)
                    + (CASE WHEN is_core_table THEN 0.15 ELSE 0.0 END) DESC,
                    id ASC
                LIMIT %s
                """,
                (vec_literal, workspace_id, datasource_ids, vec_literal, max(top_k * 3, 24)),
            )
        except Exception as exc:
            logger.warning("pgvector 检索失败，降级词法检索: %s", exc)
            rows = []

    if not rows:
        rows = await db.fetch_all(
            """
            SELECT
                id,
                workspace_id,
                datasource_id,
                table_schema,
                logical_table,
                sample_table,
                shard_count,
                shard_pattern_candidate,
                shard_rule_hint,
                table_comment,
                business_meaning,
                join_hints_json,
                columns_summary_json,
                is_core_table,
                0.0 AS vector_score
            FROM datasource_table_catalog
            WHERE workspace_id = %s
              AND datasource_id = ANY(%s)
            ORDER BY is_core_table DESC, id ASC
            LIMIT %s
            """,
            (workspace_id, datasource_ids, max(top_k * 4, 40)),
        )

    tokens = [tok.lower() for tok in _TOKEN_RE.findall(query or "") if len(tok) >= 2]
    scored: list[tuple[float, dict[str, Any]]] = []
    for row in rows:
        vec_score = float(row.get("vector_score") or 0.0)
        lex_score = _lexical_score(tokens, row)
        core_boost = 0.15 if row.get("is_core_table") else 0.0
        total_score = vec_score * 0.65 + lex_score * 0.35 + core_boost
        row["score"] = round(total_score, 4)
        scored.append((total_score, row))

    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [item for _, item in scored[:top_k]]


def format_schema_hints_for_prompt(items: list[dict[str, Any]], max_chars: int = 2800) -> str:
    """将表级语义目录格式化为紧凑、防注入、限长的 Prompt 上下文。"""
    if not items or max_chars <= 0:
        return ""

    lines: list[str] = []
    current_len = 0
    for item in items:
        schema_name = _sanitize_text(item.get("table_schema") or "public", 40)
        logical_table = _sanitize_text(item.get("logical_table") or "", 80)
        if not logical_table:
            continue

        shard_count = int(item.get("shard_count") or 1)
        shard_part = f" [分表x{shard_count}]" if shard_count > 1 else ""
        core_part = " [核心]" if item.get("is_core_table") else ""

        comment = _sanitize_text(item.get("table_comment"), 100)
        meaning = _sanitize_text(item.get("business_meaning"), 120)
        shard_hint = _sanitize_text(item.get("shard_rule_hint"), 80)

        desc_parts = [p for p in (meaning, comment) if p]
        desc = " / ".join(desc_parts)
        if shard_hint:
            desc = f"{desc} (分片提示: {shard_hint})" if desc else f"分片提示: {shard_hint}"

        cols = item.get("columns_summary_json") or item.get("columns_summary") or []
        selected_cols = _select_priority_columns(cols, limit=12)
        col_labels = [_format_column_label(col, comment_max_len=24) for col in selected_cols]
        col_str = f" 字段: {', '.join(col_labels)}" if col_labels else ""

        line = f"- {schema_name}.{logical_table}{core_part}{shard_part}"
        if desc:
            line += f": {desc}"
        if col_str:
            line += f" |{col_str}"

        if current_len + len(line) + 1 > max_chars:
            break
        lines.append(line)
        current_len += len(line) + 1

    return "\n".join(lines)
