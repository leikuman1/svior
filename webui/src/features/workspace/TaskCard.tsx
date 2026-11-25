import { useState } from "react";
import type { TaskDetailsRecord, TaskRecord } from "../../types/api";
import {
  formatPrettyValue,
  formatShortTime,
  humanStateLabel,
  TERMINAL_TASK_STATES,
} from "../../utils/format";
import { Badge } from "../../components/Badge";
import { MarkdownView } from "../../components/MarkdownView";
import { TaskPipelineStepper } from "./TaskPipelineStepper";

interface TaskCardProps {
  task: TaskRecord;
  details?: TaskDetailsRecord;
  detailsLoading?: boolean;
  sourceSessionId?: string | null;
  showSource?: boolean;
  onEnsureDetails: (taskId: string) => void;
  onCancel: (taskId: string) => Promise<void>;
  onTakeover: (taskId: string) => Promise<void>;
  onOpenSession?: (sessionId: string) => void;
}

function extractResultSummary(result: unknown): {
  outputText: string;
  artifacts: string[];
  hasContent: boolean;
} {
  if (!result) {
    return { outputText: "", artifacts: [], hasContent: false };
  }
  if (typeof result === "string") {
    return { outputText: result, artifacts: [], hasContent: Boolean(result.trim()) };
  }
  if (typeof result === "object") {
    const record = result as Record<string, unknown>;
    const rawOutput = record.output ?? record.summary ?? record.message;
    const outputText = typeof rawOutput === "string" ? rawOutput : "";
    const artifacts = Array.isArray(record.artifacts)
      ? record.artifacts.map((item) => {
          if (typeof item === "string") {
            return item;
          }
          if (item && typeof item === "object" && "path" in item) {
            const art = item as { path?: string; size?: number };
            const sizeSuffix = typeof art.size === "number" ? ` (${art.size} B)` : "";
            return `${String(art.path ?? "")}${sizeSuffix}`;
          }
          return formatPrettyValue(item);
        })
      : [];
    const hasContent = Boolean(outputText.trim()) || artifacts.length > 0 || Object.keys(record).length > 0;
    return { outputText, artifacts, hasContent };
  }
  return { outputText: formatPrettyValue(result), artifacts: [], hasContent: true };
}

export function TaskCard({
  task,
  details,
  detailsLoading = false,
  sourceSessionId,
  showSource = false,
  onEnsureDetails,
  onCancel,
  onTakeover,
  onOpenSession,
}: TaskCardProps) {
  const [actionBusy, setActionBusy] = useState(false);
  const isTerminal = TERMINAL_TASK_STATES.has(String(task.state));
  const errorText = task.error || task.last_error;
  const acceptanceItems = task.acceptance ?? [];
  const summary = extractResultSummary(task.result);

  async function runControl(action: () => Promise<void>) {
    setActionBusy(true);
    try {
      await action();
    } finally {
      setActionBusy(false);
    }
  }

  return (
    <article className="work-card" data-task-id={task.id}>
      <div className="work-card-head">
        <span className="work-card-kicker">
          后台任务
          {task.created_at ? ` · ${formatShortTime(task.created_at)}` : ""}
          {details?.phase ? ` · ${humanStateLabel(details.phase)}` : ""}
        </span>
        <Badge state={task.state} />
      </div>

      <h3 className="work-card-title">{task.title || "后台任务"}</h3>
      {task.goal ? <p className="work-card-goal">{task.goal}</p> : null}

      <TaskPipelineStepper task={task} details={details} />

      {acceptanceItems.length > 0 ? (
        <details className="disclosure">
          <summary>验收标准（{acceptanceItems.length} 项）</summary>
          <div className="disclosure-body">
            <ul className="acceptance-list">
              {acceptanceItems.map((criterion, index) => (
                <li key={`${task.id}-acc-${index}`}>{criterion}</li>
              ))}
            </ul>
          </div>
        </details>
      ) : null}

      {summary.hasContent ? (
        <details className="disclosure" open={task.state === "accepted"}>
          <summary>最终结果</summary>
          <div className="disclosure-body" style={{ paddingTop: 8 }}>
            {summary.outputText ? (
              <MarkdownView text={summary.outputText} />
            ) : (
              <pre className="raw-pre">{formatPrettyValue(task.result)}</pre>
            )}
            {summary.artifacts.length > 0 ? (
              <div className="artifact-list">
                <span className="field-label">产出物</span>
                <ul>
                  {summary.artifacts.map((artifact, idx) => (
                    <li key={`${task.id}-art-${idx}`}>
                      <code>{artifact}</code>
                    </li>
                  ))}
                </ul>
              </div>
            ) : null}
          </div>
        </details>
      ) : null}

      {errorText ? <div className="inline-error">{formatPrettyValue(errorText)}</div> : null}

      <details
        className="disclosure"
        onToggle={(event) => {
          if ((event.currentTarget as HTMLDetailsElement).open && !details) {
            onEnsureDetails(task.id);
          }
        }}
      >
        <summary>计划、执行记录与验收证据</summary>
        <div className="disclosure-body">
          {details ? (
            <>
              <p className="muted-text" style={{ margin: "8px 0 0" }}>
                当前阶段：{humanStateLabel(details.phase)} · {humanStateLabel(details.status)}
              </p>

              {(details.stages ?? []).length === 0 ? (
                <p className="muted-text" style={{ margin: "8px 0 0" }}>
                  尚无执行记录。
                </p>
              ) : (
                (details.stages ?? []).map((stage, index) => (
                  <section key={`${task.id}-stage-${index}`} className="task-stage-block">
                    <div className="work-card-head">
                      <h4>{humanStateLabel(stage.role)}</h4>
                      <Badge state={stage.status} />
                    </div>
                    {stage.plan ? (
                      <details className="disclosure">
                        <summary>执行计划</summary>
                        <div className="disclosure-body">
                          <pre className="raw-pre">{formatPrettyValue(stage.plan)}</pre>
                        </div>
                      </details>
                    ) : null}
                    {stage.result?.output ? (
                      <MarkdownView text={formatPrettyValue(stage.result.output)} />
                    ) : null}
                    {stage.evidence ? (
                      <details className="disclosure">
                        <summary>验收证据</summary>
                        <div className="disclosure-body">
                          <pre className="raw-pre">{formatPrettyValue(stage.evidence)}</pre>
                        </div>
                      </details>
                    ) : null}
                    {stage.error ? (
                      <div className="inline-error">{formatPrettyValue(stage.error)}</div>
                    ) : null}
                    <details className="disclosure">
                      <summary>完整阶段记录</summary>
                      <div className="disclosure-body">
                        <pre className="raw-pre">{formatPrettyValue(stage)}</pre>
                      </div>
                    </details>
                  </section>
                ))
              )}

              <details className="disclosure" style={{ marginTop: 8 }}>
                <summary>完整任务详情（JSON）</summary>
                <div className="disclosure-body">
                  <pre className="raw-pre">{formatPrettyValue(details)}</pre>
                </div>
              </details>
            </>
          ) : (
            <p className="muted-text" style={{ margin: "8px 0 0" }}>
              {detailsLoading ? "正在读取…" : "展开后读取完整持久化详情。"}
            </p>
          )}
        </div>
      </details>

      <div className="work-card-actions">
        {!isTerminal ? (
          <>
            <button
              type="button"
              className="btn btn-sm"
              disabled={actionBusy}
              onClick={() => void runControl(() => onCancel(task.id))}
            >
              取消任务
            </button>
            <button
              type="button"
              className="btn btn-sm"
              disabled={actionBusy}
              onClick={() => void runControl(() => onTakeover(task.id))}
            >
              人工接管
            </button>
          </>
        ) : null}

        {showSource ? (
          sourceSessionId && onOpenSession ? (
            <button
              type="button"
              className="text-link-btn"
              onClick={() => onOpenSession(sourceSessionId)}
            >
              打开来源会话
            </button>
          ) : (
            <span className="muted-text">
              来源：{task.origin?.channel || task.session_id || "后台"}
            </span>
          )
        ) : null}
      </div>
    </article>
  );
}
