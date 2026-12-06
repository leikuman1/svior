/** Unified collapsible desktop sidebar (Things / Linear / Claude Desktop craft).
 * Combines brand + New Chat, searchable session history, and bottom workspace nav.
 */

import { useMemo, useState } from "react";
import type { AppRoute, ApprovalRecord, SessionRecord } from "../../types/api";
import type { ConnectionState } from "../../state/useAppBootstrap";
import { toEpochMs } from "../../utils/format";
import { resolveWebSessionId } from "../../utils/sessionMatching";
import {
  MemoryIcon,
  PencilIcon,
  PlusIcon,
  SearchIcon,
  SettingsIcon,
  TasksIcon,
} from "../../components/Icons";

interface SidebarProps {
  route: AppRoute;
  sessions: SessionRecord[];
  selectedSessionId: string | null;
  approvals: ApprovalRecord[];
  readTimes: Record<string, number>;
  hasMore: boolean;
  creating: boolean;
  loadingMore: boolean;
  error: string;
  connectionState: ConnectionState;
  mobileVisible: boolean;
  onCreateSession: () => void;
  onSelectSession: (sessionId: string) => void;
  onRenameSession: (sessionId: string) => void;
  onLoadMore: () => void;
  onOpenTasks: () => void;
  onOpenMemory: () => void;
  onOpenSettings: () => void;
  onCloseMobile: () => void;
}

export function Sidebar({
  route,
  sessions,
  selectedSessionId,
  approvals,
  readTimes,
  hasMore,
  creating,
  loadingMore,
  error,
  connectionState,
  mobileVisible,
  onCreateSession,
  onSelectSession,
  onRenameSession,
  onLoadMore,
  onOpenTasks,
  onOpenMemory,
  onOpenSettings,
  onCloseMobile,
}: SidebarProps) {
  const [filterQuery, setFilterQuery] = useState("");

  const knownIds = useMemo(() => new Set(sessions.map((item) => item.id)), [sessions]);
  const approvalSessionIds = useMemo(() => {
    const set = new Set<string>();
    for (const approval of approvals) {
      const sid = resolveWebSessionId(approval, knownIds);
      if (sid) {
        set.add(sid);
      }
    }
    return set;
  }, [approvals, knownIds]);

  const visibleSessions = useMemo(() => {
    const keyword = filterQuery.trim().toLowerCase();
    if (!keyword) {
      return sessions;
    }
    return sessions.filter((session) =>
      `${session.title || "新对话"} ${session.id}`.toLowerCase().includes(keyword),
    );
  }, [sessions, filterQuery]);

  const isSessionRoute = route.kind === "session";
  const statusLabel =
    connectionState === "connected"
      ? "服务已连接"
      : connectionState === "booting"
        ? "启动中…"
        : "后台不可达";
  const statusClass =
    connectionState === "offline"
      ? " is-offline"
      : connectionState === "booting"
        ? " is-booting"
        : "";

  return (
    <>
      {mobileVisible ? (
        <div
          className="drawer-backdrop"
          aria-hidden="true"
          onClick={onCloseMobile}
        />
      ) : null}

      <aside
        className={`app-sidebar${mobileVisible ? " is-mobile-open" : ""}`}
        aria-label="主侧边栏"
      >
        <div className="sidebar-header">
          <a className="sidebar-brand" href="#/" title="Svior · 个人智能体中枢">
            <span className="sidebar-brand-mark" aria-hidden="true">S</span>
            <span className="sidebar-brand-name">Svior</span>
          </a>

          <button
            type="button"
            className="btn btn-sm"
            disabled={creating}
            onClick={onCreateSession}
          >
            <PlusIcon size={13} />
            <span>新对话</span>
          </button>
        </div>

        <div className="session-search-wrap">
          <SearchIcon size={13} style={{ color: "var(--ink-muted)", flexShrink: 0 }} />
          <input
            className="session-search-input"
            placeholder="过滤会话…"
            aria-label="过滤会话"
            value={filterQuery}
            onChange={(event) => setFilterQuery(event.target.value)}
          />
          {filterQuery ? (
            <button
              type="button"
              className="text-link-btn"
              aria-label="清空过滤"
              onClick={() => setFilterQuery("")}
            >
              ×
            </button>
          ) : null}
        </div>

        <div className="session-list-scroll">
          {error ? <div className="inline-error">{error}</div> : null}

          {visibleSessions.length === 0 && !error ? (
            <p className="muted-text" style={{ padding: "8px 6px", margin: 0 }}>
              {sessions.length === 0 ? "还没有会话。" : "没有匹配的会话。"}
            </p>
          ) : null}

          {visibleSessions.map((session) => {
            const isSelected = isSessionRoute && selectedSessionId === session.id;
            const lastRead = readTimes[session.id];
            const isUnread =
              !isSelected &&
              lastRead !== undefined &&
              toEpochMs(session.updated_at) > lastRead;

            const hasApproval =
              approvalSessionIds.has(session.id) || Number(session.pending_approvals ?? 0) > 0;
            const isChatting =
              Number(session.active_requests ?? session.requests_active ?? 0) > 0;
            const hasActiveTasks =
              Number(session.active_tasks ?? session.tasks_active ?? 0) > 0;

            let stateText = "";
            if (hasApproval) {
              stateText = "待审批";
            } else if (isChatting) {
              stateText = "处理中";
            } else if (hasActiveTasks) {
              stateText = "任务中";
            } else if (session.source === "feishu") {
              stateText = "飞书";
            }

            return (
              <div
                key={session.id}
                className={`session-row${isSelected ? " is-selected" : ""}`}
              >
                <button
                  type="button"
                  className="session-select-btn"
                  aria-current={isSelected ? "page" : undefined}
                  title={session.title || "新对话"}
                  onClick={() => onSelectSession(session.id)}
                >
                  {isUnread ? <span className="session-unread-dot" aria-label="未读" /> : null}
                  <span className="session-title-text">{session.title || "新对话"}</span>
                  {stateText ? (
                    <span className={`session-state-pill${hasApproval ? " is-approval" : ""}`}>
                      {stateText}
                    </span>
                  ) : null}
                </button>

                <button
                  type="button"
                  className="session-rename-btn"
                  aria-label={`重命名 ${session.title || "新对话"}`}
                  title="重命名"
                  onClick={() => onRenameSession(session.id)}
                >
                  <PencilIcon size={12} />
                </button>
              </div>
            );
          })}

          {hasMore && !filterQuery ? (
            <button
              type="button"
              className="text-link-btn"
              style={{ margin: "6px auto" }}
              disabled={loadingMore}
              onClick={onLoadMore}
            >
              {loadingMore ? "加载中…" : "加载更多会话"}
            </button>
          ) : null}
        </div>

        <nav className="sidebar-footer-nav" aria-label="工作区导航">
          <button
            type="button"
            className={`sidebar-nav-item${route.kind === "tasks" ? " is-active" : ""}`}
            aria-current={route.kind === "tasks" ? "page" : undefined}
            onClick={onOpenTasks}
          >
            <TasksIcon size={15} />
            <span className="sidebar-nav-label">任务与审批</span>
            {approvals.length > 0 ? (
              <span className="sidebar-nav-badge" aria-label={`${approvals.length} 条待审批`}>
                {approvals.length > 99 ? "99+" : approvals.length}
              </span>
            ) : null}
          </button>

          <button
            type="button"
            className={`sidebar-nav-item${route.kind === "memory" ? " is-active" : ""}`}
            aria-current={route.kind === "memory" ? "page" : undefined}
            onClick={onOpenMemory}
          >
            <MemoryIcon size={15} />
            <span className="sidebar-nav-label">记忆</span>
          </button>

          <button
            type="button"
            className={`sidebar-nav-item${route.kind === "settings" ? " is-active" : ""}`}
            aria-current={route.kind === "settings" ? "page" : undefined}
            onClick={onOpenSettings}
          >
            <SettingsIcon size={15} />
            <span className="sidebar-nav-label">设置</span>
          </button>
        </nav>

        <div className="sidebar-status-row" role="status">
          <span className={`status-indicator${statusClass}`} aria-hidden="true" />
          <span>{statusLabel}</span>
        </div>
      </aside>
    </>
  );
}
