/** Typed REST API functions for all svior backend routes. */

import type {
  AppSnapshot,
  ChatMessage,
  ChatRequestRecord,
  McpStatusSummary,
  PageResponse,
  PublicConfig,
  SessionContextDebugResponse,
  SessionRecord,
  SoulDocument,
  TaskDetailsRecord,
  TaskRecord,
} from "../types/api";
import { apiRequest } from "./client";

export function fetchSnapshot(): Promise<AppSnapshot> {
  return apiRequest<AppSnapshot>("GET", "/api/snapshot");
}

export function fetchConfig(): Promise<PublicConfig> {
  return apiRequest<PublicConfig>("GET", "/api/config");
}

export function saveSettings(
  revision: number,
  patch: Record<string, unknown>,
): Promise<{ ok: boolean; message?: string; revision?: number; restart_required?: string[] }> {
  return apiRequest("POST", "/api/settings", { ...patch, _revision: revision });
}

export function fetchSoul(): Promise<SoulDocument> {
  return apiRequest<SoulDocument>("GET", "/api/soul");
}

export function saveSoul(content: string): Promise<{ ok: boolean } & SoulDocument> {
  return apiRequest<{ ok: boolean } & SoulDocument>("PUT", "/api/soul", { content });
}

export function reloadMcp(): Promise<McpStatusSummary> {
  return apiRequest<McpStatusSummary>("POST", "/api/mcp/reload");
}

export function forgetNode(nodeId: string): Promise<{ ok: boolean }> {
  return apiRequest<{ ok: boolean }>("DELETE", `/api/nodes/${encodeURIComponent(nodeId)}`);
}

export function generateNodePairing(hostHint = ""): Promise<{
  ok: boolean;
  token: string;
  pair_code: string;
  revision: number;
}> {
  return apiRequest("POST", "/api/nodes/pair", hostHint ? { host_hint: hostHint } : {});
}

export function listSessions(cursor = "", limit = 40): Promise<PageResponse<SessionRecord>> {
  const params = new URLSearchParams({ limit: String(limit) });
  if (cursor) {
    params.set("cursor", cursor);
  }
  return apiRequest<PageResponse<SessionRecord>>("GET", `/api/sessions?${params.toString()}`);
}

export function createSession(): Promise<SessionRecord> {
  return apiRequest<SessionRecord>("POST", "/api/sessions");
}

export function getSession(sessionId: string): Promise<SessionRecord> {
  return apiRequest<SessionRecord>("GET", `/api/sessions/${encodeURIComponent(sessionId)}`);
}

export function renameSession(sessionId: string, title: string): Promise<SessionRecord> {
  return apiRequest<SessionRecord>(
    "PATCH",
    `/api/sessions/${encodeURIComponent(sessionId)}`,
    { title },
  );
}

export function listSessionMessages(
  sessionId: string,
  before: number | string = 0,
  limit = 50,
): Promise<PageResponse<ChatMessage>> {
  const params = new URLSearchParams({
    before: String(before || 0),
    limit: String(limit),
  });
  return apiRequest<PageResponse<ChatMessage>>(
    "GET",
    `/api/sessions/${encodeURIComponent(sessionId)}/messages?${params.toString()}`,
  );
}

export function listSessionRequests(sessionId: string): Promise<PageResponse<ChatRequestRecord>> {
  return apiRequest<PageResponse<ChatRequestRecord>>(
    "GET",
    `/api/sessions/${encodeURIComponent(sessionId)}/requests`,
  );
}

export function fetchSessionContextDebug(
  sessionId: string,
): Promise<SessionContextDebugResponse> {
  return apiRequest<SessionContextDebugResponse>(
    "GET",
    `/api/sessions/${encodeURIComponent(sessionId)}/context-debug`,
  );
}

export function listSessionTasks(
  sessionId: string,
  cursor = "",
  limit = 30,
): Promise<PageResponse<TaskRecord>> {
  const params = new URLSearchParams({ limit: String(limit) });
  if (cursor) {
    params.set("cursor", cursor);
  }
  return apiRequest<PageResponse<TaskRecord>>(
    "GET",
    `/api/sessions/${encodeURIComponent(sessionId)}/tasks?${params.toString()}`,
  );
}

export function listAllTasks(cursor = "", limit = 30): Promise<PageResponse<TaskRecord>> {
  const params = new URLSearchParams({ limit: String(limit) });
  if (cursor) {
    params.set("cursor", cursor);
  }
  return apiRequest<PageResponse<TaskRecord>>("GET", `/api/tasks?${params.toString()}`);
}

export function sendChatMessage(payload: {
  session_id: string;
  text: string;
  client_request_id: string;
}): Promise<{
  ok?: boolean;
  message_id?: number | string;
  request_id?: string;
  state?: string;
  run_id?: string;
  error?: string;
  message?: string;
}> {
  return apiRequest("POST", "/api/chat", payload);
}

export function createBackgroundTask(payload: {
  session_id: string;
  goal: string;
  title: string;
  acceptance: string[];
  dedupe_key: string;
}): Promise<{ ok?: boolean; error?: string; task?: TaskRecord } & Partial<TaskRecord>> {
  return apiRequest("POST", "/api/tasks", payload);
}

export function fetchTaskDetails(taskId: string): Promise<TaskDetailsRecord> {
  return apiRequest<TaskDetailsRecord>("GET", `/api/tasks/${encodeURIComponent(taskId)}`);
}

export function cancelTask(taskId: string): Promise<{ ok: boolean }> {
  return apiRequest("POST", `/api/tasks/${encodeURIComponent(taskId)}/cancel`);
}

export function takeoverTask(taskId: string): Promise<{ ok: boolean }> {
  return apiRequest("POST", `/api/tasks/${encodeURIComponent(taskId)}/takeover`);
}

export function resolveApproval(
  requestId: string,
  allow: boolean,
  sessionId?: string,
): Promise<{ ok: boolean; decision?: unknown }> {
  const body = sessionId ? { allow, session_id: sessionId } : { allow };
  return apiRequest("POST", `/api/approvals/${encodeURIComponent(requestId)}/resolve`, body);
}

export function addMemory(content: string, layer = "preference"): Promise<unknown> {
  return apiRequest("POST", "/api/memories", { content, layer });
}

export function revokeMemory(memoryId: string): Promise<{ ok: boolean }> {
  return apiRequest("DELETE", `/api/memories/${encodeURIComponent(memoryId)}`);
}

export function bindIdentity(
  channel: string,
  externalId: string,
  principal = "owner",
): Promise<unknown> {
  return apiRequest("POST", "/api/identity/bindings", {
    channel,
    external_id: externalId,
    principal,
  });
}

export function unbindIdentity(channel: string, externalId: string): Promise<unknown> {
  return apiRequest(
    "DELETE",
    `/api/identity/bindings/${encodeURIComponent(channel)}/${encodeURIComponent(externalId)}`,
  );
}
