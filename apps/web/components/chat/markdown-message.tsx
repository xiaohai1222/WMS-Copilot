"use client";

import { Children, isValidElement, useRef, useState, type ReactNode } from "react";
import type { Components } from "react-markdown";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { Copy } from "lucide-react";

const TOKEN =
  /((?:CB|TK|YT|YW|4PX)\d{6,}[A-Z0-9]*|SKU-WH-\d+|PENDING_AUDIT|PENDING_DISPATCH|PENDING_SHIP|SHIPPING|COMPLETED|BILLING_ADJUST|LOGISTICS_CLAIM|INVENTORY_REPAIR|SKU_MAPPING_FIX|DELAYED|DELIVERED|UNMAPPED|APPROVED)/g;

function decorate(text: string): ReactNode[] {
  const nodes: ReactNode[] = [];
  const matcher = new RegExp(TOKEN.source, "g");
  let cursor = 0;
  for (const match of text.matchAll(matcher)) {
    const token = match[0];
    const index = match.index ?? 0;
    if (index > cursor) nodes.push(text.slice(cursor, index));
    nodes.push(<code key={`${index}-${token}`}>{token}</code>);
    cursor = index + token.length;
  }
  if (cursor < text.length) nodes.push(text.slice(cursor));
  return nodes;
}

function renderInline(children: ReactNode): ReactNode {
  return Children.map(children, (child) => (typeof child === "string" ? decorate(child) : child));
}

function plainText(node: ReactNode): string {
  if (typeof node === "string" || typeof node === "number") return String(node);
  if (Array.isArray(node)) return node.map(plainText).join("");
  if (isValidElement<{ children?: ReactNode }>(node)) return plainText(node.props.children);
  return "";
}

function QuoteBlock({ children }: { children: ReactNode }) {
  const ref = useRef<HTMLQuoteElement>(null);
  const [copied, setCopied] = useState(false);

  return (
    <div className="quote">
      <blockquote ref={ref}>{children}</blockquote>
      <button
        type="button"
        className="copy"
        aria-label="复制话术"
        title="复制话术"
        onClick={() => {
          const text = ref.current?.textContent ?? "";
          const done = () => {
            setCopied(true);
            window.setTimeout(() => setCopied(false), 1600);
          };
          if (navigator.clipboard) {
            void navigator.clipboard.writeText(text).then(done);
            return;
          }
          done();
        }}
      >
        {copied ? "已复制" : <Copy className="size-3.5" />}
      </button>
    </div>
  );
}

export function MarkdownMessage({
  content,
  activeCite,
  onCite,
  onCiteHover,
  onCiteLeave,
}: {
  content: string;
  activeCite?: number | null;
  onCite: (index: number) => void;
  onCiteHover?: (index: number) => void;
  onCiteLeave?: () => void;
}) {
  const withLinks = content.replace(/\[(\d+)\]/g, "[$1](#cite-$1)");
  let blockquoteCount = 0;
  const components: Components = {
    h2: ({ children }) => <h2>{renderInline(children)}</h2>,
    h3: ({ children }) => <h3>{renderInline(children)}</h3>,
    p: ({ children }) => <p>{renderInline(children)}</p>,
    ul: ({ children }) => <ul>{children}</ul>,
    ol: ({ children }) => <ol>{children}</ol>,
    li: ({ children }) => <li>{renderInline(children)}</li>,
    strong: ({ children }) => <strong>{renderInline(children)}</strong>,
    blockquote: ({ children }) => {
      const first = blockquoteCount++ === 0;
      if (first) {
        return (
          <section className="summary" aria-label="核心结论">
            <div className="summary-top">
              <b>核心结论</b>
            </div>
            {children}
          </section>
        );
      }
      return <QuoteBlock>{children}</QuoteBlock>;
    },
    hr: () => <hr />,
    table: ({ children }) => (
      <div className="table-wrap">
        <table>{children}</table>
      </div>
    ),
    th: ({ children }) => {
      const text = plainText(children).trim();
      const numeric = /应扣|实扣|差异|金额|数量/.test(text);
      return <th className={numeric ? "n" : undefined}>{renderInline(children)}</th>;
    },
    td: ({ children }) => {
      const text = plainText(children).trim();
      const numeric = /^[¥￥+\-−]?\d/.test(text) || /[+\-−]\d/.test(text);
      const tone = text.includes("多扣") ? "over" : text.includes("漏扣") ? "under" : numeric && /^0(?:\.0+)?$/.test(text) ? "zero" : "";
      return (
        <td className={[numeric ? "n" : "", tone].filter(Boolean).join(" ") || undefined}>
          {renderInline(children)}
        </td>
      );
    },
    code: ({ className, children }) =>
      className ? <code className={className}>{children}</code> : <code>{children}</code>,
    a: ({ href, children }) => {
      if (href?.startsWith("#cite-")) {
        const index = Number(href.slice("#cite-".length));
        return (
          <button
            type="button"
            className={activeCite === index ? "cite on" : "cite"}
            onClick={() => onCite(index)}
            onMouseEnter={() => onCiteHover?.(index)}
            onMouseLeave={() => onCiteLeave?.()}
            onFocus={() => onCiteHover?.(index)}
            onBlur={() => onCiteLeave?.()}
          >
            {children}
          </button>
        );
      }
      return (
        <a href={href} className="text-accent underline decoration-line-strong underline-offset-[3px]" target="_blank" rel="noreferrer">
          {children}
        </a>
      );
    },
  };

  return (
    <div className="md">
      <ReactMarkdown remarkPlugins={[remarkGfm]} components={components}>
        {withLinks}
      </ReactMarkdown>
    </div>
  );
}
