import { useMemo, useState } from "react";
import type { ApprovalRecord, SessionRecord } from "../../types/api";
import { toEpochMs } from "../../utils/format";
import { resolveWebSessionId } from "../../utils/sessionMatching";
import { PencilIcon, PlusIcon, SearchIcon } from "../../components/Icons";

interface SessionListPanelProps {
  sessions: SessionRecord[];
  selectedSessionId: string | null;
  isSessionRoute: boolean;
  approvals: ApprovalRecord[];
  readTimes: Record<string, number>;
  hasMore: boolean;
  creating: boolean;
  loadingMore: boolean;
  error: string;
  connectionLabel: string;
  mobileVisible: boolean;
  onCreateSession: () => void;
  onSelectSession: (sessionId: string) => void;
  onRenameSession: (sessionId: string) => void;
  onLoadMore: () => void;
  onCloseMobile: () => void;
}

export function SessionListPanel({
  sessions,
  selectedSessionId,
  isSessionRoute,
  approvals,
  readTimes,
  hasMore,
  creating,
  loadingMore,
  error,
  connectionLabel,
  mobileVisible,
  onCreateSession,
  onSelectSession,
  onRenameSession,
  onLoadMore,
  onCloseMobile,
}: SessionListPanelProps) {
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
        className={`session-column${mobileVisible ? "" : " is-mobile-hidden"}`}
        aria-label="会话列表"
      >
        <div className="session-column-header">
          <span className="session-column-title">会话</span>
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

        <div className="session-column-footer">
          <span>{connectionLabel}</span>
          <span>个人工作区</span>
        </div>
      </aside>
    </>
  );
}
