"""Shared vocabulary for svior.

This module is the *contract layer* every subsystem builds against:
core runtime, orchestration, memory, channels, governance and the desktop
UI all import from here and nowhere else crosses module boundaries.
Keep it dependency-free (stdlib only).
"""
from __future__ import annotations

import dataclasses
import enum
import hashlib
import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional


def new_id(prefix: str) -> str:
    """Short unique id like ``task-1a2b3c4d5e6f``."""
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def now() -> float:
    return time.time()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def to_json(obj: Any) -> str:
    """Dataclass-aware JSON dump used for storage payloads."""

    def _default(o: Any) -> Any:
        if dataclasses.is_dataclass(o) and not isinstance(o, type):
            return dataclasses.asdict(o)
        if isinstance(o, enum.Enum):
            return o.value
        return str(o)

    return json.dumps(obj, ensure_ascii=False, default=_default)


# ---------------------------------------------------------------------------
# Tasks / Runs / Events
# ---------------------------------------------------------------------------


class TaskState(str, enum.Enum):
    """Lifecycle of a task: created -> planned -> queued -> leased ->
    executing -> reviewing -> delivered -> accepted.
    Failure paths: rework (bounded) / failed / cancelled / takeover."""

    created = "created"
    planned = "planned"
    queued = "queued"
    leased = "leased"
    executing = "executing"
    reviewing = "reviewing"
    delivered = "delivered"
    accepted = "accepted"
    waiting_node = "waiting_node"  # suspended awaiting an offline edge node
    rework = "rework"
    failed = "failed"
    cancelled = "cancelled"
    takeover = "takeover"  # human takeover


class RunState(str, enum.Enum):
    pending = "pending"
    running = "running"
    done = "done"
    error = "error"
    cancelled = "cancelled"
    timeout = "timeout"


class EventKind(str, enum.Enum):
    """Append-only event log vocabulary (also the bus topic namespace)."""

    # lifecycle
    lifecycle = "lifecycle"          # component start/stop
    log = "log"                      # free-form log line
    error = "error"
    # orchestration
    task_created = "task_created"
    task_state = "task_state"        # payload: {from, to, reason}
    run_state = "run_state"
    artifacts = "artifacts"          # payload: {run_id, artifacts, hashes}
    takeover = "takeover"
    # agent loop
    llm_call = "llm_call"
    llm_delta = "llm_delta"          # ephemeral streamed token chunk (not persisted)
    llm_result = "llm_result"        # payload: usage, degraded...
    tool_call = "tool_call"
    tool_result = "tool_result"
    approval_requested = "approval_requested"
    approval_resolved = "approval_resolved"
    tool_decision = "tool_decision"
    config_updated = "config_updated"  # payload: revision/applied/restart_required only
    breaker = "breaker"              # circuit breaker transitions
    quota = "quota"                  # quota snapshot / degradation
    # channels
    message_in = "message_in"
    message_out = "message_out"
    delivery = "delivery"            # payload: receipt, content_hash
    # memory
    memory_op = "memory_op"          # payload: {op, layer, id...}
    # edge nodes
    node_state = "node_state"        # payload: {node_id, state, tools_count...}


@dataclass
class Event:
    kind: EventKind
    payload: dict[str, Any] = field(default_factory=dict)
    ts: float = field(default_factory=now)
    task_id: Optional[str] = None
    run_id: Optional[str] = None
    session_id: Optional[str] = None
    id: Optional[int] = None  # assigned by storage on append

    def topic(self) -> str:
        return self.kind.value


@dataclass
class Task:
    id: str = field(default_factory=lambda: new_id("task"))
    title: str = ""
    goal: str = ""                     # structured task contract (goal + acceptance)
    acceptance: list[str] = field(default_factory=list)
    state: TaskState = TaskState.created
    created_at: float = field(default_factory=now)
    updated_at: float = field(default_factory=now)
    attempts: int = 0                  # rework attempts used
    max_rework: int = 1                # bounded rework
    origin: dict[str, Any] = field(default_factory=dict)  # channel/chat that spawned it
    session_id: Optional[str] = None
    workspace: Optional[str] = None    # executor working dir
    result: dict[str, Any] = field(default_factory=dict)
    dedupe_key: Optional[str] = None    # stable request idempotency key
    claim_owner: Optional[str] = None   # current worker / startup recovery owner
    claim_generation: int = 0           # increments on every (re)claim

    def transition(self, to: TaskState) -> None:
        self.state = to
        self.updated_at = now()


@dataclass
class Artifact:
    path: str
    sha256: str = ""
    exists: bool = False
    size: int = 0


@dataclass
class Run:
    id: str = field(default_factory=lambda: new_id("run"))
    task_id: str = ""
    state: RunState = RunState.pending
    started_at: Optional[float] = None
    ended_at: Optional[float] = None
    result: dict[str, Any] = field(default_factory=dict)
    artifacts: list[Artifact] = field(default_factory=list)
    worker: str = ""                   # lease owner id
    token_usage: dict[str, int] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Channels
# ---------------------------------------------------------------------------

CHANNEL_LOCAL = "local"
CHANNEL_FEISHU = "feishu"


@dataclass
class ChannelMessage:
    """Normalized inbound message from any channel."""

    channel: str                       # "feishu" | "local"
    chat_id: str                       # group id / user id / "desktop"
    sender_id: str                     # user id / "local-user"
    sender_name: str = ""
    text: str = ""
    ts: float = field(default_factory=now)
    is_group: bool = False
    msg_key: str = ""                  # dedup key (e.g. feishu message_id)
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class DeliveryReceipt:
    ok: bool
    channel: str = ""
    chat_id: str = ""
    msg_id: str = ""                   # real receipt id from the platform
    detail: str = ""
    ts: float = field(default_factory=now)


# ---------------------------------------------------------------------------
# Agent loop / tools
# ---------------------------------------------------------------------------


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any] = field(default_factory=dict)  # JSON schema


@dataclass
class ToolCallRequest:
    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)


@dataclass
class ToolResultData:
    call_id: str
    ok: bool
    output: str = ""
    error: str = ""
    meta: dict[str, Any] = field(default_factory=dict)


class Decision(str, enum.Enum):
    allow = "allow"
    deny = "deny"
    approval = "approval"              # escalate to human


@dataclass
class ApprovalRequest:
    id: str = field(default_factory=lambda: new_id("appr"))
    session_id: Optional[str] = None
    task_id: Optional[str] = None
    run_id: Optional[str] = None
    kind: str = "tool"                 # "tool" | "delivery" | ...
    summary: str = ""
    detail: str = ""
    created_at: float = field(default_factory=now)
    resolved: bool = False
    decision: Optional[str] = None     # "allow" | "deny"


@dataclass
class QuotaSnapshot:
    source: str                        # "llm:primary" | ...
    remaining: Optional[int] = None
    limit: Optional[int] = None
    reset_at: Optional[float] = None
    degraded: bool = False
    note: str = ""


# ---------------------------------------------------------------------------
# Memory
# ---------------------------------------------------------------------------


class MemoryLayer(str, enum.Enum):
    preference = "preference"            # 常驻偏好
    task_summary = "task_summary"        # 任务摘要
    session_text = "session_text"        # 会话全文（索引用）
    semantic_fact = "semantic_fact"      # 语义事实


@dataclass
class MemoryRecord:
    id: str = field(default_factory=lambda: new_id("mem"))
    layer: MemoryLayer = MemoryLayer.semantic_fact
    scope: str = "global"                # "global" | chat_id | session_id
    content: str = ""
    meta: dict[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=now)
    last_hit_at: float = field(default_factory=now)
    hits: int = 0
    weight: float = 1.0                  # base weight; recall applies decay


# ---------------------------------------------------------------------------
# Runtime status (for UI / observability)
# ---------------------------------------------------------------------------


@dataclass
class RuntimeStatus:
    running: bool = False
    paused: bool = False
    components: dict[str, str] = field(default_factory=dict)   # name -> state
    sessions_active: int = 0
    tasks_active: int = 0
    token_total: int = 0
    cost_estimate: float = 0.0
