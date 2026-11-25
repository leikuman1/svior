import { useMemo, useState } from "react";
import type {
  ApprovalRecord,
  BusEventRecord,
  TaskDetailsRecord,
  TaskRecord,
} from "../../types/api";
import { formatPrettyValue, formatShortTime, TERMINAL_TASK_STATES } from "../../utils/format";
import { ApprovalCard } from "./ApprovalCard";
import { TaskCard } from "./TaskCard";

type InspectorTab = "overview" | "tasks" | "audit";

interface SplitInspectorProps {
  approvals: ApprovalRecord[];
  tasks: TaskRecord[];
  autoDecisions: BusEventRecord[];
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
  autoDecisions,
  taskDetails,
  loadingTaskIds,
  hasMoreTasks,
  onEnsureTaskDetails,
  onCancelTask,
  onTakeoverTask,
  onResolveApproval,
  onLoadMoreTasks,
}: SplitInspectorProps) {
  const [activeTab, setActiveTab] = useState<InspectorTab>("overview");
  const [onlyActiveTasks, setOnlyActiveTasks] = useState(false);

  const visibleTasks = useMemo(() => {
    if (!onlyActiveTasks) {
      return tasks;
    }
    return tasks.filter((task) => !TERMINAL_TASK_STATES.has(String(task.state)));
  }, [tasks, onlyActiveTasks]);

  const activeTaskCount = useMemo(
    () => tasks.filter((task) => !TERMINAL_TASK_STATES.has(String(task.state))).length,
    [tasks],
  );

  return (
    <aside className="split-inspector" aria-label="任务与审批检视栏">
      <div className="inspector-header">
        <h2>检视栏</h2>
        <div className="segmented-control" role="tablist" aria-label="检视栏视图">
          <button
            type="button"
            role="tab"
            className="segmented-btn"
            aria-selected={activeTab === "overview"}
            aria-pressed={activeTab === "overview"}
            onClick={() => setActiveTab("overview")}
          >
            总览{approvals.length > 0 ? ` (${approvals.length})` : ""}
          </button>
          <button
            type="button"
            role="tab"
            className="segmented-btn"
            aria-selected={activeTab === "tasks"}
            aria-pressed={activeTab === "tasks"}
            onClick={() => setActiveTab("tasks")}
          >
            任务{tasks.length > 0 ? ` (${tasks.length})` : ""}
          </button>
          <button
            type="button"
            role="tab"
            className="segmented-btn"
            aria-selected={activeTab === "audit"}
            aria-pressed={activeTab === "audit"}
            onClick={() => setActiveTab("audit")}
          >
            审计{autoDecisions.length > 0 ? ` (${autoDecisions.length})` : ""}
          </button>
        </div>
      </div>

      <div className="inspector-scroll">
        {activeTab === "overview" ? (
          <>
            <div className="inspector-section-row">
              <span className="inspector-section-title">待审批</span>
              <span className="muted-text" style={{ fontSize: 11.5 }}>
                {approvals.length} 项
              </span>
            </div>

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

            <div className="inspector-section-row" style={{ marginTop: 6 }}>
              <span className="inspector-section-title">后台任务</span>
              <span className="muted-text" style={{ fontSize: 11.5 }}>
                {activeTaskCount} 运行中 · 共 {tasks.length}
              </span>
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
          </>
        ) : null}

        {activeTab === "tasks" ? (
          <>
            <div className="inspector-section-row">
              <span className="inspector-section-title">
                会话任务（{visibleTasks.length}）
              </span>
              <label className="checkbox-row" style={{ fontSize: 12 }}>
                <input
                  type="checkbox"
                  checked={onlyActiveTasks}
                  onChange={(event) => setOnlyActiveTasks(event.target.checked)}
                />
                <span>仅看进行中</span>
              </label>
            </div>

            {visibleTasks.length === 0 ? (
              <p className="muted-text" style={{ margin: 0 }}>
                {onlyActiveTasks ? "当前没有进行中的任务。" : "暂无后台任务。"}
              </p>
            ) : (
              visibleTasks.map((task) => (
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
          </>
        ) : null}

        {activeTab === "audit" ? (
          <>
            <div className="inspector-section-row">
              <span className="inspector-section-title">Auto 自动放行审计</span>
              <span className="muted-text" style={{ fontSize: 11.5 }}>
                {autoDecisions.length} 条
              </span>
            </div>

            {autoDecisions.length === 0 ? (
              <p className="muted-text" style={{ margin: 0 }}>
                当前会话暂无 Auto 自动放行记录。
              </p>
            ) : (
              autoDecisions.map((event) => (
                <details key={`audit-${event.id ?? event.ts}`} className="disclosure">
                  <summary>
                    <span>
                      {String(event.payload?.reason ?? "只读查询")} ·{" "}
                      {formatShortTime(event.ts)}
                    </span>
                  </summary>
                  <div className="disclosure-body">
                    <pre className="raw-pre">{formatPrettyValue(event.payload)}</pre>
                  </div>
                </details>
              ))
            )}
          </>
        ) : null}
      </div>
    </aside>
  );
}
