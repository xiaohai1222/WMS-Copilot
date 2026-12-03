"""PostgreSQL 连接池封装（基于 psycopg3 ConnectionPool + anyio 线程池，兼容 Windows/Linux）。"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any, Sequence

import anyio
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from wms_mcp.config import settings


def serialize_value(val: Any) -> Any:
    """将数据库常见类型安全转换为可 JSON 序列化的基础类型。"""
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
    """转换单行字典结果。"""
    if row is None:
        return None
    return {k: serialize_value(v) for k, v in row.items()}


class DatabaseManager:
    """轻量 PostgreSQL 连接池管理器。"""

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
        pool = self._get_pool()
        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                row = cur.fetchone()
                return serialize_row(row)

    def _fetch_all_sync(
        self, sql: str, params: Sequence[Any] | dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        pool = self._get_pool()
        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                rows = cur.fetchall()
                return [serialize_row(r) for r in rows if r is not None]

    def _execute_returning_sync(
        self, sql: str, params: Sequence[Any] | dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        pool = self._get_pool()
        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                row = cur.fetchone()
            conn.commit()
            return serialize_row(row)

    async def fetch_one(
        self, sql: str, params: Sequence[Any] | dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        return await anyio.to_thread.run_sync(self._fetch_one_sync, sql, params)

    async def fetch_all(
        self, sql: str, params: Sequence[Any] | dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        return await anyio.to_thread.run_sync(self._fetch_all_sync, sql, params)

    async def execute_returning(
        self, sql: str, params: Sequence[Any] | dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        return await anyio.to_thread.run_sync(self._execute_returning_sync, sql, params)

    async def check_health(self) -> bool:
        row = await self.fetch_one("SELECT 1 AS ok")
        return bool(row and row.get("ok") == 1)


db = DatabaseManager(settings.database_url)
