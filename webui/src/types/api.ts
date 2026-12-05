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
  mode?: "direct" | "verified";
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
  request_id?: string;
  web_session_id?: string;
  role?: string;
  configured_model?: string;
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
  napcat_status?: string;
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
  };
  context?: {
    recent_turns?: number;
    history_chars?: number;
    resident_chars?: number;
    recall_chars?: number;
  };
  planner?: { model?: string };
  executor?: { model?: string };
  reviewer?: { model?: string };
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
  napcat?: {
    enabled?: boolean;
    ws_url?: string;
    token_configured?: boolean;
    allowed_groups?: string[];
  };
  mcp?: {
    enabled?: boolean;
    lazy_schema_threshold?: number;
    servers?: McpServerPublicConfig[];
  };
  nodes?: {
    enabled?: boolean;
    token_configured?: boolean;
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
