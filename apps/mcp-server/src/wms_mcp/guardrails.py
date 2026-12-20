"""Static SQL checks, datasource references and execution-plan limits."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Any, Iterable
from urllib.parse import urlsplit

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.normalize_identifiers import normalize_identifiers
from sqlglot.optimizer.scope import traverse_scope
from sqlglot.optimizer.simplify import simplify

from wms_mcp.config import _find_env_file, settings

ENV_REF = re.compile(r"env:([A-Za-z_][A-Za-z0-9_]*)\Z")
DIALECTS = {"postgresql": "postgres", "mysql": "mysql"}
# 凭证类列：任何位置引用都直接拒绝，不走投影脱敏。
CREDENTIAL_SENSITIVE_COLUMNS = frozenset({
    "password", "password_hash", "passwd", "pwd", "secret", "token", "api_key", "apikey",
    "appkey", "appsecret", "accesskey", "secretkey", "privatekey", "credential", "dsn_ref",
    "ftp", "videoftp", "mes_token",
})
CREDENTIAL_ROOTS = frozenset({
    "password", "passwd", "pwd", "secret", "token", "apikey", "appkey", "appsecret", "accesskey",
    "secretkey", "privatekey", "credential", "credentials", "ftp", "videoftp", "mestoken",
})
CREDENTIAL_COMPOUNDS = frozenset({
    ("api", "key"), ("private", "key"), ("app", "key"), ("app", "secret"), ("access", "key"),
    ("secret", "key"), ("video", "ftp"), ("mes", "token"), ("ftp", "host"), ("ftp", "user"),
    ("ftp", "pwd"), ("ftp", "password"), ("dsn", "ref"),
})
SENSITIVE_COLUMNS = frozenset({
    "phone", "mobile", "tel", "recipient_name", "customer_name", "address", "id_card",
}) | CREDENTIAL_SENSITIVE_COLUMNS
SENSITIVE_ROOTS = frozenset({
    "phone", "mobile", "tel", "telephone", "address", "email", "idcard", "bankcard", "recipient", "consignee",
}) | CREDENTIAL_ROOTS
SENSITIVE_COMPOUNDS = frozenset({("id", "card"), ("bank", "card")}) | CREDENTIAL_COMPOUNDS
COLUMN_WORD_BOUNDARIES = re.compile(
    r"[_\s\d]+|(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])"
)
PRIVATE_TABLES = frozenset({"workspace_datasources", "db_query_audit_logs", "users", "schema_migrations", "pg_user", "pg_roles"})
SYSTEM_SCHEMAS = frozenset({"pg_catalog", "information_schema", "mysql", "performance_schema", "sys"})
SAFE_FUNCTIONS = frozenset({
    "ABS", "AVG", "CAST", "COALESCE", "COUNT", "DATE", "DATE_TRUNC", "EXTRACT",
    "LENGTH", "LOWER", "MAX", "MIN", "NULLIF", "ROUND", "SUM", "UPPER",
    "CURRENT_DATE", "CURRENT_TIMESTAMP", "CASE", "IF", "BETWEEN", "IN",
    "IFNULL", "NOW", "DATE_SUB", "DATE_ADD", "DATE_FORMAT", "FROM_UNIXTIME",
    "UNIX_TIMESTAMP", "TIMESTAMPDIFF", "DATEDIFF", "SUBSTR", "SUBSTRING",
    "CONCAT", "CONCAT_WS", "TRIM", "LEFT", "RIGHT", "REPLACE", "YEAR", "MONTH",
    "DAY", "TO_CHAR", "TO_DATE", "CURRENT_TIME", "INTERVAL",
    # SQLGlot normalizes date formatting, epoch conversion and date parts.
    "TIME_TO_STR", "TS_OR_DS_TO_TIMESTAMP", "UNIX_TO_TIME", "TS_OR_DS_TO_DATE", "STR_TO_DATE",
})
MYSQL_SAFE_ANONYMOUS_FUNCTIONS = frozenset({"NOW", "UNIX_TIMESTAMP"})
MYSQL_ZERO_ROW_MESSAGES = (
    "no matching row", "impossible where", "impossible having",
    "select tables optimized away", "no tables used",
)
AUDIT_LITERAL_TYPES = (
    exp.Literal, exp.HexString, exp.BitString, exp.ByteString, exp.RawString, exp.National, exp.UnicodeString,
)
AUDIT_COMMENT = r"--[^\r\n]*|/\*.*?(?:\*/|\Z)"
AUDIT_NUMBER = r"(?<![\w$])(?:0[xX][0-9a-fA-F]+|0[bB][01]+|(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)(?![\w$])"
AUDIT_ESCAPED_STRING = r"'(?:''|\\[\s\S]|[^'\\]|\\(?=\Z))*(?:'|\Z)"
AUDIT_FALLBACK_TOKENS = {
    "postgres": re.compile(
        rf"(?P<comment>{AUDIT_COMMENT})"
        r"|(?<![\w$])(?P<dollar>\$(?:[A-Za-z_]\w*)?\$).*?(?:(?P=dollar)|\Z)"
        rf"|(?<![\w$])[eE]{AUDIT_ESCAPED_STRING}"
        r"|(?:(?<![\w$])(?:[nNbBxX]|[uU]&))?'(?:''|[^'])*(?:'|\Z)"
        r'|(?P<identifier>"(?:""|[^"])*(?:"|\Z))'
        rf"|{AUDIT_NUMBER}",
        re.DOTALL,
    ),
    "mysql": re.compile(
        rf"(?P<comment>{AUDIT_COMMENT}|#[^\r\n]*)"
        rf"|(?:(?<![\w$])[nNbBxX])?{AUDIT_ESCAPED_STRING}"
        r'|"(?:""|\\[\s\S]|[^"\\]|\\(?=\Z))*(?:"|\Z)'
        r"|(?P<identifier>`(?:``|[^`])*(?:`|\Z))"
        rf"|{AUDIT_NUMBER}",
        re.DOTALL,
    ),
}


class GuardrailError(Exception):
    def __init__(self, code: str, reason: str, estimated_rows: int | None = None):
        super().__init__(reason)
        self.code = code
        self.estimated_rows = estimated_rows


def _read_env_file_value(variable: str) -> str:
    """从项目 .env 解析指定变量；只读查找，不写入/覆盖 os.environ。"""
    try:
        with open(_find_env_file(), encoding="utf-8") as handle:
            for raw in handle:
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("export "):
                    line = line[7:].lstrip()
                if "=" not in line:
                    continue
                key, _, value = line.partition("=")
                key = key.strip()
                if key != variable:
                    continue
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
                    value = value[1:-1]
                return value
    except OSError:
        pass
    return ""


def resolve_dsn(reference: str, engine: str) -> str:
    match = ENV_REF.fullmatch(reference)
    if match:
        variable = match[1]
        reference = (
            os.getenv(variable)
            or _read_env_file_value(variable)
            or (settings.database_url if variable == "DATABASE_URL" else "")
        )
    try:
        url = urlsplit(reference)
        schemes = {"postgresql", "postgres"} if engine == "postgresql" else {"mysql", "mysql+pymysql"}
        if url.scheme in schemes and url.hostname and url.path.strip("/"):
            _ = url.port
            return reference
    except ValueError:
        pass
    raise GuardrailError("G1_INVALID_DSN", "数据源连接配置无效或环境变量未设置")


@dataclass(frozen=True)
class CheckedQuery:
    sql: str
    audit_sql: str
    sensitive_positions: frozenset[int]


def _parse(sql: str, dialect: str) -> list[exp.Expression]:
    return [node for node in sqlglot.parse(sql, read=dialect) if node is not None]


def normalize_col_name(col: str) -> str:
    return re.sub(r'[_\s]+', '', col.strip()).lower()


_NORMALIZED_CREDENTIAL_COLUMNS = frozenset(normalize_col_name(name) for name in CREDENTIAL_SENSITIVE_COLUMNS)
_NORMALIZED_SENSITIVE_COLUMNS = frozenset(normalize_col_name(name) for name in SENSITIVE_COLUMNS)


def _column_words(name: str) -> list[str]:
    return [word.casefold() for word in COLUMN_WORD_BOUNDARIES.split(name) if word]


def _matches_words(name: str, roots: frozenset[str], compounds: frozenset[tuple[str, str]]) -> bool:
    words = _column_words(name)
    return not roots.isdisjoint(words) or not compounds.isdisjoint(zip(words, words[1:]))


def is_credential_column(name: str) -> bool:
    if normalize_col_name(name) in _NORMALIZED_CREDENTIAL_COLUMNS:
        return True
    return _matches_words(name, CREDENTIAL_ROOTS, CREDENTIAL_COMPOUNDS)


def is_sensitive_column(name: str, extra_sensitive: Iterable[str] = ()) -> bool:
    normalized = normalize_col_name(name)
    if normalized in _NORMALIZED_SENSITIVE_COLUMNS or any(
        normalized == normalize_col_name(extra) for extra in extra_sensitive
    ):
        return True
    return _matches_words(name, SENSITIVE_ROOTS, SENSITIVE_COMPOUNDS)


def _is_sensitive_column(name: str, sensitive_columns: Iterable[str]) -> bool:
    return is_sensitive_column(name, sensitive_columns)


def scope_selects(sql: str, dialect: str | None = None):
    statements = _parse(sql, dialect)
    if len(statements) != 1 or not isinstance(statements[0], exp.Select):
        raise GuardrailError("G2_NON_SELECT", "只允许单条 SELECT 查询")
    tree = statements[0]
    if dialect == "postgres":
        normalize_identifiers(tree, dialect=dialect)
    for scope in traverse_scope(tree):
        if isinstance(scope.expression, exp.Select):
            sources = scope.selected_sources
            tables = [source for _, source in sources.values() if isinstance(source, exp.Table)]
            yield scope.expression, tables, len(sources) == 1


def _matches_scope(predicate, table, columns, values, allow_unqualified, dialect):
    predicate = predicate.unnest()
    if isinstance(predicate, (exp.And, exp.Or)):
        combine = all if isinstance(predicate, exp.Or) else any
        return combine(
            _matches_scope(part, table, columns, values, allow_unqualified, dialect)
            for part in (predicate.left, predicate.right)
        )
    if isinstance(predicate, exp.EQ):
        column, value = predicate.left.unnest(), predicate.right.unnest()
        if isinstance(value, exp.Column):
            column, value = value, column
        operands = [value]
    elif isinstance(predicate, exp.In) and not predicate.args.get("query"):
        column, operands = predicate.this.unnest(), predicate.expressions
    else:
        return False
    if not isinstance(column, exp.Column):
        return False
    name = column.name if dialect == "postgres" else column.name.lower()
    if name not in columns:
        return False
    if column.table:
        if column.table != table.alias_or_name or column.catalog or (column.db and column.db != table.db):
            return False
    elif not allow_unqualified:
        return False
    return bool(operands) and all(isinstance(value, exp.Literal) and value.this in values for value in operands)


def validate_scope_guardrail(sql, table_columns_map, scope_rules, scope_context, *, dialect=None, load_columns=None):
    if scope_context is None:
        return
    code = "G2_SCOPE_REQUIRED"
    scope_type = scope_context.get("scope_type")
    if scope_type not in ("all", "warehouse", "seller"):
        raise GuardrailError(code, "查询视角无效")

    labels = {"tenant": "租户", "warehouse": "仓库", "seller": "卖家"}
    dimensions = {}
    for dimension in ("tenant",) if scope_type == "all" else ("tenant", scope_type):
        ids = scope_context.get(f"{dimension}_ids", [])
        if not isinstance(ids, list):
            raise GuardrailError(code, f"{labels[dimension]}授权范围格式无效")
        if dimension == "tenant" and scope_context.get("tenant_id") not in (None, ""):
            ids = [*ids, scope_context["tenant_id"]]
        if any(type(value) not in (int, str) or not str(value).strip() for value in ids):
            raise GuardrailError(code, f"{labels[dimension]}授权范围包含无效 ID")
        if ids:
            dimensions[dimension] = {str(value) for value in ids}
        elif dimension != "tenant":
            raise GuardrailError(code, f"{labels[dimension]}授权范围不能为空")
    if not dimensions:
        return

    aliases = {
        dimension: {normalize_col_name(name) for name in (scope_rules or {}).get(f"{dimension}_cols", [])}
        for dimension in dimensions
    }
    try:
        for select, tables, allow_unqualified in scope_selects(sql, dialect):
            where = select.args.get("where")
            for table in tables:
                alias = table.args.get("alias")
                if alias and alias.columns:
                    raise GuardrailError(code, "隔离查询不支持在表别名中重命名列")
                key = (table.db, table.name)
                columns = table_columns_map.get(key, table_columns_map.get(".".join(filter(None, key))))
                if columns is None and load_columns is not None:
                    columns = table_columns_map[key] = load_columns(table)
                if not columns:
                    raise GuardrailError(code, "无法确认查询表的隔离列")
                for dimension, values in dimensions.items():
                    actual = {
                        name if dialect == "postgres" else name.lower()
                        for name in columns if normalize_col_name(name) in aliases[dimension]
                    }
                    if not actual:
                        if dimension == "seller":
                            raise GuardrailError(code, "卖家视角禁止查询无卖家隔离列的纯仓管表")
                        if dimension == "warehouse" and "tenant" in dimensions:
                            continue
                        raise GuardrailError(code, f"无法确认查询表的{labels[dimension]}隔离列")
                    if where is None or not _matches_scope(
                        where.this, table, actual, values, allow_unqualified, dialect,
                    ):
                        raise GuardrailError(code, f"WHERE 必须限定在授权的{labels[dimension]}范围内")
    except (SqlglotError, RecursionError, ValueError, OverflowError):
        raise GuardrailError(code, "无法确认查询的隔离范围") from None


def _redact(expressions: list[exp.Expression], dialect: str) -> str:
    def redact(node: exp.Expression) -> exp.Expression:
        if isinstance(node, AUDIT_LITERAL_TYPES):
            return exp.Var(this="?")
        return node

    return "; ".join(node.transform(redact).sql(dialect=dialect, comments=False) for node in expressions)


def redact_sql(sql: str, engine: str) -> str:
    dialect = DIALECTS[engine]
    if len(sql) <= 16384:
        try:
            expressions = _parse(sql, dialect)
            # Command nodes contain unparsed SQL, sometimes stored as raw text.
            if expressions and not any(node.find(exp.Command) is not None for node in expressions):
                return _redact(expressions, dialect)
        except (SqlglotError, RecursionError, ValueError, OverflowError):
            pass

    def redact_token(match: re.Match[str]) -> str:
        if match["identifier"]:
            return match["identifier"]
        if match["comment"]:
            return " "
        return "?"

    return AUDIT_FALLBACK_TOKENS[dialect].sub(redact_token, sql)[:300]


def _is_safe_function(node: exp.Func, dialect: str) -> bool:
    if isinstance(node, exp.Anonymous):
        return dialect == "mysql" and node.name.upper() in MYSQL_SAFE_ANONYMOUS_FUNCTIONS
    return node.sql_name().upper() in SAFE_FUNCTIONS


def _effective_filter(predicate: exp.Expression) -> bool:
    predicate = predicate.unnest()
    if isinstance(predicate, exp.And):
        return _effective_filter(predicate.left) or _effective_filter(predicate.right)
    if isinstance(predicate, exp.Or):
        return _effective_filter(predicate.left) and _effective_filter(predicate.right)
    if isinstance(predicate, exp.Not):
        inner = predicate.this.unnest()
        return isinstance(inner, exp.Is) and inner.find(exp.Column) is not None
    return predicate.find(exp.Column) is not None


def _routes_shard(predicate: exp.Expression, fields: set[str], alias: str, allow_unqualified: bool) -> bool:
    predicate = predicate.unnest()
    if isinstance(predicate, exp.And):
        return any(_routes_shard(part, fields, alias, allow_unqualified) for part in (predicate.left, predicate.right))
    if isinstance(predicate, exp.Or):
        return all(_routes_shard(part, fields, alias, allow_unqualified) for part in (predicate.left, predicate.right))
    if not isinstance(predicate, (exp.EQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Between, exp.In)):
        return False
    column = predicate.this
    if not isinstance(column, exp.Column) or column.name.casefold() not in fields:
        return False
    if (column.table and column.table.casefold() != alias) or (not column.table and not allow_unqualified):
        return False
    values = list(predicate.iter_expressions())[1:]
    return bool(values) and all(isinstance(value, exp.Literal) for value in values)


def _check_shards(tree: exp.Select, rules: dict[str, Any]) -> None:
    for base, rule in rules.items():
        if base == "scope_rules":
            continue
        if not isinstance(rule, dict):
            raise GuardrailError("G4_SHARD_ROUTING_REQUIRED", "分表配置无效")
        base = base.casefold()
        names: set[tuple[str, str]] = set()
        fields = {
            field.casefold() for field in (rule.get("shard_key"), rule.get("time_column"))
            if isinstance(field, str) and field
        }
        for select in tree.find_all(exp.Select):
            tables = [table for table in select.find_all(exp.Table) if table.find_ancestor(exp.Select) is select]
            source_count = len(select.args.get("joins") or []) + 1
            where = select.args["where"].this
            for table in tables:
                name = table.name.casefold()
                if name != base and not re.fullmatch(re.escape(base) + r"_?\d+(?:_\d+)*", name):
                    continue
                names.add((table.db.casefold(), name))
                if not _routes_shard(where, fields, table.alias_or_name.casefold(), source_count == 1):
                    raise GuardrailError("G4_SHARD_ROUTING_REQUIRED", "分表查询需要在 WHERE 中限定分片键或时间字段")
        try:
            max_shards = max(1, int(rule.get("max_shards", 2)))
        except (TypeError, ValueError):
            raise GuardrailError("G4_SHARD_ROUTING_REQUIRED", "分表配置无效") from None
        if len(names) > max_shards:
            raise GuardrailError("G4_TOO_MANY_SHARDS", "查询引用的物理分表超过配置上限")


def check_query(sql: str, engine: str, max_rows: int, rules: dict, sensitive_columns: list[str]) -> CheckedQuery:
    dialect = DIALECTS[engine]
    if len(sql) > 16384:
        raise GuardrailError("G2_NON_SELECT", "SQL 超过长度上限")
    try:
        statements = _parse(sql, dialect)
        if len(statements) > 1:
            raise GuardrailError("G2_MULTI_STATEMENT", "只允许一条 SQL 语句")
        if not statements or not isinstance(statements[0], exp.Select):
            raise GuardrailError("G2_NON_SELECT", "只允许 SELECT 查询")
        tree = statements[0]
        for node in tree.walk():
            name = type(node).__name__
            if name in {
                "Into", "Lock", "Insert", "Update", "Delete", "Merge", "SetOperation",
                "Union", "Intersect", "Except", "Command", "Parameter", "SessionParameter",
                "Placeholder", "Hint", "PropertyEQ", "Dot", "UserDefinedFunction", "Collate",
            } or (isinstance(node, exp.With) and node.args.get("recursive")):
                raise GuardrailError("G2_NON_SELECT", "查询包含不受支持的 SQL 结构")
            if isinstance(node, exp.Table) and (
                not isinstance(node.this, exp.Identifier) or node.catalog or node.db.casefold() in SYSTEM_SCHEMAS
                or node.name.casefold() in PRIVATE_TABLES or node.name.casefold().startswith("pg_")
            ):
                raise GuardrailError("G2_NON_SELECT", "查询包含受保护的表或不受支持的数据来源")
            if (
                isinstance(node, exp.Func)
                and not isinstance(node, (exp.Connector, exp.Not, exp.Like, exp.ILike))
                and not _is_safe_function(node, dialect)
            ):
                raise GuardrailError("G2_NON_SELECT", "查询包含不受支持的函数")
            if isinstance(node, exp.DataType) and (
                node.args.get("kind") or str(node.this).endswith("USERDEFINED")
            ):
                raise GuardrailError("G2_NON_SELECT", "查询包含自定义数据类型")
            if isinstance(node, exp.Star) and not isinstance(node.parent, exp.Count):
                raise GuardrailError("G2_SELECT_STAR", "请显式指定查询列")
            if isinstance(node, (exp.Like, exp.ILike)):
                pattern = node.expression
                if not isinstance(pattern, exp.Literal) or not pattern.is_string or pattern.this.startswith(("%", "_")):
                    raise GuardrailError("G2_LEADING_WILDCARD", "LIKE 需要使用固定前缀")
            if isinstance(node, exp.Join):
                on = node.args.get("on")
                if node.kind == "CROSS" or (
                    not node.args.get("using") and (on is None or not _effective_filter(simplify(on.copy())))
                ):
                    raise GuardrailError("G2_UNCONSTRAINED_JOIN", "JOIN 需要有效的 ON 或 USING 条件")
            if isinstance(node, exp.Select):
                where = node.args.get("where")
                if where is None or not _effective_filter(simplify(where.this.copy())):
                    raise GuardrailError("G2_MISSING_OR_TRIVIAL_WHERE", "WHERE 需要包含有效的列过滤条件")
        using_columns = (
            identifier for join in tree.find_all(exp.Join) for identifier in join.args.get("using") or []
        )
        for column in (*tree.find_all(exp.Column), *using_columns):
            if is_credential_column(column.name):
                raise GuardrailError("G2_SENSITIVE_COLUMN_FORBIDDEN", f"禁止访问敏感凭证列: {column.name}")
        limit = tree.args.get("limit")
        value = limit.expression if isinstance(limit, exp.Limit) else None
        if not isinstance(value, exp.Literal) or not value.is_int or not 1 <= int(value.this) <= min(max_rows, 50):
            raise GuardrailError("G2_LIMIT_EXCEEDED", "LIMIT 缺失或超出数据源行数上限")
        _check_shards(tree, rules)
        sensitive = {normalize_col_name(name) for name in sensitive_columns}
        positions = {
            idx for idx, projection in enumerate(tree.expressions)
            if _is_sensitive_column(projection.alias_or_name, sensitive)
            or any(_is_sensitive_column(column.name, sensitive) for column in projection.find_all(exp.Column))
        }
        if sum(1 for _ in tree.find_all(exp.Select)) > 1 and any(
            _is_sensitive_column(column.name, sensitive) for column in tree.find_all(exp.Column)
        ):
            positions.update(range(len(tree.expressions)))
        return CheckedQuery(
            tree.sql(dialect=dialect, comments=False, unsupported_level=sqlglot.ErrorLevel.RAISE),
            _redact(statements, dialect),
            frozenset(positions),
        )
    except (SqlglotError, RecursionError, ValueError, OverflowError):
        raise GuardrailError("G2_NON_SELECT", "SQL 无法安全解析") from None


def check_plan(plan: Any, engine: str, relation_size: Any = None) -> int:
    nodes: list[dict] = []
    stack = [plan]
    while stack:
        item = stack.pop()
        if isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, dict):
            nodes.append(item)
            stack.extend(item.values())
    if engine == "postgresql":
        estimates = [int(node["Plan Rows"]) for node in nodes if "Plan Rows" in node]
    else:
        estimates = [
            int(node[key]) for node in nodes for key in ("rows_examined_per_scan", "rows_produced_per_join", "rows")
            if node.get(key) is not None
        ]
    if not estimates:
        if engine == "mysql" and any(
            hint in str(node.get(key, "")).casefold()
            for node in nodes for key in ("message", "Extra") for hint in MYSQL_ZERO_ROW_MESSAGES
        ):
            return 0
        raise GuardrailError("G3_EXPLAIN_FAILED", "无法取得执行计划行数")
    estimated = max(estimates)
    if estimated > 50_000:
        raise GuardrailError("G3_EXPLAIN_HIGH_COST", "执行计划估算行数超过 50,000", estimated)
    for node in nodes:
        if engine == "postgresql" and node.get("Node Type") == "Seq Scan":
            if not node.get("Filter") or node["Plan Rows"] > 1000 or (relation_size and relation_size(node) > 1000):
                raise GuardrailError("G3_EXPLAIN_FULL_SCAN", "执行计划包含高风险全表扫描", estimated)
        if engine == "mysql":
            rows = int(node.get("rows_examined_per_scan") or node.get("rows") or 0)
            if str(node.get("access_type") or node.get("type")).lower() in {"all", "index"} and rows > 1000:
                raise GuardrailError("G3_EXPLAIN_FULL_SCAN", "执行计划包含高风险全表或全索引扫描", estimated)
            if (node.get("using_temporary_table") or "using temporary" in str(node.get("Extra", "")).lower()):
                if max(rows, estimated) > 10_000:
                    raise GuardrailError("G3_EXPLAIN_TEMP_TABLE", "执行计划包含大规模临时表", estimated)
    return estimated
