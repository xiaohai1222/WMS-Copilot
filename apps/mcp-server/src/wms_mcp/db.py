"""PostgreSQL 连接池封装（基于 psycopg3 ConnectionPool + anyio 线程池，兼容 Windows/Linux）。"""

from __future__ import annotations

import threading
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Sequence

import anyio
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from wms_mcp.config import settings


def serialize_value(val: Any, *, preserve_decimal: bool = False) -> Any:
    """将数据库常见类型安全转换为可序列化类型；财务聚合路径支持保留原生 Decimal。"""
    if isinstance(val, Decimal):
        return val if preserve_decimal else float(val)
    if isinstance(val, (datetime, date)):
        return val.isoformat()
    if isinstance(val, list):
        return [serialize_value(item, preserve_decimal=preserve_decimal) for item in val]
    if isinstance(val, dict):
        return {k: serialize_value(v, preserve_decimal=preserve_decimal) for k, v in val.items()}
    return val


def serialize_row(
    row: dict[str, Any] | None, *, preserve_decimal: bool = False
) -> dict[str, Any] | None:
    """转换单行字典结果。"""
    if row is None:
        return None
    return {k: serialize_value(v, preserve_decimal=preserve_decimal) for k, v in row.items()}


class DatabaseManager:
    """线程安全的 PostgreSQL 连接池管理器。"""

    def __init__(self, conninfo: str) -> None:
        self._conninfo = conninfo
        self._pool: ConnectionPool | None = None
        self._lock = threading.Lock()

    def _get_pool(self) -> ConnectionPool:
        if self._pool is None:
            with self._lock:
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
        with self._lock:
            if self._pool is not None:
                self._pool.close()
                self._pool = None

    def _fetch_one_sync(
        self,
        sql: str,
        params: Sequence[Any] | dict[str, Any] | None = None,
        preserve_decimal: bool = False,
    ) -> dict[str, Any] | None:
        pool = self._get_pool()
        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                row = cur.fetchone()
                return serialize_row(row, preserve_decimal=preserve_decimal)

    def _fetch_all_sync(
        self,
        sql: str,
        params: Sequence[Any] | dict[str, Any] | None = None,
        preserve_decimal: bool = False,
    ) -> list[dict[str, Any]]:
        pool = self._get_pool()
        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                rows = cur.fetchall()
                return [
                    serialize_row(r, preserve_decimal=preserve_decimal)
                    for r in rows
                    if r is not None
                ]

    def _execute_returning_sync(
        self,
        sql: str,
        params: Sequence[Any] | dict[str, Any] | None = None,
        preserve_decimal: bool = False,
    ) -> dict[str, Any] | None:
        pool = self._get_pool()
        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                row = cur.fetchone()
            conn.commit()
            return serialize_row(row, preserve_decimal=preserve_decimal)

    async def fetch_one(
        self,
        sql: str,
        params: Sequence[Any] | dict[str, Any] | None = None,
        *,
        preserve_decimal: bool = False,
    ) -> dict[str, Any] | None:
        return await anyio.to_thread.run_sync(
            self._fetch_one_sync, sql, params, preserve_decimal
        )

    async def fetch_all(
        self,
        sql: str,
        params: Sequence[Any] | dict[str, Any] | None = None,
        *,
        preserve_decimal: bool = False,
    ) -> list[dict[str, Any]]:
        return await anyio.to_thread.run_sync(
            self._fetch_all_sync, sql, params, preserve_decimal
        )

    async def execute_returning(
        self,
        sql: str,
        params: Sequence[Any] | dict[str, Any] | None = None,
        *,
        preserve_decimal: bool = False,
    ) -> dict[str, Any] | None:
        return await anyio.to_thread.run_sync(
            self._execute_returning_sync, sql, params, preserve_decimal
        )

    async def check_health(self) -> bool:
        try:
            row = await self.fetch_one("SELECT 1 AS ok")
            return bool(row and row.get("ok") == 1)
        except Exception:
            return False


db = DatabaseManager(settings.database_url)
