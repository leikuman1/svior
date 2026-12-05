import { useCallback, useEffect, useMemo, useState } from "react";
import type { PublicConfig } from "../../types/api";
import { Badge } from "../../components/Badge";
import { PanelSaveBar } from "./PanelSaveBar";
import { EMPTY_SECRET, SecretField, type SecretFieldState } from "./SecretField";

interface ModelPanelProps {
  config: PublicConfig;
  onSaveConfig: (revision: number, patch: Record<string, unknown>) => Promise<void>;
}

export function ModelPanel({ config, onSaveConfig }: ModelPanelProps) {
  const [llmBaseUrl, setLlmBaseUrl] = useState("");
  const [llmModel, setLlmModel] = useState("");
  const [llmKey, setLlmKey] = useState<SecretFieldState>(EMPTY_SECRET);
  const [contextWindow, setContextWindow] = useState(128000);
  const [compactTrigger, setCompactTrigger] = useState(100000);

  const [embedEnabled, setEmbedEnabled] = useState(false);
  const [embedBaseUrl, setEmbedBaseUrl] = useState("");
  const [embedModel, setEmbedModel] = useState("");
  const [embedKey, setEmbedKey] = useState<SecretFieldState>(EMPTY_SECRET);
  const [saving, setSaving] = useState(false);

  const sync = useCallback((source: PublicConfig) => {
    setLlmBaseUrl(source.llm?.base_url ?? "");
    setLlmModel(source.llm?.model ?? "");
    setLlmKey(EMPTY_SECRET);
    setContextWindow(source.llm?.context_window ?? 128000);
    setCompactTrigger(source.llm?.compact_trigger_tokens ?? 100000);
    setEmbedEnabled(Boolean(source.embedding?.enabled));
    setEmbedBaseUrl(source.embedding?.base_url ?? "");
    setEmbedModel(source.embedding?.model ?? "");
    setEmbedKey(EMPTY_SECRET);
  }, []);

  useEffect(() => {
    sync(config);
  }, [config, sync]);

  const isDirty = useMemo(() => {
    return (
      llmBaseUrl !== (config.llm?.base_url ?? "") ||
      llmModel !== (config.llm?.model ?? "") ||
      contextWindow !== (config.llm?.context_window ?? 128000) ||
      compactTrigger !== (config.llm?.compact_trigger_tokens ?? 100000) ||
      Boolean(llmKey.value) ||
      llmKey.clear ||
      embedEnabled !== Boolean(config.embedding?.enabled) ||
      embedBaseUrl !== (config.embedding?.base_url ?? "") ||
      embedModel !== (config.embedding?.model ?? "") ||
      Boolean(embedKey.value) ||
      embedKey.clear
    );
  }, [
    config,
    llmBaseUrl,
    llmModel,
    contextWindow,
    compactTrigger,
    llmKey,
    embedEnabled,
    embedBaseUrl,
    embedModel,
    embedKey,
  ]);

  async function handleSave() {
    setSaving(true);
    try {
      const llmPatch: Record<string, unknown> = {
        base_url: llmBaseUrl.trim(),
        model: llmModel.trim(),
        context_window: Number(contextWindow),
        compact_trigger_tokens: Number(compactTrigger),
      };
      if (llmKey.clear || llmKey.value) {
        llmPatch.api_key = llmKey.clear ? "" : llmKey.value;
      }

      const embedPatch: Record<string, unknown> = {
        enabled: embedEnabled,
        base_url: embedBaseUrl.trim(),
        model: embedModel.trim(),
      };
      if (embedKey.clear || embedKey.value) {
        embedPatch.api_key = embedKey.clear ? "" : embedKey.value;
      }

      await onSaveConfig(config._revision, {
        llm: llmPatch,
        embedding: embedPatch,
      });
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="settings-panel-stack">
      <div className="settings-panel-intro">
        <h3>模型与向量</h3>
        <p>配置主对话 OpenAI 兼容端点，以及可选的记忆语义检索 Embedding 模型。</p>
      </div>

      <section className="pref-group">
        <div className="pref-group-header">
          <h4>主模型（OpenAI 兼容接口）</h4>
          <Badge label="即时生效" variant="ok" />
        </div>
        <div className="pref-grid">
          <label className="field">
            <span className="field-label">接口地址（不含 /chat/completions）</span>
            <input
              className="input"
              value={llmBaseUrl}
              onChange={(event) => setLlmBaseUrl(event.target.value)}
            />
          </label>
          <label className="field">
            <span className="field-label">模型名称</span>
            <input
              id="settings-model"
              className="input"
              value={llmModel}
              onChange={(event) => setLlmModel(event.target.value)}
            />
          </label>
        </div>
        <SecretField
          label="API Key"
          configured={Boolean(config.llm?.api_key_configured)}
          state={llmKey}
          onChange={setLlmKey}
        />
        <div className="pref-grid">
          <label className="field">
            <span className="field-label">上下文窗口（tokens）</span>
            <input
              type="number"
              min={2048}
              max={2000000}
              step={1000}
              className="input"
              value={contextWindow}
              onChange={(event) => setContextWindow(Number(event.target.value))}
            />
          </label>
          <label className="field">
            <span className="field-label">自动压缩阈值（tokens）</span>
            <input
              type="number"
              min={512}
              max={1999000}
              step={1000}
              className="input"
              value={compactTrigger}
              onChange={(event) => setCompactTrigger(Number(event.target.value))}
            />
          </label>
        </div>
        <p className="muted-text" style={{ margin: 0, fontSize: 12 }}>
          对话历史默认只追加、不滑窗截断以保护 KV-Cache；输入达到自动压缩阈值后，复用原前缀生成结构化摘要并落盘检查点。
        </p>
      </section>

      <section className="pref-group">
        <div className="pref-group-header">
          <h4>向量检索（Embedding API）</h4>
          <Badge
            label={embedEnabled ? "已开启 · 需重启" : "默认关闭（本地 FTS5）"}
            variant={embedEnabled ? "warn" : "default"}
          />
        </div>
        <label className="checkbox-row">
          <input
            type="checkbox"
            checked={embedEnabled}
            onChange={(event) => setEmbedEnabled(event.target.checked)}
          />
          <span>启用外部 Embedding API 增强记忆语义检索</span>
        </label>
        {embedEnabled ? (
          <>
            <div className="pref-grid">
              <label className="field">
                <span className="field-label">Embedding 接口地址</span>
                <input
                  className="input"
                  placeholder="留空继承主模型地址"
                  value={embedBaseUrl}
                  onChange={(event) => setEmbedBaseUrl(event.target.value)}
                />
              </label>
              <label className="field">
                <span className="field-label">向量模型</span>
                <input
                  className="input"
                  placeholder="例如 text-embedding-3-small / embedding-3"
                  value={embedModel}
                  onChange={(event) => setEmbedModel(event.target.value)}
                />
              </label>
            </div>
            <SecretField
              label="Embedding API Key"
              configured={Boolean(config.embedding?.api_key_configured)}
              state={embedKey}
              onChange={setEmbedKey}
            />
          </>
        ) : null}
      </section>

      <PanelSaveBar
        isDirty={isDirty}
        saving={saving}
        revision={config._revision}
        onReset={() => sync(config)}
        onSave={() => void handleSave()}
      />
    </div>
  );
}
