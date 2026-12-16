"""跨语言 HTTP 桥：将前端 http_call 与 Java http_endpoint 精确对齐。"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

_TMSAPI_PREFIX_RE = re.compile(r"^/tmsapi(?=/|$)", re.IGNORECASE)
_HTTP_ANN_RE = re.compile(
    r"@\s*(?:[\w.]+\.)?(?P<name>RequestMapping|GetMapping|PostMapping|PutMapping|DeleteMapping)\b"
    r"(?:\s*\((?P<args>.*)\))?",
    re.DOTALL,
)
_REQUEST_MAPPING_RE = re.compile(r"@\s*(?:[\w.]+\.)?RequestMapping\b", re.IGNORECASE)
_STRING_RE = re.compile(r'"([^"]*)"|\'([^\']*)\'')
_REQUEST_METHOD_RE = re.compile(r"RequestMethod\.(GET|POST|PUT|DELETE)\b", re.IGNORECASE)

_ANN_DEFAULT_METHOD = {
    "GetMapping": "GET",
    "PostMapping": "POST",
    "PutMapping": "PUT",
    "DeleteMapping": "DELETE",
    "RequestMapping": "ANY",
}


def normalize_http_path(raw_path: str) -> str:
    """规范化 HTTP 路径：去协议域名、去 query、剥 /tmsapi、合并斜杠、去尾斜杠。"""
    path = (raw_path or "").strip()
    if not path:
        return "/"

    if "://" in path:
        parsed = urlparse(path)
        path = parsed.path or "/"
    else:
        path = path.split("?", 1)[0].split("#", 1)[0].strip()

    path = path.split("?", 1)[0].split("#", 1)[0].strip()
    if not path.startswith("/"):
        path = "/" + path

    stripped = _TMSAPI_PREFIX_RE.sub("", path)
    if not stripped:
        stripped = "/"
    elif not stripped.startswith("/"):
        stripped = "/" + stripped

    stripped = re.sub(r"/{2,}", "/", stripped)
    if len(stripped) > 1 and stripped.endswith("/"):
        stripped = stripped.rstrip("/")
    return stripped or "/"


def _load_annotations(raw: Any) -> list[str]:
    if raw is None or raw == "":
        return []
    if isinstance(raw, list):
        return [str(x) for x in raw]
    if not isinstance(raw, str):
        return [str(raw)]
    text = raw.strip()
    if text.startswith("["):
        try:
            data = json.loads(text)
            if isinstance(data, list):
                return [str(x) for x in data]
        except json.JSONDecodeError:
            pass
    return [text]


def _strings_in(text: str) -> list[str]:
    return [a if a is not None else b for a, b in _STRING_RE.findall(text)]


def _extract_mapping_paths(args: str) -> list[str]:
    """从 Mapping 注解参数中提取路径列表；无路径时返回 ['']。"""
    if not args or not args.strip():
        return [""]
    args = args.strip()

    for key in ("path", "value"):
        m = re.search(rf"(?:^|[,\s]){key}\s*=\s*", args, re.IGNORECASE)
        if not m:
            continue
        rest = args[m.end() :].lstrip()
        if rest.startswith("{"):
            depth = 0
            end = 0
            for i, ch in enumerate(rest):
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        end = i + 1
                        break
            paths = _strings_in(rest[:end] if end else rest)
            return paths if paths else [""]
        sm = _STRING_RE.match(rest)
        if sm:
            return [sm.group(1) if sm.group(1) is not None else sm.group(2)]

    if args.startswith("{"):
        depth = 0
        end = 0
        for i, ch in enumerate(args):
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = i + 1
                    break
        paths = _strings_in(args[:end] if end else args)
        return paths if paths else [""]

    sm = _STRING_RE.match(args)
    if sm:
        return [sm.group(1) if sm.group(1) is not None else sm.group(2)]
    return [""]


def _extract_request_methods(args: str, default_method: str) -> list[str]:
    if default_method != "ANY":
        return [default_method]
    found = [m.upper() for m in _REQUEST_METHOD_RE.findall(args or "")]
    if not found:
        return ["ANY"]
    # 保序去重
    return list(dict.fromkeys(found))


def _parse_http_annotation(ann: str) -> list[tuple[str, str]]:
    """解析单条 Mapping 注解，返回 [(http_method, raw_path), ...]。"""
    m = _HTTP_ANN_RE.search(ann.strip())
    if not m:
        return []
    name = m.group("name")
    args = m.group("args") or ""
    default_method = _ANN_DEFAULT_METHOD.get(name, "ANY")
    methods = _extract_request_methods(args, default_method)
    paths = _extract_mapping_paths(args)
    return [(method, path) for method in methods for path in paths]


def _class_request_mapping_prefix(annotations: list[str]) -> str:
    for ann in annotations:
        if not _REQUEST_MAPPING_RE.search(ann):
            continue
        parsed = _parse_http_annotation(ann)
        if parsed:
            return parsed[0][1]
        return ""
    return ""


def _join_http_paths(prefix: str, suffix: str) -> str:
    prefix = (prefix or "").strip()
    suffix = (suffix or "").strip()
    if not prefix:
        raw = suffix
    elif not suffix:
        raw = prefix
    else:
        raw = prefix.rstrip("/") + "/" + suffix.lstrip("/")
    return normalize_http_path(raw)


def extract_java_http_endpoints(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """从 symbols 表提取 Java HTTP 端点，返回规范化路径列表。"""
    class_rows = conn.execute(
        "SELECT fq_name, annotations FROM symbols WHERE kind = 'class'"
    ).fetchall()
    class_prefixes: dict[str, str] = {}
    for row in class_rows:
        fq = row[0] if not isinstance(row, sqlite3.Row) else row["fq_name"]
        anns_raw = row[1] if not isinstance(row, sqlite3.Row) else row["annotations"]
        class_prefixes[str(fq)] = _class_request_mapping_prefix(_load_annotations(anns_raw))

    ep_rows = conn.execute(
        "SELECT fq_name, annotations, rel_path FROM symbols WHERE kind = 'http_endpoint'"
    ).fetchall()

    results: list[dict[str, Any]] = []
    for row in ep_rows:
        if isinstance(row, sqlite3.Row):
            fq_name = str(row["fq_name"] or "")
            anns_raw = row["annotations"]
            rel_path = str(row["rel_path"] or "")
        else:
            fq_name = str(row[0] or "")
            anns_raw = row[1]
            rel_path = str(row[2] or "")

        class_fq = fq_name.rsplit(".", 1)[0] if "." in fq_name else ""
        prefix = class_prefixes.get(class_fq, "")

        pairs: list[tuple[str, str]] = []
        for ann in _load_annotations(anns_raw):
            pairs.extend(_parse_http_annotation(ann))
        if not pairs:
            continue

        for http_method, raw_path in pairs:
            results.append(
                {
                    "fq_name": fq_name,
                    "http_method": http_method.upper(),
                    "norm_path": _join_http_paths(prefix, raw_path),
                    "rel_path": rel_path,
                }
            )
    return results


def _parse_http_node(node: str) -> tuple[str, str] | None:
    """解析 `http:METHOD:/path` 节点。"""
    if not node.startswith("http:"):
        return None
    rest = node[5:]
    if ":" not in rest:
        return None
    method, path = rest.split(":", 1)
    method = method.strip().upper()
    if not method:
        return None
    return method, normalize_http_path(path)


def _parse_http_callee(callee_name: str, callee_fq_hint: str) -> tuple[str, str] | None:
    for raw in (callee_fq_hint, callee_name):
        if not raw:
            continue
        text = str(raw)
        if text.startswith("http:"):
            parsed = _parse_http_node(text)
            if parsed:
                return parsed
            continue
        if ":" in text:
            method, path = text.split(":", 1)
            method = method.strip().upper()
            if method and path.startswith("/"):
                return method, normalize_http_path(path)
    return None


def _method_compatible(left: str, right: str) -> bool:
    return left == "ANY" or right == "ANY" or left == right


def _open_readonly(db_path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{Path(db_path).resolve().as_uri()}?mode=ro", uri=True)


def find_http_bridge_targets(
    db_files: list[tuple[int, Path]],
    curr_node: str,
    direction: str,
) -> list[dict[str, Any]]:
    """在已过滤的 db_files 内做 HTTP 桥精确匹配，严禁方法名模糊匹配。"""
    results: list[dict[str, Any]] = []
    seen: set[tuple[str, str, int]] = set()

    def _add(edge: dict[str, Any]) -> None:
        key = (str(edge["from"]), str(edge["to"]), int(edge["repo_id"]))
        if key in seen:
            return
        seen.add(key)
        results.append(edge)

    do_out = direction in ("out", "both")
    do_in = direction in ("in", "both")
    req_parsed = _parse_http_node(curr_node) if (do_out and curr_node.startswith("http:")) else None

    matched_eps: list[dict[str, Any]] = []
    for rid, db_path in db_files:
        conn: sqlite3.Connection | None = None
        try:
            conn = _open_readonly(db_path)
            endpoints = extract_java_http_endpoints(conn)

            if req_parsed is not None:
                req_method, req_path = req_parsed
                for ep in endpoints:
                    if ep["norm_path"] != req_path:
                        continue
                    if not _method_compatible(req_method, str(ep["http_method"]).upper()):
                        continue
                    _add(
                        {
                            "repo_id": rid,
                            "from": curr_node,
                            "to": ep["fq_name"],
                            "edge_kind": "http_bridge",
                            "confidence": "http_bridge_exact",
                        }
                    )

            if do_in:
                matched_eps.extend(ep for ep in endpoints if ep["fq_name"] == curr_node)
        except (sqlite3.Error, OSError, ValueError):
            continue
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    if do_in and matched_eps:
        for rid, db_path in db_files:
            conn = None
            try:
                conn = _open_readonly(db_path)
                rows = conn.execute(
                    "SELECT caller_fq, callee_name, callee_fq_hint "
                    "FROM call_edges WHERE edge_kind = 'http_call'"
                ).fetchall()
                for ep in matched_eps:
                    ep_method = str(ep["http_method"]).upper()
                    ep_path = ep["norm_path"]
                    for row in rows:
                        if isinstance(row, sqlite3.Row):
                            caller_fq = str(row["caller_fq"] or "")
                            callee_name = str(row["callee_name"] or "")
                            callee_fq_hint = str(row["callee_fq_hint"] or "")
                        else:
                            caller_fq = str(row[0] or "")
                            callee_name = str(row[1] or "")
                            callee_fq_hint = str(row[2] or "")
                        parsed = _parse_http_callee(callee_name, callee_fq_hint)
                        if parsed is None:
                            continue
                        call_method, call_path = parsed
                        if call_path != ep_path:
                            continue
                        if not _method_compatible(call_method, ep_method):
                            continue
                        _add(
                            {
                                "repo_id": rid,
                                "from": caller_fq,
                                "to": curr_node,
                                "edge_kind": "http_bridge",
                                "confidence": "http_bridge_exact",
                            }
                        )
            except (sqlite3.Error, OSError, ValueError):
                continue
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass

    return results
