"""Unified Conversation domain service shared across Web/Desktop and Feishu adapters.

Design invariants:
- Conversations live as first-class records in ``web_sessions`` (``local:web:<sid>``).
- Owner personal memory (preferences & semantic facts) stays shared via
  ``ContextHub.personal_scope("local:web:<sid>") -> "local"``.
- Per-session conversation history, ContextDebugStore snapshots, and WebSocket
  events remain strictly scoped to each session so Feishu chats never leak into
  Desktop's ``legacy`` or other open sessions.
- Dual-end sync uses server push in both directions (Feishu -> Desktop over
  ``/api/events`` WebSocket; Desktop -> Feishu via Feishu card push when an
  owner's active Feishu pointer matches the session), with zero polling and
  zero inbound feedback loops.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Any

from .sessions import title_text
from .types import ChannelMessage, Event, EventKind, sha256_text

logger = logging.getLogger(__name__)

_FEISHU_ACTIVE_SESSIONS_KEY = "conversations:feishu_active_sessions"
_FEISHU_CMD_RE = re.compile(r"^[\\/]+(new|now)(?:\s+(.*))?$", re.IGNORECASE | re.DOTALL)


def parse_feishu_command(text: str) -> tuple[str, str] | None:
    """Parse Feishu session commands accepting both ``\\`` and ``/`` prefixes.

    Supported commands:
    - ``\\new [optional title]`` / ``/new [optional title]``
    - ``\\now`` / ``/now``
    """
    stripped = (text or "").strip()
    match = _FEISHU_CMD_RE.match(stripped)
    if not match:
        return None
    verb = match.group(1).lower()
    arg = (match.group(2) or "").strip()
    if verb == "now" and arg:
        # Avoid hijacking ordinary text that merely starts with "/now ...".
        return None
    return verb, arg


class ConversationService:
    """Channel-agnostic conversation lifecycle, binding, timeline and sync push."""

    def __init__(self, app):
        self._app = app
        self._binding_lock = asyncio.Lock()

    # ------------------------------------------------------------------
    # Unified session CRUD
    # ------------------------------------------------------------------

    async def session_output(self, item: dict[str, Any]) -> dict[str, Any]:
        app = self._app
        activity = await app.storage.session_activity(item["runtime_session_id"], item["id"])
        pending = sum(r.session_id == item["runtime_session_id"] for r in app.engine.approvals.pending())
        return {**item, **activity, "pending_approvals": pending}

    async def list_sessions(self, cursor: str = "", limit: int = 30) -> dict[str, Any]:
        page = await self._app.storage.list_sessions(cursor, limit)
        page["items"] = [await self.session_output(item) for item in page["items"]]
        return page

    async def get_session(self, session_id: str) -> dict[str, Any]:
        return await self.session_output(await self._app.storage.get_session(session_id))

    async def create_session(
        self,
        *,
        title: str = "",
        source: str = "web",
    ) -> dict[str, Any]:
        clean_title = title.strip()
        if clean_title:
            clean_title = title_text(clean_title)
            created = await self._app.storage.create_session(
                title=clean_title,
                title_source="manual",
                source=source,
            )
        else:
            created = await self._app.storage.create_session(source=source)
        return await self.session_output(created)

    async def rename_session(self, session_id: str, title: str) -> dict[str, Any]:
        return await self.session_output(await self._app.storage.rename_session(session_id, title))

    async def session_messages(self, session_id: str, before: int = 0, limit: int = 50) -> dict[str, Any]:
        session = await self._app.storage.get_session(session_id)
        return await self._app.storage.message_page("local", session["chat_id"], before, limit)

    async def session_requests(self, session_id: str) -> dict[str, Any]:
        await self._app.storage.get_session(session_id)
        return {"items": await self._app.storage.chat_requests(session_id)}

    async def session_context_debug(self, session_id: str) -> dict[str, Any]:
        session = await self._app.storage.get_session(session_id)
        data = await self._app.engine.context_debug.get(session["runtime_session_id"])
        return {"session_id": session_id, **data}

    # ------------------------------------------------------------------
    # Feishu channel adapter <-> unified sessions
    # ------------------------------------------------------------------

    async def is_owner_feishu(self, message: ChannelMessage) -> bool:
        """Return True iff this Feishu private message belongs to the local owner."""
        if message.channel != "feishu" or message.is_group:
            return False
        scope = await self._app.context.resolve_scope(message)
        return scope == "local"

    async def _load_feishu_map(self) -> dict[str, dict[str, Any]]:
        raw = await self._app.storage.kv_get(_FEISHU_ACTIVE_SESSIONS_KEY)
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {}
        if not isinstance(parsed, dict):
            return {}
        return {
            str(k): dict(v)
            for k, v in parsed.items()
            if isinstance(k, str) and isinstance(v, dict) and isinstance(v.get("session_id"), str)
        }

    async def _save_feishu_map(self, mapping: dict[str, dict[str, Any]]) -> None:
        await self._app.storage.kv_set(
            _FEISHU_ACTIVE_SESSIONS_KEY,
            json.dumps(mapping, ensure_ascii=False),
        )

    async def resolve_feishu_session(self, open_id: str, chat_id: str) -> dict[str, Any]:
        """Return the owner's active unified session on Feishu, creating one if absent."""
        async with self._binding_lock:
            mapping = await self._load_feishu_map()
            entry = mapping.get(open_id)
            if entry:
                sid = str(entry.get("session_id") or "")
                try:
                    session = await self._app.storage.get_session(sid)
                    if chat_id and entry.get("chat_id") != chat_id:
                        entry["chat_id"] = chat_id
                        entry["updated_at"] = time.time()
                        mapping[open_id] = entry
                        await self._save_feishu_map(mapping)
                    return session
                except (LookupError, ValueError):
                    pass

            session = await self._app.storage.create_session(source="feishu")
            mapping[open_id] = {
                "session_id": session["id"],
                "chat_id": chat_id,
                "updated_at": time.time(),
            }
            await self._save_feishu_map(mapping)

        await self._notify_session_created(session)
        return session

    async def start_new_feishu_session(
        self,
        open_id: str,
        chat_id: str,
        title: str = "",
    ) -> dict[str, Any]:
        """Create a fresh unified session and bind the Feishu user's pointer to it."""
        clean_title = title.strip()[:120]
        if clean_title:
            clean_title = title_text(clean_title)
            session = await self._app.storage.create_session(
                title=clean_title,
                title_source="manual",
                source="feishu",
            )
        else:
            session = await self._app.storage.create_session(source="feishu")

        async with self._binding_lock:
            mapping = await self._load_feishu_map()
            mapping[open_id] = {
                "session_id": session["id"],
                "chat_id": chat_id,
                "updated_at": time.time(),
            }
            await self._save_feishu_map(mapping)

        await self._notify_session_created(session)
        return session

    async def describe_feishu_session(self, open_id: str, chat_id: str) -> str:
        """Format a concise status summary for Feishu ``\\now`` / ``/now``."""
        session = await self.resolve_feishu_session(open_id, chat_id)
        turns = await self._app.context._history(session["runtime_session_id"])
        source_label = "飞书" if session.get("source") == "feishu" else "桌面端"
        return (
            f"**当前对话**：{session['title']}\n"
            f"- 来源：{source_label}\n"
            f"- 当前上下文：{len(turns)} 轮（与桌面端同会话实时同步，个人记忆跨会话共享）\n"
            f"- 提示：发送 `\\new` 或 `/new`（可附标题）即可开启全新独立对话。"
        )

    async def feishu_sync_targets(self, session_id: str) -> list[tuple[str, str]]:
        """Return ``[(open_id, chat_id)]`` currently pointing at ``session_id``."""
        mapping = await self._load_feishu_map()
        targets: list[tuple[str, str]] = []
        for open_id, entry in mapping.items():
            if entry.get("session_id") == session_id:
                targets.append((open_id, str(entry.get("chat_id") or "")))
        return targets

    async def _notify_session_created(self, session: dict[str, Any]) -> None:
        await self._app.bus.publish(
            Event(
                EventKind.lifecycle,
                {
                    "component": "conversations",
                    "op": "session_created",
                    "web_session_id": session["id"],
                    "source": session.get("source", "web"),
                    "title": session.get("title", "新对话"),
                },
                session_id=session["runtime_session_id"],
            )
        )

    # ------------------------------------------------------------------
    # Unified timeline recording & dual-end server push
    # ------------------------------------------------------------------

    async def record_feishu_turn_in(
        self,
        session: dict[str, Any],
        message: ChannelMessage,
    ) -> int | None:
        """Persist a Feishu owner inbound turn into the unified session & push to WS."""
        msg_key = f"unified-in:{message.msg_key}" if message.msg_key else ""
        msg_id = await self._app.storage.record_session_message(
            session["id"],
            direction="in",
            sender_id=f"feishu:{message.sender_id}" if message.sender_id else "feishu-user",
            text=message.text,
            raw={"source_channel": "feishu", "feishu_chat_id": message.chat_id, **dict(message.raw or {})},
            msg_key=msg_key,
            ts=message.ts,
        )
        if msg_id is not None:
            await self._app.bus.publish(
                Event(
                    EventKind.message_in,
                    {
                        "channel": "feishu",
                        "source_channel": "feishu",
                        "chat_id": session["chat_id"],
                        "sender_id": message.sender_id,
                        "text": message.text,
                        "message_id": msg_id,
                        "web_session_id": session["id"],
                        "content_hash": sha256_text(message.text),
                    },
                    session_id=session["runtime_session_id"],
                )
            )
        return msg_id

    async def record_feishu_turn_out(
        self,
        session: dict[str, Any],
        text: str,
        *,
        run_id: str = "",
    ) -> int | None:
        """Persist a Feishu owner outbound reply into the unified session & push to WS."""
        msg_id = await self._app.storage.record_session_message(
            session["id"],
            direction="out",
            sender_id="self",
            text=text,
            raw={"source_channel": "feishu", "run_id": run_id},
            run_id=run_id or None,
        )
        if msg_id is not None:
            await self._app.bus.publish(
                Event(
                    EventKind.message_out,
                    {
                        "channel": "feishu",
                        "source_channel": "feishu",
                        "chat_id": session["chat_id"],
                        "text": text,
                        "message_id": msg_id,
                        "run_id": run_id or None,
                        "web_session_id": session["id"],
                        "content_hash": sha256_text(text),
                    },
                    run_id=run_id or None,
                    session_id=session["runtime_session_id"],
                )
            )
        return msg_id

    async def push_desktop_turn_to_feishu(
        self,
        session_id: str,
        user_text: str,
        reply_text: str,
        *,
        run_id: str = "",
    ) -> None:
        """Push a Desktop-originated turn to Feishu if an owner's active Feishu session matches."""
        app = self._app
        if not getattr(app, "feishu", None) or not app.config.feishu.enabled:
            return
        targets = await self.feishu_sync_targets(session_id)
        if not targets:
            return
        try:
            session = await app.storage.get_session(session_id)
        except (LookupError, ValueError):
            return

        snippet = " ".join(user_text.split())
        if len(snippet) > 120:
            snippet = snippet[:120] + "…"
        sync_body = f"> **桌面端提问**：{snippet}\n\n{reply_text}"
        card_title = f"桌面端同步 · {session.get('title') or '对话'}"

        for open_id, cached_chat_id in targets:
            receive_id = cached_chat_id
            receive_type = "chat_id"
            if not receive_id:
                receive_id, receive_type = app.feishu.target_for_admin(open_id)
            if not receive_id:
                continue
            try:
                await app.feishu.send(
                    receive_id,
                    sync_body,
                    receive_id_type=receive_type,
                    title=card_title,
                    association={
                        "run_id": run_id or None,
                        "sync_from": "local",
                        "web_session_id": session_id,
                    },
                )
            except Exception as exc:
                logger.warning("Desktop->Feishu sync push failed for %s: %s", open_id, type(exc).__name__)
