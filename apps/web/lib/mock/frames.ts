import type { CitationItem, SseEvent, TicketPayload } from "@/lib/types";

export function node(
  name: string,
  status: "running" | "done",
  label: string,
): SseEvent {
  return { event: "node_status", data: { node: name, status, label } };
}

export function phase(name: string, label: string): SseEvent[] {
  return [node(name, "running", label)];
}

export function phaseDone(name: string, label: string): SseEvent[] {
  return [node(name, "done", label)];
}

export function toolStart(
  callId: string,
  tool: string,
  args: Record<string, unknown>,
): SseEvent {
  return { event: "tool_start", data: { call_id: callId, tool, args } };
}

export function toolEnd(
  callId: string,
  tool: string,
  durationMs: number,
  summary: Record<string, unknown>,
): SseEvent {
  return {
    event: "tool_end",
    data: { call_id: callId, tool, duration_ms: durationMs, summary },
  };
}

export function cite(items: CitationItem[]): SseEvent {
  return { event: "citations", data: { items } };
}

export function tokens(text: string): SseEvent[] {
  const pieces = text.split(/(?<=\n)|(?<=。)|(?<=；)/).filter((piece) => piece.length > 0);
  const events: SseEvent[] = [];
  let buffer = "";
  for (const piece of pieces) {
    buffer += piece;
    if (buffer.length >= 14) {
      events.push({ event: "token", data: { content: buffer } });
      buffer = "";
    }
  }
  if (buffer) events.push({ event: "token", data: { content: buffer } });
  return events;
}

export function interrupt(
  threadId: string,
  payload: TicketPayload,
  ruleBasis: string,
): SseEvent {
  return {
    event: "interrupt_approval",
    data: {
      thread_id: threadId,
      action_type: "create_compensation_ticket",
      payload,
      rule_basis: ruleBasis,
    },
  };
}

export function finish(
  threadId: string,
  traceId: string,
  promptTokens: number,
  completionTokens: number,
): SseEvent {
  return {
    event: "done",
    data: {
      thread_id: threadId,
      trace_id: traceId,
      usage: { prompt_tokens: promptTokens, completion_tokens: completionTokens },
    },
  };
}
