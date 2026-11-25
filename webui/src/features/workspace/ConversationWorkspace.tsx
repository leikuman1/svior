import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type {
  ApprovalRecord,
  BusEventRecord,
  ChatMessage,
  ChatRequestRecord,
  PendingOutgoingMessage,
  SessionDraft,
  TaskDetailsRecord,
  TaskRecord,
} from "../../types/api";
import {
  ACTIVE_CHAT_STATES,
  FAILED_CHAT_STATES,
  formatPrettyValue,
  humanStateLabel,
  toEpochMs,
} from "../../utils/format";
import { Badge } from "../../components/Badge";
import { ApprovalCard } from "./ApprovalCard";
import { Composer } from "./Composer";
import { MessageItem } from "./MessageItem";
import { SplitInspector } from "./SplitInspector";
import { TaskCard } from "./TaskCard";

const EXAMPLE_PROMPTS = [
  "帮我理清今天的工作重点",
  "把一个复杂目标拆成行动计划",
  "介绍你能为我做什么",
];

interface ConversationWorkspaceProps {
  sessionId: string;
  loaded: boolean;
  loadError: string;
  messages: ChatMessage[];
  requests: ChatRequestRecord[];
  tasks: TaskRecord[];
  approvals: ApprovalRecord[];
  autoDecisions: BusEventRecord[];
  pendingMessages: PendingOutgoingMessage[];
  streamingText: string;
  hasOlderMessages: boolean;
  loadingOlder: boolean;
  hasMoreTasks: boolean;
  draft: SessionDraft;
  sendingTask: boolean;
  splitEnabled: boolean;
  taskDetails: Record<string, TaskDetailsRecord>;
  loadingTaskIds: ReadonlySet<string>;
  onChangeDraft: (next: SessionDraft) => void;
  onSendChat: (retry?: PendingOutgoingMessage) => void;
  onSendTask: () => void;
  onLoadOlder: () => void;
  onLoadMoreTasks: () => void;
  onRetryLoad: () => void;
  onFallbackHome: () => void;
  onEnsureTaskDetails: (taskId: string) => void;
  onCancelTask: (taskId: string) => Promise<void>;
  onTakeoverTask: (taskId: string) => Promise<void>;
  onResolveApproval: (approvalId: string, allow: boolean) => Promise<void>;
  onMarkRead: () => void;
}

function failureFallbackMessage(state: string): string {
  if (state === "interrupted") {
    return "请求已中断。可重新发送一条消息。";
  }
  if (state === "failed") {
    return "本次请求未能完成。可重新发送一条消息。";
  }
  if (state === "waiting_approval") {
    return "请处理下方审批，随后继续。";
  }
  return "svior 正在处理，回复将实时流式呈现。";
}

export function ConversationWorkspace({
  sessionId,
  loaded,
  loadError,
  messages,
  requests,
  tasks,
  approvals,
  autoDecisions,
  pendingMessages,
  streamingText,
  hasOlderMessages,
  loadingOlder,
  hasMoreTasks,
  draft,
  sendingTask,
  splitEnabled,
  taskDetails,
  loadingTaskIds,
  onChangeDraft,
  onSendChat,
  onSendTask,
  onLoadOlder,
  onLoadMoreTasks,
  onRetryLoad,
  onFallbackHome,
  onEnsureTaskDetails,
  onCancelTask,
  onTakeoverTask,
  onResolveApproval,
  onMarkRead,
}: ConversationWorkspaceProps) {
  const scrollerRef = useRef<HTMLDivElement | null>(null);
  const pinnedToBottomRef = useRef(true);
  const [showJumpLatest, setShowJumpLatest] = useState(false);

  const isNearBottom = useCallback(() => {
    const el = scrollerRef.current;
    if (!el) {
      return true;
    }
    return el.scrollHeight - el.clientHeight - el.scrollTop < 110;
  }, []);

  const scrollToBottom = useCallback(() => {
    const el = scrollerRef.current;
    if (!el) {
      return;
    }
    el.scrollTop = el.scrollHeight;
    pinnedToBottomRef.current = true;
    setShowJumpLatest(false);
    onMarkRead();
  }, [onMarkRead]);

  // Reset scroll anchor when switching sessions.
  useEffect(() => {
    pinnedToBottomRef.current = true;
    setShowJumpLatest(false);
    const frame = window.requestAnimationFrame(() => {
      const el = scrollerRef.current;
      if (el && loaded) {
        el.scrollTop = el.scrollHeight;
      }
    });
    return () => window.cancelAnimationFrame(frame);
  }, [sessionId, loaded]);

  // Keep pinned to bottom as new messages or streamed tokens arrive.
  useEffect(() => {
    const el = scrollerRef.current;
    if (!el) {
      return;
    }
    if (pinnedToBottomRef.current) {
      el.scrollTop = el.scrollHeight;
      setShowJumpLatest(false);
    } else {
      setShowJumpLatest(true);
    }
  }, [messages.length, pendingMessages.length, tasks.length, approvals.length, streamingText]);

  const handleScroll = useCallback(() => {
    const near = isNearBottom();
    pinnedToBottomRef.current = near;
    if (near) {
      setShowJumpLatest(false);
      onMarkRead();
    }
  }, [isNearBottom, onMarkRead]);

  const requestById = useMemo(() => {
    const map = new Map<string, ChatRequestRecord>();
    for (const req of requests) {
      const id = req.id ?? req.request_id;
      if (id) {
        map.set(id, req);
      }
    }
    return map;
  }, [requests]);

  const taskIds = useMemo(() => new Set(tasks.map((task) => String(task.id))), [tasks]);

  const requestsWithReplies = useMemo(() => {
    const set = new Set<string>();
    for (const msg of messages) {
      if (
        msg.direction === "out" &&
        msg.request_id &&
        !(msg.task_id && taskIds.has(String(msg.task_id)))
      ) {
        set.add(msg.request_id);
      }
    }
    return set;
  }, [messages, taskIds]);

  const activeRequests = useMemo(
    () => requests.filter((req) => ACTIVE_CHAT_STATES.has(req.state)),
    [requests],
  );

  const sendingChat = pendingMessages.some(
    (item) => item.status === "sending" || item.status === "accepted",
  );
  const activeStatusLabel = activeRequests[0] ? humanStateLabel(activeRequests[0].state) : "";

  type TimelineEntry =
    | { kind: "message"; key: string; ts: number; message: ChatMessage; failureState?: string }
    | { kind: "failure"; key: string; ts: number; state: string; error?: string }
    | { kind: "pending"; key: string; ts: number; pending: PendingOutgoingMessage }
    | { kind: "task"; key: string; ts: number; task: TaskRecord }
    | { kind: "auto"; key: string; ts: number; event: BusEventRecord };

  const timelineItems = useMemo<TimelineEntry[]>(() => {
    const entries: TimelineEntry[] = [];

    for (const message of messages) {
      if (message.task_id && taskIds.has(String(message.task_id)) && message.direction !== "in") {
        continue;
      }
      const req = message.request_id ? requestById.get(message.request_id) : undefined;
      const derivedState = req && FAILED_CHAT_STATES.has(req.state) ? req.state : message.state;
      const failureState =
        derivedState && FAILED_CHAT_STATES.has(derivedState) ? derivedState : undefined;
      const ts = toEpochMs(message.ts);
      const key = `m:${message.id}`;

      entries.push({ kind: "message", key, ts, message, failureState });

      if (
        message.direction === "in" &&
        failureState &&
        message.request_id &&
        !requestsWithReplies.has(message.request_id)
      ) {
        entries.push({
          kind: "failure",
          key: `${key}:failure`,
          ts: ts + 1,
          state: failureState,
          error: req?.error || req?.error_message,
        });
      }
    }

    for (const pending of pendingMessages) {
      entries.push({ kind: "pending", key: `p:${pending.id}`, ts: pending.ts, pending });
    }

    // In Focus mode, show tasks directly inside the conversation timeline.
    // In Split mode, tasks live in the dedicated right-hand inspector pane.
    if (!splitEnabled) {
      for (const task of tasks) {
        entries.push({ kind: "task", key: `t:${task.id}`, ts: toEpochMs(task.created_at), task });
      }
    }

    for (const event of autoDecisions) {
      entries.push({
        kind: "auto",
        key: `auto:${event.id ?? event.ts}`,
        ts: toEpochMs(event.ts),
        event,
      });
    }

    entries.sort(
      (left, right) =>
        left.ts - right.ts || left.key.localeCompare(right.key, undefined, { numeric: true }),
    );
    return entries;
  }, [
    messages,
    taskIds,
    requestById,
    requestsWithReplies,
    pendingMessages,
    splitEnabled,
    tasks,
    autoDecisions,
  ]);

  const sortedTasksForInspector = useMemo(
    () => [...tasks].sort((a, b) => toEpochMs(b.created_at) - toEpochMs(a.created_at)),
    [tasks],
  );

  const isEmpty =
    loaded &&
    !loadError &&
    timelineItems.length === 0 &&
    !streamingText &&
    activeRequests.length === 0;

  return (
    <div className="workspace-body">
      <section className="conversation-pane" aria-label="会话工作区">
        <div
          ref={scrollerRef}
          className="transcript-scroll"
          tabIndex={0}
          aria-label="消息时间线"
          onScroll={handleScroll}
        >
          <div className="transcript-inner">
            {hasOlderMessages ? (
              <div style={{ display: "flex", justifyContent: "center" }}>
                <button
                  type="button"
                  className="btn btn-sm"
                  disabled={loadingOlder}
                  onClick={onLoadOlder}
                >
                  {loadingOlder ? "正在加载…" : "加载更早消息"}
                </button>
              </div>
            ) : null}

            {!loaded && !loadError ? (
              <p className="muted-text">正在读取会话…</p>
            ) : null}

            {loadError ? (
              <div className="inline-error">
                <span>无法读取会话：{loadError}</span>
                <button type="button" className="text-link-btn" onClick={onRetryLoad}>
                  重新读取
                </button>
                <button type="button" className="text-link-btn" onClick={onFallbackHome}>
                  返回可用会话
                </button>
              </div>
            ) : null}

            {isEmpty ? (
              <div className="empty-workspace">
                <p className="empty-kicker">SVIOR · PERSONAL AGENT HUB</p>
                <h2 className="empty-heading">今天，一起完成什么？</h2>
                <p className="empty-sub">
                  直接开始流式对话，或切换至「后台任务」交由持久工作流持续推进。
                </p>
                <div className="prompt-chips">
                  {EXAMPLE_PROMPTS.map((prompt) => (
                    <button
                      key={prompt}
                      type="button"
                      className="prompt-chip"
                      onClick={() => onChangeDraft({ ...draft, mode: "chat", text: prompt })}
                    >
                      {prompt}
                    </button>
                  ))}
                </div>
              </div>
            ) : null}

            {timelineItems.map((entry) => {
              if (entry.kind === "message") {
                const { message, failureState } = entry;
                const isUser = message.direction === "in" || message.role === "user";
                if (!isUser && failureState) {
                  return (
                    <div key={entry.key} className="request-status-row is-error">
                      <Badge state={failureState} />
                      <span>{message.text || failureFallbackMessage(failureState)}</span>
                    </div>
                  );
                }
                return (
                  <MessageItem
                    key={entry.key}
                    isUser={isUser}
                    text={message.text}
                    ts={message.ts}
                  />
                );
              }

              if (entry.kind === "failure") {
                return (
                  <div key={entry.key} className="request-status-row is-error">
                    <Badge state={entry.state} />
                    <span>{entry.error || failureFallbackMessage(entry.state)}</span>
                  </div>
                );
              }

              if (entry.kind === "pending") {
                const { pending } = entry;
                const note =
                  pending.status === "sending"
                    ? "正在提交…"
                    : pending.status === "accepted"
                      ? "已接收，等待处理"
                      : pending.error || "发送失败，正文已保留。";
                return (
                  <MessageItem
                    key={entry.key}
                    isUser
                    text={pending.text}
                    ts={pending.ts}
                    statusNote={note}
                    canRetry={pending.status === "failed"}
                    onRetry={() => onSendChat(pending)}
                  />
                );
              }

              if (entry.kind === "task") {
                return (
                  <TaskCard
                    key={entry.key}
                    task={entry.task}
                    details={taskDetails[entry.task.id]}
                    detailsLoading={loadingTaskIds.has(entry.task.id)}
                    onEnsureDetails={onEnsureTaskDetails}
                    onCancel={onCancelTask}
                    onTakeover={onTakeoverTask}
                  />
                );
              }

              return (
                <details key={entry.key} className="disclosure">
                  <summary>Auto 已允许 · 工作区只读查询</summary>
                  <div className="disclosure-body">
                    <pre className="raw-pre">{formatPrettyValue(entry.event.payload)}</pre>
                  </div>
                </details>
              );
            })}

            {!splitEnabled && hasMoreTasks ? (
              <div>
                <button type="button" className="btn btn-sm" onClick={onLoadMoreTasks}>
                  加载更多会话任务
                </button>
              </div>
            ) : null}

            {/* Live streaming assistant reply */}
            {streamingText ? (
              <MessageItem isUser={false} text={streamingText} streaming />
            ) : null}

            {/* In-session approvals in Focus mode (or when inspector is hidden) */}
            {!splitEnabled && approvals.length > 0 ? (
              <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
                {approvals.map((approval) => (
                  <ApprovalCard
                    key={approval.id}
                    approval={approval}
                    onResolve={onResolveApproval}
                  />
                ))}
              </div>
            ) : null}

            {/* Active request status row when waiting before first streamed token */}
            {activeRequests.length > 0 && !streamingText ? (
              <div style={{ display: "flex", flexDirection: "column", gap: 8 }} role="status" aria-live="polite">
                {activeRequests.map((req, index) => (
                  <div
                    key={req.id ?? req.request_id ?? `req-${index}`}
                    className="request-status-row"
                  >
                    <Badge state={req.state} />
                    <span>{req.error || req.error_message || failureFallbackMessage(req.state)}</span>
                  </div>
                ))}
              </div>
            ) : null}
          </div>
        </div>

        {showJumpLatest ? (
          <button type="button" className="jump-latest-btn" onClick={scrollToBottom}>
            ↓ 有新消息，回到底部
          </button>
        ) : null}

        <Composer
          draft={draft}
          disabled={!loaded && Boolean(loadError)}
          sendingChat={sendingChat}
          sendingTask={sendingTask}
          activeStatusLabel={activeStatusLabel}
          onChangeDraft={onChangeDraft}
          onSubmitChat={() => onSendChat()}
          onSubmitTask={onSendTask}
        />
      </section>

      {splitEnabled ? (
        <SplitInspector
          approvals={approvals}
          tasks={sortedTasksForInspector}
          autoDecisions={autoDecisions}
          taskDetails={taskDetails}
          loadingTaskIds={loadingTaskIds}
          hasMoreTasks={hasMoreTasks}
          onEnsureTaskDetails={onEnsureTaskDetails}
          onCancelTask={onCancelTask}
          onTakeoverTask={onTakeoverTask}
          onResolveApproval={onResolveApproval}
          onLoadMoreTasks={onLoadMoreTasks}
        />
      ) : null}
    </div>
  );
}
