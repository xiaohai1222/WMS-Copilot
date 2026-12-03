"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { AGENT_API_URL } from "@/lib/constants";
import { cn } from "@/lib/utils";
import { useDataMode } from "@/components/providers/data-mode";

const LINKS = [
  { href: "/", label: "工作台" },
  { href: "/evals", label: "评测看板" },
];

export function TopNav() {
  const pathname = usePathname();
  const { mode, setMode } = useDataMode();

  return (
    <header className="flex h-14 shrink-0 items-center gap-4 border-b border-border bg-card px-4">
      <Link href="/" className="flex items-baseline gap-2">
        <span className="text-sm font-semibold tracking-tight">WMS-Copilot</span>
        <span className="hidden text-xs text-muted-foreground sm:inline">跨境云仓智能运维</span>
      </Link>
      <nav className="flex items-center gap-1">
        {LINKS.map((link) => {
          const active = link.href === "/" ? pathname === "/" : pathname.startsWith(link.href);
          return (
            <Link
              key={link.href}
              href={link.href}
              className={cn(
                "rounded-md px-3 py-1.5 text-sm",
                active ? "bg-accent text-primary" : "text-muted-foreground hover:bg-muted",
              )}
            >
              {link.label}
            </Link>
          );
        })}
      </nav>
      <div className="ml-auto flex items-center gap-2">
        <span className="hidden text-xs text-muted-foreground lg:inline">:3001</span>
        <div className="flex rounded-md border border-border p-0.5">
          <button
            type="button"
            className={cn(
              "rounded px-2.5 py-1 text-xs",
              mode === "mock" ? "bg-primary text-primary-foreground" : "text-muted-foreground",
            )}
            onClick={() => setMode("mock")}
          >
            Mock
          </button>
          <button
            type="button"
            className={cn(
              "rounded px-2.5 py-1 text-xs",
              mode === "real" ? "bg-primary text-primary-foreground" : "text-muted-foreground",
            )}
            onClick={() => setMode("real")}
          >
            直连网关
          </button>
        </div>
        <span className="hidden max-w-52 truncate text-xs text-muted-foreground xl:inline">
          {mode === "mock" ? "本地 SSE 脚本" : AGENT_API_URL}
        </span>
      </div>
    </header>
  );
}
