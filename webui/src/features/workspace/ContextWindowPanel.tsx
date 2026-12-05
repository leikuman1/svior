/** Context Window visual debugger inside the right SplitInspector sidebar.
 *
 * Shows real-time KV-Cache hit ratio & trend, prefix mutation diagnosis,
 * token breakdown stacked bar, recent multi-step call selector, and collapsible
 * redacted views of System Prompt, bound tools, messages, and <system-reminder>.
 */

import { memo, useCallback, useEffect, useMemo, useState } from "react";
import type { ContextDebugSnapshot, SessionContextDebugResponse } from "../../types/api";
import { fetchSessionContextDebug } from "../../api/endpoints";
import { cacheMetricsStore, useSessionCacheMetrics } from "../../state/cacheMetricsStore";
import { Badge } from "../../components/Badge";
import { CopyIcon } from "../../components/Icons";
import { copyToClipboard } from "../../components/MarkdownView";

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

  const [data, setData] = useState<SessionContextDebugResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [selectedIndex, setSelectedIndex] = useState(0);
  const [copiedSys, setCopiedSys] = useState(false);

  const loadDebug = useCallback(async () => {
    setLoading(true);
    try {
      const res = await fetchSessionContextDebug(sessionId);
      setData(res);
      setError("");
      setSelectedIndex(0);
      if (res.cache_stats) {
        cacheMetricsStore.hydrate(sessionId, res.cache_stats);
      }
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setLoading(false);
    }
  }, [sessionId]);

  useEffect(() => {
    void loadDebug();
  }, [loadDebug, debugRevision]);

  const recent: ContextDebugSnapshot[] = data?.recent ?? [];
  const active: ContextDebugSnapshot | null = recent[selectedIndex] ?? data?.latest ?? null;
  const stats = liveMetrics?.stats ?? data?.cache_stats;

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
        <div className="ctx-step-strip" role="tablist" aria-label="最近模型调用步骤">
          {recent.map((snap, idx) => (
            <button
              key={`${snap.run_id}-${idx}`}
              type="button"
              role="tab"
              aria-selected={selectedIndex === idx}
              className={`ctx-step-btn${selectedIndex === idx ? " is-active" : ""}`}
              onClick={() => setSelectedIndex(idx)}
            >
              {snap.call_kind === "compaction" ? "压缩" : idx === 0 ? "最新" : `-${idx}`} ·{" "}
              {Math.round((snap.usage.cache_hit_ratio ?? 0) * 100)}%
            </button>
          ))}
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
                if (await copyToClipboard(active.system_prompt.preview)) {
                  setCopiedSys(true);
                  window.setTimeout(() => setCopiedSys(false), 1400);
                }
              }}
            >
              <CopyIcon size={11} />
              <span>{copiedSys ? "已复制" : "复制"}</span>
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
