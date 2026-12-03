"use client";

import type { Components } from "react-markdown";
import ReactMarkdown from "react-markdown";

export function MarkdownMessage({
  content,
  onCite,
}: {
  content: string;
  onCite: (index: number) => void;
}) {
  const withLinks = content.replace(/\[(\d+)\]/g, "[$1](#cite-$1)");
  const components: Components = {
    p: ({ children }) => <p className="mb-2 leading-6 last:mb-0">{children}</p>,
    ul: ({ children }) => <ul className="mb-2 list-disc space-y-1 pl-5">{children}</ul>,
    ol: ({ children }) => <ol className="mb-2 list-decimal space-y-1 pl-5">{children}</ol>,
    code: ({ children }) => (
      <code className="rounded bg-muted px-1 py-0.5 font-mono text-[0.85em]">{children}</code>
    ),
    a: ({ href, children }) => {
      if (href?.startsWith("#cite-")) {
        const index = Number(href.slice("#cite-".length));
        return (
          <button
            type="button"
            className="mx-0.5 inline-flex h-5 min-w-5 items-center justify-center rounded-full bg-primary px-1 text-[11px] font-semibold text-primary-foreground"
            onClick={() => onCite(index)}
          >
            {children}
          </button>
        );
      }
      return (
        <a href={href} className="underline" target="_blank" rel="noreferrer">
          {children}
        </a>
      );
    },
  };

  return (
    <div className="text-sm">
      <ReactMarkdown components={components}>{withLinks}</ReactMarkdown>
    </div>
  );
}
