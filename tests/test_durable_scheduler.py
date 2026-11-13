"""Durable scheduler integration tests with real SQLite files and no network."""
from __future__ import annotations

import asyncio
import json
from collections import Counter

import pytest

from svior.bus import EventBus
from svior.orchestration import Orchestrator
from svior.orchestration.orchestrator import RECORDS_PREFIX
from svior.storage import Storage
from svior.types import EventKind, RunState, TaskState


TIMEOUT = 10.0
TERMINAL = {TaskState.accepted, TaskState.failed, TaskState.cancelled,
            TaskState.takeover}


class FakeExecutor:
    """A complete workflow that requires no artifacts or provider calls."""

    def __init__(self, before_role=None):
        self.calls: list[tuple[str, str]] = []
        self.before_role = before_role

    async def __call__(self, *, text, session_id, task_id, workspace,
                       cancel_event, role):
        self.calls.append((task_id, role))
        if self.before_role is not None:
            await self.before_role(task_id, role)
        if role == "planner":
            return {"ok": True, "output": json.dumps({
                "steps": ["complete the task"], "artifacts": []})}
        if role == "executor":
            return {"ok": True, "output": "done", "artifacts": []}
        if role == "reviewer":
            return {"ok": True, "output": json.dumps({
                "verdict": "accept", "reason": "complete"})}
        raise AssertionError(role)

    def roles(self, task_id):
        return [role for called_id, role in self.calls if called_id == task_id]


class SchedulerEnv:
    def __init__(self, tmp_path):
        self.tmp_path = tmp_path
        self.bus = EventBus()
        self.storages = []
        self.orchestrators = []
        self.terminals: dict[str, asyncio.Event] = {}
        self.bus.subscribe(self._on_state, EventKind.task_state.value)

    async def _on_state(self, event):
        if event.payload.get("to") in {state.value for state in TERMINAL}:
            self.terminals.setdefault(event.task_id, asyncio.Event()).set()

    async def open_storage(self):
        storage = Storage(self.tmp_path / "scheduler.db")
        await storage.init()
        self.storages.append(storage)
        return storage

    def orchestrator(self, storage, executor, **kwargs):
        orch = Orchestrator(storage, self.bus, executor,
                            workspace_root=self.tmp_path / "workspaces",
                            poll_interval=0.01, **kwargs)
        self.orchestrators.append(orch)
        return orch

    async def terminal(self, storage, task_id, expected=TaskState.accepted):
        event = self.terminals.setdefault(task_id, asyncio.Event())
        await asyncio.wait_for(event.wait(), TIMEOUT)
        task = await storage.get_task(task_id)
        assert task is not None
        assert task.state == expected, task.result
        return task


@pytest.fixture
async def env(tmp_path):
    holder = SchedulerEnv(tmp_path)
    try:
        yield holder
    finally:
        try:
            for orch in reversed(holder.orchestrators):
                await orch.stop()
        finally:
            await holder.bus.close()
            for storage in reversed(holder.storages):
                await storage.close()


async def test_submission_before_start_survives_storage_reopen(env):
    storage = await env.open_storage()
    executor = FakeExecutor()
    original = env.orchestrator(storage, executor)
    submitted = await original.submit("persist before workers exist",
                                      dedupe_key="before-start")
    assert submitted.state == TaskState.queued
    records = await storage.kv_get(RECORDS_PREFIX + submitted.id)
    assert json.loads(records)["stages"] == {}
    assert executor.calls == []

    await storage.close()
    reopened = await env.open_storage()
    persisted = await reopened.get_task(submitted.id)
    assert persisted is not None
    assert persisted.dedupe_key == "before-start"
    assert persisted.state == TaskState.queued
    assert await reopened.kv_get(RECORDS_PREFIX + submitted.id) == records

    restarted = env.orchestrator(reopened, executor)
    await restarted.start()
    completed = await env.terminal(reopened, submitted.id)
    assert completed.result["accepted"] is True
    assert not completed.claim_owner
    assert executor.roles(submitted.id) == ["planner", "executor", "reviewer"]


async def test_busy_workers_preserve_more_tasks_than_old_queue_capacity(env):
    storage = await env.open_storage()
    occupied = asyncio.Event()
    release = asyncio.Event()
    workers = 2
    entered = set()

    async def hold_planners(task_id, role):
        if role == "planner":
            entered.add(task_id)
            if len(entered) == workers:
                occupied.set()
            await release.wait()

    executor = FakeExecutor(hold_planners)
    orch = env.orchestrator(storage, executor, workers=workers, queue_size=1)
    try:
        await orch.start()
        active = [await orch.submit(f"occupy worker {i}") for i in range(workers)]
        await asyncio.wait_for(occupied.wait(), TIMEOUT)
        pending = await asyncio.wait_for(asyncio.gather(*(
            orch.submit(f"durable backlog {i}") for i in range(8))), TIMEOUT)
        assert len(pending) > orch.queue_size
        for task in pending:
            persisted = await storage.get_task(task.id)
            assert persisted.state == TaskState.queued
            assert not persisted.claim_owner
            assert executor.roles(task.id) == []

        release.set()
        tasks = active + pending
        await asyncio.gather(*(env.terminal(storage, task.id) for task in tasks))
        for task in tasks:
            assert executor.roles(task.id) == ["planner", "executor", "reviewer"]
        states = await storage.recent_events(limit=500, kind=EventKind.task_state)
        assert not any(event.payload.get("to") == "failed" for event in states)
    finally:
        release.set()


async def test_concurrent_dedupe_creates_one_task_and_executes_once(env, monkeypatch):
    storage = await env.open_storage()
    executor = FakeExecutor()
    orch = env.orchestrator(storage, executor, workers=4)
    requests = 12
    all_read = asyncio.Event()
    reads = 0
    lookup = storage.get_task_by_dedupe_key

    async def concurrent_lookup(key):
        # Every caller sees the missing key before any INSERT can win. This
        # exercises the database constraint, not only submit's fast lookup.
        nonlocal reads
        result = await lookup(key)
        reads += 1
        if reads == requests:
            all_read.set()
        await asyncio.wait_for(all_read.wait(), TIMEOUT)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(storage, "get_task_by_dedupe_key", concurrent_lookup)
        submitted = await asyncio.wait_for(asyncio.gather(*(
            orch.submit(f"same request, contender {i}", dedupe_key="request-42")
            for i in range(requests))), TIMEOUT)

    task_ids = {task.id for task in submitted}
    assert len(task_ids) == 1
    task_id = submitted[0].id
    tasks = await storage.list_tasks(limit=requests + 1)
    assert [task.id for task in tasks] == [task_id]
    records = json.loads(await storage.kv_get(RECORDS_PREFIX + task_id))
    assert records["stages"] == {}
    created = await storage.recent_events(limit=50, kind=EventKind.task_created)
    assert [event.task_id for event in created] == [task_id]

    await orch.start()
    completed = await env.terminal(storage, task_id)
    duplicate = await orch.submit("retry after completion", dedupe_key="request-42")
    assert duplicate.id == completed.id
    assert duplicate.state == TaskState.accepted
    assert executor.roles(task_id) == ["planner", "executor", "reviewer"]
    assert len(await storage.list_runs(task_id)) == 1


async def test_claim_before_effects_crash_restarts_safely(env):
    storage = await env.open_storage()
    executor = FakeExecutor()
    original = env.orchestrator(storage, executor)
    task = await original.submit("crash immediately after the claim commits")
    abandoned = await storage.claim_next("dead-worker")
    assert abandoned.id == task.id
    assert abandoned.claim_owner == "dead-worker"
    assert abandoned.claim_generation > 0
    assert json.loads(await storage.kv_get(RECORDS_PREFIX + task.id))["stages"] == {}
    assert executor.calls == []

    # No orchestrator cleanup releases this claim: only startup recovery may
    # classify it as safe to run after the business database is reopened.
    await storage.close()
    reopened = await env.open_storage()
    persisted = await reopened.get_task(task.id)
    assert persisted.claim_owner == "dead-worker"
    assert persisted.claim_generation == abandoned.claim_generation
    restarted = env.orchestrator(reopened, executor)
    await restarted.start()
    completed = await env.terminal(reopened, task.id)
    assert completed.claim_generation > abandoned.claim_generation
    assert not completed.claim_owner
    assert executor.roles(task.id) == ["planner", "executor", "reviewer"]


async def test_shutdown_mid_tool_requires_takeover_without_replay(env):
    storage = await env.open_storage()
    effect_done = asyncio.Event()
    tool_cancelled = asyncio.Event()
    release = asyncio.Event()
    effects = []

    async def external_effect(task_id, role):
        if role == "executor":
            effects.append(task_id)
            effect_done.set()
            try:
                await release.wait()
            finally:
                tool_cancelled.set()

    executor = FakeExecutor(external_effect)
    original = env.orchestrator(storage, executor, workers=1)
    try:
        await original.start()
        task = await original.submit("external effect before result persistence")
        await asyncio.wait_for(effect_done.wait(), TIMEOUT)
        records = json.loads(await storage.kv_get(RECORDS_PREFIX + task.id))
        assert records["stages"]["0:executor"]["status"] == "running"
        await asyncio.wait_for(original.stop(), TIMEOUT)
        assert tool_cancelled.is_set()
        assert effects == [task.id]
        assert executor.roles(task.id) == ["planner", "executor"]
        assert (await storage.get_task(task.id)).claim_owner

        await storage.close()
        reopened = await env.open_storage()
        after_restart = FakeExecutor()
        restarted = env.orchestrator(reopened, after_restart)
        await restarted.start()
        quarantined = await env.terminal(reopened, task.id, TaskState.takeover)
        assert quarantined.result["uncertain"] is True
        assert not quarantined.claim_owner
        assert after_restart.calls == []
        assert effects == [task.id]
        records = json.loads(await reopened.kv_get(RECORDS_PREFIX + task.id))
        assert records["stages"]["0:planner"]["status"] == "completed"
        assert records["stages"]["0:executor"]["status"] == "interrupted"
        assert "0:reviewer" not in records["stages"]
    finally:
        release.set()


@pytest.mark.parametrize("delayed_role", ["planner", "executor"])
async def test_cancel_race_delayed_role_cannot_overwrite_terminal(
        env, monkeypatch, delayed_role):
    storage = await env.open_storage()
    entered = asyncio.Event()
    cancellation_received = asyncio.Event()
    release = asyncio.Event()
    worker_finished = asyncio.Event()

    async def delayed_result(task_id, role):
        if role == delayed_role:
            entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                # Model a runtime/tool that finishes after receiving cancel.
                cancellation_received.set()
                await release.wait()

    executor = FakeExecutor(delayed_result)
    orch = env.orchestrator(storage, executor, workers=1)
    run_task = orch._run_task

    async def observe_worker(claim):
        try:
            await run_task(claim)
        finally:
            worker_finished.set()

    monkeypatch.setattr(orch, "_run_task", observe_worker)
    try:
        await orch.start()
        task = await orch.submit("cancel while a role is still returning")
        await asyncio.wait_for(entered.wait(), TIMEOUT)
        assert await orch.cancel(task.id)
        cancelled = await env.terminal(storage, task.id, TaskState.cancelled)
        records_at_cancel = await storage.kv_get(RECORDS_PREFIX + task.id)
        await asyncio.wait_for(cancellation_received.wait(), TIMEOUT)
        release.set()
        await asyncio.wait_for(worker_finished.wait(), TIMEOUT)

        persisted = await storage.get_task(task.id)
        assert persisted.state == TaskState.cancelled
        assert persisted.result == cancelled.result
        assert persisted.claim_generation == cancelled.claim_generation
        assert not persisted.claim_owner
        assert await storage.kv_get(RECORDS_PREFIX + task.id) == records_at_cancel
        runs = await storage.list_runs(task.id)
        assert len(runs) == 1
        assert runs[0].state == RunState.cancelled
        assert runs[0].result["accepted"] is False
        expected = ["planner"] if delayed_role == "planner" else ["planner", "executor"]
        assert executor.roles(task.id) == expected
        assert not await orch.cancel(task.id)
    finally:
        release.set()


async def test_startup_classifier_failure_quarantines_task_before_workers(
        env, monkeypatch):
    storage = await env.open_storage()
    executor = FakeExecutor()
    orch = env.orchestrator(storage, executor, workers=2)
    bad = await orch.submit("cannot inspect this workflow safely")
    healthy = await orch.submit("other work should still execute")
    classifying = asyncio.Event()
    release_classifier = asyncio.Event()
    classify = orch._classify_task

    async def broken_classifier(task):
        if task.id == bad.id:
            classifying.set()
            await release_classifier.wait()
            raise RuntimeError("injected checkpoint inspection failure")
        await classify(task)

    monkeypatch.setattr(orch, "_classify_task", broken_classifier)
    starting = asyncio.create_task(orch.start())
    try:
        await asyncio.wait_for(classifying.wait(), TIMEOUT)
        assert executor.calls == []
        assert (await storage.get_task(healthy.id)).state == TaskState.queued
        release_classifier.set()
        await asyncio.wait_for(starting, TIMEOUT)
        await env.terminal(storage, healthy.id)

        quarantined = await storage.get_task(bad.id)
        assert quarantined.state == TaskState.queued
        assert quarantined.claim_owner
        assert quarantined.claim_generation > 0
        assert executor.roles(bad.id) == []
        assert executor.roles(healthy.id) == ["planner", "executor", "reviewer"]
        assert await storage.claim_next("probe-idle-worker") is None
        assert json.loads(await storage.kv_get(RECORDS_PREFIX + bad.id))["stages"] == {}
        errors = env.bus.history(kind=EventKind.error)
        assert any(event.payload.get("task_id") == bad.id
                   and "injected checkpoint inspection failure" in event.payload.get("reason", "")
                   for event in errors)
        assert Counter(task_id for task_id, _ in executor.calls) == {healthy.id: 3}
    finally:
        release_classifier.set()
        if not starting.done():
            starting.cancel()
        await asyncio.gather(starting, return_exceptions=True)


async def test_poll_discovers_tasks_without_submit_wakeup(env):
    storage = await env.open_storage()
    executor = FakeExecutor()
    worker_orch = env.orchestrator(storage, executor, workers=1)
    await worker_orch.start()
    # This submitter has a different Event; only the database connects them.
    submitter = env.orchestrator(storage, executor)
    task = await submitter.submit("discover by polling alone")
    await env.terminal(storage, task.id)
    assert executor.roles(task.id) == ["planner", "executor", "reviewer"]


async def test_legacy_delivered_without_evidence_requires_takeover(env):
    storage = await env.open_storage()
    from svior.types import Task
    legacy = Task(goal="historically delivered", state=TaskState.delivered)
    await storage.upsert_task(legacy)
    executor = FakeExecutor()
    orch = env.orchestrator(storage, executor)
    await orch.start()
    task = await env.terminal(storage, legacy.id, TaskState.takeover)
    assert task.result["uncertain"] is True
    assert executor.calls == []


async def test_terminal_projection_outage_retains_durable_outcome(env, monkeypatch):
    storage = await env.open_storage()
    executor = FakeExecutor()
    orch = env.orchestrator(storage, executor, workers=1)
    failed = asyncio.Event()
    settle = orch._best_effort_uncertain
    update = storage.update_task

    async def fail_terminal(task, **kwargs):
        if task.state == TaskState.accepted:
            raise RuntimeError("terminal storage outage")
        return await update(task, **kwargs)

    async def observed_failure(task_id, reason):
        try:
            await settle(task_id, reason)
        finally:
            failed.set()

    monkeypatch.setattr(storage, "update_task", fail_terminal)
    monkeypatch.setattr(orch, "_best_effort_uncertain", observed_failure)
    await orch.start()
    task = await orch.submit("save checkpoint despite result projection outage")
    await asyncio.wait_for(failed.wait(), TIMEOUT)
    persisted = await storage.get_task(task.id)
    assert persisted.state == TaskState.reviewing
    assert persisted.claim_owner
    await orch.stop()
    monkeypatch.setattr(storage, "update_task", update)
    restarted = env.orchestrator(storage, executor)
    await restarted.start()
    await env.terminal(storage, task.id)
    assert executor.roles(task.id) == ["planner", "executor", "reviewer"]
