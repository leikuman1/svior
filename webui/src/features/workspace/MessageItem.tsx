import { memo, useEffect, useRef, useState } from "react";
import { formatShortTime } from "../../utils/format";
import { useCompletedTurnTrace } from "../../state/streamStore";
import { CopyIcon } from "../../components/Icons";
import { MarkdownView } from "../../components/MarkdownView";
import { copyToClipboard } from "../../utils/clipboard";
import { TurnTraceBar } from "./TurnTraceBar";

interface MessageItemProps {
  isUser: boolean;
  text: string;
  ts?: number | string;
  requestId?: string;
  streaming?: boolean;
  statusNote?: string;
  canRetry?: boolean;
  onRetry?: () => void;
}

export const MessageItem = memo(function MessageItem({
  isUser,
  text,
  ts,
  requestId,
  streaming = false,
  statusNote,
  canRetry = false,
  onRetry,
}: MessageItemProps) {
  const [copyState, setCopyState] = useState<"idle" | "copied" | "failed">("idle");
  const copyTimerRef = useRef<number | null>(null);
  const completedTrace = useCompletedTurnTrace(!isUser && !streaming ? requestId : undefined);

  useEffect(() => {
    return () => {
      if (copyTimerRef.current !== null) {
        window.clearTimeout(copyTimerRef.current);
      }
    };
  }, []);

  async function handleCopy() {
    const ok = await copyToClipboard(text);
    setCopyState(ok ? "copied" : "failed");
    if (copyTimerRef.current !== null) {
      window.clearTimeout(copyTimerRef.current);
    }
    copyTimerRef.current = window.setTimeout(() => {
      setCopyState("idle");
      copyTimerRef.current = null;
    }, 1500);
  }

  return (
    <article className={`message-block${isUser ? " is-user" : " is-assistant"}`}>
      <div className="message-meta">
        <span className="message-author">{isUser ? "你" : "svior"}</span>
        {ts ? <time>{formatShortTime(ts)}</time> : null}
        {streaming ? <span>正在流式回复</span> : null}
      </div>

      {!isUser && completedTrace ? (
        <TurnTraceBar
          reasoning={completedTrace.reasoning}
          reasoningDone
          reasoningMs={completedTrace.reasoningMs}
          tools={completedTrace.tools}
          live={false}
        />
      ) : null}

      {isUser ? (
        <div className="user-bubble">{text}</div>
      ) : (
        <div className="assistant-body">
          <MarkdownView text={text} streaming={streaming} />
        </div>
      )}

      {!streaming ? (
        <div className="message-footer">
          <button
            type="button"
            className="text-link-btn"
            aria-label={isUser ? "复制消息" : "复制回复"}
            onClick={() => void handleCopy()}
          >
            <CopyIcon size={12} />
            <span>{copyState === "copied" ? "已复制" : copyState === "failed" ? "复制失败" : "复制"}</span>
          </button>

          {statusNote ? <span className="muted-text">{statusNote}</span> : null}
          {canRetry && onRetry ? (
            <button type="button" className="text-link-btn" onClick={onRetry}>
              重试原请求
            </button>
          ) : null}
        </div>
      ) : null}
    </article>
  );
});
