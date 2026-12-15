"""Extract MyBatis symbols and statement-level table references."""

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from xml.parsers import expat

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

_DYNAMIC = re.compile(r"\$\{[^{}]+\}")
_MARKER = re.compile(r"__mb_var_(\d+)__")
_QUOTES = "'\"`"
_NOISE = re.compile(
    r"""'(?:\\.|''|[^'\\])*'|"(?:\\.|""|[^"\\])*"|/\*.*?\*/|(?:--|#)[^\n]*""",
    re.S,
)
_IDENT = r"`[^\x60]+`|[a-z_][\w$]*"
_REFERENCE = re.compile(
    rf"\b(from|join|into|update)\s+((?:{_IDENT})(?:\s*\.\s*(?:{_IDENT}))*)"
    r"(?![\w$.]|\s*\.)",
    re.I,
)
_SKIP = set(
    "select from join inner outer left right cross on where set values value into as "
    "update insert delete merge order group by limit offset having union all distinct "
    "and or not null true false table if exists case when then else end with recursive "
    "using lateral dual for key duplicate china hong succeeded".split()
)


def normalize_logical_table(table_name: str) -> str:
    name = re.split(r"\.(?![^{}]*\})", table_name)[-1].strip().strip(_QUOTES)
    return re.sub(r"(?<=[^\d_])_?\d+$", "", name)


@dataclass
class _Statement:
    tag: str
    sql_id: str
    start: int
    end: int = 0
    parts: list[str | tuple[str]] = field(default_factory=list)


def _collect(source: str) -> tuple[str, str, list[_Statement]]:
    parser = expat.ParserCreate()
    root = namespace = ""
    depth = 0
    statements: list[_Statement] = []
    current = None

    def start(tag, attrs):
        nonlocal depth, root, namespace, current
        depth += 1
        if depth == 1:
            root = tag
            namespace = attrs.get("namespace", "").strip()
        elif depth == 2 and root == "mapper":
            sql_id = attrs.get("id", "").strip()
            if sql_id and tag in {"select", "insert", "update", "delete", "sql"}:
                current = _Statement(tag, sql_id, parser.CurrentLineNumber)
                statements.append(current)
        elif current:
            current.parts.append(" ")
            if tag == "include":
                current.parts.append((attrs.get("refid", "").strip(),))

    def end(tag):
        nonlocal depth, current
        if current:
            if depth == 2:
                current.end = parser.CurrentLineNumber
                current = None
            else:
                current.parts.append(" ")
        depth -= 1

    def chars(data):
        if current:
            current.parts.append(data)

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = chars
    parser.Parse(source, True)
    return root, namespace, statements


def _expand(stmt, fragments, seen=()):
    pieces = []
    for part in stmt.parts:
        if isinstance(part, str):
            pieces.append(part)
        elif len(seen) < 5:
            fragment = fragments.get(part[0])
            if fragment and fragment.sql_id not in seen:
                pieces.append(_expand(fragment, fragments, (*seen, fragment.sql_id)))
    return "".join(pieces)


def _is_cte(table):
    if table.db:
        return False
    enclosing_cte = None
    for parent in _parents(table):
        if isinstance(parent, exp.CTE):
            enclosing_cte = parent
        clause = parent.args.get("with_")
        if clause:
            for cte in clause.expressions:
                if cte is enclosing_cte and not clause.args.get("recursive"):
                    break
                if cte.alias.casefold() == table.name.casefold():
                    return True
    return False


def _parents(node):
    while node.parent is not None:
        node = node.parent
        yield node


def _ast_tables(tree):
    writes, aliases = set(), set()
    for action in tree.find_all(exp.Insert, exp.Update, exp.Delete, exp.Merge):
        target = action.this
        if isinstance(target, exp.Schema):
            target = target.this
        if not isinstance(target, exp.Table):
            continue
        targets = action.args.get("tables") or []
        if targets:
            aliases.update(map(id, targets))
            names = {t.name.casefold() for t in targets}
            writes.update(id(t) for t in target.find_all(exp.Table)
                          if t.alias_or_name.casefold() in names)
        else:
            writes.add(id(target))
    for table in tree.find_all(exp.Table):
        if id(table) in aliases or not isinstance(table.this, exp.Identifier) or _is_cte(table):
            continue
        yield table.name, "write" if id(table) in writes else "read", bool(table.this.quoted)


def _fallback(sql):
    clean = _NOISE.sub(" ", sql)
    ctes = {s.casefold() for s in re.findall(
        r"(?i)(?:\bwith\s+(?:recursive\s+)?|,\s*)(\w+)\s+as\s*\(", clean
    )}
    for match in _REFERENCE.finditer(clean):
        keyword, full = match.groups()
        name = full.rsplit(".", 1)[-1].strip().strip(_QUOTES)
        if "." not in full and name.casefold() in ctes:
            continue
        keyword = keyword.lower()
        if keyword != "into" and clean[match.end():].lstrip().startswith("("):
            continue
        write = keyword in {"into", "update"} or (
            keyword == "from" and re.search(r"(?i)\bdelete\s*$", clean[:match.start()])
        )
        yield name, "write" if write else "read", False


def _tables(sql):
    variables = {}

    def mask(match):
        key = f"__mb_var_{len(variables)}__"
        variables[key] = match.group()
        return key

    sql = _DYNAMIC.sub(mask, re.sub(r"#\{[^{}]*\}", "1", sql))
    try:
        trees = sqlglot.parse(sql, read="mysql")
        candidates = [item for tree in trees if tree for item in _ast_tables(tree)]
    except (SqlglotError, RecursionError, ValueError):
        candidates = _fallback(sql)
    modes = {}
    for name, mode, quoted in candidates:
        if not name or (not quoted and name.casefold() in _SKIP):
            continue
        name = _MARKER.sub(lambda m: variables.get(m.group(), m.group()), name)
        if mode == "write" or name not in modes:
            modes[name] = mode
    return modes


def _empty(rel_path):
    return dict(ok=True, is_mybatis=False, rel_path=rel_path, namespace="", symbols=[], table_refs=[])


def parse_mybatis_xml(source: str, rel_path: str) -> dict[str, Any]:
    result = _empty(rel_path)
    try:
        root, namespace, statements = _collect(source)
    except (expat.ExpatError, ValueError, LookupError):
        return result
    if root != "mapper":
        return result
    result.update(is_mybatis=True, namespace=namespace)
    fragments = {s.sql_id: s for s in statements if s.tag == "sql"}
    fragments.update({f"{namespace}.{k}": v for k, v in fragments.items()})
    for stmt in statements:
        fq = f"{namespace}.{stmt.sql_id}"
        result["symbols"].append(dict(
            fq_name=fq, class_name=namespace, symbol_name=stmt.sql_id,
            kind="mybatis_sql", rel_path=rel_path, start_line=stmt.start,
            end_line=stmt.end, annotations="", signature=f'<{stmt.tag} id="{stmt.sql_id}">',
        ))
        if stmt.tag == "sql":
            continue
        for name, mode in _tables(_expand(stmt, fragments)).items():
            result["table_refs"].append(dict(
                table_name=name, logical_table=normalize_logical_table(name),
                rw_mode=mode, mapper_fq=fq, sql_id=stmt.sql_id, rel_path=rel_path,
                line_no=stmt.start, is_dynamic=int(bool(_DYNAMIC.search(name))),
            ))
    return result


def parse_mybatis_file(path: str | Path, rel_path: str) -> dict[str, Any]:
    try:
        source = Path(path).read_text(encoding="utf-8-sig", errors="replace")
    except OSError as exc:
        return dict(_empty(rel_path), ok=False, error=str(exc))
    return parse_mybatis_xml(source, rel_path)
