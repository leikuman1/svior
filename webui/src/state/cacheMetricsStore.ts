/** Isolated external store for per-session live KV-Cache hit rate metrics and
 * Context Window debug refresh notifications.
 *
 * Updates immediately upon WebSocket `llm_result` events and hydrates from
 * `GET /api/sessions/{id}/context-debug` on session switch.
 */

import { useSyncExternalStore } from "react";
import type { SessionCacheStats } from "../types/api";

export interface SessionCacheMetricsSnapshot {
  stats: SessionCacheStats;
  debugRevision: number;
}

const EMPTY_STATS: SessionCacheStats = {
  calls: 0,
  prompt_tokens: 0,
  cached_tokens: 0,
  cache_creation_tokens: 0,
  completion_tokens: 0,
  cache_hit_ratio: 0,
  last_hit_ratio: 0,
  last_prompt_tokens: 0,
  last_cached_tokens: 0,
  recent_ratios: [],
};

type Listener = () => void;

const store = new Map<string, SessionCacheMetricsSnapshot>();
const listenersBySession = new Map<string, Set<Listener>>();

function notify(sessionId: string): void {
  const subs = listenersBySession.get(sessionId);
  if (!subs) {
    return;
  }
  for (const fn of subs) {
    fn();
  }
}

export const cacheMetricsStore = {
  hydrate(sessionId: string, stats: SessionCacheStats): void {
    const prev = store.get(sessionId);
    store.set(sessionId, {
      stats: { ...stats, recent_ratios: [...(stats.recent_ratios ?? [])] },
      debugRevision: prev?.debugRevision ?? 0,
    });
    notify(sessionId);
  },

  recordLlmResult(
    sessionId: string,
    payload: {
      usage?: {
        prompt_tokens?: number;
        cached_tokens?: number;
        cache_creation_tokens?: number;
        completion_tokens?: number;
        cache_hit_ratio?: number;
      };
      cache_stats?: SessionCacheStats;
    },
  ): void {
    const prev = store.get(sessionId);
    const nextRev = (prev?.debugRevision ?? 0) + 1;
    if (payload.cache_stats && typeof payload.cache_stats.calls === "number") {
      store.set(sessionId, {
        stats: {
          ...payload.cache_stats,
          recent_ratios: [...(payload.cache_stats.recent_ratios ?? [])],
        },
        debugRevision: nextRev,
      });
      notify(sessionId);
      return;
    }

    const usage = payload.usage ?? {};
    const prompt = Number(usage.prompt_tokens ?? 0) || 0;
    const cached = Number(usage.cached_tokens ?? 0) || 0;
    const created = Number(usage.cache_creation_tokens ?? 0) || 0;
    const comp = Number(usage.completion_tokens ?? 0) || 0;
    const ratio =
      typeof usage.cache_hit_ratio === "number"
        ? usage.cache_hit_ratio
        : prompt > 0
          ? Math.min(1, cached / prompt)
          : 0;

    const base = prev?.stats ?? EMPTY_STATS;
    const totalPrompt = base.prompt_tokens + prompt;
    const totalCached = base.cached_tokens + cached;
    const recent = [...base.recent_ratios, Number(ratio.toFixed(4))].slice(-12);

    store.set(sessionId, {
      stats: {
        calls: base.calls + 1,
        prompt_tokens: totalPrompt,
        cached_tokens: totalCached,
        cache_creation_tokens: base.cache_creation_tokens + created,
        completion_tokens: base.completion_tokens + comp,
        cache_hit_ratio: totalPrompt > 0 ? Number(Math.min(1, totalCached / totalPrompt).toFixed(4)) : 0,
        last_hit_ratio: Number(ratio.toFixed(4)),
        last_prompt_tokens: prompt,
        last_cached_tokens: cached,
        recent_ratios: recent,
      },
      debugRevision: nextRev,
    });
    notify(sessionId);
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

  getSnapshot(sessionId: string): SessionCacheMetricsSnapshot | null {
    return store.get(sessionId) ?? null;
  },
};

export function useSessionCacheMetrics(
  sessionId: string | null,
): SessionCacheMetricsSnapshot | null {
  return useSyncExternalStore(
    (onStoreChange) =>
      sessionId ? cacheMetricsStore.subscribe(sessionId, onStoreChange) : () => {},
    () => (sessionId ? cacheMetricsStore.getSnapshot(sessionId) : null),
    () => null,
  );
}
