"use client";

import { BookMarked } from "lucide-react";

export default function CasesPage() {
  return (
    <div className="flex h-full min-h-0 items-start justify-center overflow-y-auto bg-canvas px-6 pt-16 pb-12">
      <div className="w-full max-w-[480px] rounded-lg border border-line bg-canvas px-6 py-8 text-center">
        <span className="mx-auto flex size-10 items-center justify-center rounded-full border border-line bg-fill text-ink-2">
          <BookMarked className="size-4" />
        </span>
        <h1 className="mt-4 text-[14px] font-medium text-ink">案例库</h1>
        <p className="mt-2 text-[12px] leading-relaxed text-muted">
          案例沉淀功能随后续版本开放
        </p>
      </div>
    </div>
  );
}
