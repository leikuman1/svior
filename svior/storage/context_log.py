"""Append-only SQLite WAL context log for write-through ContextHub history."""
from __future__ import annotations

import json
import sqlite3
from typing import Optional

from ..types import to_json
from .base import _now, _transaction, _write_kv


class ContextLogStorageMixin:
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
        """Atomically append one context entry ('turn' or 'compaction') into SQLite WAL."""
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
        """Load the latest compaction checkpoint (if any) and all subsequent turns."""

        def fn(c: sqlite3.Connection) -> list[dict]:
            row = c.execute(
                "SELECT id FROM context_entries WHERE scope=? AND kind='compaction' ORDER BY id DESC LIMIT 1",
                (scope,),
            ).fetchone()
            start_id = int(row[0]) if row is not None else 0
            rows = c.execute(
                "SELECT id, kind, payload, ts FROM context_entries WHERE scope=? AND id>=? ORDER BY id ASC",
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
