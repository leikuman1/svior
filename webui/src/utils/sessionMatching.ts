/** Resolves which web session an approval, task, or bus event belongs to. */

interface SessionScopedItem {
  web_session_id?: string | null;
  session_id?: string | null;
  task_id?: string | null;
  chat_id?: string | null;
  origin?: { chat_id?: string };
  payload?: Record<string, unknown>;
}

export function resolveWebSessionId(
  item: SessionScopedItem,
  knownSessionIds: ReadonlySet<string>,
): string | null {
  if (item.web_session_id) {
    return String(item.web_session_id);
  }
  const payloadSession = item.payload?.web_session_id;
  if (typeof payloadSession === "string" && payloadSession) {
    return payloadSession;
  }

  const rawSession = String(item.session_id ?? "");
  if (rawSession && knownSessionIds.has(rawSession)) {
    return rawSession;
  }
  if (rawSession.startsWith("local:web:")) {
    return rawSession.slice("local:web:".length);
  }
  if (rawSession.startsWith("web:")) {
    return rawSession.slice("web:".length);
  }

  const chatId = String(item.origin?.chat_id ?? item.chat_id ?? "");
  if (chatId.startsWith("web:")) {
    return chatId.slice("web:".length);
  }
  if (rawSession === "local" || chatId === "desktop" || rawSession === "legacy") {
    return "legacy";
  }
  return null;
}

export function itemBelongsToSession(
  item: SessionScopedItem,
  sessionId: string,
  knownSessionIds: ReadonlySet<string>,
  sessionTaskIds: ReadonlySet<string>,
): boolean {
  if (resolveWebSessionId(item, knownSessionIds) === sessionId) {
    return true;
  }
  if (item.task_id && sessionTaskIds.has(String(item.task_id))) {
    return true;
  }
  return false;
}
