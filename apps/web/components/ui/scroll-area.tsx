import { ScrollArea as BaseScrollArea } from "@base-ui/react/scroll-area";
import type { ReactNode } from "react";
import { cn } from "@/lib/utils";

export function ScrollArea({
  className,
  children,
}: {
  className?: string;
  children: ReactNode;
}) {
  return (
    <BaseScrollArea.Root className={cn("min-h-0 overflow-hidden", className)}>
      <BaseScrollArea.Viewport className="h-full overscroll-contain">
        <BaseScrollArea.Content className="min-h-full">{children}</BaseScrollArea.Content>
      </BaseScrollArea.Viewport>
      <BaseScrollArea.Scrollbar className="m-1 flex w-1.5 justify-center rounded-full bg-transparent opacity-80">
        <BaseScrollArea.Thumb className="w-full rounded-full bg-border" />
      </BaseScrollArea.Scrollbar>
    </BaseScrollArea.Root>
  );
}
