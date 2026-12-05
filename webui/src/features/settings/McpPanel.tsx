import { useCallback, useEffect, useMemo, useState } from "react";
import type { McpStatusSummary, PublicConfig } from "../../types/api";
import { Badge } from "../../components/Badge";
import { PanelSaveBar } from "./PanelSaveBar";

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

interface McpPanelProps {
  config: PublicConfig;
  mcpStatus?: McpStatusSummary;
  onSaveConfig: (revision: number, patch: Record<string, unknown>) => Promise<void>;
  onReloadMcp: () => Promise<void>;
}

function toDrafts(source: PublicConfig): McpServerDraft[] {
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
}

export function McpPanel({ config, mcpStatus, onSaveConfig, onReloadMcp }: McpPanelProps) {
  const [enabled, setEnabled] = useState(true);
  const [lazyThreshold, setLazyThreshold] = useState(12);
  const [servers, setServers] = useState<McpServerDraft[]>([]);
  const [reloading, setReloading] = useState(false);
  const [saving, setSaving] = useState(false);

  const sync = useCallback((source: PublicConfig) => {
    setEnabled(source.mcp?.enabled ?? true);
    setLazyThreshold(source.mcp?.lazy_schema_threshold ?? 12);
    setServers(toDrafts(source));
  }, []);

  useEffect(() => {
    sync(config);
  }, [config, sync]);

  const isDirty = useMemo(() => {
    return (
      enabled !== (config.mcp?.enabled ?? true) ||
      lazyThreshold !== (config.mcp?.lazy_schema_threshold ?? 12) ||
      JSON.stringify(servers) !== JSON.stringify(toDrafts(config))
    );
  }, [config, enabled, lazyThreshold, servers]);

  async function handleSave() {
    setSaving(true);
    try {
      const serversPatch = servers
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

      await onSaveConfig(config._revision, {
        mcp: {
          enabled,
          lazy_schema_threshold: Number(lazyThreshold),
          servers: serversPatch,
        },
      });
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="settings-panel-stack">
      <div className="settings-panel-intro">
        <div className="action-row" style={{ justifyContent: "space-between", flexWrap: "wrap" }}>
          <div>
            <h3>MCP 工具</h3>
            <p>接入云端 Streamable HTTP / SSE 或本地 Stdio 工具服务，保存后即时热重载。</p>
          </div>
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
      </div>

      <section className="pref-group">
        <div className="pref-grid">
          <label className="checkbox-row">
            <input
              type="checkbox"
              checked={enabled}
              onChange={(event) => setEnabled(event.target.checked)}
            />
            <span>启用 MCP 工具接入</span>
          </label>
          <label className="field">
            <span className="field-label">按需加载 Schema 阈值（超出切换紧凑目录）</span>
            <input
              type="number"
              min={0}
              max={200}
              className="input"
              value={lazyThreshold}
              onChange={(event) => setLazyThreshold(Number(event.target.value))}
            />
          </label>
        </div>

        <div className="action-row">
          <button
            type="button"
            className="btn btn-sm"
            onClick={() =>
              setServers((prev) => [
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
          <button
            type="button"
            className="btn btn-sm"
            disabled={reloading}
            onClick={async () => {
              setReloading(true);
              try {
                await onReloadMcp();
              } finally {
                setReloading(false);
              }
            }}
          >
            {reloading ? "重连中…" : "重新连接"}
          </button>
        </div>

        {servers.length === 0 ? (
          <p className="muted-text" style={{ margin: 0, fontSize: 12.5 }}>
            尚未配置外部 MCP 服务。支持远程 Streamable HTTP（如文档检索、GitHub、Notion）或本地 Stdio 子进程。
          </p>
        ) : (
          <div className="settings-card-list">
            {servers.map((srv, idx) => {
              const live = mcpStatus?.servers?.find((item) => item.name === srv.name);
              const stateBadge =
                live?.state === "connected"
                  ? { label: `已连接 · ${live.tool_count} 工具`, variant: "ok" as const }
                  : live?.state === "error"
                    ? { label: "连接异常", variant: "error" as const }
                    : { label: srv.enabled ? "保存后连接" : "已停用", variant: "default" as const };
              const updateSrv = (patch: Partial<McpServerDraft>) =>
                setServers((prev) => prev.map((row, i) => (i === idx ? { ...row, ...patch } : row)));

              return (
                <div key={`${idx}-${srv.transport}`} className="settings-item-card">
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
                      onClick={() => setServers((prev) => prev.filter((_, i) => i !== idx))}
                    >
                      删除
                    </button>
                  </div>

                  <div className="pref-grid">
                    <label className="field">
                      <span className="field-label">服务名称（命名空间 mcp:&lt;name&gt;.*）</span>
                      <input
                        className="input"
                        placeholder="例如 context7 / github / notion"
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
                        <span className="field-label">Bearer Token（可选，留空保留）</span>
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
