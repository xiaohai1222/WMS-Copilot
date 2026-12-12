"""三角色端到端验收脚本（直连运行中的 Agent 服务，不走 Mock）。

用法（PowerShell）：
    $env:E2E_PASSWORD = "<演示账号密码>"
    apps/agent/.venv/Scripts/python.exe evals/e2e_role_acceptance.py
可选环境变量：
    E2E_BASE        默认 http://127.0.0.1:8100
    E2E_CONCURRENCY 默认 3（LLM 调用为 I/O 密集，用协程并发）
    E2E_ONLY        只跑指定用例 id，逗号分隔，如 OP1,DEV1

每条检查输出 PASS/FAIL；全部通过退出码 0，否则 1。
原始 SSE 事件落盘到 evals/reports/e2e_<时间戳>/<用例>.jsonl，便于复盘。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import httpx

BASE = os.environ.get("E2E_BASE", "http://127.0.0.1:8100").rstrip("/")
PASSWORD = os.environ.get("E2E_PASSWORD", "")
CONCURRENCY = int(os.environ.get("E2E_CONCURRENCY", "3"))
ONLY = {x.strip() for x in os.environ.get("E2E_ONLY", "").split(",") if x.strip()}
STREAM_TIMEOUT = 180.0

ORDER_NO = "2012119D2PPTUE"
SUPPLIER = "1008"

# V1 虚构 Demo 知识库的典型特征（真实工作区回答中不应出现）
V1_DEMO_MARKERS = ["3.50 元", "3.5元/单", "charge_count", "CB2026", "SKU-WH-", "云途 7 天", "orders_archive"]
V1_DEMO_DOC_RE = re.compile(r"0[1-5]_[a-z_]+\.md")
INTERNAL_LABEL_TERMS = ["MCP", "RAG", "hybrid", "rerank", "LangGraph"]
MACHINE_CLICHES = ["很高兴为您服务", "综上所述", "希望以上内容对您有所帮助"]


# ------------------------------------------------------------------
# 运行结果容器
# ------------------------------------------------------------------
@dataclass
class RunResult:
    case_id: str
    thread_id: str = ""
    events: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    answer: str = ""
    error: str = ""
    duration_s: float = 0.0
    thread_state: dict[str, Any] | None = None

    def of(self, name: str) -> list[dict[str, Any]]:
        return [d for e, d in self.events if e == name]

    def tool_ends(self, tool: str | None = None) -> list[dict[str, Any]]:
        return [d for d in self.of("tool_end") if tool is None or d.get("tool") == tool]

    def tool_starts(self, tool: str | None = None) -> list[dict[str, Any]]:
        return [d for d in self.of("tool_start") if tool is None or d.get("tool") == tool]

    def dump(self, items: list[dict[str, Any]]) -> str:
        return json.dumps(items, ensure_ascii=False)


Check = tuple[str, str, Callable[[RunResult], tuple[bool, str]]]  # (check_id, 描述, 判定函数)


def _absent(text: str, terms: list[str]) -> tuple[bool, str]:
    hit = [t for t in terms if t in text]
    return (not hit, f"命中: {hit}" if hit else "")


def _present_any(text: str, terms: list[str]) -> tuple[bool, str]:
    hit = [t for t in terms if t in text]
    return (bool(hit), f"命中: {hit}" if hit else f"均未出现: {terms}")


# ------------------------------------------------------------------
# 通用检查
# ------------------------------------------------------------------
def chk_finished(r: RunResult) -> tuple[bool, str]:
    if r.error:
        return False, r.error
    errs = r.of("error")
    if errs:
        return False, f"SSE error: {errs[0]}"
    if not r.of("done"):
        return False, "未收到 done 事件"
    if len(r.answer.strip()) < 20:
        return False, f"回答过短: {r.answer[:60]!r}"
    return True, f"{r.duration_s:.0f}s, 回答 {len(r.answer)} 字"


def chk_no_v1_demo(r: RunResult) -> tuple[bool, str]:
    ok, msg = _absent(r.answer, V1_DEMO_MARKERS)
    if not ok:
        return ok, "回答含 V1 Demo 内容 " + msg
    cites = r.dump(r.of("citations"))
    docs = sorted(set(V1_DEMO_DOC_RE.findall(cites)))
    if docs:
        return False, f"引用了 V1 Demo 文档: {docs}"
    return True, ""


def chk_no_budget_exhausted(r: RunResult) -> tuple[bool, str]:
    blob = r.dump(r.tool_ends())
    return _absent(blob, ["G6_TURN_BUDGET_EXCEEDED"])


def chk_no_cliche(r: RunResult) -> tuple[bool, str]:
    return _absent(r.answer, MACHINE_CLICHES)


def chk_labels_clean(r: RunResult) -> tuple[bool, str]:
    labels = " | ".join(str(d.get("label") or "") for d in r.of("node_status"))
    labels += " | " + " | ".join(str(d.get("display_label") or "") for d in r.tool_starts())
    return _absent(labels, INTERNAL_LABEL_TERMS)


def chk_history_restorable(r: RunResult) -> tuple[bool, str]:
    st = r.thread_state
    if st is None:
        return False, "未能拉取 /api/threads/{id}/state"
    missing = [k for k in ("citations", "tool_traces") if not isinstance(st.get(k), list)]
    if missing:
        return False, f"历史会话缺少字段（刷新后右侧面板与引用角标会清空）: {missing}"
    if r.of("citations") and not st["citations"]:
        return False, "实时有引用，但历史状态 citations 为空"
    if r.tool_ends() and not st["tool_traces"]:
        return False, "实时有工具调用，但历史状态 tool_traces 为空"
    return True, ""


# ------------------------------------------------------------------
# 角色专属检查
# ------------------------------------------------------------------
OPERATOR_FORBIDDEN = [
    "建议回复口径", "可告知客户", "回复客户", "回复卖家", "告知卖家",
    "wms-exe", "wms-api", "wms-run", "tb_", "SELECT ", "Impl.java", "Controller",
]


def chk_op_wording(r: RunResult) -> tuple[bool, str]:
    return _absent(r.answer, OPERATOR_FORBIDDEN)


def chk_op_timeline(r: RunResult) -> tuple[bool, str]:
    ends = r.tool_ends("safe_readonly_query")
    if not ends:
        return False, "本轮未调用查询工具，无法验证业务速览"
    rows = [row for d in ends for row in ((d.get("summary") or {}).get("rows") or [])]
    if not rows:
        return False, "运营视角 tool_end.summary 不含 rows，右侧业务速览时间线不会渲染"
    leaked = sorted({k for row in rows if isinstance(row, dict) for k in row
                     if re.search(r"(?i)sql|datasource|supplierid|companyid|taskid|^id$", k)})
    if leaked:
        return False, f"运营时间线泄露内部字段: {leaked}"
    blob = r.dump(ends)
    if re.search(r"(?i)\bselect\b.+\bfrom\b", blob):
        return False, "运营 tool_end 泄露 SQL"
    return True, f"{len(rows)} 行时间线"


def chk_support_handoff(r: RunResult) -> tuple[bool, str]:
    return _present_any(r.answer, ["转研发", "研发排查"])


def chk_support_tool_detail(r: RunResult) -> tuple[bool, str]:
    ends = r.tool_ends()
    if not ends:
        return True, "本轮无工具调用"
    hidden = [d for d in ends if d.get("hidden_details") is True]
    # 契约：hidden_details 由后端统一决定，客服可看到工具结论摘要（不能出现前端展开后空白）
    if len(hidden) == len(ends):
        return False, "客服的工具事件全部 hidden_details=True"
    return True, ""


def chk_dev_reached_entry(r: RunResult) -> tuple[bool, str]:
    blob = r.dump(r.tool_starts()) + r.dump(r.tool_ends())
    return _present_any(blob, ["saveApiOrder", "saveTaskOrderAndPlusAndItem", "calculateFrozenBill"])


def chk_dev_answer_entry(r: RunResult) -> tuple[bool, str]:
    return _present_any(r.answer, ["saveApiOrder", "saveTaskOrderAndPlusAndItem", "calculateFrozenBill", "TaskOrderServiceImpl"])


def chk_dev_no_chinese_grep_loop(r: RunResult) -> tuple[bool, str]:
    n = sum(1 for d in r.tool_starts() if "估算处理费用失败" in json.dumps(d.get("args") or {}, ensure_ascii=False))
    return (n <= 1, f"用中文报错原文检索 {n} 次")


def chk_dev_flow_real(r: RunResult) -> tuple[bool, str]:
    return _present_any(r.answer, ["createOrder", "saveApiOrder", "ApiController", "calculateFrozenBill"])


def chk_workspace_flag(_r: RunResult) -> tuple[bool, str]:
    ws = WORKSPACES_CACHE
    if not ws:
        return False, "未拉取到工作区"
    missing = [w.get("slug") for w in ws if "has_real_sources" not in w]
    if missing:
        return False, f"工作区缺少 has_real_sources 字段（欢迎页/知识库无法区分 Demo 与真实）: {missing}"
    return True, ""


WORKSPACES_CACHE: list[dict[str, Any]] = []

COMMON: list[Check] = [
    ("finished", "正常完成", chk_finished),
    ("no_v1_demo", "无 V1 Demo 污染", chk_no_v1_demo),
    ("no_cliche", "无机器套话", chk_no_cliche),
    ("history", "刷新后可还原引用与工具", chk_history_restorable),
]


@dataclass
class Case:
    case_id: str
    username: str
    question: str
    checks: list[Check]


CASES: list[Case] = [
    Case("OP1", "ops_alice",
         f"服务商{SUPPLIER}，订单{ORDER_NO} 保存时提示估算处理费用失败，是什么原因，影响发货吗",
         COMMON + [
             ("op_wording", "运营口径（不出现回复客户话术与技术黑话）", chk_op_wording),
             ("op_timeline", "业务速览时间线有数据且已脱敏", chk_op_timeline),
             ("labels", "进度文案无内部术语", chk_labels_clean),
             ("ws_flag", "工作区带 Demo/真实标识", chk_workspace_flag),
         ]),
    Case("SUP1", "support_chen",
         f"服务商{SUPPLIER}的订单{ORDER_NO}，客户反馈保存时提示估算处理费用失败，帮我查下原因",
         COMMON + [
             ("sup_handoff", "带转研发排查信息", chk_support_handoff),
             ("sup_tools", "客服可见工具结论", chk_support_tool_detail),
             ("labels", "进度文案无内部术语", chk_labels_clean),
         ]),
    Case("DEV1", "dev_li",
         f"查一下订单 {ORDER_NO}（服务商 {SUPPLIER}）在 wms_log 日志库里的执行记录，并结合代码定位方法分支，分析为什么\"估算处理费用失败\"",
         COMMON + [
             ("dev_trace", "读码走到保存/估费入口方法", chk_dev_reached_entry),
             ("dev_answer", "回答点名真实入口方法", chk_dev_answer_entry),
             ("dev_grep", "不反复搜中文报错原文", chk_dev_no_chinese_grep_loop),
             ("budget", "未耗尽查库预算", chk_no_budget_exhausted),
         ]),
    Case("DEV2", "dev_li",
         "订单创建到估算费用的整体业务流程是怎么走的？",
         COMMON + [
             ("dev_flow", "流程基于真实代码入口", chk_dev_flow_real),
         ]),
]


# ------------------------------------------------------------------
# 执行
# ------------------------------------------------------------------
TOKENS: dict[str, str] = {}


async def login(client: httpx.AsyncClient, username: str) -> str:
    if username in TOKENS:
        return TOKENS[username]
    resp = await client.post(f"{BASE}/api/auth/login", json={"username": username, "password": PASSWORD})
    resp.raise_for_status()
    TOKENS[username] = resp.json()["access_token"]
    return TOKENS[username]


async def run_case(client: httpx.AsyncClient, case: Case, out_dir: Path, sem: asyncio.Semaphore,
                   progress: dict[str, str]) -> RunResult:
    r = RunResult(case.case_id)
    async with sem:
        progress[case.case_id] = "运行中"
        started = time.perf_counter()
        try:
            token = await login(client, case.username)
            headers = {"Authorization": f"Bearer {token}"}
            body = {"message": case.question, "bypass_l1": True}
            async with client.stream("POST", f"{BASE}/api/chat/stream", json=body, headers=headers,
                                     timeout=STREAM_TIMEOUT) as resp:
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
                        r.events.append((ev_name, data))
                        if ev_name == "token":
                            r.answer += str(data.get("content") or "")
                        elif ev_name == "done":
                            r.thread_id = str(data.get("thread_id") or "")
            if r.thread_id:
                st = await client.get(f"{BASE}/api/threads/{r.thread_id}/state", headers=headers, timeout=20)
                if st.status_code == 200:
                    r.thread_state = st.json()
        except Exception as exc:  # noqa: BLE001 - 验收脚本需要兜住所有异常并记为失败
            r.error = f"{type(exc).__name__}: {exc}"
        r.duration_s = time.perf_counter() - started
        progress[case.case_id] = "完成" if not r.error else "异常"
    with (out_dir / f"{case.case_id}.jsonl").open("w", encoding="utf-8") as fh:
        for e, d in r.events:
            fh.write(json.dumps({"event": e, "data": d}, ensure_ascii=False) + "\n")
        fh.write(json.dumps({"event": "_answer", "data": r.answer}, ensure_ascii=False) + "\n")
        fh.write(json.dumps({"event": "_thread_state", "data": r.thread_state}, ensure_ascii=False, default=str) + "\n")
    return r


async def report_progress(progress: dict[str, str], started: float, stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=15)
        except asyncio.TimeoutError:
            done = sum(1 for v in progress.values() if v in ("完成", "异常"))
            print(f"[进度] {done}/{len(progress)} 已完成，耗时 {time.perf_counter() - started:.0f}s，"
                  f"状态 {progress}", flush=True)


async def main() -> int:
    if not PASSWORD:
        print("请先设置环境变量 E2E_PASSWORD（演示账号密码）", file=sys.stderr)
        return 2
    cases = [c for c in CASES if not ONLY or c.case_id in ONLY]
    out_dir = Path(__file__).parent / "reports" / f"e2e_{time.strftime('%Y%m%d_%H%M%S')}"
    out_dir.mkdir(parents=True, exist_ok=True)
    started = time.perf_counter()
    async with httpx.AsyncClient() as client:
        tok = await login(client, cases[0].username)
        ws = await client.get(f"{BASE}/api/workspaces", headers={"Authorization": f"Bearer {tok}"}, timeout=10)
        if ws.status_code == 200:
            payload = ws.json()
            WORKSPACES_CACHE.extend(payload.get("workspaces", payload) if isinstance(payload, dict) else payload)
        progress = {c.case_id: "排队" for c in cases}
        stop = asyncio.Event()
        reporter = asyncio.create_task(report_progress(progress, started, stop))
        sem = asyncio.Semaphore(CONCURRENCY)
        results = await asyncio.gather(*(run_case(client, c, out_dir, sem, progress) for c in cases))
        stop.set()
        await reporter

    total = failed = 0
    print("\n================ 验收结果 ================")
    for case, r in zip(cases, results):
        print(f"\n[{case.case_id}] {case.username} · {case.question[:40]}… ({r.duration_s:.0f}s)")
        for cid, desc, fn in case.checks:
            total += 1
            try:
                ok, msg = fn(r)
            except Exception as exc:  # noqa: BLE001
                ok, msg = False, f"检查自身异常 {type(exc).__name__}: {exc}"
            failed += 0 if ok else 1
            print(f"  {'PASS' if ok else 'FAIL'}  {cid:<12} {desc}{('  -> ' + msg) if msg else ''}")
    print(f"\n合计 {total - failed}/{total} 通过，用时 {time.perf_counter() - started:.0f}s，原始事件: {out_dir}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
