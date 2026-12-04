"""知识库离线幂等入库管道：扫描 data/kb_docs/*.md -> 父子分块 -> Embedding -> 写入 PostgreSQL。"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from psycopg import Connection

from wms_agent.config import settings
from wms_agent.db import db, to_pgvector_literal
from wms_agent.rag.chunker import (
    ChunkDraft,
    ParsedDocument,
    build_parent_child_chunks,
    parse_markdown_file,
)
from wms_agent.rag.clients import EmbeddingClient, embedding_client
from wms_agent.rag.kb_safety import (
    MAX_KB_DOC_BYTES,
    is_symlink_or_reparse_point,
    list_safe_kb_markdown_files,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("wms_agent.rag.ingest")


@dataclass(slots=True)
class IngestSummary:
    """入库统计摘要。"""

    docs_processed: int
    chunks_written: int
    doc_details: list[dict[str, Any]]


def _upsert_document_and_chunks_tx(
    conn: Connection[Any],
    doc: ParsedDocument,
    chunks: list[ChunkDraft],
    vectors: list[list[float]],
) -> int:
    """单事务原子替换单篇文档及其全部分块，确保重复入库严格幂等。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO kb_documents (doc_key, doc_title, category, version, raw_content, updated_at)
            VALUES (%s, %s, %s, %s, %s, NOW())
            ON CONFLICT (doc_key) DO UPDATE SET
                doc_title = EXCLUDED.doc_title,
                category = EXCLUDED.category,
                version = EXCLUDED.version,
                raw_content = EXCLUDED.raw_content,
                updated_at = NOW()
            RETURNING id
            """,
            (doc.doc_key, doc.doc_title, doc.category, doc.version, doc.raw_content),
        )
        doc_row = cur.fetchone()
        assert doc_row is not None
        document_id = int(doc_row["id"])

        # 清空旧分块后写入最新分块（受外键与单事务保护，绝不出现半截状态）
        cur.execute("DELETE FROM kb_chunks WHERE document_id = %s", (document_id,))

        insert_sql = """
            INSERT INTO kb_chunks (
                chunk_uid,
                document_id,
                doc_title,
                section_title,
                parent_content,
                child_content,
                char_start,
                char_end,
                embedding,
                fts_tokens,
                metadata
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::vector, %s, %s::jsonb)
        """
        for chunk, vec in zip(chunks, vectors, strict=True):
            cur.execute(
                insert_sql,
                (
                    chunk.chunk_uid,
                    document_id,
                    chunk.doc_title,
                    chunk.section_title,
                    chunk.parent_content,
                    chunk.child_content,
                    chunk.char_start,
                    chunk.char_end,
                    to_pgvector_literal(vec),
                    chunk.fts_tokens,
                    json.dumps(chunk.metadata, ensure_ascii=False),
                ),
            )

    return len(chunks)


async def ingest_directory(
    docs_dir: Path | None = None,
    embedder: EmbeddingClient | None = None,
) -> IngestSummary:
    """批量扫描并幂等入库指定目录下的全部 Markdown 知识库文档。"""
    target_dir = docs_dir or settings.kb_docs_dir
    client = embedder or embedding_client

    if not target_dir.is_dir():
        raise FileNotFoundError(f"知识库目录不存在: {target_dir}")

    md_files = list_safe_kb_markdown_files(target_dir)
    if not md_files:
        raise FileNotFoundError(f"知识库目录下未发现合规 .md 文件: {target_dir}")

    total_chunks = 0
    doc_details: list[dict[str, Any]] = []

    for md_path in md_files:
        if is_symlink_or_reparse_point(md_path):
            logger.warning("安全拦截：跳过符号链接知识库文件 [%s]", md_path.name)
            continue
        if md_path.stat().st_size > MAX_KB_DOC_BYTES:
            logger.warning("安全拦截：跳过超过 2MB 的知识库文件 [%s]", md_path.name)
            continue
        doc = parse_markdown_file(md_path)
        chunks = build_parent_child_chunks(
            doc=doc,
            child_max_chars=settings.rag_child_max_chars,
            child_overlap_chars=settings.rag_child_overlap_chars,
        )

        # 严格校验原文高亮偏移无任何漂移
        for c in chunks:
            sliced = doc.raw_content[c.char_start : c.char_end]
            if sliced != c.child_content:
                raise AssertionError(
                    f"分块偏移校验失败 [{c.chunk_uid}]: 原文切片与 child_content 不一致"
                )

        logger.info(
            "正在向量化文档 [%s] (%s)，共 %d 个子块...",
            doc.doc_key,
            doc.doc_title,
            len(chunks),
        )
        vectors = await client.embed_texts([c.embedding_text for c in chunks])

        written = await db.run_in_transaction(
            lambda conn, _doc=doc, _chunks=chunks, _vecs=vectors: _upsert_document_and_chunks_tx(
                conn, _doc, _chunks, _vecs
            )
        )
        total_chunks += written
        doc_details.append(
            {
                "doc_key": doc.doc_key,
                "doc_title": doc.doc_title,
                "category": doc.category,
                "version": doc.version,
                "chunks": written,
            }
        )
        logger.info("文档 [%s] 入库完成，写入 %d 个分块。", doc.doc_key, written)

    return IngestSummary(
        docs_processed=len(md_files),
        chunks_written=total_chunks,
        doc_details=doc_details,
    )


def main() -> None:
    """命令行入口：python -m wms_agent.rag.ingest 或 wms-ingest。"""
    try:
        summary = asyncio.run(ingest_directory())
        print(
            json.dumps(
                {
                    "ok": True,
                    "docs_processed": summary.docs_processed,
                    "chunks_written": summary.chunks_written,
                    "details": summary.doc_details,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    finally:
        db.close()


if __name__ == "__main__":
    main()
