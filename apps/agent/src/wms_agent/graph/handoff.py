"""从受控查询和代码工具结果生成可复制的研发交接。"""

from __future__ import annotations

import re
from typing import Any

from wms_agent.mcp_client import CODE_READ_TOOLS, DATASOURCE_READ_TOOLS

_SECRET = re.compile(
    r"password|passwd|pwd\b|secret|token|api[_ -]?key|access[_ -]?key|private[_ -]?key|"
    r"authorization|bearer\s|cookie|credentials?|密码|密钥|令牌|://|sk-[\w-]{10,}|"
    r"AKIA[A-Z0-9]{16}|eyJ[\w-]+\.[\w-]+\.|-----BEGIN",
    re.I,
)
_ABSOLUTE = re.compile(r"[a-zA-Z]:[\\/]|\\\\|(?<![a-zA-Z0-9_.])/[^\s/*]|~/")
_ERROR_BRANCH = re.compile(
    r"\b(?:if\s*\([^;\n]{1,160}\)|if [^:\n]{1,160}:)\s*\{?\s*"
    r"(?:throw new \w*(?:Exception|Error)\b|raise \w*(?:Error|Exception)\b|"
    r"return (?:\w+\.)?(?:fail|error)\s*\()"
)


def _clean(value: Any, limit: int = 120) -> str:
    if not isinstance(value, (str, int)):
        return ""
    text = str(value).strip()
    if _SECRET.search(text) or _ABSOLUTE.search(text):
        return "[已脱敏]"
    return text.replace("~~~", "～").replace(chr(96) * 3, "'''")[:limit]


def _relative(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    path = value.strip().replace("\\", "/")
    if "://" in path or _SECRET.search(path):
        return ""
    if path.startswith(("/", "~/")) or re.match(r"^[A-Za-z]:", path) or "../" in path:
        path = path.rsplit("/", 1)[-1]
    if ":" in path or path in (".", ".."):
        return ""
    return _clean(path, 300)


def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _items(value: Any) -> list:
    return value if isinstance(value, list) else []


def _records(context: dict, traces: list):
    seen = set()
    playbook = _dict(context.get("playbook_result"))
    for group in (context.get("datasource_evidences"), playbook.get("evidence"),
                  context.get("code_evidences"), traces):
        for entry in _items(group):
            record = _dict(entry)
            tool = record.get("tool") or ("safe_readonly_query" if record.get("sql") else "")
            if not isinstance(tool, str) or tool not in CODE_READ_TOOLS | DATASOURCE_READ_TOOLS:
                continue
            result = _dict(record.get("summary"))
            args = {**record, **_dict(record.get("args"))}
            if result or args.get("sql"):
                seen.add(tool)
                yield tool, args, result
    for tool in sorted((CODE_READ_TOOLS | DATASOURCE_READ_TOOLS) - seen):
        if result := _dict(context.get(tool)):
            yield tool, {}, result


def _failure(rows: list, columns: list) -> str:
    for row in rows:
        values = dict(zip(columns, row)) if isinstance(row, list) and all(
            isinstance(c, str) for c in columns
        ) else _dict(row)
        for key, value in values.items():
            field = str(key).lower().replace("_", "")
            status = str(value).strip().lower()
            if field in {"status", "state", "level", "orderstatus", "loglevel", "taskstatus"}:
                if status in {"failed", "failure", "error", "exception", "fatal", "失败", "异常"}:
                    return f"返回记录中 {_clean(key)} 为 {_clean(value)}"
            if field in {"error", "errormsg", "errormessage", "failreason", "exception"}:
                if value and status not in {"0", "false", "none", "null", "无", "正常", "ok", "success", ""}:
                    return f"返回记录含 {_clean(key)} 错误信息"
    return ""


def _query(args: dict, result: dict) -> tuple[dict, str] | None:
    sql = _clean(args.get("sql") or result.get("sql"), 400)
    rows = _items(result.get("rows"))
    columns = _items(result.get("columns"))
    tables = _items(result.get("tables"))
    if not sql and (result.get("ok") is False or not (rows or columns or tables)):
        return None
    count = result.get("returned_rows", result.get("row_count"))
    count = count if isinstance(count, int) and count >= 0 else len(rows)
    reason = _failure(rows, columns) if result.get("ok") is not False else ""
    note = reason or "未发现明确异常标记"
    if result.get("ok") is False:
        note = "查询未成功"
    elif not result:
        note = "仅有查询记录"
    elif not sql and not rows:
        names = [_clean(_dict(t).get("table_name") or t) for t in tables[:6]]
        note = "表结构核查 " + ("、".join(filter(None, names)) or f"{len(columns)} 个字段")
    return {
        "datasource": _clean(result.get("datasource_name") or args.get("datasource_name")
                             or args.get("datasource") or args.get("datasource_id")
                             or result.get("datasource_id")),
        "sql": sql, "row_count": count, "note": note,
    }, reason


def _locations(tool: str, args: dict, result: dict):
    hits = []
    for key in ("matches", "definitions", "table_refs", "hits", "locations", "nodes"):
        hits.extend(_items(result.get(key)))
    for stage in _dict(result.get("flow_stages")).values():
        hits.extend(_items(stage))
    if tool == "read_code_slice" or result.get("rel_path") or result.get("path"):
        hits.append(result)
    for item in hits:
        hit = _dict(item)
        if not hit:
            continue
        snippet = _clean(hit.get("content") or hit.get("snippet") or hit.get("preview"), 240)
        path = _relative(hit.get("rel_path") or hit.get("path") or hit.get("file_path")
                         or (args.get("rel_path") if snippet else None))
        if not (path or snippet):
            continue
        line = hit.get("line_no") or hit.get("line") or hit.get("start_line") or args.get("start_line")
        yield {
            "repo": _clean(hit.get("repo_name") or hit.get("repo") or hit.get("repo_id")
                           or result.get("repo_name") or args.get("repo_id")),
            "path": path,
            "symbol": _clean(hit.get("symbol") or hit.get("mapper_fq") or hit.get("sql_id")
                             or result.get("symbol") or args.get("symbol")),
            "line": line if isinstance(line, int) and line > 0 else 0,
            "snippet": snippet,
        }


def _chains(result: dict):
    for edge in _items(result.get("edges")):
        edge = _dict(edge)
        start = _clean(edge.get("from") or edge.get("caller"))
        end = _clean(edge.get("to") or edge.get("callee"))
        if start and end:
            yield f"{start} → {end}"
    for path in _items(result.get("paths")):
        if path := list(filter(None, map(_clean, _items(path)))):
            yield " → ".join(path)
    for step in _items(result.get("call_chain")):
        if text := _clean(step, 300):
            yield text


def _markdown(summary: str, queries: list, locations: list, chain: list, checks: list) -> str:
    lines = ["# 研发交接", "", summary]
    if queries:
        lines.extend(["", "## 数据核查"])
        for q in queries:
            lines.append(f"- {q['datasource']} · {q['row_count']} 行 · {q['note']}")
            if q["sql"]:
                lines.extend(["~~~sql", q["sql"], "~~~"])
    if locations:
        lines.extend(["", "## 代码位置"])
        for loc in locations:
            line = f" 第 {loc['line']} 行" if loc["line"] else ""
            lines.append(f"- {loc['repo']} {loc['path']}{line} {loc['symbol']}")
            if loc["snippet"]:
                lines.extend(["~~~", loc["snippet"], "~~~"])
    for title, entries in (("调用链", chain), ("下一步核查", checks)):
        if entries:
            lines.extend(["", f"## {title}", *(f"- {item}" for item in entries)])
    return "\n".join(lines)


def build_dev_handoff(
    order_context: dict[str, Any] | None,
    tool_traces: list[dict[str, Any]] | None,
    final_answer: str = "",
) -> dict[str, Any] | None:
    """只从工具证据生成摘要，避免模型结论越过证据边界。"""
    queries, locations, chain = [], [], []
    reason = ""
    for tool, args, result in _records(order_context or {}, tool_traces or []):
        if tool in DATASOURCE_READ_TOOLS:
            if evidence := _query(args, result):
                query, failure = evidence
                if query not in queries:
                    queries.append(query)
                reason = reason or failure
        elif result.get("ok") is not False:
            for loc in _locations(tool, args, result):
                if loc not in locations:
                    locations.append(loc)
            for step in _chains(result):
                if len(chain) < 12 and step not in chain:
                    chain.append(step)
    if not (queries or locations or chain):
        return None

    summary = (reason or "已收集排查线索，尚未确认根因")[:180]
    checks = ["核对同一订单、同一时间段的业务日志和状态变化。"]
    if locations or chain:
        checks.append("对照实际入参，确认运行时经过的分支。")
    if queries:
        checks.append("复核查询条件、数据源和订单所属分表。")
    return {
        "handoff_mode": "root_cause_confirmed" if reason else "call_chain_guide",
        "summary": summary,
        "sql_evidences": queries,
        "code_locations": locations,
        "call_chain": chain,
        "next_checks": checks,
        "markdown": _markdown(summary, queries, locations, chain, checks),
    }
