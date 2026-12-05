/** Isolated external store for high-frequency token streaming.
 *
 * Coalesces incoming WebSocket `llm_delta` frames into at most one React commit
 * per animation frame (~60 FPS) and notifies only subscribers watching the
 * affected session, keeping App, SessionList, and message history at zero
 * re-renders during 200-300 tokens/s bursts.
 */

import { useSyncExternalStore } from "react";
import type { StreamDeltaPayload } from "../types/api";

export interface LiveStreamSnapshot {
  requestId: string;
  content: string;
  reasoning: string;
  reasoningDone: boolean;
}

interface MutableEntry {
  requestId: string;
  content: string;
  reasoning: string;
  reasoningDone: boolean;
}

type Listener = () => void;

const entries = new Map<string, MutableEntry>();
const snapshots = new Map<string, LiveStreamSnapshot>();
const listenersBySession = new Map<string, Set<Listener>>();
const dirtySessions = new Set<string>();
let rafId: number | null = null;

function emitSession(sessionId: string): void {
  const entry = entries.get(sessionId);
  if (entry) {
    snapshots.set(sessionId, {
      requestId: entry.requestId,
      content: entry.content,
      reasoning: entry.reasoning,
      reasoningDone: entry.reasoningDone,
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

export const streamStore = {
  beginRequest(sessionId: string, requestId: string): void {
    entries.set(sessionId, {
      requestId,
      content: "",
      reasoning: "",
      reasoningDone: false,
    });
    dirtySessions.delete(sessionId);
    emitSession(sessionId);
  },

  appendDelta(sessionId: string, payload: StreamDeltaPayload & { channel?: string }): void {
    const delta = payload.delta ?? "";
    if (!delta && !payload.reset) {
      return;
    }
    const reqId = payload.request_id ?? "";
    const channel = payload.channel === "reasoning" ? "reasoning" : "content";
    let current = entries.get(sessionId);
    const isSameRequest = !reqId || !current?.requestId || current.requestId === reqId;

    if (!current || !isSameRequest) {
      current = {
        requestId: reqId,
        content: "",
        reasoning: "",
        reasoningDone: false,
      };
      entries.set(sessionId, current);
    } else if (reqId && !current.requestId) {
      current.requestId = reqId;
    }

    if (channel === "reasoning") {
      current.reasoning = payload.reset ? delta : `${current.reasoning}${delta}`;
      current.reasoningDone = false;
    } else {
      current.content = payload.reset ? delta : `${current.content}${delta}`;
      if (current.content) {
        current.reasoningDone = true;
      }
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
};

export function useLiveStream(sessionId: string | null): LiveStreamSnapshot | null {
  return useSyncExternalStore(
    (onStoreChange) => (sessionId ? streamStore.subscribe(sessionId, onStoreChange) : () => {}),
    () => (sessionId ? streamStore.getSnapshot(sessionId) : null),
    () => null,
  );
}
