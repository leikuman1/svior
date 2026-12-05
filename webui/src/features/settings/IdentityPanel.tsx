import { useCallback, useEffect, useMemo, useState } from "react";
import type { AppSnapshot, PublicConfig } from "../../types/api";
import { bindIdentity, unbindIdentity } from "../../api/endpoints";
import { Badge } from "../../components/Badge";
import { PanelSaveBar } from "./PanelSaveBar";

interface IdentityPanelProps {
  config: PublicConfig;
  snapshot: AppSnapshot | null;
  onSaveConfig: (revision: number, patch: Record<string, unknown>) => Promise<void>;
  onRefresh: () => void;
  onNotice: (text: string, isError?: boolean) => void;
}

export function IdentityPanel({
  config,
  snapshot,
  onSaveConfig,
  onRefresh,
  onNotice,
}: IdentityPanelProps) {
  const [agentName, setAgentName] = useState("");
  const [persona, setPersona] = useState("");
  const [recentTurns, setRecentTurns] = useState(12);
  const [historyChars, setHistoryChars] = useState(12000);
  const [residentChars, setResidentChars] = useState(4000);
  const [recallChars, setRecallChars] = useState(6000);
  const [saving, setSaving] = useState(false);

  const [channel, setChannel] = useState<"feishu" | "qq">("feishu");
  const [externalInput, setExternalInput] = useState("");
  const [bindBusy, setBindBusy] = useState(false);

  const sync = useCallback((source: PublicConfig) => {
    setAgentName(source.identity?.name ?? "");
    setPersona(source.identity?.persona ?? "");
    setRecentTurns(source.context?.recent_turns ?? 12);
    setHistoryChars(source.context?.history_chars ?? 12000);
    setResidentChars(source.context?.resident_chars ?? 4000);
    setRecallChars(source.context?.recall_chars ?? 6000);
  }, []);

  useEffect(() => {
    sync(config);
  }, [config, sync]);

  const isDirty = useMemo(() => {
    return (
      agentName !== (config.identity?.name ?? "") ||
      persona !== (config.identity?.persona ?? "") ||
      recentTurns !== (config.context?.recent_turns ?? 12) ||
      historyChars !== (config.context?.history_chars ?? 12000) ||
      residentChars !== (config.context?.resident_chars ?? 4000) ||
      recallChars !== (config.context?.recall_chars ?? 6000)
    );
  }, [config, agentName, persona, recentTurns, historyChars, residentChars, recallChars]);

  async function handleSave() {
    setSaving(true);
    try {
      await onSaveConfig(config._revision, {
        identity: { name: agentName.trim(), persona: persona.trim() },
        context: {
          recent_turns: Number(recentTurns),
          history_chars: Number(historyChars),
          resident_chars: Number(residentChars),
          recall_chars: Number(recallChars),
        },
      });
    } finally {
      setSaving(false);
    }
  }

  async function handleBind() {
    const externalId = externalInput.trim();
    if (channel === "feishu" && !/^ou_[A-Za-z0-9_-]{4,128}$/.test(externalId)) {
      onNotice("请输入飞书个人 Open ID（以 ou_ 开头）。", true);
      return;
    }
    if (channel === "qq" && !/^[0-9]{5,20}$/.test(externalId)) {
      onNotice("请输入个人 QQ 号（5 至 20 位数字），不支持群聊绑定。", true);
      return;
    }
    setBindBusy(true);
    try {
      await bindIdentity(channel, externalId, "owner");
      setExternalInput("");
      onNotice("已绑定个人账号。");
      onRefresh();
    } catch (error) {
      onNotice((error as Error).message, true);
    } finally {
      setBindBusy(false);
    }
  }

  async function handleUnbind(ch: string, externalId: string) {
    setBindBusy(true);
    try {
      await unbindIdentity(ch, externalId);
      onNotice("绑定已解除。");
      onRefresh();
    } catch (error) {
      onNotice((error as Error).message, true);
    } finally {
      setBindBusy(false);
    }
  }

  const identity = snapshot?.identity ?? {};
  const context = snapshot?.context ?? {};
  const status = snapshot?.status ?? {};
  const bindings = identity.bindings ?? [];

  return (
    <div className="settings-panel-stack">
      <div className="settings-panel-intro">
        <h3>身份与偏好</h3>
        <p>管理持久智能体名称、角色设定、上下文预算以及外部私聊账号绑定。</p>
      </div>

      <section className="pref-group">
        <div className="pref-group-header">
          <h4>人格与上下文预算</h4>
          <Badge label="即时生效" variant="ok" />
        </div>
        <label className="field">
          <span className="field-label">智能体名称</span>
          <input
            className="input"
            value={agentName}
            onChange={(event) => setAgentName(event.target.value)}
          />
        </label>
        <label className="field">
          <span className="field-label">角色设定</span>
          <textarea
            className="textarea"
            value={persona}
            onChange={(event) => setPersona(event.target.value)}
          />
        </label>
        <div className="pref-grid">
          <label className="field">
            <span className="field-label">最近对话轮数</span>
            <input
              type="number"
              min={0}
              className="input"
              value={recentTurns}
              onChange={(event) => setRecentTurns(Number(event.target.value))}
            />
          </label>
          <label className="field">
            <span className="field-label">历史字符预算</span>
            <input
              type="number"
              min={0}
              className="input"
              value={historyChars}
              onChange={(event) => setHistoryChars(Number(event.target.value))}
            />
          </label>
          <label className="field">
            <span className="field-label">常驻偏好字符预算</span>
            <input
              type="number"
              min={0}
              className="input"
              value={residentChars}
              onChange={(event) => setResidentChars(Number(event.target.value))}
            />
          </label>
          <label className="field">
            <span className="field-label">记忆检索字符预算</span>
            <input
              type="number"
              min={0}
              className="input"
              value={recallChars}
              onChange={(event) => setRecallChars(Number(event.target.value))}
            />
          </label>
        </div>
      </section>

      <PanelSaveBar
        isDirty={isDirty}
        saving={saving}
        revision={config._revision}
        onReset={() => sync(config)}
        onSave={() => void handleSave()}
      />

      <section className="pref-group">
        <div className="pref-group-header">
          <h4>外部私聊账号绑定（可选）</h4>
        </div>
        <p className="muted-text" style={{ margin: 0, fontSize: 12.5 }}>
          外部绑定仅共享个人记忆作用域，不提升工具权限。
        </p>
        <div className="action-row" style={{ flexWrap: "wrap" }}>
          <select
            className="select"
            style={{ width: "auto", minWidth: 100 }}
            value={channel}
            onChange={(event) => setChannel(event.target.value as "feishu" | "qq")}
          >
            <option value="feishu">飞书</option>
            <option value="qq">QQ</option>
          </select>
          <input
            className="input"
            style={{ maxWidth: 260 }}
            placeholder={channel === "feishu" ? "飞书 Open ID（ou_...）" : "所有者个人 QQ 号"}
            value={externalInput}
            onChange={(event) => setExternalInput(event.target.value)}
          />
          <button
            type="button"
            className="btn btn-sm"
            disabled={bindBusy || !externalInput.trim()}
            onClick={() => void handleBind()}
          >
            绑定账号
          </button>
        </div>
        {bindings.length === 0 ? (
          <p className="muted-text" style={{ margin: 0, fontSize: 12.5 }}>
            暂无外部私聊绑定。
          </p>
        ) : (
          <div className="row-list">
            {bindings.slice(0, 200).map((binding) => (
              <div key={`${binding.channel}:${binding.external_id}`} className="row-item">
                <span>
                  {binding.channel} · {binding.external_id} → {binding.principal || "owner"}
                </span>
                <button
                  type="button"
                  className="btn btn-sm"
                  disabled={bindBusy}
                  onClick={() => void handleUnbind(binding.channel, binding.external_id)}
                >
                  解除绑定
                </button>
              </div>
            ))}
          </div>
        )}
      </section>

      <section className="pref-group">
        <div className="pref-group-header">
          <h4>运行时摘要</h4>
        </div>
        <div className="kv-grid">
          <span className="kv-key">持久编号</span>
          <span className="kv-val" style={{ fontFamily: "var(--font-mono)", fontSize: 12 }}>
            {identity.id || "—"}
          </span>
          <span className="kv-key">最近对话 / 偏好</span>
          <span className="kv-val">
            {context.history_turns ?? 0} 轮 ·{" "}
            {Array.isArray(context.preferences) ? context.preferences.length : 0} 条常驻偏好
          </span>
          <span className="kv-key">KV-Cache 累计命中率</span>
          <span className="kv-val" style={{ fontFamily: "var(--font-mono)", fontSize: 12 }}>
            {status.prompt_tokens_total
              ? `${((status.cache_hit_ratio ?? 0) * 100).toFixed(1)}% (${status.cached_tokens_total ?? 0}/${status.prompt_tokens_total})`
              : "尚无调用统计"}
          </span>
        </div>
      </section>
    </div>
  );
}
