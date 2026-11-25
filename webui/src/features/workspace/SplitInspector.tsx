import type { ApprovalRecord, TaskDetailsRecord, TaskRecord } from "../../types/api";
import { ApprovalCard } from "./ApprovalCard";
import { TaskCard } from "./TaskCard";

interface SplitInspectorProps {
  approvals: ApprovalRecord[];
  tasks: TaskRecord[];
  taskDetails: Record<string, TaskDetailsRecord>;
  loadingTaskIds: ReadonlySet<string>;
  hasMoreTasks: boolean;
  onEnsureTaskDetails: (taskId: string) => void;
  onCancelTask: (taskId: string) => Promise<void>;
  onTakeoverTask: (taskId: string) => Promise<void>;
  onResolveApproval: (approvalId: string, allow: boolean) => Promise<void>;
  onLoadMoreTasks: () => void;
}

export function SplitInspector({
  approvals,
  tasks,
  taskDetails,
  loadingTaskIds,
  hasMoreTasks,
  onEnsureTaskDetails,
  onCancelTask,
  onTakeoverTask,
  onResolveApproval,
  onLoadMoreTasks,
}: SplitInspectorProps) {
  return (
    <aside className="split-inspector" aria-label="任务与审批检视栏">
      <div className="inspector-header">
        <h2>任务与审批</h2>
        <span className="muted-text" style={{ fontSize: 11.5 }}>
          {approvals.length} 待审 · {tasks.length} 任务
        </span>
      </div>

      <div className="inspector-scroll">
        <div className="inspector-section-title">待审批</div>
        {approvals.length === 0 ? (
          <p className="muted-text" style={{ margin: 0 }}>
            当前会话没有等待审批的请求。
          </p>
        ) : (
          approvals.map((approval) => (
            <ApprovalCard
              key={approval.id}
              approval={approval}
              onResolve={onResolveApproval}
            />
          ))
        )}

        <div className="inspector-section-title" style={{ marginTop: 8 }}>
          会话后台任务
        </div>
        {tasks.length === 0 ? (
          <p className="muted-text" style={{ margin: 0 }}>
            暂无后台任务。在输入框切换至「后台任务」即可发起。
          </p>
        ) : (
          tasks.map((task) => (
            <TaskCard
              key={task.id}
              task={task}
              details={taskDetails[task.id]}
              detailsLoading={loadingTaskIds.has(task.id)}
              onEnsureDetails={onEnsureTaskDetails}
              onCancel={onCancelTask}
              onTakeover={onTakeoverTask}
            />
          ))
        )}

        {hasMoreTasks ? (
          <button type="button" className="btn btn-sm" onClick={onLoadMoreTasks}>
            加载更多会话任务
          </button>
        ) : null}
      </div>
    </aside>
  );
}
