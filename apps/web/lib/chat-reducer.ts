import { mergeToolSummary } from "@/lib/snapshot";
import type {
  ApprovalDecision,
  AssistantMessage,
  ChatMessage,
  Session,
  SseEvent,
} from "@/lib/types";
import { emptySnapshot } from "@/lib/types";

/** 将仍处于 running 的时间线/工具状态收尾为 done，避免流结束后残留“执行中”。 */
function settleRunningStates(message: AssistantMessage): AssistantMessage {
  return {
    ...message,
    timeline: message.timeline.map((step) =>
      step.status === "running" ? { ...step, status: "done" as const } : step,
    ),
    tools: message.tools.map((tool) =>
      tool.status === "running" ? { ...tool, status: "done" as const } : tool,
    ),
  };
}

function reduceAssistant(message: AssistantMessage, event: SseEvent): AssistantMessage {
  switch (event.event) {
    case "node_status": {
      const timeline = message.timeline.map((step) =>
        step.status === "running" && step.node !== event.data.node
          ? { ...step, status: "done" as const }
          : step,
      );
      const index = timeline.findIndex((step) => step.node === event.data.node);
      const step = {
        node: event.data.node,
        status: event.data.status,
        label: event.data.label,
      };
      if (index === -1) timeline.push(step);
      else timeline[index] = step;
      return { ...message, timeline };
    }
    case "tool_start": {
      if (message.tools.some((tool) => tool.callId === event.data.call_id)) return message;
      return {
        ...message,
        tools: [
          ...message.tools,
          {
            callId: event.data.call_id,
            tool: event.data.tool,
            args: event.data.args,
            status: "running",
            display_label: event.data.display_label,
            hidden_details: event.data.hidden_details,
          },
        ],
      };
    }
    case "tool_end": {
      const exists = message.tools.some((tool) => tool.callId === event.data.call_id);
      const tools = exists
        ? message.tools.map((tool) =>
            tool.callId === event.data.call_id
              ? {
                  ...tool,
                  status: "done" as const,
                  durationMs: event.data.duration_ms,
                  summary: event.data.summary,
                  display_label: event.data.display_label ?? tool.display_label,
                  hidden_details: event.data.hidden_details ?? tool.hidden_details,
                }
              : tool,
          )
        : [
            ...message.tools,
            {
              callId: event.data.call_id,
              tool: event.data.tool,
              args: {},
              status: "done" as const,
              durationMs: event.data.duration_ms,
              summary: event.data.summary,
              display_label: event.data.display_label,
              hidden_details: event.data.hidden_details,
            },
          ];
      let approval = message.approval;
      if (event.data.tool === "create_compensation_ticket" && approval) {
        const succeeded = event.data.summary.ok === true;
        approval = {
          ...approval,
          submitting: false,
          decision: succeeded ? approval.pendingDecision : undefined,
          error: succeeded
            ? undefined
            : String(event.data.summary.message ?? "建单未成功"),
        };
      }
      return { ...message, tools, approval };
    }
    case "citations":
      return { ...message, citations: event.data.items };
    case "token":
      return { ...message, content: message.content + event.data.content };
    case "interrupt_approval":
      return {
        ...message,
        approval: message.approval?.decision
          ? message.approval
          : {
              threadId: event.data.thread_id,
              actionType: event.data.action_type,
              payload: event.data.payload,
              ruleBasis: event.data.rule_basis,
              submitting: false,
              actionId: event.data.action_id,
            },
      };
    case "done":
      return settleRunningStates({ ...message, done: event.data, streaming: false });
    case "error":
      return settleRunningStates({ ...message, error: event.data, streaming: false });
    default:
      return message;
  }
}

export function applyEvent(session: Session, messageId: string, event: SseEvent): Session {
  let snapshot = session.snapshot;
  const messages: ChatMessage[] = session.messages.map((message) => {
    if (message.id !== messageId || message.role !== "assistant") return message;
    let next = reduceAssistant(message, event);
    if (event.event === "tool_end" && event.data.summary) {
      snapshot = mergeToolSummary(snapshot, event.data.tool, event.data.summary);
      next = {
        ...next,
        snapshot: mergeToolSummary(next.snapshot ?? emptySnapshot(), event.data.tool, event.data.summary),
      };
    }
    return next;
  });
  return { ...session, messages, snapshot, updatedAt: Date.now() };
}

export function markApprovalPending(
  session: Session,
  messageId: string,
  decision: ApprovalDecision,
): Session {
  return {
    ...session,
    updatedAt: Date.now(),
    messages: session.messages.map((message) => {
      if (message.id !== messageId || message.role !== "assistant" || !message.approval) {
        return message;
      }
      if (decision === "reject") {
        return {
          ...message,
          approval: {
            ...message.approval,
            submitting: true,
            pendingDecision: decision,
            decision,
            error: undefined,
          },
        };
      }
      return {
        ...message,
        approval: {
          ...message.approval,
          submitting: true,
          pendingDecision: decision,
          error: undefined,
        },
      };
    }),
  };
}

export function finishStreaming(session: Session, messageId: string): Session {
  return {
    ...session,
    messages: session.messages.map((message) => {
      if (message.id !== messageId || message.role !== "assistant") return message;
      const approval = message.approval?.submitting
        ? { ...message.approval, submitting: false }
        : message.approval;
      return settleRunningStates({ ...message, streaming: false, approval });
    }),
  };
}
