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
    result TEXT NOT NULL DEFAULT '{}'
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

    # -- lifecycle ---------------------------------------------------------
    async def init(self) -> None:
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(self._init_sync)

    def _init_sync(self) -> None:
        with self._lock:
            conn = sqlite3.connect(self.path, check_same_thread=False)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(SCHEMA)
            conn.executescript(_HARD_DELETE_TRIGGERS)
            conn.commit()
            self._conn = conn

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
    async def upsert_task(self, task: Task) -> None:
        def fn(c: sqlite3.Connection) -> None:
            c.execute(
                "INSERT INTO tasks(id, title, goal, acceptance, state, created_at,"
                " updated_at, attempts, max_rework, origin, session_id, workspace, result)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(id) DO UPDATE SET title=excluded.title, goal=excluded.goal,"
                " acceptance=excluded.acceptance, state=excluded.state,"
                " updated_at=excluded.updated_at, attempts=excluded.attempts,"
                " origin=excluded.origin, session_id=excluded.session_id,"
                " workspace=excluded.workspace, result=excluded.result",
                (task.id, task.title, task.goal, to_json(task.acceptance),
                 task.state.value, task.created_at, task.updated_at, task.attempts,
                 task.max_rework, to_json(task.origin), task.session_id,
                 task.workspace, to_json(task.result)),
            )
            c.commit()

        await self._run(fn)

    async def get_task(self, task_id: str) -> Optional[Task]:
        def fn(c: sqlite3.Connection):
            r = c.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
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
                    f"SELECT * FROM tasks WHERE state IN ({marks})"
                    " ORDER BY updated_at DESC, id DESC LIMIT ? OFFSET ?",
                    (*[s.value for s in state_list], limit, offset),
                ).fetchall()
            else:
                rows = c.execute(
                    "SELECT * FROM tasks ORDER BY updated_at DESC, id DESC LIMIT ? OFFSET ?", (limit, offset)
                ).fetchall()
            return [self._row_to_task(r) for r in rows]

        return await self._run(fn)

    @staticmethod
    def _row_to_task(r) -> Task:
        return Task(
            id=r[0], title=r[1], goal=r[2], acceptance=json.loads(r[3]),
            state=TaskState(r[4]), created_at=r[5], updated_at=r[6],
            attempts=r[7], max_rework=r[8], origin=json.loads(r[9]),
            session_id=r[10], workspace=r[11], result=json.loads(r[12]),
        )

    # -- runs ------------------------------------------------------------------
    async def upsert_run(self, run: Run) -> None:
        def fn(c: sqlite3.Connection) -> None:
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
            c.commit()

        await self._run(fn)

    async def list_runs(self, task_id: str) -> list[Run]:
        def fn(c: sqlite3.Connection):
            rows = c.execute(
                "SELECT * FROM runs WHERE task_id=? ORDER BY started_at", (task_id,)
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
    ) -> bool:
        """Returns False when ``msg_key`` was already stored (duplicate)."""
        def fn(c: sqlite3.Connection) -> bool:
            try:
                c.execute(
                    "INSERT INTO messages(ts, channel, chat_id, sender_id, direction,"
                    " text, msg_key, raw) VALUES (?,?,?,?,?,?,?,?)",
                    (ts or _now(), channel, chat_id, sender_id, direction,
                     text, msg_key or None, to_json(raw or {})),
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

    async def kv_set(self, key: str, value: str) -> None:
        def fn(c: sqlite3.Connection) -> None:
            c.execute(
                "INSERT INTO kv(key, value) VALUES (?,?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value),
            )
            c.commit()

        await self._run(fn)

    async def kv_compare_set(self, key: str, expect: Optional[str], new: str) -> bool:
        """Atomic compare-and-set used for lease claiming."""
        def fn(c: sqlite3.Connection) -> bool:
            with c:
                c.execute("BEGIN IMMEDIATE")
                r = c.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
                cur = r[0] if r else None
                if cur != expect:
                    return False
                c.execute(
                    "INSERT INTO kv(key, value) VALUES (?,?)"
                    " ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, new),
                )
                return True

        return await self._run(fn)


def fts_query(query: str) -> str:
    """Sanitize a user query into an FTS5 MATCH expression (AND of quoted terms)."""
    terms = [t for t in query.replace('"', " ").split() if t]
    if not terms:
        return '""'
    return " AND ".join(f'"{t}"' for t in terms)


def _now() -> float:
    import time

    return time.time()
