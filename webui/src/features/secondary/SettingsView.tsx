import { useCallback, useEffect, useMemo, useState } from "react";
import type { PublicConfig } from "../../types/api";
import { Badge } from "../../components/Badge";

interface SettingsViewProps {
  config: PublicConfig | null;
  onSaveConfig: (revision: number, patch: Record<string, unknown>) => Promise<void>;
}

interface SecretFieldState {
  value: string;
  clear: boolean;
}

const EMPTY_SECRET: SecretFieldState = { value: "", clear: false };

function SecretField({
  label,
  configured,
  state,
  onChange,
}: {
  label: string;
  configured: boolean;
  state: SecretFieldState;
  onChange: (next: SecretFieldState) => void;
}) {
  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
      <label className="field">
        <span className="field-label">{label}</span>
        <input
          type="password"
          autoComplete="new-password"
          className="input"
          disabled={state.clear}
          placeholder={configured ? "已配置，留空保留" : label}
          value={state.value}
          onChange={(event) => onChange({ ...state, value: event.target.value })}
        />
      </label>
      <label className="checkbox-row">
        <input
          type="checkbox"
          checked={state.clear}
          onChange={(event) => onChange({ ...state, clear: event.target.checked })}
        />
        <span className="muted-text">清除已保存的值（环境变量仍可生效）</span>
      </label>
    </div>
  );
}

export function SettingsView({ config, onSaveConfig }: SettingsViewProps) {
  const [llmBaseUrl, setLlmBaseUrl] = useState("");
  const [llmModel, setLlmModel] = useState("");
  const [llmKey, setLlmKey] = useState<SecretFieldState>(EMPTY_SECRET);

  const [agentName, setAgentName] = useState("");
  const [persona, setPersona] = useState("");
  const [recentTurns, setRecentTurns] = useState(12);
  const [historyChars, setHistoryChars] = useState(12000);
  const [residentChars, setResidentChars] = useState(4000);
  const [recallChars, setRecallChars] = useState(6000);

  const [embedEnabled, setEmbedEnabled] = useState(false);
  const [embedBaseUrl, setEmbedBaseUrl] = useState("");
  const [embedModel, setEmbedModel] = useState("");
  const [embedKey, setEmbedKey] = useState<SecretFieldState>(EMPTY_SECRET);

  const [saving, setSaving] = useState(false);

  const syncFromConfig = useCallback((source: PublicConfig) => {
    setLlmBaseUrl(source.llm?.base_url ?? "");
    setLlmModel(source.llm?.model ?? "");
    setLlmKey(EMPTY_SECRET);

    setAgentName(source.identity?.name ?? "");
    setPersona(source.identity?.persona ?? "");
    setRecentTurns(source.context?.recent_turns ?? 12);
    setHistoryChars(source.context?.history_chars ?? 12000);
    setResidentChars(source.context?.resident_chars ?? 4000);
    setRecallChars(source.context?.recall_chars ?? 6000);

    setEmbedEnabled(Boolean(source.embedding?.enabled));
    setEmbedBaseUrl(source.embedding?.base_url ?? "");
    setEmbedModel(source.embedding?.model ?? "");
    setEmbedKey(EMPTY_SECRET);
  }, []);

  useEffect(() => {
    if (config) {
      syncFromConfig(config);
    }
  }, [config, syncFromConfig]);

  const isDirty = useMemo(() => {
    if (!config) {
      return false;
    }
    return (
      llmBaseUrl !== (config.llm?.base_url ?? "") ||
      llmModel !== (config.llm?.model ?? "") ||
      Boolean(llmKey.value) ||
      llmKey.clear ||
      agentName !== (config.identity?.name ?? "") ||
      persona !== (config.identity?.persona ?? "") ||
      recentTurns !== (config.context?.recent_turns ?? 12) ||
      historyChars !== (config.context?.history_chars ?? 12000) ||
      residentChars !== (config.context?.resident_chars ?? 4000) ||
      recallChars !== (config.context?.recall_chars ?? 6000) ||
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
    llmKey,
    agentName,
    persona,
    recentTurns,
    historyChars,
    residentChars,
    recallChars,
    embedEnabled,
    embedBaseUrl,
    embedModel,
    embedKey,
  ]);

  if (!config) {
    return (
      <div className="secondary-scroll">
        <div className="secondary-container">
          <p className="muted-text">正在读取配置…</p>
        </div>
      </div>
    );
  }

  async function handleSave() {
    if (!config) {
      return;
    }
    setSaving(true);
    try {
      const llmPatch: Record<string, unknown> = {
        base_url: llmBaseUrl.trim(),
        model: llmModel.trim(),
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

  const restartRequired = config._effective?.restart_required ?? [];

  return (
    <div className="secondary-scroll">
      <div className="secondary-container">
        <div className="page-intro">
          <h2>设置</h2>
          <p>精简为核心模型与个人身份设定；常规改动保存后即时生效。</p>
        </div>

        {restartRequired.length > 0 ? (
          <div className="inline-notice" role="status">
            待重启字段：{restartRequired.join("、")}
          </div>
        ) : null}

        <section className="pref-group">
          <div className="pref-group-header">
            <h3>主模型（OpenAI 兼容接口）</h3>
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
        </section>

        <section className="pref-group">
          <div className="pref-group-header">
            <h3>身份与上下文预算</h3>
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

        <details className="pref-group">
          <summary className="pref-group-summary">
            <span>高级选项（可选向量检索）</span>
            <Badge label={embedEnabled ? "已开启" : "默认关闭"} variant="default" />
          </summary>
          <div style={{ display: "flex", flexDirection: "column", gap: 12, marginTop: 12 }}>
            <label className="checkbox-row">
              <input
                type="checkbox"
                checked={embedEnabled}
                onChange={(event) => setEmbedEnabled(event.target.checked)}
              />
              <span>启用外部 Embedding 向量检索（关闭时使用本地 SQLite FTS5，需重启生效）</span>
            </label>
            {embedEnabled ? (
              <>
                <div className="pref-grid">
                  <label className="field">
                    <span className="field-label">Embedding API 地址</span>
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
                      value={embedModel}
                      onChange={(event) => setEmbedModel(event.target.value)}
                    />
                  </label>
                </div>
                <SecretField
                  label="向量检索 API Key"
                  configured={Boolean(config.embedding?.api_key_configured)}
                  state={embedKey}
                  onChange={setEmbedKey}
                />
              </>
            ) : null}
          </div>
        </details>

        <div className="sticky-save-bar">
          <div className="action-row">
            {isDirty ? (
              <Badge label="有未保存的更改" variant="warn" />
            ) : (
              <span className="muted-text" style={{ fontSize: 12.5 }}>
                已同步 · rev #{config._revision}
              </span>
            )}
          </div>
          <div className="action-row">
            {isDirty ? (
              <button
                type="button"
                className="btn btn-sm"
                disabled={saving}
                onClick={() => syncFromConfig(config)}
              >
                还原更改
              </button>
            ) : null}
            <button
              type="button"
              className="btn btn-primary"
              disabled={saving}
              onClick={() => void handleSave()}
            >
              {saving ? "保存中…" : "保存设置"}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
