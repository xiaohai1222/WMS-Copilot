"""Markdown 标题结构化 Parent-Child 父子分块、精确字符偏移定位与中英混合业务编码分词。"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import jieba

# 静默 jieba 启动词典加载日志
jieba.setLogLevel(logging.WARNING)

# 业务编码/编号/数字金额模式（防止 BOX-M、SKU-WH-9001、BILLING_ADJUST、4PX 等被 jieba 切碎）
_CODE_TOKEN_RE = re.compile(r"[A-Za-z0-9]+(?:[-_.][A-Za-z0-9]+)*")
_CHINESE_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+?)\s*$")
_META_CATEGORY_RE = re.compile(r"业务分类[：:]\s*([A-Z0-9_]+)")
_META_VERSION_RE = re.compile(r"生效版本[：:]\s*([A-Za-z0-9._-]+)")
_META_DOC_CODE_RE = re.compile(r"文档编号[：:]\s*([A-Za-z0-9._-]+)")

_STOPWORDS = frozenset(
    {
        "的", "了", "和", "与", "或", "及", "在", "是", "为", "对", "将", "由", "按",
        "被", "等", "以", "可", "须", "应", "若", "则", "但", "并", "且", "如", "时",
        "中", "上", "下", "内", "后", "前", "个", "条", "项", "该", "本", "其", "之",
    }
)


@dataclass(slots=True)
class ParsedDocument:
    """解析后的知识库文档元信息。"""

    doc_key: str
    doc_title: str
    category: str
    version: str
    raw_content: str
    doc_code: str = ""


@dataclass(slots=True)
class ChunkDraft:
    """待写入 kb_chunks 的父子切片草稿（char_start/char_end 严格锚定 raw_content）。"""

    chunk_uid: str
    doc_key: str
    doc_title: str
    section_title: str
    parent_content: str
    child_content: str
    embedding_text: str
    char_start: int
    char_end: int
    fts_tokens: str
    metadata: dict[str, Any] = field(default_factory=dict)


def tokenize_for_bm25(text: str) -> list[str]:
    """中英混合业务分词：完整保留英文/数字/连字符/下划线业务编码，中文走 jieba 搜索引擎模式。"""
    if not text:
        return []

    tokens: list[str] = []

    # 1. 提取完整业务编码与关键数字（如 BOX-M、SKU-WH-9001、BILLING_ADJUST、4PX、300.00）
    for match in _CODE_TOKEN_RE.finditer(text):
        raw_tok = match.group(0).lower()
        tokens.append(raw_tok)
        # 若编码包含 - 或 _，同时补充其子段（如 box-m -> box, m；sku_unmapped -> sku, unmapped）
        if "-" in raw_tok or "_" in raw_tok:
            for part in re.split(r"[-_]+", raw_tok):
                if len(part) >= 2:
                    tokens.append(part)

    # 2. 对中文片段使用搜索引擎模式分词，提高精准短语与长词召回
    for match in _CHINESE_RUN_RE.finditer(text):
        segment = match.group(0)
        for word in jieba.cut_for_search(segment):
            w = word.strip()
            if w and w not in _STOPWORDS:
                tokens.append(w)

    return tokens


def parse_markdown_file(file_path: Path) -> ParsedDocument:
    """读取并解析 Markdown 规则文档的标题、分类与版本元数据。"""
    raw_content = file_path.read_text(encoding="utf-8")
    doc_key = file_path.stem

    doc_title = doc_key
    for line in raw_content.splitlines():
        m = _HEADING_RE.match(line)
        if m and len(m.group(1)) == 1:
            doc_title = m.group(2).strip()
            break

    category_match = _META_CATEGORY_RE.search(raw_content)
    version_match = _META_VERSION_RE.search(raw_content)
    code_match = _META_DOC_CODE_RE.search(raw_content)

    return ParsedDocument(
        doc_key=doc_key,
        doc_title=doc_title,
        category=category_match.group(1) if category_match else "GENERAL_SOP",
        version=version_match.group(1) if version_match else "v1.0",
        raw_content=raw_content,
        doc_code=code_match.group(1) if code_match else doc_key.upper(),
    )


def _split_section_into_child_spans(
    raw_content: str,
    body_start: int,
    body_end: int,
    max_chars: int,
    overlap_chars: int,
) -> list[tuple[int, int]]:
    """在 [body_start, body_end) 原文区间内按段落/换行自然切分，返回严格对齐 raw_content 的起止偏移。"""
    section_text = raw_content[body_start:body_end]
    stripped_len = len(section_text.strip())
    if stripped_len == 0:
        return []

    # 去掉首尾空白的真实区间
    lead_ws = len(section_text) - len(section_text.lstrip())
    trail_ws = len(section_text) - len(section_text.rstrip())
    real_start = body_start + lead_ws
    real_end = body_end - trail_ws

    if real_end - real_start <= max_chars:
        return [(real_start, real_end)]

    # 按行定位每个非空文本行的精确原文起止偏移
    line_spans: list[tuple[int, int]] = []
    cursor = real_start
    for line in raw_content[real_start:real_end].splitlines(keepends=True):
        line_start = cursor
        line_end = cursor + len(line)
        cursor = line_end
        if line.strip():
            l_ws = len(line) - len(line.lstrip())
            r_ws = len(line) - len(line.rstrip())
            line_spans.append((line_start + l_ws, line_end - r_ws))

    if not line_spans:
        return [(real_start, real_end)]

    spans: list[tuple[int, int]] = []
    idx = 0
    while idx < len(line_spans):
        chunk_start = line_spans[idx][0]
        chunk_end = line_spans[idx][1]
        next_idx = idx + 1

        # 如果单行本身超过 max_chars，按标点切分该行
        if chunk_end - chunk_start > max_chars:
            sub_cursor = chunk_start
            while sub_cursor < chunk_end:
                target_end = min(sub_cursor + max_chars, chunk_end)
                if target_end < chunk_end:
                    window = raw_content[sub_cursor:target_end]
                    # 优先在句号/分号/换行处断开
                    split_pos = max(
                        window.rfind("。"),
                        window.rfind("；"),
                        window.rfind("！"),
                        window.rfind("？"),
                    )
                    if split_pos > max_chars // 2:
                        target_end = sub_cursor + split_pos + 1
                sub_slice = raw_content[sub_cursor:target_end]
                s_lead = len(sub_slice) - len(sub_slice.lstrip())
                s_trail = len(sub_slice) - len(sub_slice.rstrip())
                if target_end - s_trail > sub_cursor + s_lead:
                    spans.append((sub_cursor + s_lead, target_end - s_trail))
                if target_end >= chunk_end:
                    break
                sub_cursor = max(sub_cursor + 1, target_end - overlap_chars)
            idx = next_idx
            continue

        # 尽量合并多行直至逼近 max_chars
        while next_idx < len(line_spans):
            candidate_end = line_spans[next_idx][1]
            if candidate_end - chunk_start <= max_chars:
                chunk_end = candidate_end
                next_idx += 1
            else:
                break

        spans.append((chunk_start, chunk_end))
        if next_idx >= len(line_spans):
            break

        # 轻量行级重叠：回退 1 行作为上下文衔接（确保向前推进避免死循环）
        if overlap_chars > 0 and next_idx - 1 > idx:
            prev_line_len = line_spans[next_idx - 1][1] - line_spans[next_idx - 1][0]
            if prev_line_len <= overlap_chars * 2:
                idx = next_idx - 1
            else:
                idx = next_idx
        else:
            idx = next_idx

    return spans


def build_parent_child_chunks(
    doc: ParsedDocument,
    child_max_chars: int = 280,
    child_overlap_chars: int = 40,
) -> list[ChunkDraft]:
    """按 Markdown 标题层级（## / ###）生成 Parent-Child 分块，严格保持 char_start/char_end 原文偏移。"""
    raw = doc.raw_content
    lines = raw.splitlines(keepends=True)

    # 定位所有 ## 和 ### 标题行在原文中的字节/字符位置
    headings: list[tuple[int, int, int, str]] = []  # (line_start, line_end, level, title)
    offset = 0
    for line in lines:
        m = _HEADING_RE.match(line.rstrip("\r\n"))
        if m:
            level = len(m.group(1))
            if level in (2, 3):
                headings.append((offset, offset + len(line), level, m.group(2).strip()))
        offset += len(line)

    # 构建叶级小节列表：(section_path, parent_start, parent_end, body_start, body_end)
    sections: list[tuple[str, int, int, int, int]] = []
    if not headings:
        sections.append((doc.doc_title, 0, len(raw), 0, len(raw)))
    else:
        current_h2 = ""
        for i, (h_start, h_end, level, title) in enumerate(headings):
            next_start = headings[i + 1][0] if i + 1 < len(headings) else len(raw)
            if level == 2:
                current_h2 = title
                # 若 ## 后面紧跟 ###（中间没有实质正文），跳过空壳父标题，留给 ### 节点承载
                body_between = raw[h_end:next_start].strip()
                if not body_between:
                    continue
                section_path = title
            else:
                section_path = f"{current_h2} > {title}" if current_h2 else title

            sections.append((section_path, h_start, next_start, h_end, next_start))

    drafts: list[ChunkDraft] = []
    seq = 0
    for sec_idx, (section_path, p_start, p_end, b_start, b_end) in enumerate(sections, start=1):
        parent_text = raw[p_start:p_end].strip()
        if not parent_text:
            continue

        child_spans = _split_section_into_child_spans(
            raw_content=raw,
            body_start=b_start,
            body_end=b_end,
            max_chars=child_max_chars,
            overlap_chars=child_overlap_chars,
        )

        # 若小节只有标题没有正文则跳过
        if not child_spans:
            continue

        for child_idx, (c_start, c_end) in enumerate(child_spans, start=1):
            seq += 1
            child_text = raw[c_start:c_end]
            # 上下文增强文本（仅用于向量化与 BM25 索引，消除代词歧义；原文偏移仍锚定 child_text）
            embedding_text = f"文档：{doc.doc_title}\n章节：{section_path}\n内容：{child_text}"
            fts_tokens = " ".join(tokenize_for_bm25(embedding_text))
            chunk_uid = f"{doc.doc_key}_s{sec_idx:02d}_c{child_idx:02d}"

            drafts.append(
                ChunkDraft(
                    chunk_uid=chunk_uid,
                    doc_key=doc.doc_key,
                    doc_title=doc.doc_title,
                    section_title=section_path,
                    parent_content=parent_text,
                    child_content=child_text,
                    embedding_text=embedding_text,
                    char_start=c_start,
                    char_end=c_end,
                    fts_tokens=fts_tokens,
                    metadata={
                        "doc_key": doc.doc_key,
                        "doc_code": doc.doc_code,
                        "category": doc.category,
                        "version": doc.version,
                        "section_index": sec_idx,
                        "child_index": child_idx,
                        "global_seq": seq,
                    },
                )
            )

    return drafts
