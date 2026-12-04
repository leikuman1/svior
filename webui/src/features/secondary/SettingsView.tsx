import { useCallback, useEffect, useMemo, useState } from "react";
import type { AppSnapshot, PublicConfig } from "../../types/api";
import { Badge } from "../../components/Badge";

interface SettingsViewProps {
  config: PublicConfig | null;
  feishuStatus?: AppSnapshot["feishu_status"];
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

function feishuBadge(state?: string): { label: string; variant: "ok" | "warn" | "error" | "default" } {
  if (state === "connected") {
    return { label: "长连接已连通", variant: "ok" };
  }
  if (state === "connecting") {
    return { label: "连接中…", variant: "warn" };
  }
  if (state === "missing_credentials") {
    return { label: "待填凭证", variant: "warn" };
  }
  if (state === "error") {
    return { label: "连接异常", variant: "error" };
  }
  return { label: "未启用", variant: "default" };
}

export function SettingsView({ config, feishuStatus, onSaveConfig }: SettingsViewProps) {
  const [llmBaseUrl, setLlmBaseUrl] = useState("");
  const [llmModel, setLlmModel] = useState("");
  const [llmKey, setLlmKey] = useState<SecretFieldState>(EMPTY_SECRET);

  const [feishuEnabled, setFeishuEnabled] = useState(false);
  const [feishuAppId, setFeishuAppId] = useState("");
  const [feishuSecret, setFeishuSecret] = useState<SecretFieldState>(EMPTY_SECRET);
  const [feishuAdmins, setFeishuAdmins] = useState("");
  const [feishuGroups, setFeishuGroups] = useState("");
  const [feishuDebounce, setFeishuDebounce] = useState(1.8);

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

    setFeishuEnabled(Boolean(source.feishu?.enabled));
    setFeishuAppId(source.feishu?.app_id ?? "");
    setFeishuSecret(EMPTY_SECRET);
    setFeishuAdmins((source.feishu?.admin_users ?? []).join(", "));
    setFeishuGroups((source.feishu?.allowed_groups ?? []).join(", "));
    setFeishuDebounce(source.feishu?.debounce_seconds ?? 1.8);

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
    const savedAdmins = (config.feishu?.admin_users ?? []).join(", ");
    const savedGroups = (config.feishu?.allowed_groups ?? []).join(", ");
    return (
      llmBaseUrl !== (config.llm?.base_url ?? "") ||
      llmModel !== (config.llm?.model ?? "") ||
      Boolean(llmKey.value) ||
      llmKey.clear ||
      feishuEnabled !== Boolean(config.feishu?.enabled) ||
      feishuAppId !== (config.feishu?.app_id ?? "") ||
      Boolean(feishuSecret.value) ||
      feishuSecret.clear ||
      feishuAdmins !== savedAdmins ||
      feishuGroups !== savedGroups ||
      feishuDebounce !== (config.feishu?.debounce_seconds ?? 1.8) ||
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
    feishuEnabled,
    feishuAppId,
    feishuSecret,
    feishuAdmins,
    feishuGroups,
    feishuDebounce,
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

      const feishuPatch: Record<string, unknown> = {
        enabled: feishuEnabled,
        app_id: feishuAppId.trim(),
        admin_users: feishuAdmins.split(/[,，\s]+/).filter(Boolean),
        allowed_groups: feishuGroups.split(/[,，\s]+/).filter(Boolean),
        debounce_seconds: Number(feishuDebounce),
      };
      if (feishuSecret.clear || feishuSecret.value) {
        feishuPatch.app_secret = feishuSecret.clear ? "" : feishuSecret.value;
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
        feishu: feishuPatch,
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
  const fBadge = feishuBadge(feishuStatus?.state);
  const lastSeenOpenId = feishuStatus?.last_seen_open_id ?? "";

  function handleAdoptLastOpenId() {
    if (!lastSeenOpenId) {
      return;
    }
    const existing = feishuAdmins.split(/[,，\s]+/).filter(Boolean);
    if (!existing.includes(lastSeenOpenId)) {
      setFeishuAdmins([...existing, lastSeenOpenId].join(", "));
    }
  }

  return (
    <div className="secondary-scroll">
      <div className="secondary-container">
        <div className="page-intro">
          <h2>设置</h2>
          <p>管理主模型、飞书长连接机器人、个人身份与向量检索配置。</p>
        </div>

        {restartRequired.length > 0 ? (
          <div className="inline-notice" role="status">
            待重启生效字段：{restartRequired.join("、")}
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
            <h3>飞书机器人（官方长连接 · 免公网域名）</h3>
            <Badge label={fBadge.label} variant={fBadge.variant} />
          </div>
          <label className="checkbox-row">
            <input
              type="checkbox"
              checked={feishuEnabled}
              onChange={(event) => setFeishuEnabled(event.target.checked)}
            />
            <span>启用飞书长连接通道（变更 App ID / Secret / 开关后需重启服务）</span>
          </label>
          {feishuStatus?.last_error ? (
            <p className="muted-text" style={{ margin: 0, fontSize: 12 }}>
              最近状态：{feishuStatus.last_error}
            </p>
          ) : null}
          <div className="pref-grid">
            <label className="field">
              <span className="field-label">App ID</span>
              <input
                className="input"
                placeholder="cli_xxxxxxxxxxxxxxxx"
                value={feishuAppId}
                onChange={(event) => setFeishuAppId(event.target.value)}
              />
            </label>
            <label className="field">
              <span className="field-label">连发消息防抖合并（秒）</span>
              <input
                type="number"
                min={0}
                max={30}
                step={0.2}
                className="input"
                value={feishuDebounce}
                onChange={(event) => setFeishuDebounce(Number(event.target.value))}
              />
            </label>
          </div>
          <SecretField
            label="App Secret"
            configured={Boolean(config.feishu?.app_secret_configured)}
            state={feishuSecret}
            onChange={setFeishuSecret}
          />
          <div className="pref-grid">
            <label className="field">
              <span className="field-label">管理员 Open ID（逗号分隔，可点击卡片审批与共享主记忆）</span>
              <input
                className="input"
                placeholder="ou_xxxxxxxxxxxxxxxx"
                value={feishuAdmins}
                onChange={(event) => setFeishuAdmins(event.target.value)}
              />
            </label>
            <label className="field">
              <span className="field-label">允许的群 Chat ID（留空不响应群聊）</span>
              <input
                className="input"
                placeholder="oc_xxxxxxxxxxxxxxxx"
                value={feishuGroups}
                onChange={(event) => setFeishuGroups(event.target.value)}
              />
            </label>
          </div>
          {lastSeenOpenId ? (
            <div className="action-row" style={{ justifyContent: "space-between" }}>
              <span className="muted-text" style={{ fontSize: 12, fontFamily: "var(--font-mono)" }}>
                最近收到飞书消息的 Open ID：{lastSeenOpenId}
              </span>
              <button type="button" className="btn btn-sm" onClick={handleAdoptLastOpenId}>
                一键填入管理员
              </button>
            </div>
          ) : null}
        </section>

        <section className="pref-group">
          <div className="pref-group-header">
            <h3>向量检索（Embedding API）</h3>
            <Badge label={embedEnabled ? "已开启 · 需重启" : "默认关闭（使用本地 FTS5）"} variant={embedEnabled ? "warn" : "default"} />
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
