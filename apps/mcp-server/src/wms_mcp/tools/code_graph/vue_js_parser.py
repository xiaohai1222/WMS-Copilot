"""Vue / JavaScript AST parser using tree-sitter-javascript."""

from __future__ import annotations

import posixpath
import re
from pathlib import Path
from typing import Any

import tree_sitter
import tree_sitter_javascript

from wms_mcp.tools.code_graph.vue_template_parser import (
    extract_vue_blocks,
    parse_vue_template_actions,
)

_JS_LANGUAGE = tree_sitter.Language(tree_sitter_javascript.language())

_HTTP_METHODS = {"GET", "POST", "PUT", "DELETE", "PATCH"}
_BASE_PREFIX_RE = re.compile(r"^/(?:tmsapi|wmsapi|api|v\d+)(?=/|$)", re.IGNORECASE)


def _node_text(node: tree_sitter.Node, src_bytes: bytes) -> str:
    return src_bytes[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _strip_quotes(text: str) -> str:
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"', "`"):
        return text[1:-1]
    return text


def _extract_static_string(node: tree_sitter.Node | None, src_bytes: bytes) -> str | None:
    """Return string value only if node is a static string or template literal without substitutions."""
    if node is None:
        return None
    if node.type == "string":
        return _strip_quotes(_node_text(node, src_bytes))
    if node.type == "template_string":
        for child in node.children:
            if child.type == "template_substitution":
                return None
        return _strip_quotes(_node_text(node, src_bytes))
    return None


def _normalize_http_path(raw_url: str) -> str:
    path = raw_url.split("?", 1)[0].split("#", 1)[0].strip()
    if not path.startswith("/"):
        path = "/" + path
    stripped = _BASE_PREFIX_RE.sub("", path)
    if not stripped:
        stripped = "/"
    elif not stripped.startswith("/"):
        stripped = "/" + stripped
    return stripped


def _normalize_import_path(raw_spec: str, current_rel_path: str, default_ext: str = ".js") -> str:
    spec = raw_spec.strip().replace("\\", "/")
    if spec.startswith("@/"):
        resolved = "src/" + spec[2:]
    elif spec.startswith("./") or spec.startswith("../"):
        cur_dir = posixpath.dirname(current_rel_path.replace("\\", "/"))
        resolved = posixpath.normpath(posixpath.join(cur_dir, spec))
    else:
        resolved = spec

    base_name = posixpath.basename(resolved)
    if "." not in base_name:
        resolved = resolved + default_ext
    return resolved


def _has_syntax_errors(root: tree_sitter.Node) -> tuple[bool, int]:
    error_count = 0
    stack = [root]
    while stack:
        node = stack.pop()
        if node.type == "ERROR" or node.is_missing:
            error_count += 1
        stack.extend(node.children)
    return error_count > 0, error_count


def _make_symbol(
    fq_name: str,
    class_name: str,
    symbol_name: str,
    kind: str,
    rel_path: str,
    start_line: int,
    end_line: int,
    annotations: list[str] | None = None,
    signature: str = "",
) -> dict[str, Any]:
    return {
        "fq_name": fq_name,
        "class_name": class_name,
        "symbol_name": symbol_name,
        "kind": kind,
        "rel_path": rel_path,
        "start_line": start_line,
        "end_line": end_line,
        "annotations": annotations or [],
        "signature": signature,
    }


def _make_edge(
    caller_fq: str,
    callee_name: str,
    callee_fq_hint: str,
    rel_path: str,
    line_no: int,
    edge_kind: str,
    confidence: str,
) -> dict[str, Any]:
    return {
        "caller_fq": caller_fq,
        "callee_name": callee_name,
        "callee_fq_hint": callee_fq_hint,
        "rel_path": rel_path,
        "line_no": line_no,
        "edge_kind": edge_kind,
        "confidence": confidence,
    }


def _collect_imports(root: tree_sitter.Node, src_bytes: bytes, rel_path: str) -> dict[str, str]:
    """Map local imported identifier -> normalized rel_path."""
    imports: dict[str, str] = {}
    for child in root.children:
        if child.type != "import_statement":
            continue
        source_node = child.child_by_field_name("source")
        raw_spec = _extract_static_string(source_node, src_bytes)
        if not raw_spec:
            continue
        default_ext = ".vue" if raw_spec.endswith(".vue") or "/views/" in raw_spec or "/components/" in raw_spec else ".js"
        resolved = _normalize_import_path(raw_spec, rel_path, default_ext=default_ext)

        for sub in child.children:
            if sub.type == "import_clause":
                for item in sub.children:
                    if item.type == "identifier":
                        imports[_node_text(item, src_bytes)] = resolved
                    elif item.type == "namespace_import":
                        for ns_child in item.children:
                            if ns_child.type == "identifier":
                                imports[_node_text(ns_child, src_bytes)] = resolved
                    elif item.type == "named_imports":
                        for spec in item.children:
                            if spec.type == "import_specifier":
                                alias = spec.child_by_field_name("alias")
                                name = spec.child_by_field_name("name")
                                local_node = alias or name
                                if local_node is not None:
                                    imports[_node_text(local_node, src_bytes)] = resolved
    return imports


def _extract_http_call(
    call_node: tree_sitter.Node,
    src_bytes: bytes,
) -> tuple[str, str] | None:
    """Return (METHOD, normalized_path) if call_node is a static HTTP call, else None."""
    fn_node = call_node.child_by_field_name("function")
    args_node = call_node.child_by_field_name("arguments")
    if fn_node is None or args_node is None:
        return None

    arg_nodes = [c for c in args_node.children if c.is_named]

    if fn_node.type == "member_expression":
        obj_node = fn_node.child_by_field_name("object")
        prop_node = fn_node.child_by_field_name("property")
        if obj_node is None or prop_node is None:
            return None
        obj_name = _node_text(obj_node, src_bytes)
        prop_name = _node_text(prop_node, src_bytes).upper()
        if prop_name in _HTTP_METHODS and obj_name in ("API", "axios", "http", "request"):
            if arg_nodes:
                url = _extract_static_string(arg_nodes[0], src_bytes)
                if url is not None:
                    return prop_name, _normalize_http_path(url)
        return None

    if fn_node.type == "identifier" and _node_text(fn_node, src_bytes) == "request":
        if arg_nodes and arg_nodes[0].type == "object":
            url_val: str | None = None
            method_val = "GET"
            for pair in arg_nodes[0].children:
                if pair.type != "pair":
                    continue
                k_node = pair.child_by_field_name("key")
                v_node = pair.child_by_field_name("value")
                if k_node is None or v_node is None:
                    continue
                key = _strip_quotes(_node_text(k_node, src_bytes))
                if key == "url":
                    url_val = _extract_static_string(v_node, src_bytes)
                elif key == "method":
                    m = _extract_static_string(v_node, src_bytes)
                    if m and m.upper() in _HTTP_METHODS:
                        method_val = m.upper()
            if url_val is not None:
                return method_val, _normalize_http_path(url_val)
    return None


def _scan_calls_in_node(
    root_node: tree_sitter.Node,
    src_bytes: bytes,
    caller_fq: str,
    page_fq: str,
    rel_path: str,
    line_offset: int,
    imports: dict[str, str],
    call_edges: list[dict[str, Any]],
    annotations: list[str],
) -> None:
    stack = [root_node]
    while stack:
        node = stack.pop()
        if node.type == "call_expression":
            line_no = node.start_point[0] + 1 + line_offset
            http_info = _extract_http_call(node, src_bytes)
            if http_info is not None:
                method, norm_path = http_info
                callee_name = f"{method}:{norm_path}"
                call_edges.append(
                    _make_edge(
                        caller_fq=caller_fq,
                        callee_name=callee_name,
                        callee_fq_hint=f"http:{callee_name}",
                        rel_path=rel_path,
                        line_no=line_no,
                        edge_kind="http_call",
                        confidence="ast_http_exact",
                    )
                )
                ann = f"HTTP {method} {norm_path}"
                if ann not in annotations:
                    annotations.append(ann)
            else:
                fn_node = node.child_by_field_name("function")
                if fn_node is not None and fn_node.type == "member_expression":
                    obj_node = fn_node.child_by_field_name("object")
                    prop_node = fn_node.child_by_field_name("property")
                    if obj_node is not None and prop_node is not None:
                        prop_name = _node_text(prop_node, src_bytes)
                        if obj_node.type == "this":
                            call_edges.append(
                                _make_edge(
                                    caller_fq=caller_fq,
                                    callee_name=prop_name,
                                    callee_fq_hint=f"{page_fq}#{prop_name}",
                                    rel_path=rel_path,
                                    line_no=line_no,
                                    edge_kind="vue_call",
                                    confidence="ast",
                                )
                            )
                        elif obj_node.type == "identifier":
                            alias = _node_text(obj_node, src_bytes)
                            if alias in imports:
                                resolved_rel = imports[alias]
                                call_edges.append(
                                    _make_edge(
                                        caller_fq=caller_fq,
                                        callee_name=f"{alias}.{prop_name}",
                                        callee_fq_hint=f"js:{resolved_rel}#{prop_name}",
                                        rel_path=rel_path,
                                        line_no=line_no,
                                        edge_kind="module_call",
                                        confidence="ast",
                                    )
                                )
        stack.extend(node.children)


def _find_export_default_object(root: tree_sitter.Node) -> tree_sitter.Node | None:
    for child in root.children:
        if child.type == "export_statement":
            for sub in child.children:
                if sub.type == "object":
                    return sub
    return None


def _parse_vue_script(
    script_source: str,
    rel_path: str,
    line_offset: int,
    page_fq: str,
    symbols: list[dict[str, Any]],
    call_edges: list[dict[str, Any]],
) -> tuple[bool, str]:
    src_bytes = script_source.encode("utf-8")
    parser = tree_sitter.Parser(_JS_LANGUAGE)
    tree = parser.parse(src_bytes)
    root = tree.root_node

    has_err, _ = _has_syntax_errors(root)
    imports = _collect_imports(root, src_bytes, rel_path)
    export_obj = _find_export_default_object(root)

    if has_err and export_obj is None and not imports:
        return False, "syntax error in vue <script>"

    if export_obj is None:
        return True, ""

    for pair in export_obj.children:
        if pair.type != "pair":
            continue
        k_node = pair.child_by_field_name("key")
        v_node = pair.child_by_field_name("value")
        if k_node is None or v_node is None:
            continue
        section_name = _strip_quotes(_node_text(k_node, src_bytes))

        if section_name == "mixins" and v_node.type == "array":
            for elem in v_node.children:
                if elem.type == "identifier":
                    mixin_name = _node_text(elem, src_bytes)
                    if mixin_name in imports:
                        call_edges.append(
                            _make_edge(
                                caller_fq=page_fq,
                                callee_name=mixin_name,
                                callee_fq_hint=f"js:{imports[mixin_name]}",
                                rel_path=rel_path,
                                line_no=elem.start_point[0] + 1 + line_offset,
                                edge_kind="mixin_ref",
                                confidence="ast",
                            )
                        )
        elif section_name in ("methods", "computed", "watch") and v_node.type == "object":
            for m_node in v_node.children:
                method_name: str | None = None
                body_node: tree_sitter.Node | None = None
                if m_node.type == "method_definition":
                    name_n = m_node.child_by_field_name("name")
                    body_node = m_node.child_by_field_name("body")
                    if name_n is not None:
                        method_name = _node_text(name_n, src_bytes)
                elif m_node.type == "pair":
                    mk = m_node.child_by_field_name("key")
                    mv = m_node.child_by_field_name("value")
                    if mk is not None and mv is not None and mv.type in ("function_expression", "arrow_function"):
                        method_name = _strip_quotes(_node_text(mk, src_bytes))
                        body_node = mv.child_by_field_name("body")
                if method_name:
                    method_fq = f"{page_fq}#{method_name}"
                    annotations: list[str] = []
                    if body_node is not None:
                        _scan_calls_in_node(
                            body_node,
                            src_bytes,
                            method_fq,
                            page_fq,
                            rel_path,
                            line_offset,
                            imports,
                            call_edges,
                            annotations,
                        )
                    symbols.append(
                        _make_symbol(
                            fq_name=method_fq,
                            class_name=rel_path,
                            symbol_name=method_name,
                            kind="vue_method",
                            rel_path=rel_path,
                            start_line=m_node.start_point[0] + 1 + line_offset,
                            end_line=m_node.end_point[0] + 1 + line_offset,
                            annotations=annotations,
                            signature=f"{method_name}()",
                        )
                    )
    return True, ""


def _join_route_path(parent_path: str, child_path: str) -> str:
    if not child_path:
        return parent_path or "/"
    if child_path.startswith("/"):
        return child_path
    base = parent_path.rstrip("/")
    return f"{base}/{child_path}" if base else f"/{child_path}"


def _extract_route_import(node: tree_sitter.Node, src_bytes: bytes, rel_path: str) -> str | None:
    stack = [node]
    while stack:
        cur = stack.pop()
        if cur.type == "call_expression":
            fn = cur.child_by_field_name("function")
            args = cur.child_by_field_name("arguments")
            if fn is not None and fn.type == "import" and args is not None:
                for arg in args.children:
                    if arg.is_named:
                        spec = _extract_static_string(arg, src_bytes)
                        if spec:
                            return _normalize_import_path(spec, rel_path, default_ext=".vue")
        stack.extend(cur.children)
    return None


def _extract_routes_from_array(
    arr_node: tree_sitter.Node,
    src_bytes: bytes,
    rel_path: str,
    parent_path: str,
    imports: dict[str, str],
    symbols: list[dict[str, Any]],
    call_edges: list[dict[str, Any]],
) -> None:
    for elem in arr_node.children:
        if elem.type != "object":
            continue
        raw_path: str | None = None
        meta_title: str | None = None
        comp_vue: str | None = None
        children_arr: tree_sitter.Node | None = None

        for pair in elem.children:
            if pair.type != "pair":
                continue
            k_node = pair.child_by_field_name("key")
            v_node = pair.child_by_field_name("value")
            if k_node is None or v_node is None:
                continue
            key = _strip_quotes(_node_text(k_node, src_bytes))
            if key == "path":
                raw_path = _extract_static_string(v_node, src_bytes)
            elif key == "component":
                if v_node.type == "identifier":
                    comp_name = _node_text(v_node, src_bytes)
                    comp_vue = imports.get(comp_name)
                else:
                    comp_vue = _extract_route_import(v_node, src_bytes, rel_path)
            elif key == "meta" and v_node.type == "object":
                for mp in v_node.children:
                    if mp.type == "pair":
                        mk = mp.child_by_field_name("key")
                        mv = mp.child_by_field_name("value")
                        if mk is not None and mv is not None and _strip_quotes(_node_text(mk, src_bytes)) == "title":
                            meta_title = _extract_static_string(mv, src_bytes)
            elif key == "children" and v_node.type == "array":
                children_arr = v_node

        if raw_path is not None:
            full_path = _join_route_path(parent_path, raw_path)
            route_fq = f"route:{full_path}"
            annotations = [f"title:{meta_title}"] if meta_title else []
            symbols.append(
                _make_symbol(
                    fq_name=route_fq,
                    class_name=rel_path,
                    symbol_name=full_path,
                    kind="route_entry",
                    rel_path=rel_path,
                    start_line=elem.start_point[0] + 1,
                    end_line=elem.end_point[0] + 1,
                    annotations=annotations,
                    signature=full_path,
                )
            )
            if comp_vue:
                call_edges.append(
                    _make_edge(
                        caller_fq=route_fq,
                        callee_name=comp_vue,
                        callee_fq_hint=f"vue:{comp_vue}",
                        rel_path=rel_path,
                        line_no=elem.start_point[0] + 1,
                        edge_kind="route_to_page",
                        confidence="ast",
                    )
                )
            if children_arr is not None:
                _extract_routes_from_array(
                    children_arr, src_bytes, rel_path, full_path, imports, symbols, call_edges
                )


def _parse_js_module(
    source: str,
    rel_path: str,
) -> tuple[bool, str, list[dict[str, Any]], list[dict[str, Any]]]:
    src_bytes = source.encode("utf-8")
    parser = tree_sitter.Parser(_JS_LANGUAGE)
    tree = parser.parse(src_bytes)
    root = tree.root_node

    has_err, _ = _has_syntax_errors(root)
    imports = _collect_imports(root, src_bytes, rel_path)
    module_fq = f"js:{rel_path}"
    symbols: list[dict[str, Any]] = [
        _make_symbol(
            fq_name=module_fq,
            class_name=rel_path,
            symbol_name=posixpath.basename(rel_path),
            kind="js_module",
            rel_path=rel_path,
            start_line=1,
            end_line=max(1, len(source.splitlines())),
        )
    ]
    call_edges: list[dict[str, Any]] = []
    is_api_file = "/api/" in rel_path.replace("\\", "/") or rel_path.startswith("api/")

    extracted_any = False

    for child in root.children:
        # Route arrays in router/*.js
        if child.type in ("lexical_declaration", "variable_declaration"):
            for decl in child.children:
                if decl.type != "variable_declarator":
                    continue
                name_n = decl.child_by_field_name("name")
                val_n = decl.child_by_field_name("value")
                if name_n is not None and val_n is not None:
                    var_name = _node_text(name_n, src_bytes)
                    if val_n.type == "array" and "route" in var_name.lower():
                        _extract_routes_from_array(
                            val_n, src_bytes, rel_path, "", imports, symbols, call_edges
                        )
                        extracted_any = True

        if child.type == "export_statement":
            for sub in child.children:
                if sub.type == "function_declaration":
                    fn_name_n = sub.child_by_field_name("name")
                    body_n = sub.child_by_field_name("body")
                    if fn_name_n is not None:
                        fn_name = _node_text(fn_name_n, src_bytes)
                        fn_fq = f"{module_fq}#{fn_name}"
                        anns: list[str] = []
                        if body_n is not None:
                            _scan_calls_in_node(
                                body_n, src_bytes, fn_fq, module_fq, rel_path, 0, imports, call_edges, anns
                            )
                        kind = "api_func" if (is_api_file or any(a.startswith("HTTP ") for a in anns)) else "js_func"
                        symbols.append(
                            _make_symbol(
                                fq_name=fn_fq,
                                class_name=rel_path,
                                symbol_name=fn_name,
                                kind=kind,
                                rel_path=rel_path,
                                start_line=sub.start_point[0] + 1,
                                end_line=sub.end_point[0] + 1,
                                annotations=anns,
                                signature=f"{fn_name}()",
                            )
                        )
                        extracted_any = True
                elif sub.type in ("lexical_declaration", "variable_declaration"):
                    for decl in sub.children:
                        if decl.type != "variable_declarator":
                            continue
                        name_n = decl.child_by_field_name("name")
                        val_n = decl.child_by_field_name("value")
                        if name_n is not None and val_n is not None and val_n.type in ("arrow_function", "function_expression"):
                            fn_name = _node_text(name_n, src_bytes)
                            fn_fq = f"{module_fq}#{fn_name}"
                            anns = []
                            body_n = val_n.child_by_field_name("body")
                            if body_n is not None:
                                _scan_calls_in_node(
                                    body_n, src_bytes, fn_fq, module_fq, rel_path, 0, imports, call_edges, anns
                                )
                            kind = "api_func" if (is_api_file or any(a.startswith("HTTP ") for a in anns)) else "js_func"
                            symbols.append(
                                _make_symbol(
                                    fq_name=fn_fq,
                                    class_name=rel_path,
                                    symbol_name=fn_name,
                                    kind=kind,
                                    rel_path=rel_path,
                                    start_line=decl.start_point[0] + 1,
                                    end_line=decl.end_point[0] + 1,
                                    annotations=anns,
                                    signature=f"{fn_name}()",
                                )
                            )
                            extracted_any = True
                elif sub.type == "object":
                    # export default { fn() {} }
                    for pair in sub.children:
                        fn_name = None
                        body_n = None
                        if pair.type == "method_definition":
                            n_node = pair.child_by_field_name("name")
                            body_n = pair.child_by_field_name("body")
                            if n_node is not None:
                                fn_name = _node_text(n_node, src_bytes)
                        elif pair.type == "pair":
                            k_n = pair.child_by_field_name("key")
                            v_n = pair.child_by_field_name("value")
                            if k_n is not None and v_n is not None and v_n.type in ("arrow_function", "function_expression"):
                                fn_name = _strip_quotes(_node_text(k_n, src_bytes))
                                body_n = v_n.child_by_field_name("body")
                        if fn_name:
                            fn_fq = f"{module_fq}#{fn_name}"
                            anns = []
                            if body_n is not None:
                                _scan_calls_in_node(
                                    body_n, src_bytes, fn_fq, module_fq, rel_path, 0, imports, call_edges, anns
                                )
                            kind = "api_func" if (is_api_file or any(a.startswith("HTTP ") for a in anns)) else "js_func"
                            symbols.append(
                                _make_symbol(
                                    fq_name=fn_fq,
                                    class_name=rel_path,
                                    symbol_name=fn_name,
                                    kind=kind,
                                    rel_path=rel_path,
                                    start_line=pair.start_point[0] + 1,
                                    end_line=pair.end_point[0] + 1,
                                    annotations=anns,
                                    signature=f"{fn_name}()",
                                )
                            )
                            extracted_any = True

    if has_err and source.strip() and not extracted_any and not imports:
        return False, "syntax error in js module", symbols, call_edges
    return True, "", symbols, call_edges


def parse_vue_js_source(source: str, rel_path: str) -> dict[str, Any]:
    """Parse a .vue or .js source string into code_graph symbols and call_edges."""
    norm_rel = rel_path.replace("\\", "/")
    is_vue = norm_rel.lower().endswith(".vue")
    lang = "vue" if is_vue else "js"

    if not is_vue:
        ok, err, symbols, call_edges = _parse_js_module(source, norm_rel)
        return {
            "ok": ok,
            "error": err,
            "rel_path": norm_rel,
            "lang": lang,
            "symbols": symbols,
            "implements": [],
            "call_edges": call_edges,
            "table_refs": [],
        }

    blocks = extract_vue_blocks(source)
    if isinstance(blocks, dict):
        template = blocks.get("template", "") or ""
        template_start_line = int(blocks.get("template_start_line", 1) or 1)
        script = blocks.get("script", "") or ""
        script_start_line = int(blocks.get("script_start_line", 1) or 1)
    else:
        template = getattr(blocks, "template", "") or ""
        template_start_line = int(getattr(blocks, "template_start_line", 1) or 1)
        script = getattr(blocks, "script", "") or ""
        script_start_line = int(getattr(blocks, "script_start_line", 1) or 1)

    page_fq = f"vue:{norm_rel}"
    symbols: list[dict[str, Any]] = [
        _make_symbol(
            fq_name=page_fq,
            class_name=norm_rel,
            symbol_name=posixpath.basename(norm_rel),
            kind="vue_page",
            rel_path=norm_rel,
            start_line=1,
            end_line=max(1, len(source.splitlines())),
        )
    ]
    call_edges: list[dict[str, Any]] = []

    if template.strip():
        tpl_res = parse_vue_template_actions(
            template, norm_rel, page_fq, start_line=template_start_line
        )
        if isinstance(tpl_res, tuple) and len(tpl_res) == 2:
            tpl_symbols, tpl_edges = tpl_res
            symbols.extend(tpl_symbols)
            call_edges.extend(tpl_edges)
        elif isinstance(tpl_res, dict):
            symbols.extend(tpl_res.get("symbols", []))
            call_edges.extend(tpl_res.get("call_edges", []))

    ok = True
    err = ""
    if script.strip():
        ok, err = _parse_vue_script(
            script, norm_rel, script_start_line - 1, page_fq, symbols, call_edges
        )

    return {
        "ok": ok,
        "error": err,
        "rel_path": norm_rel,
        "lang": lang,
        "symbols": symbols,
        "implements": [],
        "call_edges": call_edges,
        "table_refs": [],
    }


def parse_vue_js_file(path: str | Path, rel_path: str) -> dict[str, Any]:
    """Read and parse a .vue or .js file."""
    file_path = Path(path)
    try:
        source = file_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        norm_rel = rel_path.replace("\\", "/")
        lang = "vue" if norm_rel.lower().endswith(".vue") else "js"
        return {
            "ok": False,
            "error": str(exc),
            "rel_path": norm_rel,
            "lang": lang,
            "symbols": [],
            "implements": [],
            "call_edges": [],
            "table_refs": [],
        }
    return parse_vue_js_source(source, rel_path)
