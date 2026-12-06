import { useCallback, useEffect, useMemo, useState } from "react";
import type { AppSnapshot, PublicConfig, SoulDocument } from "../../types/api";
import { bindIdentity, fetchSoul, saveSoul, unbindIdentity } from "../../api/endpoints";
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
  const [soulDoc, setSoulDoc] = useState<SoulDocument | null>(null);
  const [soulContent, setSoulContent] = useState("");
  const [soulLoading, setSoulLoading] = useState(true);
  const [saving, setSaving] = useState(false);

  const [externalInput, setExternalInput] = useState("");
  const [bindBusy, setBindBusy] = useState(false);

  const syncName = useCallback((source: PublicConfig) => {
    setAgentName(source.identity?.name ?? "Svior");
  }, []);

  useEffect(() => {
    syncName(config);
  }, [config, syncName]);

  const loadSoul = useCallback(async () => {
    setSoulLoading(true);
    try {
      const doc = await fetchSoul();
      setSoulDoc(doc);
      setSoulContent(doc.content ?? "");
    } catch (error) {
      onNotice((error as Error).message, true);
    } finally {
      setSoulLoading(false);
    }
  }, [onNotice]);

  useEffect(() => {
    void loadSoul();
  }, [loadSoul]);

  const nameDirty = agentName !== (config.identity?.name ?? "Svior");
  const soulDirty = soulDoc !== null && soulContent !== (soulDoc.content ?? "");
  const isDirty = nameDirty || soulDirty;

  const activePresetId = useMemo(() => {
    if (!soulDoc?.presets) return "";
    const normalized = soulContent.replace(/\r\n/g, "\n").trim();
    const match = soulDoc.presets.find((p) => p.content.replace(/\r\n/g, "\n").trim() === normalized);
    return match?.id ?? "";
  }, [soulDoc, soulContent]);

  async function handleSave() {
    setSaving(true);
    try {
      if (nameDirty) {
        const cleanName = agentName.trim() || "Svior";
        await onSaveConfig(config._revision, {
          identity: { name: cleanName },
        });
      }
      if (soulDirty) {
        const saved = await saveSoul(soulContent);
        setSoulDoc(saved);
        setSoulContent(saved.content);
        if (!nameDirty) {
          onNotice("SOUL.md 已保存，后续对话立即生效。");
        }
      }
    } catch (error) {
      onNotice((error as Error).message, true);
    } finally {
      setSaving(false);
    }
  }

  function handleReset() {
    syncName(config);
    if (soulDoc) {
      setSoulContent(soulDoc.content);
    }
  }

  async function handleBind() {
    const externalId = externalInput.trim();
    if (!/^ou_[A-Za-z0-9_-]{4,128}$/.test(externalId)) {
      onNotice("请输入飞书个人 Open ID（以 ou_ 开头）。", true);
      return;
    }
    setBindBusy(true);
    try {
      await bindIdentity("feishu", externalId, "owner");
      setExternalInput("");
      onNotice("已绑定飞书个人账号。");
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
  const maxSoulChars = soulDoc?.max_chars ?? 8000;

  return (
    <div className="settings-panel-stack">
      <div className="settings-panel-intro">
        <h3>身份与灵魂</h3>
        <p>自定义助手名称与 SOUL.md 人格文件（情感陪伴、语气风格与场景自适应），并管理飞书私聊账号绑定。</p>
      </div>

      <section className="pref-group">
        <div className="pref-group-header">
          <h4>智能体名称</h4>
          <Badge label="即时生效" variant="ok" />
        </div>
        <label className="field">
          <span className="field-label">名称（留空默认使用 Svior）</span>
          <input
            className="input"
            placeholder="Svior"
            value={agentName}
            onChange={(event) => setAgentName(event.target.value)}
          />
        </label>
      </section>

      <section className="pref-group">
        <div className="pref-group-header">
          <h4>灵魂设定（SOUL.md）</h4>
          <Badge label="静态前缀 · KV-Cache 友好" variant="ok" />
        </div>
        <p className="muted-text" style={{ margin: 0, fontSize: 12.5 }}>
          注入到顶层 System Prompt 的 &lt;soul&gt; 段，平时对话保持逐字节稳定；点击预设可快速切换模板，再按自己喜好微调。
        </p>

        {soulDoc?.presets && soulDoc.presets.length > 0 ? (
          <div className="action-row" style={{ flexWrap: "wrap", gap: 6 }}>
            {soulDoc.presets.map((preset) => {
              const selected = activePresetId === preset.id;
              return (
                <button
                  key={preset.id}
                  type="button"
                  className={`btn btn-sm${selected ? " btn-primary" : ""}`}
                  title={preset.summary}
                  onClick={() => setSoulContent(preset.content)}
                >
                  {preset.label}
                </button>
              );
            })}
          </div>
        ) : null}

        <label className="field">
          <div
            style={{
              display: "flex",
              justifyContent: "space-between",
              alignItems: "center",
              gap: 8,
            }}
          >
            <span className="field-label">Markdown 正文（{soulDoc?.path ? "data/SOUL.md" : "SOUL.md"}）</span>
            <span
              className="muted-text"
              style={{ fontFamily: "var(--font-mono)", fontSize: 11.5 }}
            >
              {soulContent.length} / {maxSoulChars}
            </span>
          </div>
          <textarea
            className="textarea"
            rows={12}
            disabled={soulLoading}
            placeholder={soulLoading ? "正在读取 SOUL.md…" : "在这里自由描述她的性格、情感支持方式与表达边界…"}
            style={{
              minHeight: 230,
              fontFamily: "var(--font-mono)",
              fontSize: 12.5,
              lineHeight: 1.6,
            }}
            value={soulContent}
            onChange={(event) => setSoulContent(event.target.value)}
          />
        </label>
      </section>

      <PanelSaveBar
        isDirty={isDirty}
        saving={saving}
        revision={config._revision}
        onReset={handleReset}
        onSave={() => void handleSave()}
      />

      <section className="pref-group">
        <div className="pref-group-header">
          <h4>飞书私聊账号绑定（可选）</h4>
        </div>
        <p className="muted-text" style={{ margin: 0, fontSize: 12.5 }}>
          外部绑定仅共享个人记忆作用域，不提升工具权限。
        </p>
        <div className="action-row" style={{ flexWrap: "wrap" }}>
          <input
            className="input"
            style={{ maxWidth: 280 }}
            placeholder="飞书个人 Open ID（ou_...）"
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
