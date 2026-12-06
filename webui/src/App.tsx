import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useRouter, sessionRouteHash, settingsRouteHash } from "./state/useRouter";
import { useMediaQuery } from "./state/useMediaQuery";
import { useTheme } from "./state/useTheme";
import { useToast } from "./state/useToast";
import { useAppBootstrap } from "./state/useAppBootstrap";
import { useSessionList } from "./state/useSessionList";
import { useSessionWorkspace } from "./state/useSessionWorkspace";
import { useEventSync } from "./state/useEventSync";
import { ACTIVE_CHAT_STATES, humanStateLabel } from "./utils/format";
import { itemBelongsToSession } from "./utils/sessionMatching";
import { readStorage, writeStorage } from "./utils/storage";
import { CommandPalette, type CommandItem } from "./components/CommandPalette";
import { RenameDialog } from "./components/RenameDialog";
import { Toast } from "./components/Toast";
import { Sidebar } from "./features/shell/Sidebar";
import { TopBar } from "./features/shell/TopBar";
import { ConversationWorkspace } from "./features/workspace/ConversationWorkspace";
import type { InspectorTab } from "./features/workspace/SplitInspector";
import { GlobalTasksView } from "./features/secondary/GlobalTasksView";
import { MemoryView } from "./features/secondary/MemoryView";
import { SettingsShell } from "./features/settings/SettingsShell";

export function App() {
  const { route, navigateTo, replaceHash } = useRouter();
  const { preference: themePreference, resolved: resolvedTheme, cycleTheme } = useTheme();
  const { toast, showNotice } = useToast();

  const isCompactViewport = useMediaQuery("(max-width: 1024px)");
  const isMobileViewport = useMediaQuery("(max-width: 767px)");
  const [sidebarOpen, setSidebarOpen] = useState<boolean>(() =>
    readStorage("svior.desktop.sidebar-open", true),
  );
  const [mobileDrawerOpen, setMobileDrawerOpen] = useState(false);
  const [splitEnabled, setSplitEnabled] = useState<boolean>(() =>
    readStorage("svior.desktop.split-enabled", true),
  );
  const [inspectorTab, setInspectorTab] = useState<InspectorTab>("context");
  const [renameTargetId, setRenameTargetId] = useState<string | null>(null);
  const [renameBusy, setRenameBusy] = useState(false);
  const [paletteOpen, setPaletteOpen] = useState(false);

  const activeSessionId = route.kind === "session" ? route.sessionId : null;
  const activeSessionRef = useRef(activeSessionId);
  activeSessionRef.current = activeSessionId;
  const loadSessionViewRef = useRef<(sid: string) => Promise<void>>(async () => {});

  const handleRefreshActiveSession = useCallback(() => {
    if (activeSessionRef.current) {
      void loadSessionViewRef.current(activeSessionRef.current);
    }
  }, []);

  const appData = useAppBootstrap({
    onNotice: showNotice,
    onRefreshActiveSession: handleRefreshActiveSession,
  });

  const sessionList = useSessionList({
    onNotice: showNotice,
    onSessionCreated: (createdId) => {
      setMobileDrawerOpen(false);
      navigateTo(sessionRouteHash(createdId));
    },
  });

  const handleRefreshSessions = useCallback(() => {
    void sessionList.loadSessionsPage(false);
  }, [sessionList.loadSessionsPage]);

  const handleEnsureTaskDetails = useCallback(
    (taskId: string) => {
      void appData.ensureTaskDetails(taskId);
    },
    [appData.ensureTaskDetails],
  );

  const workspace = useSessionWorkspace({
    activeSessionId,
    onNotice: showNotice,
    onRefreshSessions: handleRefreshSessions,
    onEnsureTaskDetails: handleEnsureTaskDetails,
  });
  loadSessionViewRef.current = workspace.loadSessionView;

  useEventSync({
    route,
    activeSessionId,
    sessionsRef: sessionList.sessionsRef,
    loadSnapshot: appData.loadSnapshot,
    loadConfig: appData.loadConfig,
    loadSessionsPage: sessionList.loadSessionsPage,
    loadSessionView: workspace.loadSessionView,
    loadGlobalTasksPage: appData.loadGlobalTasksPage,
  });

  useEffect(() => {
    if (!isMobileViewport) {
      setMobileDrawerOpen(false);
    }
  }, [isMobileViewport]);

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape" && mobileDrawerOpen) {
        setMobileDrawerOpen(false);
      }
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
        event.preventDefault();
        setPaletteOpen((open) => !open);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [mobileDrawerOpen]);

  // Select default session when visiting root `#/`.
  // Optimistically jump straight to last-selected session on frame 1 so session
  // messages/requests/tasks fetch in parallel with `/api/sessions` (no serial waterfall).
  useEffect(() => {
    if (route.kind !== "session" || route.sessionId !== null) {
      return;
    }
    const storedLast = readStorage<string | null>("svior.selected-session", null);
    if (storedLast && /^[A-Za-z0-9_-]{1,80}$/.test(storedLast)) {
      replaceHash(sessionRouteHash(storedLast));
      return;
    }
    if (!sessionList.sessionsLoaded) {
      return;
    }
    if (sessionList.orderedSessions.length > 0) {
      replaceHash(sessionRouteHash(sessionList.orderedSessions[0].id));
      return;
    }
    void sessionList.handleCreateSession();
  }, [
    route,
    sessionList.sessionsLoaded,
    sessionList.orderedSessions,
    sessionList.handleCreateSession,
    replaceHash,
  ]);

  // Graceful fallback if an optimistically restored stored session no longer exists.
  useEffect(() => {
    if (
      route.kind !== "session" ||
      !route.sessionId ||
      !sessionList.sessionsLoaded ||
      sessionList.sessionsMap[route.sessionId]
    ) {
      return;
    }
    const loadErr = workspace.activeView?.error ?? "";
    if (!loadErr.includes("会话不存在") && !loadErr.includes("404")) {
      return;
    }
    const fallback = sessionList.orderedSessions[0];
    if (fallback && fallback.id !== route.sessionId) {
      replaceHash(sessionRouteHash(fallback.id));
    }
  }, [
    route,
    sessionList.sessionsLoaded,
    sessionList.sessionsMap,
    sessionList.orderedSessions,
    workspace.activeView?.error,
    replaceHash,
  ]);

  useEffect(() => {
    if (route.kind !== "session" || !route.sessionId) {
      return;
    }
    writeStorage("svior.selected-session", route.sessionId);
    sessionList.markSessionRead(route.sessionId);
    sessionList.ensureSessionLoaded(route.sessionId);
  }, [route, sessionList.markSessionRead, sessionList.ensureSessionLoaded]);

  useEffect(() => {
    if (route.kind === "tasks") {
      void appData.loadGlobalTasksPage(false);
    }
  }, [route.kind, appData.loadGlobalTasksPage]);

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

  const handleOpenContextInspector = useCallback(() => {
    setInspectorTab("context");
    if (isCompactViewport) {
      showNotice("窄屏下分屏检视栏已自动收起，拉宽窗口即可查看完整上下文窗口详情。");
      return;
    }
    setSplitEnabled(true);
    writeStorage("svior.desktop.split-enabled", true);
  }, [isCompactViewport, showNotice]);

  const handleRenameSubmit = useCallback(
    async (nextTitle: string) => {
      if (!renameTargetId) {
        return;
      }
      setRenameBusy(true);
      try {
        await sessionList.handleRenameSession(renameTargetId, nextTitle);
        setRenameTargetId(null);
      } catch (error) {
        showNotice((error as Error).message, true);
      } finally {
        setRenameBusy(false);
      }
    },
    [renameTargetId, sessionList.handleRenameSession, showNotice],
  );

  const commandItems = useMemo<CommandItem[]>(() => {
    return [
      {
        id: "action:new-session",
        group: "快捷操作",
        label: "新建对话",
        hint: "创建新持久会话",
        keywords: "new chat session 新对话",
        onSelect: () => void sessionList.handleCreateSession(),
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
        label: splitEnabled ? "隐藏右侧检视栏" : "展开右侧检视栏",
        hint: "会话工作区布局",
        keywords: "split focus 分屏 专注 检视栏",
        onSelect: handleToggleSplit,
      },
      {
        id: "action:toggle-sidebar",
        group: "快捷操作",
        label: sidebarOpen ? "收起侧边栏" : "展开侧边栏",
        hint: "主导航与会话栏",
        keywords: "sidebar drawer 侧栏 会话列表",
        onSelect: handleToggleSidebar,
      },
      {
        id: "nav:tasks",
        group: "页面导航",
        label: "任务与审批",
        hint: "#/tasks",
        keywords: "tasks approvals 任务 审批",
        onSelect: () => navigateTo("#/tasks"),
      },
      {
        id: "nav:memory",
        group: "页面导航",
        label: "记忆管理",
        hint: "#/memory",
        keywords: "memory 记忆 偏好",
        onSelect: () => navigateTo("#/memory"),
      },
      {
        id: "nav:settings-model",
        group: "页面导航",
        label: "设置 · 模型与向量",
        hint: "#/settings/model",
        keywords: "settings model llm embedding 设置 模型",
        onSelect: () => navigateTo(settingsRouteHash("model")),
      },
      {
        id: "nav:settings-mcp",
        group: "页面导航",
        label: "设置 · MCP 工具",
        hint: "#/settings/mcp",
        keywords: "settings mcp tools 工具",
        onSelect: () => navigateTo(settingsRouteHash("mcp")),
      },
      {
        id: "nav:settings-nodes",
        group: "页面导航",
        label: "设置 · 本机设备",
        hint: "#/settings/nodes",
        keywords: "settings nodes desktop windows 本机 设备 配对",
        onSelect: () => navigateTo(settingsRouteHash("nodes")),
      },
      {
        id: "nav:settings-governance",
        group: "页面导航",
        label: "设置 · 权限与安全",
        hint: "#/settings/governance",
        keywords: "settings governance ask auto 权限 安全",
        onSelect: () => navigateTo(settingsRouteHash("governance")),
      },
      ...sessionList.orderedSessions.slice(0, 30).map((session) => ({
        id: `session:${session.id}`,
        group: "最近会话" as const,
        label: session.title || "新对话",
        hint: session.id,
        keywords: `${session.title} ${session.id}`,
        onSelect: () => navigateTo(sessionRouteHash(session.id)),
      })),
    ];
  }, [
    cycleTheme,
    handleToggleSidebar,
    handleToggleSplit,
    navigateTo,
    resolvedTheme,
    sessionList.handleCreateSession,
    sessionList.orderedSessions,
    sidebarOpen,
    splitEnabled,
  ]);

  const allApprovals = appData.snapshot?.approvals ?? [];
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
      itemBelongsToSession(approval, activeSessionId, sessionList.knownSessionIds, activeSessionTaskIds),
    );
  }, [allApprovals, activeSessionId, sessionList.knownSessionIds, activeSessionTaskIds]);

  const activeSessionAutoDecisions = useMemo(() => {
    if (!activeSessionId) {
      return [];
    }
    return (appData.snapshot?.events ?? [])
      .filter(
        (event) =>
          event.kind === "tool_decision" &&
          event.payload?.decision_source === "auto_rule" &&
          itemBelongsToSession(event, activeSessionId, sessionList.knownSessionIds, activeSessionTaskIds),
      )
      .slice(0, 30);
  }, [appData.snapshot?.events, activeSessionId, sessionList.knownSessionIds, activeSessionTaskIds]);

  let topbarTitle = "新对话";
  let topbarSubtitle = "持久会话";
  if (route.kind === "tasks") {
    topbarTitle = "任务与审批";
    topbarSubtitle = "本地会话与外部通道任务";
  } else if (route.kind === "memory") {
    topbarTitle = "记忆";
    topbarSubtitle = "常驻偏好与语义召回管理";
  } else if (route.kind === "settings") {
    topbarTitle = "设置";
    topbarSubtitle = "模型、工具、设备与权限偏好";
  } else if (activeSessionId) {
    const runningReq = activeView?.requests.find((req) => ACTIVE_CHAT_STATES.has(req.state));
    topbarTitle = sessionList.sessionsMap[activeSessionId]?.title || "新对话";
    topbarSubtitle = runningReq ? humanStateLabel(runningReq.state) : "持久会话";
  }

  const effectiveSplit = splitEnabled && !isCompactViewport;
  const inspectorCount = activeSessionApprovals.length + activeSessionTasks.length;

  return (
    <div className="desktop-shell">
      <a className="skip-link" href="#main-content">
        跳到主工作区
      </a>

      {sidebarOpen || mobileDrawerOpen ? (
        <Sidebar
          route={route}
          sessions={sessionList.orderedSessions}
          selectedSessionId={activeSessionId}
          approvals={allApprovals}
          readTimes={sessionList.readTimes}
          hasMore={Boolean(sessionList.sessionCursor)}
          creating={sessionList.creatingSession}
          loadingMore={sessionList.loadingMoreSessions}
          error={sessionList.sessionsError}
          connectionState={appData.connectionState}
          mobileVisible={mobileDrawerOpen}
          onCreateSession={() => void sessionList.handleCreateSession()}
          onSelectSession={(sessionId) => {
            setMobileDrawerOpen(false);
            navigateTo(sessionRouteHash(sessionId));
          }}
          onRenameSession={(sessionId) => setRenameTargetId(sessionId)}
          onLoadMore={() => void sessionList.loadSessionsPage(true)}
          onOpenTasks={() => {
            setMobileDrawerOpen(false);
            navigateTo("#/tasks");
          }}
          onOpenMemory={() => {
            setMobileDrawerOpen(false);
            navigateTo("#/memory");
          }}
          onOpenSettings={() => {
            setMobileDrawerOpen(false);
            navigateTo(settingsRouteHash("model"));
          }}
          onCloseMobile={() => setMobileDrawerOpen(false)}
        />
      ) : null}

      <main id="main-content" className="main-area">
        <TopBar
          title={topbarTitle}
          subtitle={topbarSubtitle}
          activeSessionId={route.kind === "session" ? activeSessionId : null}
          canRename={route.kind === "session" && Boolean(activeSessionId)}
          showSidebarToggle
          sidebarOpen={isMobileViewport ? mobileDrawerOpen : sidebarOpen}
          showSplitToggle={route.kind === "session" && !isCompactViewport}
          splitEnabled={effectiveSplit}
          inspectorCount={inspectorCount}
          modelName={appData.config?.llm?.model ?? ""}
          permissionMode={appData.config?.governance?.mode ?? "auto"}
          themePreference={themePreference}
          resolvedTheme={resolvedTheme}
          onToggleSidebar={handleToggleSidebar}
          onRename={() => {
            if (activeSessionId) {
              setRenameTargetId(activeSessionId);
            }
          }}
          onToggleSplit={handleToggleSplit}
          onOpenContextInspector={handleOpenContextInspector}
          onOpenPalette={() => setPaletteOpen(true)}
          onOpenGovernance={() => navigateTo(settingsRouteHash("governance"))}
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
            hasOlderMessages={Boolean(activeView.messageCursor)}
            loadingOlder={activeView.loadingOlder}
            hasMoreTasks={Boolean(activeView.taskCursor)}
            draft={activeView.draft}
            sendingTask={activeView.sendingTask}
            splitEnabled={effectiveSplit}
            inspectorTab={inspectorTab}
            onSelectInspectorTab={setInspectorTab}
            taskDetails={appData.taskDetails}
            loadingTaskIds={appData.loadingTaskIds}
            onChangeDraft={(next) => workspace.setDraft(activeSessionId, next)}
            onSendChat={(retry) => void workspace.submitChat(activeSessionId, retry)}
            onSendTask={() => void workspace.submitTask(activeSessionId)}
            onLoadOlder={() => void workspace.loadOlderMessages(activeSessionId)}
            onLoadMoreTasks={() => void workspace.loadMoreSessionTasks(activeSessionId)}
            onRetryLoad={() => void workspace.loadSessionView(activeSessionId)}
            onFallbackHome={() => navigateTo("#/")}
            onEnsureTaskDetails={handleEnsureTaskDetails}
            onCancelTask={appData.handleCancelTask}
            onTakeoverTask={appData.handleTakeoverTask}
            onResolveApproval={(approvalId, allow) =>
              appData.handleResolveApproval(approvalId, allow, activeSessionId)
            }
            onMarkRead={() => sessionList.markSessionRead(activeSessionId)}
          />
        ) : null}

        {route.kind === "tasks" ? (
          <GlobalTasksView
            approvals={allApprovals}
            tasks={Object.values(appData.globalTasks)}
            knownSessionIds={sessionList.knownSessionIds}
            taskDetails={appData.taskDetails}
            loadingTaskIds={appData.loadingTaskIds}
            hasMoreTasks={Boolean(appData.globalCursor)}
            loadingMore={appData.loadingGlobalMore}
            onEnsureTaskDetails={handleEnsureTaskDetails}
            onCancelTask={appData.handleCancelTask}
            onTakeoverTask={appData.handleTakeoverTask}
            onResolveApproval={(approvalId, allow) =>
              appData.handleResolveApproval(approvalId, allow)
            }
            onOpenSession={(sessionId) => navigateTo(sessionRouteHash(sessionId))}
            onLoadMore={() => void appData.loadGlobalTasksPage(true)}
          />
        ) : null}

        {route.kind === "memory" ? (
          <MemoryView
            memories={appData.snapshot?.memories ?? []}
            onRefresh={() => void appData.loadSnapshot()}
            onNotice={showNotice}
          />
        ) : null}

        {route.kind === "settings" ? (
          <SettingsShell
            activeTab={route.tab}
            config={appData.config}
            snapshot={appData.snapshot}
            feishuStatus={appData.snapshot?.feishu_status}
            mcpStatus={appData.snapshot?.mcp_status}
            nodesStatus={appData.snapshot?.nodes_status}
            onSelectTab={(tab) => navigateTo(settingsRouteHash(tab))}
            onSaveConfig={appData.handleSaveConfig}
            onReloadMcp={appData.handleReloadMcp}
            onForgetNode={appData.handleForgetNode}
            onGenerateNodePairing={appData.handleGenerateNodePairing}
            onRefreshSnapshot={() => void appData.loadSnapshot()}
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
        initialTitle={
          renameTargetId ? (sessionList.sessionsMap[renameTargetId]?.title ?? "") : ""
        }
        busy={renameBusy}
        onClose={() => setRenameTargetId(null)}
        onSave={handleRenameSubmit}
      />

      <Toast message={toast} />
    </div>
  );
}
