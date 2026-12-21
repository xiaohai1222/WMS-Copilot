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
_CN_STOPWORD_RE = re.compile(
    r"(?:查一下|什么|多少|查询|请|帮我|一下|以及|或者|的|了|和|是|在|有|与|及|吗|呢|啊|吧|查)"
)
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


def _normalize_table_name(name: str) -> str:
    lowered = (name or "").strip().lower()
    if lowered.startswith("tb_"):
        return lowered[3:]
    if lowered.startswith("t_"):
        return lowered[2:]
    return lowered


def _extract_query_tokens_with_exact(
    query: str, *, max_tokens: int = 12
) -> tuple[list[str], set[str]]:
    if not query or max_tokens <= 0:
        return [], set()
    full_en_tokens: list[str] = []
    seen_full_en: set[str] = set()
    cn_tokens: list[str] = []
    seen_cn: set[str] = set()
    split_en_tokens: list[str] = []
    seen_split_en: set[str] = set()
    num_tokens: list[str] = []
    seen_num: set[str] = set()
    exact_candidates: set[str] = set()

    def _add(tok: str, bucket: str, *, is_exact_candidate: bool = False) -> None:
        if len(tok) < 2:
            return
        if tok.isdigit():
            if tok not in seen_num:
                seen_num.add(tok)
                num_tokens.append(tok)
        elif bucket == "full_en":
            if tok not in seen_full_en:
                seen_full_en.add(tok)
                full_en_tokens.append(tok)
        elif bucket == "cn":
            if tok not in seen_cn:
                seen_cn.add(tok)
                cn_tokens.append(tok)
        else:
            if tok not in seen_split_en:
                seen_split_en.add(tok)
                split_en_tokens.append(tok)
        if is_exact_candidate:
            exact_candidates.add(tok)

    for raw_tok in _TOKEN_RE.findall(query):
        if _CHINESE_CHAR_RE.search(raw_tok):
            for sub in _CN_STOPWORD_RE.split(raw_tok):
                if len(sub) >= 2:
                    _add(sub, "cn", is_exact_candidate=True)
                    for i in range(len(sub) - 1):
                        _add(sub[i : i + 2], "cn", is_exact_candidate=False)
        else:
            lower_tok = raw_tok.lower()
            _add(lower_tok, "full_en", is_exact_candidate=True)
            if lower_tok.startswith(("tb_", "t_")):
                _add(_normalize_table_name(lower_tok), "full_en", is_exact_candidate=True)
            snake = _CAMEL_SPLIT_RE.sub(r"\1_\2", raw_tok).lower()
            for part in snake.split("_"):
                if part != lower_tok:
                    _add(part, "split_en", is_exact_candidate=False)

    merged: list[str] = []
    seen_all: set[str] = set()
    for tok in [*full_en_tokens, *cn_tokens, *split_en_tokens, *num_tokens]:
        if tok not in seen_all:
            seen_all.add(tok)
            merged.append(tok)
            if len(merged) >= max_tokens:
                break
    return merged, exact_candidates & set(merged)


def _extract_query_tokens(query: str, *, max_tokens: int = 12) -> list[str]:
    tokens, _ = _extract_query_tokens_with_exact(query, max_tokens=max_tokens)
    return tokens


def _score_lexical_details(
    query_tokens: list[str],
    row: dict[str, Any],
    *,
    exact_candidates: set[str] | None = None,
) -> tuple[float, bool]:
    if not query_tokens:
        return 0.0, False

    logical_table = str(row.get("logical_table") or "")
    logical_lower = logical_table.strip().lower()
    norm_lower = _normalize_table_name(logical_lower)

    table_haystack = " ".join(
        [
            logical_lower,
            norm_lower,
            str(row.get("table_comment") or "").lower(),
            str(row.get("business_meaning") or "").lower(),
        ]
    )
    table_hits = sum(1 for tok in query_tokens if tok in table_haystack)
    table_score = table_hits / len(query_tokens)

    raw_cols = row.get("columns_summary_json") or row.get("columns_summary")
    col_parts: list[str] = []
    for col in _normalize_columns_summary(raw_cols):
        name = col["name"]
        col_parts.append(name.lower())
        col_parts.append(_CAMEL_SPLIT_RE.sub(r"\1_\2", name).replace("_", " ").lower())
        if col["comment"]:
            col_parts.append(col["comment"].lower())
    col_haystack = " ".join(col_parts)
    col_hits = sum(1 for tok in query_tokens if tok in col_haystack)
    col_score = col_hits / len(query_tokens)

    lex_score = table_score * 0.75 + col_score * 0.25
    candidates = exact_candidates if exact_candidates is not None else set(query_tokens)
    exact_raw_match = any(tok == logical_lower for tok in candidates if tok)
    exact_norm_match = any(tok == norm_lower for tok in candidates if tok)
    exact_match = exact_raw_match or exact_norm_match
    return lex_score, exact_match


def _lexical_score(query_tokens: list[str], row: dict[str, Any]) -> float:
    score, _ = _score_lexical_details(query_tokens, row)
    return score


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

    tokens, exact_candidates = _extract_query_tokens_with_exact(query or "")
    non_numeric = [t for t in tokens if len(t) >= 2 and not t.isdigit()]
    numeric = [t for t in tokens if len(t) >= 2 and t.isdigit()]
    recall_tokens = (non_numeric + numeric)[:8]

    lex_rows: list[dict[str, Any]] = []
    if recall_tokens:
        like_patterns = [
            "%" + tok.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            for tok in recall_tokens
        ]
        table_cond = " OR ".join(
            [
                "(logical_table ILIKE %s ESCAPE '\\' OR COALESCE(table_comment, '') ILIKE %s ESCAPE '\\' OR COALESCE(business_meaning, '') ILIKE %s ESCAPE '\\')"
                for _ in like_patterns
            ]
        )
        col_cond = " OR ".join(
            ["COALESCE(columns_summary_json::text, '') ILIKE %s ESCAPE '\\'" for _ in like_patterns]
        )
        table_params = [p for pat in like_patterns for p in (pat, pat, pat)]
        exact_raw_terms = list(dict.fromkeys(t.lower() for t in exact_candidates if t))
        exact_norm_terms = list(
            dict.fromkeys(_normalize_table_name(t) for t in exact_candidates if _normalize_table_name(t))
        )
        sql_params = tuple(
            [
                workspace_id,
                datasource_ids,
                exact_raw_terms,
                exact_norm_terms,
                *table_params,
                *like_patterns,
                exact_raw_terms,
                exact_norm_terms,
                *table_params,
            ]
        )
        try:
            lex_rows = await db.fetch_all(
                f"""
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
                  AND (
                      LOWER(logical_table) = ANY(%s)
                      OR REGEXP_REPLACE(LOWER(logical_table), '^(tb_|t_)', '') = ANY(%s)
                      OR ({table_cond})
                      OR ({col_cond})
                  )
                ORDER BY
                    (CASE
                        WHEN LOWER(logical_table) = ANY(%s) THEN 2
                        WHEN REGEXP_REPLACE(LOWER(logical_table), '^(tb_|t_)', '') = ANY(%s) THEN 1
                        ELSE 0
                    END) DESC,
                    (CASE WHEN ({table_cond}) THEN 1 ELSE 0 END) DESC,
                    is_core_table DESC,
                    LENGTH(logical_table) ASC,
                    id ASC
                LIMIT 30
                """,
                sql_params,
            )
        except Exception as exc:
            logger.warning("SQL 词法回捞失败，忽略回捞: %s", exc)
            lex_rows = []

    merged_map: dict[tuple[Any, ...], dict[str, Any]] = {}
    for row in [*rows, *lex_rows]:
        row_id = row.get("id")
        key = (
            ("id", row_id)
            if row_id is not None
            else (row.get("datasource_id"), row.get("table_schema"), row.get("logical_table"))
        )
        existing = merged_map.get(key)
        if existing is None or float(row.get("vector_score") or 0.0) > float(existing.get("vector_score") or 0.0):
            merged_map[key] = row

    merged_rows = list(merged_map.values())
    if not merged_rows:
        merged_rows = await db.fetch_all(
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

    scored: list[tuple[tuple[float, int, int], dict[str, Any]]] = []
    for row in merged_rows:
        vec_score = float(row.get("vector_score") or 0.0)
        lex_score, exact_match = _score_lexical_details(
            tokens, row, exact_candidates=exact_candidates
        )
        logical_lower = str(row.get("logical_table") or "").strip().lower()
        exact_raw_hit = any(tok == logical_lower for tok in exact_candidates if tok)
        exact_boost = 0.32 if exact_raw_hit else (0.26 if exact_match else 0.0)
        core_boost = 0.15 if row.get("is_core_table") else 0.0
        total_score = max(vec_score * 0.60 + lex_score * 0.40, lex_score * 0.75) + exact_boost + core_boost
        row["score"] = round(total_score, 4)
        sort_key = (
            total_score,
            -len(str(row.get("logical_table") or "")),
            -(int(row.get("id") or 0)),
        )
        scored.append((sort_key, row))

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
