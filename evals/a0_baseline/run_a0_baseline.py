from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "apps" / "agent" / "src"))
from wms_agent.migrations import DEFAULT_DEMO_PASSWORD  # noqa: E402

BASE = "http://127.0.0.1:8100"
OUT_PATH = Path(__file__).resolve().parent / "baseline_latest.json"

CASES = [
    ("A0_RULE", "dev_li", "跨境云仓物流超期赔付的标准是多少天、封顶多少钱？"),
    ("A0_DEV_ORDER", "dev_li", "服务商 1008 的订单 2012119D2PPTUE 为什么失败？请查库并定位原因"),
    ("A0_DEV_CODE", "dev_li", "订单创建到估算费用的整体业务流程是怎么走的？请结合源码定位关键入口方法"),
    ("A0_OPS_ORDER", "ops_alice", "帮我查一下服务商 1008 的订单 2012119D2PPTUE 现在是什么状态？"),
    ("A0_SUPPORT_ORDER", "support_chen", "帮我核实一下服务商 1008 的订单 2012119D2PPTUE 现在的处理进度，给客户怎么回复？"),
]

DB_KEYS = ("query", "sql", "datasource", "schema", "table", "order")
CODE_KEYS = ("code", "symbol", "repo", "trace", "search", "file", "read_")
PROVIDER_REQUEST = re.compile(
    r"(?<!无)(?<!不)(?<!不需)(?<!无需)(?<!不必)(?<!不需要)"
    r"(?:提供|补充|填写|输入|告知|给出|请问|需要|缺少|确认)[^。！？\n]{0,30}服务商\s*(?:ID|编号)"
    r"|服务商\s*(?:ID|编号)\s*(?:是\s*)?(?:多少|什么|[？?])",
    re.IGNORECASE,
)


def classify_tool(name: str) -> str:
    low = name.lower()
    if any(k in low for k in CODE_KEYS):
        return "code"
    if any(k in low for k in DB_KEYS):
        return "db"
    return "other"


def evaluate_auto_check(
    case_id: str,
    *,
    answer: str,
    error: str,
    tool_calls_total: int,
    db_calls: int,
    code_calls: int,
    stream_missing_label: int,
    hist_count: int,
    hist_missing: int,
) -> bool:
    """按样本类型判定 A0 auto_check，不依赖真实业务模型。"""
    if error or not answer.strip():
        return False
    if case_id == "A0_RULE":
        return not bool(PROVIDER_REQUEST.search(answer))
    if case_id == "A0_DEV_CODE":
        return (
            tool_calls_total > 0
            and code_calls > 0
            and hist_count > 0
            and stream_missing_label == 0
            and hist_missing == 0
        )
    return (
        tool_calls_total > 0
        and db_calls > 0
        and hist_count > 0
        and stream_missing_label == 0
        and hist_missing == 0
    )


def merge_wall_s(intervals: list[tuple[float, float]]) -> float:
    if not intervals:
        return 0.0
    sorted_iv = sorted(intervals)
    merged: list[list[float]] = [[sorted_iv[0][0], sorted_iv[0][1]]]
    for s, e in sorted_iv[1:]:
        if s <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    return round(sum(e - s for s, e in merged), 1)


def inspect_history_traces(state: dict[str, Any] | None) -> tuple[int, int, dict[str, int]]:
    sql_breakdown = {"sql_called": 0, "sql_allowed": 0, "sql_blocked_g3": 0, "sql_blocked_g6": 0}
    if not isinstance(state, dict):
        return 0, 0, sql_breakdown
    traces = state.get("tool_traces")
    if not isinstance(traces, list):
        return 0, 0, sql_breakdown
    items = [x for x in traces if isinstance(x, dict)]
    missing = sum(1 for x in items if not str(x.get("display_label") or "").strip())
    for x in items:
        if x.get("tool") == "safe_readonly_query":
            sql_breakdown["sql_called"] += 1
            summary = x.get("summary") if isinstance(x.get("summary"), dict) else {}
            if summary.get("ok") is True:
                sql_breakdown["sql_allowed"] += 1
            elif summary.get("guardrail_code") == "G3_EXPLAIN_HIGH_COST":
                sql_breakdown["sql_blocked_g3"] += 1
            elif summary.get("guardrail_code") == "G6_TURN_BUDGET_EXCEEDED":
                sql_breakdown["sql_blocked_g6"] += 1
    return len(items), missing, sql_breakdown


async def login(client: httpx.AsyncClient, username: str) -> str:
    resp = await client.post(
        f"{BASE}/api/auth/login",
        json={"username": username, "password": DEFAULT_DEMO_PASSWORD},
        timeout=15,
    )
    resp.raise_for_status()
    return str(resp.json()["access_token"])


async def run_one(
    client: httpx.AsyncClient, sem: asyncio.Semaphore, case_id: str, username: str, question: str
) -> dict[str, Any]:
    async with sem:
        started = None
        duration_s = 0.0
        events: list[tuple[str, dict[str, Any]]] = []
        all_iv: list[tuple[float, float]] = []
        db_iv: list[tuple[float, float]] = []
        code_iv: list[tuple[float, float]] = []
        answer = ""
        thread_id = ""
        error = ""
        state_status = "skipped_no_thread_id"
        thread_state: dict[str, Any] | None = None

        try:
            token = await login(client, username)
            headers = {"Authorization": f"Bearer {token}"}
            body = {"message": question, "bypass_l1": False, "workspace_id": 1}
            started = time.perf_counter()
            async with client.stream(
                "POST", f"{BASE}/api/chat/stream", json=body, headers=headers, timeout=180.0
            ) as resp:
                resp.raise_for_status()
                ev_name = ""
                async for line in resp.aiter_lines():
                    if line.startswith("event:"):
                        ev_name = line[6:].strip()
                    elif line.startswith("data:"):
                        try:
                            data = json.loads(line[5:].strip())
                        except json.JSONDecodeError:
                            continue
                        events.append((ev_name, data))
                        if ev_name == "tool_end":
                            t_end = time.perf_counter() - started
                            dur_s = float(data.get("duration_ms") or 0) / 1000.0
                            iv = (max(0.0, t_end - dur_s), t_end)
                            all_iv.append(iv)
                            kind = classify_tool(str(data.get("tool") or ""))
                            if kind == "db":
                                db_iv.append(iv)
                            elif kind == "code":
                                code_iv.append(iv)
                        elif ev_name == "token":
                            answer += str(data.get("content") or "")
                        elif ev_name == "done":
                            thread_id = str(data.get("thread_id") or "") or thread_id
                        elif ev_name == "error":
                            if isinstance(data, dict) and not thread_id and data.get("thread_id"):
                                thread_id = str(data["thread_id"])
                            if not error:
                                error = str(data.get("message") or data)
            duration_s = round(time.perf_counter() - started, 1)
            started = None
            if thread_id:
                try:
                    st = await client.get(f"{BASE}/api/threads/{thread_id}/state", headers=headers, timeout=20.0)
                    if st.status_code == 200:
                        state_status = "200"
                        thread_state = st.json()
                    else:
                        state_status = f"http_{st.status_code}"
                except Exception as exc:  # noqa: BLE001
                    state_status = f"request_error:{type(exc).__name__}"
            else:
                state_status = "skipped_no_thread_id"
        except Exception as exc:  # noqa: BLE001
            if started is not None:
                duration_s = round(time.perf_counter() - started, 1)
            error = f"{type(exc).__name__}: {exc}"

        tool_ends = [d for e, d in events if e == "tool_end"]
        db_calls = sum(1 for d in tool_ends if classify_tool(str(d.get("tool") or "")) == "db")
        code_calls = sum(1 for d in tool_ends if classify_tool(str(d.get("tool") or "")) == "code")
        stream_missing_label = sum(1 for d in tool_ends if not str(d.get("display_label") or "").strip())

        tool_wall_s = merge_wall_s(all_iv)
        db_wall_s = merge_wall_s(db_iv)
        code_wall_s = merge_wall_s(code_iv)
        non_tool_overhead_s = round(max(0.0, duration_s - tool_wall_s), 1)

        hist_count, hist_missing, sql_breakdown = inspect_history_traces(thread_state)
        auto_check = evaluate_auto_check(
            case_id,
            answer=answer,
            error=error,
            tool_calls_total=len(tool_ends),
            db_calls=db_calls,
            code_calls=code_calls,
            stream_missing_label=stream_missing_label,
            hist_count=hist_count,
            hist_missing=hist_missing,
        )
        done_events = [d for e, d in events if e == "done"]
        usage: Any = "未在SSE暴露"
        for d in done_events:
            if isinstance(d.get("usage"), dict) or isinstance(d.get("token_usage"), dict):
                usage = d.get("usage") or d.get("token_usage")
                break

        return {
            "case_id": case_id,
            "username": username,
            "thread_id": thread_id,
            "state_status": state_status,
            "answer_preview": answer[:300],
            "auto_check": auto_check,
            "duration_s": duration_s,
            "tool_wall_s": tool_wall_s,
            "db_wall_s": db_wall_s,
            "code_wall_s": code_wall_s,
            "non_tool_overhead_s": non_tool_overhead_s,
            "tool_calls_total": len(tool_ends),
            "db_calls": db_calls,
            "code_calls": code_calls,
            "sql_breakdown": sql_breakdown,
            "stream_missing_label": stream_missing_label,
            "history_tool_count": hist_count,
            "history_missing_label": hist_missing,
            "usage": usage,
            "frontend_render_ms": "未实测(SSE直连)",
            "error": error,
        }


async def main() -> None:
    only = {cid.strip() for cid in os.getenv("A0_ONLY", "").split(",") if cid.strip()}
    cases = [case for case in CASES if not only or case[0] in only]
    sem = asyncio.Semaphore(3)
    async with httpx.AsyncClient() as client:
        results = await asyncio.gather(*(run_one(client, sem, cid, user, q) for cid, user, q in cases))
    OUT_PATH.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
