"""A2 表级语义配置解析器与确定性订单排查剧本（零 LLM 规划前置直查）。"""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from typing import Any, Awaitable, Callable

from wms_agent.graph.guards import _DEMO_ENTITY_RE

PLAYBOOK_STATUSES = (
    "main_hit",
    "archive_hit",
    "hot_cold_conflict",
    "permission_denied",
    "timeout",
    "shard_unknown",
    "verified_empty",
)

_VALID_ROLES = ("order_main", "order_log", "order_archive", "fee_freeze")
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_PERMISSION_DENIED_CODES = (
    "G7_SCOPE_DENIED",
    "TENANT_ACCESS_DENIED",
    "G7_MISSING_SCOPE_KEY",
)

_EXPLICIT_TENANT_CAPTURE_RE = re.compile(
    r"(?:supplier_?id|tenant_?id|tenant_?code|服务商\s*(?:ID|编号|编码)?|租户\s*(?:ID|编号|编码)?)"
    r"\s*(?:[:：=（(]|为|是)?\s*([A-Za-z0-9_-]+)(?:[)）])?",
    re.IGNORECASE,
)

_ANCHORED_ORDER_NO_RE = re.compile(
    r"(?:订单号|订单|单号|运单号|运单|任务单号|任务单|出库单号|入库单号|order_?no)"
    r"\s*(?:[:：=#]|为|是)?\s*([A-Za-z0-9][A-Za-z0-9_-]{5,31})",
    re.IGNORECASE,
)

_TOKEN_CANDIDATE_RE = re.compile(r"(?<![A-Za-z0-9_-])([A-Za-z0-9][A-Za-z0-9_-]{5,31})(?![A-Za-z0-9_-])")
_UNIT_FOLLOW_RE = re.compile(r"^\s*(?:条|个|件|元|块|天|小时|分钟|秒|次|行|页|ms)\b", re.IGNORECASE)

_ARCHIVE_LOG_SIGNALS = ("归档", "已归档", "archive")
_ACTIVE_LOG_SIGNALS = (
    "pending_audit",
    "pending_dispatch",
    "pending_ship",
    "shipping",
    "allocating",
    "picking",
    "verifying",
    "packing",
    "processing",
    "in_progress",
    "active",
    "pending",
    "待审核",
    "待分派",
    "待派单",
    "待发货",
    "待出库",
    "待拣货",
    "拣货中",
    "复核中",
    "打包中",
    "配送中",
    "处理中",
    "进行中",
    "未归档",
    "活跃",
)
_FEE_FREEZE_SIGNALS = (
    "费用",
    "冻结",
    "扣费",
    "计费",
    "解冻",
    "余额",
    "账单",
    "调账",
    "赔付",
    "fee",
    "freeze",
    "frozen",
    "billing",
    "charge",
    "deduct",
    "amount",
)

_GUARDRAIL_SCRUB_RE = re.compile(r"\b(?:G\d_[A-Z0-9_]+|TENANT_ACCESS_DENIED|TOOL_EXECUTION_ERROR)\b")
_SQL_SCRUB_RE = re.compile(r"\bSELECT\b[\s\S]*?\bFROM\b\s+[A-Za-z0-9_`.]+", re.IGNORECASE)


def _is_valid_ident(value: Any) -> bool:
    return isinstance(value, str) and bool(_IDENT_RE.fullmatch(value.strip()))


def _is_ascii_digits(value: Any) -> bool:
    if isinstance(value, bool) or value is None:
        return False
    text = str(value).strip()
    return bool(text) and text.isascii() and text.isdigit()


def _parse_single_semantic_entry(
    role: Any,
    cfg: Any,
    *,
    datasource_id: int,
    datasource_name: str,
    max_rows: Any,
) -> dict[str, Any] | None:
    if not isinstance(cfg, dict):
        return None
    if not isinstance(role, str) or role not in _VALID_ROLES:
        return None

    base_table = cfg.get("base_table")
    if not _is_valid_ident(base_table):
        return None
    base_table = base_table.strip()

    shard_mod = cfg.get("shard_mod", 1)
    if shard_mod is None:
        shard_mod = 1
    if isinstance(shard_mod, bool) or not isinstance(shard_mod, int) or shard_mod < 1:
        return None

    suffix_format = cfg.get("suffix_format")
    if suffix_format is None:
        suffix_format = "{mod}"
    if not isinstance(suffix_format, str):
        return None
    try:
        sample_suffix = suffix_format.format(mod=0)
    except Exception:
        return None
    if not _is_valid_ident(f"{base_table}{sample_suffix}"):
        return None

    raw_order_col = cfg.get("order_col")
    if raw_order_col is not None:
        if not _is_valid_ident(raw_order_col):
            return None
        order_col = raw_order_col.strip()
    else:
        raw_order_no_col = cfg.get("order_no_col")
        if raw_order_no_col is not None:
            if not _is_valid_ident(raw_order_no_col):
                return None
            order_col = raw_order_no_col.strip()
        else:
            order_col = "order_no"

    tenant_col: str | None = None
    if cfg.get("tenant_col") is not None:
        if not _is_valid_ident(cfg.get("tenant_col")):
            return None
        tenant_col = str(cfg["tenant_col"]).strip()

    shard_key: str | None = None
    if cfg.get("shard_key") is not None:
        if not _is_valid_ident(cfg.get("shard_key")):
            return None
        shard_key = str(cfg["shard_key"]).strip()

    raw_cols = cfg.get("select_cols")
    if not isinstance(raw_cols, (list, tuple)) or not raw_cols:
        return None
    select_cols: list[str] = []
    for col in raw_cols:
        if not isinstance(col, str) or "*" in col or not _is_valid_ident(col):
            return None
        select_cols.append(col.strip())

    parsed_max_rows = 10
    if isinstance(max_rows, int) and not isinstance(max_rows, bool) and max_rows > 0:
        parsed_max_rows = min(10, max_rows)

    return {
        "role": role,
        "base_table": base_table,
        "shard_mod": shard_mod,
        "suffix_format": suffix_format,
        "order_col": order_col,
        "tenant_col": tenant_col,
        "shard_key": shard_key,
        "select_cols": select_cols,
        "datasource_id": datasource_id,
        "datasource_name": datasource_name,
        "max_rows": parsed_max_rows,
    }


def parse_table_semantics(datasources: dict[int, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """从工作区数据源配置中解析并校验 A2 表级语义定义。"""
    if not isinstance(datasources, dict):
        return {}

    parsed: dict[str, dict[str, Any]] = {}
    for ds_key, ds in datasources.items():
        if not isinstance(ds, dict):
            continue

        rules = ds.get("raw_sharding_rules")
        if not isinstance(rules, dict) or not rules:
            rules = ds.get("sharding_rules")
        if not isinstance(rules, dict):
            continue

        raw_semantics = rules.get("table_semantics")
        if not raw_semantics:
            continue

        raw_ds_id = ds.get("id", ds_key)
        if isinstance(raw_ds_id, bool) or not isinstance(raw_ds_id, int):
            try:
                datasource_id = int(raw_ds_id)
            except (TypeError, ValueError):
                continue
        else:
            datasource_id = raw_ds_id
        datasource_name = str(ds.get("name") or "")
        max_rows = ds.get("max_rows")

        items: list[tuple[Any, Any]] = []
        if isinstance(raw_semantics, list):
            for entry in raw_semantics:
                if isinstance(entry, dict):
                    items.append((entry.get("role"), entry))
        elif isinstance(raw_semantics, dict):
            for role_key, entry in raw_semantics.items():
                if isinstance(entry, dict):
                    role = entry.get("role") or role_key
                    items.append((role, entry))
        else:
            continue

        for role, entry in items:
            normalized = _parse_single_semantic_entry(
                role,
                entry,
                datasource_id=datasource_id,
                datasource_name=datasource_name,
                max_rows=max_rows,
            )
            if normalized is not None and normalized["role"] not in parsed:
                parsed[normalized["role"]] = normalized

    return parsed


def resolve_physical_table(
    table_cfg: dict[str, Any],
    tenant_id: str | int | None,
) -> tuple[str | None, str]:
    """根据 shard_mod 与租户 ID 确定性解析物理表名，分片不明时严禁猜表。"""
    if not isinstance(table_cfg, dict):
        return None, "unknown"

    base_table = table_cfg.get("base_table")
    if not _is_valid_ident(base_table):
        return None, "unknown"
    base_table = str(base_table).strip()

    shard_mod = table_cfg.get("shard_mod", 1)
    if shard_mod is None:
        shard_mod = 1
    if isinstance(shard_mod, bool) or not isinstance(shard_mod, int):
        return None, "unknown"

    if shard_mod <= 1:
        return base_table, "verified"

    if not _is_ascii_digits(tenant_id):
        return None, "unknown"

    mod = int(str(tenant_id).strip()) % shard_mod
    suffix_format = table_cfg.get("suffix_format")
    if suffix_format is None or suffix_format == "":
        suffix_format = "{mod}"
    if not isinstance(suffix_format, str):
        return None, "unknown"

    try:
        suffix = suffix_format.format(mod=mod)
    except Exception:
        return None, "unknown"

    physical_table = f"{base_table}{suffix}"
    if not _is_valid_ident(physical_table):
        return None, "unknown"
    return physical_table, "verified"


def extract_real_order_no(query: str) -> str | None:
    """从用户输入提取真实订单号，自动忽略 Demo 单号、租户 ID 与短数量词。"""
    if not isinstance(query, str) or not query.strip():
        return None

    # 先屏蔽 Demo 实体与显式租户表达式，防止局部数字（如 TT-20260401-001 中的日期）被误提
    masked = re.sub(
        r"[A-Za-z0-9_-]+",
        lambda m: " " if _DEMO_ENTITY_RE.search(m.group(0)) else m.group(0),
        query,
    )
    masked = _EXPLICIT_TENANT_CAPTURE_RE.sub(" ", masked)

    anchored = _ANCHORED_ORDER_NO_RE.search(masked)
    if anchored:
        candidate = anchored.group(1)
        if 6 <= len(candidate) <= 32 and any(ch.isdigit() for ch in candidate):
            return candidate

    for match in _TOKEN_CANDIDATE_RE.finditer(masked):
        candidate = match.group(1)
        if not (6 <= len(candidate) <= 32) or not any(ch.isdigit() for ch in candidate):
            continue
        if candidate.isdigit():
            tail = masked[match.end() : match.end() + 8]
            if _UNIT_FOLLOW_RE.match(tail):
                continue
        return candidate

    return None


def extract_tenant_id(
    query: str,
    scope_context: dict[str, Any] | None,
    allowed_tenants: list[str] | None,
) -> str | None:
    """优先提取 query 中的显式租户/服务商 ID，否则回退到唯一绑定的数字租户。"""
    if isinstance(query, str) and query.strip():
        for match in _EXPLICIT_TENANT_CAPTURE_RE.finditer(query):
            val = (match.group(1) or "").strip()
            if val and any(ch.isdigit() for ch in val):
                return val

    bound: list[str] = []
    seen: set[str] = set()
    candidates: list[Any] = []
    if isinstance(allowed_tenants, list):
        candidates.extend(allowed_tenants)
    if isinstance(scope_context, dict):
        if isinstance(scope_context.get("tenant_ids"), list):
            candidates.extend(scope_context["tenant_ids"])
        if scope_context.get("tenant_id") not in (None, ""):
            candidates.append(scope_context["tenant_id"])

    for item in candidates:
        if isinstance(item, bool) or item is None:
            continue
        val = str(item).strip()
        if val and val not in seen:
            seen.add(val)
            bound.append(val)

    if len(bound) == 1 and _is_ascii_digits(bound[0]):
        return bound[0]
    return None


def sanitize_playbook_for_operator(playbook_result: dict[str, Any]) -> dict[str, Any]:
    """仅保留运营安全字段，剥离表名、SQL、数据源名、evidence、guardrail_code 与原始报错。"""
    if not isinstance(playbook_result, dict):
        return {
            "status": "",
            "order_no": None,
            "safe_summary": "",
            "checked_archive": False,
            "budget_used": 0,
            "scope_complete": False,
        }

    summary_text = str(playbook_result.get("safe_summary") or "")
    sensitive_tokens: set[str] = set()

    for key in ("datasource_name", "table_name", "physical_table", "base_table"):
        val = playbook_result.get(key)
        if isinstance(val, str) and val.strip():
            sensitive_tokens.add(val.strip())

    tables_checked = playbook_result.get("tables_checked")
    if isinstance(tables_checked, dict):
        for tbl in tables_checked.values():
            if isinstance(tbl, str) and tbl.strip():
                sensitive_tokens.add(tbl.strip())

    evidences = playbook_result.get("evidence")
    if isinstance(evidences, list):
        for ev in evidences:
            if not isinstance(ev, dict):
                continue
            ds_name = ev.get("datasource_name")
            if isinstance(ds_name, str) and ds_name.strip():
                sensitive_tokens.add(ds_name.strip())
            sql = ev.get("sql")
            if isinstance(sql, str):
                for tbl in re.findall(r'\bFROM\s+["`]?([A-Za-z_][A-Za-z0-9_]*)', sql, re.IGNORECASE):
                    sensitive_tokens.add(tbl)

    summary_text = _SQL_SCRUB_RE.sub("业务数据", summary_text)
    summary_text = _GUARDRAIL_SCRUB_RE.sub("安全策略拦截", summary_text)
    if sensitive_tokens:
        pattern = "|".join(re.escape(tok) for tok in sorted(sensitive_tokens, key=len, reverse=True))
        summary_text = re.sub(
            rf"(?<![A-Za-z0-9_])(?:{pattern})(?![A-Za-z0-9_])",
            "业务数据",
            summary_text,
            flags=re.IGNORECASE,
        )

    return {
        "status": str(playbook_result.get("status") or ""),
        "order_no": playbook_result.get("order_no"),
        "safe_summary": summary_text,
        "checked_archive": bool(playbook_result.get("checked_archive", False)),
        "budget_used": int(playbook_result.get("budget_used", 0) or 0),
        "scope_complete": bool(playbook_result.get("scope_complete", False)),
    }


def _escape_sql_literal(value: str) -> str:
    return value.replace("'", "''")


def _build_select_sql(
    table_cfg: dict[str, Any],
    physical_table: str,
    order_no: str,
    tenant_id: str | None,
) -> str:
    cols = ", ".join(table_cfg["select_cols"])
    order_col = table_cfg["order_col"]
    where_clauses = [f"{order_col} = '{_escape_sql_literal(order_no)}'"]

    scope_col = table_cfg.get("tenant_col") or table_cfg.get("shard_key")
    if scope_col and tenant_id:
        where_clauses.append(f"{scope_col} = '{_escape_sql_literal(tenant_id)}'")

    limit = int(table_cfg.get("max_rows") or 10)
    limit = max(1, min(10, limit))
    return f"SELECT {cols} FROM {physical_table} WHERE {' AND '.join(where_clauses)} LIMIT {limit}"


def _extract_error_code(summary: dict[str, Any]) -> str:
    return str(summary.get("guardrail_code") or summary.get("error_code") or "")


def _is_permission_denied(summary: dict[str, Any]) -> bool:
    if summary.get("ok") is True:
        return False
    code = _extract_error_code(summary)
    return any(marker in code for marker in _PERMISSION_DENIED_CODES)


def _get_rows(summary: dict[str, Any]) -> list[dict[str, Any]]:
    rows = summary.get("rows")
    return rows if isinstance(rows, list) else []


def _get_returned_rows(summary: dict[str, Any]) -> int:
    count = summary.get("returned_rows")
    if isinstance(count, int) and not isinstance(count, bool):
        return count
    return len(_get_rows(summary))


def _log_rows_indicate_archived(rows: list[dict[str, Any]]) -> bool:
    """精确判断日志行是否表明订单已归档/迁移，避免「未归档」误命中。"""
    status_fields = (
        "status",
        "order_status",
        "orderStatus",
        "state",
        "log_status",
        "logStatus",
        "archive_status",
        "archiveStatus",
    )
    text_fields = ("action", "event", "title", "op_type", "opType", "remark", "content", "message")
    exact_archived = {"archived", "migrated_to_history", "已归档", "归档完成", "归档成功"}
    negations = ("未归档", "非归档", "不归档", "取消归档", "not archived", "unarchived", "non-archived")
    positive_phrases = ("已归档", "归档完成", "归档成功", "迁移至历史", "archived", "migrated_to_history")

    for row in rows:
        if not isinstance(row, dict):
            continue
        for key in status_fields:
            val = row.get(key)
            if isinstance(val, str) and val.strip().lower() in exact_archived:
                return True
        for key in text_fields:
            val = row.get(key)
            if not isinstance(val, str):
                continue
            lowered = val.strip().lower()
            if any(neg in lowered for neg in negations):
                continue
            if any(pos in lowered for pos in positive_phrases):
                return True
    return False


def _log_rows_indicate_active(rows: list[dict[str, Any]]) -> bool:
    """精确判断日志行是否表明订单仍处于活跃流转态，避免「inactive」等误命中。"""
    status_fields = (
        "status",
        "order_status",
        "orderStatus",
        "state",
        "log_status",
        "logStatus",
        "action",
        "event",
        "title",
    )
    active_exact = {sig.lower() for sig in _ACTIVE_LOG_SIGNALS}
    for row in rows:
        if not isinstance(row, dict):
            continue
        for key in status_fields:
            val = row.get(key)
            if isinstance(val, str) and val.strip().lower() in active_exact:
                return True
    return False


def _text_contains_any(text: str, signals: tuple[str, ...]) -> bool:
    lowered = text.lower()
    return any(sig in lowered for sig in signals)


async def run_order_playbook(
    *,
    query: str,
    datasources: dict[int, dict[str, Any]],
    scope_context: dict[str, Any] | None,
    allowed_tenants: list[str] | None,
    workspace_id: int | None,
    actor_user_id: int | None,
    actor_username: str | None,
    thread_id: str | None,
    turn_id: str | None,
    call_datasource_tool: Callable[..., Awaitable[tuple[dict[str, Any], int]]],
    emit: Callable[[str, dict[str, Any]], None] | None = None,
    is_demo_query: bool = False,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], list[dict[str, Any]]]:
    """执行确定性订单排查剧本（<= 4 次受控只读 SQL），返回 (playbook_result, tool_traces, evidences)。"""
    if is_demo_query:
        return None, [], []

    order_no = extract_real_order_no(query)
    if not order_no:
        return None, [], []

    semantics = parse_table_semantics(datasources)
    if "order_main" not in semantics:
        return None, [], []

    tenant_id = extract_tenant_id(query, scope_context, allowed_tenants)
    main_cfg = semantics["order_main"]
    log_cfg = semantics.get("order_log")
    archive_cfg = semantics.get("order_archive")

    # 前置全角色分片校验：任一已配置核心角色分片不明时，严格 0 SQL 返回 shard_unknown
    main_table, main_shard_status = resolve_physical_table(main_cfg, tenant_id)
    log_table: str | None = None
    log_shard_status = "unconfigured"
    if log_cfg is not None:
        log_table, log_shard_status = resolve_physical_table(log_cfg, tenant_id)
    archive_table: str | None = None
    archive_shard_status = "unconfigured"
    if archive_cfg is not None:
        archive_table, archive_shard_status = resolve_physical_table(archive_cfg, tenant_id)

    if (
        main_shard_status != "verified"
        or not main_table
        or (log_cfg is not None and (log_shard_status != "verified" or not log_table))
        or (archive_cfg is not None and (archive_shard_status != "verified" or not archive_table))
    ):
        return (
            {
                "status": "shard_unknown",
                "order_no": order_no,
                "tenant_id": tenant_id,
                "safe_summary": f"订单 {order_no} 所在业务分片尚不明确，请补充服务商或租户编号后再排查。",
                "checked_archive": False,
                "budget_used": 0,
                "scope_complete": False,
                "tables_checked": {},
            },
            [],
            [],
        )

    tool_traces: list[dict[str, Any]] = []
    evidences: list[dict[str, Any]] = []
    tables_checked: dict[str, str] = {}
    budget_used = 0
    max_budget = 4

    async def _invoke_batch(
        specs: list[tuple[str, dict[str, Any], str]],
    ) -> dict[str, dict[str, Any]]:
        nonlocal budget_used
        allowed_specs = specs[: max(0, max_budget - budget_used)]
        if not allowed_specs:
            return {}

        prepared: list[tuple[str, str, dict[str, Any], str, dict[str, Any], dict[str, Any]]] = []
        for role, cfg, physical_table in allowed_specs:
            sql = _build_select_sql(cfg, physical_table, order_no, tenant_id)
            ds_id = cfg["datasource_id"]
            call_id = f"call_{uuid.uuid4().hex[:10]}"
            trace_args = {"datasource_id": ds_id, "sql": sql}
            tool_args = {
                "workspace_id": workspace_id,
                "datasource_id": ds_id,
                "sql": sql,
                "actor_user_id": actor_user_id,
                "actor_username": actor_username,
                "thread_id": thread_id,
                "turn_id": turn_id,
                "source": "mcp",
                "scope_context": scope_context,
            }
            tables_checked[role] = physical_table
            if emit is not None:
                emit("tool_start", {"call_id": call_id, "tool": "safe_readonly_query", "args": trace_args})
            prepared.append((role, call_id, cfg, sql, trace_args, tool_args))

        async def _safe_call(cfg: dict[str, Any], tool_args: dict[str, Any]) -> tuple[dict[str, Any], int]:
            try:
                summary, duration_ms = await call_datasource_tool("safe_readonly_query", tool_args)
                result = dict(summary or {})
                result.setdefault("datasource_name", cfg["datasource_name"])
                return result, int(duration_ms or 0)
            except Exception as exc:
                code = "G5_QUERY_TIMEOUT" if isinstance(exc, (TimeoutError, asyncio.TimeoutError)) else "G5_QUERY_FAILED"
                return {
                    "ok": False,
                    "guardrail_code": code,
                    "error_code": code,
                    "message": str(exc),
                    "datasource_name": cfg["datasource_name"],
                }, 1

        results = await asyncio.gather(*(_safe_call(cfg, tool_args) for _, _, cfg, _, _, tool_args in prepared))
        budget_used += len(prepared)

        by_role: dict[str, dict[str, Any]] = {}
        for (role, call_id, cfg, sql, trace_args, _), (summary, duration_ms) in zip(
            prepared, results, strict=True
        ):
            if emit is not None:
                emit(
                    "tool_end",
                    {
                        "call_id": call_id,
                        "tool": "safe_readonly_query",
                        "duration_ms": duration_ms,
                        "summary": summary,
                    },
                )
            tool_traces.append(
                {
                    "call_id": call_id,
                    "tool": "safe_readonly_query",
                    "args": trace_args,
                    "duration_ms": duration_ms,
                    "summary": summary,
                }
            )
            evidences.append(
                {
                    "role": role,
                    "datasource_id": cfg["datasource_id"],
                    "datasource_name": summary.get("datasource_name") or cfg["datasource_name"],
                    "sql": sql,
                    "summary": summary,
                }
            )
            by_role[role] = summary
        return by_role

    # Phase 1: 并发查 order_main + order_log（分片均已前置校验明确）
    phase1_specs: list[tuple[str, dict[str, Any], str]] = [("order_main", main_cfg, main_table)]
    if log_cfg is not None and log_table:
        phase1_specs.append(("order_log", log_cfg, log_table))

    phase1_res = await _invoke_batch(phase1_specs)
    main_res = phase1_res["order_main"]
    log_res = phase1_res.get("order_log")

    # Phase 2: 主表权限拒绝 / 超时失败判定（均禁查归档、禁判 verified_empty）
    if _is_permission_denied(main_res):
        return (
            {
                "status": "permission_denied",
                "order_no": order_no,
                "tenant_id": tenant_id,
                "safe_summary": f"当前账号无权查询订单 {order_no} 对应租户的数据，已按隔离策略拦截。",
                "checked_archive": False,
                "budget_used": budget_used,
                "scope_complete": False,
                "tables_checked": tables_checked,
                "guardrail_code": _extract_error_code(main_res),
                "evidence": evidences,
            },
            tool_traces,
            evidences,
        )

    if main_res.get("ok") is not True:
        return (
            {
                "status": "timeout",
                "order_no": order_no,
                "tenant_id": tenant_id,
                "safe_summary": f"查询订单 {order_no} 主业务数据时发生超时或服务异常，当前无法确认订单状态。",
                "checked_archive": False,
                "budget_used": budget_used,
                "scope_complete": False,
                "tables_checked": tables_checked,
                "guardrail_code": _extract_error_code(main_res),
                "evidence": evidences,
            },
            tool_traces,
            evidences,
        )

    main_rows = _get_rows(main_res)
    main_count = _get_returned_rows(main_res)
    log_rows = _get_rows(log_res) if log_res and log_res.get("ok") is True else []
    log_count = _get_returned_rows(log_res) if log_res and log_res.get("ok") is True else 0
    archive_res: dict[str, Any] | None = None
    checked_archive = False

    if main_count > 0:
        if log_count > 0 and _log_rows_indicate_archived(log_rows):
            status = "hot_cold_conflict"
            safe_summary = (
                f"在主业务数据中查到订单 {order_no}，但操作日志显示存在归档/迁移记录，存在热冷数据状态冲突。"
            )
        else:
            status = "main_hit"
            safe_summary = f"已在主业务数据中查到订单 {order_no}（共 {main_count} 条记录），核心状态核验完成。"
        scope_complete = True
    else:
        # 主表为空：必须核查归档，严禁直接判 verified_empty
        if archive_cfg is None or not archive_table:
            return (
                {
                    "status": "shard_unknown",
                    "order_no": order_no,
                    "tenant_id": tenant_id,
                    "safe_summary": f"主业务数据未查到订单 {order_no}，且未配置历史归档数据源，无法确认完整范围。",
                    "checked_archive": False,
                    "budget_used": budget_used,
                    "scope_complete": False,
                    "tables_checked": tables_checked,
                    "evidence": evidences,
                },
                tool_traces,
                evidences,
            )

        if budget_used >= max_budget:
            return (
                {
                    "status": "timeout",
                    "order_no": order_no,
                    "tenant_id": tenant_id,
                    "safe_summary": f"排查订单 {order_no} 时已达到单轮查询预算上限，未能完成历史归档核验。",
                    "checked_archive": False,
                    "budget_used": budget_used,
                    "scope_complete": False,
                    "tables_checked": tables_checked,
                    "guardrail_code": "G6_TURN_BUDGET_EXCEEDED",
                    "evidence": evidences,
                },
                tool_traces,
                evidences,
            )

        archive_batch = await _invoke_batch([("order_archive", archive_cfg, archive_table)])
        archive_res = archive_batch["order_archive"]
        checked_archive = True

        if _is_permission_denied(archive_res):
            return (
                {
                    "status": "permission_denied",
                    "order_no": order_no,
                    "tenant_id": tenant_id,
                    "safe_summary": f"核验订单 {order_no} 历史归档数据时权限不足，已按租户隔离策略拦截。",
                    "checked_archive": True,
                    "budget_used": budget_used,
                    "scope_complete": False,
                    "tables_checked": tables_checked,
                    "guardrail_code": _extract_error_code(archive_res),
                    "evidence": evidences,
                },
                tool_traces,
                evidences,
            )

        if archive_res.get("ok") is not True:
            return (
                {
                    "status": "timeout",
                    "order_no": order_no,
                    "tenant_id": tenant_id,
                    "safe_summary": f"查询订单 {order_no} 历史归档数据时发生超时或服务异常，当前无法确认是否存在归档记录。",
                    "checked_archive": True,
                    "budget_used": budget_used,
                    "scope_complete": False,
                    "tables_checked": tables_checked,
                    "guardrail_code": _extract_error_code(archive_res),
                    "evidence": evidences,
                },
                tool_traces,
                evidences,
            )

        archive_count = _get_returned_rows(archive_res)
        if archive_count > 0:
            if log_count > 0 and _log_rows_indicate_active(log_rows):
                status = "hot_cold_conflict"
                safe_summary = (
                    f"订单 {order_no} 已在历史归档数据中查到，但操作日志仍存在活跃态流转记录，存在热冷数据冲突。"
                )
            else:
                status = "archive_hit"
                safe_summary = f"主业务数据未见订单 {order_no}，已在历史归档数据中查到该订单（共 {archive_count} 条记录）。"
            scope_complete = True
        else:
            # 主表空且归档空：若日志有记录 -> hot_cold_conflict；若日志有异常/分片不明 -> 不得判 verified_empty
            if log_res is not None:
                if _is_permission_denied(log_res):
                    return (
                        {
                            "status": "permission_denied",
                            "order_no": order_no,
                            "tenant_id": tenant_id,
                            "safe_summary": f"核验订单 {order_no} 操作日志数据时权限不足，无法确认完整范围。",
                            "checked_archive": True,
                            "budget_used": budget_used,
                            "scope_complete": False,
                            "tables_checked": tables_checked,
                            "guardrail_code": _extract_error_code(log_res),
                            "evidence": evidences,
                        },
                        tool_traces,
                        evidences,
                    )
                if log_res.get("ok") is not True:
                    return (
                        {
                            "status": "timeout",
                            "order_no": order_no,
                            "tenant_id": tenant_id,
                            "safe_summary": f"核验订单 {order_no} 操作日志时发生超时或服务异常，无法确认完整范围。",
                            "checked_archive": True,
                            "budget_used": budget_used,
                            "scope_complete": False,
                            "tables_checked": tables_checked,
                            "guardrail_code": _extract_error_code(log_res),
                            "evidence": evidences,
                        },
                        tool_traces,
                        evidences,
                    )
            if log_count > 0:
                status = "hot_cold_conflict"
                safe_summary = (
                    f"主业务数据与历史归档均未查到订单 {order_no}，但操作日志中存在该单记录，存在状态不一致。"
                )
            else:
                status = "verified_empty"
                safe_summary = f"已完成订单 {order_no} 的主业务数据、操作日志及历史归档核验，均未查到相关记录。"
            scope_complete = True

    # Phase 3: 按需（<= 1 次 SQL）核查 fee_freeze
    freeze_res: dict[str, Any] | None = None
    freeze_cfg = semantics.get("fee_freeze")
    if (
        status in ("main_hit", "archive_hit", "hot_cold_conflict")
        and freeze_cfg is not None
        and budget_used < max_budget
    ):
        freeze_table, freeze_shard_status = resolve_physical_table(freeze_cfg, tenant_id)
        has_fee_signal = (
            _text_contains_any(query, _FEE_FREEZE_SIGNALS)
            or _rows_contain_any(main_rows, _FEE_FREEZE_SIGNALS)
            or _rows_contain_any(log_rows, _FEE_FREEZE_SIGNALS)
        )
        if freeze_shard_status == "verified" and freeze_table and has_fee_signal:
            freeze_batch = await _invoke_batch([("fee_freeze", freeze_cfg, freeze_table)])
            freeze_res = freeze_batch.get("fee_freeze")
            if freeze_res and freeze_res.get("ok") is True:
                freeze_count = _get_returned_rows(freeze_res)
                if freeze_count > 0:
                    safe_summary += f" 已补充核验到 {freeze_count} 条费用/冻结关联记录。"
                else:
                    safe_summary += " 已补充核验费用/冻结明细，暂未见相关冻结记录。"

    playbook_result: dict[str, Any] = {
        "status": status,
        "order_no": order_no,
        "tenant_id": tenant_id,
        "safe_summary": safe_summary,
        "checked_archive": checked_archive,
        "budget_used": budget_used,
        "scope_complete": scope_complete,
        "tables_checked": tables_checked,
        "evidence": evidences,
    }
    if freeze_res is not None:
        playbook_result["fee_freeze"] = freeze_res
    if archive_res is not None:
        playbook_result["archive"] = archive_res

    return playbook_result, tool_traces, evidences
