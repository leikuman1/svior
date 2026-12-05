/** Isolated TopBar pill subscribing strictly to per-session KV-Cache metrics.
 * Clicking opens the right SplitInspector directly on the Context Window tab.
 */

import { memo, useEffect } from "react";
import { fetchSessionContextDebug } from "../api/endpoints";
import { cacheMetricsStore, useSessionCacheMetrics } from "../state/cacheMetricsStore";

interface CacheHitPillProps {
  sessionId: string | null;
  onOpenContextInspector: () => void;
}

function fmtTokens(n: number): string {
  if (n >= 1000) {
    return `${(n / 1000).toFixed(1)}k`;
  }
  return String(n);
}

export const CacheHitPill = memo(function CacheHitPill({
  sessionId,
  onOpenContextInspector,
}: CacheHitPillProps) {
  const entry = useSessionCacheMetrics(sessionId);

  // Hydrate cumulative cache stats once when switching into a session.
  useEffect(() => {
    if (!sessionId) {
      return;
    }
    let cancelled = false;
    void fetchSessionContextDebug(sessionId)
      .then((res) => {
        if (!cancelled && res.cache_stats) {
          cacheMetricsStore.hydrate(sessionId, res.cache_stats);
        }
      })
      .catch(() => {
        // Ignore transient network errors; live llm_result events will populate.
      });
    return () => {
      cancelled = true;
    };
  }, [sessionId]);

  if (!sessionId) {
    return null;
  }

  const stats = entry?.stats;
  const hasCalls = Boolean(stats && stats.calls > 0);
  const lastPct = hasCalls ? Math.round((stats!.last_hit_ratio ?? 0) * 100) : null;
  const totalPct = hasCalls ? ((stats!.cache_hit_ratio ?? 0) * 100).toFixed(1) : "0.0";

  const toneClass =
    lastPct === null
      ? ""
      : lastPct >= 80
        ? " is-ok"
        : lastPct >= 40
          ? " is-warn"
          : "";

  const tooltip = hasCalls
    ? `本轮缓存命中 ${(stats!.last_hit_ratio * 100).toFixed(1)}% (${fmtTokens(stats!.last_cached_tokens)}/${fmtTokens(stats!.last_prompt_tokens)}) · 会话累计 ${totalPct}% (共省 ${fmtTokens(stats!.cached_tokens)} tokens) · 点击查看上下文窗口`
    : "点击展开右侧上下文窗口调试面板";

  return (
    <button
      type="button"
      className="topbar-meta-chip topbar-meta-btn cache-hit-pill"
      title={tooltip}
      aria-label={hasCalls ? `缓存命中率 ${lastPct}%，点击查看上下文窗口` : "打开上下文窗口"}
      onClick={onOpenContextInspector}
    >
      <span className={`cache-hit-dot${toneClass}`} aria-hidden="true" />
      <span>{lastPct !== null ? `Cache ${lastPct}%` : "Context"}</span>
    </button>
  );
});
