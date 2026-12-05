/** Monochrome Reasoning Disclosure & Real-Time Tool Step Pills.
 *
 * Reasoning renders as lightweight plain text (zero Markdown re-parse on
 * 300 tokens/s bursts), expands automatically while thinking, and collapses
 * cleanly into a single-line summary once visible answer tokens begin.
 */

import { memo, useEffect, useRef, useState } from "react";
import type { ToolStepRecord } from "../../types/api";

interface TurnTraceBarProps {
  reasoning: string;
  reasoningDone: boolean;
  reasoningMs: number;
  tools: ToolStepRecord[];
  live?: boolean;
}

function formatDuration(ms: number): string {
  if (ms < 1000) {
    return `${ms}ms`;
  }
  return `${(ms / 1000).toFixed(1)}s`;
}

function shortToolName(displayName: string): string {
  if (displayName.startsWith("node:")) {
    const parts = displayName.slice(5).split(".");
    return parts.length >= 2 ? `${parts[0]}.${parts.slice(1).join(".")}` : displayName;
  }
  if (displayName.startsWith("mcp:")) {
    return displayName.slice(4);
  }
  return displayName;
}

export const TurnTraceBar = memo(function TurnTraceBar({
  reasoning,
  reasoningDone,
  reasoningMs,
  tools,
  live = false,
}: TurnTraceBarProps) {
  const [userToggled, setUserToggled] = useState<boolean | null>(null);
  const reasonBodyRef = useRef<HTMLPreElement | null>(null);

  // Auto-open while actively thinking; auto-collapse when answer starts unless user toggled manually.
  const isOpen = userToggled !== null ? userToggled : live && !reasoningDone && Boolean(reasoning);

  useEffect(() => {
    if (isOpen && live && !reasoningDone && reasonBodyRef.current) {
      reasonBodyRef.current.scrollTop = reasonBodyRef.current.scrollHeight;
    }
  }, [reasoning, isOpen, live, reasoningDone]);

  if (!reasoning && tools.length === 0) {
    return null;
  }

  return (
    <div className="turn-trace-wrap">
      {tools.length > 0 ? (
        <div className="tool-pills-row" aria-label="工具调用步骤">
          {tools.map((step) => (
            <span
              key={step.callId}
              className={`tool-step-pill is-${step.status}`}
              title={`${step.displayName}${step.durationMs !== undefined ? ` (${step.durationMs}ms)` : ""}`}
            >
              <span className={`tool-step-dot is-${step.status}`} aria-hidden="true" />
              <span className="tool-step-name">{shortToolName(step.displayName)}</span>
              {step.status === "running" ? (
                <span className="tool-step-meta">运行中</span>
              ) : step.status === "error" ? (
                <span className="tool-step-meta">失败</span>
              ) : step.durationMs !== undefined ? (
                <span className="tool-step-meta">{formatDuration(step.durationMs)}</span>
              ) : null}
            </span>
          ))}
        </div>
      ) : null}

      {reasoning ? (
        <div className={`reasoning-box${isOpen ? " is-open" : ""}`}>
          <button
            type="button"
            className="reasoning-toggle"
            aria-expanded={isOpen}
            onClick={() => setUserToggled(!isOpen)}
          >
            <span className="reasoning-chevron" aria-hidden="true">
              {isOpen ? "▾" : "▸"}
            </span>
            <span>
              {live && !reasoningDone ? "思考中…" : "思考过程"}
              {reasoningMs > 0 ? ` · ${formatDuration(reasoningMs)}` : ""}
            </span>
          </button>
          {isOpen ? (
            <pre ref={reasonBodyRef} className="reasoning-body">
              {reasoning}
            </pre>
          ) : null}
        </div>
      ) : null}
    </div>
  );
});
