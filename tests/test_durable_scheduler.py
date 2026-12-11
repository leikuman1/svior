"""Durable scheduler integration tests with real SQLite files and no network."""
from __future__ import annotations

import asyncio
import json

import pytest

from svior.bus import EventBus
from svior.orchestration import Orchestrator
from svior.orchestration.orchestrator import RECORDS_PREFIX
from svior.storage import Storage
from svior.types import EventKind, TaskState


TIMEOUT = 10.0
TERMINAL = {TaskState.accepted, TaskState.failed, TaskState.cancelled, TaskState.takeover}


class FakeExecutor:
    """Single-role executor requiring no provider calls."""

    def __init__(self, before_role=None):
        self.calls: list[tuple[str, str]] = []
        self.before_role = before_role

    async def __call__(self, *, text, session_id, task_id, workspace, cancel_event, role):
        self.calls.append((task_id, role))
        if self.before_role is not None:
            await self.before_role(task_id, role)
        assert role == "executor"
        return {"ok": True, "output": "done", "artifacts": []}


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
        orch = Orchestrator(
            storage,
            self.bus,
            executor,
            workspace_root=self.tmp_path / "workspaces",
            poll_interval=0.01,
            **kwargs,
        )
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


async def test_shutdown_mid_tool_requires_takeover_without_replay(env):
    storage = await env.open_storage()
    effect_done = asyncio.Event()
    tool_cancelled = asyncio.Event()
    release = asyncio.Event()
    effects = []

    async def external_effect(task_id, role):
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
        assert records["stages"]["1:executor"]["status"] == "running"
        await asyncio.wait_for(original.stop(), TIMEOUT)
        assert tool_cancelled.is_set()
        assert effects == [task.id]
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
        records = json.loads(await reopened.kv_get(RECORDS_PREFIX + task.id))
        assert records["stages"]["1:executor"]["status"] == "interrupted"
    finally:
        release.set()
