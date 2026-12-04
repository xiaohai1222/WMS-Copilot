"""Embedding（text-embedding-v4）与 Rerank（qwen3.7-text-rerank）异步客户端封装。"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Sequence

import httpx

from wms_agent.config import settings

logger = logging.getLogger("wms_agent.rag.clients")


@dataclass(slots=True)
class RerankItem:
    """单条重排结果。"""

    index: int
    score: float


class _PooledHttpMixin:
    """按事件循环隔离的持久 HTTP Keep-Alive 连接池混入类（避免每次请求重建 TLS 连接）。"""

    timeout: float

    def _init_http_pool(self) -> None:
        self._http_client: httpx.AsyncClient | None = None
        self._http_client_loop: asyncio.AbstractEventLoop | None = None

    def _get_http_client(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        if (
            self._http_client is None
            or self._http_client.is_closed
            or self._http_client_loop is not loop
        ):
            self._http_client = httpx.AsyncClient(
                timeout=httpx.Timeout(self.timeout, connect=10.0),
                limits=httpx.Limits(
                    max_connections=24,
                    max_keepalive_connections=12,
                    keepalive_expiry=60.0,
                ),
            )
            self._http_client_loop = loop
        return self._http_client

    async def aclose(self) -> None:
        """优雅关闭当前事件循环下复用的长连接池。"""
        client = self._http_client
        loop = self._http_client_loop
        self._http_client = None
        self._http_client_loop = None
        if client is not None and not client.is_closed:
            try:
                if loop is asyncio.get_running_loop():
                    await client.aclose()
            except Exception:
                pass


class EmbeddingClient(_PooledHttpMixin):
    """OpenAI 兼容 Embedding API 客户端（适配阿里云百炼/千问 text-embedding-v4 + 1024 维）。"""

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        dimensions: int | None = None,
        batch_size: int | None = None,
        timeout: float | None = None,
    ) -> None:
        self.base_url = (base_url or settings.embedding_base_url).rstrip("/")
        self.api_key = api_key if api_key is not None else settings.embedding_api_key
        self.model = model or settings.embedding_model
        self.dimensions = dimensions or settings.embedding_dim
        self.batch_size = max(1, batch_size or settings.embedding_batch_size)
        self.timeout = timeout or settings.http_timeout_seconds
        self._init_http_pool()

    async def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        """批量生成文本向量，自动分批规避单次请求条数限制，并校验输出维度。"""
        if not texts:
            return []
        if not self.api_key:
            raise ValueError("EMBEDDING_API_KEY 未配置，无法调用 Embedding 接口。")

        url = f"{self.base_url}/embeddings"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

        all_vectors: list[list[float]] = []
        client = self._get_http_client()
        for start in range(0, len(texts), self.batch_size):
            batch = list(texts[start : start + self.batch_size])
            payload: dict[str, Any] = {
                "model": self.model,
                "input": batch,
                "dimensions": self.dimensions,
            }
            resp = await client.post(url, headers=headers, json=payload)
            if resp.status_code >= 400:
                raise RuntimeError(
                    f"Embedding API 请求失败 (HTTP {resp.status_code}): {resp.text[:400]}"
                )
            body = resp.json()
            data = body.get("data", [])
            # 按 index 排序确保与输入顺序严格一致
            data_sorted = sorted(data, key=lambda item: int(item.get("index", 0)))
            if len(data_sorted) != len(batch):
                raise RuntimeError(
                    f"Embedding 返回条数不匹配: 期望 {len(batch)}，实际 {len(data_sorted)}"
                )
            for item in data_sorted:
                vec = [float(x) for x in item["embedding"]]
                if len(vec) != self.dimensions:
                    raise RuntimeError(
                        f"Embedding 维度不匹配: 期望 {self.dimensions}，实际 {len(vec)}"
                    )
                all_vectors.append(vec)

        return all_vectors

    async def embed_query(self, query: str) -> list[float]:
        """对单条查询语句生成向量。"""
        vectors = await self.embed_texts([query])
        return vectors[0]


class RerankClient(_PooledHttpMixin):
    """Rerank 重排客户端（适配 https://maas.qianwenaiapi.com/compatible-api/v1/reranks + qwen3.7-text-rerank）。"""

    def __init__(
        self,
        provider: str | None = None,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        timeout: float | None = None,
    ) -> None:
        self.provider = (provider or settings.rerank_provider).strip().lower()
        self.base_url = (base_url or settings.rerank_base_url).rstrip("/")
        self.api_key = api_key if api_key is not None else settings.rerank_api_key
        self.model = model or settings.rerank_model
        self.timeout = timeout or settings.http_timeout_seconds
        self._init_http_pool()

    async def rerank(
        self,
        query: str,
        documents: Sequence[str],
        top_n: int = 5,
    ) -> tuple[list[RerankItem], bool]:
        """对候选文档列表重排，返回 (重排结果列表, 是否真实命中 Rerank API)。

        若 provider == 'off' 或外部 API 临时故障，优雅降级返回原始顺序并标注 fallback=False。
        """
        if not documents:
            return [], False

        safe_top_n = max(1, min(top_n, len(documents)))
        if self.provider == "off":
            return [RerankItem(index=i, score=0.0) for i in range(safe_top_n)], False

        if not self.api_key:
            logger.warning("RERANK_API_KEY 未配置，自动降级为 RRF 原始顺序。")
            return [RerankItem(index=i, score=0.0) for i in range(safe_top_n)], False

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        payload: dict[str, Any] = {
            "model": self.model,
            "query": query,
            "documents": list(documents),
            "top_n": safe_top_n,
        }

        try:
            client = self._get_http_client()
            resp = await client.post(self.base_url, headers=headers, json=payload)
            if resp.status_code >= 400:
                logger.warning(
                    "Rerank API 返回 HTTP %s，降级回 RRF 排序: %s",
                    resp.status_code,
                    resp.text[:300],
                )
                return [RerankItem(index=i, score=0.0) for i in range(safe_top_n)], False

            body = resp.json()
            raw_results = body.get("results")
            if raw_results is None and isinstance(body.get("output"), dict):
                raw_results = body["output"].get("results")
            if not isinstance(raw_results, list) or not raw_results:
                logger.warning("Rerank API 响应缺少 results 字段，降级回 RRF 排序: %s", str(body)[:200])
                return [RerankItem(index=i, score=0.0) for i in range(safe_top_n)], False

            items: list[RerankItem] = []
            for entry in raw_results:
                idx = int(entry["index"])
                score = float(
                    entry.get("relevance_score", entry.get("score", 0.0))
                )
                if 0 <= idx < len(documents):
                    items.append(RerankItem(index=idx, score=score))

            items.sort(key=lambda x: x.score, reverse=True)
            return items[:safe_top_n], True
        except Exception as exc:
            logger.warning("Rerank API 调用异常，优雅降级为 RRF 顺序: %s", exc)
            return [RerankItem(index=i, score=0.0) for i in range(safe_top_n)], False


embedding_client = EmbeddingClient()
rerank_client = RerankClient()
