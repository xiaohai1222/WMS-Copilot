import { AGENT_API_URL } from "@/lib/constants";
import { buildChatEvents, buildResumeEvents } from "@/lib/mock/scripts";
import { encodeSseFrame, readSseStream } from "@/lib/sse/parse";
import type { DataMode } from "@/lib/constants";
import type { SseEvent, StreamRequest } from "@/lib/types";

function delayOf(eventName: SseEvent["event"]): number {
  switch (eventName) {
    case "token":
      return 18;
    case "tool_start":
    case "tool_end":
      return 160;
    case "interrupt_approval":
      return 40;
    default:
      return 70;
  }
}

function sleep(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal.aborted) {
      reject(new DOMException("已中止流式输出", "AbortError"));
      return;
    }
    const timer = setTimeout(resolve, ms);
    signal.addEventListener(
      "abort",
      () => {
        clearTimeout(timer);
        reject(new DOMException("已中止流式输出", "AbortError"));
      },
      { once: true },
    );
  });
}

function delayedFrames(events: SseEvent[], signal: AbortSignal): ReadableStream<Uint8Array> {
  const encoder = new TextEncoder();
  return new ReadableStream({
    async start(controller) {
      try {
        for (const event of events) {
          controller.enqueue(encoder.encode(encodeSseFrame(event)));
          await sleep(delayOf(event.event), signal);
        }
        controller.close();
      } catch (error) {
        controller.error(error);
      }
    },
  });
}

async function* streamReal(
  request: StreamRequest,
  signal: AbortSignal,
): AsyncGenerator<SseEvent> {
  const path = request.kind === "chat" ? "/api/chat/stream" : "/api/chat/resume";
  const body =
    request.kind === "chat"
      ? { message: request.message, thread_id: request.threadId }
      : {
          thread_id: request.threadId,
          decision: request.decision,
          payload: {
            ...request.payload,
            approved_by: "ops_reviewer",
          },
        };

  let response: Response;
  try {
    response = await fetch(`${AGENT_API_URL}${path}`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Accept: "text/event-stream",
      },
      body: JSON.stringify(body),
      signal,
    });
  } catch (error) {
    if (signal.aborted) throw error;
    const detail = error instanceof Error ? error.message : "网络异常";
    yield {
      event: "error",
      data: {
        code: "GATEWAY_UNREACHABLE",
        message: `无法连接 ${AGENT_API_URL}。请确认网关已启动并允许来自 3001 的跨域请求。${detail}`,
      },
    };
    return;
  }

  if (!response.ok || !response.body) {
    let message = `网关返回 HTTP ${response.status}`;
    try {
      const payload = (await response.json()) as { message?: unknown };
      if (typeof payload.message === "string" && payload.message) {
        message = payload.message;
      }
    } catch {
      message = `网关返回 HTTP ${response.status}，响应体不是事件流。`;
    }
    yield { event: "error", data: { code: `HTTP_${response.status}`, message } };
    return;
  }

  yield* readSseStream(response.body);
}

export async function* openEventStream(
  request: StreamRequest,
  mode: DataMode,
  signal: AbortSignal,
): AsyncGenerator<SseEvent> {
  if (mode === "real") {
    yield* streamReal(request, signal);
    return;
  }

  const events =
    request.kind === "chat"
      ? buildChatEvents(request)
      : buildResumeEvents(request);
  yield* readSseStream(delayedFrames(events, signal));
}
