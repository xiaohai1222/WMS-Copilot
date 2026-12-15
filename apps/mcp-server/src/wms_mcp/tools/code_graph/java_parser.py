"""基于 tree-sitter-java 的 Java AST 解析器，提取类、接口、方法、注解与调用边。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import tree_sitter
import tree_sitter_java

_JAVA_LANGUAGE = tree_sitter.Language(tree_sitter_java.language())

_TRACKED_ANNOTATIONS = {
    "RequestMapping",
    "GetMapping",
    "PostMapping",
    "PutMapping",
    "DeleteMapping",
    "Scheduled",
    "Async",
    "DS",
    "Transactional",
}

_HTTP_ANNOTATIONS = {
    "RequestMapping",
    "GetMapping",
    "PostMapping",
    "PutMapping",
    "DeleteMapping",
}


def _node_text(node: tree_sitter.Node | None, source_bytes: bytes) -> str:
    if node is None:
        return ""
    return source_bytes[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _extract_annotations(node: tree_sitter.Node, source_bytes: bytes) -> list[str]:
    """从 modifiers 子节点中提取关注的注解文本。"""
    annotations: list[str] = []
    for child in node.children:
        if child.type != "modifiers":
            continue
        for mod in child.children:
            if mod.type in ("marker_annotation", "annotation"):
                text = _node_text(mod, source_bytes).strip()
                name = text.lstrip("@").split("(", 1)[0].strip()
                simple_name = name.rsplit(".", 1)[-1]
                if simple_name in _TRACKED_ANNOTATIONS:
                    annotations.append(text)
    return annotations


def _classify_method_kind(annotations: list[str]) -> str:
    simple_names = {ann.lstrip("@").split("(", 1)[0].strip().rsplit(".", 1)[-1] for ann in annotations}
    if simple_names & _HTTP_ANNOTATIONS:
        return "http_endpoint"
    if "Scheduled" in simple_names:
        return "scheduled_task"
    if "Async" in simple_names:
        return "async_task"
    return "method"


def _extract_field_types(class_body: tree_sitter.Node, source_bytes: bytes) -> dict[str, str]:
    """提取类字段的 field_name -> TypeName 映射。"""
    field_types: dict[str, str] = {}
    for child in class_body.children:
        if child.type != "field_declaration":
            continue
        type_node = child.child_by_field_name("type")
        type_name = _node_text(type_node, source_bytes).split("<", 1)[0].strip()
        if not type_name:
            continue
        for sub in child.children:
            if sub.type == "variable_declarator":
                name_node = sub.child_by_field_name("name")
                field_name = _node_text(name_node, source_bytes).strip()
                if field_name:
                    field_types[field_name] = type_name
    return field_types


def _extract_param_types(method_node: tree_sitter.Node, source_bytes: bytes) -> dict[str, str]:
    """提取方法参数的 param_name -> TypeName 映射。"""
    param_types: dict[str, str] = {}
    params_node = method_node.child_by_field_name("parameters")
    if params_node is None:
        return param_types
    for child in params_node.children:
        if child.type not in ("formal_parameter", "spread_parameter"):
            continue
        type_node = child.child_by_field_name("type")
        name_node = child.child_by_field_name("name")
        type_name = _node_text(type_node, source_bytes).split("<", 1)[0].strip()
        param_name = _node_text(name_node, source_bytes).strip()
        if type_name and param_name:
            param_types[param_name] = type_name
    return param_types


def _extract_method_signature(method_node: tree_sitter.Node, source_bytes: bytes) -> str:
    """提取不含方法体的方法签名。"""
    body_node = method_node.child_by_field_name("body")
    end_byte = body_node.start_byte if body_node is not None else method_node.end_byte
    raw = source_bytes[method_node.start_byte : end_byte].decode("utf-8", errors="replace")
    return " ".join(raw.rstrip(" ;{").split())


def _collect_call_edges(
    body_node: tree_sitter.Node | None,
    source_bytes: bytes,
    caller_fq: str,
    rel_path: str,
    type_map: dict[str, str],
    current_class: str,
) -> list[dict[str, Any]]:
    """递归遍历方法体，提取 method_invocation 调用边。"""
    if body_node is None:
        return []
    edges: list[dict[str, Any]] = []
    stack: list[tree_sitter.Node] = [body_node]
    while stack:
        node = stack.pop()
        if node.type == "method_invocation":
            name_node = node.child_by_field_name("name")
            obj_node = node.child_by_field_name("object")
            callee_name = _node_text(name_node, source_bytes).strip()
            receiver_name = _node_text(obj_node, source_bytes).strip()
            if callee_name:
                if not receiver_name or receiver_name == "this":
                    receiver_type = current_class
                else:
                    base_receiver = receiver_name.split(".", 1)[0].split("(", 1)[0].strip()
                    receiver_type = type_map.get(base_receiver, "")
                    if not receiver_type and base_receiver[:1].isupper():
                        receiver_type = base_receiver

                callee_fq_hint = f"{receiver_type}.{callee_name}" if receiver_type else callee_name
                confidence = "exact" if receiver_type else "name_only"
                edges.append(
                    {
                        "caller_fq": caller_fq,
                        "callee_name": callee_name,
                        "receiver_name": receiver_name,
                        "receiver_type": receiver_type,
                        "callee_fq_hint": callee_fq_hint,
                        "rel_path": rel_path,
                        "line_no": node.start_point[0] + 1,
                        "edge_kind": "method_call",
                        "confidence": confidence,
                    }
                )
        for child in reversed(node.children):
            stack.append(child)
    return edges


def parse_java_source(source: str, rel_path: str) -> dict[str, Any]:
    """解析 Java 源码字符串，返回符号、实现关系与调用边。"""
    try:
        parser = tree_sitter.Parser(_JAVA_LANGUAGE)
        source_bytes = source.encode("utf-8")
        tree = parser.parse(source_bytes)
        root = tree.root_node

        package_name = ""
        symbols: list[dict[str, Any]] = []
        implements: list[dict[str, str]] = []
        call_edges: list[dict[str, Any]] = []

        for child in root.children:
            if child.type == "package_declaration":
                pkg_text = _node_text(child, source_bytes)
                package_name = pkg_text.replace("package", "", 1).rstrip(";").strip()
                break

        def _visit_type(type_node: tree_sitter.Node, outer_fq: str = "") -> None:
            is_interface = type_node.type == "interface_declaration"
            kind = "interface" if is_interface else "class"
            name_node = type_node.child_by_field_name("name")
            class_name = _node_text(name_node, source_bytes).strip()
            if not class_name:
                return

            if outer_fq:
                class_fq = f"{outer_fq}.{class_name}"
            elif package_name:
                class_fq = f"{package_name}.{class_name}"
            else:
                class_fq = class_name

            class_annotations = _extract_annotations(type_node, source_bytes)
            symbols.append(
                {
                    "fq_name": class_fq,
                    "class_name": class_name,
                    "symbol_name": class_name,
                    "kind": kind,
                    "rel_path": rel_path,
                    "start_line": type_node.start_point[0] + 1,
                    "end_line": type_node.end_point[0] + 1,
                    "annotations": class_annotations,
                    "signature": f"{kind} {class_name}",
                }
            )

            if not is_interface:
                interfaces_node = type_node.child_by_field_name("interfaces")
                if interfaces_node is not None:
                    type_nodes = []
                    for sub in interfaces_node.children:
                        if sub.type == "type_list":
                            type_nodes.extend(sub.children)
                        else:
                            type_nodes.append(sub)
                    for sub in type_nodes:
                        if sub.type in ("type_identifier", "generic_type", "scoped_type_identifier"):
                            iface_name = _node_text(sub, source_bytes).split("<", 1)[0].strip()
                            if iface_name:
                                implements.append(
                                    {
                                        "interface_name": iface_name,
                                        "impl_class": class_name,
                                        "impl_fq": class_fq,
                                    }
                                )

            body_node = type_node.child_by_field_name("body")
            if body_node is None:
                return

            field_types = _extract_field_types(body_node, source_bytes)
            for member in body_node.children:
                if member.type in ("class_declaration", "interface_declaration"):
                    _visit_type(member, outer_fq=class_fq)
                elif member.type == "method_declaration":
                    m_name_node = member.child_by_field_name("name")
                    method_name = _node_text(m_name_node, source_bytes).strip()
                    if not method_name:
                        continue
                    method_fq = f"{class_fq}.{method_name}"
                    m_annotations = _extract_annotations(member, source_bytes)
                    m_kind = _classify_method_kind(m_annotations)
                    m_sig = _extract_method_signature(member, source_bytes)
                    symbols.append(
                        {
                            "fq_name": method_fq,
                            "class_name": class_name,
                            "symbol_name": method_name,
                            "kind": m_kind,
                            "rel_path": rel_path,
                            "start_line": member.start_point[0] + 1,
                            "end_line": member.end_point[0] + 1,
                            "annotations": m_annotations,
                            "signature": m_sig,
                        }
                    )
                    param_types = _extract_param_types(member, source_bytes)
                    merged_types = {**field_types, **param_types}
                    m_body = member.child_by_field_name("body")
                    call_edges.extend(
                        _collect_call_edges(
                            body_node=m_body,
                            source_bytes=source_bytes,
                            caller_fq=method_fq,
                            rel_path=rel_path,
                            type_map=merged_types,
                            current_class=class_name,
                        )
                    )

        for child in root.children:
            if child.type in ("class_declaration", "interface_declaration"):
                _visit_type(child)

        return {
            "ok": True,
            "error": "",
            "rel_path": rel_path,
            "package": package_name,
            "symbols": symbols,
            "implements": implements,
            "call_edges": call_edges,
        }
    except Exception as exc:
        return {
            "ok": False,
            "error": str(exc),
            "rel_path": rel_path,
            "package": "",
            "symbols": [],
            "implements": [],
            "call_edges": [],
        }


def parse_java_file(path: str | Path, rel_path: str) -> dict[str, Any]:
    """读取本地 Java 文件并调用 parse_java_source 解析。"""
    try:
        source = Path(path).read_text(encoding="utf-8", errors="replace")
    except Exception as exc:
        return {
            "ok": False,
            "error": f"读取文件失败: {exc}",
            "rel_path": rel_path,
            "package": "",
            "symbols": [],
            "implements": [],
            "call_edges": [],
        }
    return parse_java_source(source, rel_path)
