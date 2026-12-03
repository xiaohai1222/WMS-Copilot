import { cn } from "@/lib/utils";

export function BrandMark({ className }: { className?: string }) {
  return (
    <span
      className={cn(
        "inline-flex size-[26px] shrink-0 items-center justify-center rounded-lg bg-ink text-[13px] font-semibold text-white",
        className,
      )}
    >
      W
    </span>
  );
}
