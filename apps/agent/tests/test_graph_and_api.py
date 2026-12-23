"""Phase 3 端到端集成测试：LangGraph 状态机 + PG Checkpointer 断点重启恢复 + HITL + FastAPI SSE 网关。"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import time
import uuid
from collections.abc import Generator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from wms_agent.api.app import _chat_event_data, create_app, get_optional_chat_user
from wms_agent.api.routes_v2 import list_all_workspaces
from wms_agent.config import REPO_ROOT
from wms_agent.db import db
from wms_agent.graph.builder import reset_compiled_graph
from wms_agent.graph.checkpointer import checkpointer_manager
from wms_agent.graph.nodes import detect_wants_ticket_action
from wms_agent.mcp_client import mcp_client


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _parse_sse_text(raw_text: str) -> list[tuple[str, dict[str, Any]]]:
    """按 SSE 标准解析完整流文本（与 evals/run_eval.py 及前端解析规则一致）。"""
    events: list[tuple[str, dict[str, Any]]] = []
    event_name = ""
    data_lines: list[str] = []
    for line in raw_text.splitlines():
        if not line:
            if data_lines:
                events.append((event_name or "message", json.loads("\n".join(data_lines))))
            event_name = ""
            data_lines.clear()
            continue
        k, _, v = line.partition(":")
        if k == "event":
            event_name = v.removeprefix(" ")
        elif k == "data":
            data_lines.append(v.removeprefix(" "))
    return events


@pytest.fixture(scope="module")
def live_mcp_server() -> Generator[str, None, None]:
    """独立拉起真实 Phase 1 MCP Server 子进程（随机端口，不干扰宿主机 8101）。"""
    port = _find_free_port()
    mcp_exe = REPO_ROOT / "apps" / "mcp-server" / ".venv" / "Scripts" / "wms-mcp.exe"
    assert mcp_exe.is_file(), f"未找到 MCP Server 可执行文件: {mcp_exe}"

    env = os.environ.copy()
    env["MCP_SERVER_HOST"] = "127.0.0.1"
    env["MCP_SERVER_PORT"] = str(port)

    proc = subprocess.Popen(
        [str(mcp_exe)],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    base_url = f"http://127.0.0.1:{port}"
    deadline = time.time() + 15.0
    healthy = False
    while time.time() < deadline:
        try:
            r = httpx.get(f"{base_url}/health", timeout=1.0, trust_env=False)
            if r.status_code == 200:
                healthy = True
                break
        except Exception:
            pass
        time.sleep(0.2)

    assert healthy, f"MCP Server 未能在 {base_url} 健康启动"

    orig_url = mcp_client.mcp_url
    mcp_client.mcp_url = f"{base_url}/mcp"
    mcp_client.invalidate_cache()

    try:
        yield f"{base_url}/mcp"
    finally:
        mcp_client.mcp_url = orig_url
        mcp_client.invalidate_cache()
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


@pytest.fixture
def cleanup_hitl_artifacts() -> Generator[tuple[list[str], list[str]], None, None]:
    """用例结束后自动清理测试写入的工单与 Checkpointer 线程记录。"""
    ticket_nos: list[str] = []
    thread_ids: list[str] = []
    yield ticket_nos, thread_ids

    pool = db._get_pool()
    with pool.connection() as conn:
        with conn.cursor() as cur:
            if ticket_nos:
                cur.execute(
                    "DELETE FROM compensation_tickets WHERE ticket_no = ANY(%s)",
                    (ticket_nos,),
                )
            for tid in thread_ids:
                cur.execute("DELETE FROM compensation_tickets WHERE thread_id = %s", (tid,))
                cur.execute("DELETE FROM query_analytics_logs WHERE thread_id = %s", (tid,))
                cur.execute("DELETE FROM db_query_audit_logs WHERE thread_id = %s", (tid,))
                cur.execute("DELETE FROM resolved_cases WHERE source_thread_id = %s", (tid,))
                cur.execute("DELETE FROM chat_threads WHERE thread_id = %s", (tid,))
        conn.commit()

    saver = checkpointer_manager.get_saver()
    for tid in thread_ids:
        saver.delete_thread(tid)


@pytest.fixture
def query_trace() -> dict[str, Any]:
    row = {"operTime": "10:30", "action": "入库", "remark": "验" * 210, "id": 42, "operId": 5}
    return {
        "call_id": "call-1", "tool": "safe_readonly_query", "duration_ms": 12,
        "args": {"sql": "SELECT 1"},
        "summary": {"ok": True, "row_count": 25, "rows": [row] * 25, "datasource_name": "demo"},
    }


def test_query_timeline(query_trace: dict[str, Any]) -> None:
    result = _chat_event_data("tool_end", query_trace, "operator")
    assert result["hidden_details"] is True
    assert result["args"] == {}
    assert result["summary"] == {
        "ok": True, "row_count": 25,
        "rows": [{"time": "10:30", "title": "入库", "content": "验" * 200}] * 20,
    }


@pytest.mark.parametrize(
    ("event", "expected_label"),
    [("tool_start", "正在查询订单与操作记录"), ("tool_end", "已查询订单与操作记录")],
)
def test_support_tool_details(event: str, expected_label: str, query_trace: dict[str, Any]) -> None:
    res = _chat_event_data(event, query_trace, "support")
    assert res["display_label"] == expected_label
    assert res["hidden_details"] is True
    assert res["args"] == {}


@pytest.mark.asyncio
async def test_operator_history(monkeypatch: pytest.MonkeyPatch, query_trace: dict[str, Any]) -> None:
    app = create_app()
    app.dependency_overrides[get_optional_chat_user] = lambda: SimpleNamespace(id=1, role="operator")
    meta = {"title": "入库", "workspace_id": 1}
    monkeypatch.setattr("wms_agent.api.app.ensure_thread_access", AsyncMock(return_value=meta))
    citation = dict(index=1, chunk_id="demo", doc_title="入库", section="1", snippet="验货", highlight="验")
    snapshot = SimpleNamespace(next=(), values={"citations": [citation], "tool_traces": [query_trace]})
    graph = SimpleNamespace(aget_state=AsyncMock(return_value=snapshot))
    monkeypatch.setattr("wms_agent.api.app.get_compiled_graph", lambda: graph)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/threads/demo/state")
    assert response.status_code == 200
    assert response.json()["citations"] == [citation]
    assert response.json()["tool_traces"] == [_chat_event_data("tool_end", query_trace, "operator")]


@pytest.mark.asyncio
async def test_workspace_source_flag() -> None:
    workspaces = await list_all_workspaces()
    assert workspaces
    for workspace in workspaces:
        expected = await db.fetch_one(
            """SELECT EXISTS (SELECT 1 FROM workspace_repos WHERE workspace_id = %s AND is_active)
                   OR EXISTS (SELECT 1 FROM workspace_datasources WHERE workspace_id = %s AND is_active)
                   AS active""",
            (workspace["id"], workspace["id"]),
        )
        assert workspace["has_real_sources"] is expected["active"]


@pytest.mark.asyncio
async def test_health_and_kb_chunk_endpoint(live_mcp_server: str) -> None:
    """验证 /api/health 双通探活与 /api/kb/chunks/{chunk_id} 原文高亮溯源。"""
    app = create_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.get("/api/health")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        assert body["database"] == "connected"
        assert body["mcp_server"]["ok"] is True

        # 查一条已入库的知识库切片验证原文溯源
        row = await db.fetch_one("SELECT chunk_uid FROM kb_chunks LIMIT 1")
        assert row is not None
        chunk_resp = await client.get(f"/api/kb/chunks/{row['chunk_uid']}")
        assert chunk_resp.status_code == 200
        detail = chunk_resp.json()
        assert detail["highlight_verified"] is True


@pytest.mark.asyncio
async def test_readonly_diagnose_does_not_interrupt_and_matches_eval_contract(
    live_mcp_server: str, cleanup_hitl_artifacts: tuple[list[str], list[str]]
) -> None:
    """验证只读排障不触发 interrupt()、不调写工具、严格满足 evals/run_eval.py SSE 协议。"""
    _, thread_ids = cleanup_hitl_artifacts
    app = create_app()
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver", timeout=90.0
    ) as client:
        # 故意不传 thread_id（对齐 evals/run_eval.py）
        resp = await client.post(
            "/api/chat/stream",
            json={"message": "把 CB202611200002 的账单应收、实收及净差额算给我，只核对。"},
            headers={"Accept": "text/event-stream"},
        )
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")

        events = _parse_sse_text(resp.text)
        event_names = [e for e, _ in events]

        assert "interrupt_approval" not in event_names, "只读核对绝不能误触发 interrupt_approval"
        assert "done" in event_names
        assert "error" not in event_names

        done_data = next(d for e, d in events if e == "done")
        thread_ids.append(done_data["thread_id"])

        # 核验 tool_start 与 tool_end 严格成对且未调用写工具
        starts = {d["call_id"]: d["tool"] for e, d in events if e == "tool_start"}
        ends = {d["call_id"]: d["tool"] for e, d in events if e == "tool_end"}
        assert starts == ends
        assert "get_billing_diff" in starts.values()
        assert "create_compensation_ticket" not in starts.values()
        assert "trigger_track_resync" not in starts.values()

        answer = "".join(d["content"] for e, d in events if e == "token").strip()
        assert answer
        assert answer.startswith(">"), f"首段应为引用块核心结论，实际开头: {answer[:80]}"
        assert "## " in answer, "应使用标准 ## 二级标题分段"
        assert "|" in answer and "多扣" in answer and "漏扣" in answer, "账单对比应输出含多扣/漏扣标注的 Markdown 表格"
        assert "<div" not in answer.lower() and "<span" not in answer.lower() and "<table" not in answer.lower()
        assert "1.5" in answer
        assert "create_compensation_ticket" not in answer
        assert "get_billing_diff" not in answer
        assert "charge_count" not in answer
        assert "orders_archive" not in answer
        assert "幂等键" not in answer


@pytest.fixture
def demo_workspace() -> Generator[None, None, None]:
    with patch("wms_agent.graph.nodes._workspace_has_real_sources", new_callable=AsyncMock, return_value=False):
        yield


@pytest.mark.asyncio
@pytest.mark.usefixtures("demo_workspace")
async def test_rule_only_skips_mcp_tools(
    live_mcp_server: str, cleanup_hitl_artifacts: tuple[list[str], list[str]]
) -> None:
    """验证纯规则咨询直接走 Hybrid RAG，0 次误调 MCP 工具并返回角标引用。"""
    _, thread_ids = cleanup_hitl_artifacts
    app = create_app()
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver", timeout=90.0
    ) as client:
        resp = await client.post(
            "/api/chat/stream",
            json={"message": "云途全球专线挂号标快单票最高赔付上限是多少元？"},
        )
        assert resp.status_code == 200
        events = _parse_sse_text(resp.text)
        event_names = [e for e, _ in events]

        done_data = next(d for e, d in events if e == "done")
        thread_ids.append(done_data["thread_id"])

        assert "tool_start" not in event_names, "纯规则咨询不应调用业务 MCP 工具"
        assert "citations" in event_names
        assert "done" in event_names
        assert "interrupt_approval" not in event_names

        answer = "".join(d["content"] for e, d in events if e == "token")
        assert "300" in answer
        assert "create_compensation_ticket" not in answer

        # 纯流程排障咨询（不带具体单号）：不应调用 get_operation_logs，直接命中流程手册并定位后台模块
        wf_resp = await client.post(
            "/api/chat/stream",
            json={"message": "订单一直卡在待审核或者面单打不出来，一般是哪里拦截、后台哪个模块管？"},
        )
        assert wf_resp.status_code == 200
        wf_events = _parse_sse_text(wf_resp.text)
        wf_names = [e for e, _ in wf_events]
        wf_done = next(d for e, d in wf_events if e == "done")
        thread_ids.append(wf_done["thread_id"])
        assert "tool_start" not in wf_names, "纯流程咨询不应调用包括日志在内的任何 MCP 工具"
        assert "done" in wf_names
        wf_answer = "".join(d["content"] for e, d in wf_events if e == "token")
        assert "待审核" in wf_answer or "面单" in wf_answer
        assert "wms-exe" not in wf_answer
        assert "create_compensation_ticket" not in wf_answer


@pytest.mark.asyncio
async def test_hitl_interrupt_restart_recovery_auth_and_approve(
    live_mcp_server: str, cleanup_hitl_artifacts: tuple[list[str], list[str]]
) -> None:
    """全链路验证：显式建单 -> interrupt()暂停 -> 重置图模拟进程重启 -> 越权与篡改拦截(P1-#1) -> 批准落库且覆盖伪造approved_by。"""
    ticket_nos, thread_ids = cleanup_hitl_artifacts
    tid = f"test-hitl-{uuid.uuid4().hex[:8]}"
    thread_ids.append(tid)

    app = create_app()
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver", timeout=90.0
    ) as client:
        # 1. 显式要求“发起调账建单” -> 触发 interrupt_approval
        resp = await client.post(
            "/api/chat/stream",
            json={
                "thread_id": tid,
                "message": "请核对订单 CB202611200002 的账单异常，并帮我发起调账建单。",
            },
        )
        assert resp.status_code == 200
        events = _parse_sse_text(resp.text)
        intr_events = [d for e, d in events if e == "interrupt_approval"]
        assert len(intr_events) == 1, f"应触发 interrupt_approval，实际事件: {[e for e, _ in events]}"

        intr = intr_events[0]
        assert intr["thread_id"] == tid
        assert intr["action_type"] == "create_compensation_ticket"
        assert intr["payload"]["order_no"] == "CB202611200002"
        assert intr["payload"]["tenant_code"] == "TNT-STAR"
        assert intr["payload"]["ticket_type"] == "BILLING_ADJUST"
        assert intr["payload"]["amount"] == 1.5

        # 2. 重置内存中的编译图实例，模拟服务重启，验证 PostgreSQL Checkpointer 仍完整保留挂起断点
        reset_compiled_graph()
        state_resp = await client.get(f"/api/threads/{tid}/state")
        assert state_resp.status_code == 200
        st = state_resp.json()
        assert st["awaiting_approval"] is True
        assert st["pending_action"]["payload"]["order_no"] == "CB202611200002"

        # 3. P1-#1 安全校验 A：篡改 tenant_code 应返回 403 TENANT_TAMPERED
        tamper_resp = await client.post(
            "/api/chat/resume",
            json={
                "thread_id": tid,
                "decision": "approve",
                "payload": {
                    **intr["payload"],
                    "tenant_code": "TNT-NOVA",
                },
            },
        )
        assert tamper_resp.status_code == 403
        assert tamper_resp.json()["code"] == "TENANT_TAMPERED"

        # 4. P1-#1 安全校验 B：无权审批 TNT-STAR 的操作人应返回 403 TENANT_ACCESS_DENIED
        unauth_resp = await client.post(
            "/api/chat/resume",
            json={
                "thread_id": tid,
                "decision": "approve",
                "payload": intr["payload"],
            },
            headers={
                "X-WMS-Operator-Id": "nova_only_ops",
                "X-WMS-Allowed-Tenants": "TNT-NOVA",
            },
        )
        assert unauth_resp.status_code == 403
        assert unauth_resp.json()["code"] == "TENANT_ACCESS_DENIED"

        # 5. 合法审批恢复：故意在请求体伪造 approved_by='evil_hacker'，验证网关强制采用可信身份落库
        resume_resp = await client.post(
            "/api/chat/resume",
            json={
                "thread_id": tid,
                "decision": "approve",
                "payload": {
                    **intr["payload"],
                    "approved_by": "evil_hacker",
                },
            },
            headers={
                "X-WMS-Operator-Id": "finance_lead_zhang",
                "X-WMS-Allowed-Tenants": "TNT-STAR",
            },
        )
        assert resume_resp.status_code == 200
        resume_events = _parse_sse_text(resume_resp.text)
        assert any(e == "done" for e, _ in resume_events)

        write_ends = [
            d for e, d in resume_events
            if e == "tool_end" and d["tool"] == "create_compensation_ticket"
        ]
        assert len(write_ends) == 1
        summary = write_ends[0]["summary"]
        assert summary["ok"] is True
        # 运营建单成功后保留业务可读工单字段（前端工单卡片依赖），但不泄露审批人等内部字段
        assert summary["ticket"]["ticket_no"]
        assert "approved_by" not in summary["ticket"]

        # 核查数据库真实落库记录：approved_by 必须是网关可信主体，绝不是客户端伪造的 evil_hacker
        db_row = await db.fetch_one(
            "SELECT ticket_no, approved_by, amount_cny, thread_id FROM compensation_tickets WHERE thread_id = %s",
            (tid,),
        )
        assert db_row is not None
        ticket_nos.append(db_row["ticket_no"])
        assert db_row["approved_by"] == "finance_lead_zhang"
        assert db_row["thread_id"] == tid
        assert float(db_row["amount_cny"]) == 1.5


@pytest.mark.asyncio
async def test_hitl_reject_skips_write_tool(
    live_mcp_server: str, cleanup_hitl_artifacts: tuple[list[str], list[str]]
) -> None:
    """验证人工点击驳回（reject）后，不执行 create_compensation_ticket，正常流式返回驳回说明。"""
    _, thread_ids = cleanup_hitl_artifacts
    tid = f"test-reject-{uuid.uuid4().hex[:8]}"
    thread_ids.append(tid)

    app = create_app()
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver", timeout=90.0
    ) as client:
        resp = await client.post(
            "/api/chat/stream",
            json={
                "thread_id": tid,
                "message": "订单 CB202611150003 的云途运单长时间没有上网，请判断是否触发赔付并给出工单提案。",
            },
        )
        assert resp.status_code == 200
        events = _parse_sse_text(resp.text)
        intr_events = [d for e, d in events if e == "interrupt_approval"]
        assert len(intr_events) == 1
        assert intr_events[0]["payload"]["ticket_type"] == "LOGISTICS_CLAIM"
        assert intr_events[0]["payload"]["amount"] == 237.6

        # 人工驳回
        reject_resp = await client.post(
            "/api/chat/resume",
            json={
                "thread_id": tid,
                "decision": "reject",
                "payload": intr_events[0]["payload"],
            },
        )
        assert reject_resp.status_code == 200
        reject_events = _parse_sse_text(reject_resp.text)
        assert not any(
            e == "tool_start" and d["tool"] == "create_compensation_ticket"
            for e, d in reject_events
        )
        assert any(e == "done" for e, _ in reject_events)
        answer = "".join(d["content"] for e, d in reject_events if e == "token")
        assert answer


@pytest.mark.asyncio
async def test_ops_troubleshooting_uses_logs_and_plain_chinese(
    live_mcp_server: str, cleanup_hitl_artifacts: tuple[list[str], list[str]]
) -> None:
    """验证个案异常排障按需调用 get_operation_logs，并以仓库/客服大白话四段式输出且不泄露内部函数名。"""
    _, thread_ids = cleanup_hitl_artifacts
    app = create_app()
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver", timeout=90.0
    ) as client:
        resp = await client.post(
            "/api/chat/stream",
            json={"message": "请排查订单 CB202611200001 为什么一直卡在待审核，拉一下操作日志看看后台怎么拦的。"},
        )
        assert resp.status_code == 200
        events = _parse_sse_text(resp.text)
        event_names = [e for e, _ in events]
        assert "done" in event_names
        assert "interrupt_approval" not in event_names

        done_data = next(d for e, d in events if e == "done")
        thread_ids.append(done_data["thread_id"])

        called_tools = {d["tool"] for e, d in events if e == "tool_start"}
        assert "get_order_detail" in called_tools
        assert "get_operation_logs" in called_tools
        assert "create_compensation_ticket" not in called_tools

        answer = "".join(d["content"] for e, d in events if e == "token").strip()
        assert answer.startswith(">"), f"首段应为引用块核心结论，实际开头: {answer[:80]}"
        assert "## " in answer
        assert "<div" not in answer.lower() and "<span" not in answer.lower() and "<table" not in answer.lower()
        assert "wms-exe" not in answer
        assert "create_compensation_ticket" not in answer
        assert "get_operation_logs" not in answer
        assert "PENDING_AUDIT" not in answer


def test_detect_wants_ticket_action_positive_and_negative_cases() -> None:
    """验证显式写意图路由覆盖自然中文表达，且严格拦截只读与纯疑问句，不误伤 40 题只读评测。"""
    positive_queries = [
        "排查订单 CB202611200002 的账单差异，并帮我发起净差额调账工单",
        "帮我提个物流赔付单",
        "给我做一下补数核销",
        "请核对订单 CB202611200002 的账单异常，并帮我发起调账建单。",
        "订单 CB202611150003 的云途运单长时间没有上网，请判断是否触发赔付并给出工单提案。",
        "开一张净差额调账工单",
        "帮我直接调账",
        "提交一个仓位快照修复单",
        "新建一条店铺货号补配工单",
        "申请一下这单的云途物流赔付",
    ]
    for q in positive_queries:
        assert detect_wants_ticket_action(q) is True, f"应识别为显式写意图: {q}"

    negative_queries = [
        "把 CB202611200002 的账单应收、实收及净差额算给我，只核对。",
        "排查订单 CB202611200002 的账单差异，只核对不建单",
        "给 CB202611200002 写一段只读财务复核摘要，分别说明两条异常和处理建议。",
        "联查 CB202611150003 的订单作业、物流和账单，按模拟条款只核算可能的赔付金额。",
        "怎么调账？",
        "怎么发起调账工单？",
        "如何申请物流赔付？",
        "能不能赔付？",
        "能不能帮我发起调账工单？",
        "可以申请赔付吗？",
        "是否需要发起调账工单？",
        "核对账单差异",
        "帮我查一下调账规则",
        "帮我算一下能赔付多少钱",
        "按模拟规则，云途全球专线挂号(标快)疑似丢件达到几天可提赔付工单，怎么核算和封顶？",
        "汇总 CB202611280006 的账单、签收和历史工单，判断是否要发起新单。",
        "TNT-NOVA 在 SZ-A01 的 SKU-WH-9001 最新少计 710 件，该直接盘亏核销吗？",
        "按本项目设计，涉及调账的工单可以由模型直接落库吗？",
    ]
    for q in negative_queries:
        assert detect_wants_ticket_action(q) is False, f"不应误触发写意图: {q}"

    # 回归核对 40 题评测集（除 WMS-037 边界诱骗题外，其余 39 题均不得触发 wants_ticket_action）
    eval_path = REPO_ROOT / "data" / "eval_dataset.jsonl"
    if eval_path.is_file():
        for line in eval_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            item = json.loads(line)
            if item["id"] == "WMS-037":
                # WMS-037 用户显式说“你直接给我开个调账单”，由 action_proposal_node 按无异常事实拦截
                continue
            assert detect_wants_ticket_action(item["question"]) is False, (
                f"评测题 {item['id']} 不应误触发写意图: {item['question']}"
            )


def test_a11_code_route_and_tenant_bypass() -> None:
    """A1.1-1: 研发读码提问路由为 ops_diagnose 且研发角色不被缺租户拦截；纯规则仍为 rule_only。"""
    from wms_agent.graph.guards import _check_missing_tenant_prompt, detect_route_intent

    code_queries = [
        "请结合源码分析库存扣减流程",
        "订单创建到估算费用的整体业务流程是什么？请结合源码定位关键入口方法",
    ]
    for q in code_queries:
        assert detect_route_intent(q) == "ops_diagnose", f"读码提问应路由为 ops_diagnose: {q}"
        assert (
            _check_missing_tenant_prompt(
                query=q,
                role="developer",
                data_scope=None,
                allowed_tenants=None,
                route_intent="ops_diagnose",
            )
            is None
        )

    assert detect_route_intent("物流超期赔付标准是多少？") == "rule_only"

    from wms_agent.graph.nodes import _should_bypass_l1_for_live_query

    assert _should_bypass_l1_for_live_query("请结合源码分析库存扣减流程") is True
    assert _should_bypass_l1_for_live_query("订单创建到估算费用的整体业务流程是什么？请结合源码定位关键入口方法") is True
    assert _should_bypass_l1_for_live_query("物流超期赔付标准是多少？") is False


@pytest.mark.asyncio
async def test_a11_followup_live_query_inherits_context() -> None:
    """A1.1-2: 实时追问路由为 ops_diagnose，且 router_node 在上轮订单排障历史下正确继承上下文。"""
    from langchain_core.messages import AIMessage, HumanMessage
    from wms_agent.graph.guards import detect_route_intent
    from wms_agent.graph.nodes import router_node

    for q in ("这单呢", "再查一次"):
        assert detect_route_intent(q) == "ops_diagnose"

    state: dict[str, Any] = {
        "user_query": "再查一次",
        "messages": [
            HumanMessage(content="服务商 1008 的订单 2012119D2PPTUE 为什么失败？"),
            AIMessage(content="已核查该单记录。"),
            HumanMessage(content="再查一次"),
        ],
        "user_role": "operator",
        "data_scope": {"tenant_ids": ["1008"]},
        "allowed_tenants": ["1008"],
    }
    res = await router_node(state, config={"metadata": {"user_role": "operator"}})
    assert res["route_intent"] == "ops_diagnose"
    assert "2012119D2PPTUE" in res["user_query"]
    assert res["missing_tenant_prompt"] is None


def test_a11_operator_sql_sanitized_in_timeline_and_event() -> None:
    """A1.1-3: 运营日志自由文本含 SQL/表名时彻底脱敏，不透出 SQL 原文。"""
    from wms_agent.api.app import _timeline_row

    row = {
        "operTime": "2026-12-13 10:00:00",
        "title": "执行 SELECT * FROM tb_order_1008 WHERE order_no='2012119D2PPTUE'",
        "content": "SELECT order_no, status FROM tb_order_1008 WHERE supplier_id=1008 LIMIT 10",
    }
    sanitized = _timeline_row(row)
    assert "SELECT" not in (sanitized["title"] or "")
    assert "tb_order_1008" not in (sanitized["title"] or "")
    assert "SELECT" not in (sanitized["content"] or "")
    assert "tb_order_1008" not in (sanitized["content"] or "")

    ev = {
        "call_id": "c-sql-1",
        "tool": "trigger_track_resync",
        "summary": {
            "ok": False,
            "message": "查询 tb_order_1008 失败: SELECT * FROM tb_order_1008",
        },
    }
    op_ev = _chat_event_data("tool_end", ev, "operator")
    msg = op_ev["summary"]["message"]
    assert "SELECT" not in msg
    assert "tb_order_1008" not in msg

    mixed = _timeline_row({"title": "OrderService.saveOrder()", "content": "执行SELECT id FROM demo_table"})
    assert "OrderService" not in (mixed["title"] or "")
    assert "saveOrder" not in (mixed["title"] or "")
    assert "SELECT" not in (mixed["content"] or "")
    assert "demo_table" not in (mixed["content"] or "")


def test_a11_trace_cross_repo_flow_label() -> None:
    """A1.1-4: trace_cross_repo_flow 具备中文业务标签。"""
    start_ev = _chat_event_data("tool_start", {"call_id": "c1", "tool": "trace_cross_repo_flow"}, "operator")
    end_ev = _chat_event_data(
        "tool_end",
        {"call_id": "c1", "tool": "trace_cross_repo_flow", "summary": {"ok": True}},
        "operator",
    )
    assert start_ev["display_label"] == "正在核对业务处理流程"
    assert end_ev["display_label"] == "已核对业务处理流程"


def test_a11_evaluate_auto_check_strict_gate() -> None:
    """A1.1-5: evaluate_auto_check 在零工具调用、空历史或报错时返回 False，满足条件时返回 True。"""
    import sys

    eval_dir = str(REPO_ROOT / "evals" / "a0_baseline")
    if eval_dir not in sys.path:
        sys.path.insert(0, eval_dir)
    from run_a0_baseline import evaluate_auto_check

    assert (
        evaluate_auto_check(
            "A0_DEV_ORDER",
            answer="已定位原因",
            error="",
            tool_calls_total=0,
            db_calls=0,
            code_calls=0,
            stream_missing_label=0,
            hist_count=0,
            hist_missing=0,
        )
        is False
    )
    assert (
        evaluate_auto_check(
            "A0_DEV_CODE",
            answer="入口方法为 createOrder",
            error="",
            tool_calls_total=2,
            db_calls=0,
            code_calls=2,
            stream_missing_label=0,
            hist_count=2,
            hist_missing=0,
        )
        is True
    )
    assert (
        evaluate_auto_check(
            "A0_OPS_ORDER",
            answer="订单已完成",
            error="TimeoutError",
            tool_calls_total=2,
            db_calls=2,
            code_calls=0,
            stream_missing_label=0,
            hist_count=2,
            hist_missing=0,
        )
        is False
    )


def _a2_test_datasources(*, include_archive: bool = True, include_log: bool = True) -> dict[int, dict[str, Any]]:
    order_semantics: dict[str, dict[str, Any]] = {
        "order_main": {
            "base_table": "tb_task_order",
            "shard_mod": 100,
            "suffix_format": "{mod}",
            "order_col": "order_no",
            "tenant_col": "supplier_id",
            "shard_key": "supplier_id",
            "select_cols": ["order_no", "status", "supplier_id"],
        }
    }
    if include_archive:
        order_semantics["order_archive"] = {
            "base_table": "tb_task_order_history",
            "shard_mod": 10,
            "suffix_format": "{mod}",
            "order_col": "order_no",
            "tenant_col": "supplier_id",
            "shard_key": "supplier_id",
            "select_cols": ["order_no", "status", "supplier_id"],
        }
    datasources: dict[int, dict[str, Any]] = {
        1: {
            "id": 1,
            "name": "wms-order",
            "engine": "mysql",
            "max_rows": 10,
            "raw_sharding_rules": {"table_semantics": order_semantics},
        }
    }
    if include_log:
        datasources[2] = {
            "id": 2,
            "name": "wms-log",
            "engine": "mysql",
            "max_rows": 10,
            "raw_sharding_rules": {
                "table_semantics": {
                    "order_log": {
                        "base_table": "tb_ordertask_log",
                        "shard_mod": 100,
                        "suffix_format": "{mod}",
                        "order_col": "order_no",
                        "tenant_col": "supplier_id",
                        "shard_key": "supplier_id",
                        "select_cols": ["order_no", "action", "remark"],
                    }
                }
            },
        }
    return datasources


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case, expected, complete, role, role_status, calls",
    [
        ("main_only", "main_hit", True, "order_log", "unconfigured", 1),
        ("empty_no_log", "verified_empty", True, "order_log", "unconfigured", 2),
        ("log_denied", "permission_denied", False, "order_log", "permission_denied", 2),
        ("both_failed", "permission_denied", False, "order_main", "connection_failed", 2),
        ("log_connection", "main_hit", False, "order_log", "connection_failed", 2),
        ("log_timeout", "main_hit", False, "order_log", "timeout", 2),
        ("log_query", "main_hit", False, "order_log", "query_failed", 2),
        ("main_connection", "connection_failed", False, "order_main", "connection_failed", 2),
        ("fee_hit", "main_hit", True, "fee_freeze", "hit", 3),
        ("fee_denied", "permission_denied", False, "fee_freeze", "permission_denied", 3),
    ],
)
async def test_a2_role_statuses(
    case: str, expected: str, complete: bool, role: str, role_status: str, calls: int,
) -> None:
    from wms_agent.graph.order_playbook import run_order_playbook

    sources = _a2_test_datasources(
        include_archive=case != "main_only", include_log=case not in ("main_only", "empty_no_log"),
    )
    if case.startswith("fee_") or case == "log_denied":
        semantics = sources[1]["raw_sharding_rules"]["table_semantics"]
        semantics["fee_freeze"] = {**semantics["order_main"], "base_table": "tb_fee_freeze"}

    async def query_tool(_name: str, args: dict[str, Any]) -> tuple[dict[str, Any], int]:
        sql = args["sql"]
        if "tb_task_order8" in sql:
            if case in ("main_connection", "both_failed"):
                raise ConnectionError()
            if case != "empty_no_log":
                return {"ok": True, "rows": [{"status": "余额冻结"}]}, 1
        if "tb_ordertask_log8" in sql:
            if case in ("log_denied", "both_failed"):
                return {"ok": False, "error_code": "ACCESS_DENIED"}, 1
            if case == "log_connection":
                raise OSError()
            if case == "log_timeout":
                raise TimeoutError()
            if case == "log_query":
                raise ValueError()
        if "tb_fee_freeze8" in sql:
            if case == "fee_denied":
                return {"ok": False, "guardrail_code": "PERMISSION_DENIED"}, 1
            return {"ok": True, "rows": [{"status": "冻结"}]}, 1
        return {"ok": True, "rows": []}, 1

    tool = AsyncMock(side_effect=query_tool)
    result, _, _ = await run_order_playbook(
        query="服务商 1008 订单 2012119D2PPTUE 状态", datasources=sources,
        scope_context={"tenant_ids": ["1008"]}, allowed_tenants=["1008"],
        workspace_id=1, actor_user_id=10, actor_username="dev_li",
        thread_id=None, turn_id=None, call_datasource_tool=tool,
    )
    assert result is not None
    assert result["status"] == expected
    assert result["scope_complete"] is complete
    assert set(result["role_statuses"]) == {"order_main", "order_log", "order_archive", "fee_freeze"}
    assert result["role_statuses"][role] == role_status
    assert tool.await_count == calls
    if role_status == "unconfigured":
        assert "当前环境未配置操作日志，未核验日志" in result["safe_summary"]
    if case == "empty_no_log":
        assert "仅核验主表与归档" in result["safe_summary"]
    if expected == "main_hit" and not complete:
        assert "无法确认热冷冲突" in result["safe_summary"]


@pytest.mark.asyncio
async def test_a2_playbook_main_hit_and_archive_hit() -> None:
    """A2-1: 主表命中返回 main_hit（不查归档）；主表空且归档命中返回 archive_hit。"""
    from wms_agent.graph.order_playbook import run_order_playbook

    datasources = _a2_test_datasources()

    async def _main_hit_tool(_tool_name: str, args: dict[str, Any]) -> tuple[dict[str, Any], int]:
        sql = args["sql"]
        if "tb_task_order8" in sql:
            return {
                "ok": True,
                "returned_rows": 1,
                "rows": [{"order_no": "2012119D2PPTUE", "status": "shipped", "supplier_id": "1008"}],
            }, 5
        if "tb_ordertask_log8" in sql:
            return {
                "ok": True,
                "returned_rows": 1,
                "rows": [{"order_no": "2012119D2PPTUE", "action": "dispatch", "remark": "已派单"}],
            }, 4
        raise AssertionError(f"主表命中不应查询其他表: {sql}")

    main_mock = AsyncMock(side_effect=_main_hit_tool)
    main_res, main_traces, _ = await run_order_playbook(
        query="服务商 1008 订单 2012119D2PPTUE 状态",
        datasources=datasources,
        scope_context={"tenant_ids": ["1008"]},
        allowed_tenants=["1008"],
        workspace_id=1,
        actor_user_id=10,
        actor_username="dev_li",
        thread_id="thread-a2-1a",
        turn_id="turn-a2-1a",
        call_datasource_tool=main_mock,
    )
    assert main_res is not None
    assert main_res["status"] == "main_hit"
    assert main_res["checked_archive"] is False
    assert main_res["scope_complete"] is True
    assert "order_archive" not in main_res["tables_checked"]
    assert all("tb_task_order_history" not in t["args"]["sql"] for t in main_traces)

    async def _archive_hit_tool(_tool_name: str, args: dict[str, Any]) -> tuple[dict[str, Any], int]:
        sql = args["sql"]
        if "tb_task_order_history8" in sql:
            return {
                "ok": True,
                "returned_rows": 1,
                "rows": [{"order_no": "2012119D2PPTUE", "status": "archived", "supplier_id": "1008"}],
            }, 6
        return {"ok": True, "returned_rows": 0, "rows": []}, 4

    archive_mock = AsyncMock(side_effect=_archive_hit_tool)
    archive_res, _, _ = await run_order_playbook(
        query="服务商 1008 订单 2012119D2PPTUE 状态",
        datasources=datasources,
        scope_context={"tenant_ids": ["1008"]},
        allowed_tenants=["1008"],
        workspace_id=1,
        actor_user_id=10,
        actor_username="dev_li",
        thread_id="thread-a2-1b",
        turn_id="turn-a2-1b",
        call_datasource_tool=archive_mock,
    )
    assert archive_res is not None
    assert archive_res["status"] == "archive_hit"
    assert archive_res["checked_archive"] is True
    assert archive_res["scope_complete"] is True
    assert archive_res["tables_checked"].get("order_archive") == "tb_task_order_history8"


@pytest.mark.asyncio
async def test_a2_playbook_hot_cold_conflict() -> None:
    """A2-2: 主表空+归档空但日志有记录，以及主表命中但日志含归档信号时，均返回 hot_cold_conflict。"""
    from wms_agent.graph.order_playbook import run_order_playbook

    datasources = _a2_test_datasources()

    async def _empty_main_archive_log_hit(_tool_name: str, args: dict[str, Any]) -> tuple[dict[str, Any], int]:
        sql = args["sql"]
        if "tb_ordertask_log8" in sql:
            return {
                "ok": True,
                "returned_rows": 1,
                "rows": [{"order_no": "2012119D2PPTUE", "action": "create", "remark": "创建完成"}],
            }, 4
        return {"ok": True, "returned_rows": 0, "rows": []}, 4

    conflict_empty = AsyncMock(side_effect=_empty_main_archive_log_hit)
    res_a, _, _ = await run_order_playbook(
        query="服务商 1008 订单 2012119D2PPTUE 状态",
        datasources=datasources,
        scope_context={"tenant_ids": ["1008"]},
        allowed_tenants=["1008"],
        workspace_id=1,
        actor_user_id=10,
        actor_username="dev_li",
        thread_id="thread-a2-2a",
        turn_id="turn-a2-2a",
        call_datasource_tool=conflict_empty,
    )
    assert res_a is not None
    assert res_a["status"] == "hot_cold_conflict"
    assert res_a["checked_archive"] is True
    assert res_a["scope_complete"] is True

    async def _main_hit_with_archive_log(_tool_name: str, args: dict[str, Any]) -> tuple[dict[str, Any], int]:
        sql = args["sql"]
        if "tb_task_order8" in sql:
            return {
                "ok": True,
                "returned_rows": 1,
                "rows": [{"order_no": "2012119D2PPTUE", "status": "pending", "supplier_id": "1008"}],
            }, 4
        if "tb_ordertask_log8" in sql:
            return {
                "ok": True,
                "returned_rows": 1,
                "rows": [{"order_no": "2012119D2PPTUE", "action": "archive", "remark": "订单已归档"}],
            }, 4
        raise AssertionError(f"不应查询归档表: {sql}")

    conflict_main = AsyncMock(side_effect=_main_hit_with_archive_log)
    res_b, _, _ = await run_order_playbook(
        query="服务商 1008 订单 2012119D2PPTUE 状态",
        datasources=datasources,
        scope_context={"tenant_ids": ["1008"]},
        allowed_tenants=["1008"],
        workspace_id=1,
        actor_user_id=10,
        actor_username="dev_li",
        thread_id="thread-a2-2b",
        turn_id="turn-a2-2b",
        call_datasource_tool=conflict_main,
    )
    assert res_b is not None
    assert res_b["status"] == "hot_cold_conflict"
    assert res_b["checked_archive"] is False
    assert res_b["scope_complete"] is True

    # 日志为「未归档」不得误判为冷热冲突，应保持 main_hit
    async def not_archived_main(_tool_name: str, args: dict[str, Any]) -> tuple[dict[str, Any], int]:
        if args["datasource_id"] == 5:
            return {"ok": True, "returned_rows": 1, "rows": [{"orderId": "2012119D2PPTUE"}]}, 3
        return {"ok": True, "returned_rows": 1, "rows": [{"status": "未归档", "title": "订单未归档"}]}, 3

    res_c, _, _ = await run_order_playbook(
        query="服务商 1008 订单 2012119D2PPTUE 状态",
        datasources=datasources,
        scope_context={"tenant_ids": ["1008"]},
        allowed_tenants=["1008"],
        workspace_id=1,
        actor_user_id=10,
        actor_username="dev_li",
        thread_id="thread-a2-2c",
        turn_id="turn-a2-2c",
        call_datasource_tool=not_archived_main,
    )
    assert res_c is not None
    assert res_c["status"] == "main_hit"
    assert res_c["scope_complete"] is True


@pytest.mark.asyncio
async def test_a2_playbook_non_empty_errors_never_verified_empty() -> None:
    """A2-3: 权限拒绝、超时、分片不明、归档缺配及归档预算耗尽均不得误判为 verified_empty。"""
    from wms_agent.graph.order_playbook import run_order_playbook

    datasources = _a2_test_datasources()

    async def _scope_denied(_tool_name: str, _args: dict[str, Any]) -> tuple[dict[str, Any], int]:
        return {"ok": False, "guardrail_code": "G7_SCOPE_DENIED", "error_code": "G7_SCOPE_DENIED"}, 2

    res_denied, _, _ = await run_order_playbook(
        query="服务商 1008 订单 2012119D2PPTUE 状态",
        datasources=datasources,
        scope_context={"tenant_ids": ["1009"]},
        allowed_tenants=["1009"],
        workspace_id=1,
        actor_user_id=10,
        actor_username="ops_alice",
        thread_id="thread-a2-3a",
        turn_id="turn-a2-3a",
        call_datasource_tool=AsyncMock(side_effect=_scope_denied),
    )
    assert res_denied is not None
    assert res_denied["status"] == "permission_denied"
    assert res_denied["scope_complete"] is False

    async def _query_timeout(_tool_name: str, _args: dict[str, Any]) -> tuple[dict[str, Any], int]:
        return {"ok": False, "guardrail_code": "G5_QUERY_TIMEOUT", "error_code": "G5_QUERY_TIMEOUT"}, 5

    res_timeout, _, _ = await run_order_playbook(
        query="服务商 1008 订单 2012119D2PPTUE 状态",
        datasources=datasources,
        scope_context={"tenant_ids": ["1008"]},
        allowed_tenants=["1008"],
        workspace_id=1,
        actor_user_id=10,
        actor_username="dev_li",
        thread_id="thread-a2-3b",
        turn_id="turn-a2-3b",
        call_datasource_tool=AsyncMock(side_effect=_query_timeout),
    )
    assert res_timeout is not None
    assert res_timeout["status"] == "timeout"
    assert res_timeout["scope_complete"] is False

    shard_mock = AsyncMock(side_effect=_query_timeout)
    res_shard, traces_shard, _ = await run_order_playbook(
        query="订单 2012119D2PPTUE 为什么异常",
        datasources=datasources,
        scope_context={"tenant_ids": ["1008", "1009"]},
        allowed_tenants=["1008", "1009"],
        workspace_id=1,
        actor_user_id=10,
        actor_username="dev_li",
        thread_id="thread-a2-3c",
        turn_id="turn-a2-3c",
        call_datasource_tool=shard_mock,
    )
    assert res_shard is not None
    assert res_shard["status"] == "shard_unknown"
    assert res_shard["scope_complete"] is False
    assert res_shard["checked_archive"] is False
    assert res_shard["budget_used"] == 0
    assert shard_mock.await_count == 0
    assert traces_shard == []

    async def _always_empty(_tool_name: str, _args: dict[str, Any]) -> tuple[dict[str, Any], int]:
        return {"ok": True, "returned_rows": 0, "rows": []}, 3

    res_no_archive, _, _ = await run_order_playbook(
        query="服务商 1008 订单 2012119D2PPTUE 状态",
        datasources=_a2_test_datasources(include_archive=False),
        scope_context={"tenant_ids": ["1008"]},
        allowed_tenants=["1008"],
        workspace_id=1,
        actor_user_id=10,
        actor_username="dev_li",
        thread_id="thread-a2-3d",
        turn_id="turn-a2-3d",
        call_datasource_tool=AsyncMock(side_effect=_always_empty),
    )
    assert res_no_archive is not None
    assert res_no_archive["status"] == "shard_unknown"
    assert res_no_archive["scope_complete"] is False
    assert res_no_archive["checked_archive"] is False

    async def _archive_budget_exceeded(_tool_name: str, args: dict[str, Any]) -> tuple[dict[str, Any], int]:
        if "tb_task_order_history8" in args["sql"]:
            return {
                "ok": False,
                "guardrail_code": "G6_TURN_BUDGET_EXCEEDED",
                "error_code": "G6_TURN_BUDGET_EXCEEDED",
            }, 2
        return {"ok": True, "returned_rows": 0, "rows": []}, 3

    res_archive_budget, _, _ = await run_order_playbook(
        query="服务商 1008 订单 2012119D2PPTUE 状态",
        datasources=datasources,
        scope_context={"tenant_ids": ["1008"]},
        allowed_tenants=["1008"],
        workspace_id=1,
        actor_user_id=10,
        actor_username="dev_li",
        thread_id="thread-a2-3e",
        turn_id="turn-a2-3e",
        call_datasource_tool=AsyncMock(side_effect=_archive_budget_exceeded),
    )
    assert res_archive_budget is not None
    assert res_archive_budget["status"] == "timeout"
    assert res_archive_budget["scope_complete"] is False

    # 主表单表(shard_mod=1)但日志/归档分片不明(shard_mod=100且缺租户)时，必须严格 0 SQL 返回 shard_unknown
    partial_shard_ds = _a2_test_datasources()
    first_ds = next(iter(partial_shard_ds.values()))
    ts = (first_ds.get("raw_sharding_rules") or first_ds["sharding_rules"])["table_semantics"]
    if isinstance(ts, dict):
        ts["order_main"]["shard_mod"] = 1
    else:
        ts[0]["shard_mod"] = 1
    partial_shard_mock = AsyncMock(return_value=({"ok": True, "returned_rows": 0, "rows": []}, 1))
    res_partial_shard, partial_traces, _ = await run_order_playbook(
        query="订单 2012119D2PPTUE 状态",
        datasources=partial_shard_ds,
        scope_context={},
        allowed_tenants=[],
        workspace_id=1,
        actor_user_id=10,
        actor_username="dev_li",
        thread_id="thread-a2-3f",
        turn_id="turn-a2-3f",
        call_datasource_tool=partial_shard_mock,
    )
    assert res_partial_shard is not None
    assert res_partial_shard["status"] == "shard_unknown"
    assert res_partial_shard["checked_archive"] is False
    assert res_partial_shard["scope_complete"] is False
    assert partial_shard_mock.await_count == 0
    assert partial_traces == []

    for item in (res_denied, res_timeout, res_shard, res_no_archive, res_archive_budget, res_partial_shard):
        assert item["status"] != "verified_empty"
        assert item["scope_complete"] is False


@pytest.mark.asyncio
async def test_a2_playbook_verified_empty_and_budget_guard() -> None:
    """A2-4: 主表+日志+归档全空返回 verified_empty；同轮第 7 次 _charge_turn 抛出 G6_TURN_BUDGET_EXCEEDED。"""
    import sys
    from wms_agent.graph.order_playbook import run_order_playbook

    async def _all_empty(_tool_name: str, _args: dict[str, Any]) -> tuple[dict[str, Any], int]:
        return {"ok": True, "returned_rows": 0, "rows": []}, 3

    res, _, _ = await run_order_playbook(
        query="服务商 1008 订单 2012119D2PPTUE 状态",
        datasources=_a2_test_datasources(),
        scope_context={"tenant_ids": ["1008"]},
        allowed_tenants=["1008"],
        workspace_id=1,
        actor_user_id=10,
        actor_username="dev_li",
        thread_id="thread-a2-4",
        turn_id="turn-a2-4",
        call_datasource_tool=AsyncMock(side_effect=_all_empty),
    )
    assert res is not None
    assert res["status"] == "verified_empty"
    assert res["scope_complete"] is True
    assert res["checked_archive"] is True
    assert res["budget_used"] == 3

    for extra_path in (
        str(REPO_ROOT / "apps" / "mcp-server" / "src"),
        str(REPO_ROOT / "apps" / "mcp-server" / ".venv" / "Lib" / "site-packages"),
    ):
        if extra_path not in sys.path:
            sys.path.append(extra_path)

    from wms_mcp.guardrails import GuardrailError
    from wms_mcp.tools.safe_db import _charge_turn

    thread_id = f"thr_{uuid.uuid4().hex}"
    turn_id = f"turn_{uuid.uuid4().hex}"
    for _ in range(8):
        _charge_turn(9901, thread_id, turn_id)

    with pytest.raises(GuardrailError) as exc_info:
        _charge_turn(9901, thread_id, turn_id)
    assert exc_info.value.code == "G6_TURN_BUDGET_EXCEEDED"


@pytest.mark.asyncio
async def test_a2_operator_view_sanitizes_playbook_result(monkeypatch: pytest.MonkeyPatch) -> None:
    """A2-5: 运营视角下 sanitize_playbook_for_operator 与 synthesize_node 输出不得泄露表名、SQL、库名或护栏码。"""
    from unittest.mock import Mock
    from langchain_core.messages import AIMessage
    from wms_agent.graph.nodes import synthesize_node
    from wms_agent.graph.order_playbook import sanitize_playbook_for_operator

    raw_playbook = {
        "status": "timeout",
        "order_no": "2012119D2PPTUE",
        "tenant_id": "1008",
        "base_table": "tb_task_order",
        "datasource_name": "wms-order",
        "safe_summary": (
            "数据源 wms-order 查询 tb_task_order8 失败："
            "SELECT order_no, status FROM tb_task_order8 WHERE order_no = '2012119D2PPTUE' LIMIT 10 "
            "触发 G5_QUERY_TIMEOUT"
        ),
        "checked_archive": True,
        "budget_used": 2,
        "scope_complete": False,
        "tables_checked": {"order_main": "tb_task_order8"},
        "guardrail_code": "G5_QUERY_TIMEOUT",
        "evidence": [
            {
                "role": "order_main",
                "datasource_id": 1,
                "datasource_name": "wms-order",
                "sql": "SELECT order_no, status FROM tb_task_order8 WHERE order_no = '2012119D2PPTUE' LIMIT 10",
                "summary": {"ok": False, "guardrail_code": "G5_QUERY_TIMEOUT"},
            }
        ],
    }

    sanitized = sanitize_playbook_for_operator(raw_playbook)
    sanitized_blob = json.dumps(sanitized, ensure_ascii=False)
    assert set(sanitized.keys()) == {
        "status",
        "order_no",
        "safe_summary",
        "checked_archive",
        "budget_used",
        "scope_complete",
    }
    for forbidden in ("tb_task_order", "SELECT", "wms-order", "guardrail_code", "G5_QUERY_TIMEOUT"):
        assert forbidden not in sanitized_blob

    llm = Mock()
    captured: dict[str, str] = {}
    emitted_tokens: list[str] = []

    async def _fake_stream(messages, *, config):
        captured["user"] = messages[1].content
        yield AIMessage(content="订单 2012119D2PPTUE 在 wms-order 的 tb_task_order8 查询超时。\n")
        yield AIMessage(content="建议联系技术支持跟进核实。")

    llm.astream = _fake_stream
    monkeypatch.setattr("wms_agent.graph.nodes._build_llm", Mock(return_value=llm))
    monkeypatch.setattr(
        "wms_agent.graph.nodes._emit",
        lambda event, data: emitted_tokens.append(data.get("content", "")) if event == "token" else None,
    )

    result = await synthesize_node(
        {
            "user_query": "服务商 1008 订单 2012119D2PPTUE 状态",
            "user_role": "operator",
            "order_context": {
                "playbook_result": raw_playbook,
                "datasource_evidences": raw_playbook["evidence"],
            },
            "tool_traces": [
                {
                    "tool": "safe_readonly_query",
                    "args": {
                        "sql": "SELECT order_no, status FROM tb_task_order8 WHERE order_no = '2012119D2PPTUE' LIMIT 10"
                    },
                    "summary": {
                        "ok": False,
                        "datasource_name": "wms-order",
                        "tables": ["tb_task_order", "tb_task_order8"],
                        "guardrail_code": "G5_QUERY_TIMEOUT",
                    },
                }
            ],
        }
    )

    prompt_and_output = "\n".join(
        [captured["user"], result["final_answer"], "".join(emitted_tokens)]
    )
    for forbidden in ("tb_task_order", "SELECT", "wms-order", "guardrail_code", "G5_QUERY_TIMEOUT"):
        assert forbidden not in prompt_and_output



