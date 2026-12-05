/** Master-Detail Settings Workspace (left category nav + right focused panel). */

import type {
  AppSnapshot,
  McpStatusSummary,
  NodesStatusSummary,
  PublicConfig,
  SettingsTabId,
} from "../../types/api";
import {
  CpuIcon,
  IdentityIcon,
  LaptopIcon,
  PlugIcon,
  SendIcon,
  ShieldIcon,
} from "../../components/Icons";
import { FeishuPanel } from "./FeishuPanel";
import { GovernancePanel } from "./GovernancePanel";
import { IdentityPanel } from "./IdentityPanel";
import { McpPanel } from "./McpPanel";
import { ModelPanel } from "./ModelPanel";
import { NodesPanel } from "./NodesPanel";

interface SettingsShellProps {
  activeTab: SettingsTabId;
  config: PublicConfig | null;
  snapshot: AppSnapshot | null;
  feishuStatus?: AppSnapshot["feishu_status"];
  mcpStatus?: McpStatusSummary;
  nodesStatus?: NodesStatusSummary;
  onSelectTab: (tab: SettingsTabId) => void;
  onSaveConfig: (revision: number, patch: Record<string, unknown>) => Promise<void>;
  onReloadMcp: () => Promise<void>;
  onForgetNode: (nodeId: string) => Promise<void>;
  onGenerateNodePairing: () => Promise<{ token: string; pair_code: string }>;
  onRefreshSnapshot: () => void;
  onNotice: (text: string, isError?: boolean) => void;
}

const SETTINGS_NAV: {
  id: SettingsTabId;
  label: string;
  Icon: typeof CpuIcon;
}[] = [
  { id: "model", label: "模型与向量", Icon: CpuIcon },
  { id: "mcp", label: "MCP 工具", Icon: PlugIcon },
  { id: "nodes", label: "本机设备", Icon: LaptopIcon },
  { id: "feishu", label: "飞书渠道", Icon: SendIcon },
  { id: "governance", label: "权限与安全", Icon: ShieldIcon },
  { id: "identity", label: "身份与偏好", Icon: IdentityIcon },
];

export function SettingsShell({
  activeTab,
  config,
  snapshot,
  feishuStatus,
  mcpStatus,
  nodesStatus,
  onSelectTab,
  onSaveConfig,
  onReloadMcp,
  onForgetNode,
  onGenerateNodePairing,
  onRefreshSnapshot,
  onNotice,
}: SettingsShellProps) {
  const restartRequired = config?._effective?.restart_required ?? [];

  function tabStatusDot(id: SettingsTabId): "ok" | "warn" | "error" | null {
    if (id === "mcp" && mcpStatus && mcpStatus.total_servers > 0) {
      return mcpStatus.connected_servers > 0 ? "ok" : "warn";
    }
    if (id === "nodes" && nodesStatus && nodesStatus.total_nodes > 0) {
      return nodesStatus.online_nodes > 0 ? "ok" : "warn";
    }
    if (id === "feishu" && feishuStatus?.state && feishuStatus.state !== "disabled") {
      if (feishuStatus.state === "connected") return "ok";
      if (feishuStatus.state === "error") return "error";
      return "warn";
    }
    return null;
  }

  return (
    <div className="settings-layout">
      <nav className="settings-nav" aria-label="设置分类">
        <div className="settings-nav-title">设置</div>
        <div className="settings-nav-list" role="tablist" aria-orientation="vertical">
          {SETTINGS_NAV.map(({ id, label, Icon }) => {
            const active = activeTab === id;
            const dot = tabStatusDot(id);
            return (
              <button
                key={id}
                type="button"
                role="tab"
                aria-selected={active}
                className={`settings-nav-item${active ? " is-active" : ""}`}
                onClick={() => onSelectTab(id)}
              >
                <Icon size={15} />
                <span className="settings-nav-label">{label}</span>
                {dot ? <span className={`settings-dot is-${dot}`} aria-hidden="true" /> : null}
              </button>
            );
          })}
        </div>
      </nav>

      <div className="settings-content-scroll">
        <div className="settings-content-inner">
          {restartRequired.length > 0 ? (
            <div className="inline-notice" role="status">
              待重启生效字段：{restartRequired.join("、")}
            </div>
          ) : null}

          {!config ? (
            <p className="muted-text">正在读取配置…</p>
          ) : activeTab === "model" ? (
            <ModelPanel config={config} onSaveConfig={onSaveConfig} />
          ) : activeTab === "mcp" ? (
            <McpPanel
              config={config}
              mcpStatus={mcpStatus}
              onSaveConfig={onSaveConfig}
              onReloadMcp={onReloadMcp}
            />
          ) : activeTab === "nodes" ? (
            <NodesPanel
              config={config}
              nodesStatus={nodesStatus}
              onSaveConfig={onSaveConfig}
              onForgetNode={onForgetNode}
              onGenerateNodePairing={onGenerateNodePairing}
            />
          ) : activeTab === "feishu" ? (
            <FeishuPanel
              config={config}
              feishuStatus={feishuStatus}
              onSaveConfig={onSaveConfig}
            />
          ) : activeTab === "governance" ? (
            <GovernancePanel config={config} onSaveConfig={onSaveConfig} />
          ) : (
            <IdentityPanel
              config={config}
              snapshot={snapshot}
              onSaveConfig={onSaveConfig}
              onRefresh={onRefreshSnapshot}
              onNotice={onNotice}
            />
          )}
        </div>
      </div>
    </div>
  );
}
