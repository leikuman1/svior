import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type {
  AppSnapshot,
  BusEventRecord,
  PublicConfig,
  SecondaryPageId,
  SessionRecord,
  StreamDeltaPayload,
  TaskDetailsRecord,
  TaskRecord,
} from "./types/api";
import {
  cancelTask,
  createSession,
  fetchConfig,
  fetchSnapshot,
  fetchTaskDetails,
  forgetNode,
  generateNodePairing,
  getSession,
  listAllTasks,
  listSessions,
  reloadMcp,
  renameSession,
  resolveApproval,
  saveSettings,
  takeoverTask,
} from "./api/endpoints";
import { connectEventStream } from "./api/events";
import { useRouter, sessionRouteHash } from "./state/useRouter";
import { useMediaQuery } from "./state/useMediaQuery";
import { useSessionWorkspace } from "./state/useSessionWorkspace";
import { useTheme } from "./state/useTheme";
import {
  ACTIVE_CHAT_STATES,
  humanApprovalOutcome,
  humanStateLabel,
  TERMINAL_TASK_STATES,
  toEpochMs,
} from "./utils/format";
import { itemBelongsToSession, resolveWebSessionId } from "./utils/sessionMatching";
import { readStorage, writeStorage } from "./utils/storage";
import { CommandPalette, type CommandItem } from "./components/CommandPalette";
import { RenameDialog } from "./components/RenameDialog";
import { Toast, type ToastMessage } from "./components/Toast";
import { IconRail } from "./features/shell/IconRail";
import { TopBar } from "./features/shell/TopBar";
import { SessionListPanel } from "./features/sessions/SessionListPanel";
import { ConversationWorkspace } from "./features/workspace/ConversationWorkspace";
import { GlobalTasksView } from "./features/secondary/GlobalTasksView";
import { MemoryView } from "./features/secondary/MemoryView";
import { SettingsView } from "./features/secondary/SettingsView";
import { IdentityView } from "./features/secondary/IdentityView";
import { GovernanceView } from "./features/secondary/GovernanceView";

const SECONDARY_TITLES: Record<SecondaryPageId, { title: string; subtitle: string }> = {
  memory: { title: "记忆", subtitle: "常驻偏好与语义召回管理" },
  settings: { title: "设置", subtitle: "主模型与个人身份设定" },
  identity: { title: "身份与上下文", subtitle: "持久智能体身份与外部绑定" },
  governance: { title: "权限模式", subtitle: "Ask / Auto / Full Auto 三档执行自主度" },
};

export function App() {
  const { route, navigateTo, replaceHash } = useRouter();
  const { preference: themePreference, resolved: resolvedTheme, cycleTheme } = useTheme();

  // Toast feedback
  const [toast, setToast] = useState<ToastMessage | null>(null);
  const toastTimerRef = useRef<number | null>(null);
  const showNotice = useCallback((text: string, isError = false) => {
    setToast({ id: Date.now(), text, isError });
    if (toastTimerRef.current !== null) {
      window.clearTimeout(toastTimerRef.current);
    }
    toastTimerRef.current = window.setTimeout(
      () => setToast(null),
      isError ? 7500 : 4200,
    );
  }, []);

  // Desktop chrome layout preferences & responsive breakpoints
  const isCompactViewport = useMediaQuery("(max-width: 1024px)");
  const isMobileViewport = useMediaQuery("(max-width: 767px)");
  const [sidebarOpen, setSidebarOpen] = useState<boolean>(() =>
    readStorage("svior.desktop.sidebar-open", true),
  );
  const [mobileDrawerOpen, setMobileDrawerOpen] = useState(false);
  const [splitEnabled, setSplitEnabled] = useState<boolean>(() =>
    readStorage("svior.desktop.split-enabled", true),
  );

  useEffect(() => {
    if (!isMobileViewport) {
      setMobileDrawerOpen(false);
    }
  }, [isMobileViewport]);

  useEffect(() => {
    if (!mobileDrawerOpen) {
      return;
    }
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        setMobileDrawerOpen(false);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [mobileDrawerOpen]);

  // Global snapshot & config
  const [snapshot, setSnapshot] = useState<AppSnapshot | null>(null);
  const [connectionState, setConnectionState] = useState<"connected" | "booting" | "offline">(
    "booting",
  );
  const [config, setConfig] = useState<PublicConfig | null>(null);

  // Sessions list
  const [sessionsMap, setSessionsMap] = useState<Record<string, SessionRecord>>({});
  const [sessionCursor, setSessionCursor] = useState<string | null>(null);
  const [sessionsLoaded, setSessionsLoaded] = useState(false);
  const [sessionsError, setSessionsError] = useState("");
  const [creatingSession, setCreatingSession] = useState(false);
  const [loadingMoreSessions, setLoadingMoreSessions] = useState(false);
  const [readTimes, setReadTimes] = useState<Record<string, number>>(() =>
    readStorage<Record<string, number>>("svior.read-times", {}),
  );

  // Rename dialog & command palette
  const [renameTargetId, setRenameTargetId] = useState<string | null>(null);
  const [renameBusy, setRenameBusy] = useState(false);
  const [paletteOpen, setPaletteOpen] = useState(false);

  // Task details & global tasks
  const [taskDetails, setTaskDetails] = useState<Record<string, TaskDetailsRecord>>({});
  const [loadingTaskIds, setLoadingTaskIds] = useState<Set<string>>(() => new Set());
  const [globalTasks, setGlobalTasks] = useState<Record<string, TaskRecord>>({});
  const [globalCursor, setGlobalCursor] = useState<string | null>(null);
  const [loadingGlobalMore, setLoadingGlobalMore] = useState(false);

  const activeSessionId = route.kind === "session" ? route.sessionId : null;
  const sessionsRef = useRef(sessionsMap);
  sessionsRef.current = sessionsMap;
  const sessionCursorRef = useRef(sessionCursor);
  sessionCursorRef.current = sessionCursor;
  const sessionsLoadedRef = useRef(sessionsLoaded);
  sessionsLoadedRef.current = sessionsLoaded;
  const globalCursorRef = useRef(globalCursor);
  globalCursorRef.current = globalCursor;
  const activeSessionRef = useRef(activeSessionId);
  activeSessionRef.current = activeSessionId;
  const routeRef = useRef(route);
  routeRef.current = route;

  const snapshotBusyRef = useRef(false);
  const sessionsBusyRef = useRef(false);
  const globalBusyRef = useRef(false);

  const knownSessionIds = useMemo(() => new Set(Object.keys(sessionsMap)), [sessionsMap]);

  const orderedSessions = useMemo(() => {
    return Object.values(sessionsMap).sort(
      (left, right) =>
        toEpochMs(right.updated_at) - toEpochMs(left.updated_at) ||
        right.id.localeCompare(left.id),
    );
  }, [sessionsMap]);

  const markSessionRead = useCallback((sessionId: string) => {
    setReadTimes((prev) => {
      const next = { ...prev, [sessionId]: Date.now() };
      writeStorage("svior.read-times", next);
      return next;
    });
  }, []);

  const loadSessionsPage = useCallback(async (more = false) => {
    if (sessionsBusyRef.current) {
      return;
    }
    sessionsBusyRef.current = true;
    if (more) {
      setLoadingMoreSessions(true);
    }
    try {
      const cursor = more && sessionCursorRef.current ? sessionCursorRef.current : "";
      const page = await listSessions(cursor, 40);
      setSessionsMap((prev) => {
        const next = { ...prev };
        for (const item of page.items) {
          next[item.id] = item;
        }
        return next;
      });
      setReadTimes((prev) => {
        let changed = false;
        const next = { ...prev };
        for (const item of page.items) {
          if (next[item.id] === undefined) {
            next[item.id] = Date.now();
            changed = true;
          }
        }
        if (changed) {
          writeStorage("svior.read-times", next);
        }
        return changed ? next : prev;
      });
      if (more || !sessionsLoadedRef.current) {
        setSessionCursor(page.next_cursor ? String(page.next_cursor) : null);
      }
      setSessionsLoaded(true);
      setSessionsError("");
    } catch (error) {
      setSessionsError(`会话列表暂不可用：${(error as Error).message}`);
    } finally {
      sessionsBusyRef.current = false;
      if (more) {
        setLoadingMoreSessions(false);
      }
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
        setGlobalTasks((prev) =>
          prev[taskId] ? { ...prev, [taskId]: detail.task! } : prev,
        );
      }
    } catch (error) {
      showNotice((error as Error).message, true);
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
  }, [showNotice]);

  const handleRefreshSessions = useCallback(() => {
    void loadSessionsPage(false);
  }, [loadSessionsPage]);

  const handleEnsureTaskDetails = useCallback(
    (taskId: string) => {
      void ensureTaskDetails(taskId);
    },
    [ensureTaskDetails],
  );

  const workspace = useSessionWorkspace({
    activeSessionId,
    onNotice: showNotice,
    onRefreshSessions: handleRefreshSessions,
    onEnsureTaskDetails: handleEnsureTaskDetails,
  });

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
      showNotice((error as Error).message, true);
    }
  }, [showNotice]);

  const loadGlobalTasksPage = useCallback(async (more = false) => {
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
      showNotice(`任务列表读取失败：${(error as Error).message}`, true);
    } finally {
      globalBusyRef.current = false;
      if (more) {
        setLoadingGlobalMore(false);
      }
    }
  }, [ensureTaskDetails, showNotice]);

  const handleCreateSession = useCallback(async () => {
    if (creatingSession) {
      return;
    }
    setCreatingSession(true);
    try {
      const created = await createSession();
      setSessionsMap((prev) => ({ ...prev, [created.id]: created }));
      setMobileDrawerOpen(false);
      navigateTo(sessionRouteHash(created.id));
    } catch (error) {
      showNotice((error as Error).message, true);
    } finally {
      setCreatingSession(false);
    }
  }, [creatingSession, navigateTo, showNotice]);

  // Ensure a default session is selected when visiting root `#/`.
  useEffect(() => {
    if (route.kind !== "session" || route.sessionId !== null || !sessionsLoaded) {
      return;
    }
    const storedLast = readStorage<string | null>("svior.selected-session", null);
    if (storedLast && sessionsMap[storedLast]) {
      replaceHash(sessionRouteHash(storedLast));
      return;
    }
    if (orderedSessions.length > 0) {
      replaceHash(sessionRouteHash(orderedSessions[0].id));
      return;
    }
    void handleCreateSession();
  }, [route, sessionsLoaded, sessionsMap, orderedSessions, replaceHash, handleCreateSession]);

  // Persist selected session & fetch metadata if linked from an older page.
  useEffect(() => {
    if (route.kind !== "session" || !route.sessionId) {
      return;
    }
    const sid = route.sessionId;
    writeStorage("svior.selected-session", sid);
    markSessionRead(sid);
    if (!sessionsRef.current[sid]) {
      void getSession(sid)
        .then((session) => {
          if (session.id) {
            setSessionsMap((prev) => ({ ...prev, [session.id]: session }));
          }
        })
        .catch(() => {
          // Session message fetch will surface any missing-session error.
        });
    }
  }, [route, markSessionRead]);

  // Load global tasks when entering the Tasks route.
  useEffect(() => {
    if (route.kind === "tasks") {
      void loadGlobalTasksPage(false);
    }
  }, [route.kind, loadGlobalTasksPage]);

  // Initial bootstrap + periodic fallback polling.
  useEffect(() => {
    void loadSnapshot();
    void loadConfig();
    void loadSessionsPage(false);

    const interval = window.setInterval(() => {
      if (document.hidden) {
        return;
      }
      void loadSnapshot();
      void loadSessionsPage(false);
      if (routeRef.current.kind === "session" && activeSessionRef.current) {
        void workspace.loadSessionView(activeSessionRef.current);
      } else if (routeRef.current.kind === "tasks") {
        void loadGlobalTasksPage(false);
      }
    }, 2200);

    const onVisibilityChange = () => {
      if (!document.hidden) {
        void loadSnapshot();
        void loadSessionsPage(false);
        if (routeRef.current.kind === "session" && activeSessionRef.current) {
          void workspace.loadSessionView(activeSessionRef.current);
        }
      }
    };
    document.addEventListener("visibilitychange", onVisibilityChange);

    return () => {
      window.clearInterval(interval);
      document.removeEventListener("visibilitychange", onVisibilityChange);
    };
  }, [loadConfig, loadGlobalTasksPage, loadSessionsPage, loadSnapshot, workspace.loadSessionView]);

  // Real-time WebSocket stream: route llm_delta immediately, debounce state wakeups.
  useEffect(() => {
    let wakeTimer: number | null = null;
    const scheduleWakeup = () => {
      if (wakeTimer !== null) {
        window.clearTimeout(wakeTimer);
      }
      wakeTimer = window.setTimeout(() => {
        void loadSnapshot();
        void loadSessionsPage(false);
        if (routeRef.current.kind === "session" && activeSessionRef.current) {
          void workspace.loadSessionView(activeSessionRef.current);
        } else if (routeRef.current.kind === "tasks") {
          void loadGlobalTasksPage(false);
        }
      }, 180);
    };

    const disconnect = connectEventStream((event: BusEventRecord) => {
      if (event.kind === "llm_delta") {
        const payload = (event.payload ?? {}) as unknown as StreamDeltaPayload;
        const targetSessionId =
          resolveWebSessionId(event, new Set(Object.keys(sessionsRef.current))) ??
          activeSessionRef.current;
        if (targetSessionId) {
          workspace.applyStreamDelta(targetSessionId, payload);
        }
        return;
      }
      if (event.kind === "config_updated") {
        void loadConfig();
      }
      scheduleWakeup();
    });

    return () => {
      if (wakeTimer !== null) {
        window.clearTimeout(wakeTimer);
      }
      disconnect();
    };
  }, [loadConfig, loadGlobalTasksPage, loadSessionsPage, loadSnapshot, workspace.applyStreamDelta, workspace.loadSessionView]);

  // Actions
  const handleSaveConfig = useCallback(
    async (revision: number, patch: Record<string, unknown>) => {
      try {
        const result = await saveSettings(revision, patch);
        showNotice(String(result.message ?? "设置已保存。"));
        await loadConfig();
        void loadSnapshot();
      } catch (error) {
        showNotice((error as Error).message, true);
        throw error;
      }
    },
    [loadConfig, loadSnapshot, showNotice],
  );

  const handleRenameSubmit = useCallback(
    async (nextTitle: string) => {
      if (!renameTargetId) {
        return;
      }
      setRenameBusy(true);
      try {
        const updated = await renameSession(renameTargetId, nextTitle);
        setSessionsMap((prev) => ({
          ...prev,
          [renameTargetId]: {
            ...(prev[renameTargetId] ?? updated),
            ...updated,
            id: renameTargetId,
            title: updated.title ?? nextTitle,
          },
        }));
        setRenameTargetId(null);
      } catch (error) {
        showNotice((error as Error).message, true);
      } finally {
        setRenameBusy(false);
      }
    },
    [renameTargetId, showNotice],
  );

  const handleCancelTask = useCallback(
    async (taskId: string) => {
      try {
        const result = await cancelTask(taskId);
        showNotice(
          result.ok ? "已请求取消任务。" : "任务状态已变化，操作未执行。",
          !result.ok,
        );
        if (activeSessionId) {
          void workspace.loadSessionView(activeSessionId);
        }
        void loadGlobalTasksPage(false);
        void ensureTaskDetails(taskId);
      } catch (error) {
        showNotice((error as Error).message, true);
      }
    },
    [activeSessionId, ensureTaskDetails, loadGlobalTasksPage, showNotice, workspace],
  );

  const handleTakeoverTask = useCallback(
    async (taskId: string) => {
      try {
        const result = await takeoverTask(taskId);
        showNotice(
          result.ok ? "已请求人工接管。" : "任务状态已变化，操作未执行。",
          !result.ok,
        );
        if (activeSessionId) {
          void workspace.loadSessionView(activeSessionId);
        }
        void loadGlobalTasksPage(false);
        void ensureTaskDetails(taskId);
      } catch (error) {
        showNotice((error as Error).message, true);
      }
    },
    [activeSessionId, ensureTaskDetails, loadGlobalTasksPage, showNotice, workspace],
  );

  const handleResolveApproval = useCallback(
    async (approvalId: string, allow: boolean, scopedSessionId?: string) => {
      try {
        const result = await resolveApproval(approvalId, allow, scopedSessionId);
        const applied = result.ok === true;
        showNotice(
          applied
            ? humanApprovalOutcome(result.decision, allow)
            : "审批已过期、已被处理或不存在；本次决定未生效。",
          !applied,
        );
        void loadSnapshot();
        if (scopedSessionId) {
          void workspace.loadSessionView(scopedSessionId);
        }
      } catch (error) {
        showNotice((error as Error).message, true);
      }
    },
    [loadSnapshot, showNotice, workspace],
  );

  const handleToggleSidebar = useCallback(() => {
    if (window.matchMedia("(max-width: 767px)").matches) {
      setMobileDrawerOpen((open) => !open);
    } else {
      setSidebarOpen((open) => {
        const next = !open;
        writeStorage("svior.desktop.sidebar-open", next);
        return next;
      });
    }
  }, []);

  const handleToggleSplit = useCallback(() => {
    setSplitEnabled((current) => {
      const next = !current;
      writeStorage("svior.desktop.split-enabled", next);
      return next;
    });
  }, []);

  // Global Cmd+K / Ctrl+K shortcut for Command Palette.
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
        event.preventDefault();
        setPaletteOpen((open) => !open);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, []);

  const commandItems = useMemo<CommandItem[]>(() => {
    const actions: CommandItem[] = [
      {
        id: "action:new-session",
        group: "快捷操作",
        label: "新建对话",
        hint: "创建新持久会话",
        keywords: "new chat session 新对话",
        onSelect: () => void handleCreateSession(),
      },
      {
        id: "action:toggle-theme",
        group: "快捷操作",
        label: "切换浅色 / 深色外观",
        hint: `当前：${resolvedTheme === "dark" ? "深色" : "浅色"}`,
        keywords: "theme dark light 主题 浅色 深色",
        onSelect: cycleTheme,
      },
      {
        id: "action:toggle-split",
        group: "快捷操作",
        label: splitEnabled ? "切换为专注单栏模式" : "切换为分屏检视模式",
        hint: "会话工作区布局",
        keywords: "split focus 分屏 专注 检视栏",
        onSelect: handleToggleSplit,
      },
      {
        id: "action:toggle-sidebar",
        group: "快捷操作",
        label: sidebarOpen ? "收起会话列表" : "展开会话列表",
        hint: "侧边会话栏",
        keywords: "sidebar drawer 侧栏 会话列表",
        onSelect: handleToggleSidebar,
      },
    ];

    const navItems: CommandItem[] = [
      {
        id: "nav:tasks",
        group: "页面导航",
        label: "全部任务与审批",
        hint: "#/tasks",
        keywords: "tasks approvals 任务 审批",
        onSelect: () => navigateTo("#/tasks"),
      },
      ...(Object.entries(SECONDARY_TITLES) as [SecondaryPageId, { title: string; subtitle: string }][]).map(
        ([pageId, meta]) => ({
          id: `nav:${pageId}`,
          group: "页面导航" as const,
          label: meta.title,
          hint: meta.subtitle,
          keywords: `${pageId} ${meta.title} ${meta.subtitle}`,
          onSelect: () => navigateTo(`#/page/${encodeURIComponent(pageId)}`),
        }),
      ),
    ];

    const sessionItems: CommandItem[] = orderedSessions.slice(0, 30).map((session) => ({
      id: `session:${session.id}`,
      group: "最近会话",
      label: session.title || "新对话",
      hint: session.id,
      keywords: `${session.title} ${session.id}`,
      onSelect: () => navigateTo(sessionRouteHash(session.id)),
    }));

    return [...actions, ...navItems, ...sessionItems];
  }, [
    cycleTheme,
    handleCreateSession,
    handleToggleSidebar,
    handleToggleSplit,
    navigateTo,
    orderedSessions,
    resolvedTheme,
    sidebarOpen,
    splitEnabled,
  ]);

  // Derived session-scoped lists
  const allApprovals = snapshot?.approvals ?? [];
  const activeView = workspace.activeView;
  const activeSessionTasks = useMemo(
    () => (activeView ? Object.values(activeView.tasks) : []),
    [activeView],
  );
  const activeSessionTaskIds = useMemo(
    () => new Set(activeSessionTasks.map((task) => String(task.id))),
    [activeSessionTasks],
  );
  const activeSessionApprovals = useMemo(() => {
    if (!activeSessionId) {
      return [];
    }
    return allApprovals.filter((approval) =>
      itemBelongsToSession(approval, activeSessionId, knownSessionIds, activeSessionTaskIds),
    );
  }, [allApprovals, activeSessionId, knownSessionIds, activeSessionTaskIds]);

  const activeSessionAutoDecisions = useMemo(() => {
    if (!activeSessionId) {
      return [];
    }
    return (snapshot?.events ?? [])
      .filter(
        (event) =>
          event.kind === "tool_decision" &&
          event.payload?.decision_source === "auto_rule" &&
          itemBelongsToSession(event, activeSessionId, knownSessionIds, activeSessionTaskIds),
      )
      .slice(0, 30);
  }, [snapshot?.events, activeSessionId, knownSessionIds, activeSessionTaskIds]);

  // Top bar metadata
  let topbarTitle = "新对话";
  let topbarSubtitle = "本地持久会话";
  if (route.kind === "tasks") {
    topbarTitle = "全部任务与审批";
    topbarSubtitle = "本地会话与外部通道任务";
  } else if (route.kind === "secondary") {
    topbarTitle = SECONDARY_TITLES[route.pageId].title;
    topbarSubtitle = SECONDARY_TITLES[route.pageId].subtitle;
  } else if (activeSessionId) {
    const runningReq = activeView?.requests.find((req) => ACTIVE_CHAT_STATES.has(req.state));
    topbarTitle = sessionsMap[activeSessionId]?.title || "新对话";
    topbarSubtitle = runningReq ? humanStateLabel(runningReq.state) : "本地持久会话";
  }

  const connectionLabel =
    connectionState === "connected"
      ? "已连接"
      : connectionState === "booting"
        ? "启动中…"
        : "后台不可达";

  const showSessionColumn = route.kind === "session" && sidebarOpen;
  const effectiveSplit = splitEnabled && !isCompactViewport;
  const inspectorCount = activeSessionApprovals.length + activeSessionTasks.length;

  return (
    <div className="desktop-shell">
      <a className="skip-link" href="#main-content">
        跳到主工作区
      </a>

      <IconRail
        route={route}
        approvalCount={allApprovals.length}
        connectionState={connectionState}
        onOpenSessions={() => {
          const fallbackId =
            activeSessionId ??
            readStorage<string | null>("svior.selected-session", null) ??
            orderedSessions[0]?.id;
          navigateTo(fallbackId ? sessionRouteHash(fallbackId) : "#/");
        }}
        onOpenTasks={() => {
          setMobileDrawerOpen(false);
          navigateTo("#/tasks");
        }}
        onOpenSecondary={(pageId) => {
          setMobileDrawerOpen(false);
          navigateTo(`#/page/${encodeURIComponent(pageId)}`);
        }}
      />

      {showSessionColumn || mobileDrawerOpen ? (
        <SessionListPanel
          sessions={orderedSessions}
          selectedSessionId={activeSessionId}
          isSessionRoute={route.kind === "session"}
          approvals={allApprovals}
          readTimes={readTimes}
          hasMore={Boolean(sessionCursor)}
          creating={creatingSession}
          loadingMore={loadingMoreSessions}
          error={sessionsError}
          connectionLabel={connectionLabel}
          mobileVisible={mobileDrawerOpen}
          onCreateSession={() => void handleCreateSession()}
          onSelectSession={(sessionId) => {
            setMobileDrawerOpen(false);
            navigateTo(sessionRouteHash(sessionId));
          }}
          onRenameSession={(sessionId) => setRenameTargetId(sessionId)}
          onLoadMore={() => void loadSessionsPage(true)}
          onCloseMobile={() => setMobileDrawerOpen(false)}
        />
      ) : null}

      <main id="main-content" className="main-area">
        <TopBar
          title={topbarTitle}
          subtitle={topbarSubtitle}
          canRename={route.kind === "session" && Boolean(activeSessionId)}
          showSidebarToggle={route.kind === "session"}
          sidebarOpen={isMobileViewport ? mobileDrawerOpen : sidebarOpen}
          showSplitToggle={route.kind === "session" && !isCompactViewport}
          splitEnabled={effectiveSplit}
          inspectorCount={inspectorCount}
          modelName={config?.llm?.model ?? ""}
          permissionMode={config?.governance?.mode ?? "auto"}
          themePreference={themePreference}
          resolvedTheme={resolvedTheme}
          onToggleSidebar={handleToggleSidebar}
          onRename={() => {
            if (activeSessionId) {
              setRenameTargetId(activeSessionId);
            }
          }}
          onToggleSplit={handleToggleSplit}
          onOpenPalette={() => setPaletteOpen(true)}
          onOpenGovernance={() => navigateTo("#/page/governance")}
          onCycleTheme={cycleTheme}
        />

        {route.kind === "session" && activeSessionId && activeView ? (
          <ConversationWorkspace
            sessionId={activeSessionId}
            loaded={activeView.loaded}
            loadError={activeView.error}
            messages={Object.values(activeView.messages)}
            requests={activeView.requests}
            tasks={activeSessionTasks}
            approvals={activeSessionApprovals}
            autoDecisions={activeSessionAutoDecisions}
            pendingMessages={activeView.pending}
            streamingText={workspace.activeStreamingText}
            hasOlderMessages={Boolean(activeView.messageCursor)}
            loadingOlder={activeView.loadingOlder}
            hasMoreTasks={Boolean(activeView.taskCursor)}
            draft={activeView.draft}
            sendingTask={activeView.sendingTask}
            splitEnabled={effectiveSplit}
            taskDetails={taskDetails}
            loadingTaskIds={loadingTaskIds}
            onChangeDraft={(next) => workspace.setDraft(activeSessionId, next)}
            onSendChat={(retry) => void workspace.submitChat(activeSessionId, retry)}
            onSendTask={() => void workspace.submitTask(activeSessionId)}
            onLoadOlder={() => void workspace.loadOlderMessages(activeSessionId)}
            onLoadMoreTasks={() => void workspace.loadMoreSessionTasks(activeSessionId)}
            onRetryLoad={() => void workspace.loadSessionView(activeSessionId)}
            onFallbackHome={() => navigateTo("#/")}
            onEnsureTaskDetails={(taskId) => void ensureTaskDetails(taskId)}
            onCancelTask={handleCancelTask}
            onTakeoverTask={handleTakeoverTask}
            onResolveApproval={(approvalId, allow) =>
              handleResolveApproval(approvalId, allow, activeSessionId)
            }
            onMarkRead={() => markSessionRead(activeSessionId)}
          />
        ) : null}

        {route.kind === "tasks" ? (
          <GlobalTasksView
            approvals={allApprovals}
            tasks={Object.values(globalTasks)}
            knownSessionIds={knownSessionIds}
            taskDetails={taskDetails}
            loadingTaskIds={loadingTaskIds}
            hasMoreTasks={Boolean(globalCursor)}
            loadingMore={loadingGlobalMore}
            onEnsureTaskDetails={(taskId) => void ensureTaskDetails(taskId)}
            onCancelTask={handleCancelTask}
            onTakeoverTask={handleTakeoverTask}
            onResolveApproval={(approvalId, allow) => handleResolveApproval(approvalId, allow)}
            onOpenSession={(sessionId) => navigateTo(sessionRouteHash(sessionId))}
            onLoadMore={() => void loadGlobalTasksPage(true)}
          />
        ) : null}

        {route.kind === "secondary" && route.pageId === "memory" ? (
          <MemoryView
            memories={snapshot?.memories ?? []}
            onRefresh={() => void loadSnapshot()}
            onNotice={showNotice}
          />
        ) : null}

        {route.kind === "secondary" && route.pageId === "settings" ? (
          <SettingsView
            config={config}
            feishuStatus={snapshot?.feishu_status}
            mcpStatus={snapshot?.mcp_status}
            nodesStatus={snapshot?.nodes_status}
            onSaveConfig={handleSaveConfig}
            onReloadMcp={async () => {
              try {
                const summary = await reloadMcp();
                await loadSnapshot();
                showNotice(
                  `MCP 已重新连接：${summary.connected_servers}/${summary.total_servers} 个服务，共 ${summary.total_tools} 个工具。`,
                );
              } catch (error) {
                showNotice((error as Error).message, true);
              }
            }}
            onForgetNode={async (nodeId: string) => {
              try {
                await forgetNode(nodeId);
                await loadSnapshot();
                showNotice(`已移除边缘节点 ${nodeId}。`);
              } catch (error) {
                showNotice((error as Error).message, true);
              }
            }}
            onGenerateNodePairing={async () => {
              const result = await generateNodePairing();
              await Promise.all([loadConfig(), loadSnapshot()]);
              showNotice("已生成新的客户端配对码（旧配对码已失效）。");
              return result;
            }}
          />
        ) : null}

        {route.kind === "secondary" && route.pageId === "identity" ? (
          <IdentityView
            snapshot={snapshot}
            onRefresh={() => void loadSnapshot()}
            onNotice={showNotice}
          />
        ) : null}

        {route.kind === "secondary" && route.pageId === "governance" ? (
          <GovernanceView
            config={config}
            onSaveConfig={handleSaveConfig}
            onNotice={showNotice}
          />
        ) : null}
      </main>

      <CommandPalette
        open={paletteOpen}
        items={commandItems}
        onClose={() => setPaletteOpen(false)}
      />

      <RenameDialog
        open={renameTargetId !== null}
        initialTitle={renameTargetId ? (sessionsMap[renameTargetId]?.title ?? "") : ""}
        busy={renameBusy}
        onClose={() => setRenameTargetId(null)}
        onSave={handleRenameSubmit}
      />

      <Toast message={toast} />
    </div>
  );
}
