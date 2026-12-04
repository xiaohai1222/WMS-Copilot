"""企业级 Hybrid RAG + Rerank 检索引擎（支持 vector_only / hybrid / hybrid_rerank 三模式对比）。"""

from __future__ import annotations

import asyncio
import re
from collections import OrderedDict
from time import monotonic
from typing import Any, Literal

from pydantic import BaseModel, Field
from rank_bm25 import BM25Okapi

from wms_agent.config import settings
from wms_agent.db import db, to_pgvector_literal
from wms_agent.rag.chunker import tokenize_for_bm25
from wms_agent.rag.clients import EmbeddingClient, RerankClient, embedding_client, rerank_client

RetrievalMode = Literal["vector_only", "hybrid", "hybrid_rerank"]
_CacheKey = tuple[Any, ...]


def _normalize_query(query: str) -> str:
    """规范化检索串用于缓存键（折叠连续空白并小写，提升高频规则命中率）。"""
    return re.sub(r"\s+", " ", query.strip()).lower()


def _consume_task_exception(task: asyncio.Task[Any]) -> None:
    """吸收后台预热任务的取消/异常，避免事件循环报未检索异常警告。"""
    if task.cancelled():
        return
    try:
        task.exception()
    except Exception:
        pass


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
        cache_ttl_seconds: float | None = None,
        cache_max_size: int | None = None,
    ) -> None:
        self._embedder = embedder or embedding_client
        self._reranker = reranker or rerank_client
        self._bm25_cache_rows: list[dict[str, Any]] | None = None
        self._bm25_index: BM25Okapi | None = None
        self._cache_ttl_seconds = (
            settings.rag_cache_ttl_seconds
            if cache_ttl_seconds is None
            else float(cache_ttl_seconds)
        )
        self._cache_max_size = (
            settings.rag_cache_max_size
            if cache_max_size is None
            else int(cache_max_size)
        )
        self._search_cache: OrderedDict[_CacheKey, tuple[float, list[CitationChunk]]] = (
            OrderedDict()
        )
        self._inflight: dict[
            _CacheKey, tuple[asyncio.AbstractEventLoop, asyncio.Task[list[CitationChunk]]]
        ] = {}
        self.cache_hits: int = 0
        self.cache_misses: int = 0

    def clear_cache(self) -> None:
        """清空检索结果 TTL 内存缓存并取消未完成的后台预热任务（供测试隔离或热清理）。"""
        self._search_cache.clear()
        self.cache_hits = 0
        self.cache_misses = 0
        for _key, (_loop, task) in list(self._inflight.items()):
            if not task.done():
                task.cancel()
        self._inflight.clear()

    def invalidate_cache(self) -> None:
        """知识库重新入库后清理内存 BM25 索引缓存与检索结果 TTL 缓存。"""
        self._bm25_cache_rows = None
        self._bm25_index = None
        self.clear_cache()

    def cancel_inflight(self, cache_key: _CacheKey | None) -> None:
        """温和取消指定缓存键对应的未完成预热任务。"""
        if cache_key is None:
            return
        entry = self._inflight.pop(cache_key, None)
        if entry is not None:
            _loop, task = entry
            if not task.done():
                task.cancel()

    async def aclose(self) -> None:
        """关闭前取消并等待当前事件循环下的全部在途预热任务退出。"""
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None

        to_wait: list[asyncio.Task[list[CitationChunk]]] = []
        for _key, (loop, task) in list(self._inflight.items()):
            if not task.done():
                task.cancel()
                if current_loop is not None and loop is current_loop:
                    to_wait.append(task)
        self._inflight.clear()
        if to_wait:
            await asyncio.gather(*to_wait, return_exceptions=True)

    def _make_cache_key(
        self,
        *,
        query: str,
        mode: RetrievalMode,
        top_n: int,
        category: str | None,
        vector_top_k: int,
        bm25_top_k: int,
        rrf_k: int,
        deduplicate_parent: bool,
    ) -> _CacheKey:
        cat_clean = category.strip().lower() if category and category.strip() else ""
        return (
            mode,
            top_n,
            _normalize_query(query),
            cat_clean,
            vector_top_k,
            bm25_top_k,
            rrf_k,
            deduplicate_parent,
        )

    def _get_cached(self, key: _CacheKey) -> list[CitationChunk] | None:
        if self._cache_ttl_seconds <= 0 or self._cache_max_size <= 0:
            return None
        entry = self._search_cache.get(key)
        if entry is None:
            return None
        expires_at, chunks = entry
        if monotonic() >= expires_at:
            self._search_cache.pop(key, None)
            return None
        self._search_cache.move_to_end(key)
        return [c.model_copy() for c in chunks]

    def _set_cached(self, key: _CacheKey, chunks: list[CitationChunk]) -> None:
        if self._cache_ttl_seconds <= 0 or self._cache_max_size <= 0:
            return
        now = monotonic()
        # 优先清理已过期条目
        expired = [k for k, (exp, _) in self._search_cache.items() if now >= exp]
        for k in expired:
            self._search_cache.pop(k, None)

        self._search_cache[key] = (
            now + self._cache_ttl_seconds,
            [c.model_copy() for c in chunks],
        )
        self._search_cache.move_to_end(key)
        while len(self._search_cache) > self._cache_max_size:
            self._search_cache.popitem(last=False)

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
        """执行知识库检索（支持 TTL 内存缓存、在途请求合并与双路并行召回）。"""
        cleaned_query = query.strip()
        if not cleaned_query:
            return []

        final_top_n = top_n or settings.rag_rerank_top_n
        v_top_k = vector_top_k or settings.rag_vector_top_k
        b_top_k = bm25_top_k or settings.rag_bm25_top_k
        k_const = rrf_k or settings.rag_rrf_k

        cache_key = self._make_cache_key(
            query=cleaned_query,
            mode=mode,
            top_n=final_top_n,
            category=category,
            vector_top_k=v_top_k,
            bm25_top_k=b_top_k,
            rrf_k=k_const,
            deduplicate_parent=deduplicate_parent,
        )

        # 1. 命中 TTL 内存缓存直接返回，避免重复调用 Embedding / Rerank API
        cached = self._get_cached(cache_key)
        if cached is not None:
            self.cache_hits += 1
            return cached

        # 2. 若存在同键在途检索/预热任务（singleflight），直接复用其结果
        current_loop = asyncio.get_running_loop()
        inflight = self._inflight.get(cache_key)
        if inflight is not None:
            task_loop, task = inflight
            if task_loop is current_loop and not task.cancelled():
                result = await asyncio.shield(task)
                self.cache_hits += 1
                return [c.model_copy() for c in result]

        self.cache_misses += 1
        task = self._start_inflight_task(
            cache_key=cache_key,
            cleaned_query=cleaned_query,
            mode=mode,
            final_top_n=final_top_n,
            category=category,
            v_top_k=v_top_k,
            b_top_k=b_top_k,
            k_const=k_const,
            deduplicate_parent=deduplicate_parent,
        )
        result = await asyncio.shield(task)
        return [c.model_copy() for c in result]

    def prefetch(
        self,
        query: str,
        mode: RetrievalMode = "hybrid_rerank",
        top_n: int | None = None,
        category: str | None = None,
        vector_top_k: int | None = None,
        bm25_top_k: int | None = None,
        rrf_k: int | None = None,
        deduplicate_parent: bool = True,
    ) -> _CacheKey | None:
        """在后台非阻塞预热检索任务，供紧随其后的 rag_node 复用结果。"""
        cleaned_query = query.strip()
        if not cleaned_query:
            return None

        final_top_n = top_n or settings.rag_rerank_top_n
        v_top_k = vector_top_k or settings.rag_vector_top_k
        b_top_k = bm25_top_k or settings.rag_bm25_top_k
        k_const = rrf_k or settings.rag_rrf_k

        cache_key = self._make_cache_key(
            query=cleaned_query,
            mode=mode,
            top_n=final_top_n,
            category=category,
            vector_top_k=v_top_k,
            bm25_top_k=b_top_k,
            rrf_k=k_const,
            deduplicate_parent=deduplicate_parent,
        )

        if self._get_cached(cache_key) is not None:
            return cache_key

        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            return None

        inflight = self._inflight.get(cache_key)
        if inflight is not None:
            task_loop, task = inflight
            if task_loop is current_loop and not task.cancelled():
                return cache_key

        self._start_inflight_task(
            cache_key=cache_key,
            cleaned_query=cleaned_query,
            mode=mode,
            final_top_n=final_top_n,
            category=category,
            v_top_k=v_top_k,
            b_top_k=b_top_k,
            k_const=k_const,
            deduplicate_parent=deduplicate_parent,
        )
        return cache_key

    def _start_inflight_task(
        self,
        *,
        cache_key: _CacheKey,
        cleaned_query: str,
        mode: RetrievalMode,
        final_top_n: int,
        category: str | None,
        v_top_k: int,
        b_top_k: int,
        k_const: int,
        deduplicate_parent: bool,
    ) -> asyncio.Task[list[CitationChunk]]:
        current_loop = asyncio.get_running_loop()

        async def _runner() -> list[CitationChunk]:
            try:
                chunks = await self._search_uncached(
                    cleaned_query=cleaned_query,
                    mode=mode,
                    final_top_n=final_top_n,
                    category=category,
                    v_top_k=v_top_k,
                    b_top_k=b_top_k,
                    k_const=k_const,
                    deduplicate_parent=deduplicate_parent,
                )
                self._set_cached(cache_key, chunks)
                return chunks
            finally:
                existing = self._inflight.get(cache_key)
                if existing is not None and existing[1] is task:
                    self._inflight.pop(cache_key, None)

        task: asyncio.Task[list[CitationChunk]] = current_loop.create_task(_runner())
        task.add_done_callback(_consume_task_exception)
        self._inflight[cache_key] = (current_loop, task)
        return task

    async def _search_uncached(
        self,
        *,
        cleaned_query: str,
        mode: RetrievalMode,
        final_top_n: int,
        category: str | None,
        v_top_k: int,
        b_top_k: int,
        k_const: int,
        deduplicate_parent: bool,
    ) -> list[CitationChunk]:
        """执行无缓存的底层检索流程（hybrid 模式下 pgvector 与 BM25 并行召回）。"""
        vec_limit = max(v_top_k, final_top_n * 2)

        # 1. Baseline 对照组：纯向量检索
        if mode == "vector_only":
            vec_hits = await self._search_vector(
                query=cleaned_query,
                top_k=vec_limit,
                category=category,
            )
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

        # 2. 混合检索：pgvector + BM25 并行召回 -> RRF 倒数排名融合
        vec_hits, bm25_hits = await asyncio.gather(
            self._search_vector(
                query=cleaned_query,
                top_k=vec_limit,
                category=category,
            ),
            self._search_bm25(
                query=cleaned_query,
                top_k=b_top_k,
                category=category,
            ),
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
