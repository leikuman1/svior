import { useCallback, useEffect, useMemo, useState } from "react";
import type { NodesStatusSummary, PublicConfig } from "../../types/api";
import { Badge } from "../../components/Badge";
import { PanelSaveBar } from "./PanelSaveBar";
import { EMPTY_SECRET, SecretField, type SecretFieldState } from "./SecretField";

interface NodesPanelProps {
  config: PublicConfig;
  nodesStatus?: NodesStatusSummary;
  onSaveConfig: (revision: number, patch: Record<string, unknown>) => Promise<void>;
  onForgetNode: (nodeId: string) => Promise<void>;
  onGenerateNodePairing: () => Promise<{ token: string; pair_code: string }>;
}

export function NodesPanel({
  config,
  nodesStatus,
  onSaveConfig,
  onForgetNode,
  onGenerateNodePairing,
}: NodesPanelProps) {
  const [enabled, setEnabled] = useState(true);
  const [trustTailscale, setTrustTailscale] = useState(true);
  const [tokenState, setTokenState] = useState<SecretFieldState>(EMPTY_SECRET);
  const [pairingBusy, setPairingBusy] = useState(false);
  const [freshPair, setFreshPair] = useState<{ token: string; pair_code: string } | null>(null);
  const [copiedPair, setCopiedPair] = useState(false);
  const [saving, setSaving] = useState(false);

  const sync = useCallback((source: PublicConfig) => {
    setEnabled(source.nodes?.enabled ?? true);
    setTrustTailscale(source.nodes?.trust_tailscale_serve ?? true);
    setTokenState(EMPTY_SECRET);
  }, []);

  useEffect(() => {
    sync(config);
  }, [config, sync]);

  const isDirty = useMemo(() => {
    return (
      enabled !== (config.nodes?.enabled ?? true) ||
      trustTailscale !== (config.nodes?.trust_tailscale_serve ?? true) ||
      Boolean(tokenState.value) ||
      tokenState.clear
    );
  }, [config, enabled, trustTailscale, tokenState]);

  async function handleSave() {
    setSaving(true);
    try {
      const nodesPatch: Record<string, unknown> = {
        enabled,
        trust_tailscale_serve: trustTailscale,
      };
      if (tokenState.clear || tokenState.value) {
        nodesPatch.token = tokenState.clear ? "" : tokenState.value;
      }
      await onSaveConfig(config._revision, { nodes: nodesPatch });
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="settings-panel-stack">
      <div className="settings-panel-intro">
        <div className="action-row" style={{ justifyContent: "space-between", flexWrap: "wrap" }}>
          <div>
            <h3>本机设备</h3>
            <p>管理个人电脑边缘节点（Svior Desktop），支持 Tailscale 私网 HTTPS / WSS 免 Token 直连，仅在白名单目录内读写本机文件。</p>
          </div>
          <Badge
            label={
              nodesStatus && nodesStatus.total_nodes > 0
                ? `${nodesStatus.online_nodes}/${nodesStatus.total_nodes} 在线 · ${nodesStatus.total_tools} 工具`
                : trustTailscale
                  ? "Tailscale 免 Token 就绪"
                  : config.nodes?.token_configured
                    ? "已配对 · 等待连入"
                    : "待配对"
            }
            variant={
              nodesStatus && nodesStatus.online_nodes > 0
                ? "ok"
                : trustTailscale || config.nodes?.token_configured
                  ? "default"
                  : "warn"
            }
          />
        </div>
      </div>

      <section className="pref-group">
        <div className="pref-group-header">
          <h4>接入与认证策略</h4>
          <Badge label={trustTailscale ? "Tailscale 直连免 Token" : "Token 鉴权"} variant="ok" />
        </div>
        <label className="checkbox-row">
          <input
            type="checkbox"
            checked={enabled}
            onChange={(event) => setEnabled(event.target.checked)}
          />
          <span>允许桌面客户端（Svior Desktop）挂载本机白名单目录</span>
        </label>
        <label className="checkbox-row">
          <input
            type="checkbox"
            checked={trustTailscale}
            onChange={(event) => setTrustTailscale(event.target.checked)}
          />
          <span>信任 Tailscale Serve 私网身份头（HTTPS / WSS 直连自动放行，免填 Token）</span>
        </label>
        <p className="muted-text" style={{ margin: 0, fontSize: 12 }}>
          仅放行来自本机回环或 Tailscale 内网段（100.64.0.0/10）且携带 Tailscale 身份头的连接，公网来源一律拒绝。
        </p>

        <details>
          <summary className="muted-text" style={{ fontSize: 12, cursor: "pointer" }}>
            备用：配对码与手动 Token（仅 SSH 隧道或非 Tailscale 网关需要）
          </summary>
          <div style={{ marginTop: 10, display: "flex", flexDirection: "column", gap: 10 }}>
            <div className="action-row" style={{ flexWrap: "wrap" }}>
              <button
                type="button"
                className="btn btn-sm"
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
                    ? "重新生成并复制配对码"
                    : "生成并复制配对码"}
              </button>
              <span className="muted-text" style={{ fontSize: 12 }}>
                在桌面客户端的高级设置里粘贴即可。
              </span>
            </div>

            {freshPair ? (
              <div className="settings-item-card">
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

            <SecretField
              label="自定义配对 Token（也可用环境变量 SVIOR_NODE_TOKEN）"
              configured={Boolean(config.nodes?.token_configured)}
              state={tokenState}
              onChange={setTokenState}
            />
          </div>
        </details>
      </section>

      <section className="pref-group">
        <div className="pref-group-header">
          <h4>已配对设备</h4>
          <span className="muted-text" style={{ fontSize: 12 }}>
            {nodesStatus?.nodes.length ?? 0} 台
          </span>
        </div>

        {nodesStatus && nodesStatus.nodes.length > 0 ? (
          <div className="settings-card-list">
            {nodesStatus.nodes.map((node) => (
              <div key={node.node_id} className="settings-item-card">
                <div className="action-row" style={{ justifyContent: "space-between", flexWrap: "wrap" }}>
                  <div className="action-row">
                    <Badge
                      label={node.online ? "在线" : "离线（任务自动挂起）"}
                      variant={node.online ? "ok" : "warn"}
                    />
                    <strong style={{ fontSize: 13 }}>{node.node_id}</strong>
                    <span className="muted-text" style={{ fontSize: 12 }}>
                      {node.os} · 工作区：{node.workspaces.join("、") || "无"}
                    </span>
                  </div>
                  <button
                    type="button"
                    className="btn btn-sm"
                    onClick={() => void onForgetNode(node.node_id)}
                  >
                    移除
                  </button>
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
