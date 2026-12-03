import type { HTMLAttributes } from "react";
import { cn } from "@/lib/utils";

export function Badge({
  className,
  tone = "neutral",
  ...props
}: HTMLAttributes<HTMLSpanElement> & {
  tone?: "neutral" | "info" | "ok" | "warn" | "danger";
}) {
  return (
    <span
      className={cn(
        "inline-flex items-center rounded-full px-2 py-0.5 text-[11px] font-medium",
        tone === "neutral" && "text-muted",
        tone === "info" && "text-ink",
        tone === "ok" && "text-ink",
        tone === "warn" && "text-pending",
        tone === "danger" && "text-over",
        className,
      )}
      {...props}
    />
  );
}
