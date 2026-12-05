"""Configuration: JSON file + environment overrides.

Single source of truth for LLM endpoints, napcat connection, governance
defaults and storage paths. Loaded once at startup, hot-reloadable via
``SviorConfig.save`` + bus event.
"""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional

DEFAULT_CONFIG_PATHS = ("svior.json", "data/svior.json")

_LEGACY_DEFAULT_TOOL_SETS: tuple[frozenset[str], ...] = (
    # Phase 01-23 stock default
    frozenset({"read", "glob", "grep", "write", "edit", "bash"}),
    # Phase 24 stock default
    frozenset({"read", "glob", "grep", "write", "edit", "bash", "memory_search", "memory_save", "memory_revoke"}),
    # Phase 25-26 stock default
    frozenset({
        "read", "glob", "grep", "write", "edit", "bash",
        "memory_search", "memory_save", "memory_revoke",
        "spawn_task", "check_task", "cancel_task",
    }),
    # Phase 27 stock default
    frozenset({
        "read", "glob", "grep", "write", "edit", "bash",
        "memory_search", "memory_save", "memory_revoke",
        "spawn_task", "check_task", "cancel_task",
        "mcp:*",
    }),
)


@dataclass
class LLMConfig:
    # OpenAI-compatible endpoint (default: Zhipu GLM).
    base_url: str = "https://open.bigmodel.cn/api/paas/v4"
    api_key: str = ""                  # env SVIOR_API_KEY / ZHIPU_API_KEY / OPENAI_API_KEY
    model: str = "glm-4.6"
    embed_model: str = "embedding-3"
    # Degradation ladder: tried in order when primary fails / quota exhausted.
    fallback_models: list[str] = field(default_factory=lambda: ["glm-4-flash"])
    request_timeout: float = 120.0
    max_turns: int = 24                # agent loop bound
    temperature: float = 0.3
    context_window: int = 128_000      # model context window in tokens (configurable up to 1M+)
    compact_trigger_tokens: int = 100_000  # auto prefix-preserving compaction threshold in tokens
    max_context_chars: int = 512_000   # safety char ceiling scaled with context_window
    stream_usage: bool = True          # request stream_options.include_usage for cache metrics

    def resolve_key(self) -> str:
        if self.api_key:
            return self.api_key
        for env in ("SVIOR_API_KEY", "ZHIPU_API_KEY", "OPENAI_API_KEY"):
            v = os.environ.get(env, "").strip()
            if v:
                return v
        return ""


@dataclass
class EmbeddingConfig:
    enabled: bool = True
    base_url: str = ""  # empty inherits llm.base_url
    api_key: str = ""   # empty inherits llm key; SVIOR_EMBED_API_KEY overrides
    model: str = "embedding-3"
    request_timeout: float = 10.0
    max_input_chars: int = 8000
    concurrency: int = 2


@dataclass
class ContextConfig:
    recent_turns: int = 10_000         # append-only default; compaction manages long windows
    history_chars: int = 2_000_000     # append-only default; no destructive head-trimming
    resident_chars: int = 8_000        # internal safety cap for resident preferences in system
    recall_chars: int = 8_000          # internal safety cap for memory_search output
    compact_keep_turns: int = 4        # recent raw turns retained alongside compaction summary
    consolidate: bool = False          # legacy regex extraction disabled; model manages memory via tools
    auto_recall: bool = False          # optional per-turn recall appended to user message (never system)


@dataclass
class IdentityConfig:
    name: str = "svior"
    persona: str = "你是用户的个人智能体中枢。保持长期协作，尊重用户偏好，以可核验成果推进目标。"
    owner_id: str = "owner"


@dataclass
class AgentProfile:
    model: str = ""  # empty inherits primary model
    base_url: str = ""
    api_key: str = ""
    max_turns: int = 24


@dataclass
class FeishuConfig:
    enabled: bool = False
    app_id: str = ""
    app_secret: str = ""          # env SVIOR_FEISHU_APP_SECRET overrides if empty
    admin_users: list[str] = field(default_factory=list)     # open_id list (owner/admin: approvals + full mode)
    allowed_users: list[str] = field(default_factory=list)   # additional p2p open_id allowlist
    allowed_groups: list[str] = field(default_factory=list)  # chat_id allowlist for @bot group chat
    debounce_seconds: float = 1.8                            # merge rapid follow-up messages before inference
    quiet_mode: bool = True                                  # proactive push only for approvals and finished tasks

    def resolve_secret(self) -> str:
        return self.app_secret or os.environ.get("SVIOR_FEISHU_APP_SECRET", "").strip()


@dataclass
class NapcatConfig:
    enabled: bool = False
    ws_url: str = "ws://127.0.0.1:3001"   # napcat forward-ws server
    token: str = ""
    reconnect_min: float = 1.0
    reconnect_max: float = 60.0
    heartbeat_tolerance: float = 90.0     # seconds without heartbeat -> reconnect
    allowed_groups: list[str] = field(default_factory=list)   # empty = deny all groups
    allow_private: bool = True
    admin_users: list[str] = field(default_factory=list)      # can approve via QQ


@dataclass
class McpServerConfig:
    name: str = ""
    enabled: bool = True
    transport: str = "http"        # "http" (Streamable HTTP / SSE) | "stdio"
    url: str = ""                  # endpoint for transport == "http"
    auth_token: str = ""           # optional Bearer token (redacted on wire; supports ${ENV_VAR})
    headers: dict[str, str] = field(default_factory=dict)
    command: str = ""              # executable for transport == "stdio"
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    timeout: float = 30.0
    read_only_default: bool = False


@dataclass
class McpConfig:
    enabled: bool = True
    lazy_schema_threshold: int = 12
    servers: list[McpServerConfig] = field(default_factory=list)


@dataclass
class NodesConfig:
    enabled: bool = True
    token: str = ""                 # Bearer token for /api/nodes/ws (env SVIOR_NODE_TOKEN overrides)
    trust_tailscale_serve: bool = True  # trust Tailscale-User-Login from loopback `tailscale serve`
    rpc_timeout: float = 60.0
    heartbeat_timeout: float = 90.0

    def resolve_token(self) -> str:
        return self.token or os.environ.get("SVIOR_NODE_TOKEN", "").strip()


@dataclass
class PolicyRule:
    """Governance rule. ``match`` is one of: "default", "group:<id>",
    "user:<id>", "session:<id>". Most specific rule wins."""

    match: str = "default"
    allowed_tools: list[str] = field(default_factory=lambda: [
        "read", "glob", "grep", "write", "edit", "bash",
        "memory_search", "memory_save", "memory_revoke",
        "spawn_task", "check_task", "cancel_task",
        "mcp:*", "node:*",
    ])
    denied_tools: list[str] = field(default_factory=list)
    approval_tools: list[str] = field(default_factory=lambda: ["bash"])
    max_turns: int = 24
    memory_layers: list[str] = field(default_factory=lambda: [
        "preference", "task_summary", "semantic_fact",
    ])
    max_reply_chars: int = 2000
    rate_per_minute: int = 12            # inbound msgs per chat
    allow_task_spawn: bool = True
    model: str = ""  # optional model override per identity
    max_tokens: int = 500_000
    knowledge_scopes: list[str] = field(default_factory=list)  # explicit extra sources


@dataclass
class AutoPolicyConfig:
    max_auto_per_run: int = 5
    max_auto_per_minute: int = 10


@dataclass
class GovernanceConfig:
    mode: str = "auto"  # "ask" | "auto" | "full_auto"
    rules: list[PolicyRule] = field(default_factory=lambda: [PolicyRule()])
    auto_mode: bool = True
    auto_policy: AutoPolicyConfig = field(default_factory=AutoPolicyConfig)

    def rule_for(self, chat_id: str, sender_id: str, session_id: str = "") -> PolicyRule:
        """Most specific match wins: session > user > group > default."""
        candidates = {
            "default": PolicyRule(),
        }
        for r in self.rules:
            candidates[r.match] = r
        for key in (
            f"session:{session_id}" if session_id else "",
            f"user:{sender_id}",
            f"group:{chat_id}" if chat_id.startswith("g:") else "",
        ):
            if key and key in candidates:
                return candidates[key]
        return candidates["default"]


@dataclass
class SviorConfig:
    llm: LLMConfig = field(default_factory=LLMConfig)
    embedding: EmbeddingConfig = field(default_factory=EmbeddingConfig)
    context: ContextConfig = field(default_factory=ContextConfig)
    identity: IdentityConfig = field(default_factory=IdentityConfig)
    planner: AgentProfile = field(default_factory=AgentProfile)
    executor: AgentProfile = field(default_factory=AgentProfile)
    reviewer: AgentProfile = field(default_factory=AgentProfile)
    feishu: FeishuConfig = field(default_factory=FeishuConfig)
    napcat: NapcatConfig = field(default_factory=NapcatConfig)
    mcp: McpConfig = field(default_factory=McpConfig)
    nodes: NodesConfig = field(default_factory=NodesConfig)
    governance: GovernanceConfig = field(default_factory=GovernanceConfig)
    data_dir: str = "data"               # db, workspaces, logs
    local_channel_enabled: bool = True   # desktop chat channel
    exe_mode: bool = False               # frozen exe: resolve paths next to exe

    # ------------------------------------------------------------------
    def to_dict(self) -> dict:
        return asdict(self)

    def save(self, path: str | Path) -> None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        temporary = p.with_name(p.name + ".tmp")
        temporary.write_text(json.dumps(self.to_dict(), ensure_ascii=False, indent=2), "utf-8")
        temporary.replace(p)

    def resolve_data_dir(self) -> Path:
        base = Path(self.data_dir)
        if self.exe_mode:
            exe_dir = Path(os.environ.get("SVIOR_HOME", "") or Path(sys_exe_dir()))
            base = exe_dir / "data"
        base.mkdir(parents=True, exist_ok=True)
        (base / "workspaces").mkdir(exist_ok=True)
        return base

    # ------------------------------------------------------------------
    @classmethod
    def load(cls, path: str | Path | None = None) -> "SviorConfig":
        candidates: list[Path] = [Path(path)] if path else [Path(p) for p in DEFAULT_CONFIG_PATHS]
        raw: dict = {}
        for p in candidates:
            if p.is_file():
                raw = json.loads(p.read_text("utf-8"))
                break
        cfg = cls()
        _merge(cfg, raw)
        # Upgrade untouched legacy stock default tool lists from earlier phases
        # so existing svior.json files automatically gain task tools and mcp:*.
        stock = PolicyRule().allowed_tools
        for rule in cfg.governance.rules:
            if rule.match == "default" and frozenset(rule.allowed_tools) in _LEGACY_DEFAULT_TOOL_SETS:
                denied = set(rule.denied_tools)
                rule.allowed_tools = [t for t in stock if t not in denied]
            if rule.match == "default" and rule.max_tokens == 32_000:
                rule.max_tokens = 500_000
        # Upgrade untouched pre-Phase-32 small-window defaults (48K chars / 12-turn trim)
        # while honoring explicit custom user overrides.
        raw_llm = raw.get("llm") if isinstance(raw.get("llm"), dict) else {}
        if "context_window" not in raw_llm and cfg.llm.max_context_chars == 48_000:
            cfg.llm.max_context_chars = 512_000
        raw_ctx = raw.get("context") if isinstance(raw.get("context"), dict) else {}
        if (
            raw_ctx.get("recent_turns") == 12
            and raw_ctx.get("history_chars") == 12_000
            and "compact_keep_turns" not in raw_ctx
        ):
            cfg.context.recent_turns = 10_000
            cfg.context.history_chars = 2_000_000
            if raw_ctx.get("resident_chars") == 4_000:
                cfg.context.resident_chars = 8_000
            if raw_ctx.get("recall_chars") == 6_000:
                cfg.context.recall_chars = 8_000
        return cfg


def sys_exe_dir() -> str:
    import sys

    if getattr(sys, "frozen", False):  # PyInstaller
        return str(Path(sys.executable).parent)
    return str(Path(__file__).resolve().parent.parent)


def _merge(target: object, raw: dict) -> None:
    """Recursive dict-merge onto a nested dataclass tree."""
    for key, value in raw.items():
        cur = getattr(target, key, None)
        if cur is None:
            continue
        if dataclass_like(cur) and isinstance(value, dict):
            _merge(cur, value)
        elif isinstance(value, list):
            if isinstance(target, GovernanceConfig) and key == "rules":
                rules = []
                for item in value:
                    if isinstance(item, dict):
                        rule = PolicyRule()
                        _merge(rule, item)
                        rules.append(rule)
                setattr(target, key, rules)
            elif isinstance(target, McpConfig) and key == "servers":
                servers = []
                for item in value:
                    if isinstance(item, dict):
                        server = McpServerConfig()
                        _merge(server, item)
                        servers.append(server)
                setattr(target, key, servers)
            else:
                setattr(target, key, value)
        elif isinstance(cur, dict) and isinstance(value, dict):
            setattr(target, key, {str(k): str(v) for k, v in value.items()})
        elif isinstance(cur, bool):
            setattr(target, key, bool(value))
        elif isinstance(cur, float):
            setattr(target, key, float(value))
        elif isinstance(cur, int) and not isinstance(cur, bool):
            setattr(target, key, int(value))
        else:
            setattr(target, key, value)


def dataclass_like(obj: object) -> bool:
    import dataclasses

    return dataclasses.is_dataclass(obj) and not isinstance(obj, type)
