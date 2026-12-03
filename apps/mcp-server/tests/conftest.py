"""pytest 夹具：独立启动本地 Streamable HTTP MCP Server 并在测试结束后自动清理测试写入的工单。"""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Generator

import httpx
import pytest
import uvicorn

from wms_mcp.db import db
from wms_mcp.server import create_mcp_server


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture(scope="session")
def mcp_server_base_url() -> Generator[str, None, None]:
    """在后台线程拉起真实 FastMCP Streamable HTTP 服务，供官方 MCP Client 全链路测试。"""
    port = _find_free_port()
    server_instance = create_mcp_server(host="127.0.0.1", port=port)
    asgi_app = server_instance.streamable_http_app()

    config = uvicorn.Config(
        asgi_app,
        host="127.0.0.1",
        port=port,
        log_level="warning",
    )
    uvi_server = uvicorn.Server(config)

    thread = threading.Thread(target=uvi_server.run, daemon=True)
    thread.start()

    base_url = f"http://127.0.0.1:{port}"
    deadline = time.time() + 15.0
    healthy = False
    while time.time() < deadline:
        try:
            resp = httpx.get(f"{base_url}/health", timeout=1.0)
            if resp.status_code == 200:
                healthy = True
                break
        except Exception:
            pass
        time.sleep(0.15)

    assert healthy, f"MCP Server 未能在超时时间内于 {base_url} 健康启动"

    yield base_url

    uvi_server.should_exit = True
    thread.join(timeout=5.0)
    db.close()


@pytest.fixture
def cleanup_test_tickets() -> Generator[list[str], None, None]:
    """记录测试过程中创建的工单号，用例结束后自动清理，保持种子数据库干净。"""
    created_ticket_nos: list[str] = []
    yield created_ticket_nos

    if created_ticket_nos:
        pool = db._get_pool()
        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM compensation_tickets WHERE ticket_no = ANY(%s)",
                    (created_ticket_nos,),
                )
            conn.commit()
