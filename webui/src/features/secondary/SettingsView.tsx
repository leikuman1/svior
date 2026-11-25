import { useEffect, useState } from "react";
import type { PublicConfig } from "../../types/api";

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

  const [embedEnabled, setEmbedEnabled] = useState(false);
  const [embedBaseUrl, setEmbedBaseUrl] = useState("");
  const [embedModel, setEmbedModel] = useState("");
  const [embedKey, setEmbedKey] = useState<SecretFieldState>(EMPTY_SECRET);

  const [agentName, setAgentName] = useState("");
  const [persona, setPersona] = useState("");
  const [recentTurns, setRecentTurns] = useState(12);
  const [historyChars, setHistoryChars] = useState(12000);
  const [residentChars, setResidentChars] = useState(4000);
  const [recallChars, setRecallChars] = useState(6000);

  const [plannerModel, setPlannerModel] = useState("");
  const [executorModel, setExecutorModel] = useState("");
  const [reviewerModel, setReviewerModel] = useState("");

  const [napEnabled, setNapEnabled] = useState(false);
  const [napWsUrl, setNapWsUrl] = useState("");
  const [napToken, setNapToken] = useState<SecretFieldState>(EMPTY_SECRET);
  const [napGroups, setNapGroups] = useState("");

  const [saving, setSaving] = useState(false);

  useEffect(() => {
    if (!config) {
      return;
    }
    setLlmBaseUrl(config.llm?.base_url ?? "");
    setLlmModel(config.llm?.model ?? "");
    setLlmKey(EMPTY_SECRET);

    setEmbedEnabled(Boolean(config.embedding?.enabled));
    setEmbedBaseUrl(config.embedding?.base_url ?? "");
    setEmbedModel(config.embedding?.model ?? "");
    setEmbedKey(EMPTY_SECRET);

    setAgentName(config.identity?.name ?? "");
    setPersona(config.identity?.persona ?? "");
    setRecentTurns(config.context?.recent_turns ?? 12);
    setHistoryChars(config.context?.history_chars ?? 12000);
    setResidentChars(config.context?.resident_chars ?? 4000);
    setRecallChars(config.context?.recall_chars ?? 6000);

    setPlannerModel(config.planner?.model ?? "");
    setExecutorModel(config.executor?.model ?? "");
    setReviewerModel(config.reviewer?.model ?? "");

    setNapEnabled(Boolean(config.napcat?.enabled));
    setNapWsUrl(config.napcat?.ws_url ?? "");
    setNapToken(EMPTY_SECRET);
    setNapGroups((config.napcat?.allowed_groups ?? []).join(","));
  }, [config]);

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

      const napPatch: Record<string, unknown> = {
        enabled: napEnabled,
        ws_url: napWsUrl.trim(),
        allowed_groups: napGroups.split(/[,，\s]+/).filter(Boolean),
      };
      if (napToken.clear || napToken.value) {
        napPatch.token = napToken.clear ? "" : napToken.value;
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
        planner: { model: plannerModel.trim() },
        executor: { model: executorModel.trim() },
        reviewer: { model: reviewerModel.trim() },
        napcat: napPatch,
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
          <p>常规模型、身份与上下文设置保存后立即生效；连接与向量空间变更会在底部标注待重启字段。</p>
        </div>

        <section className="pref-group">
          <div className="pref-group-header">
            <h3>主模型（OpenAI 兼容接口）</h3>
            <span className="muted-text" style={{ fontFamily: "var(--font-mono)", fontSize: 11 }}>
              rev #{config._revision}
            </span>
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
              <span className="field-label">模型</span>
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
            <h3>协作智能体模型</h3>
          </div>
          <div className="pref-grid">
            <label className="field">
              <span className="field-label">规划者 planner</span>
              <input
                className="input"
                placeholder="留空继承主模型"
                value={plannerModel}
                onChange={(event) => setPlannerModel(event.target.value)}
              />
            </label>
            <label className="field">
              <span className="field-label">执行者 executor</span>
              <input
                className="input"
                placeholder="留空继承主模型"
                value={executorModel}
                onChange={(event) => setExecutorModel(event.target.value)}
              />
            </label>
            <label className="field">
              <span className="field-label">验收者 reviewer</span>
              <input
                className="input"
                placeholder="留空继承主模型"
                value={reviewerModel}
                onChange={(event) => setReviewerModel(event.target.value)}
              />
            </label>
          </div>
        </section>

        <section className="pref-group">
          <div className="pref-group-header">
            <h3>身份与上下文预算</h3>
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
              <span className="field-label">召回字符预算</span>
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

        <section className="pref-group">
          <div className="pref-group-header">
            <h3>向量检索</h3>
          </div>
          <label className="checkbox-row">
            <input
              type="checkbox"
              checked={embedEnabled}
              onChange={(event) => setEmbedEnabled(event.target.checked)}
            />
            <span>启用向量检索</span>
          </label>
          <div className="pref-grid">
            <label className="field">
              <span className="field-label">API 地址</span>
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
        </section>

        <section className="pref-group">
          <div className="pref-group-header">
            <h3>QQ（NapCat / OneBot 11）</h3>
          </div>
          <label className="checkbox-row">
            <input
              type="checkbox"
              checked={napEnabled}
              onChange={(event) => setNapEnabled(event.target.checked)}
            />
            <span>启用 QQ 通道</span>
          </label>
          <div className="pref-grid">
            <label className="field">
              <span className="field-label">WebSocket 地址</span>
              <input
                className="input"
                placeholder="ws://127.0.0.1:3001"
                value={napWsUrl}
                onChange={(event) => setNapWsUrl(event.target.value)}
              />
            </label>
            <label className="field">
              <span className="field-label">允许的群号（逗号分隔）</span>
              <input
                className="input"
                placeholder="留空不响应任何群聊"
                value={napGroups}
                onChange={(event) => setNapGroups(event.target.value)}
              />
            </label>
          </div>
          <SecretField
            label="Token"
            configured={Boolean(config.napcat?.token_configured)}
            state={napToken}
            onChange={setNapToken}
          />
        </section>

        <section className="pref-group">
          <div className="pref-group-header">
            <h3>保存与生效方式</h3>
          </div>
          {restartRequired.length > 0 ? (
            <div className="inline-notice" role="status">
              待重启字段：{restartRequired.join("、")}
            </div>
          ) : null}
          <div className="action-row">
            <button
              type="button"
              className="btn btn-primary"
              disabled={saving}
              onClick={() => void handleSave()}
            >
              {saving ? "保存中…" : "保存设置"}
            </button>
          </div>
        </section>
      </div>
    </div>
  );
}
