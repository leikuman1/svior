"""Core SQLite connection management, schema migrations, events, receipts and KV."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Optional

from ..types import Event, EventKind, Run, Task, TaskState, to_json

RECOVERY_OWNER = "recovery"
TERMINAL_TASK_STATES = (
    TaskState.accepted,
    TaskState.failed,
    TaskState.cancelled,
    TaskState.takeover,
)
CLAIMABLE_TASK_STATES = (
    TaskState.created,
    TaskState.queued,
    TaskState.rework,
    TaskState.planned,
    TaskState.leased,
    TaskState.executing,
    TaskState.reviewing,
)
_TERMINAL_VALUES = tuple(s.value for s in TERMINAL_TASK_STATES)
_TERMINAL_SQL = ", ".join(f"'{s}'" for s in _TERMINAL_VALUES)
_CLAIMABLE_VALUES = tuple(s.value for s in CLAIMABLE_TASK_STATES)
_CLAIMABLE_SQL = ", ".join(f"'{s}'" for s in _CLAIMABLE_VALUES)
_TASK_COLUMNS = (
    "id",
    "title",
    "goal",
    "acceptance",
    "state",
    "created_at",
    "updated_at",
    "attempts",
    "max_rework",
    "origin",
    "session_id",
    "workspace",
    "result",
    "dedupe_key",
    "claim_owner",
    "claim_generation",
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
    direction TEXT NOT NULL,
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


def _now() -> float:
    return time.time()


def _state_value(state: TaskState | str) -> str:
    return state.value if isinstance(state, TaskState) else str(state)


def _json_value(value: Any) -> str:
    return value if isinstance(value, str) else to_json(value)


def _task_values(task: Task) -> tuple[Any, ...]:
    return (
        task.id,
        task.title,
        task.goal,
        to_json(task.acceptance),
        _state_value(task.state),
        task.created_at,
        task.updated_at,
        task.attempts,
        task.max_rework,
        to_json(task.origin),
        task.session_id,
        task.workspace,
        to_json(task.result),
        task.dedupe_key or None,
        task.claim_owner,
        int(task.claim_generation or 0),
    )


def _task_update_values(task: Task, owner: Optional[str], generation: int) -> tuple[Any, ...]:
    return (
        task.title,
        task.goal,
        to_json(task.acceptance),
        _state_value(task.state),
        task.updated_at,
        task.attempts,
        task.max_rework,
        to_json(task.origin),
        task.session_id,
        task.workspace,
        to_json(task.result),
        owner,
        generation,
    )


def _write_kv(c: sqlite3.Connection, key: str, value: str) -> None:
    c.execute(
        "INSERT INTO kv(key, value) VALUES (?,?)"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )


def _write_run(c: sqlite3.Connection, run: Run) -> None:
    c.execute(
        "INSERT INTO runs(id, task_id, state, started_at, ended_at, result,"
        " artifacts, worker, token_usage) VALUES (?,?,?,?,?,?,?,?,?)"
        " ON CONFLICT(id) DO UPDATE SET state=excluded.state,"
        " started_at=excluded.started_at, ended_at=excluded.ended_at,"
        " result=excluded.result, artifacts=excluded.artifacts,"
        " worker=excluded.worker, token_usage=excluded.token_usage",
        (
            run.id,
            run.task_id,
            run.state.value,
            run.started_at,
            run.ended_at,
            to_json(run.result),
            to_json(run.artifacts),
            run.worker,
            to_json(run.token_usage),
        ),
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
    task_id: Optional[str],
    expected_owner: Optional[str],
    expected_generation: int,
) -> Optional[tuple[str, Optional[str], int]]:
    if task_id is None:
        return None
    return task_id, expected_owner, int(expected_generation or 0)


def _assert_claim(c: sqlite3.Connection, guard: tuple[str, Optional[str], int]) -> None:
    task_id, owner, generation = guard
    row = c.execute(
        "SELECT claim_owner, claim_generation, state FROM tasks WHERE id=?",
        (task_id,),
    ).fetchone()
    if row is None:
        raise ClaimLost(task_id, "task not found")
    if row[0] != owner or row[1] != generation or row[2] in _TERMINAL_VALUES:
        raise ClaimLost(task_id)


class StorageBase:
    """Async facade over a single SQLite WAL connection."""

    def __init__(self, db_path: str | Path):
        self.path = str(db_path)
        self._lock = threading.RLock()
        self._conn: Optional[sqlite3.Connection] = None
        self._context_versions: dict[str, int] = {}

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
            c.execute("ALTER TABLE tasks ADD COLUMN claim_generation INTEGER NOT NULL DEFAULT 0")
        c.executescript(_TASK_INDEXES)
        columns = {row[1] for row in c.execute("PRAGMA table_info(messages)")}
        for name in ("request_id", "task_id", "run_id"):
            if name not in columns:
                c.execute(f"ALTER TABLE messages ADD COLUMN {name} TEXT")
        c.executescript(
            """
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
            """
        )
        ws_columns = {row[1] for row in c.execute("PRAGMA table_info(web_sessions)")}
        if "source" not in ws_columns:
            c.execute("ALTER TABLE web_sessions ADD COLUMN source TEXT NOT NULL DEFAULT 'web'")
        latest = c.execute("SELECT max(ts) FROM messages WHERE channel='local' AND chat_id='desktop'").fetchone()[0]
        task_latest = c.execute("SELECT max(updated_at) FROM tasks WHERE session_id='local'").fetchone()[0]
        stamp = max(latest or 0, task_latest or 0) or _now()
        c.execute(
            "INSERT OR IGNORE INTO web_sessions"
            "(id, title, title_source, created_at, updated_at, runtime_session_id, chat_id, source)"
            " VALUES ('legacy','历史对话','manual',?,?, 'local','desktop','web')",
            (stamp, stamp),
        )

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

    # -- events -------------------------------------------------------------
    async def append_event(self, event: Event) -> int:
        def fn(c: sqlite3.Connection) -> int:
            cur = c.execute(
                "INSERT INTO events(ts, kind, task_id, run_id, session_id, payload) VALUES (?,?,?,?,?,?)",
                (event.ts, event.kind.value, event.task_id, event.run_id, event.session_id, to_json(event.payload)),
            )
            c.commit()
            event.id = cur.lastrowid
            return cur.lastrowid

        return await self._run(fn)

    async def recent_events(
        self,
        limit: int = 100,
        kind: Optional[EventKind] = None,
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
            return [
                Event(
                    id=r[0],
                    ts=r[1],
                    kind=EventKind(r[2]),
                    task_id=r[3],
                    run_id=r[4],
                    session_id=r[5],
                    payload=json.loads(r[6]),
                )
                for r in reversed(rows)
            ]

        return await self._run(fn)

    # -- receipts -----------------------------------------------------------
    async def add_receipt(
        self,
        kind: str,
        target: str,
        content_hash: str,
        status: str,
        detail: Optional[dict] = None,
    ) -> int:
        def fn(c: sqlite3.Connection) -> int:
            cur = c.execute(
                "INSERT INTO receipts(ts, kind, target, content_hash, status, detail) VALUES (?,?,?,?,?,?)",
                (_now(), kind, target, content_hash, status, to_json(detail or {})),
            )
            c.commit()
            return cur.lastrowid

        return await self._run(fn)

    async def recent_receipts(self, limit: int = 50) -> list[dict]:
        def fn(c: sqlite3.Connection):
            rows = c.execute(
                "SELECT ts, kind, target, content_hash, status, detail FROM receipts ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [
                dict(ts=r[0], kind=r[1], target=r[2], content_hash=r[3], status=r[4], detail=json.loads(r[5]))
                for r in reversed(rows)
            ]

        return await self._run(fn)

    # -- kv -----------------------------------------------------------------
    async def kv_get(self, key: str) -> Optional[str]:
        def fn(c: sqlite3.Connection):
            r = c.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
            return r[0] if r else None

        return await self._run(fn)

    async def kv_set(
        self,
        key: str,
        value: str,
        *,
        task_id: Optional[str] = None,
        expected_owner: Optional[str] = None,
        expected_generation: int = 0,
    ) -> None:
        """Write a kv value, optionally fenced by a task claim token."""
        guard = _resolve_claim(task_id, expected_owner, expected_generation)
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
