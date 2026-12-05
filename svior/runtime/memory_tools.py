"""Scope-bound memory tools allowing strong models to manage long-term memory.

Unlike regex extraction, the model decides when to search, save, or revoke
memories. Scope boundaries, layer allowlists, and character budgets remain
strictly enforced by the runtime bearing layer.
"""
from __future__ import annotations

import json
from typing import Iterable

from ..types import MemoryLayer

MEMORY_TOOLS = frozenset({"memory_search", "memory_save", "memory_revoke"})
_WRITABLE_LAYERS = frozenset({
    MemoryLayer.preference.value,
    MemoryLayer.semantic_fact.value,
    MemoryLayer.task_summary.value,
})
_MAX_CONTENT_CHARS = 2000


def memory_tool_specs(names: set[str]) -> list[dict]:
    specs = {
        "memory_search": (
            "Search long-term memory in the current allowed scopes. "
            "Use this on demand when prior facts, preferences, or task summaries are relevant. "
            "Check scope_total and exhausted in the response before repeating searches.",
            {
                "query": {"type": "string", "description": "Search query text."},
                "layers": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional subset of layers: preference, semantic_fact, task_summary.",
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum records to return (1-20, default 8).",
                },
            },
            ["query"],
        ),
        "memory_save": (
            "Persist a durable user preference, stable fact, or concise task summary "
            "to long-term memory. Only store verified, lasting user or project information worth remembering. "
            "Never store transient runtime state such as device online/offline status, paired device or "
            "MCP tool availability, or temporary connection errors; the runtime tracks those automatically.",
            {
                "content": {"type": "string", "description": "Concise text to remember (max 2000 chars)."},
                "layer": {
                    "type": "string",
                    "enum": ["preference", "semantic_fact", "task_summary"],
                    "description": "Target memory layer (default: semantic_fact).",
                },
                "note": {"type": "string", "description": "Optional short provenance note."},
            },
            ["content"],
        ),
        "memory_revoke": (
            "Delete an outdated, incorrect, or user-retracted memory record by its exact ID "
            "(returned by memory_search or memory_save).",
            {
                "memory_id": {"type": "string", "description": "Exact memory record ID to revoke."},
                "reason": {"type": "string", "description": "Short reason for revocation."},
            },
            ["memory_id"],
        ),
    }
    return [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": desc,
                "parameters": {
                    "type": "object",
                    "properties": props,
                    "required": required,
                    "additionalProperties": False,
                },
            },
        }
        for name, (desc, props, required) in specs.items()
        if name in names
    ]


class MemoryToolRunner:
    """Executes memory tools within caller-bound scope and layer constraints."""

    def __init__(
        self,
        memory,
        *,
        scope: str,
        personal_scope: str | None = None,
        extra_scopes: Iterable[str] = (),
        allowed_layers: Iterable[str] | None = None,
        max_recall_chars: int = 6000,
        session_id: str = "",
        run_id: str = "",
    ):
        self.memory = memory
        self.scope = scope
        self.personal_scope = personal_scope or scope
        self.read_scopes = list(dict.fromkeys([scope, *extra_scopes]))
        self.writable_scopes = frozenset({self.scope, self.personal_scope})
        if allowed_layers is None:
            self.allowed_layers = frozenset(layer.value for layer in MemoryLayer)
        else:
            self.allowed_layers = frozenset(str(layer) for layer in allowed_layers)
        self.max_recall_chars = max(256, min(int(max_recall_chars), 32_000))
        self.session_id = session_id
        self.run_id = run_id

    async def execute(self, name: str, args: dict) -> str:
        if name == "memory_search":
            return await self._search(args)
        if name == "memory_save":
            return await self._save(args)
        if name == "memory_revoke":
            return await self._revoke(args)
        raise ValueError(f"Unknown memory tool: {name}")

    async def _search(self, args: dict) -> str:
        query = args.get("query")
        if not isinstance(query, str) or not query.strip():
            raise ValueError("query must be a nonempty string.")
        raw_layers = args.get("layers")
        if raw_layers is not None:
            if not isinstance(raw_layers, list) or any(not isinstance(x, str) for x in raw_layers):
                raise ValueError("layers must be a list of strings.")
            layers = [layer for layer in raw_layers if layer in self.allowed_layers]
        else:
            layers = [
                layer
                for layer in ("preference", "semantic_fact", "task_summary")
                if layer in self.allowed_layers
            ]
        if not layers:
            return json.dumps({"results": [], "count": 0, "scope_total": 0, "exhausted": True}, ensure_ascii=False)

        raw_limit = args.get("limit", 8)
        if isinstance(raw_limit, bool) or not isinstance(raw_limit, int):
            raise ValueError("limit must be an integer.")
        limit = max(1, min(raw_limit, 20))

        search_targets: list[tuple[str, list[str]]] = [
            (source_scope, layers) for source_scope in self.read_scopes
        ]
        if self.personal_scope not in self.read_scopes:
            profile_layers = [layer for layer in ("preference", "semantic_fact") if layer in layers]
            if profile_layers:
                search_targets.append((self.personal_scope, profile_layers))

        # Count unique active records across allowed scopes/layers so the model
        # knows immediately when memory is empty or fully returned.
        all_candidate_ids: set[str] = set()
        for source_scope, target_layers in search_targets:
            target_set = set(target_layers)
            for rec in await self.memory.list(scope=source_scope):
                if rec.layer.value in target_set:
                    all_candidate_ids.add(rec.id)
        scope_total = len(all_candidate_ids)

        if scope_total == 0:
            return json.dumps(
                {"results": [], "count": 0, "scope_total": 0, "exhausted": True},
                ensure_ascii=False,
            )

        results: list[dict] = []
        seen_ids: set[str] = set()
        remaining = self.max_recall_chars
        for source_scope, target_layers in search_targets:
            if remaining <= 0 or len(results) >= limit:
                break
            records = await self.memory.recall(
                query, scope=source_scope, layers=target_layers, limit=limit
            )
            for record in records:
                if record.id in seen_ids or len(results) >= limit:
                    continue
                content = record.content[:remaining]
                if not content:
                    break
                seen_ids.add(record.id)
                results.append(
                    {
                        "id": record.id,
                        "layer": record.layer.value,
                        "scope": record.scope,
                        "content": content,
                        "retrieval_method": record.meta.get("retrieval_method", ""),
                    }
                )
                remaining -= len(content)
                if remaining <= 0:
                    break
        exhausted = len(results) >= scope_total
        return json.dumps(
            {
                "results": results,
                "count": len(results),
                "scope_total": scope_total,
                "exhausted": exhausted,
            },
            ensure_ascii=False,
        )

    async def _save(self, args: dict) -> str:
        content = args.get("content")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("content must be a nonempty string.")
        content = content.strip()
        if len(content) > _MAX_CONTENT_CHARS:
            raise ValueError(f"content exceeds {_MAX_CONTENT_CHARS} characters.")
        layer = args.get("layer", MemoryLayer.semantic_fact.value)
        if not isinstance(layer, str) or layer not in _WRITABLE_LAYERS:
            raise ValueError("layer must be one of: preference, semantic_fact, task_summary.")
        if layer not in self.allowed_layers:
            raise PermissionError(f"Memory layer '{layer}' is not permitted by policy.")
        note = args.get("note", "")
        if not isinstance(note, str):
            raise ValueError("note must be a string.")

        target_scope = (
            self.personal_scope
            if layer in (MemoryLayer.preference.value, MemoryLayer.semantic_fact.value)
            else self.scope
        )
        meta = {
            "source": "agent_tool",
            "method": "model_managed",
            "session_id": self.session_id,
            "run_id": self.run_id,
        }
        if note.strip():
            meta["note"] = note.strip()[:200]
        record = await self.memory.add(content, MemoryLayer(layer), target_scope, meta)
        return json.dumps(
            {
                "saved": True,
                "id": record.id,
                "layer": record.layer.value,
                "scope": record.scope,
            },
            ensure_ascii=False,
        )

    async def _revoke(self, args: dict) -> str:
        memory_id = args.get("memory_id")
        if not isinstance(memory_id, str) or not memory_id.strip():
            raise ValueError("memory_id must be a nonempty string.")
        memory_id = memory_id.strip()
        record = await self.memory.storage.get_memory(memory_id)
        if record is None:
            raise ValueError("Memory record not found.")
        if record.scope not in self.writable_scopes:
            raise PermissionError("Cannot revoke memory outside the active scope.")
        if record.layer.value not in self.allowed_layers:
            raise PermissionError("Cannot revoke memory in a disallowed layer.")
        await self.memory.revoke(memory_id)
        return json.dumps({"revoked": True, "id": memory_id}, ensure_ascii=False)
