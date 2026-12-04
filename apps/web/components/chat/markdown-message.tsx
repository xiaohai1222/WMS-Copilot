"use client";

import {
  Children,
  createContext,
  isValidElement,
  useContext,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import type { Components } from "react-markdown";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { Copy } from "lucide-react";

const TOKEN =
  /((?:CB|TK|YT|YW|4PX)\d{6,}[A-Z0-9]*|SKU-WH-\d+|PENDING_AUDIT|PENDING_DISPATCH|PENDING_SHIP|SHIPPING|COMPLETED|BILLING_ADJUST|LOGISTICS_CLAIM|INVENTORY_REPAIR|SKU_MAPPING_FIX|DELAYED|DELIVERED|UNMAPPED|APPROVED)/g;

type ColKind = "label" | "numeric" | "diff" | "reason";

type TableMeta = {
  resetRow: () => void;
  nextCol: () => number;
  setKind: (index: number, kind: ColKind) => void;
  getKind: (index: number) => ColKind | undefined;
  clearKinds: () => void;
};

const TableMetaContext = createContext<TableMeta | null>(null);

function classifyHeader(text: string, index: number): ColKind {
  if (/原因|说明|备注/.test(text)) return "reason";
  if (/差异/.test(text)) return "diff";
  if (/应扣|实扣|金额|数量/.test(text)) return "numeric";
  if (index === 0 || /费用|项目|名称|科目/.test(text)) return "label";
  return "label";
}

function kindClass(kind: ColKind, forHeader = false): string | undefined {
  if (kind === "numeric") return "n";
  if (kind === "diff") return forHeader ? "n diff" : "diff";
  if (kind === "reason") return "why";
  return undefined;
}

function TableMetaProvider({ children }: { children: ReactNode }) {
  const kindsRef = useRef<ColKind[]>([]);
  const colRef = useRef(0);
  const api = useMemo<TableMeta>(
    () => ({
      resetRow: () => {
        colRef.current = 0;
      },
      nextCol: () => colRef.current++,
      setKind: (index, kind) => {
        kindsRef.current[index] = kind;
      },
      getKind: (index) => kindsRef.current[index],
      clearKinds: () => {
        kindsRef.current = [];
      },
    }),
    [],
  );
  return <TableMetaContext.Provider value={api}>{children}</TableMetaContext.Provider>;
}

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

function isHitlWaitHint(text: string): boolean {
  return (
    text.includes("该操作涉及资金或业务单据写入") || text.includes("系统已自动暂停等待确认")
  );
}

function HitlWaitHint({ children }: { children: ReactNode }) {
  return (
    <aside className="hitl-wait" role="status" aria-label="审批等待提示">
      {children}
    </aside>
  );
}

/** 非 HTTPS 下 navigator.clipboard 可能不可用，降级到 textarea + execCommand。 */
async function copyText(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // 继续走降级路径
  }

  try {
    const textarea = document.createElement("textarea");
    textarea.value = text;
    textarea.setAttribute("readonly", "");
    textarea.style.position = "fixed";
    textarea.style.left = "-9999px";
    document.body.appendChild(textarea);
    textarea.select();
    const ok = document.execCommand("copy");
    document.body.removeChild(textarea);
    return ok;
  } catch {
    return false;
  }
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
          void copyText(text).then((ok) => {
            if (!ok) return;
            setCopied(true);
            window.setTimeout(() => setCopied(false), 1600);
          });
        }}
      >
        {copied ? "已复制" : <Copy className="size-3.5" />}
      </button>
    </div>
  );
}

function MarkdownTable({ children }: { children?: ReactNode }) {
  return (
    <TableMetaProvider>
      <div className="table-wrap">
        <table>{children}</table>
      </div>
    </TableMetaProvider>
  );
}

function MarkdownThead({ children }: { children?: ReactNode }) {
  const meta = useContext(TableMetaContext);
  meta?.clearKinds();
  return <thead>{children}</thead>;
}

function MarkdownTr({ children }: { children?: ReactNode }) {
  const meta = useContext(TableMetaContext);
  meta?.resetRow();
  return <tr>{children}</tr>;
}

function MarkdownTh({ children }: { children?: ReactNode }) {
  const meta = useContext(TableMetaContext);
  const text = plainText(children).trim();
  const index = meta?.nextCol() ?? 0;
  const kind = classifyHeader(text, index);
  meta?.setKind(index, kind);
  return <th className={kindClass(kind, true)}>{renderInline(children)}</th>;
}

function MarkdownTd({ children }: { children?: ReactNode }) {
  const meta = useContext(TableMetaContext);
  const text = plainText(children).trim();
  const index = meta?.nextCol() ?? 0;
  const kind = meta?.getKind(index) ?? (index === 0 ? "label" : "reason");
  const tone =
    kind === "diff"
      ? text.includes("多扣")
        ? "over"
        : text.includes("漏扣")
          ? "under"
          : /^0(?:\.0+)?$/.test(text)
            ? "zero"
            : ""
      : kind === "numeric" && /^0(?:\.0+)?$/.test(text)
        ? "zero"
        : "";
  const className = [kindClass(kind), tone].filter(Boolean).join(" ") || undefined;
  return <td className={className}>{renderInline(children)}</td>;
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
    ol: ({ children }) => {
      const text = plainText(children);
      const asSteps = /运营操作|人工审批|客服话术|下一步/.test(text);
      return <ol className={asSteps ? "steps" : undefined}>{children}</ol>;
    },
    li: ({ children }) => <li>{renderInline(children)}</li>,
    strong: ({ children }) => <strong>{renderInline(children)}</strong>,
    blockquote: ({ children }) => {
      const text = plainText(children);
      if (isHitlWaitHint(text)) {
        return <HitlWaitHint>{children}</HitlWaitHint>;
      }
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
    table: ({ children }) => <MarkdownTable>{children}</MarkdownTable>,
    thead: ({ children }) => <MarkdownThead>{children}</MarkdownThead>,
    tr: ({ children }) => <MarkdownTr>{children}</MarkdownTr>,
    th: ({ children }) => <MarkdownTh>{children}</MarkdownTh>,
    td: ({ children }) => <MarkdownTd>{children}</MarkdownTd>,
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
        <a href={href} className="link" target="_blank" rel="noreferrer">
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
