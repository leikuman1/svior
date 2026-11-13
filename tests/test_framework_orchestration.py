"""Framework-specific orchestration tests: the real LangGraph StateGraph,
the AsyncSqliteSaver checkpoint seam, replay safety and legacy migration.

Fake executor, real temporary checkpoint database, no network.
"""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import aiosqlite
import pytest

from svior.bus import EventBus
from svior.orchestration import Orchestrator
from svior.orchestration.orchestrator import (
    CHECKPOINT_DB_NAME,
    LEGACY_PREFIX,
    RECORDS_PREFIX,
    thread_id,
)
from svior.storage import Storage
from svior.types import EventKind, Task, TaskState


class FakeExecutor:
    """Canned planner/executor/reviewer writing the expected artifact."""

    def __init__(self, artifact_writer=None, artifacts=("out/result.txt",)):
        self.calls: list[str] = []
        self.artifact_writer = artifact_writer
        self.artifacts = list(artifacts)

    async def __call__(self, *, text, session_id, task_id, workspace,
                       cancel_event, role):
        self.calls.append(role)
        if role == "executor" and self.artifact_writer is not None:
            self.artifact_writer(Path(workspace))
            return {"ok": True, "output": "done", "usage": {"input_tokens": 20},
                    "artifacts": list(self.artifacts)}
        if role == "planner":
            return {"ok": True, "usage": {"input_tokens": 10, "output_tokens": 5},
                    "output": json.dumps({"plan": ["step one"],
                                          "artifacts": list(self.artifacts)})}
        if role == "reviewer":
            return {"ok": True, "usage": {"output_tokens": 3},
                    "output": json.dumps({"verdict": "accept", "reason": "ok"})}
        raise AssertionError(role)


def write_result(ws: Path) -> None:
    d = ws / "out"
    d.mkdir(parents=True, exist_ok=True)
    (d / "result.txt").write_text("result body", "utf-8")


@pytest.fixture
async def env(tmp_path):
    storage = Storage(tmp_path / "orch.db")
    await storage.init()
    bus = EventBus()
    holder = {"storage": storage, "bus": bus, "orch": None, "tmp": tmp_path}
    yield holder
    orch = holder.get("orch")
    if orch is not None:
        try:
            await orch.stop()
        except Exception:
            pass
    await bus.close()
    await storage.close()


async def make_orch(holder, executor, **kw) -> Orchestrator:
    orch = Orchestrator(holder["storage"], holder["bus"], executor,
                        workspace_root=holder["tmp"] / "root", **kw)
    holder["orch"] = orch
    await orch.start()
    return orch


def state_is(storage, task_id, state):
    async def pred():
        t = await storage.get_task(task_id)
        return t is not None and t.state == state
    return pred


async def eventually(pred, timeout: float = 8.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if await pred():
            return True
        await asyncio.sleep(0.02)
    return False


class TestRealGraph:
    async def test_compiled_graph_has_workflow_topology(self, env):
        orch = await make_orch(env, FakeExecutor())
        nodes = set(orch._graph.get_graph().nodes)
        assert {"planner", "executor", "verify", "reviewer", "rework",
                "finish"} <= nodes
        edges = {(e.source, e.target) for e in orch._graph.get_graph().edges}
        # the conditional rework cycle and the linear pipeline exist in the
        # compiled graph — not just in names
        assert ("rework", "planner") in edges
        assert ("finish", "__end__") in edges
        assert ("__start__", "planner") in edges

    async def test_checkpoint_db_is_independent_of_business_storage(self, env, tmp_path):
        orch = await make_orch(env, FakeExecutor(artifact_writer=write_result))
        task = await orch.submit("write it")
        assert await eventually(state_is(env["storage"], task.id, TaskState.accepted))
        await orch.stop()
        # the checkpoint database exists at workspace_root.parent and is a
        # different file from the svior storage database
        ck = tmp_path / CHECKPOINT_DB_NAME
        assert ck.is_file() and ck != (tmp_path / "orch.db")

        conn = await aiosqlite.connect(str(ck))
        try:
            from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
            saver = AsyncSqliteSaver(conn)
            await saver.setup()
            tup = await saver.aget_tuple(
                {"configurable": {"thread_id": thread_id(task.id)}})
            assert tup is not None
            # terminal outcome is durably checkpointed in the graph state
            values = tup.checkpoint["channel_values"]
            assert values.get("outcome", {}).get("state") == "accepted"
        finally:
            await conn.close()

    async def test_checkpoint_state_carries_workflow_outcome(self, env):
        orch = await make_orch(env, FakeExecutor(artifact_writer=write_result))
        task = await orch.submit("write it")
        assert await eventually(state_is(env["storage"], task.id, TaskState.accepted))
        snap = await orch._graph.aget_state(
            {"configurable": {"thread_id": thread_id(task.id)}})
        assert snap.values.get("outcome", {}).get("state") == "accepted"
        assert snap.values.get("verdict", {}).get("verdict") == "accept"
        assert snap.values.get("evidence_ok") is True
        await orch.stop()

    async def test_threads_are_namespaced_per_task(self, env):
        ex = FakeExecutor(artifact_writer=write_result)
        orch = await make_orch(env, ex)
        t1 = await orch.submit("job one")
        t2 = await orch.submit("job two")
        assert await eventually(state_is(env["storage"], t1.id, TaskState.accepted))
        assert await eventually(state_is(env["storage"], t2.id, TaskState.accepted))
        snap1 = await orch._graph.aget_state(
            {"configurable": {"thread_id": thread_id(t1.id)}})
        snap2 = await orch._graph.aget_state(
            {"configurable": {"thread_id": thread_id(t2.id)}})
        assert snap1.values.get("task_id") == t1.id
        assert snap2.values.get("task_id") == t2.id
        await orch.stop()


class TestReplaySafety:
    async def test_resumed_graph_replays_completed_stage_from_record(self, env):
        # Crash between the planner checkpoint and the executor node: on
        # restart the planner's durable record is replayed as pure state and
        # the workflow continues — no provider call is repeated.
        ex = FakeExecutor(artifact_writer=write_result)
        orch = await make_orch(env, ex, workers=1)

        checkpointed = asyncio.Event()

        async def crash_after_first_node(task_id, payload, config):
            # Streaming updates arrive before the checkpoint commit. Use an
            # interrupt boundary so this test actually crashes after it.
            await orch._graph.ainvoke(payload, config,
                interrupt_after=["planner"], durability="sync")
            checkpointed.set()

        orch._stream_graph = crash_after_first_node
        task = await orch.submit("write it")
        await asyncio.wait_for(checkpointed.wait(), 8)
        assert await eventually(state_is(env["storage"], task.id, TaskState.planned))
        await orch.stop()

        fresh = await make_orch(env, ex)
        assert await eventually(state_is(env["storage"], task.id, TaskState.accepted))
        assert ex.calls.count("planner") == 1
        assert ex.calls == ["planner", "executor", "reviewer"]
        snap = await fresh._graph.aget_state(
            {"configurable": {"thread_id": thread_id(task.id)}})
        assert snap.values.get("outcome", {}).get("state") == "accepted"

    async def test_running_stage_record_never_reaches_the_graph(self, env):
        # A durable record left mid-run escalates to takeover before the
        # graph can resume and re-invoke the role.
        storage = env["storage"]
        t = Task(title="mid-role", goal="g")
        t.transition(TaskState.executing)
        await storage.upsert_task(t)
        records = {"version": 2, "seq": 2, "attempt": 0, "runs": {"0": {
            "id": "run-x", "started_at": time.time()}}, "stages": {
            "0:executor": {"role": "executor", "attempt": 0, "generation": 2,
                           "run_id": "run-x", "status": "running",
                           "started_at": time.time(), "owner": "orch-old"}}}
        await storage.kv_set(RECORDS_PREFIX + t.id, json.dumps(records))
        ex = FakeExecutor()
        orch = await make_orch(env, ex)
        assert await eventually(state_is(storage, t.id, TaskState.takeover))
        assert ex.calls == []
        got = await storage.get_task(t.id)
        assert got.result["uncertain"] is True

    async def test_checkpoint_outcome_projects_terminal_without_rerun(self, env):
        # Crash after the finish checkpoint but before the terminal task
        # projection: restart reads the checkpointed outcome and closes the
        # task — no role runs again.
        ex = FakeExecutor(artifact_writer=write_result)
        orch = await make_orch(env, ex, workers=1)

        seen = {"n": 0}

        async def crash_after_finish(task_id, payload, config):
            # Finish the graph durably, skipping the domain projection.
            await orch._graph.ainvoke(payload, config, durability="sync")
            seen["n"] = 5

        orch._stream_graph = crash_after_finish
        task = await orch.submit("write it")
        assert await eventually(lambda: asyncio.sleep(0, result=seen["n"] >= 5))
        await orch.stop()
        assert (await env["storage"].get_task(task.id)).state == TaskState.reviewing

        fresh = await make_orch(env, ex)
        assert await eventually(state_is(env["storage"], task.id, TaskState.accepted))
        assert ex.calls == ["planner", "executor", "reviewer"]
        t = await env["storage"].get_task(task.id)
        assert t.result["accepted"] is True


class TestLegacyMigration:
    async def test_legacy_running_blob_takes_over(self, env):
        storage = env["storage"]
        t = Task(title="legacy", goal="g")
        t.transition(TaskState.executing)
        await storage.upsert_task(t)
        blob = {"version": 1, "generation": 3, "attempt": 0,
                "phase": "executor", "status": "running",
                "stages": {"0:planner": {"role": "planner", "status": "completed"}}}
        await storage.kv_set(LEGACY_PREFIX + t.id, json.dumps(blob))
        ex = FakeExecutor()
        orch = await make_orch(env, ex)
        assert await eventually(state_is(storage, t.id, TaskState.takeover))
        assert ex.calls == []
        got = await storage.get_task(t.id)
        assert got.result["uncertain"] is True

    async def test_legacy_pending_executor_blob_takes_over(self, env):
        # Mid-pipeline but between stages: the old system proves the executor
        # never started, yet the new graph has no state for it — stay
        # conservative instead of replaying anything.
        storage = env["storage"]
        t = Task(title="legacy", goal="g")
        t.transition(TaskState.planned)
        await storage.upsert_task(t)
        blob = {"version": 1, "generation": 2, "attempt": 0,
                "phase": "executor", "status": "pending",
                "stages": {"0:planner": {"role": "planner", "status": "completed"}}}
        await storage.kv_set(LEGACY_PREFIX + t.id, json.dumps(blob))
        ex = FakeExecutor()
        orch = await make_orch(env, ex)
        assert await eventually(state_is(storage, t.id, TaskState.takeover))
        assert ex.calls == []

    async def test_legacy_queued_never_started_runs_fresh(self, env):
        storage = env["storage"]
        t = Task(title="legacy-queued", goal="g")
        t.transition(TaskState.queued)
        await storage.upsert_task(t)
        blob = {"version": 1, "generation": 0, "attempt": 0,
                "phase": "planner", "status": "pending", "stages": {}}
        await storage.kv_set(LEGACY_PREFIX + t.id, json.dumps(blob))
        ex = FakeExecutor(artifact_writer=write_result)
        orch = await make_orch(env, ex)
        assert await eventually(state_is(storage, t.id, TaskState.accepted))
        assert ex.calls == ["planner", "executor", "reviewer"]

    async def test_legacy_unprojected_terminal_blob_projects(self, env):
        # The old orchestrator wrote the terminal record before the task row;
        # the projection must complete on migration.
        storage = env["storage"]
        t = Task(title="legacy-terminal", goal="g")
        await storage.upsert_task(t)
        blob = {"version": 1, "generation": 4, "attempt": 0,
                "phase": "executor", "status": "terminal",
                "stages": {"0:planner": {"role": "planner", "status": "completed"}},
                "terminal": {"state": "cancelled", "from": "executing",
                             "reason": "cancelled by user",
                             "result": {"accepted": False, "error": "cancelled by user",
                                        "output": ""},
                             "run_state": "cancelled", "attempts": 0}}
        await storage.kv_set(LEGACY_PREFIX + t.id, json.dumps(blob))
        ex = FakeExecutor()
        orch = await make_orch(env, ex)
        assert await eventually(state_is(storage, t.id, TaskState.cancelled))
        assert ex.calls == []
        events = await storage.recent_events(limit=50, task_id=t.id)
        assert any(e.kind == EventKind.task_state
                   and e.payload.get("to") == "cancelled" for e in events)
