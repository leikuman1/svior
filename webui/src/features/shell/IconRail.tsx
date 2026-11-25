import type { AppRoute, SecondaryPageId } from "../../types/api";
import {
  ChatIcon,
  CompassIcon,
  IdentityIcon,
  MemoryIcon,
  SettingsIcon,
  ShieldIcon,
  TasksIcon,
} from "../../components/Icons";

interface IconRailProps {
  route: AppRoute;
  approvalCount: number;
  connectionState: "connected" | "booting" | "offline";
  onOpenSessions: () => void;
  onOpenTasks: () => void;
  onOpenSecondary: (pageId: SecondaryPageId) => void;
}

const SECONDARY_ITEMS: { id: SecondaryPageId; label: string; Icon: typeof MemoryIcon }[] = [
  { id: "memory", label: "记忆", Icon: MemoryIcon },
  { id: "identity", label: "身份与上下文", Icon: IdentityIcon },
  { id: "exploration", label: "自主探索", Icon: CompassIcon },
  { id: "governance", label: "工具与权限", Icon: ShieldIcon },
  { id: "settings", label: "设置", Icon: SettingsIcon },
];

export function IconRail({
  route,
  approvalCount,
  connectionState,
  onOpenSessions,
  onOpenTasks,
  onOpenSecondary,
}: IconRailProps) {
  const statusLabel =
    connectionState === "connected"
      ? "服务已连接"
      : connectionState === "booting"
        ? "服务启动中"
        : "后台不可达";

  const statusClass =
    connectionState === "offline"
      ? " is-offline"
      : connectionState === "booting"
        ? " is-booting"
        : "";

  return (
    <aside className="icon-rail" aria-label="主导航">
      <div className="rail-group">
        <a
          className="rail-brand"
          href="#/"
          title="svior · 个人智能体中枢"
          aria-label="svior 首页"
        >
          S
        </a>

        <button
          type="button"
          className={`rail-btn${route.kind === "session" ? " is-active" : ""}`}
          aria-current={route.kind === "session" ? "page" : undefined}
          aria-label="会话工作区"
          title="会话工作区"
          onClick={onOpenSessions}
        >
          <ChatIcon />
        </button>

        <button
          type="button"
          className={`rail-btn${route.kind === "tasks" ? " is-active" : ""}`}
          aria-current={route.kind === "tasks" ? "page" : undefined}
          aria-label="全部任务与审批"
          title="全部任务与审批"
          onClick={onOpenTasks}
        >
          <TasksIcon />
          {approvalCount > 0 ? (
            <span className="rail-badge" aria-label={`${approvalCount} 条待审批`}>
              {approvalCount > 99 ? "99+" : approvalCount}
            </span>
          ) : null}
        </button>
      </div>

      <div className="rail-group">
        {SECONDARY_ITEMS.map(({ id, label, Icon }) => {
          const isActive = route.kind === "secondary" && route.pageId === id;
          return (
            <button
              key={id}
              type="button"
              data-page={id}
              className={`rail-btn${isActive ? " is-active" : ""}`}
              aria-current={isActive ? "page" : undefined}
              aria-label={label}
              title={label}
              onClick={() => onOpenSecondary(id)}
            >
              <Icon />
            </button>
          );
        })}

        <div
          className="rail-btn"
          title={statusLabel}
          aria-label={statusLabel}
          role="status"
          style={{ cursor: "default" }}
        >
          <span className={`status-indicator${statusClass}`} />
        </div>
      </div>
    </aside>
  );
}
