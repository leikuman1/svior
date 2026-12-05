"""Persistence: one SQLite database (WAL) + FTS5 full-text index.

All public methods are async (executed via ``asyncio.to_thread`` under a
re-entrant lock) so any asyncio component can call storage without
blocking the loop. Schema is created idempotently in ``init()``.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import struct
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Optional

from .types import (
    Artifact,
    Event,
    EventKind,
    MemoryLayer,
    MemoryRecord,
    Run,
    RunState,
    Task,
    TaskState,
    to_json,
)

RECOVERY_OWNER = "recovery"
TERMINAL_TASK_STATES = (
    TaskState.accepted,
    TaskState.failed,
    TaskState.cancelled,
    TaskState.takeover,
)
CLAIMABLE_TASK_STATES = (
    TaskState.created, TaskState.queued, TaskState.rework, TaskState.planned,
    TaskState.leased, TaskState.executing, TaskState.reviewing,
)
_TERMINAL_VALUES = tuple(s.value for s in TERMINAL_TASK_STATES)
_TERMINAL_SQL = ", ".join(f"'{s}'" for s in _TERMINAL_VALUES)
_CLAIMABLE_VALUES = tuple(s.value for s in CLAIMABLE_TASK_STATES)
_CLAIMABLE_SQL = ", ".join(f"'{s}'" for s in _CLAIMABLE_VALUES)
_TASK_COLUMNS = (
    "id", "title", "goal", "acceptance", "state", "created_at", "updated_at",
    "attempts", "max_rework", "origin", "session_id", "workspace", "result",
    "dedupe_key", "claim_owner", "claim_generation",
)
_TASK_SELECT = ", ".join(_TASK_COLUMNS)
_TASK_MARKS = ", ".join("?" for _ in _TASK_COLUMNS)

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,
    task_id TEXT,
    run_id TEXT,
    session_id TEXT,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_kind ON events(kind, id);
CREATE INDEX IF NOT EXISTS idx_events_task ON events(task_id, id);

CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    goal TEXT NOT NULL DEFAULT '',
    acceptance TEXT NOT NULL DEFAULT '[]',
    state TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    max_rework INTEGER NOT NULL DEFAULT 1,
    origin TEXT NOT NULL DEFAULT '{}',
    session_id TEXT,
    workspace TEXT,
    result TEXT NOT NULL DEFAULT '{}',
    dedupe_key TEXT,
    claim_owner TEXT,
    claim_generation INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_tasks_state ON tasks(state, updated_at);

CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    state TEXT NOT NULL,
    started_at REAL,
    ended_at REAL,
    result TEXT NOT NULL DEFAULT '{}',
    artifacts TEXT NOT NULL DEFAULT '[]',
    worker TEXT NOT NULL DEFAULT '',
    token_usage TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_runs_task ON runs(task_id, started_at);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    channel TEXT NOT NULL,
    chat_id TEXT NOT NULL,
    sender_id TEXT NOT NULL,
    direction TEXT NOT NULL,             -- in | out
    text TEXT NOT NULL DEFAULT '',
    msg_key TEXT,
    raw TEXT NOT NULL DEFAULT '{}'
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_dedup ON messages(msg_key)
    WHERE msg_key IS NOT NULL AND msg_key != '';
CREATE INDEX IF NOT EXISTS idx_messages_chat ON messages(channel, chat_id, id);

CREATE TABLE IF NOT EXISTS memories (
    id TEXT PRIMARY KEY,
    layer TEXT NOT NULL,
    scope TEXT NOT NULL DEFAULT 'global',
    content TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    meta TEXT NOT NULL DEFAULT '{}',
    embedding BLOB,
    created_at REAL NOT NULL,
    last_hit_at REAL NOT NULL,
    hits INTEGER NOT NULL DEFAULT 0,
    weight REAL NOT NULL DEFAULT 1.0
);
CREATE INDEX IF NOT EXISTS idx_memories_layer ON memories(layer, scope);

CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
    content,
    memid UNINDEXED
);

CREATE TABLE IF NOT EXISTS receipts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,
    target TEXT NOT NULL DEFAULT '',
    content_hash TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

_TASK_INDEXES = f"""
CREATE UNIQUE INDEX IF NOT EXISTS idx_tasks_dedupe ON tasks(dedupe_key)
    WHERE dedupe_key IS NOT NULL AND dedupe_key != '';
CREATE INDEX IF NOT EXISTS idx_tasks_claimable
    ON tasks(created_at, id)
    WHERE claim_owner IS NULL AND state IN ({_CLAIMABLE_SQL});
CREATE INDEX IF NOT EXISTS idx_tasks_recovery
    ON tasks(claim_owner, created_at, id)
    WHERE state NOT IN ({_TERMINAL_SQL});
"""

_HARD_DELETE_TRIGGERS = """
CREATE TRIGGER IF NOT EXISTS memories_fts_ai AFTER INSERT ON memories BEGIN
    INSERT INTO memories_fts(rowid, content, memid) VALUES (new.rowid, new.content, new.id);
END;
CREATE TRIGGER IF NOT EXISTS memories_fts_ad AFTER DELETE ON memories BEGIN
    DELETE FROM memories_fts WHERE rowid = old.rowid;
END;
CREATE TRIGGER IF NOT EXISTS memories_fts_au AFTER UPDATE OF content ON memories BEGIN
    DELETE FROM memories_fts WHERE rowid = old.rowid;
    INSERT INTO memories_fts(rowid, content, memid) VALUES (new.rowid, new.content, new.id);
END;
"""


class ClaimLost(RuntimeError):
    """A guarded write found a stale claim, missing task, or terminal task."""

    def __init__(self, task_id: str, reason: str = "claim is stale or task is terminal"):
        super().__init__(f"{task_id}: {reason}")
        self.task_id = task_id


def _state_value(state: TaskState | str) -> str:
    return state.value if isinstance(state, TaskState) else str(state)


def _json_value(value: Any) -> str:
    return value if isinstance(value, str) else to_json(value)


def _task_values(task: Task) -> tuple[Any, ...]:
    return (
        task.id, task.title, task.goal, to_json(task.acceptance),
        _state_value(task.state), task.created_at, task.updated_at,
        task.attempts, task.max_rework, to_json(task.origin),
        task.session_id, task.workspace, to_json(task.result),
        task.dedupe_key or None, task.claim_owner,
        int(task.claim_generation or 0),
    )


def _task_update_values(
    task: Task, owner: Optional[str], generation: int,
) -> tuple[Any, ...]:
    return (
        task.title, task.goal, to_json(task.acceptance),
        _state_value(task.state), task.updated_at, task.attempts,
        task.max_rework, to_json(task.origin), task.session_id,
        task.workspace, to_json(task.result), owner, generation,
    )


def _write_kv(c: sqlite3.Connection, key: str, value: str) -> None:
    c.execute(
        "INSERT INTO kv(key, value) VALUES (?,?)"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value),
    )


def _write_run(c: sqlite3.Connection, run: Run) -> None:
    c.execute(
        "INSERT INTO runs(id, task_id, state, started_at, ended_at, result,"
        " artifacts, worker, token_usage) VALUES (?,?,?,?,?,?,?,?,?)"
        " ON CONFLICT(id) DO UPDATE SET state=excluded.state,"
        " started_at=excluded.started_at, ended_at=excluded.ended_at,"
        " result=excluded.result, artifacts=excluded.artifacts,"
        " worker=excluded.worker, token_usage=excluded.token_usage",
        (run.id, run.task_id, run.state.value, run.started_at, run.ended_at,
         to_json(run.result), to_json(run.artifacts), run.worker,
         to_json(run.token_usage)),
    )


@contextmanager
def _transaction(c: sqlite3.Connection):
    c.execute("BEGIN IMMEDIATE")
    try:
        yield
        c.commit()
    except BaseException:
        try:
            c.rollback()
        except sqlite3.Error:
            pass
        raise


def _resolve_claim(
    task_id: Optional[str], expected_owner: Optional[str],
    expected_generation: int,
) -> Optional[tuple[str, Optional[str], int]]:
    if task_id is None:
        return None
    return task_id, expected_owner, int(expected_generation or 0)


def _assert_claim(
    c: sqlite3.Connection, guard: tuple[str, Optional[str], int],
) -> None:
    task_id, owner, generation = guard
    row = c.execute(
        "SELECT claim_owner, claim_generation, state FROM tasks WHERE id=?",
        (task_id,),
    ).fetchone()
    if row is None:
        raise ClaimLost(task_id, "task not found")
    if row[0] != owner or row[1] != generation or row[2] in _TERMINAL_VALUES:
        raise ClaimLost(task_id)


def pack_floats(vec: list[float]) -> bytes:
    return struct.pack(f"<{len(vec)}f", *vec)


def unpack_floats(blob: bytes) -> list[float]:
    n = len(blob) // 4
    return list(struct.unpack(f"<{n}f", blob[: n * 4]))


class Storage:
    """Async facade over a single sqlite3 connection."""

    def __init__(self, db_path: str | Path):
        self.path = str(db_path)
        self._lock = threading.RLock()
        self._conn: Optional[sqlite3.Connection] = None
        self._context_versions: dict[str, int] = {}

    # -- lifecycle ---------------------------------------------------------
    async def init(self) -> None:
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(self._init_sync)

    def _init_sync(self) -> None:
        with self._lock:
            conn = sqlite3.connect(self.path, check_same_thread=False)
            conn.isolation_level = None
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(SCHEMA)
            self._migrate_sync(conn)
            conn.executescript(_HARD_DELETE_TRIGGERS)
            conn.commit()
            self._conn = conn

    @staticmethod
    def _migrate_sync(c: sqlite3.Connection) -> None:
        columns = {row[1] for row in c.execute("PRAGMA table_info(tasks)")}
        if "dedupe_key" not in columns:
            c.execute("ALTER TABLE tasks ADD COLUMN dedupe_key TEXT")
        if "claim_owner" not in columns:
            c.execute("ALTER TABLE tasks ADD COLUMN claim_owner TEXT")
        if "claim_generation" not in columns:
            c.execute(
                "ALTER TABLE tasks ADD COLUMN claim_generation"
                " INTEGER NOT NULL DEFAULT 0")
        c.executescript(_TASK_INDEXES)
        columns = {row[1] for row in c.execute("PRAGMA table_info(messages)")}
        for name in ("request_id", "task_id", "run_id"):
            if name not in columns:
                c.execute(f"ALTER TABLE messages ADD COLUMN {name} TEXT")
        c.executescript("""
            CREATE TABLE IF NOT EXISTS context_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scope TEXT NOT NULL,
                kind TEXT NOT NULL,
                payload TEXT NOT NULL,
                ts REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_context_entries_scope ON context_entries(scope, id);
            CREATE TABLE IF NOT EXISTS web_sessions (
                id TEXT PRIMARY KEY, title TEXT NOT NULL, title_source TEXT NOT NULL,
                created_at REAL NOT NULL, updated_at REAL NOT NULL,
                runtime_session_id TEXT NOT NULL UNIQUE, chat_id TEXT NOT NULL UNIQUE
            );
            CREATE INDEX IF NOT EXISTS idx_web_sessions_activity ON web_sessions(updated_at DESC,id DESC);
            CREATE TABLE IF NOT EXISTS chat_requests (
                id TEXT PRIMARY KEY, session_id TEXT NOT NULL, client_request_id TEXT NOT NULL,
                message_id INTEGER NOT NULL, text TEXT NOT NULL, state TEXT NOT NULL,
                run_id TEXT, error TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, updated_at REAL NOT NULL,
                UNIQUE(session_id, client_request_id)
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_chat_requests_active ON chat_requests(session_id)
                WHERE state IN ('queued','running','waiting_approval');
            CREATE INDEX IF NOT EXISTS idx_chat_requests_session ON chat_requests(session_id,created_at DESC,id DESC);
            CREATE INDEX IF NOT EXISTS idx_chat_requests_run ON chat_requests(run_id);
            CREATE INDEX IF NOT EXISTS idx_messages_request ON messages(request_id,id);
            CREATE INDEX IF NOT EXISTS idx_tasks_session_page ON tasks(session_id,created_at DESC,id DESC);
            CREATE INDEX IF NOT EXISTS idx_tasks_created_page ON tasks(created_at DESC,id DESC);
            CREATE TRIGGER IF NOT EXISTS web_message_activity AFTER INSERT ON messages
                WHEN new.channel='local' BEGIN
                UPDATE web_sessions SET updated_at=max(updated_at,new.ts) WHERE chat_id=new.chat_id;
            END;
            CREATE TRIGGER IF NOT EXISTS web_task_activity AFTER UPDATE ON tasks BEGIN
                UPDATE web_sessions SET updated_at=max(updated_at,new.updated_at)
                    WHERE runtime_session_id=new.session_id;
            END;
            CREATE TRIGGER IF NOT EXISTS web_task_created AFTER INSERT ON tasks BEGIN
                UPDATE web_sessions SET updated_at=max(updated_at,new.updated_at)
                    WHERE runtime_session_id=new.session_id;
            END;
        """)
        latest = c.execute("SELECT max(ts) FROM messages WHERE channel='local' AND chat_id='desktop'").fetchone()[0]
        task_latest = c.execute("SELECT max(updated_at) FROM tasks WHERE session_id='local'").fetchone()[0]
        stamp = max(latest or 0, task_latest or 0) or _now()
        c.execute("INSERT OR IGNORE INTO web_sessions VALUES ('legacy','历史对话','manual',?,?, 'local','desktop')",
                  (stamp, stamp))

    async def close(self) -> None:
        await asyncio.to_thread(self._close_sync)

    def _close_sync(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def _run(self, fn):
        def _wrapped():
            with self._lock:
                assert self._conn is not None, "storage not initialized"
                return fn(self._conn)

        return asyncio.to_thread(_wrapped)

    async def ping(self) -> bool:
        """Check the existing connection without initializing or migrating it."""
        return await self._run(lambda c: c.execute("SELECT 1").fetchone()[0] == 1)

    # -- persisted web conversations ---------------------------------------
    @staticmethod
    def _session_row(row) -> dict:
        return dict(zip(("id", "title", "title_source", "created_at", "updated_at",
                         "runtime_session_id", "chat_id"), row))

    async def get_session(self, session_id: str) -> dict:
        from .sessions import session_route
        session_route(session_id)
        def fn(c):
            row = c.execute("SELECT * FROM web_sessions WHERE id=?", (session_id,)).fetchone()
            if row is None:
                raise LookupError("会话不存在")
            return self._session_row(row)
        return await self._run(fn)

    async def create_session(self) -> dict:
        from .sessions import session_route
        from .types import new_id
        sid, stamp = new_id("session"), _now()
        chat, runtime = session_route(sid)
        def fn(c):
            c.execute("INSERT INTO web_sessions VALUES (?,?, 'default',?,?,?,?)",
                      (sid, "新对话", stamp, stamp, runtime, chat))
        await self._run(fn)
        return await self.get_session(sid)

    async def rename_session(self, session_id: str, title: str) -> dict:
        from .sessions import title_text
        title = title_text(title)
        await self.get_session(session_id)
        await self._run(lambda c: c.execute(
            "UPDATE web_sessions SET title=?,title_source='manual' WHERE id=?", (title, session_id)))
        return await self.get_session(session_id)

    async def list_sessions(self, cursor: str = "", limit: int = 30) -> dict:
        from .sessions import decode_cursor, encode_cursor, page_limit
        boundary, limit = decode_cursor(cursor), page_limit(limit)
        def fn(c):
            condition, args = "", []
            if boundary:
                condition = " WHERE (updated_at,id)<(?,?)"
                args.extend(boundary)
            rows = c.execute("SELECT * FROM web_sessions" + condition +
                " ORDER BY updated_at DESC,id DESC LIMIT ?", (*args, limit + 1)).fetchall()
            items = [self._session_row(row) for row in rows[:limit]]
            return {"items": items, "next_cursor": encode_cursor(items[-1]["updated_at"], items[-1]["id"])
                    if len(rows) > limit else ""}
        return await self._run(fn)

    async def paged_tasks(self, runtime_session_id: str | None = None, cursor: str = "", limit: int = 30) -> dict:
        # Creation order is immutable even while the scheduler changes updated_at.
        from .sessions import decode_cursor, encode_cursor, page_limit
        boundary, limit = decode_cursor(cursor), page_limit(limit)
        def fn(c):
            conds, args = [], []
            if runtime_session_id is not None:
                conds.append("session_id=?")
                args.append(runtime_session_id)
            if boundary:
                conds.append("(created_at,id)<(?,?)")
                args.extend(boundary)
            where = " WHERE " + " AND ".join(conds) if conds else ""
            rows = c.execute(f"SELECT {_TASK_SELECT} FROM tasks" + where +
                " ORDER BY created_at DESC,id DESC LIMIT ?", (*args, limit + 1)).fetchall()
            items = [self._row_to_task(row) for row in rows[:limit]]
            return {"items": items, "next_cursor": encode_cursor(items[-1].created_at, items[-1].id)
                    if len(rows) > limit else ""}
        return await self._run(fn)

    @staticmethod
    def _request_row(row) -> dict:
        result = dict(zip(("id", "session_id", "client_request_id", "message_id", "text", "state",
                           "run_id", "error", "created_at", "updated_at"), row))
        result["request_id"] = result["id"]
        return result

    async def accept_chat(self, session_id: str, text: str, client_request_id: str) -> tuple[dict, bool]:
        from .sessions import first_title
        from .types import new_id
        def fn(c):
            with _transaction(c):
                session = c.execute("SELECT chat_id FROM web_sessions WHERE id=?", (session_id,)).fetchone()
                if session is None:
                    raise LookupError("会话不存在")
                row = c.execute("SELECT * FROM chat_requests WHERE session_id=? AND client_request_id=?",
                                (session_id, client_request_id)).fetchone()
                if row:
                    item = self._request_row(row)
                    if item["text"] != text:
                        raise ValueError("请求 ID 已用于不同的消息")
                    return item, False
                if c.execute("SELECT 1 FROM chat_requests WHERE session_id=? AND state IN ('queued','running','waiting_approval')",
                             (session_id,)).fetchone():
                    raise ValueError("当前会话已有聊天请求正在执行")
                rid, stamp = new_id("request"), _now()
                message_id = c.execute("INSERT INTO messages(ts,channel,chat_id,sender_id,direction,text,raw,request_id)"
                    " VALUES (?,'local',?,'local-user','in',?,'{}',?)", (stamp, session[0], text, rid)).lastrowid
                c.execute("INSERT INTO chat_requests VALUES (?,?,?,?,?,'queued',NULL,'',?,?)",
                          (rid, session_id, client_request_id, message_id, text, stamp, stamp))
                c.execute("UPDATE web_sessions SET title=?,title_source='first_text' WHERE id=? AND title_source='default'",
                          (first_title(text), session_id))
                return self._request_row(c.execute("SELECT * FROM chat_requests WHERE id=?", (rid,)).fetchone()), True
        return await self._run(fn)

    async def get_chat_request_by_client(self, session_id: str, client_request_id: str) -> dict | None:
        def fn(c):
            row = c.execute("SELECT * FROM chat_requests WHERE session_id=? AND client_request_id=?",
                            (session_id, client_request_id)).fetchone()
            return self._request_row(row) if row else None
        return await self._run(fn)

    async def chat_requests(self, session_id: str) -> list[dict]:
        # All active requests and bounded recent terminal requests, including completed
        # ones, allow reconnect clients to reconcile a lost acceptance response.
        def fn(c):
            rows = c.execute("SELECT * FROM chat_requests WHERE session_id=? ORDER BY created_at DESC,id DESC LIMIT 100",
                             (session_id,)).fetchall()
            return [self._request_row(row) for row in rows]
        return await self._run(fn)

    async def update_chat_request(self, request_id: str, state: str, run_id: str | None = None, error: str = "") -> None:
        from .sessions import CHAT_STATES
        if state not in CHAT_STATES:
            raise ValueError("无效的聊天状态")
        def fn(c):
            with _transaction(c):
                c.execute("UPDATE chat_requests SET state=?,run_id=coalesce(?,run_id),error=?,updated_at=?"
                          " WHERE id=? AND state IN ('queued','running','waiting_approval')",
                          (state, run_id, error, _now(), request_id))
                if run_id:
                    c.execute("UPDATE messages SET run_id=? WHERE request_id=? AND run_id IS NULL", (run_id, request_id))
        await self._run(fn)

    async def link_chat_task(self, request_id: str, task_id: str) -> None:
        await self._run(lambda c: c.execute("UPDATE messages SET task_id=? WHERE request_id=?", (task_id, request_id)))

    async def interrupt_chats(self) -> int:
        def fn(c):
            return c.execute("UPDATE chat_requests SET state='interrupted',error='聊天已中断，请作为新请求重试。',updated_at=?"
                " WHERE state IN ('queued','running','waiting_approval')", (_now(),)).rowcount
        return await self._run(fn)

    async def session_activity(self, runtime: str, session_id: str) -> dict:
        def fn(c):
            active = c.execute("SELECT count(*) FROM chat_requests WHERE session_id=? AND state IN ('queued','running','waiting_approval')",
                               (session_id,)).fetchone()[0]
            tasks = c.execute(f"SELECT count(*) FROM tasks WHERE session_id=? AND state NOT IN ({_TERMINAL_SQL})",
                              (runtime,)).fetchone()[0]
            return {"active_requests": active, "active_tasks": tasks}
        return await self._run(fn)

    async def message_page(self, channel: str, chat_id: str, before: int = 0, limit: int = 50) -> dict:
        from .sessions import page_limit
        limit = page_limit(limit)
        if isinstance(before, bool) or not isinstance(before, int) or not 0 <= before <= 2**63 - 1:
            raise ValueError("无效的消息游标")
        def fn(c):
            rows = c.execute("SELECT m.id,m.ts,m.sender_id,m.direction,m.text,m.request_id,m.task_id,m.run_id,"
                "coalesce(r.state,'completed') FROM messages m LEFT JOIN chat_requests r ON r.id=m.request_id"
                " WHERE m.channel=? AND m.chat_id=? AND (?=0 OR m.id<?) ORDER BY m.id DESC LIMIT ?",
                (channel, chat_id, before, before, limit + 1)).fetchall()
            items = [dict(zip(("id", "ts", "sender_id", "direction", "text", "request_id", "task_id", "run_id", "state"), row))
                     for row in reversed(rows[:limit])]
            for item in items:
                item["role"] = "user" if item["direction"] == "in" else "assistant"
            return {"items": items, "next_cursor": items[0]["id"] if len(rows) > limit else ""}
        return await self._run(fn)

    # -- events -------------------------------------------------------------
    async def append_event(self, event: Event) -> int:
        def fn(c: sqlite3.Connection) -> int:
            cur = c.execute(
                "INSERT INTO events(ts, kind, task_id, run_id, session_id, payload)"
                " VALUES (?,?,?,?,?,?)",
                (event.ts, event.kind.value, event.task_id, event.run_id,
                 event.session_id, to_json(event.payload)),
            )
            c.commit()
            event.id = cur.lastrowid
            return cur.lastrowid

        return await self._run(fn)

    async def recent_events(
        self, limit: int = 100, kind: Optional[EventKind] = None,
        task_id: Optional[str] = None,
    ) -> list[Event]:
        def fn(c: sqlite3.Connection) -> list[Event]:
            sql = "SELECT id, ts, kind, task_id, run_id, session_id, payload FROM events"
            conds: list[str] = []
            args: list[Any] = []
            if kind is not None:
                conds.append("kind=?")
                args.append(kind.value)
            if task_id is not None:
                conds.append("task_id=?")
                args.append(task_id)
            if conds:
                sql += " WHERE " + " AND ".join(conds)
            sql += " ORDER BY id DESC LIMIT ?"
            args.append(limit)
            rows = c.execute(sql, args).fetchall()
            out = []
            for r in reversed(rows):
                out.append(Event(
                    id=r[0], ts=r[1], kind=EventKind(r[2]), task_id=r[3],
                    run_id=r[4], session_id=r[5], payload=json.loads(r[6]),
                ))
            return out

        return await self._run(fn)

    # -- tasks ---------------------------------------------------------------
    async def create_task(self, task: Task, records: Any, records_key: str) -> Task:
        """Atomically INSERT a fresh task and its initial stage records.

        A duplicate ``dedupe_key`` returns the existing Task without changing
        that task or writing the supplied initial records.
        """
        if not records_key:
            raise ValueError("records_key is required")
        encoded = _json_value(records)
        dedupe_key = task.dedupe_key or None
        task.dedupe_key = dedupe_key
        task.claim_owner = None
        task.claim_generation = 0
        insert_sql = (
            f"INSERT INTO tasks({_TASK_SELECT}) VALUES ({_TASK_MARKS})"
            f" RETURNING {_TASK_SELECT}"
        )

        def fn(c: sqlite3.Connection) -> Task:
            created: Optional[Task] = None
            with _transaction(c):
                if dedupe_key is not None:
                    row = c.execute(
                        f"SELECT {_TASK_SELECT} FROM tasks WHERE dedupe_key=?",
                        (dedupe_key,),
                    ).fetchone()
                    if row is not None:
                        created = self._row_to_task(row)
                if created is None:
                    row = c.execute(insert_sql, _task_values(task)).fetchone()
                    if row is None:
                        raise RuntimeError("task INSERT did not return a row")
                    c.execute(
                        "INSERT INTO kv(key, value) VALUES (?,?)",
                        (records_key, encoded),
                    )
                    created = self._row_to_task(row)
            assert created is not None
            return created

        return await self._run(fn)

    async def get_task_by_dedupe_key(self, dedupe_key: Optional[str]) -> Optional[Task]:
        key = dedupe_key or None
        if key is None:
            return None

        def fn(c: sqlite3.Connection) -> Optional[Task]:
            row = c.execute(
                f"SELECT {_TASK_SELECT} FROM tasks WHERE dedupe_key=?", (key,)
            ).fetchone()
            return self._row_to_task(row) if row else None

        return await self._run(fn)

    async def upsert_task(self, task: Task) -> None:
        """Legacy projection path.

        INSERT is unrestricted for fixtures and old state rows, but an UPDATE
        may only touch an unclaimed, generation-zero, non-terminal task. The
        scheduler must use ``update_task`` with an explicit claim token.
        """
        sql = (
            f"INSERT INTO tasks({_TASK_SELECT}) VALUES ({_TASK_MARKS})"
            " ON CONFLICT(id) DO UPDATE SET title=excluded.title,"
            " goal=excluded.goal, acceptance=excluded.acceptance,"
            " state=excluded.state, updated_at=excluded.updated_at,"
            " attempts=excluded.attempts, max_rework=excluded.max_rework,"
            " origin=excluded.origin, session_id=excluded.session_id,"
            " workspace=excluded.workspace, result=excluded.result,"
            " dedupe_key=excluded.dedupe_key"
            f" WHERE claim_owner IS NULL AND claim_generation=0"
            f" AND state NOT IN ({_TERMINAL_SQL})"
        )

        def fn(c: sqlite3.Connection) -> None:
            cur = c.execute(sql, _task_values(task))
            c.commit()
            if cur.rowcount != 1:
                raise ClaimLost(task.id, "legacy upsert cannot overwrite a claimed or terminal task")

        await self._run(fn)

    async def get_task(self, task_id: str) -> Optional[Task]:
        def fn(c: sqlite3.Connection):
            r = c.execute(
                f"SELECT {_TASK_SELECT} FROM tasks WHERE id=?", (task_id,)
            ).fetchone()
            return self._row_to_task(r) if r else None

        return await self._run(fn)

    async def list_tasks(
        self, states: Optional[Iterable[TaskState]] = None, limit: int = 100,
        offset: int = 0,
    ) -> list[Task]:
        state_list = list(states) if states is not None else []
        def fn(c: sqlite3.Connection):
            if state_list:
                marks = ",".join("?" for _ in state_list)
                rows = c.execute(
                    f"SELECT {_TASK_SELECT} FROM tasks WHERE state IN ({marks})"
                    " ORDER BY updated_at DESC, id DESC LIMIT ? OFFSET ?",
                    (*[_state_value(s) for s in state_list], limit, offset),
                ).fetchall()
            else:
                rows = c.execute(
                    f"SELECT {_TASK_SELECT} FROM tasks"
                    " ORDER BY updated_at DESC, id DESC LIMIT ? OFFSET ?",
                    (limit, offset),
                ).fetchall()
            return [self._row_to_task(r) for r in rows]

        return await self._run(fn)

    async def claim_next(self, worker_id: str) -> Optional[Task]:
        sql = f"""
            UPDATE tasks SET claim_owner=?, claim_generation=claim_generation+1
            WHERE id = (
                SELECT id FROM tasks INDEXED BY idx_tasks_claimable
                WHERE claim_owner IS NULL AND state IN ({_CLAIMABLE_SQL})
                ORDER BY created_at, id LIMIT 1
            )
            AND claim_owner IS NULL AND state IN ({_CLAIMABLE_SQL})
            RETURNING {_TASK_SELECT}
        """

        def fn(c: sqlite3.Connection) -> Optional[Task]:
            with _transaction(c):
                row = c.execute(sql, (worker_id,)).fetchone()
            return self._row_to_task(row) if row else None

        return await self._run(fn)

    async def claim_task(self, task_id: str, worker_id: str) -> Optional[Task]:
        """Recovery/interrupt claim: take over any non-terminal task.

        Startup classification uses this before Workers start; a concurrent
        interrupt also uses it to fence an active Worker. Old owners are
        replaced and the generation increments to invalidate stale writes.
        """
        sql = f"""
            UPDATE tasks SET claim_owner=?, claim_generation=claim_generation+1
            WHERE id=? AND state NOT IN ({_TERMINAL_SQL})
            RETURNING {_TASK_SELECT}
        """

        def fn(c: sqlite3.Connection) -> Optional[Task]:
            with _transaction(c):
                row = c.execute(sql, (worker_id, task_id)).fetchone()
            return self._row_to_task(row) if row else None

        return await self._run(fn)

    async def prepare_recovery(self) -> int:
        """Quarantine every preexisting non-terminal task before classification."""
        sql = f"""
            UPDATE tasks SET claim_owner=?, claim_generation=claim_generation+1
            WHERE state NOT IN ({_TERMINAL_SQL})
            AND claim_owner IS NOT ?
        """

        def fn(c: sqlite3.Connection) -> int:
            with _transaction(c):
                cur = c.execute(sql, (RECOVERY_OWNER, RECOVERY_OWNER))
                return cur.rowcount

        return await self._run(fn)

    async def release_claim(
        self, task_id: str, *, expected_owner: Optional[str],
        expected_generation: int,
    ) -> bool:
        sql = (
            "UPDATE tasks SET claim_owner=NULL WHERE id=?"
            " AND claim_owner IS ? AND claim_generation=?"
            f" AND state NOT IN ({_TERMINAL_SQL})"
        )

        def fn(c: sqlite3.Connection) -> bool:
            with _transaction(c):
                cur = c.execute(
                    sql, (task_id, expected_owner, int(expected_generation)),
                )
                return cur.rowcount == 1

        return await self._run(fn)

    async def update_task(
        self, task: Task, *, expected_owner: Optional[str],
        expected_generation: int, release: bool = False,
        records: Any = None, records_key: Optional[str] = None,
        runs: Iterable[Run] = (),
    ) -> bool:
        """Conditionally commit task, stage records, and Run projections.

        ``expected_owner`` is a null-safe token: pass None for an unclaimed
        task. A terminal target state always releases the claim. All supplied
        writes and the release are one SQLite transaction.
        """
        if records is not None and not records_key:
            raise ValueError("records_key is required when records are supplied")
        encoded = _json_value(records) if records is not None else None
        run_values = tuple(runs)
        generation = int(expected_generation)
        target = _state_value(task.state)
        should_release = release or target in _TERMINAL_VALUES
        new_owner = None if should_release else expected_owner
        sql = (
            "UPDATE tasks SET title=?, goal=?, acceptance=?, state=?,"
            " updated_at=?, attempts=?, max_rework=?, origin=?,"
            " session_id=?, workspace=?, result=?, claim_owner=?,"
            " claim_generation=? WHERE id=? AND claim_owner IS ?"
            f" AND claim_generation=? AND state NOT IN ({_TERMINAL_SQL})"
        )
        args = (
            *_task_update_values(task, new_owner, generation),
            task.id, expected_owner, generation,
        )

        def fn(c: sqlite3.Connection) -> bool:
            with _transaction(c):
                cur = c.execute(sql, args)
                if cur.rowcount != 1:
                    return False
                if encoded is not None:
                    assert records_key is not None
                    _write_kv(c, records_key, encoded)
                for run in run_values:
                    _write_run(c, run)
            return True

        ok = await self._run(fn)
        if ok:
            task.claim_owner = new_owner
            task.claim_generation = generation
        return ok

    @staticmethod
    def _row_to_task(r) -> Task:
        return Task(
            id=r[0], title=r[1], goal=r[2], acceptance=json.loads(r[3]),
            state=TaskState(r[4]), created_at=r[5], updated_at=r[6],
            attempts=r[7], max_rework=r[8], origin=json.loads(r[9]),
            session_id=r[10], workspace=r[11], result=json.loads(r[12]),
            dedupe_key=r[13] if len(r) > 13 else None,
            claim_owner=r[14] if len(r) > 14 else None,
            claim_generation=int(r[15] or 0) if len(r) > 15 else 0,
        )

    # -- runs ------------------------------------------------------------------
    async def upsert_run(
        self, run: Run, *, task_id: Optional[str] = None,
        expected_owner: Optional[str] = None,
        expected_generation: int = 0,
    ) -> None:
        guard = _resolve_claim(
            task_id, expected_owner, expected_generation)
        if guard is not None and run.task_id and run.task_id != guard[0]:
            raise ValueError("run belongs to a different task")

        def fn(c: sqlite3.Connection) -> None:
            if guard is None:
                _write_run(c, run)
                c.commit()
                return
            with _transaction(c):
                _assert_claim(c, guard)
                _write_run(c, run)

        await self._run(fn)

    async def list_runs(self, task_id: str) -> list[Run]:
        def fn(c: sqlite3.Connection):
            rows = c.execute(
                "SELECT id, task_id, state, started_at, ended_at, result,"
                " artifacts, worker, token_usage FROM runs"
                " WHERE task_id=? ORDER BY started_at", (task_id,)
            ).fetchall()
            out = []
            for r in rows:
                out.append(Run(
                    id=r[0], task_id=r[1], state=RunState(r[2]), started_at=r[3],
                    ended_at=r[4], result=json.loads(r[5]),
                    artifacts=[Artifact(**a) for a in json.loads(r[6])],
                    worker=r[7], token_usage=json.loads(r[8]),
                ))
            return out

        return await self._run(fn)

    # -- messages (with persistent dedup) ------------------------------------
    async def add_message(
        self, channel: str, chat_id: str, sender_id: str, direction: str,
        text: str, msg_key: str = "", raw: Optional[dict] = None, ts: Optional[float] = None,
        request_id: str | None = None, task_id: str | None = None, run_id: str | None = None,
    ) -> bool:
        """Returns False when ``msg_key`` was already stored (duplicate)."""
        def fn(c: sqlite3.Connection) -> bool:
            try:
                c.execute(
                    "INSERT INTO messages(ts, channel, chat_id, sender_id, direction,"
                    " text, msg_key, raw, request_id, task_id, run_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (ts if ts is not None else _now(), channel, chat_id, sender_id, direction,
                     text, msg_key or None, to_json(raw or {}), request_id, task_id, run_id),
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
            return [{"ts": r[0], "sender_id": r[1], "direction": r[2], "text": r[3]}
                    for r in reversed(rows)]

        return await self._run(fn)

    # -- memories ----------------------------------------------------------------
    async def upsert_memory(self, rec: MemoryRecord, embedding: Optional[list[float]] = None) -> None:
        from .types import sha256_text

        blob = pack_floats(embedding) if embedding else None
        def fn(c: sqlite3.Connection) -> None:
            c.execute(
                "INSERT INTO memories(id, layer, scope, content, content_hash, meta,"
                " embedding, created_at, last_hit_at, hits, weight)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(id) DO UPDATE SET content=excluded.content,"
                " content_hash=excluded.content_hash, meta=excluded.meta,"
                " embedding=excluded.embedding, weight=excluded.weight,"
                " last_hit_at=excluded.last_hit_at, hits=excluded.hits",
                (rec.id, rec.layer.value, rec.scope, rec.content,
                 sha256_text(rec.content), to_json(rec.meta), blob,
                 rec.created_at, rec.last_hit_at, rec.hits, rec.weight),
            )
            c.commit()

        await self._run(fn)

    async def delete_memory(self, mem_id: str) -> None:
        def fn(c: sqlite3.Connection) -> None:
            c.execute("DELETE FROM memories WHERE id=?", (mem_id,))
            c.commit()

        await self._run(fn)

    async def get_memory(self, mem_id: str) -> Optional[MemoryRecord]:
        def fn(c: sqlite3.Connection):
            r = c.execute("SELECT * FROM memories WHERE id=?", (mem_id,)).fetchone()
            return self._row_to_memory(r) if r else None

        return await self._run(fn)

    async def list_memories(
        self, layer: Optional[MemoryLayer] = None, scope: Optional[str] = None,
        limit: int = 200,
    ) -> list[MemoryRecord]:
        def fn(c: sqlite3.Connection):
            conds: list[str] = ["1=1"]
            args: list[Any] = []
            if layer is not None:
                conds.append("layer=?")
                args.append(layer.value)
            if scope is not None:
                conds.append("scope=?")
                args.append(scope)
            rows = c.execute(
                f"SELECT * FROM memories WHERE {' AND '.join(conds)}"
                " ORDER BY created_at DESC LIMIT ?", (*args, limit),
            ).fetchall()
            return [self._row_to_memory(r) for r in rows]

        return await self._run(fn)

    async def search_fts(self, query: str, limit: int = 20) -> list[MemoryRecord]:
        def fn(c: sqlite3.Connection):
            try:
                rows = c.execute(
                    "SELECT memid FROM memories_fts WHERE memories_fts MATCH ?"
                    " ORDER BY rank LIMIT ?", (fts_query(query), limit),
                ).fetchall()
                if not rows and query.strip():
                    # unicode61 tokenizes Chinese phrases as a single token.
                    # A literal substring fallback keeps local Chinese recall useful.
                    escaped = query.replace("!", "!!").replace("%", "!%").replace("_", "!_")
                    rows = c.execute(
                        "SELECT id FROM memories WHERE content LIKE ? ESCAPE '!' LIMIT ?",
                        (f"%{escaped}%", limit),
                    ).fetchall()
            except sqlite3.OperationalError:
                return []
            out = []
            for (memid,) in rows:
                r = c.execute("SELECT * FROM memories WHERE id=?", (memid,)).fetchone()
                if r:
                    out.append(self._row_to_memory(r))
            return out

        return await self._run(fn)

    async def all_embeddings(self) -> list[tuple[MemoryRecord, list[float]]]:
        def fn(c: sqlite3.Connection):
            rows = c.execute(
                "SELECT * FROM memories WHERE embedding IS NOT NULL"
            ).fetchall()
            out = []
            for r in rows:
                out.append((self._row_to_memory(r), unpack_floats(r[6])))
            return out

        return await self._run(fn)

    async def touch_memory(self, mem_id: str, ts: float) -> None:
        def fn(c: sqlite3.Connection) -> None:
            c.execute(
                "UPDATE memories SET hits=hits+1, last_hit_at=? WHERE id=?", (ts, mem_id)
            )
            c.commit()

        await self._run(fn)

    @staticmethod
    def _row_to_memory(r) -> MemoryRecord:
        return MemoryRecord(
            id=r[0], layer=MemoryLayer(r[1]), scope=r[2], content=r[3],
            meta=json.loads(r[5]), created_at=r[7], last_hit_at=r[8],
            hits=r[9], weight=r[10],
        )

    # -- receipts --------------------------------------------------------------
    async def add_receipt(self, kind: str, target: str, content_hash: str,
                          status: str, detail: Optional[dict] = None) -> int:
        def fn(c: sqlite3.Connection) -> int:
            cur = c.execute(
                "INSERT INTO receipts(ts, kind, target, content_hash, status, detail)"
                " VALUES (?,?,?,?,?,?)",
                (_now(), kind, target, content_hash, status, to_json(detail or {})),
            )
            c.commit()
            return cur.lastrowid

        return await self._run(fn)

    async def recent_receipts(self, limit: int = 50) -> list[dict]:
        def fn(c: sqlite3.Connection):
            rows = c.execute(
                "SELECT ts, kind, target, content_hash, status, detail FROM receipts"
                " ORDER BY id DESC LIMIT ?", (limit,),
            ).fetchall()
            return [dict(ts=r[0], kind=r[1], target=r[2], content_hash=r[3],
                         status=r[4], detail=json.loads(r[5])) for r in reversed(rows)]

        return await self._run(fn)

    # -- kv (dedup markers, leases, offsets) --------------------------------------
    async def kv_get(self, key: str) -> Optional[str]:
        def fn(c: sqlite3.Connection):
            r = c.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
            return r[0] if r else None

        return await self._run(fn)

    async def kv_set(
        self, key: str, value: str, *, task_id: Optional[str] = None,
        expected_owner: Optional[str] = None,
        expected_generation: int = 0,
    ) -> None:
        """Write a kv value, optionally fenced by a task claim token."""
        guard = _resolve_claim(
            task_id, expected_owner, expected_generation)
        encoded = _json_value(value)

        def fn(c: sqlite3.Connection) -> None:
            if guard is None:
                _write_kv(c, key, encoded)
                c.commit()
                return
            with _transaction(c):
                _assert_claim(c, guard)
                _write_kv(c, key, encoded)

        await self._run(fn)

    async def kv_compare_set(
        self,
        key: str,
        expect: Optional[str],
        new: str,
        *,
        extras: Optional[dict[str, str]] = None,
    ) -> bool:
        """Atomic compare-and-set used for lease claiming and multi-key commits."""
        def fn(c: sqlite3.Connection) -> bool:
            with _transaction(c):
                r = c.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
                cur = r[0] if r else None
                if cur != expect:
                    return False
                _write_kv(c, key, new)
                if extras:
                    for extra_key, extra_val in extras.items():
                        _write_kv(c, extra_key, extra_val)
                return True

        return await self._run(fn)

    # -- append-only WAL context log (write-through backing store) ------------
    def context_version(self, scope: str) -> int:
        with self._lock:
            return self._context_versions.get(scope, 0)

    def _bump_context_version(self, scope: str) -> int:
        with self._lock:
            nxt = self._context_versions.get(scope, 0) + 1
            self._context_versions[scope] = nxt
            return nxt

    async def append_context_entry(
        self,
        scope: str,
        kind: str,
        payload: dict,
        *,
        extras_kv: Optional[dict[str, str]] = None,
        ts: Optional[float] = None,
    ) -> tuple[int, int]:
        """Atomically append one context entry ('turn' or 'compaction') into
        SQLite WAL, optionally updating auxiliary KV keys (e.g. env baseline)
        in the exact same transaction.

        Returns ``(entry_id, new_scope_version)``.
        """
        stamp = float(ts) if ts is not None else _now()
        encoded = to_json(payload)

        def fn(c: sqlite3.Connection) -> int:
            with _transaction(c):
                cur = c.execute(
                    "INSERT INTO context_entries (scope, kind, payload, ts) VALUES (?,?,?,?)",
                    (scope, kind, encoded, stamp),
                )
                if extras_kv:
                    for extra_key, extra_val in extras_kv.items():
                        _write_kv(c, extra_key, extra_val)
                return int(cur.lastrowid)

        entry_id = await self._run(fn)
        version = self._bump_context_version(scope)
        return entry_id, version

    async def append_context_entries_batch(
        self,
        scope: str,
        entries: list[tuple[str, dict, float]],
    ) -> int:
        """Batch-insert migrated legacy turns into ``context_entries`` in one transaction."""
        if not entries:
            return self.context_version(scope)

        def fn(c: sqlite3.Connection) -> None:
            with _transaction(c):
                c.executemany(
                    "INSERT INTO context_entries (scope, kind, payload, ts) VALUES (?,?,?,?)",
                    [(scope, kind, to_json(payload), float(stamp)) for kind, payload, stamp in entries],
                )

        await self._run(fn)
        return self._bump_context_version(scope)

    async def load_active_context_entries(self, scope: str) -> tuple[list[dict], int]:
        """Load the latest compaction checkpoint (if any) and all subsequent turns
        for ``scope`` in insertion order, paired with the current in-process version.
        """
        def fn(c: sqlite3.Connection) -> list[dict]:
            row = c.execute(
                "SELECT id FROM context_entries WHERE scope=? AND kind='compaction'"
                " ORDER BY id DESC LIMIT 1",
                (scope,),
            ).fetchone()
            start_id = int(row[0]) if row is not None else 0
            rows = c.execute(
                "SELECT id, kind, payload, ts FROM context_entries"
                " WHERE scope=? AND id>=? ORDER BY id ASC",
                (scope, start_id),
            ).fetchall()
            out: list[dict] = []
            for r in rows:
                try:
                    parsed = json.loads(r[2])
                except ValueError:
                    continue
                if isinstance(parsed, dict):
                    out.append({"id": int(r[0]), "kind": str(r[1]), "payload": parsed, "ts": float(r[3])})
            return out

        version_before = self.context_version(scope)
        items = await self._run(fn)
        return items, version_before

    async def clear_context_entries(self, scope: str) -> int:
        """Delete all ``context_entries`` rows for ``scope``."""
        def fn(c: sqlite3.Connection) -> None:
            with _transaction(c):
                c.execute("DELETE FROM context_entries WHERE scope=?", (scope,))

        await self._run(fn)
        return self._bump_context_version(scope)


def fts_query(query: str) -> str:
    """Sanitize a user query into an FTS5 MATCH expression (AND of quoted terms)."""
    terms = [t for t in query.replace('"', " ").split() if t]
    if not terms:
        return '""'
    return " AND ".join(f'"{t}"' for t in terms)


def _now() -> float:
    import time

    return time.time()
