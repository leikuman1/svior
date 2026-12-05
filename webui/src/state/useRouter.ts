import { useCallback, useEffect, useState } from "react";
import type { AppRoute, SettingsTabId } from "../types/api";

const SETTINGS_TABS = new Set<SettingsTabId>([
  "model",
  "mcp",
  "nodes",
  "feishu",
  "governance",
  "identity",
]);

export function parseHashRoute(hash: string): AppRoute {
  if (hash === "#/tasks") {
    return { kind: "tasks" };
  }
  if (hash === "#/memory" || hash === "#/page/memory") {
    return { kind: "memory" };
  }

  const settingsMatch = hash.match(/^#\/?settings(?:\/([^/?]+))?/);
  if (settingsMatch) {
    const rawTab = settingsMatch[1] ? decodeURIComponent(settingsMatch[1]) : "model";
    const tab = SETTINGS_TABS.has(rawTab as SettingsTabId) ? (rawTab as SettingsTabId) : "model";
    return { kind: "settings", tab };
  }

  // Legacy `#/page/<id>` route compatibility.
  const pageMatch = hash.match(/^#\/?page\/([^/?]+)/);
  if (pageMatch) {
    try {
      const decoded = decodeURIComponent(pageMatch[1]);
      if (decoded === "memory") {
        return { kind: "memory" };
      }
      if (decoded === "governance") {
        return { kind: "settings", tab: "governance" };
      }
      if (decoded === "identity") {
        return { kind: "settings", tab: "identity" };
      }
      if (decoded === "settings") {
        return { kind: "settings", tab: "model" };
      }
    } catch {
      // Fallback to default session route on malformed URI encoding.
    }
  }

  const sessionMatch = hash.match(/^#\/?session\/([^/?]+)/);
  if (sessionMatch) {
    try {
      return { kind: "session", sessionId: decodeURIComponent(sessionMatch[1]) };
    } catch {
      return { kind: "session", sessionId: null };
    }
  }

  return { kind: "session", sessionId: null };
}

export function sessionRouteHash(sessionId: string): string {
  return `#/session/${encodeURIComponent(sessionId)}`;
}

export function settingsRouteHash(tab: SettingsTabId = "model"): string {
  return `#/settings/${encodeURIComponent(tab)}`;
}

export function useRouter(): {
  route: AppRoute;
  navigateTo: (hash: string) => void;
  replaceHash: (hash: string) => void;
} {
  const [route, setRoute] = useState<AppRoute>(() => parseHashRoute(window.location.hash));

  useEffect(() => {
    const onHashChange = () => setRoute(parseHashRoute(window.location.hash));
    window.addEventListener("hashchange", onHashChange);
    return () => window.removeEventListener("hashchange", onHashChange);
  }, []);

  const navigateTo = useCallback((hash: string) => {
    if (window.location.hash === hash) {
      setRoute(parseHashRoute(hash));
      return;
    }
    window.location.hash = hash;
  }, []);

  const replaceHash = useCallback((hash: string) => {
    window.history.replaceState(null, "", hash);
    setRoute(parseHashRoute(hash));
  }, []);

  return { route, navigateTo, replaceHash };
}
