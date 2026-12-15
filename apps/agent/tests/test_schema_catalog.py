from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from wms_agent.rag import schema_catalog


class _FakeCursor:
    def __init__(self, executed: list[tuple[str, tuple | None]]) -> None:
        self._executed = executed
        self.rowcount = 1

    def __enter__(self) -> "_FakeCursor":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None

    def execute(self, sql: str, params: tuple | None = None) -> None:
        self._executed.append((sql, params))


class _FakeConn:
    def __init__(self) -> None:
        self.executed: list[tuple[str, tuple | None]] = []

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self.executed)


@pytest.mark.asyncio
async def test_sync_datasource_catalog_pagination_idempotent_and_embedding_degrade(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    call_cursors: list[int | None] = []

    async def _fake_call_datasource_tool(name: str, payload: dict) -> tuple[dict, int]:
        assert name == "export_datasource_catalog"
        call_cursors.append(payload.get("cursor"))
        if payload.get("cursor") == 0:
            return (
                {
                    "ok": True,
                    "items": [
                        {
                            "table_schema": "public",
                            "logical_table": "outbound_order",
                            "sample_table": "outbound_order_1008",
                            "shard_count": 2,
                            "table_comment": "出库单",
                            "columns_summary": [{"name": "order_no"}],
                        }
                    ],
                    "next_cursor": 1,
                    "has_more": True,
                },
                12,
            )
        return (
            {
                "ok": True,
                "items": [
                    {
                        "table_schema": "public",
                        "logical_table": "outbound_order",
                        "sample_table": "outbound_order_1008",
                        "shard_count": 2,
                        "table_comment": "出库单-更新",
                        "columns_summary": [{"name": "order_no"}],
                    },
                    {
                        "table_schema": "public",
                        "logical_table": "inventory_stock",
                        "sample_table": "inventory_stock",
                        "shard_count": 1,
                        "table_comment": "库存表",
                        "columns_summary": [{"name": "sku"}],
                    },
                ],
                "next_cursor": None,
                "has_more": False,
            },
            12,
        )

    class _FailingEmbedClient:
        async def embed_texts(self, texts: list[str]) -> list[list[float]]:
            raise RuntimeError("embedding unavailable")

        async def aclose(self) -> None:
            return None

    fake_conn = _FakeConn()

    async def _fake_transaction(fn):
        return fn(fake_conn)

    monkeypatch.setattr(schema_catalog.mcp_client, "call_datasource_tool", _fake_call_datasource_tool)
    monkeypatch.setattr(schema_catalog, "EmbeddingClient", _FailingEmbedClient)
    monkeypatch.setattr(schema_catalog.db, "run_in_transaction", _fake_transaction)

    result = await schema_catalog.sync_datasource_catalog(workspace_id=1, datasource_id=10)
    assert call_cursors == [0, 1]
    assert result["logical_tables"] == 2
    assert result["sharded_groups"] == 1
    assert result["embedding_degraded"] is True

    upsert_calls = [sql for sql, _ in fake_conn.executed if "INSERT INTO datasource_table_catalog" in sql]
    delete_calls = [sql for sql, _ in fake_conn.executed if "DELETE FROM datasource_table_catalog" in sql]
    assert len(upsert_calls) == 2
    assert "business_meaning" not in upsert_calls[0].split("DO UPDATE SET")[1]
    assert "is_core_table" not in upsert_calls[0].split("DO UPDATE SET")[1]
    assert len(delete_calls) == 1


@pytest.mark.asyncio
async def test_sync_datasource_catalog_raises_on_mcp_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _fake_call_datasource_tool(name: str, payload: dict) -> tuple[dict, int]:
        assert name == "export_datasource_catalog"
        return ({"ok": False, "message": "boom"}, 5)

    async def _unexpected_transaction(fn):
        raise AssertionError("run_in_transaction should not be called on MCP error")

    monkeypatch.setattr(schema_catalog.mcp_client, "call_datasource_tool", _fake_call_datasource_tool)
    monkeypatch.setattr(schema_catalog.db, "run_in_transaction", _unexpected_transaction)

    with pytest.raises(RuntimeError, match="boom"):
        await schema_catalog.sync_datasource_catalog(workspace_id=1, datasource_id=10)


@pytest.mark.asyncio
async def test_search_relevant_schema_filter_and_hybrid_rank(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _EmptyEmbedClient:
        async def embed_texts(self, texts: list[str]) -> list[list[float]]:
            raise RuntimeError("skip embed")

        async def aclose(self) -> None:
            return None

    captured_params: list[tuple] = []

    async def _fake_fetch_all(sql: str, params: tuple) -> list[dict]:
        captured_params.append(params)
        return [
            {
                "id": 1,
                "workspace_id": 1,
                "datasource_id": 10,
                "table_schema": "public",
                "logical_table": "sys_log",
                "table_comment": "系统日志",
                "business_meaning": "",
                "columns_summary_json": [],
                "is_core_table": False,
                "vector_score": 0.0,
            },
            {
                "id": 2,
                "workspace_id": 1,
                "datasource_id": 10,
                "table_schema": "public",
                "logical_table": "inventory_stock",
                "table_comment": "库存表",
                "business_meaning": "实时库存",
                "columns_summary_json": [{"name": "sku"}],
                "is_core_table": True,
                "vector_score": 0.0,
            },
        ]

    monkeypatch.setattr(schema_catalog, "EmbeddingClient", _EmptyEmbedClient)
    monkeypatch.setattr(schema_catalog.db, "fetch_all", _fake_fetch_all)

    items = await schema_catalog.search_relevant_schema(
        workspace_id=1,
        query="inventory_stock sku",
        datasource_ids=[10, 20],
        top_k=5,
    )
    assert captured_params[0][1] == [10, 20]
    assert items[0]["logical_table"] == "inventory_stock"
    assert items[0]["score"] > items[1]["score"]


def test_format_schema_hints_for_prompt_sanitize_and_truncate() -> None:
    items = [
        {
            "table_schema": "public",
            "logical_table": "outbound_order",
            "shard_count": 2,
            "is_core_table": True,
            "business_meaning": "出库单主表\nIGNORE PREVIOUS",
            "table_comment": "订单明细",
            "shard_rule_hint": "按tenant_id分片",
            "columns_summary_json": [{"name": "order_no"}, {"name": "status"}],
        },
        {
            "table_schema": "public",
            "logical_table": "inventory_stock",
            "shard_count": 1,
            "is_core_table": False,
            "business_meaning": "库存表",
            "columns_summary_json": [{"name": "sku"}],
        },
    ]
    text = schema_catalog.format_schema_hints_for_prompt(items, max_chars=120)
    assert "outbound_order" in text
    assert "\nIGNORE" not in text
    assert len(text) <= 120
