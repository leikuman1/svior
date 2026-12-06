"""Web sessions, chat request lifecycle and channel message persistence."""
from __future__ import annotations

import sqlite3
from typing import Optional

from ..types import to_json
from .base import _TERMINAL_SQL, _now, _transaction


_SESSION_COLUMNS = (
    "id",
    "title",
    "title_source",
    "created_at",
    "updated_at",
    "runtime_session_id",
    "chat_id",
    "source",
)
_SESSION_SELECT = ", ".join(_SESSION_COLUMNS)


class SessionStorageMixin:
    @staticmethod
    def _session_row(row) -> dict:
        data = dict(zip(_SESSION_COLUMNS, row))
        data.setdefault("source", "web")
        return data

    async def get_session(self, session_id: str) -> dict:
        from ..sessions import session_route

        session_route(session_id)

        def fn(c):
            row = c.execute(f"SELECT {_SESSION_SELECT} FROM web_sessions WHERE id=?", (session_id,)).fetchone()
            if row is None:
                raise LookupError("会话不存在")
            return self._session_row(row)

        return await self._run(fn)

    async def create_session(
        self,
        *,
        title: str = "新对话",
        title_source: str = "default",
        source: str = "web",
    ) -> dict:
        from ..sessions import session_route, title_text
        from ..types import new_id

        clean_source = source if source in {"web", "feishu"} else "web"
        clean_title = title_text(title) if title_source == "manual" else (title.strip() or "新对话")
        clean_title_source = "manual" if title_source == "manual" else "default"
        sid, stamp = new_id("session"), _now()
        chat, runtime = session_route(sid)

        def fn(c):
            c.execute(
                "INSERT INTO web_sessions"
                "(id, title, title_source, created_at, updated_at, runtime_session_id, chat_id, source)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (sid, clean_title, clean_title_source, stamp, stamp, runtime, chat, clean_source),
            )

        await self._run(fn)
        return await self.get_session(sid)

    async def rename_session(self, session_id: str, title: str) -> dict:
        from ..sessions import title_text

        title = title_text(title)
        await self.get_session(session_id)
        await self._run(
            lambda c: c.execute(
                "UPDATE web_sessions SET title=?,title_source='manual' WHERE id=?",
                (title, session_id),
            )
        )
        return await self.get_session(session_id)

    async def list_sessions(self, cursor: str = "", limit: int = 30) -> dict:
        from ..sessions import decode_cursor, encode_cursor, page_limit

        boundary, limit = decode_cursor(cursor), page_limit(limit)

        def fn(c):
            condition, args = "", []
            if boundary:
                condition = " WHERE (updated_at,id)<(?,?)"
                args.extend(boundary)
            rows = c.execute(
                f"SELECT {_SESSION_SELECT} FROM web_sessions" + condition + " ORDER BY updated_at DESC,id DESC LIMIT ?",
                (*args, limit + 1),
            ).fetchall()
            items = [self._session_row(row) for row in rows[:limit]]
            return {
                "items": items,
                "next_cursor": encode_cursor(items[-1]["updated_at"], items[-1]["id"]) if len(rows) > limit else "",
            }

        return await self._run(fn)

    async def record_session_message(
        self,
        session_id: str,
        *,
        direction: str,
        sender_id: str,
        text: str,
        raw: Optional[dict] = None,
        run_id: str | None = None,
        msg_key: str = "",
        ts: Optional[float] = None,
    ) -> int | None:
        """Append a channel-adapter message into a unified session timeline."""
        from ..sessions import first_title

        def fn(c: sqlite3.Connection) -> int | None:
            with _transaction(c):
                row = c.execute("SELECT chat_id FROM web_sessions WHERE id=?", (session_id,)).fetchone()
                if row is None:
                    raise LookupError("会话不存在")
                stamp = ts if ts is not None else _now()
                try:
                    message_id = c.execute(
                        "INSERT INTO messages(ts, channel, chat_id, sender_id, direction,"
                        " text, msg_key, raw, run_id) VALUES (?,'local',?,?,?,?,?,?,?)",
                        (
                            stamp,
                            row[0],
                            sender_id,
                            direction,
                            text,
                            msg_key or None,
                            to_json(raw or {}),
                            run_id,
                        ),
                    ).lastrowid
                except sqlite3.IntegrityError:
                    return None
                if direction == "in" and text.strip():
                    c.execute(
                        "UPDATE web_sessions SET title=?,title_source='first_text'"
                        " WHERE id=? AND title_source='default'",
                        (first_title(text), session_id),
                    )
                return int(message_id)

        return await self._run(fn)

    @staticmethod
    def _request_row(row) -> dict:
        result = dict(
            zip(
                (
                    "id",
                    "session_id",
                    "client_request_id",
                    "message_id",
                    "text",
                    "state",
                    "run_id",
                    "error",
                    "created_at",
                    "updated_at",
                ),
                row,
            )
        )
        result["request_id"] = result["id"]
        return result

    async def accept_chat(self, session_id: str, text: str, client_request_id: str) -> tuple[dict, bool]:
        from ..sessions import first_title
        from ..types import new_id

        def fn(c):
            with _transaction(c):
                session = c.execute("SELECT chat_id FROM web_sessions WHERE id=?", (session_id,)).fetchone()
                if session is None:
                    raise LookupError("会话不存在")
                row = c.execute(
                    "SELECT * FROM chat_requests WHERE session_id=? AND client_request_id=?",
                    (session_id, client_request_id),
                ).fetchone()
                if row:
                    item = self._request_row(row)
                    if item["text"] != text:
                        raise ValueError("请求 ID 已用于不同的消息")
                    return item, False
                if c.execute(
                    "SELECT 1 FROM chat_requests WHERE session_id=? AND state IN ('queued','running','waiting_approval')",
                    (session_id,),
                ).fetchone():
                    raise ValueError("当前会话已有聊天请求正在执行")
                rid, stamp = new_id("request"), _now()
                message_id = c.execute(
                    "INSERT INTO messages(ts,channel,chat_id,sender_id,direction,text,raw,request_id)"
                    " VALUES (?,'local',?,'local-user','in',?,'{}',?)",
                    (stamp, session[0], text, rid),
                ).lastrowid
                c.execute(
                    "INSERT INTO chat_requests VALUES (?,?,?,?,?,'queued',NULL,'',?,?)",
                    (rid, session_id, client_request_id, message_id, text, stamp, stamp),
                )
                c.execute(
                    "UPDATE web_sessions SET title=?,title_source='first_text' WHERE id=? AND title_source='default'",
                    (first_title(text), session_id),
                )
                return self._request_row(c.execute("SELECT * FROM chat_requests WHERE id=?", (rid,)).fetchone()), True

        return await self._run(fn)

    async def get_chat_request_by_client(self, session_id: str, client_request_id: str) -> dict | None:
        def fn(c):
            row = c.execute(
                "SELECT * FROM chat_requests WHERE session_id=? AND client_request_id=?",
                (session_id, client_request_id),
            ).fetchone()
            return self._request_row(row) if row else None

        return await self._run(fn)

    async def chat_requests(self, session_id: str) -> list[dict]:
        def fn(c):
            rows = c.execute(
                "SELECT * FROM chat_requests WHERE session_id=? ORDER BY created_at DESC,id DESC LIMIT 100",
                (session_id,),
            ).fetchall()
            return [self._request_row(row) for row in rows]

        return await self._run(fn)

    async def update_chat_request(
        self,
        request_id: str,
        state: str,
        run_id: str | None = None,
        error: str = "",
    ) -> None:
        from ..sessions import CHAT_STATES

        if state not in CHAT_STATES:
            raise ValueError("无效的聊天状态")

        def fn(c):
            with _transaction(c):
                c.execute(
                    "UPDATE chat_requests SET state=?,run_id=coalesce(?,run_id),error=?,updated_at=?"
                    " WHERE id=? AND state IN ('queued','running','waiting_approval')",
                    (state, run_id, error, _now(), request_id),
                )
                if run_id:
                    c.execute("UPDATE messages SET run_id=? WHERE request_id=? AND run_id IS NULL", (run_id, request_id))

        await self._run(fn)

    async def link_chat_task(self, request_id: str, task_id: str) -> None:
        await self._run(lambda c: c.execute("UPDATE messages SET task_id=? WHERE request_id=?", (task_id, request_id)))

    async def interrupt_chats(self) -> int:
        def fn(c):
            return c.execute(
                "UPDATE chat_requests SET state='interrupted',error='聊天已中断，请作为新请求重试。',updated_at=?"
                " WHERE state IN ('queued','running','waiting_approval')",
                (_now(),),
            ).rowcount

        return await self._run(fn)

    async def session_activity(self, runtime: str, session_id: str) -> dict:
        def fn(c):
            active = c.execute(
                "SELECT count(*) FROM chat_requests WHERE session_id=? AND state IN ('queued','running','waiting_approval')",
                (session_id,),
            ).fetchone()[0]
            tasks = c.execute(
                f"SELECT count(*) FROM tasks WHERE session_id=? AND state NOT IN ({_TERMINAL_SQL})",
                (runtime,),
            ).fetchone()[0]
            return {"active_requests": active, "active_tasks": tasks}

        return await self._run(fn)

    async def message_page(self, channel: str, chat_id: str, before: int = 0, limit: int = 50) -> dict:
        from ..sessions import page_limit

        limit = page_limit(limit)
        if isinstance(before, bool) or not isinstance(before, int) or not 0 <= before <= 2**63 - 1:
            raise ValueError("无效的消息游标")

        def fn(c):
            rows = c.execute(
                "SELECT m.id,m.ts,m.sender_id,m.direction,m.text,m.request_id,m.task_id,m.run_id,"
                "coalesce(r.state,'completed') FROM messages m LEFT JOIN chat_requests r ON r.id=m.request_id"
                " WHERE m.channel=? AND m.chat_id=? AND (?=0 OR m.id<?) ORDER BY m.id DESC LIMIT ?",
                (channel, chat_id, before, before, limit + 1),
            ).fetchall()
            items = [
                dict(zip(("id", "ts", "sender_id", "direction", "text", "request_id", "task_id", "run_id", "state"), row))
                for row in reversed(rows[:limit])
            ]
            for item in items:
                item["role"] = "user" if item["direction"] == "in" else "assistant"
            return {"items": items, "next_cursor": items[0]["id"] if len(rows) > limit else ""}

        return await self._run(fn)

    async def add_message(
        self,
        channel: str,
        chat_id: str,
        sender_id: str,
        direction: str,
        text: str,
        msg_key: str = "",
        raw: Optional[dict] = None,
        ts: Optional[float] = None,
        request_id: str | None = None,
        task_id: str | None = None,
        run_id: str | None = None,
    ) -> bool:
        """Returns False when ``msg_key`` was already stored (duplicate)."""

        def fn(c: sqlite3.Connection) -> bool:
            try:
                c.execute(
                    "INSERT INTO messages(ts, channel, chat_id, sender_id, direction,"
                    " text, msg_key, raw, request_id, task_id, run_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        ts if ts is not None else _now(),
                        channel,
                        chat_id,
                        sender_id,
                        direction,
                        text,
                        msg_key or None,
                        to_json(raw or {}),
                        request_id,
                        task_id,
                        run_id,
                    ),
                )
                c.commit()
                return True
            except sqlite3.IntegrityError:
                return False

        return await self._run(fn)

    async def recent_messages(self, channel: str, chat_id: str, limit: int = 50):
        def fn(c: sqlite3.Connection):
            rows = c.execute(
                "SELECT ts, sender_id, direction, text FROM messages"
                " WHERE channel=? AND chat_id=? ORDER BY id DESC LIMIT ?",
                (channel, chat_id, limit),
            ).fetchall()
            return [
                {"ts": r[0], "sender_id": r[1], "direction": r[2], "text": r[3]}
                for r in reversed(rows)
            ]

        return await self._run(fn)
