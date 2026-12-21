"""Read-only datasource access and audit persistence."""

from __future__ import annotations

import asyncio
import json
import math
import re
import threading
from collections import OrderedDict
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from time import monotonic
from typing import Any, Callable
from urllib.parse import unquote, urlsplit

import anyio
import psycopg
import pymysql
import sqlglot
from psycopg.rows import dict_row
from sqlglot import exp

from wms_mcp.db import db
from wms_mcp.guardrails import (
    DIALECTS,
    PRIVATE_TABLES,
    SYSTEM_SCHEMAS,
    CheckedQuery,
    GuardrailError,
    check_plan,
    check_query,
    redact_sql,
    resolve_dsn,
    validate_scope_guardrail,
)

try:
    from wms_mcp.guardrails import is_sensitive_column
except ImportError:  # 护栏模块尚未导出公开函数时回退到内部实现
    from wms_mcp.guardrails import SENSITIVE_COLUMNS, _is_sensitive_column, normalize_col_name

    def is_sensitive_column(name: str, sensitive_columns: Any = None) -> bool:
        names = SENSITIVE_COLUMNS.union(sensitive_columns or [])
        return _is_sensitive_column(str(name), {normalize_col_name(item) for item in names})

RESULT_LIMIT = 65_536
POOL_WAIT = 2.0
CACHE_TTL = 60.0
COLUMN_CACHE_TTL = 600.0
TABLE_CATALOG_TTL = 600.0
TURN_WINDOW = 300.0
TURN_MAX_EFFECTIVE_QUERIES = 8
TURN_MAX_FAILED_QUERIES = 6
TURN_MAX_TOTAL_ATTEMPTS = 12
TURN_MAX_ELAPSED_MS = 15_000
TURN_MIN_TIMEOUT_MS = 200
COMMENT_MAX_CHARS = 120
AUDIT_SOURCES = frozenset({"mcp", "admin_dry_run"})
DSN_WITH_PASSWORD = re.compile(r"(?i)(?:postgres(?:ql)?|mysql(?:\+pymysql)?)://[^\s]+")
CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f]+")


@dataclass(eq=False)
class DatasourcePool:
    engine: str
    dsn: str = field(repr=False)
    max_connections: int
    timeout_ms: int
    semaphore: asyncio.Semaphore = field(init=False)
    borrowers: int = 0
    idle: list = field(default_factory=list, repr=False)
    lock: Any = field(default_factory=threading.Lock, repr=False)

    def __post_init__(self) -> None:
        self.semaphore = asyncio.Semaphore(self.max_connections)

    def _connect(self):
        seconds = max(2, math.ceil(self.timeout_ms / 1000))
        if self.engine == "postgresql":
            return psycopg.connect(self.dsn, connect_timeout=seconds, row_factory=dict_row)
        url = urlsplit(self.dsn)
        return pymysql.connect(
            host=url.hostname, port=url.port or 3306, user=unquote(url.username or ""),
            password=unquote(url.password or ""), database=unquote(url.path.strip("/")),
            connect_timeout=seconds, read_timeout=seconds + 1, write_timeout=seconds + 1,
            charset="utf8mb4", cursorclass=pymysql.cursors.DictCursor,
        )

    @contextmanager
    def connection(self):
        with self.lock:
            conn = self.idle.pop() if self.idle else None
        if conn is not None:
            try:
                if self.engine == "mysql":
                    conn.ping(reconnect=False)
                    alive = True
                else:
                    alive = not conn.closed
            except Exception:
                alive = False
            if not alive:
                with suppress(Exception):
                    conn.close()
                conn = None
        if conn is None:
            conn = self._connect()
        try:
            yield conn
            conn.rollback()
        except BaseException:
            with suppress(Exception):
                conn.close()
            raise
        else:
            with self.lock:
                self.idle.append(conn)

    def close(self) -> None:
        with self.lock:
            for conn in self.idle:
                with suppress(Exception):
                    conn.close()
            self.idle.clear()


@dataclass(eq=False)
class _TurnBudget:
    expires_at: float
    effective_queries: int = 0
    failed_queries: int = 0
    total_attempts: int = 0
    total_elapsed_ms: int = 0
    in_flight: int = 0


_pools: OrderedDict[tuple[asyncio.AbstractEventLoop, int, int], DatasourcePool] = OrderedDict()
_turns: OrderedDict[tuple[int, str] | tuple[int, str, str], _TurnBudget] = OrderedDict()
_cache: OrderedDict[tuple, tuple[float, dict]] = OrderedDict()
_column_cache: OrderedDict[tuple, tuple[float, frozenset[str]]] = OrderedDict()
_table_catalog_cache: OrderedDict[tuple, tuple[float, dict[str, Any]]] = OrderedDict()
_state_lock = threading.Lock()


def close_datasource_pools() -> None:
    with _state_lock:
        for pool in _pools.values():
            pool.close()
        _pools.clear()
        _turns.clear()
        _cache.clear()
        _column_cache.clear()
        _table_catalog_cache.clear()


async def _lookup(workspace_id: int, datasource_id: int) -> dict | None:
    return await db.fetch_one(
        "SELECT * FROM workspace_datasources WHERE workspace_id = %s AND id = %s",
        (workspace_id, datasource_id),
    )


def _active(source: dict | None) -> dict:
    if not source or not source["is_active"]:
        raise GuardrailError("G1_DATASOURCE_UNAVAILABLE", "数据源不存在、未启用或不属于当前工作区")
    return source


async def _run(source: dict, operation: Callable) -> Any:
    loop = asyncio.get_running_loop()
    key = (loop, source["workspace_id"], source["id"])
    engine = source["engine"]
    dsn = resolve_dsn(source["dsn_ref"], engine)
    size = min(5, max(1, int(source["max_connections"])))
    timeout = int(source["query_timeout_ms"])
    with _state_lock:
        pool = _pools.get(key)
        if pool is None or (pool.engine, pool.dsn, pool.max_connections, pool.timeout_ms) != (engine, dsn, size, timeout):
            if pool is not None:
                if pool.borrowers:
                    raise GuardrailError("G1_POOL_SATURATED", "数据源配置已变更，连接正在释放")
                pool.close()
            elif len(_pools) >= 64:
                expired = next((k for k, candidate in _pools.items() if not candidate.borrowers), None)
                if expired is None:
                    raise GuardrailError("G1_POOL_SATURATED", "数据源连接池已满")
                _pools.pop(expired).close()
            pool = _pools[key] = DatasourcePool(engine, dsn, size, timeout)
        _pools.move_to_end(key)
        pool.borrowers += 1

    async def run_with_connection():
        def execute():
            with pool.connection() as conn:
                _configure_session(conn, engine, timeout)
                return operation(conn)

        try:
            try:
                await asyncio.wait_for(pool.semaphore.acquire(), POOL_WAIT)
            except TimeoutError:
                raise GuardrailError("G1_POOL_SATURATED", "等待数据源连接超时") from None
            try:
                return await anyio.to_thread.run_sync(execute)
            finally:
                pool.semaphore.release()
        finally:
            with _state_lock:
                pool.borrowers -= 1

    return await run_with_connection()


def _configure_session(conn, engine: str, timeout: int) -> None:
    with conn.cursor() as cur:
        if engine == "postgresql":
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute(f"SET LOCAL statement_timeout = {timeout}")
            cur.execute("SET LOCAL search_path = pg_catalog, public")
        else:
            cur.execute("SET SESSION TRANSACTION READ ONLY")
            try:
                cur.execute(f"SET SESSION MAX_EXECUTION_TIME = {timeout}")
            except (pymysql.err.OperationalError, pymysql.err.ProgrammingError) as exc:
                if not exc.args or exc.args[0] not in {1193, 1064}:
                    raise
                # Older MySQL and MariaDB can rely on the driver's read_timeout.
            cur.execute("START TRANSACTION READ ONLY")


def _explain(cur, engine: str, sql: str) -> int:
    if engine == "postgresql":
        cur.execute("EXPLAIN (FORMAT JSON, VERBOSE TRUE) " + sql)
        plan = cur.fetchone()["QUERY PLAN"]

        def relation_size(node: dict) -> float:
            cur.execute(
                """SELECT c.reltuples FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                   WHERE n.nspname = %s AND c.relname = %s""",
                (node.get("Schema", "public"), node.get("Relation Name")),
            )
            row = cur.fetchone()
            return float(row["reltuples"]) if row else 0

        return check_plan(plan, engine, relation_size)
    try:
        cur.execute("EXPLAIN FORMAT=JSON " + sql)
        plan = json.loads(next(iter(cur.fetchone().values())))
    except pymysql.err.ProgrammingError as exc:
        if exc.args[0] not in {1064, 1235, 1791}:
            raise
        cur.execute("EXPLAIN " + sql)
        plan = cur.fetchall()
    return check_plan(plan, engine)


def _clean_value(value: Any) -> Any:
    if isinstance(value, str):
        return DSN_WITH_PASSWORD.sub("[连接串已隐藏]", value)
    if isinstance(value, dict):
        return {
            key: "***"
            if isinstance(key, str) and (
                key.casefold() in {"dsn_ref", "password", "secret", "token", "api_key"}
                or is_sensitive_column(key, [])
            )
            else _clean_value(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_clean_value(item) for item in value]
    return value


def _query(conn, engine: str, query: CheckedQuery, dry_run: bool, max_rows: int) -> dict:
    try:
        with conn.cursor() as cur:
            estimated = _explain(cur, engine, query.sql)
    except GuardrailError:
        raise
    except (psycopg.errors.QueryCanceled, pymysql.err.OperationalError):
        raise
    except Exception:
        raise GuardrailError("G3_EXPLAIN_FAILED", "无法生成或读取执行计划") from None
    result: dict[str, Any] = {
        "ok": True, "decision": "allowed", "estimated_rows": estimated,
        "rows": [], "columns": [], "masked_columns": [], "returned_rows": 0, "result_bytes": 2,
        "dry_run": dry_run, "cached": False,
    }
    if dry_run:
        return result

    cur = conn.cursor(name="wms_readonly") if engine == "postgresql" else conn.cursor(pymysql.cursors.SSCursor)
    try:
        cur.execute(query.sql)
        if engine == "postgresql":
            # Server cursors learn result metadata on the first FETCH.
            first = cur.fetchone()
        else:
            first = None
        names = [str(column[0]) for column in cur.description]
        safe_names = [DSN_WITH_PASSWORD.sub("[连接串已隐藏]", name) for name in names]
        result["columns"] = list(safe_names)
        masked_names = {safe_names[pos] for pos in query.sensitive_positions}
        masked_names.update(name for name in safe_names if is_sensitive_column(name, []))
        result["masked_columns"] = sorted(masked_names)
        row_count = 0
        row = first if engine == "postgresql" else cur.fetchone()
        while row is not None:
            row_count += 1
            if row_count > max_rows:
                raise GuardrailError("G2_LIMIT_EXCEEDED", "结果行数超过上限", estimated)
            values = [row[name] for name in names] if isinstance(row, dict) else row
            masked = {
                name: "***" if name in masked_names else _clean_value(value)
                for name, value in zip(safe_names, values)
            }
            encoded = json.dumps(masked, ensure_ascii=False, default=str, allow_nan=False, separators=(",", ":"))
            result["result_bytes"] += len(encoded.encode("utf-8")) + (row_count > 1)
            if result["result_bytes"] > RESULT_LIMIT:
                raise GuardrailError("G5_RESULT_TOO_LARGE", "结果 JSON 超过 64 KB", estimated)
            result["rows"].append(json.loads(encoded))
            row = cur.fetchone()
        result["returned_rows"] = row_count
        cur.close()
    except BaseException:
        # An unbuffered MySQL cursor would drain the rest of the result on close.
        # The pool discards this connection on error.
        if engine == "postgresql":
            with suppress(Exception):
                cur.close()
        raise
    return result


def _charge_turn(workspace_id: int, thread_id: str | None, turn_id: str | None = None) -> _TurnBudget | None:
    """原子预检并预占一次查询额度；调用方必须用 _settle_turn 释放。"""
    if not thread_id:
        return None
    now = monotonic()
    key: tuple[int, str] | tuple[int, str, str] = (
        (workspace_id, thread_id, turn_id) if turn_id else (workspace_id, thread_id)
    )
    with _state_lock:
        while _turns and next(iter(_turns.values())).expires_at <= now:
            _turns.popitem(last=False)
        budget = _turns.get(key)
        if budget is None:
            if len(_turns) >= 50_000:
                raise GuardrailError("G6_TURN_BUDGET_EXCEEDED", "只读查询会话过多，请稍后再试")
            budget = _TurnBudget(expires_at=now + TURN_WINDOW)
        if budget.effective_queries + budget.in_flight >= TURN_MAX_EFFECTIVE_QUERIES:
            raise GuardrailError(
                "G6_TURN_BUDGET_EXCEEDED", f"本轮有效只读查询已达 {TURN_MAX_EFFECTIVE_QUERIES} 次上限",
            )
        if budget.failed_queries >= TURN_MAX_FAILED_QUERIES:
            raise GuardrailError(
                "G6_TURN_BUDGET_EXCEEDED",
                f"本轮失败或被拦截的查询已达 {TURN_MAX_FAILED_QUERIES} 次，请先根据报错调整查询思路",
            )
        if budget.total_attempts + budget.in_flight >= TURN_MAX_TOTAL_ATTEMPTS:
            raise GuardrailError(
                "G6_TURN_BUDGET_EXCEEDED", f"本轮只读查询总尝试已达 {TURN_MAX_TOTAL_ATTEMPTS} 次上限",
            )
        if budget.total_elapsed_ms >= TURN_MAX_ELAPSED_MS:
            raise GuardrailError(
                "G6_TURN_BUDGET_EXCEEDED", f"本轮只读查询累计耗时已超 {TURN_MAX_ELAPSED_MS // 1000} 秒",
            )
        budget.in_flight += 1
        budget.expires_at = now + TURN_WINDOW
        _turns[key] = budget
        _turns.move_to_end(key)
        return budget


def _settle_turn(budget: _TurnBudget | None, succeeded: bool, elapsed_ms: int) -> None:
    if budget is None:
        return
    with _state_lock:
        budget.in_flight = max(0, budget.in_flight - 1)
        budget.total_attempts += 1
        budget.total_elapsed_ms += max(0, int(elapsed_ms))
        if succeeded:
            budget.effective_queries += 1
        else:
            budget.failed_queries += 1


def _turn_timeout_ms(budget: _TurnBudget | None, timeout_ms: int) -> int | None:
    """按本轮剩余耗时预算返回收紧后的超时；无需收紧时返回 None。"""
    if budget is None:
        return None
    with _state_lock:
        remaining = TURN_MAX_ELAPSED_MS - budget.total_elapsed_ms
    if remaining >= timeout_ms:
        return None
    return max(TURN_MIN_TIMEOUT_MS, remaining)


def _tighten_timeout(conn, engine: str, timeout_ms: int) -> None:
    with conn.cursor() as cur:
        if engine == "postgresql":
            cur.execute(f"SET LOCAL statement_timeout = {int(timeout_ms)}")
            return
        try:
            cur.execute(f"SET SESSION MAX_EXECUTION_TIME = {int(timeout_ms)}")
        except (pymysql.err.OperationalError, pymysql.err.ProgrammingError) as exc:
            if not exc.args or exc.args[0] not in {1193, 1064}:
                raise


def _blocked(error: GuardrailError) -> dict:
    return {
        "ok": False, "decision": "blocked", "guardrail_code": error.code,
        "error_code": error.code, "reason": str(error), "message": str(error),
        "estimated_rows": error.estimated_rows, "returned_rows": 0,
        "result_bytes": 0, "cached": False, "rows": [], "columns": [], "masked_columns": [],
        "duration_ms": 0,
    }


async def _write_audit(workspace_id, datasource, sql, normalized_sql, result, thread_id, actor_user_id, actor_username, source, started):
    record = await db.execute_returning(
        """
        INSERT INTO db_query_audit_logs (
            workspace_id, datasource_id, datasource_name, engine, actor_user_id, actor_username,
            thread_id, source, raw_sql, normalized_sql, decision, guardrail_code, reason,
            estimated_rows, returned_rows, result_bytes, duration_ms, cached
        ) VALUES (
            (SELECT id FROM workspaces WHERE id = %s),
            (SELECT id FROM workspace_datasources WHERE workspace_id = %s AND id = %s),
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
        ) RETURNING id
        """,
        (
            workspace_id, workspace_id, datasource.get("id"), datasource.get("name", ""),
            datasource.get("engine", "postgresql"), actor_user_id, actor_username,
            thread_id, source, sql, normalized_sql, result["decision"],
            result.get("guardrail_code"), result.get("reason", ""),
            result.get("estimated_rows"), result["returned_rows"], result["result_bytes"],
            int((monotonic() - started) * 1000), result["cached"],
        ),
    )
    return record["id"]


def _scope_columns(conn, datasource, table):
    engine = datasource["engine"]
    key = (
        datasource["workspace_id"], datasource["id"], datasource["updated_at"],
        resolve_dsn(datasource["dsn_ref"], engine), engine, table.db, table.name,
    )
    with _state_lock:
        entry = _column_cache.get(key)
        if entry and entry[0] > monotonic():
            _column_cache.move_to_end(key)
            return entry[1]

    with conn.cursor() as cur:
        if engine == "postgresql":
            relation = table.copy()
            relation.set("alias", None)
            cur.execute(
                "SELECT c.column_name FROM information_schema.columns AS c "
                "JOIN pg_catalog.pg_namespace AS n ON n.nspname = c.table_schema "
                "JOIN pg_catalog.pg_class AS r ON r.relnamespace = n.oid AND r.relname = c.table_name "
                "WHERE r.oid = pg_catalog.to_regclass(%s) "
                "AND pg_catalog.has_table_privilege(r.oid, 'SELECT')",
                (relation.sql(dialect="postgres"),),
            )
        else:
            cur.execute(
                "SELECT COLUMN_NAME AS column_name FROM information_schema.columns "
                "WHERE table_schema = COALESCE(%s, DATABASE()) AND table_name = %s "
                "AND (@@lower_case_table_names <> 0 OR "
                "(BINARY table_schema = BINARY COALESCE(%s, DATABASE()) AND BINARY table_name = BINARY %s))",
                (table.db or None, table.name, table.db or None, table.name),
            )
        columns = frozenset(row["column_name"] for row in cur.fetchall())
    if columns:
        with _state_lock:
            _column_cache[key] = (monotonic() + COLUMN_CACHE_TTL, columns)
            _column_cache.move_to_end(key)
            while len(_column_cache) > 256:
                _column_cache.popitem(last=False)
    return columns


def _table_catalog(conn, datasource: dict) -> dict[str, Any] | None:
    """读取并缓存物理表目录；读不到（含单测替身连接）时返回 None 跳过校验。"""
    engine = datasource["engine"]
    key = (
        datasource["workspace_id"], datasource["id"], datasource["updated_at"],
        resolve_dsn(datasource["dsn_ref"], engine), engine,
    )
    with _state_lock:
        entry = _table_catalog_cache.get(key)
        if entry and entry[0] > monotonic():
            _table_catalog_cache.move_to_end(key)
            return entry[1]

    try:
        rows = _fetch_tables_catalog(conn, engine)
        if not rows:
            return None
        tables = {(str(r["table_schema"]).casefold(), str(r["table_name"]).casefold()) for r in rows}
        families: dict[tuple[str, str], list[tuple[int, str]]] = {}
        for r in rows:
            m = _SHARD_SUFFIX_RE.match(str(r["table_name"]))
            if m:
                family = (str(r["table_schema"]).casefold(), m.group("base").casefold())
                families.setdefault(family, []).append((int(m.group("num")), str(r["table_name"])))
        groups = {
            (str(g["table_schema"]).casefold(), g["logical_table"].casefold()): g
            for g in _group_physical_tables(rows)
            if g["shard_count"] > 1
        }
    except Exception:
        return None
    catalog = {
        "tables": tables,
        "names": {name for _, name in tables},
        "schemas": {schema for schema, _ in tables},
        "families": {k: [name for _, name in sorted(v)] for k, v in families.items()},
        "groups": groups,
    }
    with _state_lock:
        _table_catalog_cache[key] = (monotonic() + TABLE_CATALOG_TTL, catalog)
        _table_catalog_cache.move_to_end(key)
        while len(_table_catalog_cache) > 64:
            _table_catalog_cache.popitem(last=False)
    return catalog


def _catalog_lookup(mapping: dict[tuple[str, str], Any], schema: str | None, name: str) -> tuple[Any, Any]:
    if schema is not None:
        return (schema, name), mapping.get((schema, name))
    for key, value in mapping.items():
        if key[1] == name:
            return key, value
    return None, None


def _check_physical_tables(conn, datasource: dict, sql: str) -> None:
    catalog = _table_catalog(conn, datasource)
    if not catalog:
        return
    try:
        trees = sqlglot.parse(sql, read=DIALECTS[datasource["engine"]])
    except Exception:
        return
    for tree in trees:
        if tree is None:
            continue
        cte_names = {cte.alias_or_name.casefold() for cte in tree.find_all(exp.CTE) if cte.alias_or_name}
        for table in tree.find_all(exp.Table):
            name = table.name
            if not name:
                continue
            schema = table.db.casefold() if table.db else None
            name_cf = name.casefold()
            if schema is None and name_cf in cte_names:
                continue
            if schema is not None and schema not in catalog["schemas"]:
                continue
            exists = (schema, name_cf) in catalog["tables"] if schema else name_cf in catalog["names"]
            m = _SHARD_SUFFIX_RE.match(name)
            base_cf = m.group("base").casefold() if m else name_cf
            family_key, group = _catalog_lookup(catalog["groups"], schema, base_cf)
            members = catalog["families"].get(family_key, []) if family_key else []
            hint = group.get("shard_rule_hint") if group else None
            if not exists:
                reason = f"物理表 {name} 在当前数据源中不存在"
                if members:
                    reason += f"；同族可用分表 {members[0]} ~ {members[-1]}（共 {len(members)} 张）"
                if hint:
                    reason += f"。{hint}"
                raise GuardrailError("G4_SHARD_TABLE_NOT_FOUND", reason)
            if m is None and group and group["shard_count"] >= 4 and len(members) >= 3:
                reason = f"{name} 是分表簇的无后缀空模板母表，不含业务数据，请改查具体分表，例如 {group['sample_table']}"
                if hint:
                    reason += f"。{hint}"
                raise GuardrailError("G4_TEMPLATE_TABLE_FORBIDDEN", reason)


async def safe_readonly_query(
    workspace_id: int, datasource_id: int, sql: str, thread_id: str | None = None,
    dry_run: bool = False, actor_user_id: int | None = None, actor_username: str = "system",
    source: str = "mcp", scope_context: dict[str, Any] | None = None,
    turn_id: str | None = None,
) -> dict:
    started = monotonic()
    # 仅允许白名单来源写入审计；dry_run 且未显式指定来源时沿用历史行为记为 admin_dry_run。
    if source not in AUDIT_SOURCES:
        source = "mcp"
    if dry_run and source == "mcp":
        source = "admin_dry_run"
    datasource: dict = {}
    normalized = ""
    cache_key = None
    try:
        datasource = await _lookup(workspace_id, datasource_id) or {}
        _active(datasource)
        engine = datasource["engine"]
        max_rows = min(50, int(datasource["max_rows"]))
        shard_rule = datasource["sharding_rules"] or {}
        query = check_query(sql, engine, max_rows, shard_rule, datasource["sensitive_columns"])
        normalized = query.audit_sql
        scope_rules = shard_rule.get("scope_rules")
        scoped = scope_context is not None
        if not dry_run and not scoped:
            cache_key = (workspace_id, datasource_id, query.sql, datasource["updated_at"])
        with _state_lock:
            entry = _cache.get(cache_key)
        if entry and entry[0] > monotonic():
            result = {**entry[1], "cached": True}
        else:
            # 缓存未命中才预占单轮额度；命中不扣次
            budget = _charge_turn(workspace_id, thread_id, turn_id)
            succeeded = False
            attempt_started = monotonic()
            try:
                tightened = _turn_timeout_ms(budget, int(datasource["query_timeout_ms"]))

                def execute(conn):
                    if tightened is not None:
                        _tighten_timeout(conn, engine, tightened)
                    _check_physical_tables(conn, datasource, query.sql)
                    if scoped:
                        validate_scope_guardrail(
                            query.sql, {}, scope_rules, scope_context, dialect=DIALECTS[engine],
                            load_columns=lambda table: _scope_columns(conn, datasource, table),
                        )
                    return _query(conn, engine, query, dry_run, max_rows)

                result = await _run(datasource, execute)
                succeeded = True
            finally:
                _settle_turn(budget, succeeded, int((monotonic() - attempt_started) * 1000))
    except GuardrailError as exc:
        result = _blocked(exc)
    except psycopg.errors.QueryCanceled:
        result = _blocked(GuardrailError("G5_QUERY_TIMEOUT", "查询超过数据源执行时限"))
    except (pymysql.err.OperationalError, pymysql.err.ProgrammingError) as exc:
        code = exc.args[0] if exc.args and isinstance(exc.args[0], int) else None
        if code in {3024, 1317}:
            err = GuardrailError("G5_QUERY_TIMEOUT", "查询超过数据源执行时限或被中断")
        elif code in {1040, 1042, 1043, 1044, 1045, 2002, 2003, 2005, 2006, 2013}:
            err = GuardrailError("G1_CONNECTION_FAILED", "无法连接数据源")
        elif code == 1054:
            err = GuardrailError("G5_QUERY_FAILED", "查询字段不存在，请对照表结构核对列名")
        else:
            err = GuardrailError("G5_QUERY_FAILED", "数据库查询结构或语法不匹配")
        result = _blocked(err)
    except Exception:
        result = _blocked(GuardrailError("G5_QUERY_FAILED", "数据库查询失败"))

    try:
        audit_log_id = await _write_audit(
            workspace_id, datasource, redact_sql(sql, datasource.get("engine", "postgresql")),
            normalized, result, thread_id, actor_user_id, actor_username, source, started,
        )
    except Exception:
        return {
            **_blocked(GuardrailError("G8_AUDIT_UNAVAILABLE", "查询审计写入失败")),
            "audit_log_id": None, "duration_ms": int((monotonic() - started) * 1000),
        }

    if cache_key is not None and result["ok"] and not result["cached"]:
        with _state_lock:
            _cache[cache_key] = (monotonic() + CACHE_TTL, result)
            _cache.move_to_end(cache_key)
            while len(_cache) > 256:
                _cache.popitem(last=False)
    return {
        **result, "audit_log_id": audit_log_id,
        "duration_ms": int((monotonic() - started) * 1000),
    }


def _table_scope(engine: str) -> str:
    if engine == "postgresql":
        return "table_schema NOT IN ('pg_catalog', 'information_schema') AND table_schema NOT LIKE 'pg_%'"
    return "table_schema = DATABASE()"


def _probe(conn, engine: str) -> dict:
    with conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) AS table_count FROM information_schema.tables WHERE " + _table_scope(engine))
        count = int(cur.fetchone()["table_count"])
        if engine == "postgresql":
            cur.execute("""
                SELECT
                    EXISTS (SELECT 1 FROM pg_roles WHERE rolname = current_user
                            AND (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication))
                    OR has_database_privilege(current_database(), 'CREATE,TEMP')
                    OR EXISTS (SELECT 1 FROM pg_namespace n WHERE n.nspname NOT LIKE 'pg_%'
                                AND has_schema_privilege(n.oid, 'CREATE'))
                    OR EXISTS (
                        SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                        WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
                          AND n.nspname NOT LIKE 'pg_%'
                          AND (
                            (c.relkind IN ('r', 'p', 'v', 'm', 'f') AND (
                                has_table_privilege(c.oid, 'INSERT,UPDATE,DELETE,TRUNCATE,TRIGGER')
                                OR has_any_column_privilege(c.oid, 'INSERT,UPDATE')
                            ))
                            OR (c.relkind = 'S' AND has_sequence_privilege(c.oid, 'USAGE,UPDATE'))
                          )
                    ) AS writable
            """)
            writable = bool(cur.fetchone()["writable"])
        else:
            cur.execute("SHOW GRANTS FOR CURRENT_USER")
            grants = [str(next(iter(row.values()))) for row in cur.fetchall()]
            writable = not grants
            for grant in grants:
                grant = grant.upper()
                privileges = re.sub(r"\bSELECT\s*\((?:`(?:``|[^`])*`|[^`)])*\)", "SELECT", grant)
                match = re.match(r"GRANT (.+?) ON ", privileges)
                if (
                    not match
                    or not {privilege.strip() for privilege in match[1].split(",")}.issubset(
                        {"SELECT", "SHOW VIEW", "SHOW DATABASES", "USAGE"}
                    )
                    or "WITH GRANT OPTION" in grant
                ):
                    writable = True
                    break
    warnings = ["账号具备写权限，或无法确认权限仅限读取"] if writable else []
    return {"ok": True, "readonly_verified": not writable, "table_count": count, "warnings": warnings}


async def test_datasource_readonly(workspace_id: int, datasource_id: int) -> dict:
    started = monotonic()
    try:
        source = await _lookup(workspace_id, datasource_id)
        if source is None:
            raise GuardrailError("G1_DATASOURCE_UNAVAILABLE", "数据源不存在")
        result = await _run(source, lambda conn: _probe(conn, source["engine"]))
    except GuardrailError as exc:
        result = _blocked(exc)
    except Exception:
        result = _blocked(GuardrailError("G7_PROBE_FAILED", "数据源连通性或权限检查失败"))
    return {
        "readonly_verified": False, "table_count": 0, "warnings": [],
        **result, "duration_ms": int((monotonic() - started) * 1000),
    }


async def test_datasource_config_readonly(engine: str, dsn_ref: str, timeout_ms: int = 3000) -> dict:
    """按草稿配置临时探测连通性与只读权限，不读写 workspace_datasources。"""
    started = monotonic()
    pool: DatasourcePool | None = None
    try:
        if engine not in DIALECTS:
            raise GuardrailError("G1_INVALID_DSN", "数据源连接配置无效或环境变量未设置")
        dsn = resolve_dsn(dsn_ref, engine)
        timeout = max(500, min(10_000, int(timeout_ms)))
        pool = DatasourcePool(engine, dsn, 1, timeout)
        active = pool

        def execute():
            with active.connection() as conn:
                _configure_session(conn, engine, timeout)
                return _probe(conn, engine)

        result = await anyio.to_thread.run_sync(execute)
    except GuardrailError as exc:
        result = _blocked(exc)
    except Exception:
        result = _blocked(GuardrailError("G7_PROBE_FAILED", "数据源连通性或权限检查失败"))
    finally:
        if pool is not None:
            pool.close()
    return {
        "readonly_verified": False, "table_count": 0, "warnings": [],
        **result, "duration_ms": int((monotonic() - started) * 1000),
    }


_SHARD_SUFFIX_RE = re.compile(r"^(?P<base>.+?)(?P<sep>_?)(?P<num>\d{1,3})$")


def _shard_profile(base: str, numbered: list[dict[str, Any]], has_template: bool) -> tuple[str, list[int], str]:
    """按数字后缀集合推断分表类型、缺失后缀与查询提示；numbered 已按数字升序。"""
    present = {int(_SHARD_SUFFIX_RE.match(r["table_name"]).group("num")) for r in numbered}
    lo, hi = min(present), max(present)
    first, last = numbered[0]["table_name"], numbered[-1]["table_name"]
    sep = _SHARD_SUFFIX_RE.match(first).group("sep")
    if lo == 0 and hi == 99:
        shard_type, expected = "supplier_mod_100", range(100)
        hint = f"疑似按供应商 ID 对 100 取模分表（{first} ~ {last}），请先按 supplier_id % 100 定位单张分表"
    elif lo == 0 and hi == 9:
        shard_type, expected = "supplier_mod_10", range(10)
        hint = f"疑似按供应商 ID 对 10 取模分表（{first} ~ {last}），请先按 supplier_id % 10 定位单张分表"
    elif lo == 1 and hi == 12:
        shard_type, expected = "monthly_1_12", range(1, 13)
        hint = f"疑似按月分表，表名格式 {base}{sep}<月份1~12>（{first} ~ {last}），请按月份定位单张分表"
    elif lo == 0 and hi == 11 and "log" in base.casefold():
        shard_type, expected = "monthly_0_11", range(12)
        hint = f"疑似按月分表，当前库仅有后缀 0~11（{first} ~ {last}），缺少后缀 12，请勿查询 {base}{sep}12"
    else:
        shard_type, expected = "numeric_sharded", range(lo, hi + 1)
        hint = f"数字后缀分表（{first} ~ {last}，共 {len(present)} 张），查询前请先确认分表路由规则"
    missing = [n for n in expected if n not in present][:50]
    if missing:
        shown = "、".join(str(n) for n in missing[:10]) + (" 等" if len(missing) > 10 else "")
        hint += f"；当前库缺少后缀 {shown}，请勿查询"
    if has_template:
        hint += f"；无后缀母表 {base} 为空模板，请勿直接查询"
    return shard_type, missing, hint


def _filter_visible_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        row
        for row in rows
        if row["table_name"].casefold() not in PRIVATE_TABLES
        and row["table_schema"].casefold() not in SYSTEM_SCHEMAS
    ]


def _normalize_table_name(name: str) -> str:
    """去首尾空白并转小写，再去掉常见表前缀 tb_ 或 t_。"""
    text = str(name or "").strip().lower()
    if text.startswith("tb_"):
        return text[3:]
    if text.startswith("t_"):
        return text[2:]
    return text


def _group_physical_tables(table_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按 (table_schema, base_name) 归并尾部数字后缀分表，仅 >= 3 张时折叠。"""
    candidates: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in table_rows:
        schema = row["table_schema"]
        name = row["table_name"]
        m = _SHARD_SUFFIX_RE.match(name)
        key = (schema, m.group("base")) if m else (schema, name)
        candidates.setdefault(key, []).append(row)

    groups: list[dict[str, Any]] = []
    for (schema, base), members in candidates.items():
        sorted_members = sorted(members, key=lambda r: r["table_name"])
        numbered_members = sorted(
            (r for r in sorted_members if _SHARD_SUFFIX_RE.match(r["table_name"])),
            key=lambda r: (int(_SHARD_SUFFIX_RE.match(r["table_name"]).group("num")), r["table_name"]),
        )
        if len(numbered_members) >= 3:
            template_members = [r for r in sorted_members if not _SHARD_SUFFIX_RE.match(r["table_name"])]
            sorted_members = template_members + numbered_members
            comment = next(
                (str(r.get("table_comment") or "") for r in sorted_members if r.get("table_comment")),
                "",
            )
            sample_table = numbered_members[0]["table_name"]
            shard_type, missing_shards, shard_rule_hint = _shard_profile(
                base, numbered_members, bool(template_members) and len(sorted_members) >= 4,
            )
            groups.append(
                {
                    "table_schema": schema,
                    "logical_table": base,
                    "sample_table": sample_table,
                    "shard_count": len(sorted_members),
                    "shard_pattern_candidate": f"{base}*",
                    "sample_tables": [r["table_name"] for r in sorted_members[:3]],
                    "table_comment": comment,
                    "shard_type": shard_type,
                    "missing_shards": missing_shards,
                    "shard_rule_hint": shard_rule_hint,
                }
            )
        else:
            for r in sorted_members:
                groups.append(
                    {
                        "table_schema": schema,
                        "logical_table": r["table_name"],
                        "sample_table": r["table_name"],
                        "shard_count": 1,
                        "shard_pattern_candidate": None,
                        "sample_tables": [r["table_name"]],
                        "table_comment": str(r.get("table_comment") or ""),
                        "shard_type": "single",
                        "missing_shards": [],
                        "shard_rule_hint": None,
                    }
                )

    groups.sort(key=lambda g: (g["table_schema"], g["logical_table"]))
    return groups


def _fetch_tables_catalog(
    conn,
    engine: str,
    like_val: str | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    with conn.cursor() as cur:
        if engine == "postgresql":
            sql = (
                "SELECT table_schema, table_name, '' AS table_comment "
                "FROM information_schema.tables WHERE " + _table_scope(engine)
            )
        else:
            sql = (
                "SELECT table_schema, table_name, COALESCE(table_comment, '') AS table_comment "
                "FROM information_schema.tables WHERE " + _table_scope(engine)
            )
        params: list[Any] = []
        if like_val is not None:
            sql += " AND table_name LIKE %s"
            params.append(like_val)
        sql += " ORDER BY table_schema, table_name"
        if limit is not None:
            sql += f" LIMIT {int(limit)}"
        if params:
            cur.execute(sql, tuple(params))
        else:
            cur.execute(sql)
        return cur.fetchall()


def _clean_comment(value: Any) -> str:
    text = CONTROL_CHARS.sub(" ", str(value or ""))
    text = DSN_WITH_PASSWORD.sub("[连接串已隐藏]", " ".join(text.split()))
    return text[:COMMENT_MAX_CHARS]


def _column_fields(engine: str) -> str:
    comment = "COALESCE(column_comment, '') AS column_comment" if engine == "mysql" else "'' AS column_comment"
    return f"table_schema, table_name, column_name, data_type, {comment}"


def _visible_columns(rows: list[dict[str, Any]], source: dict) -> list[dict[str, Any]]:
    sensitive = source.get("sensitive_columns") or []
    return [
        {**row, "column_comment": _clean_comment(row.get("column_comment"))}
        for row in _filter_visible_rows(rows)
        if not is_sensitive_column(row["column_name"], sensitive)
    ]


async def inspect_datasource_schema(
    workspace_id: int,
    datasource_id: int,
    table_pattern: str | None = None,
) -> dict:
    try:
        source = _active(await _lookup(workspace_id, datasource_id))
        engine = source["engine"]
        pattern = table_pattern.strip() if isinstance(table_pattern, str) else ""

        if not pattern:
            raw_tables = await _run(source, lambda conn: _fetch_tables_catalog(conn, engine, limit=2001))
            catalog_truncated = len(raw_tables) > 2000
            filtered_tables = _filter_visible_rows(raw_tables[:2000])
            table_groups = _group_physical_tables(filtered_tables)

            if len(filtered_tables) <= 6:
                def inspect_full(conn):
                    with conn.cursor() as cur:
                        sql = (
                            f"SELECT {_column_fields(engine)} "
                            "FROM information_schema.columns WHERE " + _table_scope(engine)
                            + " ORDER BY table_schema, table_name, ordinal_position LIMIT 501"
                        )
                        cur.execute(sql)
                        return cur.fetchall()

                col_rows = await _run(source, inspect_full)
                columns = _visible_columns(col_rows[:500], source)
                columns_truncated = len(col_rows) > 500
                tables = list(dict.fromkeys(row["table_name"] for row in columns))
                return {
                    "ok": True,
                    "mode": "full",
                    "columns": columns,
                    "table_count": len(tables),
                    "tables": tables[:50],
                    "truncated": columns_truncated,
                    "columns_truncated": columns_truncated,
                    "catalog_truncated": False,
                    "table_groups": table_groups,
                    "sampled_tables": tables[:50],
                    "hint": "",
                }

            logical_names = [g["logical_table"] for g in table_groups]
            return {
                "ok": True,
                "mode": "table_catalog",
                "columns": [],
                "table_count": len(table_groups),
                "tables": logical_names[:50],
                "truncated": catalog_truncated,
                "columns_truncated": False,
                "catalog_truncated": catalog_truncated,
                "table_groups": table_groups,
                "sampled_tables": [],
                "hint": "数据源表数量较多，已返回逻辑表目录；请传入 table_pattern 查询具体表或分表簇的列结构。",
            }

        like_val = pattern if "%" in pattern else f"%{pattern}%"
        exact_target = pattern.replace("%", "").casefold()
        raw_matched = await _run(
            source,
            lambda conn: _fetch_tables_catalog(conn, engine, like_val=like_val, limit=2001),
        )
        matched_tables = _filter_visible_rows(raw_matched[:2000])
        table_groups = _group_physical_tables(matched_tables)
        shard_bases = {
            (g["table_schema"], g["logical_table"].casefold()) for g in table_groups if g["shard_count"] > 1
        }
        single_hits = [
            r for r in matched_tables
            if r["table_name"].casefold() == exact_target
            and (r["table_schema"], exact_target) not in shard_bases
        ]

        if "%" not in pattern and single_hits:
            table_groups = _group_physical_tables(single_hits)
            sampled_tables = list(dict.fromkeys(r["table_name"] for r in single_hits))
        else:
            # 模糊匹配：精确同名 > 去前缀同名 > 前缀匹配 > 其余包含；同级短名优先。
            norm_target = _normalize_table_name(exact_target)

            def _fuzzy_table_rank(group: dict[str, Any]) -> tuple[int, int, str]:
                logical_lower = str(group["logical_table"] or "").casefold()
                norm_logical = _normalize_table_name(group["logical_table"])
                if logical_lower == exact_target:
                    tier = 0
                elif norm_logical == norm_target and norm_target != "":
                    tier = 1
                elif logical_lower.startswith(exact_target) or (
                    norm_target != "" and norm_logical.startswith(norm_target)
                ):
                    tier = 2
                else:
                    tier = 3
                return (tier, len(logical_lower), logical_lower)

            table_groups.sort(key=_fuzzy_table_rank)
            sampled_tables = list(dict.fromkeys(g["sample_table"] for g in table_groups))[:6]

        col_rows: list[dict[str, Any]] = []
        if sampled_tables:
            def inspect_pattern(conn):
                with conn.cursor() as cur:
                    placeholders = ", ".join(["%s"] * len(sampled_tables))
                    sql = (
                        f"SELECT {_column_fields(engine)} "
                        "FROM information_schema.columns WHERE " + _table_scope(engine)
                        + f" AND table_name IN ({placeholders})"
                        + " ORDER BY table_schema, table_name, ordinal_position LIMIT 501"
                    )
                    cur.execute(sql, tuple(sampled_tables))
                    return cur.fetchall()

            col_rows = await _run(source, inspect_pattern)

        columns = _visible_columns(col_rows[:500], source)
        columns_truncated = len(col_rows) > 500
        logical_names = [g["logical_table"] for g in table_groups]
        return {
            "ok": True,
            "mode": "pattern_columns",
            "columns": columns,
            "table_count": len(table_groups),
            "tables": logical_names[:50],
            "truncated": columns_truncated,
            "columns_truncated": columns_truncated,
            "catalog_truncated": False,
            "table_groups": table_groups,
            "sampled_tables": sampled_tables,
            "hint": "",
        }
    except GuardrailError as exc:
        return _blocked(exc)
    except Exception:
        return _blocked(GuardrailError("G7_SCHEMA_FAILED", "数据源结构读取失败"))


async def export_datasource_catalog(
    workspace_id: int,
    datasource_id: int,
    cursor: int = 0,
    page_size: int = 200,
) -> dict[str, Any]:
    try:
        source = _active(await _lookup(workspace_id, datasource_id))
        engine = source["engine"]
        safe_cursor = max(0, int(cursor))
        safe_page_size = max(1, min(int(page_size), 500))

        raw_tables = await _run(source, lambda conn: _fetch_tables_catalog(conn, engine))
        filtered_tables = _filter_visible_rows(raw_tables)
        total_physical_tables = len(filtered_tables)
        groups = _group_physical_tables(filtered_tables)
        total_logical_tables = len(groups)

        page_items = groups[safe_cursor : safe_cursor + safe_page_size]
        has_more = (safe_cursor + len(page_items)) < total_logical_tables
        next_cursor = (safe_cursor + len(page_items)) if has_more else None

        by_schema: dict[str, list[str]] = {}
        for item in page_items:
            by_schema.setdefault(item["table_schema"], []).append(item["sample_table"])

        sensitive = source.get("sensitive_columns") or []
        columns_map: dict[tuple[str, str], list[dict[str, str]]] = {}
        if by_schema:
            def fetch_page_columns(conn):
                result: dict[tuple[str, str], list[dict[str, str]]] = {}
                with conn.cursor() as cur:
                    for schema, table_names in by_schema.items():
                        unique_names = list(dict.fromkeys(table_names))
                        for i in range(0, len(unique_names), 20):
                            batch = unique_names[i : i + 20]
                            placeholders = ", ".join(["%s"] * len(batch))
                            sql = (
                                f"SELECT {_column_fields(engine)} "
                                "FROM information_schema.columns "
                                f"WHERE table_schema = %s AND table_name IN ({placeholders}) "
                                "ORDER BY table_name, ordinal_position"
                            )
                            cur.execute(sql, (schema, *batch))
                            for row in cur.fetchall():
                                key = (row["table_schema"], row["table_name"])
                                cols = result.setdefault(key, [])
                                col_name = row["column_name"]
                                if is_sensitive_column(col_name, sensitive):
                                    continue
                                cols.append({
                                    "name": col_name,
                                    "type": row["data_type"],
                                    "comment": _clean_comment(row.get("column_comment")),
                                })
                return result

            columns_map = await _run(source, fetch_page_columns)

        items = [
            {
                "table_schema": g["table_schema"],
                "logical_table": g["logical_table"],
                "sample_table": g["sample_table"],
                "shard_count": g["shard_count"],
                "shard_pattern_candidate": g["shard_pattern_candidate"],
                "sample_tables": g["sample_tables"],
                "table_comment": g["table_comment"],
                "shard_type": g["shard_type"],
                "missing_shards": g["missing_shards"],
                "shard_rule_hint": g["shard_rule_hint"],
                "columns_summary": columns_map.get((g["table_schema"], g["sample_table"]), []),
            }
            for g in page_items
        ]
        return {
            "ok": True,
            "engine": engine,
            "total_logical_tables": total_logical_tables,
            "total_physical_tables": total_physical_tables,
            "cursor": safe_cursor,
            "next_cursor": next_cursor,
            "has_more": has_more,
            "items": items,
        }
    except GuardrailError as exc:
        return _blocked(exc)
    except Exception:
        return _blocked(GuardrailError("G7_SCHEMA_FAILED", "数据源目录导出失败"))
