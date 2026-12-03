"""PostgreSQL + pgvector 连接池封装（基于 psycopg3 ConnectionPool + anyio 线程池）。"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any, Callable, Sequence, TypeVar

import anyio
from psycopg import Connection
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from wms_agent.config import settings

T = TypeVar("T")


def to_pgvector_literal(embedding: Sequence[float]) -> str:
    """将浮点向量安全序列化为 pgvector 文本字面量，例如 '[0.12,-0.34,...]'。"""
    return "[" + ",".join(f"{float(x):.8f}" for x in embedding) + "]"


def serialize_value(val: Any) -> Any:
    if isinstance(val, Decimal):
        return float(val)
    if isinstance(val, (datetime, date)):
        return val.isoformat()
    if isinstance(val, list):
        return [serialize_value(item) for item in val]
    if isinstance(val, dict):
        return {k: serialize_value(v) for k, v in val.items()}
    return val


def serialize_row(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {k: serialize_value(v) for k, v in row.items()}


class DatabaseManager:
    """支持常规查询与事务批处理的 PostgreSQL 连接池管理器。"""

    def __init__(self, conninfo: str) -> None:
        self._conninfo = conninfo
        self._pool: ConnectionPool | None = None

    def _get_pool(self) -> ConnectionPool:
        if self._pool is None:
            self._pool = ConnectionPool(
                conninfo=self._conninfo,
                min_size=settings.db_pool_min_size,
                max_size=settings.db_pool_max_size,
                kwargs={"row_factory": dict_row},
                open=True,
            )
        return self._pool

    def close(self) -> None:
        if self._pool is not None:
            self._pool.close()
            self._pool = None

    def _fetch_one_sync(
        self, sql: str, params: Sequence[Any] | dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        with self._get_pool().connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                return serialize_row(cur.fetchone())

    def _fetch_all_sync(
        self, sql: str, params: Sequence[Any] | dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        with self._get_pool().connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                rows = cur.fetchall()
                return [serialize_row(r) for r in rows if r is not None]

    def _run_in_tx_sync(self, fn: Callable[[Connection[Any]], T]) -> T:
        with self._get_pool().connection() as conn:
            try:
                result = fn(conn)
                conn.commit()
                return result
            except Exception:
                conn.rollback()
                raise

    async def fetch_one(
        self, sql: str, params: Sequence[Any] | dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        return await anyio.to_thread.run_sync(self._fetch_one_sync, sql, params)

    async def fetch_all(
        self, sql: str, params: Sequence[Any] | dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        return await anyio.to_thread.run_sync(self._fetch_all_sync, sql, params)

    async def run_in_transaction(self, fn: Callable[[Connection[Any]], T]) -> T:
        return await anyio.to_thread.run_sync(self._run_in_tx_sync, fn)

    async def check_health(self) -> bool:
        row = await self.fetch_one("SELECT 1 AS ok")
        return bool(row and row.get("ok") == 1)


db = DatabaseManager(settings.database_url)
