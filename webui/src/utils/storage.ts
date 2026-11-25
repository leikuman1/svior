/** Safe localStorage persistence helpers for drafts, theme, and layout preferences. */

import type { PendingOutgoingMessage, SessionDraft } from "../types/api";

export function readStorage<T>(key: string, fallback: T): T {
  try {
    const raw = window.localStorage.getItem(key);
    if (raw === null) {
      return fallback;
    }
    const parsed = JSON.parse(raw) as T | null;
    return parsed ?? fallback;
  } catch {
    return fallback;
  }
}

export function writeStorage(key: string, value: unknown): void {
  try {
    window.localStorage.setItem(key, JSON.stringify(value));
  } catch {
    // Keep state in memory when browser storage is unavailable.
  }
}

export const EMPTY_DRAFT: SessionDraft = {
  text: "",
  title: "",
  acceptance: "",
  mode: "chat",
  taskGoal: "",
};

export function loadSessionDraft(sessionId: string): SessionDraft {
  return {
    ...EMPTY_DRAFT,
    ...readStorage<Partial<SessionDraft>>(`svior.draft.${sessionId}`, EMPTY_DRAFT),
  };
}

export function saveSessionDraft(sessionId: string, draft: SessionDraft): void {
  writeStorage(`svior.draft.${sessionId}`, draft);
}

export function loadPendingMessages(sessionId: string): PendingOutgoingMessage[] {
  return readStorage<PendingOutgoingMessage[]>(`svior.pending.${sessionId}`, []);
}

export function savePendingMessages(sessionId: string, items: PendingOutgoingMessage[]): void {
  const normalized = items.map((item) => {
    if (item.status !== "sending") {
      return item;
    }
    return {
      ...item,
      status: "failed" as const,
      error: "连接已中断，可安全重试原请求。",
    };
  });
  writeStorage(`svior.pending.${sessionId}`, normalized);
}
