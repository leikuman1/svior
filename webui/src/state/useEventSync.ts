/** Real-time /api/events WebSocket dispatcher + resilient polling fallback.
 *
 * Routes high-frequency `llm_delta` frames straight into the external
 * `streamStore` (rAF-batched) so App never re-renders on incoming tokens.
 */

import { useEffect, useRef } from "react";
import type { MutableRefObject } from "react";
import type { AppRoute, BusEventRecord, SessionRecord, StreamDeltaPayload } from "../types/api";
import { connectEventStream } from "../api/events";
import { resolveWebSessionId } from "../utils/sessionMatching";
import { cacheMetricsStore } from "./cacheMetricsStore";
import { streamStore } from "./streamStore";

export function useEventSync(options: {
  route: AppRoute;
  activeSessionId: string | null;
  sessionsRef: MutableRefObject<Record<string, SessionRecord>>;
  loadSnapshot: () => Promise<void>;
  loadConfig: () => Promise<void>;
  loadSessionsPage: (more?: boolean) => Promise<void>;
  loadSessionView: (sessionId: string) => Promise<void>;
  loadGlobalTasksPage: (more?: boolean) => Promise<void>;
}) {
  const {
    route,
    activeSessionId,
    sessionsRef,
    loadSnapshot,
    loadConfig,
    loadSessionsPage,
    loadSessionView,
    loadGlobalTasksPage,
  } = options;

  const routeRef = useRef(route);
  routeRef.current = route;
  const activeSessionRef = useRef(activeSessionId);
  activeSessionRef.current = activeSessionId;

  // Initial bootstrap + fallback polling + tab-visibility refresh.
  useEffect(() => {
    void loadSnapshot();
    void loadConfig();
    void loadSessionsPage(false);

    const refreshCurrent = () => {
      void loadSnapshot();
      void loadSessionsPage(false);
      if (routeRef.current.kind === "session" && activeSessionRef.current) {
        void loadSessionView(activeSessionRef.current);
      } else if (routeRef.current.kind === "tasks") {
        void loadGlobalTasksPage(false);
      }
    };

    const interval = window.setInterval(() => {
      if (!document.hidden) {
        refreshCurrent();
      }
    }, 15000);

    const onVisibilityChange = () => {
      if (!document.hidden) {
        refreshCurrent();
      }
    };
    document.addEventListener("visibilitychange", onVisibilityChange);

    return () => {
      window.clearInterval(interval);
      document.removeEventListener("visibilitychange", onVisibilityChange);
    };
  }, [loadConfig, loadGlobalTasksPage, loadSessionsPage, loadSessionView, loadSnapshot]);

  // WebSocket event stream: zero-rerender delta dispatch + debounced state wakeups.
  useEffect(() => {
    let wakeTimer: number | null = null;
    let pendingFullWakeup = false;

    const scheduleWakeup = (full: boolean) => {
      if (full) {
        pendingFullWakeup = true;
      }
      if (wakeTimer !== null) {
        window.clearTimeout(wakeTimer);
      }
      wakeTimer = window.setTimeout(() => {
        const runFull = pendingFullWakeup;
        pendingFullWakeup = false;
        wakeTimer = null;
        void loadSessionsPage(false);
        if (!runFull) {
          return;
        }
        void loadSnapshot();
        if (routeRef.current.kind === "session" && activeSessionRef.current) {
          void loadSessionView(activeSessionRef.current);
        } else if (routeRef.current.kind === "tasks") {
          void loadGlobalTasksPage(false);
        }
      }, 180);
    };

    const disconnect = connectEventStream((event: BusEventRecord) => {
      const targetSessionId = resolveWebSessionId(
        event,
        new Set(Object.keys(sessionsRef.current)),
      );

      if (event.kind === "llm_delta") {
        const payload = (event.payload ?? {}) as unknown as StreamDeltaPayload;
        if (targetSessionId) {
          streamStore.appendDelta(targetSessionId, payload);
        }
        return;
      }
      if (event.kind === "tool_call" && targetSessionId) {
        streamStore.recordToolCall(
          targetSessionId,
          (event.payload ?? {}) as Record<string, unknown>,
        );
      } else if (event.kind === "tool_result" && targetSessionId) {
        streamStore.recordToolResult(
          targetSessionId,
          (event.payload ?? {}) as Record<string, unknown>,
        );
      } else if (event.kind === "llm_result" && targetSessionId) {
        streamStore.pauseReasoning(targetSessionId);
        cacheMetricsStore.recordLlmResult(
          targetSessionId,
          (event.payload ?? {}) as Record<string, unknown>,
        );
      } else if (event.kind === "message_out" && targetSessionId) {
        streamStore.clearSession(targetSessionId);
      }
      if (event.kind === "config_updated") {
        void loadConfig();
      }
      const isSessionScopedEvent =
        event.kind === "message_in" ||
        event.kind === "message_out" ||
        event.kind === "llm_result" ||
        event.kind === "tool_call" ||
        event.kind === "tool_result";
      const affectsOtherSessionOnly =
        isSessionScopedEvent &&
        targetSessionId !== null &&
        targetSessionId !== activeSessionRef.current;
      scheduleWakeup(!affectsOtherSessionOnly);
    });

    return () => {
      if (wakeTimer !== null) {
        window.clearTimeout(wakeTimer);
      }
      disconnect();
    };
  }, [loadConfig, loadGlobalTasksPage, loadSessionsPage, loadSessionView, loadSnapshot, sessionsRef]);
}
