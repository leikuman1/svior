import { useState } from "react";
import type { AppSnapshot } from "../../types/api";
import { bindIdentity, unbindIdentity } from "../../api/endpoints";

interface IdentityViewProps {
  snapshot: AppSnapshot | null;
  onRefresh: () => void;
  onNotice: (text: string, isError?: boolean) => void;
}

export function IdentityView({ snapshot, onRefresh, onNotice }: IdentityViewProps) {
  const [ownerQq, setOwnerQq] = useState("");
  const [busy, setBusy] = useState(false);

  const identity = snapshot?.identity ?? {};
  const context = snapshot?.context ?? {};
  const bindings = identity.bindings ?? [];

  async function handleBind() {
    const externalId = ownerQq.trim();
    if (!/^[0-9]{5,20}$/.test(externalId)) {
      onNotice("请输入个人 QQ 号（5 至 20 位数字），不支持群聊绑定。", true);
      return;
    }
    setBusy(true);
    try {
      await bindIdentity("qq", externalId, "owner");
      setOwnerQq("");
      onNotice("已绑定个人账号。");
      onRefresh();
    } catch (error) {
      onNotice((error as Error).message, true);
    } finally {
      setBusy(false);
    }
  }

  async function handleUnbind(channel: string, externalId: string) {
    setBusy(true);
    try {
      await unbindIdentity(channel, externalId);
      onNotice("绑定已解除。");
      onRefresh();
    } catch (error) {
      onNotice((error as Error).message, true);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="secondary-scroll">
      <div className="secondary-container">
        <div className="page-intro">
          <h2>身份与上下文</h2>
          <p>身份跨重启保持稳定；外部通道绑定只共享记忆作用域，不提升工具权限。</p>
        </div>

        <section className="pref-group">
          <div className="pref-group-header">
            <h3>持续协作的个人身份</h3>
          </div>
          <div className="kv-grid">
            <span className="kv-key">智能体</span>
            <span className="kv-val">{identity.name || "—"}</span>
            <span className="kv-key">持久编号</span>
            <span className="kv-val" style={{ fontFamily: "var(--font-mono)", fontSize: 12 }}>
              {identity.id || "—"}
            </span>
            <span className="kv-key">所有者</span>
            <span className="kv-val">{identity.owner_id || "—"}</span>
            <span className="kv-key">角色设定</span>
            <span className="kv-val">{identity.persona || "—"}</span>
          </div>
        </section>

        <section className="pref-group">
          <div className="pref-group-header">
            <h3>绑定所有者的 QQ 私聊账号（可选）</h3>
          </div>
          <div className="action-row">
            <input
              className="input"
              style={{ maxWidth: 280 }}
              placeholder="所有者个人 QQ 号"
              value={ownerQq}
              onChange={(event) => setOwnerQq(event.target.value)}
            />
            <button
              type="button"
              className="btn btn-primary"
              disabled={busy || !ownerQq.trim()}
              onClick={() => void handleBind()}
            >
              绑定个人账号
            </button>
          </div>
          {bindings.length === 0 ? (
            <p className="muted-text" style={{ margin: 0 }}>
              暂无绑定。
            </p>
          ) : (
            <div className="row-list">
              {bindings.slice(0, 200).map((binding) => (
                <div key={`${binding.channel}:${binding.external_id}`} className="row-item">
                  <span>
                    {binding.channel} · {binding.external_id} → {binding.principal || "owner"}
                  </span>
                  <button
                    type="button"
                    className="btn btn-sm"
                    disabled={busy}
                    onClick={() => void handleUnbind(binding.channel, binding.external_id)}
                  >
                    解除绑定
                  </button>
                </div>
              ))}
            </div>
          )}
        </section>

        <section className="pref-group">
          <div className="pref-group-header">
            <h3>上下文状态</h3>
          </div>
          <div className="kv-grid">
            <span className="kv-key">最近对话</span>
            <span className="kv-val">{context.history_turns ?? 0} 轮</span>
            <span className="kv-key">常驻偏好</span>
            <span className="kv-val">
              {Array.isArray(context.preferences) ? context.preferences.length : 0} 条
            </span>
            <span className="kv-key">向量检索</span>
            <span className="kv-val">
              {snapshot?.embedding?.state ?? "未知"} · {snapshot?.embedding?.model || "—"}
            </span>
          </div>
        </section>
      </div>
    </div>
  );
}
