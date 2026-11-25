/** 3-stage durable task pipeline indicator (planner -> executor -> reviewer). */

import type { TaskDetailsRecord, TaskRecord, TaskStageRecord } from "../../types/api";

type StepStatus = "done" | "active" | "failed" | "pending";

interface PipelineStep {
  role: "planner" | "executor" | "reviewer";
  label: string;
  status: StepStatus;
}

const PIPELINE_ROLES: { role: PipelineStep["role"]; label: string }[] = [
  { role: "planner", label: "01 规划" },
  { role: "executor", label: "02 执行" },
  { role: "reviewer", label: "03 验收" },
];

function statusFromStageRecord(stage: TaskStageRecord): StepStatus {
  const value = String(stage.status ?? "");
  if (value === "completed" || value === "done" || value === "accepted") {
    return "done";
  }
  if (value === "failed" || value === "error" || value === "cancelled" || value === "rejected") {
    return "failed";
  }
  if (value === "running" || value === "executing" || value === "reviewing" || value === "active") {
    return "active";
  }
  return "pending";
}

function deriveSteps(task: TaskRecord, details?: TaskDetailsRecord): PipelineStep[] {
  const stages = details?.stages ?? [];
  const latestByRole = new Map<string, TaskStageRecord>();
  for (const stage of stages) {
    if (stage.role) {
      latestByRole.set(stage.role, stage);
    }
  }

  const taskState = String(task.state ?? "");
  const activePhase = String(details?.phase ?? "");

  return PIPELINE_ROLES.map(({ role, label }) => {
    if (taskState === "accepted" || taskState === "delivered" || taskState === "completed") {
      return { role, label, status: "done" };
    }

    const recorded = latestByRole.get(role);
    if (recorded) {
      return { role, label, status: statusFromStageRecord(recorded) };
    }

    if (role === "planner") {
      if (taskState === "planned" || taskState === "leased" || taskState === "executing" || taskState === "reviewing" || taskState === "rework") {
        return { role, label, status: "done" };
      }
      if (taskState === "queued" || activePhase === "planner") {
        return { role, label, status: "active" };
      }
    }

    if (role === "executor") {
      if (taskState === "reviewing") {
        return { role, label, status: "done" };
      }
      if (taskState === "leased" || taskState === "executing" || taskState === "rework" || activePhase === "executor") {
        return { role, label, status: "active" };
      }
    }

    if (role === "reviewer") {
      if (taskState === "reviewing" || activePhase === "reviewer") {
        return { role, label, status: "active" };
      }
    }

    if ((taskState === "failed" || taskState === "cancelled") && activePhase === role) {
      return { role, label, status: "failed" };
    }

    return { role, label, status: "pending" };
  });
}

function stepGlyph(status: StepStatus): string {
  if (status === "done") return "✓";
  if (status === "active") return "●";
  if (status === "failed") return "×";
  return "·";
}

export function TaskPipelineStepper({
  task,
  details,
}: {
  task: TaskRecord;
  details?: TaskDetailsRecord;
}) {
  const steps = deriveSteps(task, details);

  return (
    <ol className="pipeline-stepper" aria-label="任务执行阶段">
      {steps.map((step) => (
        <li key={step.role} className={`pipeline-step is-${step.status}`}>
          <span className="pipeline-step-label">{step.label}</span>
          <span className="pipeline-step-glyph" aria-hidden="true">
            {stepGlyph(step.status)}
          </span>
        </li>
      ))}
    </ol>
  );
}
