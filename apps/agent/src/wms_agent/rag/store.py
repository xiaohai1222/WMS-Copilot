"""知识库原文溯源查询（供 Phase 4 GET /api/kb/chunks/{chunk_id} 与前端高亮抽屉直接调用）。"""

from __future__ import annotations

from typing import Any

from wms_agent.db import db


async def get_chunk_detail(chunk_uid: str) -> dict[str, Any] | None:
    """按 chunk_uid 查询完整文档原文、父级完整小节、子级命中片段与精确高亮起止偏移。"""
    cleaned = chunk_uid.strip()
    if not cleaned:
        return None

    sql = """
        SELECT
            c.chunk_uid,
            c.document_id,
            d.doc_key,
            c.doc_title,
            c.section_title,
            d.category,
            d.version,
            c.parent_content,
            c.child_content,
            c.char_start,
            c.char_end,
            d.raw_content,
            c.metadata
        FROM kb_chunks c
        JOIN kb_documents d ON c.document_id = d.id
        WHERE c.chunk_uid = %s
        LIMIT 1
    """
    row = await db.fetch_one(sql, (cleaned,))
    if row is None:
        return None

    raw = row["raw_content"]
    start = int(row["char_start"])
    end = int(row["char_end"])
    highlight_verified = raw[start:end] == row["child_content"]

    return {
        **row,
        "highlight_verified": highlight_verified,
    }
