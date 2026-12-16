"""Vue SFC template block extraction and template-action edge parsing."""

from __future__ import annotations

import re
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

_OPEN_TEMPLATE_RE = re.compile(r"<template(\s[^>]*)?>", re.IGNORECASE)
_CLOSE_TEMPLATE_RE = re.compile(r"</template\s*>", re.IGNORECASE)
_OPEN_SCRIPT_RE = re.compile(r"<script(\s[^>]*)?>", re.IGNORECASE)
_CLOSE_SCRIPT_RE = re.compile(r"</script\s*>", re.IGNORECASE)

_AT_EVENTS = frozenset({"click", "change", "submit", "select"})
_VOID_TAGS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)

# 纯赋值（非比较）：dialogVisible = true
_ASSIGN_RE = re.compile(r"(?<![!<>=])=(?!=)")
# handleAudit(...) / showDialog / this.handleAudit(...)
_HANDLER_RE = re.compile(
    r"^\s*(?:this\.)?([A-Za-z_$][\w$]*)\s*(?:\(|$)",
)
_SKIP_HANDLERS = frozenset(
    {
        "true",
        "false",
        "null",
        "undefined",
        "void",
        "typeof",
        "new",
        "delete",
        "if",
        "else",
        "return",
        "await",
        "async",
        "function",
        "const",
        "let",
        "var",
    }
)


def extract_vue_blocks(source: str) -> dict[str, Any]:
    """Extract outermost ``<template>`` / ``<script>`` blocks from a Vue SFC.

    Template matching uses open/close tag depth so nested
    ``<template slot-scope>`` / ``<template #header>`` do not truncate the block.
    """
    result: dict[str, Any] = {
        "template": "",
        "template_start_line": 0,
        "script": "",
        "script_start_line": 0,
    }
    if not source:
        return result

    open_m = _OPEN_TEMPLATE_RE.search(source)
    if open_m:
        depth = 1
        content_start = open_m.end()
        pos = content_start
        while pos < len(source) and depth > 0:
            next_open = _OPEN_TEMPLATE_RE.search(source, pos)
            next_close = _CLOSE_TEMPLATE_RE.search(source, pos)
            if next_close is None:
                break
            if next_open is not None and next_open.start() < next_close.start():
                depth += 1
                pos = next_open.end()
                continue
            depth -= 1
            if depth == 0:
                result["template"] = source[content_start : next_close.start()]
                result["template_start_line"] = source.count("\n", 0, content_start) + 1
                break
            pos = next_close.end()

    script_open = _OPEN_SCRIPT_RE.search(source)
    if script_open:
        script_close = _CLOSE_SCRIPT_RE.search(source, script_open.end())
        if script_close:
            result["script"] = source[script_open.end() : script_close.start()]
            result["script_start_line"] = source.count("\n", 0, script_open.end()) + 1

    return result


def _normalize_label(text: str) -> str:
    collapsed = re.sub(r"\s+", " ", text or "").strip()
    if len(collapsed) > 80:
        return collapsed[:80]
    return collapsed


def _event_from_attr(attr_name: str) -> str | None:
    """Return event name (without modifiers) if attr is a tracked Vue listener."""
    name = (attr_name or "").lower()
    if name.startswith("@"):
        event = name[1:].split(".", 1)[0]
        return event if event in _AT_EVENTS else None
    if name.startswith("v-on:"):
        event = name[5:].split(".", 1)[0]
        return event or None
    return None


def _extract_handler(expr: str) -> str | None:
    """Extract a clear method name; skip assignments / ambiguous expressions."""
    raw = (expr or "").strip()
    if not raw:
        return None
    if _ASSIGN_RE.search(raw):
        return None
    # 动态/复杂表达式：字面量、取反等不强连
    if raw[0] in "([`'\"!" or raw.startswith("~"):
        return None
    match = _HANDLER_RE.match(raw)
    if not match:
        return None
    name = match.group(1)
    after_name = raw[match.start(1) + len(name) :].lstrip()
    # 仅接受裸方法名或明确调用；`foo ? bar : baz` 等一律丢弃
    if after_name and not after_name.startswith("("):
        return None
    if name in _SKIP_HANDLERS or name.startswith("$"):
        return None
    return name


class _VueTemplateActionParser(HTMLParser):
    def __init__(self, rel_path: str, page_fq: str, start_line: int) -> None:
        super().__init__(convert_charrefs=True)
        self.rel_path = rel_path
        self.page_fq = page_fq
        self.start_line = start_line
        self.class_name = Path(rel_path).stem
        self.symbols: list[dict[str, Any]] = []
        self.call_edges: list[dict[str, Any]] = []
        self._stack: list[dict[str, Any]] = []

    def _line_no(self) -> int:
        return self.start_line + self.getpos()[0] - 1

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._push(tag, attrs, self._line_no())
        if tag.lower() in _VOID_TAGS:
            frame = self._stack.pop()
            self._emit_frame(frame)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._push(tag, attrs, self._line_no())
        frame = self._stack.pop()
        self._emit_frame(frame)

    def handle_endtag(self, tag: str) -> None:
        target = tag.lower()
        while self._stack:
            frame = self._stack.pop()
            self._emit_frame(frame)
            if frame["tag"] == target:
                break

    def handle_data(self, data: str) -> None:
        if self._stack and data:
            self._stack[-1]["texts"].append(data)

    def _push(self, tag: str, attrs: list[tuple[str, str | None]], line_no: int) -> None:
        attr_map = {k: (v or "") for k, v in attrs}
        events: list[tuple[str, str, str]] = []
        for name, value in attrs:
            event = _event_from_attr(name)
            if event and value is not None and str(value).strip():
                events.append((event, name, str(value)))
        self._stack.append(
            {
                "tag": tag.lower(),
                "events": events,
                "texts": [],
                "label_fallback": attr_map.get("title") or attr_map.get("label") or "",
                "line_no": line_no,
            }
        )

    def _emit_frame(self, frame: dict[str, Any]) -> None:
        text = "".join(frame["texts"])
        if self._stack:
            self._stack[-1]["texts"].append(text)
        label = _normalize_label(text) or _normalize_label(frame["label_fallback"])
        for event_name, raw_attr, raw_expr in frame["events"]:
            handler = _extract_handler(raw_expr)
            if not handler:
                continue
            line_no = int(frame["line_no"])
            fq_name = f"{self.page_fq}#action:{line_no}:{handler}"
            self.symbols.append(
                {
                    "fq_name": fq_name,
                    "class_name": self.class_name,
                    "symbol_name": handler,
                    "kind": "template_action",
                    "rel_path": self.rel_path,
                    "start_line": line_no,
                    "end_line": line_no,
                    "annotations": [f"event:{event_name}", f"label:{label}"],
                    "signature": f'<{frame["tag"]} {raw_attr}="{raw_expr}">',
                }
            )
            self.call_edges.append(
                {
                    "caller_fq": fq_name,
                    "callee_name": handler,
                    "callee_fq_hint": f"{self.page_fq}#{handler}",
                    "rel_path": self.rel_path,
                    "line_no": line_no,
                    "edge_kind": "template_to_method",
                    "confidence": "template_ast",
                }
            )


def parse_vue_template_actions(
    template_source: str,
    rel_path: str,
    page_fq: str,
    start_line: int = 1,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Parse Vue template markup for click/change-style actions → method edges."""
    parser = _VueTemplateActionParser(rel_path, page_fq, start_line)
    try:
        parser.feed(template_source or "")
        parser.close()
    except Exception:
        # 容错：残缺模板仍返回已提取结果
        pass
    # 未闭合标签：收尾弹出
    while parser._stack:
        parser._emit_frame(parser._stack.pop())
    return parser.symbols, parser.call_edges
