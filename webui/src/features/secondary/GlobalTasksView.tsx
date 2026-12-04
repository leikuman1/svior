import { useMemo, useState } from "react";
import type {
  ApprovalRecord,
  TaskDetailsRecord,
  TaskRecord,
} from "../../types/api";
import { TERMINAL_TASK_STATES, toEpochMs } from "../../utils/format";
import { resolveWebSessionId } from "../../utils/sessionMatching";
import { ApprovalCard } from "../workspace/ApprovalCard";
import { TaskCard } from "../workspace/TaskCard";

type StatusFilter = "all" | "active" | "completed" | "failed";
type SourceFilter = "all" | "local" | "feishu" | "qq";

interface GlobalTasksViewProps {
  approvals: ApprovalRecord[];
  tasks: TaskRecord[];
  knownSessionIds: ReadonlySet<string>;
  taskDetails: Record<string, TaskDetailsRecord>;
  loadingTaskIds: ReadonlySet<string>;
  hasMoreTasks: boolean;
  loadingMore: boolean;
  onEnsureTaskDetails: (taskId: string) => void;
  onCancelTask: (taskId: string) => Promise<void>;
  onTakeoverTask: (taskId: string) => Promise<void>;
  onResolveApproval: (approvalId: string, allow: boolean) => Promise<void>;
  onOpenSession: (sessionId: string) => void;
  onLoadMore: () => void;
}

function classifySource(task: TaskRecord): "local" | "feishu" | "qq" {
  if (task.origin?.channel === "feishu" || String(task.session_id ?? "").startsWith("feishu:")) {
    return "feishu";
  }
  if (task.origin?.channel === "qq" || String(task.session_id ?? "").startsWith("qq:")) {
    return "qq";
  }
  return "local";
}

function matchesStatusFilter(state: string, filter: StatusFilter): boolean {
  if (filter === "all") {
    return true;
  }
  if (filter === "active") {
    return !TERMINAL_TASK_STATES.has(state);
  }
  if (filter === "completed") {
    return state === "accepted" || state === "completed" || state === "done" || state === "delivered";
  }
  return state === "failed" || state === "cancelled" || state === "interrupted" || state === "takeover";
}

export function GlobalTasksView({
  approvals,
  tasks,
  knownSessionIds,
  taskDetails,
  loadingTaskIds,
  hasMoreTasks,
  loadingMore,
  onEnsureTaskDetails,
  onCancelTask,
  onTakeoverTask,
  onResolveApproval,
  onOpenSession,
  onLoadMore,
}: GlobalTasksViewProps) {
  const [statusFilter, setStatusFilter] = useState<StatusFilter>("all");
  const [sourceFilter, setSourceFilter] = useState<SourceFilter>("all");
  const [query, setQuery] = useState("");

  const metrics = useMemo(() => {
    let active = 0;
    let completed = 0;
    let failed = 0;
    for (const task of tasks) {
      const state = String(task.state);
      if (!TERMINAL_TASK_STATES.has(state)) {
        active += 1;
      } else if (state === "accepted" || state === "completed" || state === "done") {
        completed += 1;
      } else {
        failed += 1;
      }
    }
    return { active, completed, failed };
  }, [tasks]);

  const filteredTasks = useMemo(() => {
    const keyword = query.trim().toLowerCase();
    return [...tasks]
      .filter((task) => matchesStatusFilter(String(task.state), statusFilter))
      .filter((task) => sourceFilter === "all" || classifySource(task) === sourceFilter)
      .filter((task) => {
        if (!keyword) {
          return true;
        }
        const haystack = `${task.title ?? ""} ${task.goal ?? ""} ${task.id}`.toLowerCase();
        return haystack.includes(keyword);
      })
      .sort((left, right) => toEpochMs(right.created_at) - toEpochMs(left.created_at));
  }, [tasks, statusFilter, sourceFilter, query]);

  return (
    <div className="secondary-scroll">
      <div className="secondary-container">
        <div className="page-intro">
          <h2>全部任务与审批</h2>
          <p>汇集来自本地会话与外部通道的所有后台任务和待审请求。</p>
        </div>

        <div className="metric-strip" aria-label="任务状态统计">
          <div className="metric-card">
            <span className="metric-label">待审批</span>
            <span className="metric-value">{approvals.length}</span>
          </div>
          <div className="metric-card">
            <span className="metric-label">进行中</span>
            <span className="metric-value">{metrics.active}</span>
          </div>
          <div className="metric-card">
            <span className="metric-label">已完成</span>
            <span className="metric-value">{metrics.completed}</span>
          </div>
          <div className="metric-card">
            <span className="metric-label">失败 / 终止</span>
            <span className="metric-value">{metrics.failed}</span>
          </div>
        </div>

        <section className="pref-group">
          <div className="pref-group-header">
            <h3>待审批（{approvals.length}）</h3>
          </div>
          {approvals.length === 0 ? (
            <p className="muted-text" style={{ margin: 0 }}>
              当前没有等待审批的请求。
            </p>
          ) : (
            approvals.map((approval) => (
              <ApprovalCard
                key={approval.id}
                approval={approval}
                sourceSessionId={resolveWebSessionId(approval, knownSessionIds)}
                onResolve={onResolveApproval}
                onOpenSession={onOpenSession}
              />
            ))
          )}
        </section>

        <section className="pref-group">
          <div className="pref-group-header">
            <h3>全部后台任务（{filteredTasks.length} / {tasks.length}）</h3>
          </div>

          <div className="filter-toolbar">
            <div className="segmented-control" role="group" aria-label="按状态筛选">
              {([
                ["all", "全部"],
                ["active", "进行中"],
                ["completed", "已完成"],
                ["failed", "失败/终止"],
              ] as const).map(([value, label]) => (
                <button
                  key={value}
                  type="button"
                  className="segmented-btn"
                  aria-pressed={statusFilter === value}
                  onClick={() => setStatusFilter(value)}
                >
                  {label}
                </button>
              ))}
            </div>

            <select
              className="select"
              style={{ width: "auto", minWidth: 120 }}
              aria-label="按来源筛选"
              value={sourceFilter}
              onChange={(event) => setSourceFilter(event.target.value as SourceFilter)}
            >
              <option value="all">全部来源</option>
              <option value="local">本地会话</option>
              <option value="feishu">飞书通道</option>
              <option value="qq">QQ 通道</option>
            </select>

            <input
              className="input"
              style={{ flex: 1, minWidth: 180 }}
              placeholder="按标题、目标或任务 ID 搜索…"
              value={query}
              onChange={(event) => setQuery(event.target.value)}
            />
          </div>

          {filteredTasks.length === 0 ? (
            <p className="muted-text" style={{ margin: 0 }}>
              {tasks.length === 0
                ? "尚无后台任务。在任意会话的输入框切换至「后台任务」即可开始。"
                : "没有符合当前筛选条件的任务。"}
            </p>
          ) : (
            filteredTasks.map((task) => (
              <TaskCard
                key={task.id}
                task={task}
                details={taskDetails[task.id]}
                detailsLoading={loadingTaskIds.has(task.id)}
                sourceSessionId={resolveWebSessionId(task, knownSessionIds)}
                showSource
                onEnsureDetails={onEnsureTaskDetails}
                onCancel={onCancelTask}
                onTakeover={onTakeoverTask}
                onOpenSession={onOpenSession}
              />
            ))
          )}

          {hasMoreTasks ? (
            <div>
              <button
                type="button"
                className="btn btn-sm"
                disabled={loadingMore}
                onClick={onLoadMore}
              >
                {loadingMore ? "加载中…" : "加载更多任务"}
              </button>
            </div>
          ) : null}
        </section>
      </div>
    </div>
  );
}
