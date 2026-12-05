import type { PermissionMode } from "../../types/api";
import type { ResolvedTheme, ThemePreference } from "../../state/useTheme";
import { CacheHitPill } from "../../components/CacheHitPill";
import {
  MoonIcon,
  PencilIcon,
  SearchIcon,
  SidebarIcon,
  SplitPaneIcon,
  SunIcon,
} from "../../components/Icons";

const MODE_LABELS: Record<PermissionMode, string> = {
  ask: "Ask",
  auto: "Auto",
  full_auto: "Full Auto",
};

interface TopBarProps {
  title: string;
  subtitle: string;
  activeSessionId: string | null;
  canRename: boolean;
  showSidebarToggle: boolean;
  sidebarOpen: boolean;
  showSplitToggle: boolean;
  splitEnabled: boolean;
  inspectorCount: number;
  modelName: string;
  permissionMode: PermissionMode | undefined;
  themePreference: ThemePreference;
  resolvedTheme: ResolvedTheme;
  onToggleSidebar: () => void;
  onRename: () => void;
  onToggleSplit: () => void;
  onOpenContextInspector: () => void;
  onOpenPalette: () => void;
  onOpenGovernance: () => void;
  onCycleTheme: () => void;
}

export function TopBar({
  title,
  subtitle,
  activeSessionId,
  canRename,
  showSidebarToggle,
  sidebarOpen,
  showSplitToggle,
  splitEnabled,
  inspectorCount,
  modelName,
  permissionMode,
  themePreference,
  resolvedTheme,
  onToggleSidebar,
  onRename,
  onToggleSplit,
  onOpenContextInspector,
  onOpenPalette,
  onOpenGovernance,
  onCycleTheme,
}: TopBarProps) {
  const themeLabel =
    themePreference === "system"
      ? `外观：跟随系统（当前${resolvedTheme === "dark" ? "深色" : "浅色"}）`
      : themePreference === "dark"
        ? "外观：深色"
        : "外观：浅色";

  return (
    <header className="topbar">
      <div className="topbar-left">
        {showSidebarToggle ? (
          <button
            type="button"
            className="icon-btn"
            aria-label={sidebarOpen ? "收起会话列表" : "展开会话列表"}
            aria-pressed={sidebarOpen}
            title={sidebarOpen ? "收起会话列表" : "展开会话列表"}
            onClick={onToggleSidebar}
          >
            <SidebarIcon />
          </button>
        ) : null}

        <div className="topbar-title-group">
          <h1 className="topbar-title">{title}</h1>
          {subtitle ? <span className="topbar-subtitle">{subtitle}</span> : null}
        </div>

        {canRename ? (
          <button
            type="button"
            className="icon-btn"
            aria-label="重命名当前会话"
            title="重命名当前会话"
            onClick={onRename}
          >
            <PencilIcon size={14} />
          </button>
        ) : null}
      </div>

      <div className="topbar-right">
        <button
          type="button"
          className="btn btn-sm palette-trigger"
          aria-label="打开命令面板"
          aria-keyshortcuts="Control+K Meta+K"
          title="打开命令面板 (Ctrl+K)"
          onClick={onOpenPalette}
        >
          <SearchIcon size={13} />
          <span>命令</span>
          <kbd className="kbd-chip">⌘K</kbd>
        </button>

        {activeSessionId ? (
          <CacheHitPill
            sessionId={activeSessionId}
            onOpenContextInspector={onOpenContextInspector}
          />
        ) : null}

        {modelName ? (
          <span className="topbar-meta-chip" title="当前主模型">
            {modelName}
          </span>
        ) : null}

        {permissionMode ? (
          <button
            type="button"
            className="topbar-meta-chip topbar-meta-btn"
            title="点击切换权限模式"
            onClick={onOpenGovernance}
          >
            权限 · {MODE_LABELS[permissionMode] ?? permissionMode}
          </button>
        ) : null}

        {showSplitToggle ? (
          <button
            type="button"
            className={`btn btn-sm${splitEnabled ? " btn-primary" : ""}`}
            aria-pressed={splitEnabled}
            title={splitEnabled ? "切换为单栏专注模式" : "切换为分屏检视模式"}
            onClick={onToggleSplit}
          >
            <SplitPaneIcon size={14} />
            <span>{splitEnabled ? "分屏" : "专注"}</span>
            {!splitEnabled && inspectorCount > 0 ? <span>({inspectorCount})</span> : null}
          </button>
        ) : null}

        <button
          type="button"
          className="icon-btn"
          aria-label={themeLabel}
          title={themeLabel}
          onClick={onCycleTheme}
        >
          {resolvedTheme === "dark" ? <MoonIcon /> : <SunIcon />}
        </button>
      </div>
    </header>
  );
}
