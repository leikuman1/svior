"""Durable tasks, owner/generation claim fencing, and run persistence."""
from __future__ import annotations

import json
import sqlite3
from typing import Any, Iterable, Optional

from ..types import Artifact, Run, RunState, Task, TaskState
from .base import (
    CLAIMABLE_TASK_STATES,
    RECOVERY_OWNER,
    ClaimLost,
    _CLAIMABLE_SQL,
    _TASK_MARKS,
    _TASK_SELECT,
    _TERMINAL_SQL,
    _TERMINAL_VALUES,
    _assert_claim,
    _json_value,
    _resolve_claim,
    _state_value,
    _task_update_values,
    _task_values,
    _transaction,
    _write_kv,
    _write_run,
)


class TaskStorageMixin:
    async def paged_tasks(
        self,
        runtime_session_id: str | None = None,
        cursor: str = "",
        limit: int = 30,
    ) -> dict:
        from ..sessions import decode_cursor, encode_cursor, page_limit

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
            rows = c.execute(
                f"SELECT {_TASK_SELECT} FROM tasks" + where + " ORDER BY created_at DESC,id DESC LIMIT ?",
                (*args, limit + 1),
            ).fetchall()
            items = [self._row_to_task(row) for row in rows[:limit]]
            return {
                "items": items,
                "next_cursor": encode_cursor(items[-1].created_at, items[-1].id) if len(rows) > limit else "",
            }

        return await self._run(fn)

    async def create_task(self, task: Task, records: Any, records_key: str) -> Task:
        """Atomically INSERT a fresh task and its initial stage records."""
        if not records_key:
            raise ValueError("records_key is required")
        encoded = _json_value(records)
        dedupe_key = task.dedupe_key or None
        task.dedupe_key = dedupe_key
        task.claim_owner = None
        task.claim_generation = 0
        insert_sql = f"INSERT INTO tasks({_TASK_SELECT}) VALUES ({_TASK_MARKS}) RETURNING {_TASK_SELECT}"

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
                    c.execute("INSERT INTO kv(key, value) VALUES (?,?)", (records_key, encoded))
                    created = self._row_to_task(row)
            assert created is not None
            return created

        return await self._run(fn)

    async def get_task_by_dedupe_key(self, dedupe_key: Optional[str]) -> Optional[Task]:
        key = dedupe_key or None
        if key is None:
            return None

        def fn(c: sqlite3.Connection) -> Optional[Task]:
            row = c.execute(f"SELECT {_TASK_SELECT} FROM tasks WHERE dedupe_key=?", (key,)).fetchone()
            return self._row_to_task(row) if row else None

        return await self._run(fn)

    async def upsert_task(self, task: Task) -> None:
        """Unclaimed legacy upsert path for fixtures and migration tests."""
        sql = (
            f"INSERT INTO tasks({_TASK_SELECT}) VALUES ({_TASK_MARKS})"
            " ON CONFLICT(id) DO UPDATE SET title=excluded.title,"
            " goal=excluded.goal, acceptance=excluded.acceptance,"
            " state=excluded.state, updated_at=excluded.updated_at,"
            " attempts=excluded.attempts, max_rework=excluded.max_rework,"
            " origin=excluded.origin, session_id=excluded.session_id,"
            " workspace=excluded.workspace, result=excluded.result,"
            " dedupe_key=excluded.dedupe_key"
            f" WHERE claim_owner IS NULL AND claim_generation=0 AND state NOT IN ({_TERMINAL_SQL})"
        )

        def fn(c: sqlite3.Connection) -> None:
            cur = c.execute(sql, _task_values(task))
            c.commit()
            if cur.rowcount != 1:
                raise ClaimLost(task.id, "legacy upsert cannot overwrite a claimed or terminal task")

        await self._run(fn)

    async def get_task(self, task_id: str) -> Optional[Task]:
        def fn(c: sqlite3.Connection):
            r = c.execute(f"SELECT {_TASK_SELECT} FROM tasks WHERE id=?", (task_id,)).fetchone()
            return self._row_to_task(r) if r else None

        return await self._run(fn)

    async def list_tasks(
        self,
        states: Optional[Iterable[TaskState]] = None,
        limit: int = 100,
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
                    f"SELECT {_TASK_SELECT} FROM tasks ORDER BY updated_at DESC, id DESC LIMIT ? OFFSET ?",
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
        self,
        task_id: str,
        *,
        expected_owner: Optional[str],
        expected_generation: int,
    ) -> bool:
        sql = (
            "UPDATE tasks SET claim_owner=NULL WHERE id=?"
            " AND claim_owner IS ? AND claim_generation=?"
            f" AND state NOT IN ({_TERMINAL_SQL})"
        )

        def fn(c: sqlite3.Connection) -> bool:
            with _transaction(c):
                cur = c.execute(sql, (task_id, expected_owner, int(expected_generation)))
                return cur.rowcount == 1

        return await self._run(fn)

    async def update_task(
        self,
        task: Task,
        *,
        expected_owner: Optional[str],
        expected_generation: int,
        release: bool = False,
        records: Any = None,
        records_key: Optional[str] = None,
        runs: Iterable[Run] = (),
    ) -> bool:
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
        args = (*_task_update_values(task, new_owner, generation), task.id, expected_owner, generation)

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
            id=r[0],
            title=r[1],
            goal=r[2],
            acceptance=json.loads(r[3]),
            state=TaskState(r[4]),
            created_at=r[5],
            updated_at=r[6],
            attempts=r[7],
            max_rework=r[8],
            origin=json.loads(r[9]),
            session_id=r[10],
            workspace=r[11],
            result=json.loads(r[12]),
            dedupe_key=r[13] if len(r) > 13 else None,
            claim_owner=r[14] if len(r) > 14 else None,
            claim_generation=int(r[15] or 0) if len(r) > 15 else 0,
        )

    async def upsert_run(
        self,
        run: Run,
        *,
        task_id: Optional[str] = None,
        expected_owner: Optional[str] = None,
        expected_generation: int = 0,
    ) -> None:
        guard = _resolve_claim(task_id, expected_owner, expected_generation)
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
                " artifacts, worker, token_usage FROM runs WHERE task_id=? ORDER BY started_at",
                (task_id,),
            ).fetchall()
            return [
                Run(
                    id=r[0],
                    task_id=r[1],
                    state=RunState(r[2]),
                    started_at=r[3],
                    ended_at=r[4],
                    result=json.loads(r[5]),
                    artifacts=[Artifact(**a) for a in json.loads(r[6])],
                    worker=r[7],
                    token_usage=json.loads(r[8]),
                )
                for r in rows
            ]

        return await self._run(fn)


__all__ = ["CLAIMABLE_TASK_STATES", "TaskStorageMixin"]
