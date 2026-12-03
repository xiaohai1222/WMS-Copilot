"""企业级 Hybrid RAG + Rerank 检索引擎（支持 vector_only / hybrid / hybrid_rerank 三模式对比）。"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field
from rank_bm25 import BM25Okapi

from wms_agent.config import settings
from wms_agent.db import db, to_pgvector_literal
from wms_agent.rag.chunker import tokenize_for_bm25
from wms_agent.rag.clients import EmbeddingClient, RerankClient, embedding_client, rerank_client

RetrievalMode = Literal["vector_only", "hybrid", "hybrid_rerank"]


class CitationChunk(BaseModel):
    """结构化检索结果与前端原文高亮溯源模型。"""

    index: int = Field(description="回答角标编号（1-based，对应 [1][2]）")
    chunk_uid: str
    document_id: int
    doc_key: str
    doc_title: str
    section_title: str
    category: str
    child_content: str = Field(description="命中子块原文（供前端高亮定位）")
    parent_content: str = Field(description="所属完整父级小节（供注入 LLM 防断章取义）")
    char_start: int
    char_end: int
    vector_score: float | None = None
    vector_rank: int | None = None
    bm25_score: float | None = None
    bm25_rank: int | None = None
    rrf_score: float | None = None
    rerank_score: float | None = None
    retrieval_mode: RetrievalMode
    rerank_applied: bool = False


class HybridRetriever:
    """支持 A/B 对比评测的混合检索器（pgvector + 中文 BM25 + RRF + Rerank）。"""

    def __init__(
        self,
        embedder: EmbeddingClient | None = None,
        reranker: RerankClient | None = None,
    ) -> None:
        self._embedder = embedder or embedding_client
        self._reranker = reranker or rerank_client
        self._bm25_cache_rows: list[dict[str, Any]] | None = None
        self._bm25_index: BM25Okapi | None = None

    def invalidate_cache(self) -> None:
        """知识库重新入库后清理内存 BM25 索引缓存。"""
        self._bm25_cache_rows = None
        self._bm25_index = None

    async def _ensure_bm25_index(self) -> tuple[list[dict[str, Any]], BM25Okapi | None]:
        """懒加载 kb_chunks 的预分词文本并构建内存 BM25 索引。"""
        if self._bm25_cache_rows is not None and self._bm25_index is not None:
            return self._bm25_cache_rows, self._bm25_index

        sql = """
            SELECT
                c.chunk_uid,
                c.document_id,
                d.doc_key,
                c.doc_title,
                c.section_title,
                d.category,
                c.parent_content,
                c.child_content,
                c.char_start,
                c.char_end,
                c.fts_tokens
            FROM kb_chunks c
            JOIN kb_documents d ON c.document_id = d.id
            ORDER BY c.id ASC
        """
        rows = await db.fetch_all(sql)
        if not rows:
            self._bm25_cache_rows = []
            self._bm25_index = None
            return [], None

        corpus = [
            (row.get("fts_tokens") or "").split() or ["_empty_"]
            for row in rows
        ]
        self._bm25_cache_rows = rows
        self._bm25_index = BM25Okapi(corpus)
        return rows, self._bm25_index

    async def _search_vector(
        self,
        query: str,
        top_k: int,
        category: str | None = None,
    ) -> list[dict[str, Any]]:
        """基于 pgvector HNSW 余弦距离执行稠密向量召回。"""
        query_vec = await self._embedder.embed_query(query)
        vec_lit = to_pgvector_literal(query_vec)

        params: list[Any] = [vec_lit]
        cat_filter = ""
        if category and category.strip():
            cat_filter = "WHERE d.category = %s"
            params.append(category.strip())
        params.extend([vec_lit, top_k])

        sql = f"""
            SELECT
                c.chunk_uid,
                c.document_id,
                d.doc_key,
                c.doc_title,
                c.section_title,
                d.category,
                c.parent_content,
                c.child_content,
                c.char_start,
                c.char_end,
                1 - (c.embedding <=> %s::vector) AS vector_score
            FROM kb_chunks c
            JOIN kb_documents d ON c.document_id = d.id
            {cat_filter}
            ORDER BY c.embedding <=> %s::vector ASC
            LIMIT %s
        """
        return await db.fetch_all(sql, params)

    async def _search_bm25(
        self,
        query: str,
        top_k: int,
        category: str | None = None,
    ) -> list[dict[str, Any]]:
        """基于预分词 BM25Okapi 执行稀疏关键词与业务编码精准召回。"""
        rows, bm25 = await self._ensure_bm25_index()
        if not rows or bm25 is None:
            return []

        q_tokens = tokenize_for_bm25(query)
        if not q_tokens:
            return []

        scores = bm25.get_scores(q_tokens)
        cat_clean = category.strip() if category else None

        scored: list[tuple[float, dict[str, Any]]] = []
        for row, score in zip(rows, scores, strict=True):
            if cat_clean and row.get("category") != cat_clean:
                continue
            f_score = float(score)
            if f_score > 0.0:
                scored.append((f_score, row))

        scored.sort(key=lambda item: item[0], reverse=True)
        result: list[dict[str, Any]] = []
        for f_score, row in scored[:top_k]:
            result.append({**row, "bm25_score": round(f_score, 6)})
        return result

    async def search(
        self,
        query: str,
        mode: RetrievalMode = "hybrid_rerank",
        top_n: int | None = None,
        category: str | None = None,
        vector_top_k: int | None = None,
        bm25_top_k: int | None = None,
        rrf_k: int | None = None,
        deduplicate_parent: bool = True,
    ) -> list[CitationChunk]:
        """执行知识库检索，返回按相关性排序且附带原文高亮定位信息的 CitationChunk 列表。"""
        cleaned_query = query.strip()
        if not cleaned_query:
            return []

        final_top_n = top_n or settings.rag_rerank_top_n
        v_top_k = vector_top_k or settings.rag_vector_top_k
        b_top_k = bm25_top_k or settings.rag_bm25_top_k
        k_const = rrf_k or settings.rag_rrf_k

        # 1. Baseline 对照组：纯向量检索
        vec_hits = await self._search_vector(
            query=cleaned_query,
            top_k=max(v_top_k, final_top_n * 2),
            category=category,
        )
        if mode == "vector_only":
            ordered_candidates = [
                {
                    **row,
                    "vector_score": round(float(row["vector_score"]), 6),
                    "vector_rank": rank,
                    "bm25_score": None,
                    "bm25_rank": None,
                    "rrf_score": None,
                    "rerank_score": None,
                }
                for rank, row in enumerate(vec_hits, start=1)
            ]
            return self._finalize_citations(
                candidates=ordered_candidates,
                top_n=final_top_n,
                mode=mode,
                rerank_applied=False,
                deduplicate_parent=deduplicate_parent,
            )

        # 2. 混合检索：pgvector + BM25 -> RRF 倒数排名融合
        bm25_hits = await self._search_bm25(
            query=cleaned_query,
            top_k=b_top_k,
            category=category,
        )

        merged: dict[str, dict[str, Any]] = {}
        for rank, row in enumerate(vec_hits, start=1):
            uid = row["chunk_uid"]
            entry = merged.setdefault(uid, {**row})
            entry["vector_score"] = round(float(row["vector_score"]), 6)
            entry["vector_rank"] = rank
            entry["rrf_score"] = entry.get("rrf_score", 0.0) + 1.0 / (k_const + rank)

        for rank, row in enumerate(bm25_hits, start=1):
            uid = row["chunk_uid"]
            entry = merged.setdefault(uid, {**row})
            entry["bm25_score"] = round(float(row["bm25_score"]), 6)
            entry["bm25_rank"] = rank
            entry["rrf_score"] = entry.get("rrf_score", 0.0) + 1.0 / (k_const + rank)

        rrf_candidates = sorted(
            merged.values(),
            key=lambda x: (
                float(x.get("rrf_score", 0.0)),
                float(x.get("vector_score") or 0.0),
            ),
            reverse=True,
        )
        for c in rrf_candidates:
            c["rrf_score"] = round(float(c.get("rrf_score", 0.0)), 6)

        if mode == "hybrid" or not rrf_candidates:
            return self._finalize_citations(
                candidates=rrf_candidates,
                top_n=final_top_n,
                mode=mode,
                rerank_applied=False,
                deduplicate_parent=deduplicate_parent,
            )

        # 3. 精排阶段：送入 Cross-Encoder Reranker（qwen3.7-text-rerank）
        rerank_pool_size = min(len(rrf_candidates), max(final_top_n * 3, 12))
        rerank_pool = rrf_candidates[:rerank_pool_size]
        rerank_docs = [
            f"【{c['doc_title']} - {c['section_title']}】\n{c['child_content']}"
            for c in rerank_pool
        ]

        rerank_items, applied = await self._reranker.rerank(
            query=cleaned_query,
            documents=rerank_docs,
            top_n=rerank_pool_size,
        )

        reranked_candidates: list[dict[str, Any]] = []
        for item in rerank_items:
            cand = dict(rerank_pool[item.index])
            cand["rerank_score"] = round(item.score, 6) if applied else None
            reranked_candidates.append(cand)

        return self._finalize_citations(
            candidates=reranked_candidates,
            top_n=final_top_n,
            mode=mode,
            rerank_applied=applied,
            deduplicate_parent=deduplicate_parent,
        )

    @staticmethod
    def _finalize_citations(
        candidates: list[dict[str, Any]],
        top_n: int,
        mode: RetrievalMode,
        rerank_applied: bool,
        deduplicate_parent: bool,
    ) -> list[CitationChunk]:
        """按父小节去重并封装为带 [1][2] 序号的标准 CitationChunk 列表。"""
        selected: list[CitationChunk] = []
        seen_parents: set[tuple[str, str]] = set()

        for cand in candidates:
            parent_key = (str(cand["doc_key"]), str(cand["section_title"]))
            if deduplicate_parent and parent_key in seen_parents:
                continue
            seen_parents.add(parent_key)

            selected.append(
                CitationChunk(
                    index=len(selected) + 1,
                    chunk_uid=str(cand["chunk_uid"]),
                    document_id=int(cand["document_id"]),
                    doc_key=str(cand["doc_key"]),
                    doc_title=str(cand["doc_title"]),
                    section_title=str(cand["section_title"]),
                    category=str(cand["category"]),
                    child_content=str(cand["child_content"]),
                    parent_content=str(cand["parent_content"]),
                    char_start=int(cand["char_start"]),
                    char_end=int(cand["char_end"]),
                    vector_score=cand.get("vector_score"),
                    vector_rank=cand.get("vector_rank"),
                    bm25_score=cand.get("bm25_score"),
                    bm25_rank=cand.get("bm25_rank"),
                    rrf_score=cand.get("rrf_score"),
                    rerank_score=cand.get("rerank_score"),
                    retrieval_mode=mode,
                    rerank_applied=rerank_applied,
                )
            )
            if len(selected) >= top_n:
                break

        return selected


retriever = HybridRetriever()
