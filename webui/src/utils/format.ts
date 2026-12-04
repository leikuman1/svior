/** Display formatting helpers and human-readable state labels. */

const STATE_LABELS: Record<string, string> = {
  created: "已创建",
  queued: "排队中",
  running: "处理中",
  waiting_approval: "待审批",
  completed: "已完成",
  failed: "执行失败",
  interrupted: "已中断",
  planned: "已规划",
  leased: "准备执行",
  executing: "执行中",
  reviewing: "验收中",
  delivered: "已交付",
  accepted: "已完成",
  waiting_node: "等待本机上线",
  rework: "返工中",
  cancelled: "已取消",
  takeover: "已人工接管",
  done: "已完成",
  planner: "规划",
  executor: "执行",
  reviewer: "验收",
  finish: "结束",
  pending: "等待中",
  pending_review: "待审核",
  proposed: "待审核",
  draft: "草稿",
  rejected: "已拒绝",
  terminal: "已结束",
};

export const ACTIVE_CHAT_STATES = new Set(["queued", "running", "waiting_approval"]);
export const FAILED_CHAT_STATES = new Set(["failed", "interrupted"]);
export const TERMINAL_TASK_STATES = new Set([
  "accepted",
  "completed",
  "done",
  "failed",
  "cancelled",
  "takeover",
  "interrupted",
]);

export function humanStateLabel(state: unknown): string {
  const key = String(state ?? "");
  return STATE_LABELS[key] ?? (key || "等待中");
}

export function stateBadgeVariant(state: unknown): "ok" | "warn" | "error" | "active" | "default" {
  const key = String(state ?? "");
  if (key === "accepted" || key === "completed" || key === "done" || key === "delivered") {
    return "ok";
  }
  if (key === "waiting_approval" || key === "waiting_node" || key === "pending_review" || key === "proposed") {
    return "warn";
  }
  if (key === "failed" || key === "interrupted" || key === "cancelled" || key === "rejected") {
    return "error";
  }
  if (
    key === "running" ||
    key === "queued" ||
    key === "executing" ||
    key === "reviewing" ||
    key === "planned" ||
    key === "leased" ||
    key === "rework"
  ) {
    return "active";
  }
  return "default";
}

export function toEpochMs(value: unknown): number {
  const numeric = Number(value);
  if (Number.isFinite(numeric) && numeric > 0) {
    return numeric < 1e12 ? numeric * 1000 : numeric;
  }
  const parsed = Date.parse(String(value ?? ""));
  return Number.isFinite(parsed) ? parsed : 0;
}

export function formatShortTime(value: unknown): string {
  const ms = toEpochMs(value);
  if (!ms) {
    return "";
  }
  return new Date(ms).toLocaleTimeString("zh-CN", {
    hour: "2-digit",
    minute: "2-digit",
  });
}

export function formatPrettyValue(value: unknown, maxLength?: number): string {
  if (value === null || value === undefined) {
    return "";
  }
  const text = typeof value === "string" ? value : JSON.stringify(value, null, 2);
  if (maxLength && text.length > maxLength) {
    return `${text.slice(0, maxLength)}…`;
  }
  return text;
}

export function createClientUuid(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
}

export function humanApprovalOutcome(decision: unknown, fallbackAllow: boolean): string {
  const key = String(decision ?? "");
  if (decision === false || key === "deny" || key === "denied" || key === "reject" || key === "rejected") {
    return "审批已拒绝。";
  }
  if (decision === true || key === "allow" || key === "allowed" || key === "approve" || key === "approved") {
    return "审批已允许。";
  }
  return fallbackAllow ? "审批已允许。" : "审批已拒绝。";
}
