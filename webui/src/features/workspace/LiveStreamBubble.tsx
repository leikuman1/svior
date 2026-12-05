/** Isolated leaf component subscribing to rAF-batched live tokens, reasoning
 * chain, and real-time tool step pills.
 *
 * Keeps App and ConversationWorkspace completely free of high-frequency stream
 * state so 200-300 tokens/s bursts never trigger full-timeline re-renders.
 */

import { memo, useEffect } from "react";
import type { ChatRequestRecord } from "../../types/api";
import { useLiveStream } from "../../state/streamStore";
import { Badge } from "../../components/Badge";
import { MarkdownView } from "../../components/MarkdownView";
import { TurnTraceBar } from "./TurnTraceBar";

interface LiveStreamBubbleProps {
  sessionId: string;
  activeRequests: ChatRequestRecord[];
  onStreamGrow: () => void;
}

function failureFallbackMessage(state: string): string {
  if (state === "interrupted") {
    return "请求已中断。可重新发送一条消息。";
  }
  if (state === "failed") {
    return "本次请求未能完成。可重新发送一条消息。";
  }
  if (state === "waiting_approval") {
    return "请处理下方审批，随后继续。";
  }
  return "svior 正在处理，思考与回复将实时流式呈现。";
}

export const LiveStreamBubble = memo(function LiveStreamBubble({
  sessionId,
  activeRequests,
  onStreamGrow,
}: LiveStreamBubbleProps) {
  const live = useLiveStream(sessionId);
  const content = live?.content ?? "";
  const reasoning = live?.reasoning ?? "";
  const reasoningDone = live?.reasoningDone ?? false;
  const reasoningMs = live?.reasoningMs ?? 0;
  const tools = live?.tools ?? [];
  const hasLiveActivity = Boolean(content || reasoning || tools.length > 0);

  useEffect(() => {
    if (hasLiveActivity) {
      onStreamGrow();
    }
  }, [content, reasoning, tools.length, hasLiveActivity, onStreamGrow]);

  if (hasLiveActivity) {
    return (
      <article className="message-block is-assistant">
        <div className="message-meta">
          <span className="message-author">svior</span>
          <span>
            {content
              ? "正在流式回复"
              : tools.some((t) => t.status === "running")
                ? "正在调用工具"
                : "正在思考"}
          </span>
        </div>

        <TurnTraceBar
          reasoning={reasoning}
          reasoningDone={reasoningDone}
          reasoningMs={reasoningMs}
          tools={tools}
          live
        />

        {content ? (
          <div className="assistant-body">
            <MarkdownView text={content} streaming />
          </div>
        ) : null}
      </article>
    );
  }

  if (activeRequests.length === 0) {
    return null;
  }

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 8 }} role="status" aria-live="polite">
      {activeRequests.map((req, index) => (
        <div
          key={req.id ?? req.request_id ?? `req-${index}`}
          className="request-status-row"
        >
          <Badge state={req.state} />
          <span>{req.error || req.error_message || failureFallbackMessage(req.state)}</span>
        </div>
      ))}
    </div>
  );
});
