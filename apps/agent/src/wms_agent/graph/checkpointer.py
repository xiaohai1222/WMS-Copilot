"""基于官方 PostgresSaver 的线程安全异步 Checkpointer（兼容 Windows/Linux 事件循环）。"""

from __future__ import annotations

import threading
from collections.abc import AsyncIterator, Iterator, Sequence
from typing import Any

import anyio
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import (
    ChannelVersions,
    Checkpoint,
    CheckpointMetadata,
    CheckpointTuple,
)
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from wms_agent.config import settings


class ThreadSafeAsyncPostgresSaver(PostgresSaver):
    """继承官方 PostgresSaver，将异步 Checkpointer 接口委托到线程池执行。

    优势：
    1. 100% 沿用 langgraph-checkpoint-postgres 官方表结构与序列化协议；
    2. 彻底规避 Windows 默认 ProactorEventLoop 与 psycopg3 async socket 冲突问题；
    3. 支持 graph.astream / graph.ainvoke / graph.aget_state / Command(resume=...) 与进程重启断点恢复。
    """

    async def aget_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        return await anyio.to_thread.run_sync(self.get_tuple, config)

    async def alist(
        self,
        config: RunnableConfig | None,
        *,
        filter: dict[str, Any] | None = None,
        before: RunnableConfig | None = None,
        limit: int | None = None,
    ) -> AsyncIterator[CheckpointTuple]:
        def _collect() -> list[CheckpointTuple]:
            return list(self.list(config, filter=filter, before=before, limit=limit))

        items = await anyio.to_thread.run_sync(_collect)
        for item in items:
            yield item

    async def aput(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        return await anyio.to_thread.run_sync(
            self.put, config, checkpoint, metadata, new_versions
        )

    async def aput_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        await anyio.to_thread.run_sync(
            self.put_writes, config, writes, task_id, task_path
        )

    async def adelete_thread(self, thread_id: str) -> None:
        await anyio.to_thread.run_sync(self.delete_thread, thread_id)


class CheckpointerManager:
    """管理 PostgreSQL Checkpointer 连接池与建表初始化。"""

    def __init__(self, conninfo: str) -> None:
        self._conninfo = conninfo
        self._pool: ConnectionPool[Any] | None = None
        self._saver: ThreadSafeAsyncPostgresSaver | None = None
        self._lock = threading.Lock()

    def get_saver(self) -> ThreadSafeAsyncPostgresSaver:
        if self._saver is None:
            with self._lock:
                if self._saver is None:
                    self._pool = ConnectionPool(
                        conninfo=self._conninfo,
                        min_size=1,
                        max_size=6,
                        kwargs={
                            "autocommit": True,
                            "prepare_threshold": 0,
                            "row_factory": dict_row,
                        },
                        open=True,
                    )
                    saver = ThreadSafeAsyncPostgresSaver(self._pool)
                    saver.setup()
                    self._saver = saver
        return self._saver

    def list_recent_threads(self, limit: int = 30) -> list[dict[str, Any]]:
        """查询 PostgreSQL checkpoints 表中最近的会话列表。"""
        self.get_saver()
        assert self._pool is not None
        safe_limit = max(1, min(limit, 100))
        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT DISTINCT ON (thread_id)
                        thread_id,
                        checkpoint_id,
                        checkpoint_ns
                    FROM checkpoints
                    WHERE checkpoint_ns = ''
                    ORDER BY thread_id, checkpoint_id DESC
                    LIMIT %s
                    """,
                    (safe_limit,),
                )
                return list(cur.fetchall())

    def close(self) -> None:
        with self._lock:
            self._saver = None
            if self._pool is not None:
                self._pool.close()
                self._pool = None


checkpointer_manager = CheckpointerManager(settings.database_url)
