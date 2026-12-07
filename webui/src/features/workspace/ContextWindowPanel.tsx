/** Context Window visual debugger inside the right SplitInspector sidebar.
 *
 * Shows real-time KV-Cache hit ratio & trend, prefix mutation diagnosis,
 * token breakdown stacked bar, recent multi-step call selector, and collapsible
 * redacted views of System Prompt, bound tools, messages, and <system-reminder>.
 */

import {
  memo,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent as ReactKeyboardEvent,
  type MouseEvent as ReactMouseEvent,
  type PointerEvent as ReactPointerEvent,
} from "react";
import type { ContextDebugSnapshot } from "../../types/api";
import { useSessionCacheMetrics } from "../../state/cacheMetricsStore";
import { contextDebugStore, useSessionContextDebug } from "../../state/contextDebugStore";
import { Badge } from "../../components/Badge";
import { ChevronLeftIcon, ChevronRightIcon, CopyIcon } from "../../components/Icons";
import { copyToClipboard } from "../../utils/clipboard";

interface ContextWindowPanelProps {
  sessionId: string;
}

function fmtK(n: number): string {
  if (n >= 10000) {
    return `${Math.round(n / 1000)}k`;
  }
  if (n >= 1000) {
    return `${(n / 1000).toFixed(1).replace(/\.0$/, "")}k`;
  }
  return String(n);
}

function cacheStatusBadge(status: string): { label: string; variant: "ok" | "warn" | "default" } {
  if (status === "prefix_stable") {
    return { label: "前缀稳定", variant: "ok" };
  }
  if (status === "compaction_cached") {
    return { label: "前缀复用压缩", variant: "ok" };
  }
  if (status === "compaction") {
    return { label: "摘要压缩", variant: "default" };
  }
  if (status === "first_turn") {
    return { label: "首轮建缓存", variant: "default" };
  }
  if (status === "system_changed") {
    return { label: "System 变化", variant: "warn" };
  }
  if (status === "tools_changed") {
    return { label: "工具集变化", variant: "warn" };
  }
  if (status === "history_trimmed") {
    return { label: "历史已压缩", variant: "default" };
  }
  return { label: "前缀变更", variant: "warn" };
}

const NAMESPACE_LABELS: Record<string, string> = {
  cloud: "云端工作区",
  memory: "记忆工具",
  task: "后台任务",
  mcp: "MCP 服务",
  node: "本机节点",
  meta: "按需索引",
};

export const ContextWindowPanel = memo(function ContextWindowPanel({
  sessionId,
}: ContextWindowPanelProps) {
  const liveMetrics = useSessionCacheMetrics(sessionId);
  const debugRevision = liveMetrics?.debugRevision ?? 0;
  const cached = useSessionContextDebug(sessionId);

  const [selectedIndex, setSelectedIndex] = useState(0);
  const [copySysState, setCopySysState] = useState<"idle" | "copied" | "failed">("idle");
  const copySysTimerRef = useRef<number | null>(null);
  const stepStripRef = useRef<HTMLDivElement | null>(null);
  const stepBtnRefs = useRef<Array<HTMLButtonElement | null>>([]);
  const [scrollEdges, setScrollEdges] = useState({ overflow: false, left: false, right: false });
  const [isDraggingStrip, setIsDraggingStrip] = useState(false);
  const dragStateRef = useRef<{
    pointerId: number;
    startX: number;
    startScrollLeft: number;
    active: boolean;
    moved: boolean;
  }>({
    pointerId: -1,
    startX: 0,
    startScrollLeft: 0,
    active: false,
    moved: false,
  });
  const suppressClickRef = useRef(false);

  useEffect(() => {
    return () => {
      if (copySysTimerRef.current !== null) {
        window.clearTimeout(copySysTimerRef.current);
      }
    };
  }, []);

  useEffect(() => {
    setSelectedIndex(0);
    contextDebugStore.refresh(sessionId, true);
  }, [sessionId]);

  useEffect(() => {
    if (debugRevision > 0) {
      setSelectedIndex(0);
      contextDebugStore.refresh(sessionId, false);
    }
  }, [sessionId, debugRevision]);

  const data = cached?.data ?? null;
  const loading = cached?.loading ?? !data;
  const error = cached?.error ?? "";
  const loadDebug = () => contextDebugStore.refresh(sessionId, true);

  const recent: ContextDebugSnapshot[] = data?.recent ?? [];
  const active: ContextDebugSnapshot | null = recent[selectedIndex] ?? data?.latest ?? null;
  const stats = liveMetrics?.stats ?? data?.cache_stats;

  const updateScrollEdges = useCallback(() => {
    const el = stepStripRef.current;
    if (!el) {
      setScrollEdges((prev) =>
        prev.overflow || prev.left || prev.right
          ? { overflow: false, left: false, right: false }
          : prev,
      );
      return;
    }
    const maxScroll = el.scrollWidth - el.clientWidth;
    const overflow = maxScroll > 2;
    const left = overflow && el.scrollLeft > 2;
    const right = overflow && el.scrollLeft < maxScroll - 2;
    setScrollEdges((prev) =>
      prev.overflow === overflow && prev.left === left && prev.right === right
        ? prev
        : { overflow, left, right },
    );
  }, []);

  useEffect(() => {
    const el = stepStripRef.current;
    if (!el) {
      return;
    }
    updateScrollEdges();

    const onScroll = () => updateScrollEdges();
    const onWheel = (event: WheelEvent) => {
      if (el.scrollWidth <= el.clientWidth + 1) {
        return;
      }
      if (Math.abs(event.deltaY) >= Math.abs(event.deltaX) && event.deltaY !== 0) {
        event.preventDefault();
        el.scrollLeft += event.deltaY;
      }
    };

    el.addEventListener("scroll", onScroll, { passive: true });
    el.addEventListener("wheel", onWheel, { passive: false });

    let ro: ResizeObserver | null = null;
    if (typeof ResizeObserver !== "undefined") {
      ro = new ResizeObserver(() => updateScrollEdges());
      ro.observe(el);
    }
    return () => {
      el.removeEventListener("scroll", onScroll);
      el.removeEventListener("wheel", onWheel);
      ro?.disconnect();
    };
  }, [recent.length, sessionId, updateScrollEdges]);

  useEffect(() => {
    const el = stepStripRef.current;
    const btn = stepBtnRefs.current[selectedIndex];
    if (!el || !btn) {
      return;
    }
    if (selectedIndex === 0) {
      el.scrollTo({ left: 0, behavior: "smooth" });
      return;
    }
    const pad = 16;
    const btnLeft = btn.offsetLeft;
    const btnRight = btnLeft + btn.offsetWidth;
    const viewLeft = el.scrollLeft;
    const viewRight = viewLeft + el.clientWidth;
    if (btnLeft < viewLeft + pad) {
      el.scrollTo({ left: Math.max(0, btnLeft - pad), behavior: "smooth" });
    } else if (btnRight > viewRight - pad) {
      el.scrollTo({ left: btnRight - el.clientWidth + pad, behavior: "smooth" });
    }
  }, [selectedIndex, recent.length]);

  const scrollStripBy = useCallback((delta: number) => {
    const el = stepStripRef.current;
    if (!el) {
      return;
    }
    el.scrollBy({ left: delta, behavior: "smooth" });
  }, []);

  const handleStripPointerDown = useCallback((event: ReactPointerEvent<HTMLDivElement>) => {
    if (event.button !== 0 || event.pointerType === "touch") {
      return;
    }
    const el = stepStripRef.current;
    if (!el || el.scrollWidth <= el.clientWidth + 1) {
      return;
    }
    dragStateRef.current = {
      pointerId: event.pointerId,
      startX: event.clientX,
      startScrollLeft: el.scrollLeft,
      active: true,
      moved: false,
    };
    suppressClickRef.current = false;
  }, []);

  const handleStripPointerMove = useCallback((event: ReactPointerEvent<HTMLDivElement>) => {
    const drag = dragStateRef.current;
    if (!drag.active || drag.pointerId !== event.pointerId) {
      return;
    }
    const el = stepStripRef.current;
    if (!el) {
      return;
    }
    const dx = event.clientX - drag.startX;
    if (!drag.moved) {
      if (Math.abs(dx) < 4) {
        return;
      }
      drag.moved = true;
      suppressClickRef.current = true;
      setIsDraggingStrip(true);
      try {
        el.setPointerCapture(event.pointerId);
      } catch {
        // Ignore if capture is unsupported.
      }
    }
    el.scrollLeft = drag.startScrollLeft - dx;
  }, []);

  const handleStripPointerEnd = useCallback((event: ReactPointerEvent<HTMLDivElement>) => {
    const drag = dragStateRef.current;
    if (!drag.active || drag.pointerId !== event.pointerId) {
      return;
    }
    const el = stepStripRef.current;
    const hadMoved = drag.moved;
    drag.active = false;
    drag.moved = false;
    setIsDraggingStrip(false);
    if (el && el.hasPointerCapture(event.pointerId)) {
      try {
        el.releasePointerCapture(event.pointerId);
      } catch {
        // Ignore release errors.
      }
    }
    if (hadMoved) {
      window.setTimeout(() => {
        suppressClickRef.current = false;
      }, 0);
    }
  }, []);

  const handleStripClickCapture = useCallback((event: ReactMouseEvent<HTMLDivElement>) => {
    if (suppressClickRef.current) {
      event.preventDefault();
      event.stopPropagation();
      suppressClickRef.current = false;
    }
  }, []);

  const handleStripKeyDown = useCallback(
    (event: ReactKeyboardEvent<HTMLDivElement>) => {
      if (recent.length <= 1) {
        return;
      }
      if (event.key === "ArrowRight") {
        event.preventDefault();
        const next = Math.min(recent.length - 1, selectedIndex + 1);
        setSelectedIndex(next);
        stepBtnRefs.current[next]?.focus();
      } else if (event.key === "ArrowLeft") {
        event.preventDefault();
        const prev = Math.max(0, selectedIndex - 1);
        setSelectedIndex(prev);
        stepBtnRefs.current[prev]?.focus();
      }
    },
    [recent.length, selectedIndex],
  );

  const groupedTools = useMemo(() => {
    if (!active) {
      return [];
    }
    const groups = new Map<string, typeof active.tools>();
    for (const tool of active.tools) {
      const ns = tool.namespace || "cloud";
      const list = groups.get(ns) ?? [];
      list.push(tool);
      groups.set(ns, list);
    }
    return Array.from(groups.entries());
  }, [active]);

  const breakdownSegments = useMemo(() => {
    if (!active) {
      return [];
    }
    const b = active.breakdown;
    const raw = [
      { key: "system", label: "System", tokens: b.system_tokens_est, cls: "seg-system" },
      { key: "tools", label: "Tools", tokens: b.tools_tokens_est, cls: "seg-tools" },
      { key: "history", label: "History", tokens: b.history_tokens_est, cls: "seg-history" },
      { key: "user", label: "User", tokens: b.current_user_tokens_est, cls: "seg-user" },
      { key: "reminder", label: "Reminder", tokens: b.reminder_tokens_est, cls: "seg-reminder" },
      { key: "toolmsg", label: "Tool Msg", tokens: b.tool_messages_tokens_est, cls: "seg-toolmsg" },
    ].filter((s) => s.tokens > 0);
    const total = raw.reduce((sum, s) => sum + s.tokens, 0) || 1;
    return raw.map((s) => ({
      ...s,
      pct: Math.max(2, Math.round((s.tokens / total) * 100)),
    }));
  }, [active]);

  if (error) {
    return (
      <div className="inline-error">
        <span>上下文快照读取失败：{error}</span>
        <button type="button" className="btn btn-sm" onClick={() => void loadDebug()}>
          重试
        </button>
      </div>
    );
  }

  if (!active) {
    return (
      <div className="ctx-empty">
        <p className="muted-text" style={{ margin: 0 }}>
          {loading
            ? "正在读取上下文快照…"
            : "发送一条消息后，此处将实时展示实际发送给模型的 System 前缀、工具清单、Token 构成与 KV-Cache 命中诊断。"}
        </p>
      </div>
    );
  }

  const badge = cacheStatusBadge(active.cache_status);
  const turnPct = Math.round((active.usage.cache_hit_ratio ?? 0) * 100);
  const totalPct = stats && stats.calls > 0 ? Math.round((stats.cache_hit_ratio ?? 0) * 100) : turnPct;
  const contextWindow = active.budget.context_window && active.budget.context_window > 0
    ? active.budget.context_window
    : 128_000;
  const compactTrigger = active.budget.compact_trigger_tokens && active.budget.compact_trigger_tokens > 0
    ? active.budget.compact_trigger_tokens
    : 100_000;
  const windowPct = Math.min(100, Math.round(((active.usage.prompt_tokens ?? 0) / contextWindow) * 100));
  const recentRatios = stats?.recent_ratios ?? [];

  return (
    <div className="ctx-panel">
      {/* 1. Live KV-Cache Health & Prefix Diagnosis Card */}
      <section className="ctx-card">
        <div className="ctx-card-head">
          <span className="inspector-section-title" style={{ margin: 0 }}>
            KV-Cache 诊断
          </span>
          <Badge label={badge.label} variant={badge.variant} />
        </div>

        <div className="ctx-kpi-row">
          <div className="ctx-kpi">
            <span className="ctx-kpi-label">本轮命中</span>
            <strong className="ctx-kpi-val">{turnPct}%</strong>
            <span
              className="ctx-kpi-sub"
              title={`本轮缓存命中 ${active.usage.cached_tokens} / 总输入 ${active.usage.prompt_tokens} tokens`}
            >
              {fmtK(active.usage.cached_tokens)}/{fmtK(active.usage.prompt_tokens)}
            </span>
          </div>
          <div className="ctx-kpi">
            <span className="ctx-kpi-label">会话累计</span>
            <strong className="ctx-kpi-val">{totalPct}%</strong>
            <span
              className="ctx-kpi-sub"
              title={`累计 ${stats?.calls ?? 1} 次调用，命中缓存 ${stats?.cached_tokens ?? active.usage.cached_tokens} tokens`}
            >
              {stats?.calls ?? 1}次·省{fmtK(stats?.cached_tokens ?? active.usage.cached_tokens)}
            </span>
          </div>
          <div className="ctx-kpi">
            <span className="ctx-kpi-label">窗口占比</span>
            <strong className="ctx-kpi-val">{windowPct}%</strong>
            <span
              className="ctx-kpi-sub"
              title={`输入 ${active.usage.prompt_tokens} / 上下文窗口 ${contextWindow} tokens（满 ${compactTrigger} 自动压缩）`}
            >
              {fmtK(active.usage.prompt_tokens)}/{fmtK(contextWindow)}
            </span>
          </div>
        </div>

        <p className="ctx-reason">{active.cache_reason}</p>

        {recentRatios.length > 1 ? (
          <div className="ctx-sparkline" aria-label="最近调用缓存命中率趋势">
            {recentRatios.map((ratio, idx) => {
              const pct = Math.max(8, Math.round(ratio * 100));
              return (
                <div
                  key={idx}
                  className="ctx-spark-bar"
                  style={{ height: `${pct}%` }}
                  title={`第 ${idx + 1} 次：${Math.round(ratio * 100)}%`}
                />
              );
            })}
          </div>
        ) : null}

        <div className="ctx-hash-row">
          <span title="当前环境指纹（节点在线态 + MCP）">env {active.env_fingerprint || "—"}</span>
          <span title="System Prompt 哈希">sys {active.system_hash}</span>
          <span title="Tools Schema 哈希">tools {active.tools_hash}</span>
        </div>
      </section>

      {/* 2. Recent Call Selector (multi-step tool loops) */}
      {recent.length > 1 ? (
        <div
          className={`ctx-step-bar${scrollEdges.left ? " has-left" : ""}${scrollEdges.right ? " has-right" : ""}`}
        >
          {scrollEdges.overflow ? (
            <button
              type="button"
              className="ctx-step-nav"
              aria-label="向左查看更多调用"
              disabled={!scrollEdges.left}
              onClick={() => scrollStripBy(-160)}
            >
              <ChevronLeftIcon size={13} />
            </button>
          ) : null}

          <div
            ref={stepStripRef}
            className={`ctx-step-strip${isDraggingStrip ? " is-dragging" : ""}`}
            role="tablist"
            aria-label="最近模型调用步骤"
            onPointerDown={handleStripPointerDown}
            onPointerMove={handleStripPointerMove}
            onPointerUp={handleStripPointerEnd}
            onPointerCancel={handleStripPointerEnd}
            onClickCapture={handleStripClickCapture}
            onKeyDown={handleStripKeyDown}
          >
            {recent.map((snap, idx) => (
              <button
                key={`${snap.run_id}-${idx}`}
                ref={(node) => {
                  stepBtnRefs.current[idx] = node;
                }}
                type="button"
                role="tab"
                aria-selected={selectedIndex === idx}
                tabIndex={selectedIndex === idx ? 0 : -1}
                className={`ctx-step-btn${selectedIndex === idx ? " is-active" : ""}`}
                onClick={() => setSelectedIndex(idx)}
              >
                {snap.call_kind === "compaction" ? "压缩" : idx === 0 ? "最新" : `-${idx}`} ·{" "}
                {Math.round((snap.usage.cache_hit_ratio ?? 0) * 100)}%
              </button>
            ))}
          </div>

          {scrollEdges.overflow ? (
            <button
              type="button"
              className="ctx-step-nav"
              aria-label="向右查看更多调用"
              disabled={!scrollEdges.right}
              onClick={() => scrollStripBy(160)}
            >
              <ChevronRightIcon size={13} />
            </button>
          ) : null}
        </div>
      ) : null}

      {/* 3. Token Breakdown Stacked Bar */}
      <section className="ctx-card">
        <div className="ctx-card-head">
          <span className="inspector-section-title" style={{ margin: 0 }}>
            Token 构成估算
          </span>
          <span className="muted-text" style={{ fontSize: 11, fontFamily: "var(--font-mono)" }}>
            {active.model} · out {fmtK(active.usage.completion_tokens)}
          </span>
        </div>

        <div className="ctx-stacked-bar" aria-label="上下文 Token 构成条">
          {breakdownSegments.map((seg) => (
            <div
              key={seg.key}
              className={`ctx-bar-seg ${seg.cls}`}
              style={{ flexGrow: seg.tokens }}
              title={`${seg.label}: ~${seg.tokens} tokens (${seg.pct}%)`}
            />
          ))}
        </div>

        <div className="ctx-legend">
          {breakdownSegments.map((seg) => (
            <span key={seg.key} className="ctx-legend-item">
              <span className={`ctx-legend-swatch ${seg.cls}`} />
              <span>
                {seg.label} {fmtK(seg.tokens)}
              </span>
            </span>
          ))}
        </div>
      </section>

      {/* 4. Collapsible Raw Inspection Blocks */}
      <details className="disclosure">
        <summary>
          <span>
            System Prompt（~{fmtK(active.system_prompt.tokens_est)} tok · {active.system_prompt.chars} 字）
          </span>
        </summary>
        <div className="disclosure-body">
          <div className="action-row" style={{ justifyContent: "flex-end", marginTop: 6 }}>
            <button
              type="button"
              className="text-link-btn"
              onClick={async () => {
                const ok = await copyToClipboard(active.system_prompt.preview);
                setCopySysState(ok ? "copied" : "failed");
                if (copySysTimerRef.current !== null) {
                  window.clearTimeout(copySysTimerRef.current);
                }
                copySysTimerRef.current = window.setTimeout(() => {
                  setCopySysState("idle");
                  copySysTimerRef.current = null;
                }, 1400);
              }}
            >
              <CopyIcon size={11} />
              <span>
                {copySysState === "copied" ? "已复制" : copySysState === "failed" ? "复制失败" : "复制"}
              </span>
            </button>
          </div>
          <pre className="raw-pre ctx-pre">{active.system_prompt.preview}</pre>
        </div>
      </details>

      <details className="disclosure">
        <summary>
          <span>
            已绑定工具（{active.tools.length} 个 · ~{fmtK(active.breakdown.tools_tokens_est)} tok）
          </span>
        </summary>
        <div className="disclosure-body">
          <div className="ctx-tool-groups">
            {groupedTools.map(([ns, items]) => (
              <div key={ns} className="ctx-tool-group">
                <div className="ctx-tool-group-title">
                  {NAMESPACE_LABELS[ns] ?? ns} ({items.length})
                </div>
                <div className="ctx-tool-tags">
                  {items.map((tool) => (
                    <span
                      key={tool.wire_name}
                      className="ctx-tool-tag"
                      title={`${tool.canonical_name} · ${tool.schema_chars} chars${tool.read_only ? " · 只读" : ""}`}
                    >
                      {tool.canonical_name}
                    </span>
                  ))}
                </div>
              </div>
            ))}
          </div>
        </div>
      </details>

      <details className="disclosure" open>
        <summary>
          <span>消息窗口序列（{active.messages.length} 条）</span>
        </summary>
        <div className="disclosure-body">
          <div className="ctx-msg-list">
            {active.messages.map((msg) => (
              <div
                key={`${msg.index}-${msg.role}`}
                className={`ctx-msg-item${msg.is_current_turn ? " is-current" : ""}`}
              >
                <div className="ctx-msg-head">
                  <span className="ctx-msg-role">
                    #{msg.index + 1} {msg.role}
                    {msg.name ? ` · ${msg.name}` : ""}
                  </span>
                  <span className="ctx-msg-tok">~{msg.tokens_est} tok</span>
                </div>
                {msg.tool_calls.length > 0 ? (
                  <div className="ctx-msg-tools">调用：{msg.tool_calls.join(", ")}</div>
                ) : null}
                {msg.preview ? <pre className="ctx-msg-preview">{msg.preview}</pre> : null}
                {msg.has_reminder && msg.reminder ? (
                  <div className="ctx-reminder-box">
                    <span className="ctx-reminder-badge">system-reminder（仅模型可见）</span>
                    <pre className="ctx-msg-preview">{msg.reminder}</pre>
                  </div>
                ) : null}
              </div>
            ))}
          </div>
        </div>
      </details>
    </div>
  );
});
