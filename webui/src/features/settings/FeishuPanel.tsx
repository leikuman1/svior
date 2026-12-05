import { useCallback, useEffect, useMemo, useState } from "react";
import type { AppSnapshot, PublicConfig } from "../../types/api";
import { Badge } from "../../components/Badge";
import { PanelSaveBar } from "./PanelSaveBar";
import { EMPTY_SECRET, SecretField, type SecretFieldState } from "./SecretField";

interface FeishuPanelProps {
  config: PublicConfig;
  feishuStatus?: AppSnapshot["feishu_status"];
  onSaveConfig: (revision: number, patch: Record<string, unknown>) => Promise<void>;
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

export function FeishuPanel({ config, feishuStatus, onSaveConfig }: FeishuPanelProps) {
  const [enabled, setEnabled] = useState(false);
  const [appId, setAppId] = useState("");
  const [appSecret, setAppSecret] = useState<SecretFieldState>(EMPTY_SECRET);
  const [admins, setAdmins] = useState("");
  const [groups, setGroups] = useState("");
  const [debounce, setDebounce] = useState(1.8);
  const [saving, setSaving] = useState(false);

  const sync = useCallback((source: PublicConfig) => {
    setEnabled(Boolean(source.feishu?.enabled));
    setAppId(source.feishu?.app_id ?? "");
    setAppSecret(EMPTY_SECRET);
    setAdmins((source.feishu?.admin_users ?? []).join(", "));
    setGroups((source.feishu?.allowed_groups ?? []).join(", "));
    setDebounce(source.feishu?.debounce_seconds ?? 1.8);
  }, []);

  useEffect(() => {
    sync(config);
  }, [config, sync]);

  const isDirty = useMemo(() => {
    const savedAdmins = (config.feishu?.admin_users ?? []).join(", ");
    const savedGroups = (config.feishu?.allowed_groups ?? []).join(", ");
    return (
      enabled !== Boolean(config.feishu?.enabled) ||
      appId !== (config.feishu?.app_id ?? "") ||
      Boolean(appSecret.value) ||
      appSecret.clear ||
      admins !== savedAdmins ||
      groups !== savedGroups ||
      debounce !== (config.feishu?.debounce_seconds ?? 1.8)
    );
  }, [config, enabled, appId, appSecret, admins, groups, debounce]);

  async function handleSave() {
    setSaving(true);
    try {
      const feishuPatch: Record<string, unknown> = {
        enabled,
        app_id: appId.trim(),
        admin_users: admins.split(/[,，\s]+/).filter(Boolean),
        allowed_groups: groups.split(/[,，\s]+/).filter(Boolean),
        debounce_seconds: Number(debounce),
      };
      if (appSecret.clear || appSecret.value) {
        feishuPatch.app_secret = appSecret.clear ? "" : appSecret.value;
      }
      await onSaveConfig(config._revision, { feishu: feishuPatch });
    } finally {
      setSaving(false);
    }
  }

  const badge = feishuBadge(feishuStatus?.state);
  const lastSeenOpenId = feishuStatus?.last_seen_open_id ?? "";

  function handleAdoptLastOpenId() {
    if (!lastSeenOpenId) {
      return;
    }
    const existing = admins.split(/[,，\s]+/).filter(Boolean);
    if (!existing.includes(lastSeenOpenId)) {
      setAdmins([...existing, lastSeenOpenId].join(", "));
    }
  }

  return (
    <div className="settings-panel-stack">
      <div className="settings-panel-intro">
        <div className="action-row" style={{ justifyContent: "space-between", flexWrap: "wrap" }}>
          <div>
            <h3>飞书渠道</h3>
            <p>基于飞书官方自建应用 WebSocket 长连接，免公网域名即可在手机/桌面收发消息与卡片审批。</p>
          </div>
          <Badge label={badge.label} variant={badge.variant} />
        </div>
      </div>

      <section className="pref-group">
        <label className="checkbox-row">
          <input
            type="checkbox"
            checked={enabled}
            onChange={(event) => setEnabled(event.target.checked)}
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
              value={appId}
              onChange={(event) => setAppId(event.target.value)}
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
              value={debounce}
              onChange={(event) => setDebounce(Number(event.target.value))}
            />
          </label>
        </div>

        <SecretField
          label="App Secret"
          configured={Boolean(config.feishu?.app_secret_configured)}
          state={appSecret}
          onChange={setAppSecret}
        />

        <div className="pref-grid">
          <label className="field">
            <span className="field-label">管理员 Open ID（逗号分隔，可点击卡片审批与共享主记忆）</span>
            <input
              className="input"
              placeholder="ou_xxxxxxxxxxxxxxxx"
              value={admins}
              onChange={(event) => setAdmins(event.target.value)}
            />
          </label>
          <label className="field">
            <span className="field-label">允许的群 Chat ID（留空不响应群聊）</span>
            <input
              className="input"
              placeholder="oc_xxxxxxxxxxxxxxxx"
              value={groups}
              onChange={(event) => setGroups(event.target.value)}
            />
          </label>
        </div>

        {lastSeenOpenId ? (
          <div className="action-row" style={{ justifyContent: "space-between", flexWrap: "wrap" }}>
            <span className="muted-text" style={{ fontSize: 12, fontFamily: "var(--font-mono)" }}>
              最近收到飞书消息的 Open ID：{lastSeenOpenId}
            </span>
            <button type="button" className="btn btn-sm" onClick={handleAdoptLastOpenId}>
              一键填入管理员
            </button>
          </div>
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
