/** Isolated external store for high-frequency token streaming, live reasoning
 * display, and real-time tool step pills.
 *
 * Coalesces incoming WebSocket `llm_delta`, `tool_call`, and `tool_result`
 * frames into at most one React commit per animation frame (~60 FPS) and
 * notifies only leaf subscribers watching the affected session.
 *
 * Reasoning text is strictly UI-only (in-memory for the current page session)
 * and is never written into conversation history or sent back to the LLM.
 */

import { useSyncExternalStore } from "react";
import type { StreamDeltaPayload, ToolStepRecord } from "../types/api";

export interface LiveStreamSnapshot {
  requestId: string;
  content: string;
  reasoning: string;
  reasoningDone: boolean;
  reasoningMs: number;
  tools: ToolStepRecord[];
}

export interface CompletedTurnTrace {
  requestId: string;
  reasoning: string;
  reasoningMs: number;
  tools: ToolStepRecord[];
}

interface MutableEntry {
  requestId: string;
  content: string;
  reasoning: string;
  reasoningDone: boolean;
  reasoningSegStartTs: number | null;
  reasoningAccumMs: number;
  reasoningMs: number;
  reasoningWasPaused: boolean;
  tools: ToolStepRecord[];
}

type Listener = () => void;

const MAX_RETAINED_TRACES = 24;
const entries = new Map<string, MutableEntry>();
const snapshots = new Map<string, LiveStreamSnapshot>();
const completedTraces = new Map<string, CompletedTurnTrace>();
const listenersBySession = new Map<string, Set<Listener>>();
const traceListenersByRequest = new Map<string, Set<Listener>>();
const dirtySessions = new Set<string>();
let rafId: number | null = null;

function createEntry(requestId: string): MutableEntry {
  return {
    requestId,
    content: "",
    reasoning: "",
    reasoningDone: false,
    reasoningSegStartTs: null,
    reasoningAccumMs: 0,
    reasoningMs: 0,
    reasoningWasPaused: false,
    tools: [],
  };
}

function closeReasoningSegment(entry: MutableEntry, now: number): void {
  if (entry.reasoningSegStartTs !== null) {
    entry.reasoningAccumMs += Math.max(0, now - entry.reasoningSegStartTs);
    entry.reasoningSegStartTs = null;
    entry.reasoningMs = Math.round(entry.reasoningAccumMs);
  }
  if (entry.reasoning) {
    entry.reasoningWasPaused = true;
  }
}

function activeReasoningMs(entry: MutableEntry, now: number): number {
  const open = entry.reasoningSegStartTs !== null ? Math.max(0, now - entry.reasoningSegStartTs) : 0;
  return Math.round(entry.reasoningAccumMs + open);
}

function emitSession(sessionId: string): void {
  const entry = entries.get(sessionId);
  if (entry) {
    snapshots.set(sessionId, {
      requestId: entry.requestId,
      content: entry.content,
      reasoning: entry.reasoning,
      reasoningDone: entry.reasoningDone,
      reasoningMs: entry.reasoningMs,
      tools: entry.tools.map((t) => ({ ...t })),
    });
  } else {
    snapshots.delete(sessionId);
  }
  const subs = listenersBySession.get(sessionId);
  if (!subs) {
    return;
  }
  for (const listener of subs) {
    listener();
  }
}

function emitCompletedTrace(requestId: string): void {
  const subs = traceListenersByRequest.get(requestId);
  if (!subs) {
    return;
  }
  for (const listener of subs) {
    listener();
  }
}

function flushDirty(): void {
  rafId = null;
  if (dirtySessions.size === 0) {
    return;
  }
  const batch = Array.from(dirtySessions);
  dirtySessions.clear();
  for (const sessionId of batch) {
    emitSession(sessionId);
  }
}

function scheduleFlush(sessionId: string): void {
  dirtySessions.add(sessionId);
  if (rafId !== null) {
    return;
  }
  if (typeof window !== "undefined" && typeof window.requestAnimationFrame === "function") {
    rafId = window.requestAnimationFrame(flushDirty);
  } else {
    flushDirty();
  }
}

function ensureEntry(sessionId: string, reqId: string): MutableEntry {
  let current = entries.get(sessionId);
  const isSameRequest = !reqId || !current?.requestId || current.requestId === reqId;
  if (!current || !isSameRequest) {
    current = createEntry(reqId);
    entries.set(sessionId, current);
  } else if (reqId && !current.requestId) {
    current.requestId = reqId;
  }
  return current;
}

export const streamStore = {
  beginRequest(sessionId: string, requestId: string): void {
    entries.set(sessionId, createEntry(requestId));
    dirtySessions.delete(sessionId);
    emitSession(sessionId);
  },

  appendDelta(sessionId: string, payload: StreamDeltaPayload): void {
    const delta = payload.delta ?? "";
    if (!delta && !payload.reset) {
      return;
    }
    const reqId = payload.request_id ?? "";
    const channel = payload.channel === "reasoning" ? "reasoning" : "content";
    const current = ensureEntry(sessionId, reqId);
    const now = performance.now();

    if (channel === "reasoning") {
      if (current.reasoningSegStartTs === null) {
        current.reasoningSegStartTs = now;
        if (!payload.reset && current.reasoningWasPaused && current.reasoning && !current.reasoning.endsWith("\n")) {
          current.reasoning = `${current.reasoning}\n\n`;
        }
        current.reasoningWasPaused = false;
      }
      current.reasoning = payload.reset ? delta : `${current.reasoning}${delta}`;
      current.reasoningMs = activeReasoningMs(current, now);
      current.reasoningDone = false;
    } else {
      closeReasoningSegment(current, now);
      current.content = payload.reset ? delta : `${current.content}${delta}`;
      if (current.content) {
        current.reasoningDone = true;
      }
    }

    scheduleFlush(sessionId);
  },

  pauseReasoning(sessionId: string): void {
    const entry = entries.get(sessionId);
    if (!entry || entry.reasoningSegStartTs === null) {
      return;
    }
    closeReasoningSegment(entry, performance.now());
    scheduleFlush(sessionId);
  },

  recordToolCall(
    sessionId: string,
    payload: { call_id?: string; name?: string; display_name?: string; request_id?: string },
  ): void {
    const callId = String(payload.call_id ?? "");
    const name = String(payload.name ?? "");
    if (!callId || !name) {
      return;
    }
    const displayName = String(payload.display_name || name);
    const current = ensureEntry(sessionId, String(payload.request_id ?? ""));
    // Pause reasoning timer while tools execute so tool latency is never
    // miscounted as model thinking duration.
    closeReasoningSegment(current, performance.now());
    const existing = current.tools.find((t) => t.callId === callId);
    if (!existing) {
      current.tools.push({
        callId,
        name,
        displayName,
        status: "running",
      });
    }
    scheduleFlush(sessionId);
  },

  recordToolResult(
    sessionId: string,
    payload: {
      call_id?: string;
      name?: string;
      display_name?: string;
      ok?: boolean;
      duration_ms?: number;
      request_id?: string;
    },
  ): void {
    const callId = String(payload.call_id ?? "");
    if (!callId) {
      return;
    }
    const current = ensureEntry(sessionId, String(payload.request_id ?? ""));
    const status: "ok" | "error" = payload.ok === false ? "error" : "ok";
    const durationMs =
      typeof payload.duration_ms === "number" ? Math.max(0, Math.round(payload.duration_ms)) : undefined;
    const existing = current.tools.find((t) => t.callId === callId);
    if (existing) {
      existing.status = status;
      existing.durationMs = durationMs;
    } else {
      const name = String(payload.name ?? "tool");
      current.tools.push({
        callId,
        name,
        displayName: String(payload.display_name || name),
        status,
        durationMs,
      });
    }
    scheduleFlush(sessionId);
  },

  getRequestId(sessionId: string): string {
    return entries.get(sessionId)?.requestId ?? "";
  },

  hasEntry(sessionId: string): boolean {
    return entries.has(sessionId);
  },

  clearSession(sessionId: string): void {
    const entry = entries.get(sessionId);
    if (entry && entry.requestId && (entry.reasoning || entry.tools.length > 0)) {
      closeReasoningSegment(entry, performance.now());
      completedTraces.set(entry.requestId, {
        requestId: entry.requestId,
        reasoning: entry.reasoning,
        reasoningMs: entry.reasoningMs,
        tools: entry.tools.map((t) => ({ ...t })),
      });
      while (completedTraces.size > MAX_RETAINED_TRACES) {
        const oldest = completedTraces.keys().next().value;
        if (oldest !== undefined) {
          completedTraces.delete(oldest);
        } else {
          break;
        }
      }
      emitCompletedTrace(entry.requestId);
    }
    if (!entries.has(sessionId) && !snapshots.has(sessionId)) {
      return;
    }
    entries.delete(sessionId);
    dirtySessions.delete(sessionId);
    emitSession(sessionId);
  },

  subscribe(sessionId: string, listener: Listener): () => void {
    let subs = listenersBySession.get(sessionId);
    if (!subs) {
      subs = new Set();
      listenersBySession.set(sessionId, subs);
    }
    subs.add(listener);
    return () => {
      const current = listenersBySession.get(sessionId);
      if (!current) {
        return;
      }
      current.delete(listener);
      if (current.size === 0) {
        listenersBySession.delete(sessionId);
      }
    };
  },

  getSnapshot(sessionId: string): LiveStreamSnapshot | null {
    return snapshots.get(sessionId) ?? null;
  },

  subscribeTrace(requestId: string, listener: Listener): () => void {
    let subs = traceListenersByRequest.get(requestId);
    if (!subs) {
      subs = new Set();
      traceListenersByRequest.set(requestId, subs);
    }
    subs.add(listener);
    return () => {
      const current = traceListenersByRequest.get(requestId);
      if (!current) {
        return;
      }
      current.delete(listener);
      if (current.size === 0) {
        traceListenersByRequest.delete(requestId);
      }
    };
  },

  getCompletedTrace(requestId: string): CompletedTurnTrace | null {
    return completedTraces.get(requestId) ?? null;
  },
};

export function useLiveStream(sessionId: string | null): LiveStreamSnapshot | null {
  return useSyncExternalStore(
    (onStoreChange) => (sessionId ? streamStore.subscribe(sessionId, onStoreChange) : () => {}),
    () => (sessionId ? streamStore.getSnapshot(sessionId) : null),
    () => null,
  );
}

export function useCompletedTurnTrace(requestId: string | undefined): CompletedTurnTrace | null {
  return useSyncExternalStore(
    (onStoreChange) => (requestId ? streamStore.subscribeTrace(requestId, onStoreChange) : () => {}),
    () => (requestId ? streamStore.getCompletedTrace(requestId) : null),
    () => null,
  );
}
