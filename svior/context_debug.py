"""Per-session Context Window debug snapshots and cumulative KV-Cache metrics.

Stores bounded, credential-redacted views of recent outgoing LLM requests so
the frontend Context Window inspector can visualize token composition, detect
prefix mutations that caused cache misses, and inspect hidden <system-reminder>
blocks without ever persisting raw secrets or bloating SQLite tables.
"""
from __future__ import annotations

from collections import deque
import json
import re
import time
from typing import Any, Callable

from .types import sha256_text

_DEBUG_KV_PREFIX = "debug:context:"
_MAX_SNAPSHOTS_PER_SCOPE = 8
_MAX_SCOPES_IN_MEMORY = 64
_MAX_RECENT_RATIOS = 12
_MAX_SYSTEM_PREVIEW = 12_000
_MAX_MESSAGE_PREVIEW = 4_000
_REMINDER_BLOCK_RE = re.compile(r"<system-reminder>[\s\S]*?</system-reminder>", re.IGNORECASE)


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n… [truncated {len(text) - limit} chars]"


def _message_text(msg: dict[str, Any]) -> str:
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if content is None:
        tool_calls = msg.get("tool_calls")
        if tool_calls:
            return json.dumps(tool_calls, ensure_ascii=False)
        return ""
    return json.dumps(content, ensure_ascii=False)


def _diagnose_cache_status(
    *,
    previous: dict[str, Any] | None,
    system_hash: str,
    tools_hash: str,
    history_count: int,
    history_prefix_hash: str,
    call_kind: str = "chat",
) -> tuple[str, str]:
    if call_kind == "compaction":
        if previous is not None and previous.get("system_hash") == system_hash and previous.get("tools_hash") == tools_hash:
            return "compaction_cached", "前缀复用摘要压缩（System 与工具缓存未中断）"
        return "compaction", "上下文摘要压缩"
    if previous is None:
        return "first_turn", "首轮调用，建立缓存前缀"
    if previous.get("system_hash") != system_hash:
        return "system_changed", "System 前缀已变化，缓存需重建"
    if previous.get("tools_hash") != tools_hash:
        return "tools_changed", "绑定工具或 Schema 已变化，工具段之后缓存重建"
    prev_hist_count = int(previous.get("history_count", 0) or 0)
    if history_count < prev_hist_count:
        return "history_trimmed", "历史已压缩或裁剪，System 与工具前缀保持稳定"
    if history_count == prev_hist_count and previous.get("history_prefix_hash") != history_prefix_hash:
        return "history_changed", "历史消息内容发生变化"
    return "prefix_stable", "System 与工具前缀逐字节一致"


def build_context_debug_snapshot(
    *,
    wire_messages: list[dict[str, Any]],
    tool_schemas: list[dict[str, Any]],
    turn_usage: dict[str, Any],
    model: str,
    role: str,
    run_id: str,
    request_id: str | None,
    budget_chars: int,
    token_limit: int,
    env_fingerprint: str,
    bound_descriptors: dict[str, Any],
    redact: Callable[[str], str],
    previous: dict[str, Any] | None = None,
    call_kind: str = "chat",
    context_window: int = 128_000,
    compact_trigger_tokens: int = 100_000,
) -> dict[str, Any]:
    """Assemble a redacted, structured debug snapshot of one LLM invocation."""
    from .runtime.llm import estimate_tokens

    system_msgs = [m for m in wire_messages if m.get("role") == "system"]
    non_system = [m for m in wire_messages if m.get("role") != "system"]
    system_text_raw = "\n\n".join(_message_text(m) for m in system_msgs)
    system_text_safe = redact(system_text_raw)

    system_hash = sha256_text(system_text_raw)[:12]
    tools_canonical = json.dumps(tool_schemas, sort_keys=True, ensure_ascii=False)
    tools_hash = sha256_text(tools_canonical)[:12]

    # Separate historical messages vs latest user/tool tail for breakdown.
    last_user_idx = -1
    for idx in range(len(non_system) - 1, -1, -1):
        if non_system[idx].get("role") == "user":
            last_user_idx = idx
            break
    history_msgs = non_system[:last_user_idx] if last_user_idx > 0 else []
    history_prefix_hash = sha256_text(
        json.dumps(history_msgs, sort_keys=True, ensure_ascii=False)
    )[:12]

    cache_status, cache_reason = _diagnose_cache_status(
        previous=previous,
        system_hash=system_hash,
        tools_hash=tools_hash,
        history_count=len(history_msgs),
        history_prefix_hash=history_prefix_hash,
        call_kind=call_kind,
    )

    system_tokens_est = estimate_tokens(system_msgs) if system_msgs else 0
    tools_tokens_est = estimate_tokens(tool_schemas) if tool_schemas else 0
    history_tokens_est = 0
    current_user_tokens_est = 0
    reminder_tokens_est = 0
    tool_msgs_tokens_est = 0

    rendered_messages: list[dict[str, Any]] = []
    for idx, msg in enumerate(non_system):
        msg_role = str(msg.get("role") or "unknown")
        raw_text = _message_text(msg)
        safe_text = redact(raw_text)
        reminders = _REMINDER_BLOCK_RE.findall(safe_text)
        reminder_text = "\n\n".join(reminders)
        body_without_reminder = _REMINDER_BLOCK_RE.sub("", safe_text).strip() if reminders else safe_text
        msg_tokens = estimate_tokens(msg)
        rem_tokens = estimate_tokens(reminder_text) if reminder_text else 0

        if reminder_text:
            reminder_tokens_est += rem_tokens
        if msg_role == "tool":
            tool_msgs_tokens_est += msg_tokens
        elif idx < last_user_idx:
            history_tokens_est += max(0, msg_tokens - rem_tokens)
        elif idx == last_user_idx:
            current_user_tokens_est += max(0, msg_tokens - rem_tokens)
        else:
            tool_msgs_tokens_est += msg_tokens

        tool_calls = msg.get("tool_calls") or []
        tool_call_names = [
            str((tc.get("function") or {}).get("name") or "")
            for tc in tool_calls
            if isinstance(tc, dict)
        ]

        rendered_messages.append(
            {
                "index": idx,
                "role": msg_role,
                "name": str(msg.get("name") or ""),
                "chars": len(raw_text),
                "tokens_est": msg_tokens,
                "preview": _clip(body_without_reminder, _MAX_MESSAGE_PREVIEW),
                "has_reminder": bool(reminder_text),
                "reminder": _clip(reminder_text, _MAX_MESSAGE_PREVIEW) if reminder_text else "",
                "tool_calls": [n for n in tool_call_names if n],
                "is_current_turn": idx >= last_user_idx and last_user_idx >= 0,
            }
        )

    rendered_tools: list[dict[str, Any]] = []
    for schema in tool_schemas:
        fn = schema.get("function") if isinstance(schema, dict) else {}
        if not isinstance(fn, dict):
            continue
        wire_name = str(fn.get("name") or "")
        desc = bound_descriptors.get(wire_name)
        rendered_tools.append(
            {
                "wire_name": wire_name,
                "canonical_name": getattr(desc, "canonical_name", wire_name),
                "namespace": getattr(desc, "namespace", "cloud"),
                "read_only": bool(getattr(desc, "read_only", False)),
                "availability": getattr(desc, "availability", "always_on"),
                "schema_chars": len(json.dumps(schema, ensure_ascii=False)),
            }
        )

    total_wire_chars = len(
        json.dumps({"messages": wire_messages, "tools": tool_schemas}, ensure_ascii=False)
    )

    return {
        "ts": time.time(),
        "run_id": run_id,
        "request_id": request_id or "",
        "model": model,
        "role": role,
        "call_kind": call_kind,
        "env_fingerprint": env_fingerprint,
        "system_hash": system_hash,
        "tools_hash": tools_hash,
        "history_prefix_hash": history_prefix_hash,
        "history_count": len(history_msgs),
        "cache_status": cache_status,
        "cache_reason": cache_reason,
        "usage": {
            "prompt_tokens": int(turn_usage.get("prompt_tokens", 0) or 0),
            "cached_tokens": int(turn_usage.get("cached_tokens", 0) or 0),
            "cache_creation_tokens": int(turn_usage.get("cache_creation_tokens", 0) or 0),
            "completion_tokens": int(turn_usage.get("completion_tokens", 0) or 0),
            "total_tokens": int(turn_usage.get("total_tokens", 0) or 0),
            "cache_hit_ratio": float(turn_usage.get("cache_hit_ratio", 0.0) or 0.0),
            "estimated": bool(turn_usage.get("estimated", False)),
        },
        "budget": {
            "total_chars": total_wire_chars,
            "max_context_chars": int(budget_chars),
            "token_limit": int(token_limit),
            "context_window": int(context_window),
            "compact_trigger_tokens": int(compact_trigger_tokens),
        },
        "breakdown": {
            "system_tokens_est": system_tokens_est,
            "tools_tokens_est": tools_tokens_est,
            "history_tokens_est": history_tokens_est,
            "current_user_tokens_est": current_user_tokens_est,
            "reminder_tokens_est": reminder_tokens_est,
            "tool_messages_tokens_est": tool_msgs_tokens_est,
        },
        "system_prompt": {
            "chars": len(system_text_raw),
            "tokens_est": system_tokens_est,
            "preview": _clip(system_text_safe, _MAX_SYSTEM_PREVIEW),
        },
        "tools": rendered_tools,
        "messages": rendered_messages,
    }


def _empty_stats() -> dict[str, Any]:
    return {
        "calls": 0,
        "prompt_tokens": 0,
        "cached_tokens": 0,
        "cache_creation_tokens": 0,
        "completion_tokens": 0,
        "cache_hit_ratio": 0.0,
        "last_hit_ratio": 0.0,
        "last_prompt_tokens": 0,
        "last_cached_tokens": 0,
        "recent_ratios": [],
    }


class ContextDebugStore:
    """Bounded in-memory + latest-KV store of per-scope context debug snapshots."""

    def __init__(self, storage: Any | None = None, *, max_per_scope: int = _MAX_SNAPSHOTS_PER_SCOPE):
        self.storage = storage
        self.max_per_scope = max(1, int(max_per_scope))
        self._recent: dict[str, deque[dict[str, Any]]] = {}
        self._stats: dict[str, dict[str, Any]] = {}

    def latest_for(self, scope: str) -> dict[str, Any] | None:
        buf = self._recent.get(scope)
        return buf[-1] if buf else None

    async def record(self, scope: str, snapshot: dict[str, Any]) -> dict[str, Any]:
        buf = self._recent.get(scope)
        if buf is None:
            if len(self._recent) >= _MAX_SCOPES_IN_MEMORY:
                oldest = next(iter(self._recent))
                self._recent.pop(oldest, None)
                self._stats.pop(oldest, None)
            buf = deque(maxlen=self.max_per_scope)
            self._recent[scope] = buf
        buf.append(snapshot)

        usage = snapshot.get("usage") or {}
        prompt_t = int(usage.get("prompt_tokens", 0) or 0)
        cached_t = int(usage.get("cached_tokens", 0) or 0)
        create_t = int(usage.get("cache_creation_tokens", 0) or 0)
        comp_t = int(usage.get("completion_tokens", 0) or 0)
        last_ratio = float(usage.get("cache_hit_ratio", 0.0) or 0.0)

        stats = self._stats.get(scope) or _empty_stats()
        stats["calls"] += 1
        stats["prompt_tokens"] += prompt_t
        stats["cached_tokens"] += cached_t
        stats["cache_creation_tokens"] += create_t
        stats["completion_tokens"] += comp_t
        stats["last_hit_ratio"] = round(last_ratio, 4)
        stats["last_prompt_tokens"] = prompt_t
        stats["last_cached_tokens"] = cached_t
        stats["cache_hit_ratio"] = (
            round(min(1.0, stats["cached_tokens"] / stats["prompt_tokens"]), 4)
            if stats["prompt_tokens"] > 0
            else 0.0
        )
        recent = list(stats.get("recent_ratios") or [])
        recent.append(round(last_ratio, 4))
        stats["recent_ratios"] = recent[-_MAX_RECENT_RATIOS:]
        self._stats[scope] = stats

        if self.storage is not None:
            try:
                await self.storage.kv_set(
                    _DEBUG_KV_PREFIX + scope,
                    json.dumps({"latest": snapshot, "cache_stats": stats}, ensure_ascii=False),
                )
            except Exception:
                pass
        return dict(stats)

    @staticmethod
    def _compact_wire_payload(scope: str, items_newest_first: list[dict[str, Any]], stats: dict[str, Any]) -> dict[str, Any]:
        """Deduplicate identical System Prompt & Tool Schema blocks across
        recent multi-step snapshots so wire payloads stay small and fast.
        ``latest`` keeps full fields for backward compatibility; older entries
        omit duplicate ``system_prompt.preview`` / ``tools`` when present in
        ``shared_systems`` / ``shared_tools``.
        """
        if not items_newest_first:
            return {
                "scope": scope,
                "latest": None,
                "recent": [],
                "shared_systems": {},
                "shared_tools": {},
                "cache_stats": stats,
            }
        shared_systems: dict[str, dict[str, Any]] = {}
        shared_tools: dict[str, list[dict[str, Any]]] = {}
        wire_recent: list[dict[str, Any]] = []
        for idx, snap in enumerate(items_newest_first):
            sys_hash = str(snap.get("system_hash") or "")
            tools_hash = str(snap.get("tools_hash") or "")
            if sys_hash and sys_hash not in shared_systems and isinstance(snap.get("system_prompt"), dict):
                shared_systems[sys_hash] = snap["system_prompt"]
            if tools_hash and tools_hash not in shared_tools and isinstance(snap.get("tools"), list):
                shared_tools[tools_hash] = snap["tools"]
            if idx == 0:
                wire_recent.append(snap)
            else:
                slim = dict(snap)
                if sys_hash in shared_systems:
                    sp = snap.get("system_prompt") or {}
                    slim["system_prompt"] = {
                        "chars": sp.get("chars", 0),
                        "tokens_est": sp.get("tokens_est", 0),
                        "preview": "",
                        "shared": True,
                    }
                if tools_hash in shared_tools:
                    slim["tools"] = []
                    slim["tools_shared"] = True
                wire_recent.append(slim)
        return {
            "scope": scope,
            "latest": items_newest_first[0],
            "recent": wire_recent,
            "shared_systems": shared_systems,
            "shared_tools": shared_tools,
            "cache_stats": stats,
        }

    async def get(self, scope: str) -> dict[str, Any]:
        buf = self._recent.get(scope)
        if buf:
            items = list(reversed(buf))
            return self._compact_wire_payload(
                scope, items, dict(self._stats.get(scope) or _empty_stats()),
            )
        if self.storage is not None:
            try:
                raw = await self.storage.kv_get(_DEBUG_KV_PREFIX + scope)
                if raw:
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict) and isinstance(parsed.get("latest"), dict):
                        latest = parsed["latest"]
                        stats = parsed.get("cache_stats") if isinstance(parsed.get("cache_stats"), dict) else _empty_stats()
                        # Hydrate RAM cache on first cold read so subsequent tab switches do 0 disk I/O.
                        hydrated: deque[dict[str, Any]] = deque([latest], maxlen=self.max_per_scope)
                        self._recent[scope] = hydrated
                        self._stats[scope] = dict(stats)
                        return self._compact_wire_payload(scope, [latest], dict(stats))
            except Exception:
                pass
        return self._compact_wire_payload(scope, [], _empty_stats())
