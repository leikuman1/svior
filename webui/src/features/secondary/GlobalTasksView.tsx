import type {
  ApprovalRecord,
  TaskDetailsRecord,
  TaskRecord,
} from "../../types/api";
import { toEpochMs } from "../../utils/format";
import { resolveWebSessionId } from "../../utils/sessionMatching";
import { ApprovalCard } from "../workspace/ApprovalCard";
import { TaskCard } from "../workspace/TaskCard";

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
  const orderedTasks = [...tasks].sort(
    (left, right) => toEpochMs(right.created_at) - toEpochMs(left.created_at),
  );

  return (
    <div className="secondary-scroll">
      <div className="secondary-container">
        <div className="page-intro">
          <h2>全部任务与审批</h2>
          <p>汇集来自本地会话、QQ 通道与自主探索的所有后台任务和待审请求。</p>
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
            <h3>全部后台任务（{orderedTasks.length}）</h3>
          </div>
          {orderedTasks.length === 0 ? (
            <p className="muted-text" style={{ margin: 0 }}>
              尚无后台任务。在任意会话的输入框切换至「后台任务」即可开始。
            </p>
          ) : (
            orderedTasks.map((task) => (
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
