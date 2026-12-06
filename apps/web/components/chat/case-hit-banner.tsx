"use client";

import { BookOpenCheck, Check, ExternalLink } from "lucide-react";
import Link from "next/link";
import { Button } from "@/components/ui/button";
import type { CaseHitData } from "@/lib/types";

export function CaseHitBanner({
  caseHit,
  hit,
  confirmed = false,
  busy = false,
  onConfirm,
  onBypass,
}: {
  caseHit?: CaseHitData;
  /** @deprecated 兼容旧调用方，优先使用 caseHit */
  hit?: CaseHitData;
  confirmed?: boolean;
  busy?: boolean;
  onConfirm: () => void;
  onBypass: () => void;
}) {
  const data = caseHit ?? hit;
  if (!data) return null;

  return (
    <section
      className="mb-4 rounded-lg border border-line bg-fill/60 px-3.5 py-3"
      aria-label="历史案例命中"
    >
      <div className="flex items-start gap-2.5">
        <BookOpenCheck className="mt-0.5 size-4 shrink-0 text-accent" aria-hidden />
        <div className="min-w-0 flex-1">
          <p className="text-[13.5px] leading-5 text-ink">
            命中历史相似案例（快速参考，请二次核对当前单据现象是否一致）
          </p>
          <div className="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1 text-[12.5px] text-muted">
            <span className="truncate text-ink-2">{data.title}</span>
            {data.category ? <span>{data.category}</span> : null}
            <Link
              href={`/cases?id=${data.case_id}`}
              className="inline-flex items-center gap-1 text-accent hover:underline"
            >
              查看原案例
              <ExternalLink className="size-3" aria-hidden />
            </Link>
          </div>
        </div>
      </div>

      {confirmed ? (
        <p className="mt-3 flex items-center gap-1.5 border-t border-line pt-2.5 text-[12.5px] text-muted">
          <Check className="size-3.5 shrink-0 text-accent" aria-hidden />
          已确认与当前现象一致，可按案例方案处理。
        </p>
      ) : (
        <div className="mt-3 flex flex-wrap gap-2 border-t border-line pt-2.5">
          <Button
            size="sm"
            className="h-8 rounded-md px-3 text-[12.5px]"
            disabled={busy}
            onClick={onConfirm}
          >
            确认一致，按此处理
          </Button>
          <Button
            size="sm"
            variant="outline"
            className="h-8 rounded-md px-3 text-[12.5px]"
            disabled={busy}
            onClick={onBypass}
          >
            情况不同，重新实时查库排查
          </Button>
        </div>
      )}
    </section>
  );
}
