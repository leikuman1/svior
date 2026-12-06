"""Memory records, FTS5 full-text search and float vector persistence."""
from __future__ import annotations

import json
import sqlite3
import struct
from typing import Any, Optional

from ..types import MemoryLayer, MemoryRecord, sha256_text, to_json


def pack_floats(vec: list[float]) -> bytes:
    return struct.pack(f"<{len(vec)}f", *vec)


def unpack_floats(blob: bytes) -> list[float]:
    n = len(blob) // 4
    return list(struct.unpack(f"<{n}f", blob[: n * 4]))


def fts_query(query: str) -> str:
    """Sanitize a user query into an FTS5 MATCH expression (AND of quoted terms)."""
    terms = [t for t in query.replace('"', " ").split() if t]
    if not terms:
        return '""'
    return " AND ".join(f'"{t}"' for t in terms)


class MemoryStorageMixin:
    async def upsert_memory(self, rec: MemoryRecord, embedding: Optional[list[float]] = None) -> None:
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
                (
                    rec.id,
                    rec.layer.value,
                    rec.scope,
                    rec.content,
                    sha256_text(rec.content),
                    to_json(rec.meta),
                    blob,
                    rec.created_at,
                    rec.last_hit_at,
                    rec.hits,
                    rec.weight,
                ),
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
        self,
        layer: Optional[MemoryLayer] = None,
        scope: Optional[str] = None,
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
                f"SELECT * FROM memories WHERE {' AND '.join(conds)} ORDER BY created_at DESC LIMIT ?",
                (*args, limit),
            ).fetchall()
            return [self._row_to_memory(r) for r in rows]

        return await self._run(fn)

    async def search_fts(self, query: str, limit: int = 20) -> list[MemoryRecord]:
        def fn(c: sqlite3.Connection):
            try:
                rows = c.execute(
                    "SELECT memid FROM memories_fts WHERE memories_fts MATCH ? ORDER BY rank LIMIT ?",
                    (fts_query(query), limit),
                ).fetchall()
                if not rows and query.strip():
                    escaped = query.replace("!", "!!").replace("%", "!%").replace("_", "!_")
                    rows = c.execute(
                        "SELECT id FROM memories WHERE content LIKE ? ESCAPE '!' LIMIT ?",
                        (f"%{escaped}%", limit),
                    ).fetchall()
            except sqlite3.OperationalError:
                return []
            if not rows:
                return []
            ordered_ids = [memid for (memid,) in rows]
            marks = ",".join("?" for _ in ordered_ids)
            fetched = c.execute(f"SELECT * FROM memories WHERE id IN ({marks})", ordered_ids).fetchall()
            by_id = {r[0]: self._row_to_memory(r) for r in fetched}
            return [by_id[mid] for mid in ordered_ids if mid in by_id]

        return await self._run(fn)

    async def all_embeddings(self) -> list[tuple[MemoryRecord, list[float]]]:
        def fn(c: sqlite3.Connection):
            rows = c.execute("SELECT * FROM memories WHERE embedding IS NOT NULL").fetchall()
            return [(self._row_to_memory(r), unpack_floats(r[6])) for r in rows]

        return await self._run(fn)

    async def touch_memory(self, mem_id: str, ts: float) -> None:
        def fn(c: sqlite3.Connection) -> None:
            c.execute("UPDATE memories SET hits=hits+1, last_hit_at=? WHERE id=?", (ts, mem_id))
            c.commit()

        await self._run(fn)

    @staticmethod
    def _row_to_memory(r) -> MemoryRecord:
        return MemoryRecord(
            id=r[0],
            layer=MemoryLayer(r[1]),
            scope=r[2],
            content=r[3],
            meta=json.loads(r[5]),
            created_at=r[7],
            last_hit_at=r[8],
            hits=r[9],
            weight=r[10],
        )
