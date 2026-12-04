import { useState } from "react";
import type { PermissionMode, PublicConfig } from "../../types/api";
import { Badge } from "../../components/Badge";
import { CheckIcon, ShieldAlertIcon, ShieldCheckIcon, ZapIcon } from "../../components/Icons";

interface GovernanceViewProps {
  config: PublicConfig | null;
  onSaveConfig: (revision: number, patch: Record<string, unknown>) => Promise<void>;
  onNotice?: (text: string, isError?: boolean) => void;
}

const MODE_OPTIONS: {
  id: PermissionMode;
  title: string;
  badge?: string;
  summary: string;
  details: string[];
  Icon: typeof ShieldCheckIcon;
}[] = [
  {
    id: "ask",
    title: "Ask · 逐条确认",
    summary: "只读查询自动放行，所有写文件、记忆修改、派发任务和 Shell 命令都需要你先点同意。",
    details: ["自动放行：read / glob / grep / memory_search / check_task", "人工审批：write / edit / bash / memory_save / spawn_task"],
    Icon: ShieldAlertIcon,
  },
  {
    id: "auto",
    title: "Auto · 智能放行",
    badge: "默认推荐",
    summary: "常规工作区读写、记忆管理与后台派发自动放行；仅高危 Shell 命令交给你确认。",
    details: ["自动放行：工作区读写、记忆工具、后台任务委派、安全只读查询", "人工审批：bash 命令行执行"],
    Icon: ShieldCheckIcon,
  },
  {
    id: "full_auto",
    title: "Full Auto · 全自动",
    summary: "全部工具直接执行不弹审批，适合完全受控的隔离云端工作区无人值守运行。",
    details: ["自动放行：全部已启用工具（含 bash）", "底线保护仍生效：工作区防穿越、预算熔断与凭据脱敏"],
    Icon: ZapIcon,
  },
];

export function GovernanceView({ config, onSaveConfig }: GovernanceViewProps) {
  const [busyMode, setBusyMode] = useState<PermissionMode | null>(null);

  if (!config) {
    return (
      <div className="secondary-scroll">
        <div className="secondary-container">
          <p className="muted-text">正在读取权限配置…</p>
        </div>
      </div>
    );
  }

  const currentMode: PermissionMode = config.governance?.mode ?? "auto";

  async function handleSelectMode(nextMode: PermissionMode) {
    if (!config || nextMode === currentMode || busyMode !== null) {
      return;
    }
    setBusyMode(nextMode);
    try {
      await onSaveConfig(config._revision, {
        governance: {
          mode: nextMode,
          auto_mode: nextMode !== "ask",
        },
      });
    } finally {
      setBusyMode(null);
    }
  }

  return (
    <div className="secondary-scroll">
      <div className="secondary-container">
        <div className="page-intro">
          <h2>权限模式</h2>
          <p>按你的信任边界一键切换智能体的执行自主度，切换后立即生效并自动清理过期待审项。</p>
        </div>

        <div className="mode-card-grid" role="radiogroup" aria-label="权限模式选择">
          {MODE_OPTIONS.map(({ id, title, badge, summary, details, Icon }) => {
            const active = currentMode === id;
            const pending = busyMode === id;
            return (
              <button
                key={id}
                type="button"
                role="radio"
                aria-checked={active}
                disabled={busyMode !== null}
                className={`mode-card${active ? " is-active" : ""}`}
                onClick={() => void handleSelectMode(id)}
              >
                <div className="mode-card-header">
                  <div className="mode-card-title-row">
                    <Icon size={17} />
                    <span className="mode-card-title">{title}</span>
                    {badge ? <Badge label={badge} variant={active ? "default" : "ok"} /> : null}
                  </div>
                  <span className="mode-card-check" aria-hidden="true">
                    {pending ? "…" : active ? <CheckIcon size={14} /> : null}
                  </span>
                </div>
                <p className="mode-card-summary">{summary}</p>
                <ul className="mode-card-details">
                  {details.map((line) => (
                    <li key={line}>{line}</li>
                  ))}
                </ul>
              </button>
            );
          })}
        </div>

        <section className="pref-group">
          <div className="pref-group-header">
            <h3>不可绕过的安全底线</h3>
            <Badge label="始终开启" variant="ok" />
          </div>
          <p className="muted-text" style={{ margin: 0, fontSize: 13, lineHeight: 1.65 }}>
            无论处于哪种权限模式，运行时始终强制执行：文件读写锁定在当前工作区目录（拒绝路径穿越与软链逃逸）、
            单次运行轮数与 Token 预算熔断、密钥/Token 在流式输出与事件日志中的自动脱敏，以及陌生外部群聊的默认只读隔离。
          </p>
        </section>
      </div>
    </div>
  );
}
