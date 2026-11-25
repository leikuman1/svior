import { useCallback, useEffect, useState } from "react";
import type { AppRoute, SecondaryPageId } from "../types/api";

const SECONDARY_PAGES = new Set<SecondaryPageId>([
  "memory",
  "settings",
  "identity",
  "exploration",
  "governance",
]);

export function parseHashRoute(hash: string): AppRoute {
  if (hash === "#/tasks") {
    return { kind: "tasks" };
  }
  const pageMatch = hash.match(/^#\/?page\/([^/?]+)/);
  if (pageMatch) {
    try {
      const decoded = decodeURIComponent(pageMatch[1]) as SecondaryPageId;
      if (SECONDARY_PAGES.has(decoded)) {
        return { kind: "secondary", pageId: decoded };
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
