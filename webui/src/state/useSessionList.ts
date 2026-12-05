import { useCallback, useMemo, useRef, useState } from "react";
import type { SessionRecord } from "../types/api";
import { createSession, getSession, listSessions, renameSession } from "../api/endpoints";
import { toEpochMs } from "../utils/format";
import { readStorage, writeStorage } from "../utils/storage";

export function useSessionList(options: {
  onNotice: (text: string, isError?: boolean) => void;
  onSessionCreated: (sessionId: string) => void;
}) {
  const { onNotice, onSessionCreated } = options;

  const [sessionsMap, setSessionsMap] = useState<Record<string, SessionRecord>>({});
  const [sessionCursor, setSessionCursor] = useState<string | null>(null);
  const [sessionsLoaded, setSessionsLoaded] = useState(false);
  const [sessionsError, setSessionsError] = useState("");
  const [creatingSession, setCreatingSession] = useState(false);
  const [loadingMoreSessions, setLoadingMoreSessions] = useState(false);
  const [readTimes, setReadTimes] = useState<Record<string, number>>(() =>
    readStorage<Record<string, number>>("svior.read-times", {}),
  );

  const sessionsRef = useRef(sessionsMap);
  sessionsRef.current = sessionsMap;
  const cursorRef = useRef(sessionCursor);
  cursorRef.current = sessionCursor;
  const loadedRef = useRef(sessionsLoaded);
  loadedRef.current = sessionsLoaded;
  const busyRef = useRef(false);
  const onNoticeRef = useRef(onNotice);
  onNoticeRef.current = onNotice;
  const onCreatedRef = useRef(onSessionCreated);
  onCreatedRef.current = onSessionCreated;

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
    if (busyRef.current) {
      return;
    }
    busyRef.current = true;
    if (more) {
      setLoadingMoreSessions(true);
    }
    try {
      const cursor = more && cursorRef.current ? cursorRef.current : "";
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
      if (more || !loadedRef.current) {
        setSessionCursor(page.next_cursor ? String(page.next_cursor) : null);
      }
      setSessionsLoaded(true);
      setSessionsError("");
    } catch (error) {
      setSessionsError(`会话列表暂不可用：${(error as Error).message}`);
    } finally {
      busyRef.current = false;
      if (more) {
        setLoadingMoreSessions(false);
      }
    }
  }, []);

  const ensureSessionLoaded = useCallback((sessionId: string) => {
    if (sessionsRef.current[sessionId]) {
      return;
    }
    void getSession(sessionId)
      .then((session) => {
        if (session.id) {
          setSessionsMap((prev) => ({ ...prev, [session.id]: session }));
        }
      })
      .catch(() => {
        // Message load handles missing session errors cleanly.
      });
  }, []);

  const handleCreateSession = useCallback(async () => {
    if (creatingSession) {
      return;
    }
    setCreatingSession(true);
    try {
      const created = await createSession();
      setSessionsMap((prev) => ({ ...prev, [created.id]: created }));
      onCreatedRef.current(created.id);
    } catch (error) {
      onNoticeRef.current((error as Error).message, true);
    } finally {
      setCreatingSession(false);
    }
  }, [creatingSession]);

  const handleRenameSession = useCallback(async (sessionId: string, nextTitle: string) => {
    const updated = await renameSession(sessionId, nextTitle);
    setSessionsMap((prev) => ({
      ...prev,
      [sessionId]: {
        ...(prev[sessionId] ?? updated),
        ...updated,
        id: sessionId,
        title: updated.title ?? nextTitle,
      },
    }));
  }, []);

  return {
    sessionsMap,
    sessionsRef,
    orderedSessions,
    knownSessionIds,
    sessionCursor,
    sessionsLoaded,
    sessionsError,
    creatingSession,
    loadingMoreSessions,
    readTimes,
    loadSessionsPage,
    ensureSessionLoaded,
    handleCreateSession,
    handleRenameSession,
    markSessionRead,
  };
}
