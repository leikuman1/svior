import { useCallback, useRef, useState } from "react";
import type { AppSnapshot, PublicConfig, TaskDetailsRecord, TaskRecord } from "../types/api";
import {
  cancelTask,
  fetchConfig,
  fetchSnapshot,
  fetchTaskDetails,
  forgetNode,
  generateNodePairing,
  listAllTasks,
  reloadMcp,
  resolveApproval,
  saveSettings,
  takeoverTask,
} from "../api/endpoints";
import { humanApprovalOutcome, TERMINAL_TASK_STATES } from "../utils/format";

export type ConnectionState = "connected" | "booting" | "offline";

export function useAppBootstrap(options: {
  onNotice: (text: string, isError?: boolean) => void;
  onRefreshActiveSession: () => void;
}) {
  const { onNotice, onRefreshActiveSession } = options;

  const [snapshot, setSnapshot] = useState<AppSnapshot | null>(null);
  const [connectionState, setConnectionState] = useState<ConnectionState>("booting");
  const [config, setConfig] = useState<PublicConfig | null>(null);
  const [taskDetails, setTaskDetails] = useState<Record<string, TaskDetailsRecord>>({});
  const [loadingTaskIds, setLoadingTaskIds] = useState<Set<string>>(() => new Set());
  const [globalTasks, setGlobalTasks] = useState<Record<string, TaskRecord>>({});
  const [globalCursor, setGlobalCursor] = useState<string | null>(null);
  const [loadingGlobalMore, setLoadingGlobalMore] = useState(false);

  const onNoticeRef = useRef(onNotice);
  onNoticeRef.current = onNotice;
  const onRefreshActiveSessionRef = useRef(onRefreshActiveSession);
  onRefreshActiveSessionRef.current = onRefreshActiveSession;

  const snapshotBusyRef = useRef(false);
  const globalBusyRef = useRef(false);
  const globalCursorRef = useRef(globalCursor);
  globalCursorRef.current = globalCursor;

  const loadSnapshot = useCallback(async () => {
    if (document.hidden || snapshotBusyRef.current) {
      return;
    }
    snapshotBusyRef.current = true;
    try {
      const next = await fetchSnapshot();
      setSnapshot(next);
      setConnectionState(next.status?.running ? "connected" : "booting");
    } catch {
      setConnectionState("offline");
    } finally {
      snapshotBusyRef.current = false;
    }
  }, []);

  const loadConfig = useCallback(async () => {
    try {
      const next = await fetchConfig();
      setConfig(next);
    } catch (error) {
      onNoticeRef.current((error as Error).message, true);
    }
  }, []);

  const ensureTaskDetails = useCallback(async (taskId: string) => {
    setLoadingTaskIds((prev) => {
      if (prev.has(taskId)) {
        return prev;
      }
      const next = new Set(prev);
      next.add(taskId);
      return next;
    });
    try {
      const detail = await fetchTaskDetails(taskId);
      setTaskDetails((prev) => ({ ...prev, [taskId]: detail }));
      if (detail.task?.id) {
        setGlobalTasks((prev) => (prev[taskId] ? { ...prev, [taskId]: detail.task! } : prev));
      }
    } catch (error) {
      onNoticeRef.current((error as Error).message, true);
    } finally {
      setLoadingTaskIds((prev) => {
        if (!prev.has(taskId)) {
          return prev;
        }
        const next = new Set(prev);
        next.delete(taskId);
        return next;
      });
    }
  }, []);

  const loadGlobalTasksPage = useCallback(
    async (more = false) => {
      if (globalBusyRef.current) {
        return;
      }
      globalBusyRef.current = true;
      if (more) {
        setLoadingGlobalMore(true);
      }
      try {
        const cursor = more && globalCursorRef.current ? globalCursorRef.current : "";
        const page = await listAllTasks(cursor, 30);
        setGlobalTasks((prev) => {
          const next = { ...prev };
          for (const task of page.items) {
            next[task.id] = task;
          }
          return next;
        });
        if (more || globalCursorRef.current === null) {
          setGlobalCursor(page.next_cursor ? String(page.next_cursor) : null);
        }
        for (const task of page.items) {
          if (!TERMINAL_TASK_STATES.has(task.state)) {
            void ensureTaskDetails(task.id);
          }
        }
      } catch (error) {
        onNoticeRef.current(`任务列表读取失败：${(error as Error).message}`, true);
      } finally {
        globalBusyRef.current = false;
        if (more) {
          setLoadingGlobalMore(false);
        }
      }
    },
    [ensureTaskDetails],
  );

  const handleSaveConfig = useCallback(
    async (revision: number, patch: Record<string, unknown>) => {
      try {
        const result = await saveSettings(revision, patch);
        onNoticeRef.current(String(result.message ?? "设置已保存。"));
        await loadConfig();
        void loadSnapshot();
      } catch (error) {
        onNoticeRef.current((error as Error).message, true);
        throw error;
      }
    },
    [loadConfig, loadSnapshot],
  );

  const handleCancelTask = useCallback(
    async (taskId: string) => {
      try {
        const result = await cancelTask(taskId);
        onNoticeRef.current(
          result.ok ? "已请求取消任务。" : "任务状态已变化，操作未执行。",
          !result.ok,
        );
        onRefreshActiveSessionRef.current();
        void loadGlobalTasksPage(false);
        void ensureTaskDetails(taskId);
      } catch (error) {
        onNoticeRef.current((error as Error).message, true);
      }
    },
    [ensureTaskDetails, loadGlobalTasksPage],
  );

  const handleTakeoverTask = useCallback(
    async (taskId: string) => {
      try {
        const result = await takeoverTask(taskId);
        onNoticeRef.current(
          result.ok ? "已请求人工接管。" : "任务状态已变化，操作未执行。",
          !result.ok,
        );
        onRefreshActiveSessionRef.current();
        void loadGlobalTasksPage(false);
        void ensureTaskDetails(taskId);
      } catch (error) {
        onNoticeRef.current((error as Error).message, true);
      }
    },
    [ensureTaskDetails, loadGlobalTasksPage],
  );

  const handleResolveApproval = useCallback(
    async (approvalId: string, allow: boolean, scopedSessionId?: string) => {
      try {
        const result = await resolveApproval(approvalId, allow, scopedSessionId);
        const applied = result.ok === true;
        onNoticeRef.current(
          applied
            ? humanApprovalOutcome(result.decision, allow)
            : "审批已过期、已被处理或不存在；本次决定未生效。",
          !applied,
        );
        void loadSnapshot();
        if (scopedSessionId) {
          onRefreshActiveSessionRef.current();
        }
      } catch (error) {
        onNoticeRef.current((error as Error).message, true);
      }
    },
    [loadSnapshot],
  );

  const handleReloadMcp = useCallback(async () => {
    try {
      const summary = await reloadMcp();
      await loadSnapshot();
      onNoticeRef.current(
        `MCP 已重新连接：${summary.connected_servers}/${summary.total_servers} 个服务，共 ${summary.total_tools} 个工具。`,
      );
    } catch (error) {
      onNoticeRef.current((error as Error).message, true);
    }
  }, [loadSnapshot]);

  const handleForgetNode = useCallback(
    async (nodeId: string) => {
      try {
        await forgetNode(nodeId);
        await loadSnapshot();
        onNoticeRef.current(`已移除边缘节点 ${nodeId}。`);
      } catch (error) {
        onNoticeRef.current((error as Error).message, true);
      }
    },
    [loadSnapshot],
  );

  const handleGenerateNodePairing = useCallback(async () => {
    const result = await generateNodePairing();
    await Promise.all([loadConfig(), loadSnapshot()]);
    onNoticeRef.current("已生成新的客户端配对码（旧配对码已失效）。");
    return result;
  }, [loadConfig, loadSnapshot]);

  return {
    snapshot,
    connectionState,
    config,
    taskDetails,
    loadingTaskIds,
    globalTasks,
    globalCursor,
    loadingGlobalMore,
    loadSnapshot,
    loadConfig,
    ensureTaskDetails,
    loadGlobalTasksPage,
    handleSaveConfig,
    handleCancelTask,
    handleTakeoverTask,
    handleResolveApproval,
    handleReloadMcp,
    handleForgetNode,
    handleGenerateNodePairing,
  };
}
