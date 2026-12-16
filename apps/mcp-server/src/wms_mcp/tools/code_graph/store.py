"""基于 SQLite 的代码图谱存储、版本化原子构建与血缘/调用链查询。"""

from __future__ import annotations

import asyncio
import fnmatch
import json
import os
import sqlite3
import time
from collections import deque
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from pathlib import Path, PureWindowsPath
from typing import Any

from wms_mcp.config import settings
from wms_mcp.db import db
from wms_mcp.tools.code_graph.java_parser import parse_java_file
from wms_mcp.tools.code_graph.mybatis_parser import normalize_logical_table, parse_mybatis_file

_SKIP_DIRS = {
    ".git",
    ".svn",
    ".idea",
    "target",
    "build",
    "dist",
    "node_modules",
    ".venv",
    "__pycache__",
}

_SENSITIVE_PATTERNS = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "id_rsa*",
    "*secret*",
    "*credential*",
)

_REPO_LOCKS: dict[tuple[int, int], asyncio.Lock] = {}


def _get_repo_lock(workspace_id: int, repo_id: int) -> asyncio.Lock:
    key = (int(workspace_id), int(repo_id))
    lock = _REPO_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _REPO_LOCKS[key] = lock
    return lock


def _resolve_graph_dir(graph_dir: str | Path | None) -> Path:
    base = Path(graph_dir) if graph_dir is not None else settings.get_code_graph_dir()
    base.mkdir(parents=True, exist_ok=True)
    return base


def _is_sensitive_file(name: str) -> bool:
    lowered = name.lower()
    return any(fnmatch.fnmatch(lowered, pat) for pat in _SENSITIVE_PATTERNS)


def _matches_ignore(rel_path: str, name: str, ignore_patterns: list[str]) -> bool:
    for pat in ignore_patterns:
        cleaned = pat.strip()
        if not cleaned:
            continue
        if fnmatch.fnmatch(rel_path, cleaned) or fnmatch.fnmatch(name, cleaned):
            return True
    return False


def _scan_source_files(root: Path, ignore_patterns: list[str]) -> list[tuple[str, str]]:
    files: list[tuple[str, str]] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            d for d in dirnames
            if d not in _SKIP_DIRS and not _matches_ignore(d, d, ignore_patterns)
        ]
        for fname in filenames:
            if not (
                fname.endswith(".java")
                or fname.endswith(".xml")
                or fname.endswith(".vue")
                or fname.endswith(".js")
            ):
                continue
            if (
                fname.endswith(".min.js")
                or fname.endswith(".bundle.js")
                or (fname.startswith("chunk-") and fname.endswith(".js"))
                or (fname.startswith("app.") and fname != "app.js" and fname.endswith(".js"))
                or fname.endswith(".map")
            ):
                continue
            if _is_sensitive_file(fname):
                continue
            full_path = Path(dirpath) / fname
            rel_path = full_path.relative_to(root).as_posix()
            if _matches_ignore(rel_path, fname, ignore_patterns):
                continue
            files.append((str(full_path), rel_path))
    return files


def _parse_single_file(task: tuple[str, str]) -> dict[str, Any]:
    full_path, rel_path = task
    try:
        if rel_path.endswith(".java"):
            return parse_java_file(full_path, rel_path)
        if rel_path.endswith(".vue") or rel_path.endswith(".js"):
            from wms_mcp.tools.code_graph.vue_js_parser import parse_vue_js_file
            return parse_vue_js_file(full_path, rel_path)
        return parse_mybatis_file(full_path, rel_path)
    except Exception as exc:
        return {"ok": False, "error": str(exc), "rel_path": rel_path}


def _init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS graph_meta (
            key TEXT PRIMARY KEY,
            value TEXT
        );
        CREATE TABLE IF NOT EXISTS symbols (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            fq_name TEXT,
            class_name TEXT,
            symbol_name TEXT,
            kind TEXT,
            rel_path TEXT,
            start_line INTEGER,
            end_line INTEGER,
            annotations TEXT,
            signature TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_symbols_fq_name ON symbols(fq_name);
        CREATE INDEX IF NOT EXISTS idx_symbols_symbol_name ON symbols(symbol_name);
        CREATE INDEX IF NOT EXISTS idx_symbols_class_name ON symbols(class_name);

        CREATE TABLE IF NOT EXISTS call_edges (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            caller_fq TEXT,
            callee_name TEXT,
            callee_fq_hint TEXT,
            rel_path TEXT,
            line_no INTEGER,
            edge_kind TEXT,
            confidence TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_call_edges_caller_fq ON call_edges(caller_fq);
        CREATE INDEX IF NOT EXISTS idx_call_edges_callee_name ON call_edges(callee_name);
        CREATE INDEX IF NOT EXISTS idx_call_edges_callee_fq_hint ON call_edges(callee_fq_hint);

        CREATE TABLE IF NOT EXISTS table_refs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            table_name TEXT,
            logical_table TEXT,
            rw_mode TEXT,
            mapper_fq TEXT,
            sql_id TEXT,
            rel_path TEXT,
            line_no INTEGER,
            is_dynamic INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_table_refs_logical_rw ON table_refs(logical_table, rw_mode);
        CREATE INDEX IF NOT EXISTS idx_table_refs_table_rw ON table_refs(table_name, rw_mode);
        CREATE INDEX IF NOT EXISTS idx_table_refs_mapper_fq ON table_refs(mapper_fq);
        """
    )


def _cleanup_old_versions(base_dir: Path, prefix: str, keep_latest: int = 2) -> None:
    candidates = sorted(
        base_dir.glob(f"{prefix}.v*.sqlite"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for old_file in candidates[keep_latest:]:
        try:
            old_file.unlink(missing_ok=True)
        except OSError:
            pass


def _read_current_sqlite(base_dir: Path, workspace_id: int, repo_id: int) -> Path | None:
    pointer = base_dir / f"ws_{workspace_id}_repo_{repo_id}.current"
    if not pointer.exists():
        return None
    try:
        target_name = pointer.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not target_name:
        return None
    target = Path(target_name)
    if not target.is_absolute():
        target = base_dir / target
    return target if target.exists() else None


def _relative_path(value: str) -> str:
    path = PureWindowsPath(value or "")
    if path.anchor or ".." in path.parts:
        return path.name if path.name != ".." else ""
    return value or ""


async def _list_repo_sqlite_files(
    graph_dir: str | Path | None,
    workspace_id: int,
    repo_id: int | None,
) -> list[tuple[int, Path]]:
    base_dir = _resolve_graph_dir(graph_dir)
    if repo_id is not None:
        repo_ids = [repo_id]
    elif graph_dir is None:
        rows = await db.fetch_all(
            "SELECT id FROM workspace_repos WHERE workspace_id = %s AND is_active = TRUE ORDER BY id",
            (workspace_id,),
        )
        repo_ids = [int(row["id"]) for row in rows]
    else:
        repo_ids = []
        for pointer in sorted(base_dir.glob(f"ws_{workspace_id}_repo_*.current")):
            suffix = pointer.stem.rsplit("_repo_", 1)[-1]
            if suffix.isdecimal():
                repo_ids.append(int(suffix))

    results: list[tuple[int, Path]] = []
    for rid in repo_ids:
        db_path = _read_current_sqlite(base_dir, workspace_id, rid)
        if db_path is not None:
            results.append((rid, db_path))
    return results


async def _verify_repo_ownership(workspace_id: int, repo_id: int) -> dict[str, Any] | None:
    return await db.fetch_one(
        "SELECT id, root_path, ignore_patterns FROM workspace_repos "
        "WHERE workspace_id = %s AND id = %s AND is_active = TRUE",
        (workspace_id, repo_id),
    )


async def build_repo_code_graph(
    workspace_id: int,
    repo_id: int,
    root_path: str | Path | None = None,
    ignore_patterns: list[str] | None = None,
    graph_dir: str | Path | None = None,
) -> dict[str, Any]:
    """扫描仓库源码并构建版本化 SQLite 代码图谱。"""
    lock = _get_repo_lock(workspace_id, repo_id)
    async with lock:
        resolved_root: Path
        resolved_ignores: list[str] = list(ignore_patterns or [])
        if root_path is None:
            repo_row = await _verify_repo_ownership(workspace_id, repo_id)
            if not repo_row:
                return {
                    "ok": False,
                    "error_code": "REPO_UNAVAILABLE",
                    "message": "代码仓库不存在、未启用或不属于当前工作区",
                }
            resolved_root = Path(repo_row["root_path"])
            if not resolved_ignores and repo_row.get("ignore_patterns"):
                raw_pat = repo_row["ignore_patterns"]
                if isinstance(raw_pat, list):
                    resolved_ignores = [str(x) for x in raw_pat]
                elif isinstance(raw_pat, str):
                    resolved_ignores = [x.strip() for x in raw_pat.splitlines() if x.strip()]
        else:
            resolved_root = Path(root_path)

        if not resolved_root.exists() or not resolved_root.is_dir():
            return {
                "ok": False,
                "error_code": "REPO_UNAVAILABLE",
                "message": "代码仓库不存在、未启用或不属于当前工作区",
            }

        base_dir = _resolve_graph_dir(graph_dir)
        files = await asyncio.to_thread(_scan_source_files, resolved_root, resolved_ignores)
        total_files = len(files)

        if total_files >= 40:
            max_workers = min(os.cpu_count() or 4, 6)
            def _run_pool() -> list[dict[str, Any]]:
                with ProcessPoolExecutor(max_workers=max_workers) as pool:
                    return list(pool.map(_parse_single_file, files, chunksize=50))
            parsed_results = await asyncio.to_thread(_run_pool)
        else:
            parsed_results = await asyncio.to_thread(lambda: [_parse_single_file(f) for f in files])

        parsed_files = 0
        parse_errors: list[dict[str, str]] = []
        lang_counts: dict[str, dict[str, int]] = {}
        symbols_rows: list[tuple[Any, ...]] = []
        call_edge_rows: list[tuple[Any, ...]] = []
        table_ref_rows: list[tuple[Any, ...]] = []
        implements_map: dict[str, list[tuple[str, str]]] = {}

        for (_full_path, rel_p), res in zip(files, parsed_results):
            ext = Path(rel_p).suffix.lstrip(".").lower()
            if ext in ("java", "xml", "vue", "js"):
                stat = lang_counts.setdefault(ext, {"total": 0, "parsed": 0})
                stat["total"] += 1
            if not res.get("ok"):
                parse_errors.append(
                    {"rel_path": _relative_path(res.get("rel_path", "")), "error": "源码解析失败"}
                )
                continue
            parsed_files += 1
            if ext in lang_counts:
                lang_counts[ext]["parsed"] += 1
            for sym in res.get("symbols", []):
                anns = sym.get("annotations", "")
                if isinstance(anns, list):
                    anns = json.dumps(anns, ensure_ascii=False)
                symbols_rows.append(
                    (
                        sym.get("fq_name", ""),
                        sym.get("class_name", ""),
                        sym.get("symbol_name", ""),
                        sym.get("kind", ""),
                        sym.get("rel_path", ""),
                        int(sym.get("start_line", 0) or 0),
                        int(sym.get("end_line", 0) or 0),
                        anns,
                        sym.get("signature", ""),
                    )
                )
            for imp in res.get("implements", []):
                iface = str(imp.get("interface_name", "")).strip()
                impl_cls = str(imp.get("impl_class", "")).strip()
                impl_fq = str(imp.get("impl_fq", "")).strip()
                if iface and impl_fq:
                    implements_map.setdefault(iface, []).append((impl_cls, impl_fq))
            for edge in res.get("call_edges", []):
                call_edge_rows.append(
                    (
                        edge.get("caller_fq", ""),
                        edge.get("callee_name", ""),
                        edge.get("callee_fq_hint", ""),
                        edge.get("rel_path", ""),
                        int(edge.get("line_no", 0) or 0),
                        edge.get("edge_kind", "call"),
                        edge.get("confidence", "ast"),
                    )
                )
            for tref in res.get("table_refs", []):
                table_ref_rows.append(
                    (
                        tref.get("table_name", ""),
                        tref.get("logical_table", ""),
                        tref.get("rw_mode", "read"),
                        tref.get("mapper_fq", ""),
                        tref.get("sql_id", ""),
                        tref.get("rel_path", ""),
                        int(tref.get("line_no", 0) or 0),
                        int(tref.get("is_dynamic", 0) or 0),
                    )
                )

        # 为接口调用补写实现类调用边
        impl_extra_edges: list[tuple[Any, ...]] = []
        existing_hints = {(r[0], r[2]) for r in call_edge_rows}
        for caller_fq, callee_name, callee_fq_hint, rel_p, line_no, edge_kind, _conf in call_edge_rows:
            if not callee_fq_hint or "." not in callee_fq_hint:
                continue
            target_cls, method_name = callee_fq_hint.rsplit(".", 1)
            simple_cls = target_cls.rsplit(".", 1)[-1]
            for _impl_cls, impl_fq in implements_map.get(simple_cls, []):
                impl_hint = f"{impl_fq}.{method_name}"
                if (caller_fq, impl_hint) not in existing_hints:
                    existing_hints.add((caller_fq, impl_hint))
                    impl_extra_edges.append(
                        (caller_fq, callee_name, impl_hint, rel_p, line_no, edge_kind, "interface_impl")
                    )
        call_edge_rows.extend(impl_extra_edges)

        parsed_ratio = (parsed_files / total_files) if total_files > 0 else 1.0
        lang_stats: dict[str, dict[str, Any]] = {
            lang: {
                "total": counts["total"],
                "parsed": counts["parsed"],
                "ratio": round(counts["parsed"] / counts["total"], 4) if counts["total"] > 0 else 1.0,
            }
            for lang, counts in lang_counts.items()
        }
        lang_low_ratio = any(
            stat["total"] >= 10 and stat["ratio"] < 0.70
            for stat in lang_stats.values()
        )
        ts_ms = int(time.time() * 1000)
        prefix = f"ws_{workspace_id}_repo_{repo_id}"
        sqlite_path = base_dir / f"{prefix}.v{ts_ms}.sqlite"

        def _write_sqlite() -> str:
            conn = sqlite3.connect(str(sqlite_path))
            try:
                _init_schema(conn)
                conn.executemany(
                    "INSERT INTO symbols(fq_name, class_name, symbol_name, kind, rel_path, start_line, end_line, annotations, signature) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    symbols_rows,
                )
                conn.executemany(
                    "INSERT INTO call_edges(caller_fq, callee_name, callee_fq_hint, rel_path, line_no, edge_kind, confidence) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    call_edge_rows,
                )
                conn.executemany(
                    "INSERT INTO table_refs(table_name, logical_table, rw_mode, mapper_fq, sql_id, rel_path, line_no, is_dynamic) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    table_ref_rows,
                )
                meta_items = [
                    ("workspace_id", str(workspace_id)),
                    ("repo_id", str(repo_id)),
                    ("built_at_ms", str(ts_ms)),
                    ("total_files", str(total_files)),
                    ("parsed_files", str(parsed_files)),
                    ("parsed_ratio", f"{parsed_ratio:.4f}"),
                    ("lang_stats", json.dumps(lang_stats, ensure_ascii=False)),
                ]
                conn.executemany("INSERT OR REPLACE INTO graph_meta(key, value) VALUES (?, ?)", meta_items)
                conn.commit()
                check_row = conn.execute("PRAGMA quick_check").fetchone()
                return str(check_row[0]) if check_row else ""
            finally:
                conn.close()

        try:
            quick_check = await asyncio.to_thread(_write_sqlite)
        except sqlite3.DatabaseError:
            quick_check = "corrupted"
        if quick_check.lower() != "ok" or (total_files > 0 and parsed_ratio < 0.70) or lang_low_ratio:
            try:
                sqlite_path.unlink(missing_ok=True)
            except OSError:
                pass
            return {
                "ok": False,
                "preserved_previous": True,
                **({"graph_status": "corrupted"} if quick_check.lower() != "ok" else {}),
                "parsed_ratio": round(parsed_ratio, 4),
                "lang_stats": lang_stats,
                "parse_errors": parse_errors,
            }

        tmp_pointer = base_dir / f"{prefix}.current.tmp.{os.getpid()}"
        final_pointer = base_dir / f"{prefix}.current"
        tmp_pointer.write_text(sqlite_path.name, encoding="utf-8")
        os.replace(tmp_pointer, final_pointer)
        _cleanup_old_versions(base_dir, prefix, keep_latest=2)

        return {
            "ok": True,
            "workspace_id": workspace_id,
            "repo_id": repo_id,
            "graph_path": sqlite_path.name,
            "total_files": total_files,
            "parsed_files": parsed_files,
            "parsed_ratio": round(parsed_ratio, 4),
            "lang_stats": lang_stats,
            "symbols_count": len(symbols_rows),
            "call_edges_count": len(call_edge_rows),
            "table_refs_count": len(table_ref_rows),
            "parse_errors": parse_errors,
        }


async def query_symbol_from_graph(
    workspace_id: int,
    symbol_name: str,
    repo_id: int | None = None,
    max_definitions: int = 5,
    graph_dir: str | Path | None = None,
) -> dict[str, Any]:
    """从代码图谱中查询符号定义。"""
    if repo_id is not None and graph_dir is None:
        repo_row = await _verify_repo_ownership(workspace_id, repo_id)
        if not repo_row:
            return {
                "ok": False,
                "error_code": "REPO_UNAVAILABLE",
                "message": "代码仓库不存在、未启用或不属于当前工作区",
            }

    db_files = await _list_repo_sqlite_files(graph_dir, workspace_id, repo_id)
    if not db_files:
        return {"ok": True, "graph_status": "not_built", "definitions": []}

    limit = max(1, min(int(max_definitions), 50))
    definitions: list[dict[str, Any]] = []
    seen_defs: set[tuple[int, str, int]] = set()
    for rid, db_path in db_files:
        try:
            with closing(sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)) as conn:
                conn.row_factory = sqlite3.Row
                rows = conn.execute(
                    "SELECT fq_name, class_name, symbol_name, kind, rel_path, start_line, end_line, annotations, signature "
                    "FROM symbols WHERE symbol_name = ? OR fq_name = ? OR fq_name LIKE ? LIMIT ?",
                    (symbol_name, symbol_name, f"%.{symbol_name}", limit),
                ).fetchall()
                for r in rows:
                    key = (rid, str(r["fq_name"] or ""), int(r["start_line"] or 0))
                    if key not in seen_defs:
                        seen_defs.add(key)
                        definitions.append({"repo_id": rid, **dict(r), "rel_path": _relative_path(r["rel_path"])})
                if len(definitions) < limit:
                    remain = limit - len(definitions)
                    escaped_kw = symbol_name.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                    action_rows = conn.execute(
                        "SELECT fq_name, class_name, symbol_name, kind, rel_path, start_line, end_line, annotations, signature "
                        "FROM symbols WHERE kind = 'template_action' AND annotations LIKE ? ESCAPE '\\' LIMIT ?",
                        (f"%{escaped_kw}%", remain),
                    ).fetchall()
                    for r in action_rows:
                        key = (rid, str(r["fq_name"] or ""), int(r["start_line"] or 0))
                        if key not in seen_defs:
                            seen_defs.add(key)
                            definitions.append({"repo_id": rid, **dict(r), "rel_path": _relative_path(r["rel_path"])})
        except sqlite3.DatabaseError:
            return {"ok": False, "graph_status": "corrupted", "definitions": []}
        if len(definitions) >= limit:
            break

    return {
        "ok": True,
        "graph_status": "ready",
        "symbol_name": symbol_name,
        "definitions": definitions[:limit],
    }


async def trace_table_code_lineage(
    workspace_id: int,
    table_name: str,
    rw_mode: str = "all",
    repo_id: int | None = None,
    max_depth: int = 3,
    max_paths: int = 15,
    graph_dir: str | Path | None = None,
) -> dict[str, Any]:
    """沿 table_refs -> call_edges 反向追踪表读写代码血缘。"""
    if repo_id is not None and graph_dir is None:
        repo_row = await _verify_repo_ownership(workspace_id, repo_id)
        if not repo_row:
            return {
                "ok": False,
                "error_code": "REPO_UNAVAILABLE",
                "message": "代码仓库不存在、未启用或不属于当前工作区",
            }

    db_files = await _list_repo_sqlite_files(graph_dir, workspace_id, repo_id)
    if not db_files:
        return {"ok": True, "graph_status": "not_built", "table_refs": [], "paths": []}

    depth_limit = max(1, min(int(max_depth), 4))
    path_limit = max(1, min(int(max_paths), 20))
    logical = normalize_logical_table(table_name)
    all_refs: list[dict[str, Any]] = []
    paths: list[list[str]] = []

    for rid, db_path in db_files:
        try:
            with closing(sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)) as conn:
                conn.row_factory = sqlite3.Row
                if rw_mode in ("read", "write"):
                    rows = conn.execute(
                        "SELECT table_name, logical_table, rw_mode, mapper_fq, sql_id, rel_path, line_no, is_dynamic "
                        "FROM table_refs WHERE (logical_table = ? OR table_name = ?) AND rw_mode = ?",
                        (logical, table_name, rw_mode),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT table_name, logical_table, rw_mode, mapper_fq, sql_id, rel_path, line_no, is_dynamic "
                        "FROM table_refs WHERE logical_table = ? OR table_name = ?",
                        (logical, table_name),
                    ).fetchall()

                for r in rows:
                    ref_dict = {"repo_id": rid, **dict(r), "rel_path": _relative_path(r["rel_path"])}
                    all_refs.append(ref_dict)
                    mapper_fq = r["mapper_fq"]
                    queue: deque[tuple[str, list[str]]] = deque([(mapper_fq, [mapper_fq])])
                    visited: set[str] = {mapper_fq}
                    while queue and len(paths) < path_limit:
                        curr_fq, curr_path = queue.popleft()
                        if len(curr_path) - 1 >= depth_limit:
                            paths.append(curr_path)
                            continue
                        short_name = curr_fq.rsplit(".", 1)[-1]
                        callers = conn.execute(
                            "SELECT DISTINCT caller_fq FROM call_edges "
                            "WHERE callee_fq_hint = ? OR callee_name = ?",
                            (curr_fq, short_name),
                        ).fetchall()
                        if not callers:
                            paths.append(curr_path)
                            continue
                        for c_row in callers:
                            caller_fq = c_row["caller_fq"]
                            if caller_fq in visited:
                                continue
                            visited.add(caller_fq)
                            queue.append((caller_fq, [caller_fq, *curr_path]))
        except sqlite3.DatabaseError:
            return {"ok": False, "graph_status": "corrupted", "table_refs": [], "paths": []}

    return {
        "ok": True,
        "graph_status": "ready",
        "table_name": table_name,
        "logical_table": logical,
        "table_refs": all_refs[:path_limit],
        "paths": paths[:path_limit],
    }


async def query_call_graph(
    workspace_id: int,
    symbol_name: str,
    direction: str = "both",
    repo_id: int | None = None,
    max_depth: int = 2,
    max_nodes: int = 30,
    graph_dir: str | Path | None = None,
) -> dict[str, Any]:
    """查询指定符号的上下游调用图（BFS 防环）。"""
    if repo_id is not None and graph_dir is None:
        repo_row = await _verify_repo_ownership(workspace_id, repo_id)
        if not repo_row:
            return {
                "ok": False,
                "error_code": "REPO_UNAVAILABLE",
                "message": "代码仓库不存在、未启用或不属于当前工作区",
            }

    db_files = await _list_repo_sqlite_files(graph_dir, workspace_id, repo_id)
    if not db_files:
        return {"ok": True, "graph_status": "not_built", "nodes": [], "edges": []}

    from wms_mcp.tools.code_graph.http_bridge import find_http_bridge_targets

    depth_limit = max(1, min(int(max_depth), 4))
    node_limit = max(1, min(int(max_nodes), 40))
    nodes: list[str] = []
    edges: list[dict[str, Any]] = []
    seen_nodes: set[str] = set()
    seen_edges: set[tuple[str, str, int]] = set()

    def _add_edge(edge_dict: dict[str, Any]) -> None:
        ek = (str(edge_dict.get("from", "")), str(edge_dict.get("to", "")), int(edge_dict.get("repo_id", 0)))
        if ek not in seen_edges:
            seen_edges.add(ek)
            edges.append(edge_dict)

    conns: list[tuple[int, sqlite3.Connection]] = []
    try:
        for rid, db_path in db_files:
            conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row
            conns.append((rid, conn))

        seeds: list[str] = []
        for _rid, conn in conns:
            seed_rows = conn.execute(
                "SELECT DISTINCT fq_name FROM symbols WHERE symbol_name = ? OR fq_name = ? OR fq_name LIKE ? LIMIT 5",
                (symbol_name, symbol_name, f"%.{symbol_name}"),
            ).fetchall()
            for r in seed_rows:
                fq = r["fq_name"]
                if fq not in seeds:
                    seeds.append(fq)
        if not seeds:
            seeds = [symbol_name]

        queue: deque[tuple[str, int]] = deque()
        for seed in seeds:
            if len(seen_nodes) >= node_limit:
                break
            if seed not in seen_nodes:
                seen_nodes.add(seed)
                nodes.append(seed)
                queue.append((seed, 0))

        while queue and len(seen_nodes) < node_limit:
            curr, depth = queue.popleft()
            if depth >= depth_limit:
                continue
            short_curr = curr.rsplit(".", 1)[-1]

            for rid, conn in conns:
                if direction in ("out", "both"):
                    out_rows = conn.execute(
                        "SELECT caller_fq, callee_name, callee_fq_hint, edge_kind, confidence "
                        "FROM call_edges WHERE caller_fq = ?",
                        (curr,),
                    ).fetchall()
                    for r in out_rows:
                        target = r["callee_fq_hint"] or r["callee_name"]
                        _add_edge({"repo_id": rid, "from": curr, "to": target, "confidence": r["confidence"]})
                        if target not in seen_nodes and len(seen_nodes) < node_limit:
                            seen_nodes.add(target)
                            nodes.append(target)
                            queue.append((target, depth + 1))

                if direction in ("in", "both"):
                    in_rows = conn.execute(
                        "SELECT caller_fq, callee_name, callee_fq_hint, edge_kind, confidence "
                        "FROM call_edges WHERE callee_fq_hint = ? OR callee_name = ?",
                        (curr, short_curr),
                    ).fetchall()
                    for r in in_rows:
                        caller = r["caller_fq"]
                        _add_edge({"repo_id": rid, "from": caller, "to": curr, "confidence": r["confidence"]})
                        if caller not in seen_nodes and len(seen_nodes) < node_limit:
                            seen_nodes.add(caller)
                            nodes.append(caller)
                            queue.append((caller, depth + 1))

            for b_edge in find_http_bridge_targets(db_files, curr, direction):
                _add_edge(b_edge)
                neighbor = b_edge["to"] if b_edge.get("from") == curr else b_edge.get("from", "")
                if neighbor and neighbor not in seen_nodes and len(seen_nodes) < node_limit:
                    seen_nodes.add(neighbor)
                    nodes.append(neighbor)
                    queue.append((neighbor, depth + 1))
    except sqlite3.DatabaseError:
        return {"ok": False, "graph_status": "corrupted", "nodes": [], "edges": []}
    finally:
        for _rid, conn in conns:
            try:
                conn.close()
            except Exception:
                pass

    return {
        "ok": True,
        "graph_status": "ready",
        "symbol_name": symbol_name,
        "direction": direction,
        "nodes": nodes[:node_limit],
        "edges": edges,
    }
