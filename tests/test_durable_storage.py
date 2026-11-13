"""Phase 16 storage contract tests against real SQLite database files."""
from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import asynccontextmanager

import pytest

from svior.storage import (
    CLAIMABLE_TASK_STATES, RECOVERY_OWNER, Storage, ClaimLost,
)
from svior.types import Run, RunState, Task, TaskState


def records_key(task_id: str) -> str:
    return "orch:stages:" + task_id


def initial_records(task: Task) -> dict:
    return {"version": 2, "seq": 0, "attempt": task.attempts,
            "runs": {}, "stages": {}}


@asynccontextmanager
async def open_storage(path):
    storage = Storage(path)
    await storage.init()
    try:
        yield storage
    finally:
        await storage.close()


async def create(storage: Storage, *, state: TaskState = TaskState.queued,
                 goal: str = "durable work", dedupe_key: str | None = None) -> Task:
    task = Task(goal=goal, state=state, dedupe_key=dedupe_key)
    return await storage.create_task(task, initial_records(task), records_key(task.id))


async def test_create_task_rolls_back_task_when_initial_records_fail(tmp_path):
    db = tmp_path / "rollback.db"
    async with open_storage(db) as storage:
        with sqlite3.connect(db) as raw:
            raw.execute(
                "CREATE TRIGGER block_initial_records BEFORE INSERT ON kv"
                " WHEN NEW.key LIKE 'fail:%' BEGIN"
                " SELECT RAISE(ABORT, 'injected records failure'); END")
        task = Task(goal="must not become claimable", state=TaskState.queued)
        with pytest.raises(sqlite3.DatabaseError):
            await storage.create_task(task, initial_records(task), "fail:records")
        assert await storage.get_task(task.id) is None
        assert await storage.kv_get("fail:records") is None
        assert await storage.claim_next("worker") is None

        with sqlite3.connect(db) as raw:
            raw.execute("DROP TRIGGER block_initial_records")
        recovered = Task(goal="a later complete creation", state=TaskState.queued)
        created = await storage.create_task(
            recovered, initial_records(recovered), records_key(recovered.id))
        assert created.id == recovered.id
        assert json.loads(await storage.kv_get(records_key(recovered.id)))["version"] == 2


async def test_create_task_insert_dedupe_and_initial_records(tmp_path):
    db = tmp_path / "dedupe.db"
    async with open_storage(db) as first, open_storage(db) as second:
        original = await create(first, goal="winner", dedupe_key="stable-key")
        assert original.claim_owner is None and original.claim_generation == 0
        assert await second.get_task_by_dedupe_key("stable-key") == original
        assert await second.get_task_by_dedupe_key(None) is None

        loser = Task(goal="loser", state=TaskState.queued,
                     dedupe_key="stable-key")
        duplicate = await second.create_task(
            loser, {"version": 999}, records_key(loser.id))
        assert duplicate.id == original.id
        assert duplicate.goal == "winner"
        assert await second.kv_get(records_key(loser.id)) is None
        assert json.loads(await first.kv_get(records_key(original.id)))["version"] == 2

        replacement = Task(id=original.id, goal="replacement",
                           state=TaskState.queued)
        with pytest.raises(sqlite3.IntegrityError):
            await first.create_task(replacement, {"version": 3},
                                    "other:" + original.id)
        assert (await first.get_task(original.id)).goal == "winner"

        contenders = [Task(goal=f"contender {i}", state=TaskState.queued,
                           dedupe_key="race-key") for i in range(8)]
        stores = (first, second) * 4
        results = await asyncio.gather(*(
            store.create_task(task, {"owner": i}, records_key(task.id))
            for i, (store, task) in enumerate(zip(stores, contenders))))
        winner_id = results[0].id
        assert {result.id for result in results} == {winner_id}
        assert len(await first.list_tasks(limit=100)) == 2
        winner = next(task for task in contenders if task.id == winner_id)
        winner_index = contenders.index(winner)
        assert json.loads(await first.kv_get(records_key(winner_id))) == {
            "owner": winner_index}
        for i, task in enumerate(contenders):
            if i != winner_index:
                assert await first.kv_get(records_key(task.id)) is None


async def test_claim_next_explicit_states_across_connections(tmp_path):
    db = tmp_path / "claims.db"
    eligible = [TaskState.created, TaskState.queued, TaskState.rework,
                TaskState.planned, TaskState.leased, TaskState.executing,
                TaskState.reviewing]
    async with open_storage(db) as first, open_storage(db) as second, \
            open_storage(db) as third:
        tasks = []
        for state in [*eligible, TaskState.delivered, TaskState.accepted]:
            task = Task(goal=f"job {state.value}", state=state)
            await first.create_task(task, initial_records(task),
                                    records_key(task.id))
            tasks.append(task)
        stores = [first, second, third]
        claims = await asyncio.gather(*(
            stores[i % 3].claim_next(f"worker-{i}")
            for i in range(len(tasks) * 3)))
        claimed = [claim for claim in claims if claim is not None]
        assert len(claimed) == len(eligible)
        assert {claim.id for claim in claimed} == {
            task.id for task in tasks if task.state in eligible}
        assert all(claim.claim_owner and claim.claim_generation == 1
                   for claim in claimed)
        for task in tasks:
            persisted = await first.get_task(task.id)
            assert persisted.state == task.state  # claim does not alter business state
            if task.state in eligible:
                assert persisted.claim_owner is not None
            else:
                assert persisted.claim_owner is None


async def test_stale_claim_cannot_write_records_runs_or_task(tmp_path):
    db = tmp_path / "stale.db"
    async with open_storage(db) as first, open_storage(db) as second:
        created = await create(first)
        key = records_key(created.id)
        old = await first.claim_next("old-worker")
        new = await second.claim_task(created.id, "new-worker")
        assert new.claim_owner == "new-worker"
        assert new.claim_generation == old.claim_generation + 1
        original_records = await first.kv_get(key)

        stale_args = dict(task_id=created.id,
                          expected_owner=old.claim_owner,
                          expected_generation=old.claim_generation)
        with pytest.raises(ClaimLost):
            await first.kv_set(key, json.dumps({"stale": True}), **stale_args)
        with pytest.raises(ClaimLost):
            await first.upsert_run(Run(task_id=created.id,
                                       state=RunState.error), **stale_args)
        stale_task = await first.get_task(created.id)
        stale_task.result = {"accepted": True, "stale": True}
        assert not await first.update_task(
            stale_task, expected_owner=old.claim_owner,
            expected_generation=old.claim_generation, records={"stale": True},
            records_key=key, runs=(Run(task_id=created.id,
                                       state=RunState.error),))
        assert not await first.release_claim(
            created.id, expected_owner=old.claim_owner,
            expected_generation=old.claim_generation)
        assert await first.kv_get(key) == original_records
        assert await first.list_runs(created.id) == []
        assert (await first.get_task(created.id)).result == {}

        fresh_run = Run(task_id=created.id, state=RunState.running,
                        worker="new-worker")
        assert await second.update_task(
            new, expected_owner=new.claim_owner,
            expected_generation=new.claim_generation,
            records={"fresh": True}, records_key=key, runs=(fresh_run,))
        assert json.loads(await first.kv_get(key)) == {"fresh": True}
        assert (await first.list_runs(created.id))[0].worker == "new-worker"
        assert (await first.get_task(created.id)).state == TaskState.queued


async def test_terminal_projection_commits_result_records_run_and_release(tmp_path):
    db = tmp_path / "terminal.db"
    async with open_storage(db) as storage:
        created = await create(storage)
        claim = await storage.claim_next("worker")
        key = records_key(claim.id)
        records = {"version": 2, "seq": 1, "attempt": 0, "runs": {},
                   "stages": {"0:executor": {"status": "interrupted"}}}
        run = Run(task_id=claim.id, state=RunState.cancelled, started_at=1.0,
                  ended_at=2.0, worker="worker",
                  result={"accepted": False, "error": "cancelled by user"})
        claim.result = {"accepted": False, "error": "cancelled by user"}
        claim.state = TaskState.cancelled
        assert await storage.update_task(
            claim, expected_owner=claim.claim_owner,
            expected_generation=claim.claim_generation, release=True,
            records=records, records_key=key, runs=(run,))
        final = await storage.get_task(claim.id)
        assert final.state == TaskState.cancelled
        assert final.result == claim.result
        assert final.claim_owner is None
        assert final.claim_generation == claim.claim_generation
        assert json.loads(await storage.kv_get(key)) == records
        assert (await storage.list_runs(claim.id))[0].state == RunState.cancelled
        assert not await storage.update_task(
            final, expected_owner=claim.claim_owner,
            expected_generation=claim.claim_generation)

        unclaimed = await create(storage, goal="cancel before claim")
        unclaimed.result = {"accepted": False, "error": "cancelled"}
        unclaimed.state = TaskState.cancelled
        assert await storage.update_task(
            unclaimed, expected_owner=None, expected_generation=0,
            release=True)
        assert (await storage.get_task(unclaimed.id)).state == TaskState.cancelled


async def test_terminal_projection_rolls_back_all_writes_on_failure(tmp_path):
    db = tmp_path / "terminal-rollback.db"
    async with open_storage(db) as storage:
        created = await create(storage)
        claim = await storage.claim_next("worker")
        key = "fail-terminal:" + claim.id
        original_records = await storage.kv_get(records_key(claim.id))
        with sqlite3.connect(db) as raw:
            raw.execute(
                "CREATE TRIGGER block_terminal_records BEFORE INSERT ON kv"
                " WHEN NEW.key LIKE 'fail-terminal:%' BEGIN"
                " SELECT RAISE(ABORT, 'injected terminal records failure'); END")
        claim.result = {"accepted": False, "error": "cancelled by user"}
        claim.state = TaskState.cancelled
        with pytest.raises(sqlite3.DatabaseError):
            await storage.update_task(
                claim, expected_owner=claim.claim_owner,
                expected_generation=claim.claim_generation, release=True,
                records={"terminal": True}, records_key=key,
                runs=(Run(task_id=claim.id, state=RunState.cancelled),))

        persisted = await storage.get_task(claim.id)
        assert persisted.state == TaskState.queued
        assert persisted.result == {}
        assert persisted.claim_owner == "worker"
        assert persisted.claim_generation == claim.claim_generation
        assert await storage.kv_get(key) is None
        assert await storage.kv_get(records_key(claim.id)) == original_records
        assert await storage.list_runs(claim.id) == []
        with sqlite3.connect(db) as raw:
            raw.execute("DROP TRIGGER block_terminal_records")

        assert await storage.update_task(
            claim, expected_owner=claim.claim_owner,
            expected_generation=claim.claim_generation, release=True)
        assert (await storage.get_task(claim.id)).state == TaskState.cancelled


async def test_legacy_upsert_fixtures_and_guarded_terminal_writes(tmp_path):
    db = tmp_path / "legacy.db"
    async with open_storage(db) as storage:
        fixture = Task(goal="fixture", state=TaskState.created)
        await storage.upsert_task(fixture)
        fixture.transition(TaskState.queued)
        await storage.upsert_task(fixture)
        terminal_fixture = Task(goal="already done", state=TaskState.accepted)
        await storage.upsert_task(terminal_fixture)

        claim = await storage.claim_next("worker")
        assert claim.id == fixture.id
        locked = await storage.get_task(fixture.id)
        locked.goal = "claimed overwrite"
        with pytest.raises(ClaimLost):
            await storage.upsert_task(locked)

        claim.transition(TaskState.takeover)
        assert await storage.update_task(
            claim, expected_owner=claim.claim_owner,
            expected_generation=claim.claim_generation, release=True)
        terminal = await storage.get_task(fixture.id)
        terminal.goal = "terminal overwrite"
        with pytest.raises(ClaimLost):
            await storage.upsert_task(terminal)
        guard = dict(task_id=fixture.id, expected_owner=claim.claim_owner,
                     expected_generation=claim.claim_generation)
        with pytest.raises(ClaimLost):
            await storage.kv_set(records_key(fixture.id), "{}", **guard)
        with pytest.raises(ClaimLost):
            await storage.upsert_run(
                Run(task_id=fixture.id, state=RunState.done), **guard)
        assert (await storage.get_task(fixture.id)).goal == "fixture"


async def test_prepare_recovery_quarantines_delivered_and_is_idempotent(tmp_path):
    db = tmp_path / "recovery.db"
    async with open_storage(db) as storage:
        queued = await create(storage, goal="pending")
        delivered = await create(storage, goal="delivered",
                                 state=TaskState.delivered)
        active = await create(storage, goal="active",
                              state=TaskState.executing)
        terminal = await create(storage, goal="done", state=TaskState.accepted)
        assert await storage.claim_task(active.id, "dead-worker") is not None
        old_active = await storage.get_task(active.id)

        assert await storage.prepare_recovery() == 3
        rows = [await storage.get_task(task.id) for task in
                (queued, delivered, active, terminal)]
        assert rows[3].claim_owner is None and rows[3].claim_generation == 0
        for row in rows[:3]:
            assert row.claim_owner == RECOVERY_OWNER
            assert row.claim_generation >= 1
        assert (await storage.get_task(active.id)).claim_generation == \
            old_active.claim_generation + 1
        assert await storage.prepare_recovery() == 0
        assert await storage.claim_next("worker") is None

        pending = rows[0]
        assert await storage.release_claim(
            pending.id, expected_owner=RECOVERY_OWNER,
            expected_generation=pending.claim_generation)
        resumed = await storage.claim_next("worker")
        assert resumed.id == pending.id
        assert resumed.state == TaskState.queued
        assert resumed.claim_generation == pending.claim_generation + 1
        assert resumed.claim_owner == "worker"

        delivered_row = rows[1]
        assert await storage.release_claim(
            delivered_row.id, expected_owner=RECOVERY_OWNER,
            expected_generation=delivered_row.claim_generation)
        assert await storage.claim_next("worker-2") is None


async def test_init_migrates_legacy_task_table_idempotently(tmp_path):
    db = tmp_path / "old.db"
    with sqlite3.connect(db) as raw:
        raw.execute("""
            CREATE TABLE tasks (
                id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '',
                goal TEXT NOT NULL DEFAULT '',
                acceptance TEXT NOT NULL DEFAULT '[]', state TEXT NOT NULL,
                created_at REAL NOT NULL, updated_at REAL NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                max_rework INTEGER NOT NULL DEFAULT 1,
                origin TEXT NOT NULL DEFAULT '{}', session_id TEXT,
                workspace TEXT, result TEXT NOT NULL DEFAULT '{}')
        """)
        raw.execute(
            "INSERT INTO tasks(id, title, goal, acceptance, state, created_at,"
            " updated_at, attempts, max_rework, origin, session_id, workspace,"
            " result) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("legacy-1", "old", "old queued task", "[]", "queued", 1.0, 1.0,
             0, 1, "{}", "local", None, "{}"))

    async with open_storage(db) as first, open_storage(db) as second:
        migrated = await second.get_task("legacy-1")
        assert migrated.state == TaskState.queued
        assert migrated.dedupe_key is None
        assert migrated.claim_owner is None
        assert migrated.claim_generation == 0
        with sqlite3.connect(db) as raw:
            columns = {row[1] for row in raw.execute("PRAGMA table_info(tasks)")}
            indexes = {row[0] for row in raw.execute(
                "SELECT name FROM sqlite_master WHERE type='index'")}
        assert {"dedupe_key", "claim_owner", "claim_generation"} <= columns
        assert {"idx_tasks_dedupe", "idx_tasks_claimable",
                "idx_tasks_recovery"} <= indexes
        sql = f"""EXPLAIN QUERY PLAN
            SELECT id FROM tasks INDEXED BY idx_tasks_claimable
            WHERE claim_owner IS NULL AND state IN ({','.join(
                repr(s.value) for s in CLAIMABLE_TASK_STATES)})
            ORDER BY created_at, id LIMIT 1"""
        with sqlite3.connect(db) as raw:
            plan = "\n".join(row[3] for row in raw.execute(sql))
        assert "idx_tasks_claimable" in plan
        assert "USE TEMP B-TREE FOR ORDER BY" not in plan
        claim = await first.claim_next("worker")
        assert claim.id == "legacy-1" and claim.claim_generation == 1
