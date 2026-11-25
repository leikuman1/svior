import { useCallback, useEffect, useMemo, useState } from "react";
import type { PublicConfig } from "../../types/api";
import { Badge } from "../../components/Badge";

type SettingsSection = "all" | "models" | "context" | "embedding" | "napcat";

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
  const [section, setSection] = useState<SettingsSection>("all");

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

  const syncFromConfig = useCallback((source: PublicConfig) => {
    setLlmBaseUrl(source.llm?.base_url ?? "");
    setLlmModel(source.llm?.model ?? "");
    setLlmKey(EMPTY_SECRET);

    setEmbedEnabled(Boolean(source.embedding?.enabled));
    setEmbedBaseUrl(source.embedding?.base_url ?? "");
    setEmbedModel(source.embedding?.model ?? "");
    setEmbedKey(EMPTY_SECRET);

    setAgentName(source.identity?.name ?? "");
    setPersona(source.identity?.persona ?? "");
    setRecentTurns(source.context?.recent_turns ?? 12);
    setHistoryChars(source.context?.history_chars ?? 12000);
    setResidentChars(source.context?.resident_chars ?? 4000);
    setRecallChars(source.context?.recall_chars ?? 6000);

    setPlannerModel(source.planner?.model ?? "");
    setExecutorModel(source.executor?.model ?? "");
    setReviewerModel(source.reviewer?.model ?? "");

    setNapEnabled(Boolean(source.napcat?.enabled));
    setNapWsUrl(source.napcat?.ws_url ?? "");
    setNapToken(EMPTY_SECRET);
    setNapGroups((source.napcat?.allowed_groups ?? []).join(","));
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
    const savedGroups = (config.napcat?.allowed_groups ?? []).join(",");
    return (
      llmBaseUrl !== (config.llm?.base_url ?? "") ||
      llmModel !== (config.llm?.model ?? "") ||
      Boolean(llmKey.value) ||
      llmKey.clear ||
      embedEnabled !== Boolean(config.embedding?.enabled) ||
      embedBaseUrl !== (config.embedding?.base_url ?? "") ||
      embedModel !== (config.embedding?.model ?? "") ||
      Boolean(embedKey.value) ||
      embedKey.clear ||
      agentName !== (config.identity?.name ?? "") ||
      persona !== (config.identity?.persona ?? "") ||
      recentTurns !== (config.context?.recent_turns ?? 12) ||
      historyChars !== (config.context?.history_chars ?? 12000) ||
      residentChars !== (config.context?.resident_chars ?? 4000) ||
      recallChars !== (config.context?.recall_chars ?? 6000) ||
      plannerModel !== (config.planner?.model ?? "") ||
      executorModel !== (config.executor?.model ?? "") ||
      reviewerModel !== (config.reviewer?.model ?? "") ||
      napEnabled !== Boolean(config.napcat?.enabled) ||
      napWsUrl !== (config.napcat?.ws_url ?? "") ||
      Boolean(napToken.value) ||
      napToken.clear ||
      napGroups !== savedGroups
    );
  }, [
    config,
    llmBaseUrl,
    llmModel,
    llmKey,
    embedEnabled,
    embedBaseUrl,
    embedModel,
    embedKey,
    agentName,
    persona,
    recentTurns,
    historyChars,
    residentChars,
    recallChars,
    plannerModel,
    executorModel,
    reviewerModel,
    napEnabled,
    napWsUrl,
    napToken,
    napGroups,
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
  const showSection = (target: Exclude<SettingsSection, "all">) =>
    section === "all" || section === target;

  return (
    <div className="secondary-scroll">
      <div className="secondary-container">
        <div className="page-intro">
          <h2>设置</h2>
          <p>按模块管理模型端点、上下文预算、向量检索与 QQ 通道；常规字段保存后立即生效。</p>
        </div>

        <div className="filter-toolbar" style={{ justifyContent: "space-between" }}>
          <div className="segmented-control" role="tablist" aria-label="设置分组">
            {([
              ["all", "全部"],
              ["models", "模型与角色"],
              ["context", "身份与上下文"],
              ["embedding", "向量检索"],
              ["napcat", "QQ 通道"],
            ] as const).map(([key, label]) => (
              <button
                key={key}
                type="button"
                role="tab"
                className="segmented-btn"
                aria-selected={section === key}
                aria-pressed={section === key}
                onClick={() => setSection(key)}
              >
                {label}
              </button>
            ))}
          </div>

          <span className="muted-text" style={{ fontFamily: "var(--font-mono)", fontSize: 11.5 }}>
            rev #{config._revision}
          </span>
        </div>

        {restartRequired.length > 0 ? (
          <div className="inline-notice" role="status">
            待重启字段：{restartRequired.join("、")}
          </div>
        ) : null}

        {showSection("models") ? (
          <>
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
                <Badge label="即时生效" variant="ok" />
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
          </>
        ) : null}

        {showSection("context") ? (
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
        ) : null}

        {showSection("embedding") ? (
          <section className="pref-group">
            <div className="pref-group-header">
              <h3>向量检索</h3>
              <Badge label="需重启生效" variant="warn" />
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
        ) : null}

        {showSection("napcat") ? (
          <section className="pref-group">
            <div className="pref-group-header">
              <h3>QQ（NapCat / OneBot 11）</h3>
              <Badge label="连接变更需重启" variant="warn" />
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
        ) : null}

        <div className="sticky-save-bar">
          <div className="action-row">
            {isDirty ? (
              <Badge label="有未保存的更改" variant="warn" />
            ) : (
              <span className="muted-text" style={{ fontSize: 12.5 }}>
                所有设置已与本机配置同步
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
