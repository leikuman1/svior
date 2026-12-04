import { useCallback, useEffect, useMemo, useState } from "react";
import type {
  AppSnapshot,
  McpStatusSummary,
  NodesStatusSummary,
  PublicConfig,
} from "../../types/api";
import { Badge } from "../../components/Badge";

interface SettingsViewProps {
  config: PublicConfig | null;
  feishuStatus?: AppSnapshot["feishu_status"];
  mcpStatus?: McpStatusSummary;
  nodesStatus?: NodesStatusSummary;
  onSaveConfig: (revision: number, patch: Record<string, unknown>) => Promise<void>;
  onReloadMcp?: () => Promise<void>;
  onForgetNode?: (nodeId: string) => Promise<void>;
  onGenerateNodePairing?: () => Promise<{ token: string; pair_code: string }>;
}

interface McpServerDraft {
  name: string;
  enabled: boolean;
  transport: "http" | "stdio";
  url: string;
  authTokenConfigured: boolean;
  authTokenValue: string;
  authTokenClear: boolean;
  command: string;
  argsText: string;
  timeout: number;
  readOnlyDefault: boolean;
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

export function SettingsView({
  config,
  feishuStatus,
  mcpStatus,
  nodesStatus,
  onSaveConfig,
  onReloadMcp,
  onForgetNode,
  onGenerateNodePairing,
}: SettingsViewProps) {
  const [llmBaseUrl, setLlmBaseUrl] = useState("");
  const [llmModel, setLlmModel] = useState("");
  const [llmKey, setLlmKey] = useState<SecretFieldState>(EMPTY_SECRET);

  const [feishuEnabled, setFeishuEnabled] = useState(false);
  const [feishuAppId, setFeishuAppId] = useState("");
  const [feishuSecret, setFeishuSecret] = useState<SecretFieldState>(EMPTY_SECRET);
  const [feishuAdmins, setFeishuAdmins] = useState("");
  const [feishuGroups, setFeishuGroups] = useState("");
  const [feishuDebounce, setFeishuDebounce] = useState(1.8);

  const [mcpEnabled, setMcpEnabled] = useState(true);
  const [mcpLazyThreshold, setMcpLazyThreshold] = useState(12);
  const [mcpServers, setMcpServers] = useState<McpServerDraft[]>([]);
  const [reloadingMcp, setReloadingMcp] = useState(false);

  const [nodesEnabled, setNodesEnabled] = useState(true);
  const [nodesToken, setNodesToken] = useState<SecretFieldState>(EMPTY_SECRET);
  const [pairingBusy, setPairingBusy] = useState(false);
  const [freshPair, setFreshPair] = useState<{ token: string; pair_code: string } | null>(null);
  const [copiedPair, setCopiedPair] = useState(false);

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

  const toMcpDrafts = useCallback((source: PublicConfig): McpServerDraft[] => {
    return (source.mcp?.servers ?? []).map((srv) => ({
      name: srv.name ?? "",
      enabled: srv.enabled ?? true,
      transport: srv.transport === "stdio" ? "stdio" : "http",
      url: srv.url ?? "",
      authTokenConfigured: Boolean(srv.auth_token_configured),
      authTokenValue: "",
      authTokenClear: false,
      command: srv.command ?? "",
      argsText: (srv.args ?? []).join(" "),
      timeout: srv.timeout ?? 30,
      readOnlyDefault: Boolean(srv.read_only_default),
    }));
  }, []);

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

    setMcpEnabled(source.mcp?.enabled ?? true);
    setMcpLazyThreshold(source.mcp?.lazy_schema_threshold ?? 12);
    setMcpServers(toMcpDrafts(source));

    setNodesEnabled(source.nodes?.enabled ?? true);
    setNodesToken(EMPTY_SECRET);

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
  }, [toMcpDrafts]);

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
    const savedMcpDrafts = toMcpDrafts(config);
    const mcpChanged =
      mcpEnabled !== (config.mcp?.enabled ?? true) ||
      mcpLazyThreshold !== (config.mcp?.lazy_schema_threshold ?? 12) ||
      JSON.stringify(mcpServers) !== JSON.stringify(savedMcpDrafts);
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
      mcpChanged ||
      nodesEnabled !== (config.nodes?.enabled ?? true) ||
      Boolean(nodesToken.value) ||
      nodesToken.clear ||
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
    mcpEnabled,
    mcpLazyThreshold,
    mcpServers,
    nodesEnabled,
    nodesToken,
    toMcpDrafts,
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

      const mcpServersPatch = mcpServers
        .filter((srv) => srv.name.trim())
        .map((srv) => {
          const item: Record<string, unknown> = {
            name: srv.name.trim(),
            enabled: srv.enabled,
            transport: srv.transport,
            url: srv.url.trim(),
            command: srv.command.trim(),
            args: srv.argsText.trim() ? srv.argsText.trim().split(/\s+/) : [],
            timeout: Number(srv.timeout) || 30,
            read_only_default: srv.readOnlyDefault,
          };
          if (srv.authTokenClear || srv.authTokenValue) {
            item.auth_token = srv.authTokenClear ? "" : srv.authTokenValue;
          }
          return item;
        });

      const nodesPatch: Record<string, unknown> = {
        enabled: nodesEnabled,
      };
      if (nodesToken.clear || nodesToken.value) {
        nodesPatch.token = nodesToken.clear ? "" : nodesToken.value;
      }

      await onSaveConfig(config._revision, {
        llm: llmPatch,
        feishu: feishuPatch,
        embedding: embedPatch,
        mcp: {
          enabled: mcpEnabled,
          lazy_schema_threshold: Number(mcpLazyThreshold),
          servers: mcpServersPatch,
        },
        nodes: nodesPatch,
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
            <h3>外部工具（MCP 服务）</h3>
            <Badge
              label={
                mcpStatus && mcpStatus.total_servers > 0
                  ? `${mcpStatus.connected_servers}/${mcpStatus.total_servers} 已连 · ${mcpStatus.total_tools} 工具`
                  : "即时热重载"
              }
              variant={
                mcpStatus && mcpStatus.connected_servers > 0
                  ? "ok"
                  : mcpStatus && mcpStatus.total_servers > 0
                    ? "warn"
                    : "default"
              }
            />
          </div>
          <div className="pref-grid">
            <label className="checkbox-row">
              <input
                type="checkbox"
                checked={mcpEnabled}
                onChange={(event) => setMcpEnabled(event.target.checked)}
              />
              <span>启用云端 MCP 工具接入（保存后自动热重载，无需重启）</span>
            </label>
            <label className="field">
              <span className="field-label">按需加载 Schema 阈值（超过此工具数自动切换紧凑索引）</span>
              <input
                type="number"
                min={0}
                max={200}
                className="input"
                value={mcpLazyThreshold}
                onChange={(event) => setMcpLazyThreshold(Number(event.target.value))}
              />
            </label>
          </div>
          <div className="action-row">
            <button
              type="button"
              className="btn btn-sm"
              onClick={() =>
                setMcpServers((prev) => [
                  ...prev,
                  {
                    name: `mcp_${prev.length + 1}`,
                    enabled: true,
                    transport: "http",
                    url: "",
                    authTokenConfigured: false,
                    authTokenValue: "",
                    authTokenClear: false,
                    command: "",
                    argsText: "",
                    timeout: 30,
                    readOnlyDefault: false,
                  },
                ])
              }
            >
              + 添加 MCP 服务
            </button>
            {onReloadMcp ? (
              <button
                type="button"
                className="btn btn-sm"
                disabled={reloadingMcp}
                onClick={async () => {
                  setReloadingMcp(true);
                  try {
                    await onReloadMcp();
                  } finally {
                    setReloadingMcp(false);
                  }
                }}
              >
                {reloadingMcp ? "重连中…" : "重新连接"}
              </button>
            ) : null}
          </div>
          {mcpServers.length === 0 ? (
            <p className="muted-text" style={{ margin: 0, fontSize: 12.5 }}>
              尚未配置外部 MCP 服务。支持远程 Streamable HTTP（如搜索、GitHub、Notion）或本地 Stdio 子进程。
            </p>
          ) : (
            <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
              {mcpServers.map((srv, idx) => {
                const live = mcpStatus?.servers?.find((item) => item.name === srv.name);
                const stateBadge =
                  live?.state === "connected"
                    ? { label: `已连接 · ${live.tool_count} 工具`, variant: "ok" as const }
                    : live?.state === "error"
                      ? { label: "连接异常", variant: "error" as const }
                      : { label: srv.enabled ? "保存后连接" : "已停用", variant: "default" as const };
                const updateSrv = (patch: Partial<McpServerDraft>) =>
                  setMcpServers((prev) => prev.map((row, i) => (i === idx ? { ...row, ...patch } : row)));
                return (
                  <div
                    key={`${idx}-${srv.transport}`}
                    style={{
                      border: "1px solid var(--border-subtle)",
                      borderRadius: "var(--radius-md)",
                      padding: 12,
                      display: "flex",
                      flexDirection: "column",
                      gap: 10,
                    }}
                  >
                    <div className="action-row" style={{ justifyContent: "space-between", flexWrap: "wrap" }}>
                      <div className="action-row">
                        <Badge label={stateBadge.label} variant={stateBadge.variant} />
                        <label className="checkbox-row" style={{ margin: 0 }}>
                          <input
                            type="checkbox"
                            checked={srv.enabled}
                            onChange={(e) => updateSrv({ enabled: e.target.checked })}
                          />
                          <span>启用</span>
                        </label>
                        <label className="checkbox-row" style={{ margin: 0 }}>
                          <input
                            type="checkbox"
                            checked={srv.readOnlyDefault}
                            onChange={(e) => updateSrv({ readOnlyDefault: e.target.checked })}
                          />
                          <span className="muted-text">默认只读</span>
                        </label>
                      </div>
                      <button
                        type="button"
                        className="btn btn-sm"
                        onClick={() => setMcpServers((prev) => prev.filter((_, i) => i !== idx))}
                      >
                        删除
                      </button>
                    </div>
                    <div className="pref-grid">
                      <label className="field">
                        <span className="field-label">服务名称（命名空间 mcp:&lt;name&gt;.*）</span>
                        <input
                          className="input"
                          placeholder="例如 github / fetch / search"
                          value={srv.name}
                          onChange={(e) => updateSrv({ name: e.target.value })}
                        />
                      </label>
                      <label className="field">
                        <span className="field-label">传输方式</span>
                        <select
                          className="select"
                          value={srv.transport}
                          onChange={(e) => updateSrv({ transport: e.target.value === "stdio" ? "stdio" : "http" })}
                        >
                          <option value="http">Streamable HTTP / SSE（云端远程）</option>
                          <option value="stdio">Stdio 本地子进程</option>
                        </select>
                      </label>
                    </div>
                    {srv.transport === "http" ? (
                      <div className="pref-grid">
                        <label className="field">
                          <span className="field-label">MCP Endpoint URL</span>
                          <input
                            className="input"
                            placeholder="https://example.com/mcp"
                            value={srv.url}
                            onChange={(e) => updateSrv({ url: e.target.value })}
                          />
                        </label>
                        <label className="field">
                          <span className="field-label">Bearer Token（可选，留空保留已存值）</span>
                          <input
                            type="password"
                            autoComplete="new-password"
                            className="input"
                            placeholder={srv.authTokenConfigured ? "已配置，留空保留" : "可选 Bearer Token"}
                            value={srv.authTokenValue}
                            onChange={(e) => updateSrv({ authTokenValue: e.target.value, authTokenClear: false })}
                          />
                        </label>
                      </div>
                    ) : (
                      <div className="pref-grid">
                        <label className="field">
                          <span className="field-label">启动命令</span>
                          <input
                            className="input"
                            placeholder="例如 uvx / npx / python3"
                            value={srv.command}
                            onChange={(e) => updateSrv({ command: e.target.value })}
                          />
                        </label>
                        <label className="field">
                          <span className="field-label">参数（空格分隔）</span>
                          <input
                            className="input"
                            placeholder="例如 mcp-server-fetch"
                            value={srv.argsText}
                            onChange={(e) => updateSrv({ argsText: e.target.value })}
                          />
                        </label>
                      </div>
                    )}
                    {live?.last_error ? (
                      <p className="muted-text" style={{ margin: 0, fontSize: 12 }}>
                        连接错误：{live.last_error}
                      </p>
                    ) : null}
                    {live?.tools && live.tools.length > 0 ? (
                      <p className="muted-text" style={{ margin: 0, fontSize: 12, fontFamily: "var(--font-mono)" }}>
                        已发现工具：{live.tools.slice(0, 8).join("、")}
                        {live.tools.length > 8 ? ` 等共 ${live.tools.length} 个` : ""}
                      </p>
                    ) : null}
                  </div>
                );
              })}
            </div>
          )}
        </section>

        <section className="pref-group">
          <div className="pref-group-header">
            <h3>桌面客户端与本机节点配对</h3>
            <Badge
              label={
                nodesStatus && nodesStatus.total_nodes > 0
                  ? `${nodesStatus.online_nodes}/${nodesStatus.total_nodes} 在线 · ${nodesStatus.total_tools} 工具`
                  : config.nodes?.token_configured
                    ? "已配对 · 等待连入"
                    : "待生成配对码"
              }
              variant={
                nodesStatus && nodesStatus.online_nodes > 0
                  ? "ok"
                  : config.nodes?.token_configured
                    ? "default"
                    : "warn"
              }
            />
          </div>
          <label className="checkbox-row">
            <input
              type="checkbox"
              checked={nodesEnabled}
              onChange={(event) => setNodesEnabled(event.target.checked)}
            />
            <span>允许 Windows 桌面客户端（Svior Desktop）挂载本机白名单目录</span>
          </label>
          <div className="action-row" style={{ flexWrap: "wrap" }}>
            {onGenerateNodePairing ? (
              <button
                type="button"
                className="btn btn-primary btn-sm"
                disabled={pairingBusy}
                onClick={async () => {
                  setPairingBusy(true);
                  setCopiedPair(false);
                  try {
                    const issued = await onGenerateNodePairing();
                    setFreshPair(issued);
                    if (navigator.clipboard?.writeText) {
                      await navigator.clipboard.writeText(issued.pair_code).catch(() => {});
                      setCopiedPair(true);
                    }
                  } finally {
                    setPairingBusy(false);
                  }
                }}
              >
                {pairingBusy
                  ? "生成中…"
                  : config.nodes?.token_configured
                    ? "重新生成并复制客户端配对码"
                    : "一键生成并复制客户端配对码"}
              </button>
            ) : null}
            <span className="muted-text" style={{ fontSize: 12 }}>
              打开 Svior Desktop，粘贴配对码点击连接即可，无需命令行或手动配置端口。
            </span>
          </div>
          {freshPair ? (
            <div
              style={{
                border: "1px solid var(--border-subtle)",
                borderRadius: "var(--radius-md)",
                padding: "10px 12px",
                display: "flex",
                flexDirection: "column",
                gap: 6,
              }}
            >
              <div className="action-row" style={{ justifyContent: "space-between" }}>
                <span style={{ fontSize: 12, fontWeight: 500 }}>
                  新配对码（仅本次显示，请粘贴到桌面客户端）：
                </span>
                <button
                  type="button"
                  className="btn btn-sm"
                  onClick={async () => {
                    if (navigator.clipboard?.writeText) {
                      await navigator.clipboard.writeText(freshPair.pair_code).catch(() => {});
                      setCopiedPair(true);
                    }
                  }}
                >
                  {copiedPair ? "已复制" : "复制配对码"}
                </button>
              </div>
              <code style={{ fontSize: 11.5, wordBreak: "break-all", fontFamily: "var(--font-mono)" }}>
                {freshPair.pair_code}
              </code>
            </div>
          ) : null}
          <details>
            <summary className="muted-text" style={{ fontSize: 12, cursor: "pointer" }}>
              手动填写 / 清除配对 Token
            </summary>
            <div style={{ marginTop: 8 }}>
              <SecretField
                label="自定义配对 Token（也可用环境变量 SVIOR_NODE_TOKEN）"
                configured={Boolean(config.nodes?.token_configured)}
                state={nodesToken}
                onChange={setNodesToken}
              />
            </div>
          </details>
          {nodesStatus && nodesStatus.nodes.length > 0 ? (
            <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
              {nodesStatus.nodes.map((node) => (
                <div
                  key={node.node_id}
                  style={{
                    border: "1px solid var(--border-subtle)",
                    borderRadius: "var(--radius-md)",
                    padding: "10px 12px",
                    display: "flex",
                    flexDirection: "column",
                    gap: 6,
                  }}
                >
                  <div className="action-row" style={{ justifyContent: "space-between", flexWrap: "wrap" }}>
                    <div className="action-row">
                      <Badge label={node.online ? "在线" : "离线（任务自动挂起）"} variant={node.online ? "ok" : "warn"} />
                      <strong style={{ fontSize: 13 }}>{node.node_id}</strong>
                      <span className="muted-text" style={{ fontSize: 12 }}>
                        {node.os} · 工作区：{node.workspaces.join("、") || "无"}
                      </span>
                    </div>
                    {onForgetNode ? (
                      <button
                        type="button"
                        className="btn btn-sm"
                        onClick={() => void onForgetNode(node.node_id)}
                      >
                        移除
                      </button>
                    ) : null}
                  </div>
                  {node.tools.length > 0 ? (
                    <p className="muted-text" style={{ margin: 0, fontSize: 12, fontFamily: "var(--font-mono)" }}>
                      挂载工具：{node.tools.join("、")}
                    </p>
                  ) : null}
                </div>
              ))}
            </div>
          ) : (
            <p className="muted-text" style={{ margin: 0, fontSize: 12.5 }}>
              尚无边缘节点连接记录。笔记本合盖离线时，需访问本机工具的后台任务会自动进入「等待本机上线」挂起，开盖重连后自动续跑。
            </p>
          )}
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
