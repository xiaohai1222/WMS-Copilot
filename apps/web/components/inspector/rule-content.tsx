"use client";

import { Fragment, type ReactNode } from "react";
import { cn } from "@/lib/utils";

type Block =
  | { kind: "heading"; text: string }
  | { kind: "paragraph"; text: string }
  | { kind: "list"; items: string[] };

/** 去掉裸露标题符与多余加粗星号，保留可读正文。 */
export function cleanRuleText(source: string): string {
  return source
    .replace(/\r\n/g, "\n")
    .replace(/^#{1,6}\s*/gm, "")
    .replace(/\*{3,}/g, "**")
    .replace(/[ \t]+\n/g, "\n")
    .trim();
}

function isSectionHeading(line: string): boolean {
  if (line.length > 48 || line.includes("。")) return false;
  if (/^(典型根因|处理步骤|适用场景|规则说明|注意事项|边界说明|运营操作)/.test(line)) return true;
  // 仅把「2.3 小节」这类多级编号当标题，避免把「1. 列表项」误判
  if (/^\d+\.\d+(?:\.\d+)*\s+\S+/.test(line)) return true;
  if (/^[一二三四五六七八九十]+[、.．]\s*\S+/.test(line)) return true;
  return false;
}

function parseBlocks(source: string): Block[] {
  const lines = cleanRuleText(source).split("\n");
  const blocks: Block[] = [];
  let paragraph: string[] = [];
  let listItems: string[] = [];

  const flushParagraph = () => {
    if (paragraph.length === 0) return;
    blocks.push({ kind: "paragraph", text: paragraph.join("\n").trim() });
    paragraph = [];
  };

  const flushList = () => {
    if (listItems.length === 0) return;
    blocks.push({ kind: "list", items: listItems });
    listItems = [];
  };

  for (const raw of lines) {
    const line = raw.trim();
    if (!line) {
      flushParagraph();
      flushList();
      continue;
    }

    const listMatch = /^[-*•]\s+(.+)$/.exec(line) ?? /^\d+[.)、]\s+(.+)$/.exec(line);
    if (listMatch && !isSectionHeading(line)) {
      flushParagraph();
      listItems.push(listMatch[1]);
      continue;
    }

    flushList();
    if (isSectionHeading(line)) {
      flushParagraph();
      blocks.push({
        kind: "heading",
        text: line.replace(/^\*+|\*+$/g, "").replace(/\*\*/g, ""),
      });
      continue;
    }

    paragraph.push(line);
  }

  flushParagraph();
  flushList();
  return blocks;
}

function renderInline(text: string, highlight?: string): ReactNode {
  const nodes: ReactNode[] = [];
  const pattern = /(\*\*[^*]+\*\*|`[^`]+`)/g;
  let cursor = 0;
  let key = 0;

  const pushHighlighted = (chunk: string) => {
    if (!highlight || !chunk.includes(highlight)) {
      nodes.push(<Fragment key={key++}>{chunk}</Fragment>);
      return;
    }
    let from = 0;
    let at = chunk.indexOf(highlight);
    while (at >= 0) {
      if (at > from) nodes.push(<Fragment key={key++}>{chunk.slice(from, at)}</Fragment>);
      nodes.push(
        <mark key={key++} className="rounded-[4px] bg-[#f3ebe0] px-0.5 text-ink">
          {highlight}
        </mark>,
      );
      from = at + highlight.length;
      at = chunk.indexOf(highlight, from);
    }
    if (from < chunk.length) nodes.push(<Fragment key={key++}>{chunk.slice(from)}</Fragment>);
  };

  for (const match of text.matchAll(pattern)) {
    const token = match[0];
    const index = match.index ?? 0;
    if (index > cursor) pushHighlighted(text.slice(cursor, index));
    if (token.startsWith("**")) {
      nodes.push(
        <strong key={key++} className="font-semibold text-ink">
          {renderInline(token.slice(2, -2), highlight)}
        </strong>,
      );
    } else {
      nodes.push(
        <code key={key++} className="rounded bg-fill px-1 py-0.5 font-mono text-[12px] text-ink-2">
          {token.slice(1, -1)}
        </code>,
      );
    }
    cursor = index + token.length;
  }
  if (cursor < text.length) pushHighlighted(text.slice(cursor));
  return nodes;
}

/** 将规则原文清洗为易读中文排版（标题 / 段落 / 列表 + 加粗 / 行内代码）。 */
export function RuleContent({
  content,
  highlight,
  className,
}: {
  content: string;
  highlight?: string;
  className?: string;
}) {
  const blocks = parseBlocks(content);
  const hit = highlight?.trim() || undefined;

  if (blocks.length === 0) {
    return <p className={cn("text-[13px] leading-relaxed text-ink-2", className)}>{content}</p>;
  }

  return (
    <div className={cn("space-y-3 text-[13px] leading-relaxed text-ink-2", className)}>
      {blocks.map((block, index) => {
        if (block.kind === "heading") {
          return (
            <h4 key={index} className="text-[13px] font-semibold tracking-tight text-ink">
              {renderInline(block.text, hit)}
            </h4>
          );
        }
        if (block.kind === "list") {
          return (
            <ul key={index} className="list-disc space-y-1.5 pl-4">
              {block.items.map((item, itemIndex) => (
                <li key={itemIndex}>{renderInline(item, hit)}</li>
              ))}
            </ul>
          );
        }
        return (
          <p key={index} className="whitespace-pre-wrap">
            {renderInline(block.text, hit)}
          </p>
        );
      })}
    </div>
  );
}

const BOUNDARY = /[。！？；\n]/;

/** 将区间扩张到完整句子 / 段落边界，避免拦腰截断。 */
export function expandToSentenceBounds(text: string, start: number, end: number): string {
  let from = Math.max(0, Math.min(start, text.length));
  let to = Math.max(from, Math.min(end, text.length));

  while (from > 0 && !BOUNDARY.test(text[from - 1] ?? "")) from -= 1;
  while (to < text.length && !BOUNDARY.test(text[to - 1] ?? "")) to += 1;

  return text.slice(from, to).trim();
}

/** 优先完整 parent_content；否则在句子边界上展开 child / raw 命中区。 */
export function resolveRuleBody(detail: {
  parent_content: string | null;
  child_content: string;
  raw_content: string;
  char_start: number;
  char_end: number;
}): { body: string; highlight?: string } {
  const highlight = detail.child_content?.trim() || undefined;
  const parent = detail.parent_content?.trim();
  if (parent) return { body: parent, highlight };

  if (highlight && detail.raw_content.includes(highlight)) {
    const at = detail.raw_content.indexOf(highlight);
    return {
      body: expandToSentenceBounds(detail.raw_content, at, at + highlight.length),
      highlight,
    };
  }

  const start = Math.max(0, detail.char_start);
  const end = Math.max(start, detail.char_end);
  if (end > start) {
    return {
      body: expandToSentenceBounds(detail.raw_content, start, end),
      highlight,
    };
  }

  return { body: detail.raw_content.trim(), highlight };
}
