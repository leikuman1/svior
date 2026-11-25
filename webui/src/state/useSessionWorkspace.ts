/** Manages per-session messages, requests, tasks, drafts, pending messages, and live streaming buffers. */

import { useCallback, useEffect, useRef, useState } from "react";
import type {
  ChatMessage,
  ChatRequestRecord,
  PendingOutgoingMessage,
  SessionDraft,
  StreamDeltaPayload,
  TaskRecord,
} from "../types/api";
import {
  createBackgroundTask,
  listSessionMessages,
  listSessionRequests,
  listSessionTasks,
  sendChatMessage,
} from "../api/endpoints";
import { ACTIVE_CHAT_STATES, createClientUuid, TERMINAL_TASK_STATES } from "../utils/format";
import {
  EMPTY_DRAFT,
  loadPendingMessages,
  loadSessionDraft,
  savePendingMessages,
  saveSessionDraft,
} from "../utils/storage";

export interface SessionViewState {
  loaded: boolean;
  error: string;
  messages: Record<string, ChatMessage>;
  tasks: Record<string, TaskRecord>;
  requests: ChatRequestRecord[];
  pending: PendingOutgoingMessage[];
  messageCursor: string | number | null;
  taskCursor: string | number | null;
  draft: SessionDraft;
  loadingOlder: boolean;
  sendingTask: boolean;
}

export interface StreamBufferEntry {
  requestId: string;
  text: string;
}

function createInitialSessionState(sessionId: string): SessionViewState {
  return {
    loaded: false,
    error: "",
    messages: {},
    tasks: {},
    requests: [],
    pending: loadPendingMessages(sessionId),
    messageCursor: null,
    taskCursor: null,
    draft: loadSessionDraft(sessionId),
    loadingOlder: false,
    sendingTask: false,
  };
}

export function useSessionWorkspace(options: {
  activeSessionId: string | null;
  onNotice: (text: string, isError?: boolean) => void;
  onRefreshSessions: () => void;
  onEnsureTaskDetails: (taskId: string) => void;
}) {
  const { activeSessionId, onNotice, onRefreshSessions, onEnsureTaskDetails } = options;

  const [views, setViews] = useState<Record<string, SessionViewState>>({});
  const [streams, setStreams] = useState<Record<string, StreamBufferEntry>>({});

  // Keep latest callbacks and state in refs so async loaders keep stable references.
  const viewsRef = useRef(views);
  viewsRef.current = views;
  const activeSessionRef = useRef(activeSessionId);
  activeSessionRef.current = activeSessionId;
  const onNoticeRef = useRef(onNotice);
  onNoticeRef.current = onNotice;
  const onRefreshSessionsRef = useRef(onRefreshSessions);
  onRefreshSessionsRef.current = onRefreshSessions;
  const onEnsureTaskDetailsRef = useRef(onEnsureTaskDetails);
  onEnsureTaskDetailsRef.current = onEnsureTaskDetails;

  const busySessionsRef = useRef<Set<string>>(new Set());

  const ensureSessionEntry = useCallback((sessionId: string) => {
    setViews((prev) => {
      if (prev[sessionId]) {
        return prev;
      }
      return { ...prev, [sessionId]: createInitialSessionState(sessionId) };
    });
  }, []);

  const updateSessionEntry = useCallback(
    (sessionId: string, updater: (current: SessionViewState) => SessionViewState) => {
      setViews((prev) => {
        const existing = prev[sessionId] ?? createInitialSessionState(sessionId);
        return { ...prev, [sessionId]: updater(existing) };
      });
    },
    [],
  );

  /** Handle live token chunks pushed over /api/events WebSocket. */
  const applyStreamDelta = useCallback(
    (sessionId: string, payload: StreamDeltaPayload) => {
      const delta = payload.delta ?? "";
      if (!delta && !payload.reset) {
        return;
      }
      const reqId = payload.request_id ?? "";
      setStreams((prev) => {
        const current = prev[sessionId];
        const isSameRequest = !reqId || !current?.requestId || current.requestId === reqId;
        const nextText =
          payload.reset || !isSameRequest
            ? delta
            : `${current?.text ?? ""}${delta}`;
        return {
          ...prev,
          [sessionId]: {
            requestId: reqId || current?.requestId || "",
            text: nextText,
          },
        };
      });
    },
    [],
  );

  /** Fetch messages, active chat requests, and background tasks for a session. */
  const loadSessionView = useCallback(
    async (sessionId: string) => {
      if (busySessionsRef.current.has(sessionId)) {
        return;
      }
      busySessionsRef.current.add(sessionId);
      ensureSessionEntry(sessionId);

      try {
        const [messagePage, requestPage, taskPage] = await Promise.all([
          listSessionMessages(sessionId, 0, 50),
          listSessionRequests(sessionId),
          listSessionTasks(sessionId, "", 30),
        ]);

        const existing = viewsRef.current[sessionId] ?? createInitialSessionState(sessionId);
        const mergedMessages: Record<string, ChatMessage> = { ...existing.messages };
        for (const msg of messagePage.items) {
          mergedMessages[String(msg.id)] = msg;
        }

        const mergedTasks: Record<string, TaskRecord> = { ...existing.tasks };
        for (const task of taskPage.items) {
          mergedTasks[String(task.id)] = task;
        }

        // Reconcile optimistic pending messages against server-confirmed records.
        const nextPending: PendingOutgoingMessage[] = [];
        for (const item of existing.pending) {
          const matchedReq = requestPage.items.find(
            (req) =>
              req.client_request_id === item.id ||
              req.id === item.id ||
              req.request_id === item.id,
          );
          const matchedMsg = messagePage.items.find(
            (msg) =>
              String(msg.id) === String(item.messageId) ||
              msg.client_request_id === item.id ||
              msg.request_id === item.id ||
              (matchedReq &&
                (msg.request_id === matchedReq.id ||
                  msg.request_id === matchedReq.request_id ||
                  String(msg.id) === String(matchedReq.message_id))),
          );

          if (matchedMsg) {
            continue;
          }
          if (matchedReq?.message_id) {
            mergedMessages[String(matchedReq.message_id)] = {
              id: matchedReq.message_id,
              direction: "in",
              text: item.text,
              ts: item.ts / 1000,
              request_id: matchedReq.id ?? matchedReq.request_id,
            };
            continue;
          }
          if (matchedReq) {
            nextPending.push({ ...item, status: "accepted", messageId: matchedReq.message_id });
          } else {
            nextPending.push(item);
          }
        }

        savePendingMessages(sessionId, nextPending);

        updateSessionEntry(sessionId, (current) => ({
          ...current,
          loaded: true,
          error: "",
          messages: mergedMessages,
          tasks: mergedTasks,
          requests: requestPage.items,
          pending: nextPending,
          messageCursor: current.loaded ? current.messageCursor : (messagePage.next_cursor ?? null),
          taskCursor: current.loaded ? current.taskCursor : (taskPage.next_cursor ?? null),
        }));

        // Clear live stream buffer once the request completes or its persisted reply arrives.
        const hasActiveRequest = requestPage.items.some((req) => ACTIVE_CHAT_STATES.has(req.state));
        setStreams((prev) => {
          const entry = prev[sessionId];
          if (!entry) {
            return prev;
          }
          const replyPersisted =
            Boolean(entry.requestId) &&
            messagePage.items.some(
              (msg) => msg.direction === "out" && msg.request_id === entry.requestId,
            );
          if (!hasActiveRequest || replyPersisted) {
            const copy = { ...prev };
            delete copy[sessionId];
            return copy;
          }
          return prev;
        });

        // Preload details for running tasks in the active session.
        if (sessionId === activeSessionRef.current && !document.hidden) {
          for (const task of Object.values(mergedTasks)) {
            if (!TERMINAL_TASK_STATES.has(task.state)) {
              onEnsureTaskDetailsRef.current(task.id);
            }
          }
        }
      } catch (error) {
        updateSessionEntry(sessionId, (current) => ({
          ...current,
          error: (error as Error).message,
        }));
      } finally {
        busySessionsRef.current.delete(sessionId);
      }
    },
    [ensureSessionEntry, updateSessionEntry],
  );

  const loadOlderMessages = useCallback(
    async (sessionId: string) => {
      const current = viewsRef.current[sessionId];
      if (!current?.messageCursor || current.loadingOlder) {
        return;
      }
      updateSessionEntry(sessionId, (state) => ({ ...state, loadingOlder: true }));
      try {
        const page = await listSessionMessages(sessionId, current.messageCursor, 50);
        updateSessionEntry(sessionId, (state) => {
          const merged = { ...state.messages };
          for (const msg of page.items) {
            merged[String(msg.id)] = msg;
          }
          return {
            ...state,
            messages: merged,
            messageCursor: page.next_cursor ?? null,
            loadingOlder: false,
          };
        });
      } catch (error) {
        onNoticeRef.current((error as Error).message, true);
        updateSessionEntry(sessionId, (state) => ({ ...state, loadingOlder: false }));
      }
    },
    [updateSessionEntry],
  );

  const loadMoreSessionTasks = useCallback(
    async (sessionId: string) => {
      const current = viewsRef.current[sessionId];
      if (!current?.taskCursor) {
        return;
      }
      try {
        const page = await listSessionTasks(sessionId, String(current.taskCursor), 30);
        updateSessionEntry(sessionId, (state) => {
          const merged = { ...state.tasks };
          for (const task of page.items) {
            merged[String(task.id)] = task;
          }
          return { ...state, tasks: merged, taskCursor: page.next_cursor ?? null };
        });
      } catch (error) {
        onNoticeRef.current((error as Error).message, true);
      }
    },
    [updateSessionEntry],
  );

  const setDraft = useCallback(
    (sessionId: string, nextDraft: SessionDraft) => {
      saveSessionDraft(sessionId, nextDraft);
      updateSessionEntry(sessionId, (state) => ({ ...state, draft: nextDraft }));
    },
    [updateSessionEntry],
  );

  const submitChat = useCallback(
    async (sessionId: string, retryItem?: PendingOutgoingMessage) => {
      const current = viewsRef.current[sessionId] ?? createInitialSessionState(sessionId);
      const alreadyBusy =
        current.pending.some((item) => item.status === "sending") ||
        current.requests.some((req) => ACTIVE_CHAT_STATES.has(req.state));
      if (alreadyBusy) {
        return;
      }

      const text = (retryItem?.text ?? current.draft.text).trim();
      if (!text) {
        return;
      }

      const pendingItem: PendingOutgoingMessage =
        retryItem ??
        current.pending.find((item) => item.status === "failed" && item.text === text) ?? {
          id: createClientUuid(),
          text,
          ts: Date.now(),
          status: "sending",
        };

      const optimistic: PendingOutgoingMessage = {
        ...pendingItem,
        status: "sending",
        error: "",
      };

      // Clear composer immediately for crisp optimistic feedback; failed sends remain
      // retryable right inside the message timeline.
      const clearedDraft = retryItem ? current.draft : { ...current.draft, text: "" };
      if (!retryItem) {
        saveSessionDraft(sessionId, clearedDraft);
      }

      const updatedPending = [
        ...current.pending.filter((item) => item.id !== optimistic.id),
        optimistic,
      ];
      savePendingMessages(sessionId, updatedPending);
      updateSessionEntry(sessionId, (state) => ({
        ...state,
        pending: updatedPending,
        draft: retryItem ? state.draft : clearedDraft,
      }));

      try {
        const result = await sendChatMessage({
          session_id: sessionId,
          text: optimistic.text,
          client_request_id: optimistic.id,
        });
        if (result.ok === false) {
          throw new Error(result.error || result.message || "请求未被接收");
        }

        if (result.request_id) {
          setStreams((prev) => ({
            ...prev,
            [sessionId]: { requestId: result.request_id!, text: "" },
          }));
        }

        updateSessionEntry(sessionId, (state) => {
          const nextMessages = { ...state.messages };
          let remainingPending = state.pending.filter((item) => item.id !== optimistic.id);

          if (result.message_id) {
            nextMessages[String(result.message_id)] = {
              id: result.message_id,
              direction: "in",
              text: optimistic.text,
              ts: optimistic.ts / 1000,
              request_id: result.request_id,
            };
          } else {
            remainingPending = [
              ...remainingPending,
              { ...optimistic, status: "accepted", messageId: result.message_id },
            ];
          }

          const nextRequests = result.request_id
            ? [
                ...state.requests.filter(
                  (req) => (req.id ?? req.request_id) !== result.request_id,
                ),
                {
                  id: result.request_id,
                  client_request_id: optimistic.id,
                  message_id: result.message_id,
                  state: result.state ?? "queued",
                },
              ]
            : state.requests;

          savePendingMessages(sessionId, remainingPending);
          return {
            ...state,
            messages: nextMessages,
            requests: nextRequests,
            pending: remainingPending,
          };
        });

        await loadSessionView(sessionId);
        onRefreshSessionsRef.current();
      } catch (error) {
        const message = `提交失败：${(error as Error).message}`;
        updateSessionEntry(sessionId, (state) => {
          const failedPending: PendingOutgoingMessage[] = state.pending.map((item) =>
            item.id === optimistic.id
              ? { ...item, status: "failed", error: message }
              : item,
          );
          savePendingMessages(sessionId, failedPending);
          return { ...state, pending: failedPending };
        });
        onNoticeRef.current(message, true);
      }
    },
    [loadSessionView, updateSessionEntry],
  );

  const submitTask = useCallback(
    async (sessionId: string) => {
      const current = viewsRef.current[sessionId] ?? createInitialSessionState(sessionId);
      if (current.sendingTask) {
        return;
      }
      const goal = current.draft.taskGoal.trim();
      if (!goal) {
        return;
      }
      const title = current.draft.title.trim();
      const acceptance = current.draft.acceptance
        .split(/[;；\n]+/)
        .map((line) => line.trim())
        .filter(Boolean);
      const signature = JSON.stringify({ goal, title, acceptance });
      const dedupeKey =
        current.draft.taskKey && current.draft.taskSignature === signature
          ? current.draft.taskKey
          : createClientUuid();

      const stampedDraft: SessionDraft = {
        ...current.draft,
        taskKey: dedupeKey,
        taskSignature: signature,
      };
      saveSessionDraft(sessionId, stampedDraft);
      updateSessionEntry(sessionId, (state) => ({
        ...state,
        draft: stampedDraft,
        sendingTask: true,
      }));

      try {
        const result = await createBackgroundTask({
          session_id: sessionId,
          goal,
          title,
          acceptance,
          dedupe_key: dedupeKey,
        });
        if (result.ok === false) {
          throw new Error(result.error || "创建任务失败");
        }
        const createdTask = (result.task ?? result) as TaskRecord;
        updateSessionEntry(sessionId, (state) => {
          const nextTasks = createdTask.id
            ? { ...state.tasks, [String(createdTask.id)]: createdTask }
            : state.tasks;
          const clearedDraft: SessionDraft = {
            ...state.draft,
            taskGoal: "",
            title: "",
            acceptance: "",
            taskKey: undefined,
            taskSignature: undefined,
          };
          saveSessionDraft(sessionId, clearedDraft);
          return {
            ...state,
            tasks: nextTasks,
            draft: clearedDraft,
            sendingTask: false,
          };
        });
        onNoticeRef.current("任务已创建，将在当前会话中持续更新。");
        await loadSessionView(sessionId);
        onRefreshSessionsRef.current();
      } catch (error) {
        onNoticeRef.current(`创建失败，草稿已保留：${(error as Error).message}`, true);
        updateSessionEntry(sessionId, (state) => ({ ...state, sendingTask: false }));
      }
    },
    [loadSessionView, updateSessionEntry],
  );

  // Load session whenever activeSessionId changes.
  useEffect(() => {
    if (!activeSessionId) {
      return;
    }
    ensureSessionEntry(activeSessionId);
    void loadSessionView(activeSessionId);
  }, [activeSessionId, ensureSessionEntry, loadSessionView]);

  const activeView = activeSessionId
    ? (views[activeSessionId] ?? {
        ...createInitialSessionState(activeSessionId),
        draft: EMPTY_DRAFT,
      })
    : null;

  const activeStreamingText = activeSessionId ? (streams[activeSessionId]?.text ?? "") : "";

  return {
    views,
    activeView,
    activeStreamingText,
    applyStreamDelta,
    loadSessionView,
    loadOlderMessages,
    loadMoreSessionTasks,
    setDraft,
    submitChat,
    submitTask,
  };
}
