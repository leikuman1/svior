/** Isolated leaf component subscribing to rAF-batched live tokens.
 *
 * Keeps App and ConversationWorkspace completely free of high-frequency stream
 * state so 200-300 tokens/s bursts never trigger full-timeline re-renders.
 */

import { memo, useEffect } from "react";
import type { ChatRequestRecord } from "../../types/api";
import { useLiveStream } from "../../state/streamStore";
import { Badge } from "../../components/Badge";
import { MessageItem } from "./MessageItem";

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
  return "svior 正在处理，回复将实时流式呈现。";
}

export const LiveStreamBubble = memo(function LiveStreamBubble({
  sessionId,
  activeRequests,
  onStreamGrow,
}: LiveStreamBubbleProps) {
  const live = useLiveStream(sessionId);
  const content = live?.content ?? "";
  const reasoning = live?.reasoning ?? "";

  useEffect(() => {
    if (content || reasoning) {
      onStreamGrow();
    }
  }, [content, reasoning, onStreamGrow]);

  if (content) {
    return <MessageItem isUser={false} text={content} streaming />;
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
