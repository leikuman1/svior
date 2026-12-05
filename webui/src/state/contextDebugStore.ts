/** Per-session Stale-While-Revalidate (SWR) cache for Context Window debug snapshots.
 *
 * Eliminates tab-switch flicker and redundant HTTP round-trips by keeping the
 * most recently fetched snapshot per session in memory, rehydrating shared
 * system_prompt/tools blocks once, and coalescing rapid multi-step refreshes.
 */

import { useSyncExternalStore } from "react";
import type { ContextDebugSnapshot, SessionContextDebugResponse } from "../types/api";
import { fetchSessionContextDebug } from "../api/endpoints";
import { cacheMetricsStore } from "./cacheMetricsStore";

export interface ContextDebugEntry {
  data: SessionContextDebugResponse | null;
  loading: boolean;
  error: string;
}

type Listener = () => void;

const MAX_CACHED_SESSIONS = 24;
const entries = new Map<string, ContextDebugEntry>();
const listenersBySession = new Map<string, Set<Listener>>();
const inflight = new Map<string, Promise<void>>();
const debounceTimers = new Map<string, number>();

function emit(sessionId: string): void {
  const subs = listenersBySession.get(sessionId);
  if (!subs) {
    return;
  }
  for (const fn of subs) {
    fn();
  }
}

function hydrateResponse(raw: SessionContextDebugResponse): SessionContextDebugResponse {
  const sharedSystems = raw.shared_systems ?? {};
  const sharedTools = raw.shared_tools ?? {};
  const resolveSnap = (snap: ContextDebugSnapshot): ContextDebugSnapshot => {
    const sys =
      snap.system_prompt?.shared && sharedSystems[snap.system_hash]
        ? sharedSystems[snap.system_hash]
        : snap.system_prompt;
    const tools =
      snap.tools_shared && sharedTools[snap.tools_hash]
        ? sharedTools[snap.tools_hash]
        : snap.tools;
    if (sys === snap.system_prompt && tools === snap.tools) {
      return snap;
    }
    return { ...snap, system_prompt: sys, tools };
  };
  return {
    ...raw,
    latest: raw.latest ? resolveSnap(raw.latest) : null,
    recent: (raw.recent ?? []).map(resolveSnap),
  };
}

function putEntry(sessionId: string, entry: ContextDebugEntry): void {
  entries.delete(sessionId);
  entries.set(sessionId, entry);
  while (entries.size > MAX_CACHED_SESSIONS) {
    const oldest = entries.keys().next().value;
    if (oldest !== undefined) {
      entries.delete(oldest);
    } else {
      break;
    }
  }
  emit(sessionId);
}

async function runFetch(sessionId: string): Promise<void> {
  const existing = inflight.get(sessionId);
  if (existing) {
    return existing;
  }
  const prev = entries.get(sessionId);
  // Keep previous data visible during background refresh (zero flicker!).
  putEntry(sessionId, {
    data: prev?.data ?? null,
    loading: !prev?.data,
    error: "",
  });

  const job = (async () => {
    try {
      const raw = await fetchSessionContextDebug(sessionId);
      const hydrated = hydrateResponse(raw);
      putEntry(sessionId, { data: hydrated, loading: false, error: "" });
      if (hydrated.cache_stats) {
        cacheMetricsStore.hydrate(sessionId, hydrated.cache_stats);
      }
    } catch (err) {
      const latestPrev = entries.get(sessionId);
      putEntry(sessionId, {
        data: latestPrev?.data ?? null,
        loading: false,
        error: (err as Error).message,
      });
    } finally {
      inflight.delete(sessionId);
    }
  })();

  inflight.set(sessionId, job);
  return job;
}

export const contextDebugStore = {
  refresh(sessionId: string, immediate = false): void {
    if (!sessionId) {
      return;
    }
    const existingTimer = debounceTimers.get(sessionId);
    if (existingTimer !== undefined) {
      window.clearTimeout(existingTimer);
      debounceTimers.delete(sessionId);
    }
    if (immediate || !entries.get(sessionId)?.data) {
      void runFetch(sessionId);
      return;
    }
    const timer = window.setTimeout(() => {
      debounceTimers.delete(sessionId);
      void runFetch(sessionId);
    }, 140);
    debounceTimers.set(sessionId, timer);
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

  getSnapshot(sessionId: string): ContextDebugEntry | null {
    return entries.get(sessionId) ?? null;
  },
};

export function useSessionContextDebug(sessionId: string | null): ContextDebugEntry | null {
  return useSyncExternalStore(
    (listener) => (sessionId ? contextDebugStore.subscribe(sessionId, listener) : () => {}),
    () => (sessionId ? contextDebugStore.getSnapshot(sessionId) : null),
    () => null,
  );
}
