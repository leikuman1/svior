/** Strongly typed contracts matching svior's FastAPI JSON and WebSocket payloads. */

export type SettingsTabId =
  | "model"
  | "mcp"
  | "nodes"
  | "feishu"
  | "governance"
  | "identity";

export type SecondaryPageId = "memory" | "settings";

export type PermissionMode = "ask" | "auto" | "full_auto";

export type AppRoute =
  | { kind: "session"; sessionId: string | null }
  | { kind: "tasks" }
  | { kind: "memory" }
  | { kind: "settings"; tab: SettingsTabId };

export interface PageResponse<T> {
  items: T[];
  next_cursor?: string | number | null;
}

export interface SessionRecord {
  id: string;
  title: string;
  source?: "web" | "feishu" | string;
  created_at: number | string;
  updated_at: number | string;
  runtime_session_id?: string;
  chat_id?: string;
  active_requests?: number;
  requests_active?: number;
  active_tasks?: number;
  tasks_active?: number;
  pending_approvals?: number;
}

export interface ChatMessage {
  id: number | string;
  direction: "in" | "out" | string;
  role?: string;
  text: string;
  ts: number | string;
  request_id?: string;
  client_request_id?: string;
  task_id?: string;
  state?: string;
}

export interface ChatRequestRecord {
  id?: string;
  request_id?: string;
  client_request_id?: string;
  message_id?: number | string;
  run_id?: string;
  state: string;
  error?: string;
  error_message?: string;
}

export interface TaskOrigin {
  channel?: string;
  chat_id?: string;
  sender_id?: string;
}

export interface TaskRecord {
  id: string;
  title?: string;
  goal?: string;
  acceptance?: string[];
  state: string;
  created_at?: number | string;
  updated_at?: number | string;
  session_id?: string;
  web_session_id?: string | null;
  origin?: TaskOrigin;
  result?: unknown;
  error?: string;
  last_error?: string;
}

export interface TaskStageRecord {
  role?: string;
  status?: string;
  plan?: unknown;
  result?: { output?: unknown } & Record<string, unknown>;
  evidence?: unknown;
  error?: unknown;
}

export interface TaskDetailsRecord {
  phase?: string;
  status?: string;
  task?: TaskRecord;
  stages?: TaskStageRecord[];
}

export interface ApprovalRecord {
  id: string;
  session_id?: string;
  web_session_id?: string;
  task_id?: string;
  run_id?: string;
  summary?: string;
  detail?: unknown;
  origin?: TaskOrigin;
  chat_id?: string;
}

export interface MemoryItem {
  id: string;
  content: string;
  layer?: string;
  created_at?: number | string;
}

export interface IdentityBinding {
  channel: string;
  external_id: string;
  principal?: string;
}

export interface BusEventRecord {
  id?: number;
  kind: string;
  ts?: number | string;
  task_id?: string | null;
  run_id?: string | null;
  session_id?: string | null;
  payload?: Record<string, unknown>;
}

export interface StreamDeltaPayload {
  delta: string;
  reset?: boolean;
  channel?: "content" | "reasoning" | string;
  request_id?: string;
  web_session_id?: string;
  role?: string;
  configured_model?: string;
}

export interface ToolStepRecord {
  callId: string;
  name: string;
  displayName: string;
  status: "running" | "ok" | "error";
  durationMs?: number;
}

export interface SessionCacheStats {
  calls: number;
  prompt_tokens: number;
  cached_tokens: number;
  cache_creation_tokens: number;
  completion_tokens: number;
  cache_hit_ratio: number;
  last_hit_ratio: number;
  last_prompt_tokens: number;
  last_cached_tokens: number;
  recent_ratios: number[];
}

export interface ContextDebugToolItem {
  wire_name: string;
  canonical_name: string;
  namespace: string;
  read_only: boolean;
  availability: string;
  schema_chars: number;
}

export interface ContextDebugMessageItem {
  index: number;
  role: string;
  name: string;
  chars: number;
  tokens_est: number;
  preview: string;
  has_reminder: boolean;
  reminder: string;
  tool_calls: string[];
  is_current_turn: boolean;
}

export interface ContextDebugSnapshot {
  ts: number;
  run_id: string;
  request_id: string;
  model: string;
  role: string;
  call_kind?: string;
  env_fingerprint: string;
  system_hash: string;
  tools_hash: string;
  history_prefix_hash: string;
  history_count: number;
  cache_status: string;
  cache_reason: string;
  usage: {
    prompt_tokens: number;
    cached_tokens: number;
    cache_creation_tokens: number;
    completion_tokens: number;
    total_tokens: number;
    cache_hit_ratio: number;
    estimated: boolean;
  };
  budget: {
    total_chars: number;
    max_context_chars: number;
    token_limit: number;
    context_window?: number;
    compact_trigger_tokens?: number;
  };
  breakdown: {
    system_tokens_est: number;
    tools_tokens_est: number;
    history_tokens_est: number;
    current_user_tokens_est: number;
    reminder_tokens_est: number;
    tool_messages_tokens_est: number;
  };
  system_prompt: {
    chars: number;
    tokens_est: number;
    preview: string;
    shared?: boolean;
  };
  tools: ContextDebugToolItem[];
  tools_shared?: boolean;
  messages: ContextDebugMessageItem[];
}

export interface SessionContextDebugResponse {
  session_id: string;
  scope: string;
  latest: ContextDebugSnapshot | null;
  recent: ContextDebugSnapshot[];
  shared_systems?: Record<string, { chars: number; tokens_est: number; preview: string }>;
  shared_tools?: Record<string, ContextDebugToolItem[]>;
  cache_stats: SessionCacheStats;
}

export interface AppSnapshot {
  status?: {
    running?: boolean;
    tasks_active?: number;
    token_total?: number;
    prompt_tokens_total?: number;
    cached_tokens_total?: number;
    cache_hit_ratio?: number;
    components?: Record<string, string>;
  };
  identity?: {
    id?: string;
    name?: string;
    owner_id?: string;
    persona?: string;
    bindings?: IdentityBinding[];
  };
  context?: {
    history_turns?: number;
    preferences?: unknown[];
  };
  embedding?: {
    state?: string;
    model?: string;
  };
  agents?: Record<string, { model?: string; max_turns?: number }>;
  tasks?: TaskRecord[];
  events?: BusEventRecord[];
  approvals?: ApprovalRecord[];
  memories?: MemoryItem[];
  feishu_status?: {
    state?: string;
    enabled?: boolean;
    last_seen_open_id?: string;
    last_error?: string;
  };
  mcp_status?: McpStatusSummary;
  nodes_status?: NodesStatusSummary;
}

export interface NodeStatusItem {
  node_id: string;
  online: boolean;
  os: string;
  hostname?: string;
  workspaces: string[];
  tool_count: number;
  tools: string[];
  last_seen?: number;
}

export interface NodesStatusSummary {
  enabled: boolean;
  token_configured: boolean;
  online_nodes: number;
  total_nodes: number;
  total_tools: number;
  nodes: NodeStatusItem[];
}

export interface McpServerStatus {
  name: string;
  transport: string;
  enabled: boolean;
  state: string;
  tool_count: number;
  tools: string[];
  last_error?: string;
}

export interface McpStatusSummary {
  enabled: boolean;
  lazy_schema_threshold: number;
  connected_servers: number;
  total_servers: number;
  total_tools: number;
  servers: McpServerStatus[];
}

export interface McpServerPublicConfig {
  name: string;
  enabled: boolean;
  transport: "http" | "stdio";
  url?: string;
  auth_token_configured?: boolean;
  headers?: Record<string, string>;
  configured_headers?: string[];
  command?: string;
  args?: string[];
  env?: Record<string, string>;
  configured_env?: string[];
  timeout?: number;
  read_only_default?: boolean;
}

export interface PolicyRuleConfig {
  match: string;
  allowed_tools: string[];
  denied_tools?: string[];
  approval_tools?: string[];
  max_turns: number;
  max_tokens: number;
  rate_per_minute: number;
  allow_task_spawn: boolean;
  knowledge_scopes: string[];
}

export interface PublicConfig {
  _revision: number;
  _effective?: {
    restart_required?: string[];
  };
  llm?: {
    base_url?: string;
    model?: string;
    api_key_configured?: boolean;
    context_window?: number;
    compact_trigger_tokens?: number;
  };
  embedding?: {
    enabled?: boolean;
    base_url?: string;
    model?: string;
    api_key_configured?: boolean;
  };
  identity?: {
    name?: string;
    persona?: string;
    avatar_url?: string;
    greeting?: string;
  };
  context?: {
    recent_turns?: number;
    history_chars?: number;
    resident_chars?: number;
    recall_chars?: number;
  };
  executor?: { model?: string };
  feishu?: {
    enabled?: boolean;
    app_id?: string;
    app_secret_configured?: boolean;
    admin_users?: string[];
    allowed_users?: string[];
    allowed_groups?: string[];
    debounce_seconds?: number;
    quiet_mode?: boolean;
  };
  mcp?: {
    enabled?: boolean;
    lazy_schema_threshold?: number;
    servers?: McpServerPublicConfig[];
  };
  nodes?: {
    enabled?: boolean;
    token_configured?: boolean;
    trust_tailscale_serve?: boolean;
    rpc_timeout?: number;
    heartbeat_timeout?: number;
  };
  governance?: {
    mode?: PermissionMode;
    auto_mode?: boolean;
    auto_policy?: {
      max_auto_per_run?: number;
      max_auto_per_minute?: number;
    };
    rules?: PolicyRuleConfig[];
  };
}

export interface SoulPreset {
  id: string;
  label: string;
  summary: string;
  content: string;
}

export interface SoulDocument {
  content: string;
  path: string;
  chars: number;
  max_chars: number;
  presets: SoulPreset[];
}

export interface SessionDraft {
  text: string;
  title: string;
  acceptance: string;
  mode: "chat" | "task";
  taskGoal: string;
  taskKey?: string;
  taskSignature?: string;
}

export interface PendingOutgoingMessage {
  id: string;
  text: string;
  ts: number;
  status: "sending" | "failed" | "accepted";
  messageId?: string | number;
  error?: string;
}
