"""Phase-03 orchestration tests: queue, workers, leases, pipeline, artifacts,
reviewer fail-closed, cancellation, takeover, recovery, worktree.

All tests use an injected fake executor — no provider/network involved.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from svior.bus import EventBus
from svior.orchestration import Orchestrator
from svior.orchestration.lease import LeaseManager
from svior.orchestration.reviewer import parse_verdict
from svior.storage import Storage
from svior.types import (
    Artifact,
    EventKind,
    Run,
    RunState,
    Task,
    TaskState,
    sha256_file,
)


async def eventually(pred, timeout: float = 8.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if await pred():
            return True
        await asyncio.sleep(0.02)
    return False


class FakeExecutor:
    """Scripted executor recording every call.

    behaviors: dict role -> callable(text, task_id, workspace, cancel_event) -> dict
    """

    def __init__(self, planner_output=None, executor_output="done",
                 reviewer_output=None, artifacts=None, artifact_writer=None):
        self.calls: list[dict] = []
        self.planner_output = planner_output
        self.executor_output = executor_output
        self.reviewer_output = reviewer_output
        self.artifacts = artifacts or []
        self.artifact_writer = artifact_writer

    async def __call__(self, *, text, session_id, task_id, workspace,
                       cancel_event, role):
        self.calls.append({
            "role": role, "text": text, "session_id": session_id,
            "task_id": task_id, "workspace": workspace,
        })
        ws = Path(workspace)
        if role == "planner":
            out = self.planner_output if self.planner_output is not None else json.dumps({
                "plan": ["step one", "step two"],
                "artifacts": ["out/result.txt"],
            })
            return {"ok": True, "output": out,
                    "usage": {"input_tokens": 10, "output_tokens": 5},
                    "artifacts": []}
        if role == "executor":
            if self.artifact_writer is not None:
                self.artifact_writer(ws)
            return {"ok": True, "output": self.executor_output,
                    "usage": {"input_tokens": 20},
                    "artifacts": list(self.artifacts)}
        if role == "reviewer":
            out = self.reviewer_output if self.reviewer_output is not None else json.dumps({
                "verdict": "accept", "reason": "criteria met",
            })
            return {"ok": True, "output": out,
                    "usage": {"output_tokens": 3},
                    "artifacts": []}
        raise AssertionError(f"unknown role {role}")


ACCEPT = json.dumps({"verdict": "accept", "reason": "criteria met"})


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
    orch = Orchestrator(
        holder["storage"], holder["bus"], executor,
        workspace_root=holder["tmp"] / "root", **kw)
    holder["orch"] = orch
    await orch.start()
    return orch


def state_is(storage, task_id, state):
    async def pred():
        t = await storage.get_task(task_id)
        return t is not None and t.state == state
    return pred


# ---------------------------------------------------------------------------
# reviewer verdict parsing (fail-closed)
# ---------------------------------------------------------------------------


class TestVerdictParsing:
    def test_explicit_accept(self):
        v = parse_verdict('{"verdict": "accept", "reason": "ok"}')
        assert v == {"verdict": "accept", "reason": "ok", "explicit": True}

    def test_explicit_fail(self):
        v = parse_verdict('sure! {"verdict": "fail", "reason": "tests missing"}')
        assert v["verdict"] == "fail" and v["explicit"] is True

    def test_garbage_fails_closed(self):
        v = parse_verdict("It looks great, I am confident it works.")
        assert v["verdict"] == "fail" and v["explicit"] is False

    def test_empty_fails_closed(self):
        assert parse_verdict("")["verdict"] == "fail"
        assert parse_verdict("   ")["verdict"] == "fail"

    def test_invalid_verdict_value_fails_closed(self):
        v = parse_verdict('{"verdict": "probably fine", "reason": "x"}')
        assert v["verdict"] == "fail"

    def test_missing_verdict_key_fails_closed(self):
        v = parse_verdict('{"result": "accept"}')
        assert v["verdict"] == "fail"

    def test_fenced_json(self):
        v = parse_verdict('analysis...\n```json\n{"verdict": "accept", "reason": "r"}\n```')
        assert v["verdict"] == "accept"


# ---------------------------------------------------------------------------
# lease manager
# ---------------------------------------------------------------------------


class TestLeases:
    async def test_acquire_renew_release_expire(self, tmp_path):
        s = Storage(tmp_path / "lease.db")
        await s.init()
        lm = LeaseManager(s, ttl=0.05, heartbeat=10)
        assert await lm.acquire("t1", "w1") is not None
        assert await lm.acquire("t1", "w2") is None  # held
        assert await lm.renew("t1", "w1") is True   # TTL extended
        assert await lm.acquire("t1", "w2") is None  # still held after renew
        assert await lm.renew("t1", "w2") is False  # wrong owner
        await asyncio.sleep(0.08)  # TTL lapses
        assert await lm.acquire("t1", "w2") is not None  # expired steal
        await lm.release("t1", "w2")
        assert await lm.acquire("t1", "w1") is not None  # released
        await lm.force_release("t1")
        assert await lm.acquire("t1", "w9") is not None
        await s.close()


# ---------------------------------------------------------------------------
# pipeline
# ---------------------------------------------------------------------------


class TestPipeline:
    async def test_full_pipeline_accept(self, env):
        ex = FakeExecutor(artifacts=["out/result.txt"], artifact_writer=write_result)
        orch = await make_orch(env, ex)
        task = await orch.submit("write the result file", acceptance=["file exists"],
                                 session_id="s-42", origin={"channel": "local"})
        assert await eventually(state_is(env["storage"], task.id, TaskState.accepted))

        # roles ran in order, kwargs contract honored
        assert [c["role"] for c in ex.calls] == ["planner", "executor", "reviewer"]
        assert all(c["session_id"] == "s-42" for c in ex.calls)
        # plan text was passed to the executor
        exec_text = next(c["text"] for c in ex.calls if c["role"] == "executor")
        assert "step one" in exec_text

        # run persisted with real hash + merged usage
        runs = await env["storage"].list_runs(task.id)
        assert runs[0].state == RunState.done
        assert runs[0].token_usage == {"input_tokens": 30, "output_tokens": 8}
        art: Artifact = runs[0].artifacts[0]
        ws = Path(task.workspace) / "out" / "result.txt"
        assert art.exists and art.sha256 == sha256_file(str(ws))

        # task.result carries the output string for delivery
        t = await env["storage"].get_task(task.id)
        assert t.result["output"] == "done"
        assert t.result["accepted"] is True

        # events persisted: task_created, task_state transitions, artifacts
        evs = await env["storage"].recent_events(limit=200, task_id=task.id)
        kinds = {e.kind for e in evs}
        assert {EventKind.task_created, EventKind.task_state,
                EventKind.artifacts} <= kinds
        # accepted is the terminal verified state; the app reacts to the
        # task_state -> accepted event (no premature delivered/delivery).
        assert not any(e.kind == EventKind.delivery for e in evs)
        acc = [e for e in evs if e.kind == EventKind.task_state
               and e.payload.get("to") == "accepted"]
        assert acc
        # every persisted event has an id -> app-side "append only if id is None"
        # never double-appends orchestration events.
        assert all(e.id is not None for e in evs)
        arts_ev = next(e for e in evs if e.kind == EventKind.artifacts)
        assert arts_ev.payload["hashes"]["out/result.txt"] == art.sha256

    async def test_plan_declared_artifacts_count_even_if_executor_silent(self, env):
        # planner declares the artifact; executor forgets to list it but
        # writes the file -> union of plan + executor artifacts is verified.
        ex = FakeExecutor()

        async def executor(*, text, session_id, task_id, workspace, cancel_event, role):
            if role == "executor":
                write_result(Path(workspace))
                return {"ok": True, "output": "done", "usage": {}, "artifacts": []}
            return await FakeExecutor.__call__(
                ex, text=text, session_id=session_id, task_id=task_id,
                workspace=workspace, cancel_event=cancel_event, role=role)

        orch = await make_orch(env, executor)
        task = await orch.submit("do it")
        assert await eventually(state_is(env["storage"], task.id, TaskState.accepted))

    async def test_missing_artifact_blocks_acceptance(self, env):
        # executor claims an artifact it never wrote; reviewer says accept.
        ex = FakeExecutor(artifacts=["out/result.txt"], artifact_writer=None,
                          reviewer_output=ACCEPT)
        orch = await make_orch(env, ex, max_rework=0)
        task = await orch.submit("write the file")
        assert await eventually(state_is(env["storage"], task.id, TaskState.failed))
        t = await env["storage"].get_task(task.id)
        assert "missing or not fresh" in t.result["error"]

    async def test_stale_artifact_blocks_acceptance(self, env):
        def write_stale(ws: Path) -> None:
            d = ws / "out"
            d.mkdir(parents=True, exist_ok=True)
            f = d / "result.txt"
            f.write_text("old", "utf-8")
            old = time.time() - 3600
            os.utime(f, (old, old))

        ex = FakeExecutor(artifacts=["out/result.txt"], artifact_writer=write_stale,
                          reviewer_output=ACCEPT)
        orch = await make_orch(env, ex, max_rework=0)
        task = await orch.submit("write the file")
        assert await eventually(state_is(env["storage"], task.id, TaskState.failed))
        t = await env["storage"].get_task(task.id)
        assert "missing or not fresh" in t.result["error"]

    async def test_traversal_artifact_rejected(self, env, tmp_path):
        def write_escape(ws: Path) -> None:
            (ws.parent / "escape.txt").write_text("escaped", "utf-8")

        ex = FakeExecutor(artifacts=["../escape.txt"], artifact_writer=write_escape,
                          reviewer_output=ACCEPT)
        orch = await make_orch(env, ex, max_rework=0)
        task = await orch.submit("escape attempt")
        assert await eventually(state_is(env["storage"], task.id, TaskState.failed))
        t = await env["storage"].get_task(task.id)
        assert "missing or not fresh" in t.result["error"]
        # the outside file was written by the fake executor but never blessed
        assert (tmp_path / "root" / "escape.txt").exists()

    async def test_reviewer_garbage_fails_closed(self, env):
        ex = FakeExecutor(artifacts=["out/result.txt"], artifact_writer=write_result,
                          reviewer_output="I am confident this is fine.")
        orch = await make_orch(env, ex, max_rework=0)
        task = await orch.submit("do it")
        assert await eventually(state_is(env["storage"], task.id, TaskState.failed))
        t = await env["storage"].get_task(task.id)
        assert "fail-closed" in t.result["error"] or "no explicit JSON" in t.result["error"]

    async def test_reviewer_explicit_fail(self, env):
        ex = FakeExecutor(artifacts=["out/result.txt"], artifact_writer=write_result,
                          reviewer_output=json.dumps(
                              {"verdict": "fail", "reason": "tests did not run"}))
        orch = await make_orch(env, ex, max_rework=0)
        task = await orch.submit("do it")
        assert await eventually(state_is(env["storage"], task.id, TaskState.failed))
        t = await env["storage"].get_task(task.id)
        assert "tests did not run" in t.result["error"]

    async def test_bounded_rework_then_accept(self, env):
        ex = FakeExecutor(artifacts=["out/result.txt"], artifact_writer=write_result)
        n = {"i": 0}
        orig = FakeExecutor.__call__

        async def flaky(self, *, text, session_id, task_id, workspace, cancel_event, role):
            if role == "reviewer":
                n["i"] += 1
                if n["i"] == 1:
                    # Short-circuit without orig: record the call explicitly so
                    # the total still counts every pipeline role invocation.
                    ex.calls.append({"role": role, "text": text,
                                     "session_id": session_id, "task_id": task_id,
                                     "workspace": workspace})
                    return {"ok": True, "usage": {},
                            "output": json.dumps({"verdict": "fail", "reason": "not yet"})}
            return await orig(self, text=text, session_id=session_id,
                              task_id=task_id, workspace=workspace,
                              cancel_event=cancel_event, role=role)

        FakeExecutor.__call__ = flaky
        try:
            orch = await make_orch(env, ex, max_rework=1)
            task = await orch.submit("do it")
            assert await eventually(state_is(env["storage"], task.id, TaskState.accepted))
        finally:
            FakeExecutor.__call__ = orig
        t = await env["storage"].get_task(task.id)
        assert t.attempts == 1
        assert len(ex.calls) == 6  # full pipeline ran twice

    async def test_no_fake_success_when_provider_absent(self, env):
        # executor surface reports provider absence: never accepted.
        async def executor(*, text, session_id, task_id, workspace, cancel_event, role):
            return {"ok": False, "output": "provider absent: no api key",
                    "usage": {}, "artifacts": []}

        orch = await make_orch(env, executor, max_rework=0)
        task = await orch.submit("do it")
        assert await eventually(state_is(env["storage"], task.id, TaskState.failed))
        t = await env["storage"].get_task(task.id)
        assert t.state == TaskState.failed
        assert "provider absent" in t.result["error"]

    async def test_executor_exception_counts_as_failure(self, env):
        async def executor(*, text, session_id, task_id, workspace, cancel_event, role):
            raise RuntimeError("boom")

        orch = await make_orch(env, executor, max_rework=0)
        task = await orch.submit("do it")
        assert await eventually(state_is(env["storage"], task.id, TaskState.failed))

    async def test_executor_malformed_result_counts_as_failure(self, env):
        async def executor(*, text, session_id, task_id, workspace, cancel_event, role):
            return "just a string, wrong shape"

        orch = await make_orch(env, executor, max_rework=0)
        task = await orch.submit("do it")
        assert await eventually(state_is(env["storage"], task.id, TaskState.failed))


# ---------------------------------------------------------------------------
# queue / concurrency
# ---------------------------------------------------------------------------


class TestQueue:
    async def test_queue_full_fails_task_not_orphaned(self, env):
        started = asyncio.Event()
        release = asyncio.Event()

        async def executor(*, text, session_id, task_id, workspace, cancel_event, role):
            if role == "planner":
                started.set()
                await release.wait()
            return {"ok": True, "output": "x", "usage": {}, "artifacts": []}

        orch = await make_orch(env, executor, workers=1, queue_size=1)
        t1 = await orch.submit("first")
        assert await eventually(_is_set(started))
        t2 = await orch.submit("second")   # fills the queue
        t3 = await orch.submit("third")    # queue full -> explicit failure
        assert t3.state == TaskState.failed
        t3_db = await env["storage"].get_task(t3.id)
        assert t3_db.state == TaskState.failed
        assert "queue full" in t3_db.result["error"]
        # delivery event emitted so the origin is notified, not orphaned
        evs = await env["storage"].recent_events(limit=100, task_id=t3.id)
        assert any(e.kind == EventKind.message_out for e in evs)
        release.set()

    async def test_rework_requeue_not_lost_with_two_workers(self, env):
        # Regression: rework used to be enqueued while the lease was still
        # held; with workers=2 the other worker popped the entry, failed the
        # lease CAS and the task stayed queued forever.
        ex = FakeExecutor(artifacts=["out/result.txt"], artifact_writer=write_result)
        n = {"i": 0}
        orig = FakeExecutor.__call__

        async def flaky(self, *, text, session_id, task_id, workspace,
                        cancel_event, role):
            if role == "reviewer":
                n["i"] += 1
                if n["i"] == 1:
                    await asyncio.sleep(0.05)  # widen the race window
                    return {"ok": True, "usage": {},
                            "output": json.dumps(
                                {"verdict": "fail", "reason": "not yet"})}
            return await orig(self, text=text, session_id=session_id,
                              task_id=task_id, workspace=workspace,
                              cancel_event=cancel_event, role=role)

        FakeExecutor.__call__ = flaky
        try:
            orch = await make_orch(env, ex, workers=2)  # default max_rework=1
            task = await orch.submit("do it")
            assert await eventually(
                state_is(env["storage"], task.id, TaskState.accepted), timeout=10)
        finally:
            FakeExecutor.__call__ = orig

    async def test_default_rework_terminates_on_persistent_failure(self, env):
        # no-key engine style failure: ok=False with only an "error" field.
        async def executor(*, text, session_id, task_id, workspace,
                           cancel_event, role):
            return {"ok": False, "error": "no api key", "usage": {},
                    "artifacts": []}

        orch = await make_orch(env, executor)  # default max_rework=1
        task = await orch.submit("do it")
        assert await eventually(
            state_is(env["storage"], task.id, TaskState.failed), timeout=8)
        t = await env["storage"].get_task(task.id)
        assert t.attempts == 2  # initial attempt + one bounded rework
        assert t.result["error"]  # reason preserved, not stripped empty

    async def test_two_workers_share_queue(self, env):
        # The canned planner plan declares out/result.txt, so the executor must
        # actually write it or the fail-closed artifact check rejects the task.
        ex = FakeExecutor(artifacts=["out/result.txt"], artifact_writer=write_result,
                          reviewer_output=ACCEPT)
        orch = await make_orch(env, ex, workers=2, queue_size=8)
        tasks = [await orch.submit(f"job {i}") for i in range(4)]
        ok = await eventually(lambda: _all_terminal(env["storage"], [t.id for t in tasks],
                                                   TaskState.accepted))
        assert ok


def _is_set(ev: asyncio.Event):
    # Factory matching state_is(): eventually() awaits pred(), so the
    # predicate must be a callable, not a bare coroutine.
    def pred():
        return asyncio.sleep(0, result=ev.is_set())
    return pred


async def _all_terminal(storage, task_ids, state):
    for tid in task_ids:
        t = await storage.get_task(tid)
        if t is None or t.state != state:
            return False
    return True


# ---------------------------------------------------------------------------
# cancellation / takeover
# ---------------------------------------------------------------------------


class TestInterruption:
    async def test_cancel_before_start(self, env):
        async def executor(*, text, session_id, task_id, workspace, cancel_event, role):
            raise AssertionError("should never run")

        orch = Orchestrator(env["storage"], env["bus"], executor,
                            workspace_root=env["tmp"] / "root")
        task = await orch.submit("never runs")
        assert await orch.cancel(task.id) is True
        t = await env["storage"].get_task(task.id)
        assert t.state == TaskState.cancelled
        assert await orch.cancel(task.id) is False  # terminal

    async def test_cancel_during_execution(self, env):
        started = asyncio.Event()

        async def executor(*, text, session_id, task_id, workspace, cancel_event, role):
            if role == "executor":
                started.set()
                # asyncio.wait forbids bare coroutines; wait_for is equivalent.
                try:
                    await asyncio.wait_for(cancel_event.wait(), timeout=10)
                except asyncio.TimeoutError:
                    pass
                return {"ok": False, "output": "interrupted", "usage": {},
                        "artifacts": []}
            return {"ok": True, "output": "x", "usage": {}, "artifacts": []}

        orch = await make_orch(env, executor)
        task = await orch.submit("long job")
        assert await eventually(_is_set(started))
        assert await orch.cancel(task.id) is True
        assert await eventually(state_is(env["storage"], task.id, TaskState.cancelled))
        # The in-flight pipeline emits the origin cue slightly after the state
        # lands; wait for the event instead of assuming synchronous emission.

        def has_message_out():
            async def pred():
                evs = await env["storage"].recent_events(limit=50, task_id=task.id)
                return any(e.kind == EventKind.message_out for e in evs)
            return pred

        assert await eventually(has_message_out())

    async def test_takeover_during_execution(self, env):
        started = asyncio.Event()

        async def executor(*, text, session_id, task_id, workspace, cancel_event, role):
            if role == "executor":
                started.set()
                try:
                    await asyncio.wait_for(cancel_event.wait(), timeout=10)
                except asyncio.TimeoutError:
                    pass
                return {"ok": False, "output": "interrupted", "usage": {},
                        "artifacts": []}
            return {"ok": True, "output": "x", "usage": {}, "artifacts": []}

        orch = await make_orch(env, executor)
        task = await orch.submit("long job")
        assert await eventually(_is_set(started))
        assert await orch.takeover(task.id) is True
        assert await eventually(state_is(env["storage"], task.id, TaskState.takeover))
        evs = await env["storage"].recent_events(limit=50, task_id=task.id)
        assert any(e.kind == EventKind.takeover for e in evs)
        assert any(e.kind == EventKind.message_out for e in evs)
        # run recorded as cancelled
        runs = await env["storage"].list_runs(task.id)
        assert runs[-1].state == RunState.cancelled

    async def test_role_timeout(self, env):
        async def executor(*, text, session_id, task_id, workspace, cancel_event, role):
            await asyncio.sleep(30)
            return {"ok": True, "output": "late", "usage": {}, "artifacts": []}

        orch = await make_orch(env, executor, max_rework=0, role_timeout=0.2)
        task = await orch.submit("slow job")
        assert await eventually(state_is(env["storage"], task.id, TaskState.failed))
        t = await env["storage"].get_task(task.id)
        assert "timed out" in t.result["error"]


# ---------------------------------------------------------------------------
# startup recovery
# ---------------------------------------------------------------------------


class TestRecovery:
    async def test_interrupted_task_requeued_and_completed(self, env):
        storage = env["storage"]
        t = Task(title="crashed", goal="finish me",
                 workspace=str(env["tmp"] / "ws-crash"))
        Path(t.workspace).mkdir(parents=True, exist_ok=True)
        t.transition(TaskState.executing)
        await storage.upsert_task(t)
        ex = FakeExecutor(artifacts=["out/result.txt"], artifact_writer=write_result)
        orch = await make_orch(env, ex)
        assert await eventually(state_is(storage, t.id, TaskState.accepted))
        got = await storage.get_task(t.id)
        assert got.attempts == 1  # recovery consumed one attempt

    async def test_interrupted_task_with_exhausted_attempts_fails(self, env):
        storage = env["storage"]
        t = Task(title="crashed", goal="finish me", max_rework=1)
        t.attempts = 1
        t.transition(TaskState.executing)
        await storage.upsert_task(t)
        ex = FakeExecutor()
        orch = await make_orch(env, ex)
        assert await eventually(state_is(storage, t.id, TaskState.failed))
        got = await storage.get_task(t.id)
        assert "recovered" in got.result["error"]

    async def test_queued_task_survives_restart(self, env):
        storage = env["storage"]
        t = Task(title="waiting", goal="g")
        t.transition(TaskState.queued)
        await storage.upsert_task(t)
        ex = FakeExecutor(artifacts=["out/result.txt"], artifact_writer=write_result)
        orch = await make_orch(env, ex)
        assert await eventually(state_is(storage, t.id, TaskState.accepted))

    async def test_recovery_respects_valid_lease(self, env):
        # a *live* process holding a valid (non-expired) lease must not be
        # stolen by startup recovery.
        storage = env["storage"]
        t = Task(title="other-process", goal="g")
        t.transition(TaskState.executing)
        await storage.upsert_task(t)
        lm = LeaseManager(storage, ttl=60)
        assert await lm.acquire(t.id, "other-process") is not None
        ex = FakeExecutor()
        orch = await make_orch(env, ex)
        await asyncio.sleep(0.3)
        got = await storage.get_task(t.id)
        assert got.state == TaskState.executing  # untouched
        assert ex.calls == []


# ---------------------------------------------------------------------------
# optional git worktree isolation
# ---------------------------------------------------------------------------


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True)


@pytest.mark.skipif(shutil.which("git") is None, reason="git not available")
class TestWorktree:
    async def test_worktree_isolation_and_cleanup(self, env, tmp_path):
        repo = tmp_path / "repo"
        repo.mkdir()
        _git(repo, "init")
        (repo / "hello.txt").write_text("v1", "utf-8")
        _git(repo, "add", ".")
        _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-m", "init")

        seen_workspaces: list[str] = []
        ex = FakeExecutor(artifacts=["out/result.txt"], artifact_writer=write_result)

        orig = FakeExecutor.__call__

        async def recording(self, *, text, session_id, task_id, workspace,
                            cancel_event, role):
            seen_workspaces.append(workspace)
            return await orig(self, text=text, session_id=session_id,
                              task_id=task_id, workspace=workspace,
                              cancel_event=cancel_event, role=role)

        FakeExecutor.__call__ = recording
        try:
            orch = await make_orch(env, ex, use_worktree=True)
            task = await orch.submit("work in the repo", workspace=str(repo))
            assert await eventually(state_is(env["storage"], task.id, TaskState.accepted))
        finally:
            FakeExecutor.__call__ = orig

        # executor ran in a worktree, not the original repository
        assert seen_workspaces
        assert all(w != str(repo) for w in seen_workspaces)
        assert all("svior-worktrees" in w for w in seen_workspaces)
        # original repository untouched: no out/ artifact, file intact
        assert not (repo / "out").exists()
        assert (repo / "hello.txt").read_text("utf-8") == "v1"
        # worktree cleaned up after completion
        wt = Path(task.workspace)
        assert not wt.exists()

    async def test_worktree_fallback_when_not_repo(self, env, tmp_path):
        plain = tmp_path / "plain"
        plain.mkdir()
        ex = FakeExecutor(artifacts=["out/result.txt"], artifact_writer=write_result)
        orch = await make_orch(env, ex, use_worktree=True)
        task = await orch.submit("plain dir", workspace=str(plain))
        assert await eventually(state_is(env["storage"], task.id, TaskState.accepted))
        assert task.workspace == str(plain)


# ---------------------------------------------------------------------------
# misc contracts
# ---------------------------------------------------------------------------


class TestContracts:
    async def test_empty_goal_rejected(self, env):
        orch = Orchestrator(env["storage"], env["bus"], FakeExecutor(),
                            workspace_root=env["tmp"] / "root")
        with pytest.raises(ValueError):
            await orch.submit("   ")

    async def test_cancel_unknown_task(self, env):
        orch = Orchestrator(env["storage"], env["bus"], FakeExecutor(),
                            workspace_root=env["tmp"] / "root")
        assert await orch.cancel("task-nope") is False
        assert await orch.takeover("task-nope") is False

    async def test_stop_without_start_is_noop(self, env):
        orch = Orchestrator(env["storage"], env["bus"], FakeExecutor(),
                            workspace_root=env["tmp"] / "root")
        await orch.stop()
        await orch.stop()

    async def test_double_start_guarded(self, env):
        ex = FakeExecutor(reviewer_output=ACCEPT)
        orch = await make_orch(env, ex)
        n = len(orch._workers)
        await orch.start()
        assert len(orch._workers) == n

    async def test_list_tasks_via_storage(self, env):
        ex = FakeExecutor(artifacts=["out/result.txt"], artifact_writer=write_result,
                          reviewer_output=ACCEPT)
        orch = await make_orch(env, ex)
        t1 = await orch.submit("a job")
        await eventually(state_is(env["storage"], t1.id, TaskState.accepted))
        tasks = await env["storage"].list_tasks(states=[TaskState.accepted])
        assert any(t.id == t1.id for t in tasks)
