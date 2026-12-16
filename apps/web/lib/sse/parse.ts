import type { SseEvent, SseEventName } from "@/lib/types";

const EVENT_NAME_MAP: Record<SseEventName, true> = {
  node_status: true,
  tool_start: true,
  tool_end: true,
  citations: true,
  token: true,
  interrupt_approval: true,
  case_hit: true,
  case_suggestion: true,
  dev_handoff: true,
  done: true,
  error: true,
};

function isSseEventName(name: string): name is SseEventName {
  return Object.prototype.hasOwnProperty.call(EVENT_NAME_MAP, name);
}

export function encodeSseFrame(event: SseEvent): string {
  return `event: ${event.event}\ndata: ${JSON.stringify(event.data)}\n\n`;
}

export function parseSseFrame(frame: string): SseEvent | null {
  let eventName = "";
  const dataLines: string[] = [];

  for (const rawLine of frame.split(/\r?\n/)) {
    const line = rawLine.trimEnd();
    if (!line || line.startsWith(":")) continue;
    if (line.startsWith("event:")) {
      eventName = line.slice(6).trim();
      continue;
    }
    if (line.startsWith("data:")) {
      dataLines.push(line.slice(5).replace(/^ /, ""));
    }
  }

  if (!isSseEventName(eventName) || dataLines.length === 0) {
    return null;
  }

  try {
    const data = JSON.parse(dataLines.join("\n")) as SseEvent["data"];
    return { event: eventName, data } as SseEvent;
  } catch {
    return null;
  }
}

export async function* readSseStream(
  stream: ReadableStream<Uint8Array>,
): AsyncGenerator<SseEvent> {
  const reader = stream.getReader();
  const decoder = new TextDecoder();
  let buffer = "";

  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const frames = buffer.split(/\r?\n\r?\n/);
      buffer = frames.pop() ?? "";
      for (const frame of frames) {
        const event = parseSseFrame(frame);
        if (event) yield event;
      }
    }
    buffer += decoder.decode();
    if (buffer.trim()) {
      const event = parseSseFrame(buffer);
      if (event) yield event;
    }
  } finally {
    reader.releaseLock();
  }
}
