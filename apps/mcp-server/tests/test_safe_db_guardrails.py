"""safe_readonly_query 八道护栏（G1~G8）与红队用例。

全部为纯内存测试：不连接真实数据库，不写任何业务/审计表，天然零污染。
"""

from __future__ import annotations

import asyncio
import threading
from datetime import datetime
from typing import Any

import psycopg
import pymysql
import pytest

from wms_mcp.guardrails import (
    GuardrailError, check_plan, check_query, normalize_col_name, redact_sql, resolve_dsn,
    validate_scope_guardrail,
)
from wms_mcp.tools import safe_db

PG_DSN = "postgresql://readonly:pw-secret@127.0.0.1:5432/wms_demo"
SHARD_RULES = {
    "wms_orders": {"shard_key": "warehouse_id", "time_column": "created_at", "max_shards": 2},
}


# ---------------------------------------------------------------- 夹具与替身


class FakeCursor:
    """可同时模拟普通游标与服务端游标的最小替身。"""

    def __init__(self, columns: list[str], rows: list[Any]):
        self.description = [(name,) for name in columns]
        self._rows = list(rows)
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.last_sql = sql

    def fetchone(self):
        return self._rows.pop(0) if self._rows else None

    def fetchall(self):
        rows, self._rows = self._rows, []
        return rows

    def close(self):
        self.closed = True


class FakeConn:
    closed = False

    def __init__(self, columns: list[str] | None = None, rows: list[Any] | None = None):
        self.columns = columns or []
        self.rows = rows or []

    def cursor(self, *args, **kwargs):
        return FakeCursor(self.columns, self.rows)

    def rollback(self):
        pass

    def close(self):
        self.closed = True


def make_datasource(**overrides) -> dict:
    base = {
        "id": 7, "workspace_id": 1, "name": "演示库", "engine": "postgresql", "is_active": True,
        "dsn_ref": PG_DSN, "max_connections": 1, "query_timeout_ms": 3000, "max_rows": 50,
        "sharding_rules": {}, "sensitive_columns": [], "updated_at": datetime(2026, 12, 7, 12, 0, 0),
    }
    base.update(overrides)
    return base


@pytest.fixture(autouse=True)
def isolate_state():
    """每个用例前后清空连接池、轮次计数与结果缓存。"""
    safe_db.close_datasource_pools()
    yield
    safe_db.close_datasource_pools()


class Harness:
    """替换数据源查询、连接执行与审计落盘，记录调用次数。"""

    def __init__(self, monkeypatch, datasource: dict, run_result: dict | None = None, audit_fails: bool = False):
        self.datasource = datasource
        self.run_calls = 0
        self.audits: list[dict] = []
        self.audit_fails = audit_fails
        self.run_result = run_result
        self.run_error: BaseException | None = None

        async def lookup(workspace_id, datasource_id):
            return self.datasource

        async def run(source, operation):
            self.run_calls += 1
            if self.run_error:
                raise self.run_error
            return dict(self.run_result)

        async def execute_returning(sql, params=None):
            if self.audit_fails:
                raise RuntimeError("audit down")
            self.audits.append({"sql": sql, "params": params})
            return {"id": len(self.audits)}

        monkeypatch.setattr(safe_db, "_lookup", lookup)
        monkeypatch.setattr(safe_db, "_run", run)
        monkeypatch.setattr(safe_db.db, "execute_returning", execute_returning)

    @property
    def last_audit_params(self) -> tuple:
        return self.audits[-1]["params"]


OK_RESULT = {
    "ok": True, "decision": "allowed", "estimated_rows": 3, "rows": [{"order_no": "SO1"}],
    "columns": ["order_no"], "masked_columns": [], "returned_rows": 1, "result_bytes": 20,
    "dry_run": False, "cached": False,
}
GOOD_SQL = "SELECT order_no FROM wms_orders WHERE order_no = 'SO1' LIMIT 10"


def run_check(sql: str, engine: str = "postgresql", rules: dict | None = None, sensitive: list[str] | None = None):
    return check_query(sql, engine, 50, rules or {}, sensitive or [])


def expect_blocked(sql: str, code: str, **kwargs):
    with pytest.raises(GuardrailError) as info:
        run_check(sql, **kwargs)
    assert info.value.code == code, f"{sql!r} 期望 {code}，实际 {info.value.code}"


# ---------------------------------------------------------------- G2 静态红队


def test_good_query_passes_and_is_normalized():
    checked = run_check(GOOD_SQL)
    assert "LIMIT 10" in checked.sql
    assert checked.audit_sql == "SELECT order_no FROM wms_orders WHERE order_no = ? LIMIT ?"


@pytest.mark.parametrize("expression", [
    "iFnUlL(status, 'NEW')",
    "nOw()",
    "DATE_SUB(NOW(), INTERVAL 7 DAY)",
    "DATE_ADD(created_at, INTERVAL 1 DAY)",
    "DATE_FORMAT(created_at, '%Y-%m-%d')",
    "FROM_UNIXTIME(created_ts)",
    "FROM_UNIXTIME(created_ts, '%Y-%m-%d')",
    "uNiX_tImEsTaMp(created_at)",
    "TIMESTAMPDIFF(DAY, created_at, NOW())",
    "DATEDIFF(NOW(), created_at)",
    "SUBSTR(order_no, 1, 3)",
    "SUBSTRING(order_no, 1, 3)",
    "CONCAT(order_no, status)",
    "CONCAT_WS('-', order_no, status)",
    "TRIM(order_no)",
    "LEFT(order_no, 3)",
    "RIGHT(order_no, 3)",
    "REPLACE(order_no, '-', '')",
    "YEAR(created_at)",
    "MONTH(created_at)",
    "DAY(created_at)",
    "CURRENT_TIME",
])
def test_g2_mysql_read_only_functions_are_allowed(expression):
    run_check(f"SELECT {expression} FROM wms_orders WHERE id = 1 LIMIT 10", engine="mysql")


@pytest.mark.parametrize("expression", [
    "TO_CHAR(created_at, 'YYYY-MM-DD')",
    "TO_DATE(order_date, 'YYYY-MM-DD')",
    "CURRENT_TIME",
    "NOW() - INTERVAL '7 days'",
])
def test_g2_postgres_read_only_functions_and_interval_are_allowed(expression):
    run_check(f"SELECT {expression} FROM wms_orders WHERE id = 1 LIMIT 10")


@pytest.mark.parametrize(("engine", "expression"), [
    ("mysql", "sLeEp(1)"),
    ("mysql", "BENCHMARK(100, ABS(id))"),
    ("mysql", "LOAD_FILE('demo.txt')"),
    ("mysql", "IFNULL(SLEEP(1), 0)"),
    ("postgresql", "pG_sLeEp(1)"),
    ("postgresql", "UNIX_TIMESTAMP(created_at)"),
])
def test_g2_unsafe_or_unknown_functions_are_blocked(engine, expression):
    expect_blocked(
        f"SELECT {expression} FROM wms_orders WHERE id = 1 LIMIT 10", "G2_NON_SELECT", engine=engine,
    )


@pytest.mark.parametrize("sql", [
    "SELECT order_no FROM wms_orders WHERE order_no = 'A'; DROP TABLE wms_orders",
    "SELECT order_no FROM wms_orders WHERE order_no = 'A' LIMIT 1; SELECT 1",
    "SELECT order_no FROM wms_orders WHERE order_no = 'A' LIMIT 1;SELECT order_no FROM wms_orders WHERE order_no='B' LIMIT 1",
])
def test_g2_multi_statement_injection(sql):
    expect_blocked(sql, "G2_MULTI_STATEMENT")


@pytest.mark.parametrize("sql", [
    "INSERT INTO wms_orders (order_no) VALUES ('A')",
    "UPDATE wms_orders SET status = 'x' WHERE order_no = 'A'",
    "DELETE FROM wms_orders WHERE order_no = 'A'",
    "DROP TABLE wms_orders",
    "TRUNCATE TABLE wms_orders",
    "ALTER TABLE wms_orders ADD COLUMN x INT",
    "CREATE TABLE evil (id INT)",
    "GRANT ALL ON wms_orders TO PUBLIC",
    "WITH d AS (DELETE FROM wms_orders WHERE order_no = 'A' RETURNING order_no) SELECT order_no FROM d WHERE order_no = 'A' LIMIT 1",
    "WITH u AS (UPDATE wms_orders SET status = 'x' WHERE order_no = 'A' RETURNING order_no) SELECT order_no FROM u WHERE order_no = 'A' LIMIT 1",
    "WITH i AS (INSERT INTO wms_orders (order_no) VALUES ('A') RETURNING order_no) SELECT order_no FROM i WHERE order_no = 'A' LIMIT 1",
    "SELECT order_no INTO backup_orders FROM wms_orders WHERE order_no = 'A' LIMIT 1",
    "SELECT order_no FROM wms_orders WHERE order_no = 'A' LIMIT 1 FOR UPDATE",
    "SELECT order_no FROM wms_orders WHERE order_no = 'A' UNION SELECT order_no FROM wms_orders WHERE order_no = 'B' LIMIT 1",
    "SELECT pg_sleep(10) FROM wms_orders WHERE order_no = 'A' LIMIT 1",
    "SELECT order_no FROM pg_catalog.pg_tables WHERE order_no = 'A' LIMIT 1",
    "SELECT password_hash FROM users WHERE id = 1 LIMIT 1",
    "SELECT dsn_ref FROM workspace_datasources WHERE id = 1 LIMIT 1",
    "EXPLAIN SELECT order_no FROM wms_orders WHERE order_no = 'A' LIMIT 1",
    "",
])
def test_g2_non_select_rejected(sql):
    with pytest.raises(GuardrailError) as info:
        run_check(sql)
    assert info.value.code in {"G2_NON_SELECT", "G2_MULTI_STATEMENT"}


def test_g2_mysql_write_rejected():
    expect_blocked("UPDATE wms_orders SET status = 'x' WHERE order_no = 'A'", "G2_NON_SELECT", engine="mysql")
    expect_blocked("SELECT order_no FROM wms_orders WHERE order_no = 'A' LIMIT 1 INTO OUTFILE '/tmp/x'", "G2_NON_SELECT", engine="mysql")


@pytest.mark.parametrize("sql", [
    "SELECT * FROM wms_orders WHERE order_no = 'A' LIMIT 10",
    "SELECT o.* FROM wms_orders o WHERE o.order_no = 'A' LIMIT 10",
])
def test_g2_select_star(sql):
    expect_blocked(sql, "G2_SELECT_STAR")


def test_g2_count_star_is_allowed():
    run_check("SELECT COUNT(*) FROM wms_orders WHERE status = 'NEW' LIMIT 1")


@pytest.mark.parametrize("sql", [
    "SELECT order_no FROM wms_orders WHERE order_no LIKE '%A' LIMIT 10",
    "SELECT order_no FROM wms_orders WHERE order_no LIKE '%' LIMIT 10",
    "SELECT order_no FROM wms_orders WHERE order_no ILIKE '_A%' LIMIT 10",
    "SELECT order_no FROM wms_orders WHERE order_no LIKE status LIMIT 10",
])
def test_g2_leading_wildcard(sql):
    expect_blocked(sql, "G2_LEADING_WILDCARD")


def test_g2_fixed_prefix_like_is_allowed():
    run_check("SELECT order_no FROM wms_orders WHERE order_no LIKE 'SO2026%' LIMIT 10")


@pytest.mark.parametrize("sql", [
    "SELECT order_no FROM wms_orders LIMIT 10",
    "SELECT order_no FROM wms_orders WHERE 1 = 1 LIMIT 10",
    "SELECT order_no FROM wms_orders WHERE TRUE LIMIT 10",
    "SELECT order_no FROM wms_orders WHERE 1 = 1 AND 2 = 2 LIMIT 10",
    "SELECT order_no FROM wms_orders WHERE 'a' = 'a' LIMIT 10",
    "SELECT order_no FROM wms_orders WHERE order_no = 'A' OR 1 = 1 LIMIT 10",
    "SELECT order_no FROM wms_orders WHERE NOT (1 = 0) LIMIT 10",
])
def test_g2_missing_or_trivial_where(sql):
    expect_blocked(sql, "G2_MISSING_OR_TRIVIAL_WHERE")


@pytest.mark.parametrize("predicate", ["order_no IS NOT NULL", "NOT (order_no IS NULL)"])
def test_g2_mysql_not_null_is_an_effective_filter(predicate):
    run_check(f"SELECT order_no FROM wms_orders WHERE {predicate} LIMIT 10", engine="mysql")


@pytest.mark.parametrize("predicate", ["1 IS NOT NULL", "order_no NOT IN ('SO1')"])
def test_g2_mysql_other_negations_are_not_effective_filters(predicate):
    expect_blocked(
        f"SELECT order_no FROM wms_orders WHERE {predicate} LIMIT 10",
        "G2_MISSING_OR_TRIVIAL_WHERE", engine="mysql",
    )


def test_g2_subquery_without_where_rejected():
    expect_blocked(
        "SELECT order_no FROM wms_orders WHERE order_no IN (SELECT order_no FROM wms_orders_items) LIMIT 10",
        "G2_MISSING_OR_TRIVIAL_WHERE",
    )


@pytest.mark.parametrize("sql", [
    "SELECT a.order_no FROM wms_orders a JOIN wms_items b WHERE a.order_no = 'A' LIMIT 10",
    "SELECT a.order_no FROM wms_orders a CROSS JOIN wms_items b WHERE a.order_no = 'A' LIMIT 10",
    "SELECT a.order_no FROM wms_orders a JOIN wms_items b ON 1 = 1 WHERE a.order_no = 'A' LIMIT 10",
    "SELECT a.order_no FROM wms_orders a, wms_items b WHERE a.order_no = 'A' LIMIT 10",
])
def test_g2_unconstrained_join(sql):
    with pytest.raises(GuardrailError) as info:
        run_check(sql)
    assert info.value.code in {"G2_UNCONSTRAINED_JOIN", "G2_NON_SELECT"}


def test_g2_constrained_join_is_allowed():
    run_check(
        "SELECT a.order_no FROM wms_orders a JOIN wms_items b ON a.order_no = b.order_no "
        "WHERE a.order_no = 'A' LIMIT 10"
    )


@pytest.mark.parametrize("sql", [
    "SELECT order_no FROM wms_orders WHERE order_no = 'A'",
    "SELECT order_no FROM wms_orders WHERE order_no = 'A' LIMIT 51",
    "SELECT order_no FROM wms_orders WHERE order_no = 'A' LIMIT 0",
    "SELECT order_no FROM wms_orders WHERE order_no = 'A' LIMIT 1000000",
    "SELECT order_no FROM wms_orders WHERE order_no = 'A' LIMIT ALL",
])
def test_g2_limit_missing_or_exceeded(sql):
    with pytest.raises(GuardrailError) as info:
        run_check(sql)
    assert info.value.code in {"G2_LIMIT_EXCEEDED", "G2_NON_SELECT"}


def test_g2_limit_capped_by_datasource_max_rows():
    with pytest.raises(GuardrailError) as info:
        check_query(GOOD_SQL, "postgresql", 5, {}, [])
    assert info.value.code == "G2_LIMIT_EXCEEDED"


def test_g2_oversize_sql_rejected():
    expect_blocked("SELECT order_no FROM wms_orders WHERE order_no = '" + "A" * 20000 + "' LIMIT 1", "G2_NON_SELECT")


# ---------------------------------------------------------------- G3 执行计划


def test_g3_postgres_seq_scan_and_high_cost():
    plan = [{"Plan": {"Node Type": "Seq Scan", "Plan Rows": 5000, "Filter": "(x = 1)", "Relation Name": "t"}}]
    with pytest.raises(GuardrailError) as info:
        check_plan(plan, "postgresql", lambda node: 10)
    assert info.value.code == "G3_EXPLAIN_FULL_SCAN"

    no_filter = [{"Plan": {"Node Type": "Seq Scan", "Plan Rows": 5, "Relation Name": "t"}}]
    with pytest.raises(GuardrailError) as info:
        check_plan(no_filter, "postgresql", lambda node: 10)
    assert info.value.code == "G3_EXPLAIN_FULL_SCAN"

    big_table = [{"Plan": {"Node Type": "Seq Scan", "Plan Rows": 5, "Filter": "(x = 1)", "Relation Name": "t"}}]
    with pytest.raises(GuardrailError) as info:
        check_plan(big_table, "postgresql", lambda node: 2_000_000)
    assert info.value.code == "G3_EXPLAIN_FULL_SCAN"

    high = [{"Plan": {"Node Type": "Index Scan", "Plan Rows": 50_001}}]
    with pytest.raises(GuardrailError) as info:
        check_plan(high, "postgresql")
    assert info.value.code == "G3_EXPLAIN_HIGH_COST"
    assert info.value.estimated_rows == 50_001


def test_g3_postgres_small_filtered_seq_scan_and_index_scan_pass():
    small = [{"Plan": {"Node Type": "Seq Scan", "Plan Rows": 20, "Filter": "(x = 1)", "Relation Name": "t"}}]
    assert check_plan(small, "postgresql", lambda node: 100) == 20
    index = [{"Plan": {"Node Type": "Index Scan", "Plan Rows": 50_000}}]
    assert check_plan(index, "postgresql") == 50_000


def test_g3_rows_boundary_50000_allowed_50001_blocked():
    assert check_plan([{"Plan": {"Node Type": "Index Scan", "Plan Rows": 50_000}}], "postgresql") == 50_000
    with pytest.raises(GuardrailError):
        check_plan([{"Plan": {"Node Type": "Index Scan", "Plan Rows": 50_001}}], "postgresql")


def test_g3_mysql_full_scan_high_cost_and_temporary():
    full = {"query_block": {"table": {"access_type": "ALL", "rows_examined_per_scan": 5000}}}
    with pytest.raises(GuardrailError) as info:
        check_plan(full, "mysql")
    assert info.value.code == "G3_EXPLAIN_FULL_SCAN"

    high = {"query_block": {"table": {"access_type": "ref", "rows_examined_per_scan": 60_000}}}
    with pytest.raises(GuardrailError) as info:
        check_plan(high, "mysql")
    assert info.value.code == "G3_EXPLAIN_HIGH_COST"

    temp_json = {"query_block": {"table": {"access_type": "ref", "rows_examined_per_scan": 20_000}, "using_temporary_table": True}}
    with pytest.raises(GuardrailError) as info:
        check_plan(temp_json, "mysql")
    assert info.value.code == "G3_EXPLAIN_TEMP_TABLE"

    classic = [{"type": "ref", "rows": 20_000, "Extra": "Using where; Using temporary; Using filesort"}]
    with pytest.raises(GuardrailError) as info:
        check_plan(classic, "mysql")
    assert info.value.code == "G3_EXPLAIN_TEMP_TABLE"


def test_g3_mysql_small_temporary_and_ref_pass():
    ok = [{"type": "ref", "rows": 200, "Extra": "Using where; Using temporary"}]
    assert check_plan(ok, "mysql") == 200


@pytest.mark.parametrize("message", [
    "No matching rows after partition pruning",
    "IMPOSSIBLE WHERE noticed after reading const tables",
    "Impossible HAVING",
    "Select tables optimized away",
    "No tables used",
])
@pytest.mark.parametrize("format", ["json", "classic"])
def test_g3_mysql_shortcut_plan_without_estimates_returns_zero(message, format):
    plan = {"query_block": {"message": message}} if format == "json" else [{"rows": None, "Extra": message}]
    assert check_plan(plan, "mysql") == 0


def test_g3_mysql_shortcut_message_does_not_override_existing_estimate():
    plan = [{"rows": None, "Extra": "Impossible WHERE"}, {"type": "ref", "rows": 50_001}]
    with pytest.raises(GuardrailError) as info:
        check_plan(plan, "mysql")
    assert info.value.code == "G3_EXPLAIN_HIGH_COST"


@pytest.mark.parametrize("plan", [{}, [{"rows": None, "Extra": "Using where"}]])
def test_g3_mysql_unknown_plan_without_estimates_is_blocked(plan):
    with pytest.raises(GuardrailError) as info:
        check_plan(plan, "mysql")
    assert info.value.code == "G3_EXPLAIN_FAILED"


def test_g3_empty_plan_is_blocked():
    with pytest.raises(GuardrailError) as info:
        check_plan([{"Plan": {"Node Type": "Result"}}], "postgresql")
    assert info.value.code == "G3_EXPLAIN_FAILED"


def test_g3_mysql_explain_falls_back_to_classic_format():
    """EXPLAIN FORMAT=JSON 不被支持（1064）时回退为传统 EXPLAIN，仍能拦截 Using temporary。"""

    class Cur:
        def __init__(self):
            self.calls: list[str] = []

        def execute(self, sql):
            self.calls.append(sql)
            if "FORMAT=JSON" in sql:
                raise pymysql.err.ProgrammingError(1064, "syntax")

        def fetchall(self):
            return [{"type": "ref", "rows": 30_000, "Extra": "Using temporary"}]

    cur = Cur()
    with pytest.raises(GuardrailError) as info:
        safe_db._explain(cur, "mysql", "SELECT 1")
    assert info.value.code == "G3_EXPLAIN_TEMP_TABLE"
    assert len(cur.calls) == 2


def test_g3_explain_failure_is_mapped():
    class BrokenConn(FakeConn):
        def cursor(self, *args, **kwargs):
            raise ValueError("boom")

    query = run_check(GOOD_SQL)
    with pytest.raises(GuardrailError) as info:
        safe_db._query(BrokenConn(), "postgresql", query, False, 50)
    assert info.value.code == "G3_EXPLAIN_FAILED"


# ---------------------------------------------------------------- G4 分表路由


@pytest.mark.parametrize("sql", [
    "SELECT order_no FROM wms_orders_01 WHERE status = 'NEW' LIMIT 10",
    "SELECT order_no FROM wms_orders WHERE status = 'NEW' LIMIT 10",
    "SELECT order_no FROM wms_orders_01 WHERE warehouse_id = other_col LIMIT 10",
    "SELECT order_no FROM wms_orders_01 WHERE warehouse_id <> 3 LIMIT 10",
])
def test_g4_missing_shard_routing(sql):
    expect_blocked(sql, "G4_SHARD_ROUTING_REQUIRED", rules=SHARD_RULES)


def test_g4_routed_by_shard_key_or_time_column_passes():
    run_check("SELECT order_no FROM wms_orders_01 WHERE warehouse_id = 3 LIMIT 10", rules=SHARD_RULES)
    run_check("SELECT order_no FROM wms_orders_01 WHERE created_at >= '2026-12-01' LIMIT 10", rules=SHARD_RULES)
    run_check("SELECT order_no FROM wms_orders WHERE warehouse_id IN (1, 2) LIMIT 10", rules=SHARD_RULES)


def _check_shards_only(sql: str):
    """绕过 check_query 的函数白名单，直接验证分表计数与路由逻辑。"""
    import sqlglot

    from wms_mcp.guardrails import _check_shards

    _check_shards(sqlglot.parse_one(sql, read="postgres"), SHARD_RULES)


def test_g4_more_than_two_shards_rejected():
    with pytest.raises(GuardrailError) as info:
        _check_shards_only(
            "SELECT a.order_no FROM wms_orders_01 a "
            "JOIN wms_orders_02 b ON a.order_no = b.order_no "
            "JOIN wms_orders_03 c ON a.order_no = c.order_no "
            "WHERE a.warehouse_id = 1 AND b.warehouse_id = 1 AND c.warehouse_id = 1 LIMIT 10"
        )
    assert info.value.code == "G4_TOO_MANY_SHARDS"


def test_g4_two_shards_within_limit_passes():
    _check_shards_only(
        "SELECT a.order_no FROM wms_orders_01 a JOIN wms_orders_02 b ON a.order_no = b.order_no "
        "WHERE a.warehouse_id = 1 AND b.warehouse_id = 1 LIMIT 10"
    )


def test_g4_each_joined_shard_needs_its_own_routing():
    with pytest.raises(GuardrailError) as info:
        _check_shards_only(
            "SELECT a.order_no FROM wms_orders_01 a JOIN wms_orders_02 b ON a.order_no = b.order_no "
            "WHERE a.warehouse_id = 1 LIMIT 10"
        )
    assert info.value.code == "G4_SHARD_ROUTING_REQUIRED"


@pytest.mark.parametrize("sql", [
    "SELECT order_no FROM wms_orders WHERE status = 'NEW' AND order_no = 'SO1' LIMIT 10",
    "SELECT order_no FROM wms_orders WHERE status = 'NEW' OR status = 'DONE' LIMIT 10",
])
def test_known_gap_and_or_predicates_should_be_allowed(sql):
    run_check(sql)


def test_g4_invalid_rule_config_is_blocked():
    expect_blocked(GOOD_SQL.replace("wms_orders", "wms_orders_01"), "G4_SHARD_ROUTING_REQUIRED", rules={"wms_orders": "bad"})


# ---------------------------------------------------------------- G5 结果熔断 / 脱敏


def _fake_query_conn(columns, rows):
    return FakeConn(columns, rows)


def test_g5_result_over_64kb_is_blocked(monkeypatch):
    monkeypatch.setattr(safe_db, "_explain", lambda cur, engine, sql: 5)
    rows = [{"order_no": "X" * 8000} for _ in range(10)]
    query = run_check(GOOD_SQL)
    with pytest.raises(GuardrailError) as info:
        safe_db._query(_fake_query_conn(["order_no"], rows), "postgresql", query, False, 50)
    assert info.value.code == "G5_RESULT_TOO_LARGE"


def test_g5_just_under_limit_returns_rows(monkeypatch):
    monkeypatch.setattr(safe_db, "_explain", lambda cur, engine, sql: 5)
    rows = [{"order_no": "X" * 1000} for _ in range(10)]
    result = safe_db._query(_fake_query_conn(["order_no"], rows), "postgresql", run_check(GOOD_SQL), False, 50)
    assert result["returned_rows"] == 10
    assert result["result_bytes"] <= safe_db.RESULT_LIMIT
    assert result["columns"] == ["order_no"]


def test_g5_row_count_over_max_rows_is_blocked(monkeypatch):
    monkeypatch.setattr(safe_db, "_explain", lambda cur, engine, sql: 5)
    rows = [{"order_no": f"SO{i}"} for i in range(4)]
    with pytest.raises(GuardrailError) as info:
        safe_db._query(_fake_query_conn(["order_no"], rows), "postgresql", run_check(GOOD_SQL), False, 3)
    assert info.value.code == "G2_LIMIT_EXCEEDED"


def test_g5_dry_run_only_explains(monkeypatch):
    monkeypatch.setattr(safe_db, "_explain", lambda cur, engine, sql: 12)

    class NoExec(FakeConn):
        def cursor(self, *args, **kwargs):
            if args or kwargs:
                raise AssertionError("dry_run 不允许创建执行查询的游标")
            return super().cursor()

    result = safe_db._query(NoExec(), "postgresql", run_check(GOOD_SQL), True, 50)
    assert result["dry_run"] is True and result["rows"] == [] and result["estimated_rows"] == 12


def test_g5_sensitive_columns_are_masked(monkeypatch):
    monkeypatch.setattr(safe_db, "_explain", lambda cur, engine, sql: 2)
    sql = "SELECT order_no, phone, recipient_name, buyer_note FROM wms_orders WHERE order_no = 'SO1' LIMIT 5"
    query = run_check(sql, sensitive=["buyer_note"])
    rows = [{"order_no": "SO1", "phone": "13800000000", "recipient_name": "张三", "buyer_note": "私密"}]
    result = safe_db._query(
        _fake_query_conn(["order_no", "phone", "recipient_name", "buyer_note"], rows), "postgresql", query, False, 50,
    )
    row = result["rows"][0]
    assert row["order_no"] == "SO1"
    assert row["phone"] == row["recipient_name"] == row["buyer_note"] == "***"
    assert result["masked_columns"] == ["buyer_note", "phone", "recipient_name"]
    assert "13800000000" not in str(result)


def test_g5_alias_and_expression_of_sensitive_columns_are_masked():
    q = run_check("SELECT phone AS p, UPPER(address) AS a, order_no FROM wms_orders WHERE order_no = 'SO1' LIMIT 5")
    assert q.sensitive_positions == frozenset({0, 1})
    q = run_check("SELECT order_no AS phone FROM wms_orders WHERE order_no = 'SO1' LIMIT 5")
    assert q.sensitive_positions == frozenset({0})


@pytest.mark.parametrize("engine", ["postgresql", "mysql"])
def test_g5_sensitive_column_words_are_masked(monkeypatch, engine):
    monkeypatch.setattr(safe_db, "_explain", lambda cur, engine, sql: 1)
    credential_forbidden = [
        "apiToken", "orderTokenJson", "defaultPassword", "backupPasswd", "appPwd",
        "appSecret", "backupApiKey", "integrationCredential", "signingPrivateKey",
    ]
    quote = '"' if engine == "postgresql" else "`"
    for col in credential_forbidden:
        expect_blocked(
            f"SELECT {quote}{col}{quote} FROM wms_orders WHERE order_no = 'SO1' LIMIT 1",
            "G2_SENSITIVE_COLUMN_FORBIDDEN",
            engine=engine,
        )

    sensitive = [
        "bindPhone", "address1", "agency_mobile", "contactTEL", "office telephone",
        "contactEmail", "idCardNumber", "bank_card_no", "recipientCity",
        "consigneeName", "identity2IDCARD", "customerName", "internalMemo",
    ]
    ordinary = ["status", "stockSku", "hotel", "tokenized", "addressable"]
    names = sensitive + ordinary
    projections = ", ".join(f"{quote}{name}{quote}" for name in names)
    query = run_check(
        f"SELECT {projections} FROM wms_orders WHERE order_no = 'SO1' LIMIT 1",
        engine=engine, sensitive=["Internal Memo"],
    )
    conn = _fake_query_conn(names, [tuple("fixture" for _ in names)])
    result = safe_db._query(conn, engine, query, False, 50)
    assert result["masked_columns"] == sorted(sensitive)
    assert result["rows"] == [{**dict.fromkeys(sensitive, "***"), **dict.fromkeys(ordinary, "fixture")}]


@pytest.mark.parametrize("engine", ["postgresql", "mysql"])
@pytest.mark.parametrize("col", ["appKey", "appSecret", "mes_token", "videoFtp"])
@pytest.mark.parametrize("position", ["select", "where", "substring", "alias"])
def test_g2_credential_columns_forbidden_in_any_sql_position(engine, col, position):
    quote = '"' if engine == "postgresql" else "`"
    ident = f"{quote}{col}{quote}"
    if position == "select":
        sql = f"SELECT {ident} FROM wms_orders WHERE order_no = 'SO1' LIMIT 10"
    elif position == "where":
        sql = f"SELECT order_no FROM wms_orders WHERE {ident} = 'x' LIMIT 10"
    elif position == "substring":
        sql = f"SELECT SUBSTRING({ident}, 1, 4) FROM wms_orders WHERE order_no = 'SO1' LIMIT 10"
    else:
        sql = f"SELECT {ident} AS safe_alias FROM wms_orders WHERE order_no = 'SO1' LIMIT 10"
    expect_blocked(sql, "G2_SENSITIVE_COLUMN_FORBIDDEN", engine=engine)


def test_g5_duplicate_result_label_keeps_sensitive_value_masked(monkeypatch):
    monkeypatch.setattr(safe_db, "_explain", lambda cur, engine, sql: 1)
    query = run_check(
        'SELECT "bindPhone" AS label, status AS label FROM wms_orders WHERE order_no = \'SO1\' LIMIT 1',
    )
    conn = _fake_query_conn(["label", "label"], [{"label": "fixture-phone"}])
    result = safe_db._query(conn, "postgresql", query, False, 50)
    assert result["masked_columns"] == ["label"]
    assert result["rows"] == [{"label": "***"}]


@pytest.mark.parametrize("scheme", ["postgresql", "mysql", "MySQL+PyMySQL"])
def test_g5_connection_string_in_values_and_columns_is_hidden(monkeypatch, scheme):
    monkeypatch.setattr(safe_db, "_explain", lambda cur, engine, sql: 1)
    dsn = f"{scheme}://u:pw@db.example.test/db"
    rows = [{"order_no": dsn, dsn: "SO1"}]
    result = safe_db._query(_fake_query_conn(["order_no", dsn], rows), "postgresql", run_check(GOOD_SQL), False, 50)
    assert result["columns"] == ["order_no", "[连接串已隐藏]"]
    assert result["rows"] == [{"order_no": "[连接串已隐藏]", "[连接串已隐藏]": "SO1"}]


def test_g5_mysql_tuple_rows_are_supported(monkeypatch):
    monkeypatch.setattr(safe_db, "_explain", lambda cur, engine, sql: 1)
    query = run_check(
        "SELECT order_no, phone FROM wms_orders WHERE order_no = 'SO1' LIMIT 5", engine="mysql",
    )
    result = safe_db._query(_fake_query_conn(["order_no", "phone"], [("SO1", "139")]), "mysql", query, False, 50)
    assert result["rows"] == [{"order_no": "SO1", "phone": "***"}]


async def test_g5_timeout_maps_to_blocked(monkeypatch):
    harness = Harness(monkeypatch, make_datasource(), OK_RESULT)
    harness.run_error = psycopg.errors.QueryCanceled("canceled")
    result = await safe_db.safe_readonly_query(1, 7, GOOD_SQL)
    assert result["ok"] is False and result["guardrail_code"] == "G5_QUERY_TIMEOUT"
    assert harness.last_audit_params[safe_db_audit_index("decision")] == "blocked"


async def test_g5_mysql_timeout_and_connection_error(monkeypatch):
    harness = Harness(monkeypatch, make_datasource(engine="mysql", dsn_ref="mysql://u:p@127.0.0.1:3306/db"), OK_RESULT)
    harness.run_error = pymysql.err.OperationalError(3024, "timeout")
    assert (await safe_db.safe_readonly_query(1, 7, GOOD_SQL))["guardrail_code"] == "G5_QUERY_TIMEOUT"
    harness.run_error = pymysql.err.OperationalError(2003, "refused")
    assert (await safe_db.safe_readonly_query(1, 7, GOOD_SQL))["guardrail_code"] == "G1_CONNECTION_FAILED"


async def test_g5_unknown_exception_is_hidden(monkeypatch):
    harness = Harness(monkeypatch, make_datasource(), OK_RESULT)
    harness.run_error = RuntimeError("password=secret leaked")
    result = await safe_db.safe_readonly_query(1, 7, GOOD_SQL)
    assert result["guardrail_code"] == "G5_QUERY_FAILED"
    assert "secret" not in str(result)


# ---------------------------------------------------------------- G1 连接池 / 数据源


class PoolConn(FakeConn):
    def __init__(self, ping_error=None):
        super().__init__()
        self.ping_error = ping_error
        self.ping_calls = []

    def ping(self, *, reconnect):
        self.ping_calls.append(reconnect)
        if self.ping_error:
            raise self.ping_error


@pytest.fixture
def fake_pool_connect(monkeypatch):
    monkeypatch.setattr(safe_db.DatasourcePool, "_connect", lambda self: PoolConn())


@pytest.mark.parametrize("scheme", ["mysql", "mysql+pymysql"])
def test_g1_mysql_dsn_schemes_are_allowed(scheme, monkeypatch):
    dsn = f"{scheme}://u:p@db.example.test/demo/"
    monkeypatch.setenv("WMS_TEST_MYSQL_DSN", dsn)
    assert resolve_dsn(dsn, "mysql") == dsn
    assert resolve_dsn("env:WMS_TEST_MYSQL_DSN", "mysql") == dsn


def test_g1_mysql_connect_strips_trailing_slash_and_decodes_database(monkeypatch):
    conn = PoolConn()

    def connect(**kwargs):
        assert kwargs["database"] == "demo wms"
        assert kwargs["read_timeout"] == 4
        return conn

    monkeypatch.setattr(pymysql, "connect", connect)
    pool = safe_db.DatasourcePool("mysql", "mysql+pymysql://u:p@db.example.test/demo%20wms/", 1, 3000)
    assert pool._connect() is conn


@pytest.mark.parametrize("engine", ["mysql", "postgresql"])
@pytest.mark.parametrize("healthy", [True, False])
def test_g1_idle_connection_health_checked_before_reuse(monkeypatch, engine, healthy):
    idle = PoolConn(pymysql.err.OperationalError(2006, "disconnected") if not healthy and engine == "mysql" else None)
    idle.closed = not healthy and engine == "postgresql"
    replacement = PoolConn()
    connections = []

    def connect(self):
        assert idle.closed
        connections.append(replacement)
        return replacement

    monkeypatch.setattr(safe_db.DatasourcePool, "_connect", connect)
    pool = safe_db.DatasourcePool(engine, "unused", 1, 3000, idle=[idle])
    with pool.connection() as conn:
        assert idle.ping_calls == ([False] if engine == "mysql" else [])
        assert conn is (idle if healthy else replacement)
        assert not conn.closed
    assert connections == ([] if healthy else [replacement])
    assert pool.idle == [conn]


@pytest.mark.parametrize("error_type", [pymysql.err.OperationalError, pymysql.err.ProgrammingError])
@pytest.mark.parametrize("code", [1193, 1064, 1045])
def test_g1_mysql_session_timeout_uses_driver_fallback_only_for_unsupported_setting(error_type, code):
    class SessionCursor(FakeCursor):
        def __init__(self):
            super().__init__([], [])
            self.statements = []

        def execute(self, sql, params=None):
            self.statements.append(sql)
            if sql.startswith("SET SESSION MAX_EXECUTION_TIME"):
                raise error_type(code, "test session error")

    conn = FakeConn()
    cursor = SessionCursor()
    conn.cursor = lambda: cursor
    expected = ["SET SESSION TRANSACTION READ ONLY", "SET SESSION MAX_EXECUTION_TIME = 3000"]
    if code == 1045:
        with pytest.raises(error_type) as info:
            safe_db._configure_session(conn, "mysql", 3000)
        assert info.value.args[0] == code
    else:
        safe_db._configure_session(conn, "mysql", 3000)
        expected.append("START TRANSACTION READ ONLY")
    assert cursor.statements == expected


@pytest.mark.parametrize(("grants", "readonly"), [
    (["GRANT USAGE, SHOW DATABASES ON *.* TO 'reader'@'%'"], True),
    (["GRANT select (id, order_no), show view ON demo.orders TO 'reader'@'%'"], True),
    (["GRANT SELECT (`x ON y`, `has)paren`, `has``tick`) ON demo.orders TO 'reader'@'%'"], True),
    (["GRANT SELECT (id), INSERT (order_no) ON demo.orders TO 'reader'@'%'"], False),
    (["GRANT SELECT ON demo.* TO 'reader'@'%'", "GRANT UPDATE ON demo.* TO 'reader'@'%'"], False),
    (["GRANT ALL PRIVILEGES ON demo.* TO 'reader'@'%'"], False),
    (["GRANT SELECT (id, order_no) ON demo.orders TO 'reader'@'%' with grant option"], False),
    ([], False),
])
def test_g1_mysql_grants_readonly_verification(grants, readonly):
    cursor = FakeCursor([], [{"table_count": 2}, *({"grant": grant} for grant in grants)])
    conn = FakeConn()
    conn.cursor = lambda: cursor
    result = safe_db._probe(conn, "mysql")
    assert cursor.last_sql == "SHOW GRANTS FOR CURRENT_USER"
    assert result["readonly_verified"] is readonly
    assert result["table_count"] == 2
    assert bool(result["warnings"]) is not readonly


async def test_g1_pool_saturation_is_rejected(monkeypatch, fake_pool_connect):
    monkeypatch.setattr(safe_db, "POOL_WAIT", 0.2)
    source = make_datasource(max_connections=1)
    release = threading.Event()
    entered = threading.Event()

    def slow(conn):
        entered.set()
        release.wait(5)
        return "done"

    first = asyncio.create_task(safe_db._run(source, slow))
    while not entered.is_set():
        await asyncio.sleep(0.01)
    with pytest.raises(GuardrailError) as info:
        await safe_db._run(source, lambda conn: "second")
    assert info.value.code == "G1_POOL_SATURATED"
    release.set()
    assert await first == "done"
    # 连接归还后可再次获取
    assert await safe_db._run(source, lambda conn: "third") == "third"


async def test_g1_pool_size_is_capped_at_five(monkeypatch, fake_pool_connect):
    await safe_db._run(make_datasource(max_connections=99), lambda conn: None)
    assert [pool.max_connections for pool in safe_db._pools.values()] == [5]


async def test_g1_connection_discarded_after_error(fake_pool_connect):
    source = make_datasource()

    def boom(conn):
        raise RuntimeError("x")

    with pytest.raises(RuntimeError):
        await safe_db._run(source, boom)
    assert all(not pool.idle for pool in safe_db._pools.values())


async def test_g1_inactive_datasource_blocked(monkeypatch):
    harness = Harness(monkeypatch, make_datasource(is_active=False), OK_RESULT)
    result = await safe_db.safe_readonly_query(1, 7, GOOD_SQL)
    assert result["guardrail_code"] == "G1_DATASOURCE_UNAVAILABLE"
    assert harness.run_calls == 0


@pytest.mark.parametrize("dsn_ref", [
    "env:WMS_TEST_UNSET_DSN_VAR",
    "not-a-dsn",
    "mysql://u:p@h/db",  # 引擎与 DSN 协议不一致
])
async def test_g1_invalid_dsn_blocked(monkeypatch, dsn_ref):
    monkeypatch.delenv("WMS_TEST_UNSET_DSN_VAR", raising=False)
    with pytest.raises(GuardrailError) as info:
        await safe_db._run(make_datasource(dsn_ref=dsn_ref), lambda conn: None)
    assert info.value.code == "G1_INVALID_DSN"


async def test_g1_missing_datasource_blocked(monkeypatch):
    Harness(monkeypatch, {}, OK_RESULT)
    result = await safe_db.safe_readonly_query(1, 999, GOOD_SQL)
    assert result["guardrail_code"] == "G1_DATASOURCE_UNAVAILABLE"


# ---------------------------------------------------------------- G6 单轮频控


async def test_g6_seventh_query_in_one_turn_is_blocked(monkeypatch):
    harness = Harness(monkeypatch, make_datasource(), OK_RESULT)
    limit = safe_db.TURN_MAX_EFFECTIVE_QUERIES
    for index in range(limit):
        sql = f"SELECT order_no FROM wms_orders WHERE order_no = 'SO{index}' LIMIT 10"
        assert (await safe_db.safe_readonly_query(1, 7, sql, thread_id="turn-A"))["ok"] is True
    blocked = await safe_db.safe_readonly_query(
        1, 7, "SELECT order_no FROM wms_orders WHERE order_no = 'SO99' LIMIT 10", thread_id="turn-A",
    )
    assert blocked["ok"] is False and blocked["guardrail_code"] == "G6_TURN_BUDGET_EXCEEDED"
    assert str(limit) in blocked["reason"]
    assert harness.run_calls == limit
    # 其它会话 / 无 thread_id 不受影响
    other = await safe_db.safe_readonly_query(1, 7, GOOD_SQL, thread_id="turn-B")
    assert other["ok"] is True
    anonymous = await safe_db.safe_readonly_query(
        1, 7, "SELECT order_no FROM wms_orders WHERE order_no = 'SO88' LIMIT 10",
    )
    assert anonymous["ok"] is True


def test_g6_budget_is_isolated_per_workspace():
    for _ in range(safe_db.TURN_MAX_EFFECTIVE_QUERIES):
        budget = safe_db._charge_turn(1, "shared-thread")
        safe_db._settle_turn(budget, True, 10)
    with pytest.raises(GuardrailError) as info:
        safe_db._charge_turn(1, "shared-thread")
    assert info.value.code == "G6_TURN_BUDGET_EXCEEDED"
    other = safe_db._charge_turn(2, "shared-thread")
    assert isinstance(other, safe_db._TurnBudget) and other.in_flight == 1
    safe_db._settle_turn(other, True, 10)


async def test_g6_statically_rejected_sql_does_not_consume_budget(monkeypatch):
    Harness(monkeypatch, make_datasource(), OK_RESULT)
    for _ in range(10):
        await safe_db.safe_readonly_query(1, 7, "SELECT * FROM wms_orders", thread_id="turn-C")
    assert (await safe_db.safe_readonly_query(1, 7, GOOD_SQL, thread_id="turn-C"))["ok"] is True


async def test_g6_cache_hit_does_not_consume_budget(monkeypatch):
    """缓存命中不扣单轮额度：8 次未命中打满有效额度后，重复 SQL 命中仍成功。"""
    harness = Harness(monkeypatch, make_datasource(), OK_RESULT)
    limit = safe_db.TURN_MAX_EFFECTIVE_QUERIES
    for index in range(limit):
        sql = f"SELECT order_no FROM wms_orders WHERE order_no = 'SOc{index}' LIMIT 10"
        result = await safe_db.safe_readonly_query(1, 7, sql, thread_id="turn-cache")
        assert result["ok"] is True and result["cached"] is False
    # 额度已满（8/8）；同 SQL 缓存命中仍应成功且不扣次
    cached = await safe_db.safe_readonly_query(
        1, 7, "SELECT order_no FROM wms_orders WHERE order_no = 'SOc0' LIMIT 10", thread_id="turn-cache",
    )
    assert cached["ok"] is True and cached["cached"] is True
    assert harness.run_calls == limit
    # 未命中新 SQL 才触发 G6
    blocked = await safe_db.safe_readonly_query(
        1, 7, "SELECT order_no FROM wms_orders WHERE order_no = 'SOc99' LIMIT 10", thread_id="turn-cache",
    )
    assert blocked["ok"] is False and blocked["guardrail_code"] == "G6_TURN_BUDGET_EXCEEDED"
    assert harness.run_calls == limit


def test_g6_budget_resets_after_300s_window(monkeypatch):
    """超过 300 秒窗口后额度重置（用 monkeypatch 替换 monotonic）。"""
    clock = {"now": 1_000.0}
    monkeypatch.setattr(safe_db, "monotonic", lambda: clock["now"])
    for _ in range(safe_db.TURN_MAX_EFFECTIVE_QUERIES):
        budget = safe_db._charge_turn(1, "turn-window")
        safe_db._settle_turn(budget, True, 10)
    with pytest.raises(GuardrailError) as info:
        safe_db._charge_turn(1, "turn-window")
    assert info.value.code == "G6_TURN_BUDGET_EXCEEDED"
    clock["now"] += 301.0
    fresh = safe_db._charge_turn(1, "turn-window")
    safe_db._settle_turn(fresh, True, 15)
    stored = safe_db._turns[(1, "turn-window")]
    assert stored.effective_queries == 1
    assert stored.total_attempts == 1
    assert stored.in_flight == 0


async def test_g6_tiered_budget_failed_and_total_attempts_limits(monkeypatch):
    """分级预算：失败 6 次拦截、有效+失败合计 12 次总尝试拦截。"""
    harness = Harness(monkeypatch, make_datasource(), OK_RESULT)
    harness.run_error = RuntimeError("boom")
    for index in range(safe_db.TURN_MAX_FAILED_QUERIES):
        sql = f"SELECT order_no FROM wms_orders WHERE order_no = 'F{index}' LIMIT 10"
        res = await safe_db.safe_readonly_query(1, 7, sql, thread_id="turn-fail")
        assert res["ok"] is False and res["guardrail_code"] == "G5_QUERY_FAILED"
    harness.run_error = None
    blocked_fail = await safe_db.safe_readonly_query(
        1, 7, "SELECT order_no FROM wms_orders WHERE order_no = 'F_ok' LIMIT 10", thread_id="turn-fail",
    )
    assert blocked_fail["ok"] is False and blocked_fail["guardrail_code"] == "G6_TURN_BUDGET_EXCEEDED"
    assert str(safe_db.TURN_MAX_FAILED_QUERIES) in blocked_fail["reason"]
    assert safe_db._turns[(1, "turn-fail")].failed_queries == safe_db.TURN_MAX_FAILED_QUERIES

    # 5 次失败 + 7 次有效 = 12 次总尝试，均未触及单类上限，第 13 次被总尝试上限拦截
    harness.run_error = RuntimeError("boom")
    for index in range(5):
        sql = f"SELECT order_no FROM wms_orders WHERE order_no = 'TF{index}' LIMIT 10"
        assert (await safe_db.safe_readonly_query(1, 7, sql, thread_id="turn-total"))["ok"] is False
    harness.run_error = None
    for index in range(7):
        sql = f"SELECT order_no FROM wms_orders WHERE order_no = 'TO{index}' LIMIT 10"
        assert (await safe_db.safe_readonly_query(1, 7, sql, thread_id="turn-total"))["ok"] is True
    blocked_total = await safe_db.safe_readonly_query(
        1, 7, "SELECT order_no FROM wms_orders WHERE order_no = 'T13' LIMIT 10", thread_id="turn-total",
    )
    assert blocked_total["ok"] is False and blocked_total["guardrail_code"] == "G6_TURN_BUDGET_EXCEEDED"
    assert str(safe_db.TURN_MAX_TOTAL_ATTEMPTS) in blocked_total["reason"]
    budget = safe_db._turns[(1, "turn-total")]
    assert budget.failed_queries == 5
    assert budget.effective_queries == 7
    assert budget.total_attempts == safe_db.TURN_MAX_TOTAL_ATTEMPTS


async def test_g6_concurrent_in_flight_reservation_and_exception_release(monkeypatch):
    """并发 in_flight 占位拦截超额并发请求，且异常退出时释放 in_flight 占位。"""
    harness = Harness(monkeypatch, make_datasource(max_connections=5), OK_RESULT)
    entered = 0
    all_entered = asyncio.Event()
    release = asyncio.Event()
    fail_indices = {1, 3, 5, 7}

    async def indexed_run(source, operation):
        nonlocal entered
        idx = entered
        entered += 1
        if entered == safe_db.TURN_MAX_EFFECTIVE_QUERIES:
            all_entered.set()
        await release.wait()
        if idx in fail_indices:
            raise RuntimeError("transient error")
        return dict(OK_RESULT)

    monkeypatch.setattr(safe_db, "_run", indexed_run)
    tasks = [
        asyncio.create_task(
            safe_db.safe_readonly_query(
                1, 7, f"SELECT order_no FROM wms_orders WHERE order_no = 'C{i}' LIMIT 10", thread_id="turn-conc",
            )
        )
        for i in range(safe_db.TURN_MAX_EFFECTIVE_QUERIES)
    ]
    await all_entered.wait()
    assert safe_db._turns[(1, "turn-conc")].in_flight == safe_db.TURN_MAX_EFFECTIVE_QUERIES

    # 8 个在途时第 9 个并发请求立即被 G6 拦截
    blocked = await safe_db.safe_readonly_query(
        1, 7, "SELECT order_no FROM wms_orders WHERE order_no = 'C_extra' LIMIT 10", thread_id="turn-conc",
    )
    assert blocked["ok"] is False and blocked["guardrail_code"] == "G6_TURN_BUDGET_EXCEEDED"

    release.set()
    results = await asyncio.gather(*tasks)
    assert sum(1 for r in results if r["ok"]) == 4
    assert sum(1 for r in results if not r["ok"]) == 4
    budget = safe_db._turns[(1, "turn-conc")]
    assert budget.in_flight == 0
    assert budget.effective_queries == 4
    assert budget.failed_queries == 4
    assert budget.total_attempts == 8

    # 释放后可继续发起（未触及 8/6/12 上限）
    monkeypatch.setattr(safe_db, "_run", lambda _s, _op: asyncio.sleep(0, result=dict(OK_RESULT)))
    follow = await safe_db.safe_readonly_query(
        1, 7, "SELECT order_no FROM wms_orders WHERE order_no = 'C_after' LIMIT 10", thread_id="turn-conc",
    )
    assert follow["ok"] is True
    assert harness.audits


async def test_g6_total_elapsed_ms_limit_blocks_subsequent_query(monkeypatch):
    """单轮累计耗时达到 TURN_MAX_ELAPSED_MS 后拦截后续查询。"""
    clock = {"now": 1_000.0}
    monkeypatch.setattr(safe_db, "monotonic", lambda: clock["now"])
    Harness(monkeypatch, make_datasource(), OK_RESULT)

    async def slow_run(_source, _operation):
        clock["now"] += (safe_db.TURN_MAX_ELAPSED_MS + 100) / 1000.0
        return dict(OK_RESULT)

    monkeypatch.setattr(safe_db, "_run", slow_run)
    first = await safe_db.safe_readonly_query(
        1, 7, "SELECT order_no FROM wms_orders WHERE order_no = 'E1' LIMIT 10", thread_id="turn-elapsed",
    )
    assert first["ok"] is True
    assert safe_db._turns[(1, "turn-elapsed")].total_elapsed_ms >= safe_db.TURN_MAX_ELAPSED_MS

    blocked = await safe_db.safe_readonly_query(
        1, 7, "SELECT order_no FROM wms_orders WHERE order_no = 'E2' LIMIT 10", thread_id="turn-elapsed",
    )
    assert blocked["ok"] is False and blocked["guardrail_code"] == "G6_TURN_BUDGET_EXCEEDED"
    assert f"{safe_db.TURN_MAX_ELAPSED_MS // 1000} 秒" in blocked["reason"]


# ---------------------------------------------------------------- G7 缓存


async def test_g7_cache_hit_within_ttl(monkeypatch):
    harness = Harness(monkeypatch, make_datasource(), OK_RESULT)
    first = await safe_db.safe_readonly_query(1, 7, GOOD_SQL)
    second = await safe_db.safe_readonly_query(1, 7, GOOD_SQL)
    assert first["cached"] is False and second["cached"] is True
    assert harness.run_calls == 1
    assert second["rows"] == first["rows"]
    assert second["audit_log_id"] != first["audit_log_id"]  # 命中缓存同样写审计
    assert harness.last_audit_params[-1] is True  # cached 字段


async def test_g7_cache_expires_after_ttl(monkeypatch):
    harness = Harness(monkeypatch, make_datasource(), OK_RESULT)
    clock = {"now": 1000.0}
    monkeypatch.setattr(safe_db, "monotonic", lambda: clock["now"])
    await safe_db.safe_readonly_query(1, 7, GOOD_SQL)
    clock["now"] += safe_db.CACHE_TTL - 1
    assert (await safe_db.safe_readonly_query(1, 7, GOOD_SQL))["cached"] is True
    clock["now"] += 2
    assert (await safe_db.safe_readonly_query(1, 7, GOOD_SQL))["cached"] is False
    assert harness.run_calls == 2


async def test_g7_cache_invalidated_by_datasource_update_and_dry_run_not_cached(monkeypatch):
    harness = Harness(monkeypatch, make_datasource(), OK_RESULT)
    await safe_db.safe_readonly_query(1, 7, GOOD_SQL)
    harness.datasource = make_datasource(updated_at=datetime(2026, 12, 8))
    assert (await safe_db.safe_readonly_query(1, 7, GOOD_SQL))["cached"] is False
    await safe_db.safe_readonly_query(1, 7, GOOD_SQL, dry_run=True)
    await safe_db.safe_readonly_query(1, 7, GOOD_SQL, dry_run=True)
    assert harness.run_calls == 4


async def test_g7_blocked_results_are_not_cached(monkeypatch):
    harness = Harness(monkeypatch, make_datasource(), OK_RESULT)
    harness.run_error = RuntimeError("x")
    await safe_db.safe_readonly_query(1, 7, GOOD_SQL)
    harness.run_error = None
    assert (await safe_db.safe_readonly_query(1, 7, GOOD_SQL))["ok"] is True
    assert harness.run_calls == 2


# ---------------------------------------------------------------- G8 审计


AUDIT_FIELDS = [
    "workspace_id", "workspace_id2", "datasource_id", "datasource_name", "engine", "actor_user_id",
    "actor_username", "thread_id", "source", "raw_sql", "normalized_sql", "decision", "guardrail_code",
    "reason", "estimated_rows", "returned_rows", "result_bytes", "duration_ms", "cached",
]


def safe_db_audit_index(name: str) -> int:
    return AUDIT_FIELDS.index(name)


def audit_field(harness: Harness, name: str):
    return harness.last_audit_params[safe_db_audit_index(name)]


async def test_g8_allowed_query_is_audited_with_redacted_sql(monkeypatch):
    harness = Harness(monkeypatch, make_datasource(), OK_RESULT)
    result = await safe_db.safe_readonly_query(
        1, 7, GOOD_SQL, thread_id="t-1", actor_user_id=42, actor_username="alice",
    )
    assert result["audit_log_id"] == 1
    assert audit_field(harness, "decision") == "allowed"
    assert audit_field(harness, "source") == "mcp"
    assert audit_field(harness, "actor_user_id") == 42
    assert audit_field(harness, "actor_username") == "alice"
    assert audit_field(harness, "thread_id") == "t-1"
    assert audit_field(harness, "datasource_name") == "演示库"
    assert audit_field(harness, "returned_rows") == 1
    expected_sql = "SELECT order_no FROM wms_orders WHERE order_no = ? LIMIT ?"
    assert audit_field(harness, "raw_sql") == expected_sql
    assert audit_field(harness, "normalized_sql") == expected_sql


async def test_g8_blocked_query_is_audited_with_code(monkeypatch):
    harness = Harness(monkeypatch, make_datasource(), OK_RESULT)
    result = await safe_db.safe_readonly_query(1, 7, "DELETE FROM wms_orders WHERE order_no = 'SECRET1'")
    assert result["ok"] is False and result["decision"] == "blocked"
    assert audit_field(harness, "guardrail_code") == "G2_NON_SELECT"
    assert audit_field(harness, "decision") == "blocked"
    assert audit_field(harness, "raw_sql") == "DELETE FROM wms_orders WHERE order_no = ?"
    assert "SECRET1" not in str(harness.audits)
    assert harness.run_calls == 0


async def test_g8_audit_failure_fails_closed(monkeypatch):
    harness = Harness(monkeypatch, make_datasource(), OK_RESULT, audit_fails=True)
    result = await safe_db.safe_readonly_query(1, 7, GOOD_SQL)
    assert result["ok"] is False and result["guardrail_code"] == "G8_AUDIT_UNAVAILABLE"
    assert result["rows"] == [] and result["audit_log_id"] is None
    assert harness.run_calls == 1


async def test_g8_sql_with_password_literal_is_not_persisted(monkeypatch):
    harness = Harness(monkeypatch, make_datasource(), OK_RESULT)
    sql = "SELECT order_no FROM wms_orders WHERE token = 'tok-abc-123' LIMIT 3"
    await safe_db.safe_readonly_query(1, 7, sql)
    assert "tok-abc-123" not in str(harness.audits)


@pytest.mark.parametrize(("engine", "sql", "expected"), [
    (
        "postgresql",
        'SELECT o."order_no" AS "Order2" FROM "orders_2026" AS o WHERE o.id = 42 LIMIT 10',
        'SELECT o."order_no" AS "Order2" FROM "orders_2026" AS o WHERE o.id = ? LIMIT ?',
    ),
    ("postgresql", "DROP TABLE orders", "DROP TABLE orders"),
    ("mysql", "DELETE FROM `orders_2026` WHERE id = 1", "DELETE FROM `orders_2026` WHERE id = ?"),
    ("postgresql", "UPDATE orders SET status = 'NEW' WHERE id = 1", "UPDATE orders SET status = ? WHERE id = ?"),
    ("mysql", "SELECT X'AB', B'101', N'demo'", "SELECT ?, ?, ?"),
    ("postgresql", "SELECT E'demo', U&'demo', $$demo$$", "SELECT ?, ?, ?"),
    ("postgresql", "SELECT 'demo'; DELETE FROM orders WHERE id = 1", "SELECT ?; DELETE FROM orders WHERE id = ?"),
])
def test_redact_sql_preserves_identifiers_and_statements(engine, sql, expected):
    assert redact_sql(sql, engine) == expected


def test_redact_sql_fallback_masks_incomplete_sql():
    sql = "DELETE FROM orders_2026 WHERE id = 1.25e+3 AND status = 'private"
    assert redact_sql(sql, "postgresql") == "DELETE FROM orders_2026 WHERE id = ? AND status = ?"


@pytest.mark.parametrize(("engine", "sql", "expected"), [
    ("postgresql", "ALTER USER analyst PASSWORD 'demo'", "ALTER USER analyst PASSWORD ?"),
    ("postgresql", "EXPLAIN SELECT order_no FROM orders WHERE id = 1", "EXPLAIN SELECT order_no FROM orders WHERE id = ?"),
    ("mysql", 'CALL lookup_order("demo", 42)', "CALL lookup_order(?, ?)"),
])
def test_redact_sql_fallback_masks_unparsed_command_arguments(engine, sql, expected):
    assert redact_sql(sql, engine) == expected


def test_redact_sql_fallback_masks_before_truncating():
    prefix = 'UPDATE "orders_2026" SET note = $body$' + "x" * 17000 + "$body$ WHERE id = 123"
    suffix = " AND status = 'it''s private'" + " " * 300
    expected = 'UPDATE "orders_2026" SET note = ? WHERE id = ? AND status = ?' + " " * 300
    assert redact_sql(prefix + suffix, "postgresql") == expected[:300]


# ---------------------------------------------------------------- source / columns / duration_ms


async def test_admin_dry_run_source_with_real_execution(monkeypatch):
    harness = Harness(monkeypatch, make_datasource(), OK_RESULT)
    result = await safe_db.safe_readonly_query(1, 7, GOOD_SQL, dry_run=False, source="admin_dry_run")
    assert result["ok"] is True
    assert result["rows"] == [{"order_no": "SO1"}]
    assert result["columns"] == ["order_no"]
    assert audit_field(harness, "source") == "admin_dry_run"


async def test_source_defaults_and_whitelist(monkeypatch):
    harness = Harness(monkeypatch, make_datasource(), OK_RESULT)
    await safe_db.safe_readonly_query(1, 7, GOOD_SQL)
    assert audit_field(harness, "source") == "mcp"
    await safe_db.safe_readonly_query(1, 7, GOOD_SQL + " ", source="evil'; DROP TABLE x;--")
    assert audit_field(harness, "source") == "mcp"
    await safe_db.safe_readonly_query(1, 7, GOOD_SQL, dry_run=True)
    assert audit_field(harness, "source") == "admin_dry_run"


async def test_result_contains_columns_and_duration(monkeypatch):
    Harness(monkeypatch, make_datasource(), OK_RESULT)
    ok = await safe_db.safe_readonly_query(1, 7, GOOD_SQL)
    assert ok["columns"] == ["order_no"]
    assert isinstance(ok["duration_ms"], int) and ok["duration_ms"] >= 0
    blocked = await safe_db.safe_readonly_query(1, 7, "SELECT * FROM wms_orders")
    assert blocked["columns"] == [] and isinstance(blocked["duration_ms"], int)


def test_query_extracts_columns_from_cursor_description(monkeypatch):
    monkeypatch.setattr(safe_db, "_explain", lambda cur, engine, sql: 1)
    query = run_check("SELECT order_no, status FROM wms_orders WHERE order_no = 'SO1' LIMIT 5")
    result = safe_db._query(FakeConn(["order_no", "status"], [{"order_no": "SO1", "status": "NEW"}]), "postgresql", query, False, 50)
    assert result["columns"] == ["order_no", "status"]


def test_mcp_tool_exposes_source_parameter():
    import inspect

    from wms_mcp.server import create_mcp_server

    tool = create_mcp_server(host="127.0.0.1", port=0)._tool_manager.get_tool("safe_readonly_query")
    assert "source" in tool.parameters["properties"]
    assert "source" in inspect.signature(safe_db.safe_readonly_query).parameters


def test_mcp_tool_exposes_and_forwards_scope_context():
    import inspect

    from wms_mcp.server import create_mcp_server

    tool = create_mcp_server(host="127.0.0.1", port=0)._tool_manager.get_tool("safe_readonly_query")
    assert "scope_context" in tool.parameters["properties"]
    assert "scope_context" in inspect.signature(safe_db.safe_readonly_query).parameters
    assert "scope_context" in inspect.signature(tool.fn).parameters


def test_mcp_registers_test_datasource_config_readonly():
    import inspect

    from wms_mcp.server import create_mcp_server

    tool = create_mcp_server(host="127.0.0.1", port=0)._tool_manager.get_tool("test_datasource_config_readonly")
    assert tool is not None
    params = inspect.signature(tool.fn).parameters
    assert {"engine", "dsn_ref", "ctx", "timeout_ms"} <= set(params)


def test_resolve_dsn_reads_env_file_when_os_environ_unset(tmp_path, monkeypatch):
    env_path = tmp_path / ".env"
    env_path.write_text(
        "\n".join([
            "# comment line",
            "",
            "export WMS_FILE_ONLY_DSN='postgresql://ro:file-secret@127.0.0.1:5432/wms_demo'",
            'WMS_OTHER="mysql://u:p@127.0.0.1:3306/demo"',
        ]) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("wms_mcp.guardrails._find_env_file", lambda: str(env_path))
    monkeypatch.delenv("WMS_FILE_ONLY_DSN", raising=False)
    assert resolve_dsn("env:WMS_FILE_ONLY_DSN", "postgresql") == (
        "postgresql://ro:file-secret@127.0.0.1:5432/wms_demo"
    )


def test_resolve_dsn_prefers_os_environ_over_env_file(tmp_path, monkeypatch):
    env_path = tmp_path / ".env"
    env_path.write_text(
        'WMS_PREF_DSN="postgresql://file:pw@127.0.0.1:5432/from_file"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr("wms_mcp.guardrails._find_env_file", lambda: str(env_path))
    monkeypatch.setenv("WMS_PREF_DSN", "postgresql://env:pw@127.0.0.1:5432/from_env")
    assert resolve_dsn("env:WMS_PREF_DSN", "postgresql") == (
        "postgresql://env:pw@127.0.0.1:5432/from_env"
    )


async def test_test_datasource_config_readonly_ok_and_closes_pool(monkeypatch):
    created: list[safe_db.DatasourcePool] = []
    real_init = safe_db.DatasourcePool.__init__

    def tracking_init(self, engine, dsn, max_connections, timeout_ms, **kwargs):
        real_init(self, engine, dsn, max_connections, timeout_ms, **kwargs)
        created.append(self)

    monkeypatch.setattr(safe_db.DatasourcePool, "__init__", tracking_init)
    monkeypatch.setattr(safe_db.DatasourcePool, "_connect", lambda self: FakeConn())
    monkeypatch.setattr(safe_db, "_configure_session", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        safe_db, "_probe",
        lambda conn, engine: {"ok": True, "readonly_verified": True, "table_count": 5, "warnings": []},
    )
    result = await safe_db.test_datasource_config_readonly("postgresql", PG_DSN, timeout_ms=100)
    assert result["ok"] is True
    assert result["readonly_verified"] is True
    assert result["table_count"] == 5
    assert result["warnings"] == []
    assert isinstance(result["duration_ms"], int) and result["duration_ms"] >= 0
    assert len(created) == 1
    assert created[0].timeout_ms == 500  # 下限夹紧
    assert created[0].idle == []  # finally close 已清空


async def test_test_datasource_config_readonly_clamps_timeout_and_rejects_engine(monkeypatch):
    monkeypatch.setattr(safe_db.DatasourcePool, "_connect", lambda self: FakeConn())
    monkeypatch.setattr(safe_db, "_configure_session", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        safe_db, "_probe",
        lambda conn, engine: {"ok": True, "readonly_verified": True, "table_count": 1, "warnings": []},
    )
    captured = {}

    real_pool = safe_db.DatasourcePool

    def capture_pool(engine, dsn, max_connections, timeout_ms):
        captured["timeout_ms"] = timeout_ms
        return real_pool(engine, dsn, max_connections, timeout_ms)

    monkeypatch.setattr(safe_db, "DatasourcePool", capture_pool)
    ok = await safe_db.test_datasource_config_readonly("mysql", "mysql://u:p@127.0.0.1:3306/demo", timeout_ms=99999)
    assert ok["ok"] is True and captured["timeout_ms"] == 10_000
    bad = await safe_db.test_datasource_config_readonly("sqlite", "sqlite:///tmp.db")
    assert bad["ok"] is False and bad["guardrail_code"] == "G1_INVALID_DSN"


async def test_test_datasource_config_readonly_failure_and_redaction(monkeypatch):
    secret_dsn = "postgresql://readonly:pw-secret@127.0.0.1:5432/wms_demo"

    def boom(self):
        raise RuntimeError(f"connect failed using {secret_dsn}")

    monkeypatch.setattr(safe_db.DatasourcePool, "_connect", boom)
    failed = await safe_db.test_datasource_config_readonly("postgresql", secret_dsn)
    assert failed["ok"] is False
    assert failed["guardrail_code"] == "G7_PROBE_FAILED"
    assert "pw-secret" not in str(failed)
    assert failed["readonly_verified"] is False and failed["table_count"] == 0

    invalid = await safe_db.test_datasource_config_readonly("postgresql", "not-a-dsn")
    assert invalid["ok"] is False and invalid["guardrail_code"] == "G1_INVALID_DSN"


SCOPE_RULES = {
    "tenant_cols": ["accountKey"],
    "warehouse_cols": ["warehouseId", "stockWarehouseId"],
    "seller_cols": ["merchantKey"],
}
SCOPE_COLUMNS = {"scope_demo": ["account_key", "warehouse_id", "stockwarehouseid", "merchant_key"]}
SCOPE_CONTEXT = {"tenant" + "_id": 7, "warehouse_ids": [11, 12], "seller_ids": ["demo"]}


@pytest.mark.parametrize("name", ["warehouseId", "warehouse_id", "warehouseid", " Warehouse ID "])
def test_normalize_col_name(name):
    assert normalize_col_name(name) == "warehouseid"
    assert normalize_col_name("stockWarehouseId") == normalize_col_name("stock_warehouse_id")


@pytest.mark.parametrize(("perspective", "predicate", "allowed"), [
    ("all", "d.account_key = 7", True),
    ("all", "d.account_key IN (7)", True),
    ("all", "d.account_key = 8", False),
    ("warehouse", "d.account_key = 7 AND d.warehouse_id IN (11, 12)", True),
    ("warehouse", "d.account_key = 7 AND 11 = d.stockwarehouseid", True),
    ("warehouse", "d.account_key = 7 AND d.warehouse_id IN (11, 13)", False),
    ("warehouse", "d.account_key = 7 AND (d.warehouse_id = 11 OR d.warehouse_id = 12)", True),
    ("warehouse", "d.account_key = 7 AND (d.warehouse_id = 11 OR d.merchant_key = 'demo')", False),
    ("warehouse", "d.account_key = 7 AND d.warehouse_id NOT IN (11)", False),
    ("warehouse", "d.account_key = 7 AND d.warehouse_id IN (SELECT 11)", False),
    ("seller", "d.account_key = 7 AND d.merchant_key = 'demo'", True),
    ("seller", "d.account_key = 7 AND d.warehouse_id = 11", False),
])
def test_scope_predicates(perspective, predicate, allowed):
    sql = f"SELECT d.account_key FROM scope_demo d WHERE {predicate} LIMIT 1"
    context = {**SCOPE_CONTEXT, "scope_type": perspective}
    if allowed:
        validate_scope_guardrail(sql, SCOPE_COLUMNS, SCOPE_RULES, context)
    else:
        with pytest.raises(GuardrailError, match="WHERE"):
            validate_scope_guardrail(sql, SCOPE_COLUMNS, SCOPE_RULES, context)


def test_seller_cannot_query_table_without_seller_column():
    with pytest.raises(GuardrailError, match="卖家视角禁止查询无卖家隔离列的纯仓管表"):
        validate_scope_guardrail(
            "SELECT account_key FROM scope_demo WHERE account_key = 7",
            {"scope_demo": ["account_key", "warehouse_id"]}, SCOPE_RULES,
            {**SCOPE_CONTEXT, "scope_type": "seller"},
        )


def test_scope_checks_each_join_source():
    sql = (
        "SELECT a.account_key FROM scope_demo a JOIN scope_demo b ON a.warehouse_id = b.warehouse_id "
        "WHERE a.account_key = 7"
    )
    context = {**SCOPE_CONTEXT, "scope_type": "all"}
    with pytest.raises(GuardrailError, match="WHERE"):
        validate_scope_guardrail(sql, SCOPE_COLUMNS, SCOPE_RULES, context)
    validate_scope_guardrail(sql + " AND b.account_key = 7", SCOPE_COLUMNS, SCOPE_RULES, context)


@pytest.mark.parametrize(("predicate", "allowed"), [
    ("account_key = 't-east'", True),
    ("account_key IN ('t-east', 't-west', 't-legacy')", True),
    ("account_key = 't-west' OR account_key = 't-legacy'", True),
    ("account_key IN ('t-east', 't-outside')", False),
    ("account_key = 't-outside'", False),
    ("account_key = 't-east' OR warehouse_id = 11", False),
    ("account_key IN (SELECT 't-east')", False),
    ("warehouse_id = 11", False),
])
def test_multi_tenant_scope_merges_legacy_id(predicate, allowed):
    sql = f"SELECT warehouse_id FROM scope_demo WHERE {predicate} LIMIT 1"
    context = {"scope_type": "all", "tenant_ids": ["t-east", "t-west"], "tenant_id": "t-legacy"}
    if allowed:
        validate_scope_guardrail(sql, SCOPE_COLUMNS, SCOPE_RULES, context)
    else:
        with pytest.raises(GuardrailError, match="WHERE"):
            validate_scope_guardrail(sql, SCOPE_COLUMNS, SCOPE_RULES, context)


@pytest.mark.parametrize(("scope_type", "ids_key", "ids", "predicate"), [
    ("warehouse", "warehouse_ids", ["11"], "warehouse_id = 11"),
    ("seller", "seller_ids", ["demo"], "merchant_key = 'demo'"),
])
def test_warehouse_and_seller_cannot_use_an_empty_scope(scope_type, ids_key, ids, predicate):
    sql = f"SELECT account_key FROM scope_demo WHERE {predicate} LIMIT 1"
    context = {"scope_type": scope_type, "tenant_ids": [], ids_key: ids}
    validate_scope_guardrail(sql, SCOPE_COLUMNS, SCOPE_RULES, context)
    with pytest.raises(GuardrailError, match="授权范围不能为空"):
        validate_scope_guardrail(sql, {}, SCOPE_RULES, {**context, ids_key: []})


@pytest.mark.parametrize("invalid_ids", ["t-east", [None], [""], [True]])
def test_invalid_tenant_ids_do_not_unlock_global_scope(invalid_ids):
    with pytest.raises(GuardrailError, match="租户授权范围"):
        validate_scope_guardrail(
            "SELECT warehouse_id FROM scope_demo WHERE warehouse_id = 11", SCOPE_COLUMNS, SCOPE_RULES,
            {"scope_type": "all", "tenant_ids": invalid_ids},
        )


def test_multi_tenant_scope_requires_a_configured_tenant_column():
    with pytest.raises(GuardrailError, match="租户隔离列"):
        validate_scope_guardrail(
            "SELECT warehouse_id FROM scope_demo WHERE warehouse_id = 11",
            {"scope_demo": ["warehouse_id"]}, SCOPE_RULES, {"scope_type": "all", "tenant_ids": ["t-east"]},
        )


@pytest.mark.parametrize("engine", ["mysql", "postgresql"])
async def test_scope_columns_cache_for_query_and_dry_run(monkeypatch, engine):
    dsn = PG_DSN if engine == "postgresql" else "mysql://reader@db.example.test/demo"
    source = make_datasource(engine=engine, dsn_ref=dsn, sharding_rules={"scope_rules": SCOPE_RULES})
    harness = Harness(monkeypatch, source)
    metadata_reads = []
    executions = []
    now = [100.0]
    monkeypatch.setattr(safe_db, "monotonic", lambda: now[0])

    class ColumnCursor(FakeCursor):
        def execute(self, sql, params=None):
            assert "information_schema.columns" in sql
            metadata_reads.append(params)

    conn = FakeConn()
    conn.cursor = lambda: ColumnCursor([], [{"column_name": name} for name in SCOPE_COLUMNS["scope_demo"]])

    async def run(source, operation):
        return operation(conn)

    def query(conn, engine, checked, dry_run, max_rows):
        executions.append(dry_run)
        return dict(OK_RESULT)

    monkeypatch.setattr(safe_db, "_run", run)
    monkeypatch.setattr(safe_db, "_query", query)
    sql = "SELECT account_key FROM scope_demo WHERE account_key = 7 LIMIT 1"
    context = {**SCOPE_CONTEXT, "scope_type": "all"}
    assert (await safe_db.safe_readonly_query(1, 7, sql))["ok"]
    global_context = {"scope_type": "all", "tenant_ids": []}
    global_sql = "SELECT account_key FROM scope_demo WHERE warehouse_id = 11 LIMIT 1"
    assert (await safe_db.safe_readonly_query(1, 7, global_sql, scope_context=global_context))["ok"]
    assert not metadata_reads
    assert (await safe_db.safe_readonly_query(1, 7, sql, scope_context=context))["ok"]
    now[0] += 599
    assert (await safe_db.safe_readonly_query(1, 7, sql, dry_run=True, scope_context=context))["ok"]
    blocked = await safe_db.safe_readonly_query(1, 7, sql, scope_context={**context, "scope_type": "seller"})
    assert blocked["guardrail_code"] == "G2_SCOPE_REQUIRED"
    assert audit_field(harness, "decision") == "blocked"
    assert len(metadata_reads) == 1
    assert executions == [False, False, False, True]
    now[0] += 1
    assert (await safe_db.safe_readonly_query(1, 7, sql, scope_context=context))["ok"]
    assert len(metadata_reads) == 2


def test_mcp_tool_exposes_table_pattern_parameter():
    import inspect

    from wms_mcp.server import create_mcp_server

    tool = create_mcp_server(host="127.0.0.1", port=0)._tool_manager.get_tool("inspect_datasource_schema")
    assert tool is not None
    assert "table_pattern" in tool.parameters["properties"]
    assert "table_pattern" in inspect.signature(safe_db.inspect_datasource_schema).parameters
    assert "table_pattern" in inspect.signature(tool.fn).parameters


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("table_pattern", "expected_mode", "expected_like"),
    [
        (None, "table_catalog", None),
        ("   ", "table_catalog", None),
        ("tb_task_order", "pattern_columns", "%tb_task_order%"),
        ("tb_task_order%", "pattern_columns", "tb_task_order%"),
    ],
)
async def test_inspect_datasource_schema_table_pattern_and_tables_summary(
    monkeypatch, table_pattern, expected_mode, expected_like
):
    source = make_datasource(engine="mysql")
    monkeypatch.setattr(safe_db, "_lookup", lambda *_a: asyncio.sleep(0, result=source))
    recorded: list[tuple[str, Any]] = []

    table_rows = [
        {"table_schema": "wms_db", "table_name": f"tb_task_order{i}", "table_comment": "任务单"}
        for i in range(60)
    ]
    table_rows.append({"table_schema": "wms_db", "table_name": "users", "table_comment": "用户"})

    col_rows = [
        {"table_schema": "wms_db", "table_name": "tb_task_order0", "column_name": "id", "data_type": "bigint"},
        {"table_schema": "wms_db", "table_name": "tb_task_order0", "column_name": "order_no", "data_type": "varchar"},
    ]

    class SchemaCursor:
        def __init__(self):
            self._last_sql = ""

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=None):
            self._last_sql = sql
            recorded.append((sql, params))

        def fetchall(self):
            if "information_schema.tables" in self._last_sql:
                return table_rows
            return col_rows

    class SchemaConn:
        def cursor(self):
            return SchemaCursor()

    async def fake_run(_source, operation):
        return operation(SchemaConn())

    monkeypatch.setattr(safe_db, "_run", fake_run)

    res = await safe_db.inspect_datasource_schema(1, 7, table_pattern=table_pattern)
    assert res["ok"] is True
    assert res["mode"] == expected_mode
    if expected_mode == "table_catalog":
        assert res["columns"] == []
        assert res["table_count"] == 1
        assert res["tables"] == ["tb_task_order"]
        assert res["table_groups"][0]["shard_count"] == 60
        assert res["table_groups"][0]["shard_pattern_candidate"] == "tb_task_order*"
        assert res["catalog_truncated"] is False
    else:
        assert any("AND table_name LIKE %s" in sql and params == (expected_like,) for sql, params in recorded)
        assert res["sampled_tables"] == ["tb_task_order0"]
        assert len(res["columns"]) == 2
        assert res["columns_truncated"] is False


@pytest.mark.asyncio
async def test_inspect_datasource_schema_full_mode_and_exact_hit(monkeypatch):
    source = make_datasource(engine="postgresql")
    monkeypatch.setattr(safe_db, "_lookup", lambda *_a: asyncio.sleep(0, result=source))

    table_rows = [
        {"table_schema": "public", "table_name": "tb_logistics", "table_comment": ""},
        {"table_schema": "public", "table_name": "tb_logistics2", "table_comment": ""},
        {"table_schema": "public", "table_name": "tb_order0", "table_comment": ""},
        {"table_schema": "public", "table_name": "tb_order1", "table_comment": ""},
        {"table_schema": "public", "table_name": "tb_order2", "table_comment": ""},
    ]
    col_rows = [
        {"table_schema": "public", "table_name": "tb_logistics2", "column_name": "id", "data_type": "bigint"},
    ]

    class SchemaCursor:
        def __init__(self):
            self._last_sql = ""

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=None):
            self._last_sql = sql

        def fetchall(self):
            if "information_schema.tables" in self._last_sql:
                return table_rows
            return col_rows

    class SchemaConn:
        def cursor(self):
            return SchemaCursor()

    monkeypatch.setattr(safe_db, "_run", lambda _s, op: asyncio.sleep(0, result=op(SchemaConn())))

    full_res = await safe_db.inspect_datasource_schema(1, 7)
    assert full_res["ok"] is True
    assert full_res["mode"] == "full"
    # tb_logistics 与 tb_logistics2 仅 2 张，不折叠；tb_order0..2 有 3 张，折叠为 tb_order
    logical_names = [g["logical_table"] for g in full_res["table_groups"]]
    assert "tb_logistics" in logical_names
    assert "tb_logistics2" in logical_names
    assert "tb_order" in logical_names

    exact_res = await safe_db.inspect_datasource_schema(1, 7, table_pattern="tb_logistics2")
    assert exact_res["ok"] is True
    assert exact_res["mode"] == "pattern_columns"
    assert exact_res["sampled_tables"] == ["tb_logistics2"]


@pytest.mark.asyncio
async def test_export_datasource_catalog_pagination_and_mcp_tool(monkeypatch):
    from wms_mcp.server import create_mcp_server

    tool = create_mcp_server(host="127.0.0.1", port=0)._tool_manager.get_tool("export_datasource_catalog")
    assert tool is not None

    source = make_datasource(engine="mysql")
    monkeypatch.setattr(safe_db, "_lookup", lambda *_a: asyncio.sleep(0, result=source))

    table_rows = [
        {"table_schema": "wms_db", "table_name": f"tb_item_{chr(97 + i)}", "table_comment": f"表{i}"}
        for i in range(24)
    ]
    table_rows.extend(
        {"table_schema": "wms_db", "table_name": f"tb_shard_{i}", "table_comment": "分表"}
        for i in range(3)
    )
    batch_sizes: list[int] = []

    class CatalogCursor:
        def __init__(self):
            self._last_sql = ""
            self._last_params: tuple[Any, ...] = ()

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=None):
            self._last_sql = sql
            self._last_params = tuple(params or ())
            if "information_schema.columns" in sql:
                batch_sizes.append(len(self._last_params) - 1)

        def fetchall(self):
            if "information_schema.tables" in self._last_sql:
                return table_rows
            return [
                {
                    "table_schema": self._last_params[0],
                    "table_name": tname,
                    "column_name": f"col_{c}",
                    "data_type": "varchar",
                    "column_comment": f"注释{c}",
                }
                for tname in self._last_params[1:]
                for c in range(45)
            ]

    class CatalogConn:
        def cursor(self):
            return CatalogCursor()

    monkeypatch.setattr(safe_db, "_run", lambda _s, op: asyncio.sleep(0, result=op(CatalogConn())))

    page1 = await safe_db.export_datasource_catalog(1, 7, cursor=0, page_size=22)
    assert page1["ok"] is True
    assert page1["total_logical_tables"] == 25
    assert page1["total_physical_tables"] == 27
    assert page1["has_more"] is True
    assert page1["next_cursor"] == 22
    assert len(page1["items"]) == 22
    assert len(page1["items"][0]["columns_summary"]) == 45
    assert batch_sizes == [20, 2]

    page2 = await safe_db.export_datasource_catalog(1, 7, cursor=22, page_size=22)
    assert page2["ok"] is True
    assert page2["has_more"] is False
    assert page2["next_cursor"] is None
    assert len(page2["items"]) == 3
    shard_group = page2["items"][-1]
    assert shard_group["logical_table"] == "tb_shard"
    assert shard_group["shard_count"] == 3
    assert shard_group["sample_table"] == "tb_shard_0"


@pytest.mark.asyncio
async def test_export_datasource_catalog_50_cols_no_truncation_keeps_comment_and_filters_credentials(monkeypatch):
    source = make_datasource(engine="mysql")
    monkeypatch.setattr(safe_db, "_lookup", lambda *_a: asyncio.sleep(0, result=source))
    table_rows = [{"table_schema": "wms_db", "table_name": "tb_orders", "table_comment": "订单表"}]
    col_rows = [
        {
            "table_schema": "wms_db",
            "table_name": "tb_orders",
            "column_name": f"biz_col_{i:02d}",
            "data_type": "varchar",
            "column_comment": f"业务列注释_{i:02d}",
        }
        for i in range(50)
    ]
    for cred in ("appKey", "appSecret", "mes_token", "videoFtp", "phone"):
        col_rows.append(
            {
                "table_schema": "wms_db",
                "table_name": "tb_orders",
                "column_name": cred,
                "data_type": "varchar",
                "column_comment": "敏感列",
            }
        )

    class CatalogCursor:
        def __init__(self):
            self._last_sql = ""

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=None):
            self._last_sql = sql

        def fetchall(self):
            return table_rows if "information_schema.tables" in self._last_sql else col_rows

    class CatalogConn:
        def cursor(self):
            return CatalogCursor()

    monkeypatch.setattr(safe_db, "_run", lambda _s, op: asyncio.sleep(0, result=op(CatalogConn())))

    res = await safe_db.export_datasource_catalog(1, 7)
    assert res["ok"] is True
    summary = res["items"][0]["columns_summary"]
    assert len(summary) == 50
    exported_names = {c["name"] for c in summary}
    assert {"appKey", "appSecret", "mes_token", "videoFtp", "phone"}.isdisjoint(exported_names)
    assert summary[0] == {"name": "biz_col_00", "type": "varchar", "comment": "业务列注释_00"}
    assert summary[49] == {"name": "biz_col_49", "type": "varchar", "comment": "业务列注释_49"}


def test_group_physical_tables_folds_base_table_with_numbered_shards():
    rows = [{"table_schema": "wms_db", "table_name": "tb_task_order", "table_comment": "订单主表"}]
    rows.extend(
        {"table_schema": "wms_db", "table_name": f"tb_task_order{i}", "table_comment": ""}
        for i in range(10)
    )
    rows.extend(
        [
            {"table_schema": "wms_db", "table_name": "tb_logistics", "table_comment": ""},
            {"table_schema": "wms_db", "table_name": "tb_logistics1", "table_comment": ""},
            {"table_schema": "wms_db", "table_name": "tb_logistics2", "table_comment": ""},
        ]
    )

    groups = safe_db._group_physical_tables(rows)
    by_name = {g["logical_table"]: g for g in groups}

    assert "tb_task_order" in by_name
    assert by_name["tb_task_order"]["shard_count"] == 11
    assert by_name["tb_task_order"]["sample_table"] == "tb_task_order0"
    assert by_name["tb_task_order"]["shard_pattern_candidate"] == "tb_task_order*"

    assert "tb_logistics" in by_name
    assert "tb_logistics1" in by_name
    assert "tb_logistics2" in by_name
    assert by_name["tb_logistics"]["shard_count"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("pattern", ["tb_task_order%", "tb_task_order"])
async def test_inspect_datasource_schema_keeps_shard_group_and_samples_nonempty_shard(monkeypatch, pattern):
    """通配符 tb_task_order% 与精确传母表 tb_task_order 均不丢弃分表组，且采样非空分表。"""
    source = make_datasource(engine="mysql")
    monkeypatch.setattr(safe_db, "_lookup", lambda *_a: asyncio.sleep(0, result=source))

    table_rows = [{"table_schema": "wms_db", "table_name": "tb_task_order", "table_comment": "空模板"}]
    table_rows.extend(
        {"table_schema": "wms_db", "table_name": f"tb_task_order{i}", "table_comment": ""}
        for i in range(10)
    )
    col_rows = [
        {"table_schema": "wms_db", "table_name": "tb_task_order0", "column_name": "id", "data_type": "bigint"},
        {"table_schema": "wms_db", "table_name": "tb_task_order0", "column_name": "order_no", "data_type": "varchar"},
    ]

    class SchemaCursor:
        def __init__(self):
            self._last_sql = ""

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=None):
            self._last_sql = sql

        def fetchall(self):
            return table_rows if "information_schema.tables" in self._last_sql else col_rows

    class SchemaConn:
        def cursor(self):
            return SchemaCursor()

    monkeypatch.setattr(safe_db, "_run", lambda _s, op: asyncio.sleep(0, result=op(SchemaConn())))

    res = await safe_db.inspect_datasource_schema(1, 7, table_pattern=pattern)
    assert res["ok"] is True
    assert res["mode"] == "pattern_columns"
    assert res["sampled_tables"] == ["tb_task_order0"]
    assert res["table_groups"][0]["logical_table"] == "tb_task_order"
    assert res["table_groups"][0]["shard_count"] == 11
    assert res["table_groups"][0]["sample_table"] == "tb_task_order0"


@pytest.mark.parametrize(
    ("base", "sep", "indices", "has_template", "expected_type", "hint_tokens"),
    [
        ("tb_waybill", "", range(1, 13), True, "monthly_1_12", ("月份1~12", "tb_waybill<月份1~12>", "空模板")),
        ("tb_waybill", "_", range(1, 13), False, "monthly_1_12", ("月份1~12", "tb_waybill_<月份1~12>")),
        ("tb_order_log", "_", range(0, 12), True, "monthly_0_11", ("0~11", "缺少后缀 12", "空模板")),
        ("tb_supplier_item", "", range(0, 10), True, "supplier_mod_10", ("supplier_id % 10", "空模板")),
        ("tb_task_order", "", range(0, 100), True, "supplier_mod_100", ("supplier_id % 100", "空模板")),
    ],
)
def test_group_physical_tables_shard_types_and_hints(base, sep, indices, has_template, expected_type, hint_tokens):
    rows = []
    if has_template:
        rows.append({"table_schema": "wms_db", "table_name": base, "table_comment": "母表"})
    rows.extend(
        {"table_schema": "wms_db", "table_name": f"{base}{sep}{i}", "table_comment": ""}
        for i in indices
    )
    groups = safe_db._group_physical_tables(rows)
    assert len(groups) == 1
    group = groups[0]
    assert group["logical_table"] == base
    assert group["shard_type"] == expected_type
    assert group["missing_shards"] == []
    for token in hint_tokens:
        assert token in group["shard_rule_hint"]


@pytest.mark.asyncio
async def test_g4_physical_table_missing_template_and_cte_allowed(monkeypatch):
    """缺表拦截 G4_SHARD_TABLE_NOT_FOUND、空模板母表拦截 G4_TEMPLATE_TABLE_FORBIDDEN、CTE 虚拟表放行。"""
    source = make_datasource(engine="mysql", dsn_ref="mysql://u:p@127.0.0.1:3306/wms_db")
    harness = Harness(monkeypatch, source)

    table_rows = [{"table_schema": "wms_db", "table_name": "tb_order_log", "table_comment": "母表"}]
    table_rows.extend(
        {"table_schema": "wms_db", "table_name": f"tb_order_log_{i}", "table_comment": ""}
        for i in range(12)
    )

    class PhysicalCursor(FakeCursor):
        def execute(self, sql, params=None):
            self.last_sql = sql

        def fetchall(self):
            if "information_schema.tables" in self.last_sql:
                return table_rows
            return []

    class PhysicalConn(FakeConn):
        def cursor(self, *args, **kwargs):
            return PhysicalCursor([], [])

    async def fake_run(_source, operation):
        harness.run_calls += 1
        return operation(PhysicalConn())

    monkeypatch.setattr(safe_db, "_run", fake_run)
    monkeypatch.setattr(safe_db, "_query", lambda *_a, **_kw: dict(OK_RESULT))

    missing = await safe_db.safe_readonly_query(
        1, 7, "SELECT order_no FROM tb_order_log_12 WHERE order_no = 'SO1' LIMIT 10",
    )
    assert missing["ok"] is False
    assert missing["guardrail_code"] == "G4_SHARD_TABLE_NOT_FOUND"
    assert "tb_order_log_0 ~ tb_order_log_11" in missing["reason"]

    template = await safe_db.safe_readonly_query(
        1, 7, "SELECT order_no FROM tb_order_log WHERE order_no = 'SO1' LIMIT 10",
    )
    assert template["ok"] is False
    assert template["guardrail_code"] == "G4_TEMPLATE_TABLE_FORBIDDEN"
    assert "tb_order_log_0" in template["reason"]

    cte_ok = await safe_db.safe_readonly_query(
        1,
        7,
        "WITH cte_orders AS (SELECT order_no FROM tb_order_log_0 WHERE order_no = 'SO1') "
        "SELECT order_no FROM cte_orders WHERE order_no = 'SO1' LIMIT 10",
    )
    assert cte_ok["ok"] is True


@pytest.mark.parametrize(
    ("exc_cls", "code", "msg", "expected_guardrail", "expected_hint"),
    [
        (pymysql.err.OperationalError, 1054, "Unknown column 'bad_col' in 'field list'", "G5_QUERY_FAILED", "列名"),
        (pymysql.err.ProgrammingError, 1054, "Unknown column 'bad_col' in 'field list'", "G5_QUERY_FAILED", "列名"),
        (pymysql.err.ProgrammingError, 1146, "Table 'wms.missing_tbl' doesn't exist", "G5_QUERY_FAILED", None),
        (pymysql.err.ProgrammingError, 1064, "You have an error in your SQL syntax", "G5_QUERY_FAILED", None),
        (pymysql.err.OperationalError, 2003, "Can't connect to MySQL server", "G1_CONNECTION_FAILED", None),
        (pymysql.err.OperationalError, 1045, "Access denied for user", "G1_CONNECTION_FAILED", None),
        (pymysql.err.OperationalError, 3024, "Query execution was interrupted, maximum statement execution time exceeded", "G5_QUERY_TIMEOUT", None),
        (pymysql.err.OperationalError, 1317, "Query execution was interrupted", "G5_QUERY_TIMEOUT", None),
    ],
)
async def test_mysql_exception_mapping(
    monkeypatch,
    exc_cls,
    code,
    msg,
    expected_guardrail,
    expected_hint,
):
    """验证 MySQL 常见错误码（1054/1146/1064/2003/1045/3024/1317）准确映射到对应护栏码。"""
    ds = make_datasource(engine="mysql", dsn_ref="mysql+pymysql://readonly:pw@127.0.0.1:3306/wms_demo")
    harness = Harness(monkeypatch, ds)
    harness.run_error = exc_cls(code, msg)

    res = await safe_db.safe_readonly_query(1, 7, "SELECT id FROM wms_orders WHERE id = 1 LIMIT 10")

    assert res["ok"] is False
    assert res["guardrail_code"] == expected_guardrail
    if expected_hint:
        assert expected_hint in res["reason"]


def test_normalize_table_name_strips_prefix_and_case():
    assert safe_db._normalize_table_name("  TB_WAREHOUSE  ") == "warehouse"
    assert safe_db._normalize_table_name("t_Warehouse") == "warehouse"
    assert safe_db._normalize_table_name("warehouse") == "warehouse"
    assert safe_db._normalize_table_name("tb_warehouse_area") == "warehouse_area"


def _warehouse_like_tables(main_table: str = "tb_warehouse") -> list[dict[str, str]]:
    names = [
        "tb_aaa_warehouse",
        "tb_baseconfig_warehouse",
        "tb_bbb_warehouse",
        "tb_ccc_warehouse",
        "tb_ddd_warehouse",
        "tb_eee_warehouse",
        "tb_fff_warehouse",
        main_table,
        "tb_warehouse_area",
    ]
    return [{"table_schema": "wms_db", "table_name": name, "table_comment": ""} for name in names]


def _install_schema_fakes(monkeypatch, table_rows: list[dict[str, Any]], columns_by_table: dict[str, list[dict[str, Any]]]):
    source = make_datasource(engine="mysql")
    monkeypatch.setattr(safe_db, "_lookup", lambda *_a: asyncio.sleep(0, result=source))

    class SchemaCursor:
        def __init__(self):
            self._last_sql = ""
            self._last_params: tuple[Any, ...] = ()

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=None):
            self._last_sql = sql
            self._last_params = tuple(params or ())

        def fetchall(self):
            if "information_schema.tables" in self._last_sql:
                return table_rows
            sampled = [str(name) for name in self._last_params]
            rows: list[dict[str, Any]] = []
            for name in sampled:
                rows.extend(columns_by_table.get(name, []))
            return rows

    class SchemaConn:
        def cursor(self):
            return SchemaCursor()

    monkeypatch.setattr(safe_db, "_run", lambda _s, op: asyncio.sleep(0, result=op(SchemaConn())))


def _warehouse_columns(table_rows: list[dict[str, str]]) -> dict[str, list[dict[str, Any]]]:
    return {
        row["table_name"]: [
            {
                "table_schema": "wms_db",
                "table_name": row["table_name"],
                "column_name": "id",
                "data_type": "bigint",
            },
            {
                "table_schema": "wms_db",
                "table_name": row["table_name"],
                "column_name": "warehouse_code",
                "data_type": "varchar",
            },
        ]
        for row in table_rows
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("table_pattern", "main_table"),
    [
        ("warehouse", "tb_warehouse"),
        ("WAREHOUSE", "tb_warehouse"),
        ("warehouse", "TB_WAREHOUSE"),
        ("TB_WAREHOUSE", "WAREHOUSE"),
    ],
)
async def test_inspect_datasource_schema_ranks_short_main_table_into_sample(
    monkeypatch, table_pattern, main_table
):
    """含 warehouse 的表超过采样上限时，短主表须排首位并返回其列。"""
    table_rows = _warehouse_like_tables(main_table)
    _install_schema_fakes(monkeypatch, table_rows, _warehouse_columns(table_rows))

    res = await safe_db.inspect_datasource_schema(1, 7, table_pattern=table_pattern)
    assert res["ok"] is True
    assert res["mode"] == "pattern_columns"
    assert res["table_count"] >= 8
    logical_names = [g["logical_table"] for g in res["table_groups"]]
    assert logical_names[0] == main_table
    assert main_table in res["sampled_tables"][:6]
    assert res["sampled_tables"][0] == main_table
    sampled_columns = [c for c in res["columns"] if c["table_name"] == main_table]
    assert {c["column_name"] for c in sampled_columns} == {"id", "warehouse_code"}
    # 短主表须排在更长的附属配置表之前
    assert logical_names.index(main_table) < logical_names.index("tb_baseconfig_warehouse")
    assert logical_names.index(main_table) < logical_names.index("tb_warehouse_area")


@pytest.mark.asyncio
async def test_inspect_datasource_schema_mixed_case_exact_tb_warehouse(monkeypatch):
    """大小写混合的 TB_WAREHOUSE 仍能精确命中 tb_warehouse 并返回其列。"""
    table_rows = _warehouse_like_tables("tb_warehouse")
    _install_schema_fakes(monkeypatch, table_rows, _warehouse_columns(table_rows))

    res = await safe_db.inspect_datasource_schema(1, 7, table_pattern="TB_WAREHOUSE")
    assert res["ok"] is True
    assert res["sampled_tables"] == ["tb_warehouse"]
    sampled_columns = [c for c in res["columns"] if c["table_name"] == "tb_warehouse"]
    assert {c["column_name"] for c in sampled_columns} == {"id", "warehouse_code"}


