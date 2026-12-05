"""Lightweight Orchestrator tests: single-executor execution, concurrency,
cancellation, takeover, timeout, crash recovery, and git worktree isolation."""
from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from svior.bus import EventBus
from svior.orchestration import Orchestrator
from svior.orchestration.orchestrator import RECORDS_PREFIX
from svior.orchestration.worktree import remove_worktree
from svior.storage import Storage
from svior.types import EventKind, RunState, Task, TaskState


async def eventually(pred, timeout: float = 8.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if await pred():
            return True
        await asyncio.sleep(0.02)
    return False


class FakeExecutor:
    """Scripted single-role executor recording every call."""

    def __init__(self, output: str = "done", *, ok: bool = True,
                 artifacts: list[str] | None = None, artifact_writer=None):
        self.calls: list[dict] = []
        self.output = output
        self.ok = ok
        self.artifacts = artifacts or []
        self.artifact_writer = artifact_writer

    async def __call__(self, *, text, session_id, task_id, workspace, cancel_event, role, run_id=None):
        self.calls.append({
            "role": role,
            "text": text,
            "session_id": session_id,
            "task_id": task_id,
            "workspace": workspace,
            "run_id": run_id,
        })
        ws = Path(workspace)
        if self.artifact_writer is not None:
            self.artifact_writer(ws)
        return {
            "ok": self.ok,
            "output": self.output,
            "usage": {"input_tokens": 20, "output_tokens": 10},
            "artifacts": list(self.artifacts),
        }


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
        holder["storage"],
        holder["bus"],
        executor,
        workspace_root=holder["tmp"] / "root",
        poll_interval=0.02,
        **kw,
    )
    holder["orch"] = orch
    await orch.start()
    return orch


def state_is(storage, task_id, state):
    async def pred():
        t = await storage.get_task(task_id)
        return t is not None and t.state == state

    return pred


class TestExecution:
    async def test_single_executor_accept(self, env):
        ex = FakeExecutor(output="all done", artifacts=["out/result.txt"], artifact_writer=write_result)
        orch = await make_orch(env, ex)
        task = await orch.submit("produce result", title="Result", acceptance=["write out/result.txt"])
        assert await eventually(state_is(env["storage"], task.id, TaskState.accepted))

        got = await env["storage"].get_task(task.id)
        assert got is not None and got.state == TaskState.accepted
        assert got.result["accepted"] is True
        assert got.result["output"] == "all done"
        assert got.result["artifacts"] == ["out/result.txt"]
        assert len(ex.calls) == 1
        assert ex.calls[0]["role"] == "executor"
        assert ex.calls[0]["run_id"]
        assert "write out/result.txt" in ex.calls[0]["text"]

        runs = await env["storage"].list_runs(task.id)
        assert len(runs) == 1 and runs[0].state == RunState.done
        details = await orch.task_details(task.id)
        assert details["phase"] == "finish" and details["status"] == "terminal"
        assert len(details["stages"]) == 1
        assert details["stages"][0]["role"] == "executor"

    async def test_executor_failure_marks_failed(self, env):
        ex = FakeExecutor(output="provider unavailable", ok=False)
        orch = await make_orch(env, ex)
        task = await orch.submit("do impossible")
        assert await eventually(state_is(env["storage"], task.id, TaskState.failed))
        got = await env["storage"].get_task(task.id)
        assert got.result["accepted"] is False
        assert "provider unavailable" in got.result["error"]

    async def test_executor_exception_counts_as_failure(self, env):
        async def boom(**_kw):
            raise RuntimeError("disk full")

        orch = await make_orch(env, boom)
        task = await orch.submit("explode")
        assert await eventually(state_is(env["storage"], task.id, TaskState.failed))
        got = await env["storage"].get_task(task.id)
        assert "disk full" in got.result["error"]

    async def test_two_workers_share_queue(self, env):
        started = asyncio.Event()
        release = asyncio.Event()
        in_flight = 0

        async def slow(**_kw):
            nonlocal in_flight
            in_flight += 1
            if in_flight == 2:
                started.set()
            await release.wait()
            return {"ok": True, "output": "ok"}

        orch = await make_orch(env, slow, workers=2)
        t1 = await orch.submit("one")
        t2 = await orch.submit("two")
        await asyncio.wait_for(started.wait(), 3.0)
        release.set()
        assert await eventually(state_is(env["storage"], t1.id, TaskState.accepted))
        assert await eventually(state_is(env["storage"], t2.id, TaskState.accepted))


class TestInterruptAndRecovery:
    async def test_cancel_during_execution(self, env):
        entered = asyncio.Event()
        saw_cancel = asyncio.Event()

        async def wait_cancel(*, cancel_event, **_kw):
            entered.set()
            await cancel_event.wait()
            saw_cancel.set()
            return {"ok": True, "output": "late result must not win"}

        orch = await make_orch(env, wait_cancel, workers=1)
        task = await orch.submit("long task")
        await asyncio.wait_for(entered.wait(), 3.0)
        assert await orch.cancel(task.id) is True
        await asyncio.wait_for(saw_cancel.wait(), 3.0)
        got = await env["storage"].get_task(task.id)
        assert got.state == TaskState.cancelled

    async def test_takeover_during_execution(self, env):
        entered = asyncio.Event()

        async def hang(*, cancel_event, **_kw):
            entered.set()
            await cancel_event.wait()
            return {"ok": True, "output": "ignored"}

        orch = await make_orch(env, hang, workers=1)
        task = await orch.submit("takeover me")
        await asyncio.wait_for(entered.wait(), 3.0)
        assert await orch.takeover(task.id) is True
        got = await env["storage"].get_task(task.id)
        assert got.state == TaskState.takeover
        assert await env["storage"].recent_events(kind=EventKind.takeover, task_id=task.id)

    async def test_role_timeout(self, env):
        async def too_slow(**_kw):
            await asyncio.sleep(5.0)
            return {"ok": True, "output": "never"}

        orch = await make_orch(env, too_slow, role_timeout=0.1)
        task = await orch.submit("slow")
        assert await eventually(state_is(env["storage"], task.id, TaskState.failed))
        got = await env["storage"].get_task(task.id)
        assert "timed out" in got.result["error"]

    async def test_queued_task_survives_restart(self, env):
        storage = env["storage"]
        t = Task(title="queued", goal="run after restart", state=TaskState.queued)
        await storage.create_task(t, {"version": 3, "seq": 0, "runs": {}, "stages": {}}, RECORDS_PREFIX + t.id)

        ex = FakeExecutor(output="recovered ok")
        await make_orch(env, ex)
        assert await eventually(state_is(storage, t.id, TaskState.accepted))
        assert len(ex.calls) == 1

    async def test_interrupted_running_task_escalates_to_takeover(self, env):
        storage = env["storage"]
        t = Task(title="in-flight", goal="do side effect", state=TaskState.executing)
        records = {
            "version": 3,
            "seq": 1,
            "runs": {"1": {"id": "run-1", "started_at": time.time()}},
            "stages": {"1:executor": {"role": "executor", "generation": 1, "run_id": "run-1", "status": "running"}},
        }
        await storage.create_task(t, records, RECORDS_PREFIX + t.id)

        ex = FakeExecutor()
        await make_orch(env, ex)
        assert await eventually(state_is(storage, t.id, TaskState.takeover))
        assert ex.calls == []
        got = await storage.get_task(t.id)
        assert got.result.get("uncertain") is True


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True)


@pytest.mark.skipif(shutil.which("git") is None, reason="git not available")
class TestWorktree:
    async def test_worktree_isolates_and_retains_dirty_outputs(self, env, tmp_path):
        repo = tmp_path / "repo"
        repo.mkdir()
        _git(repo, "init")
        (repo / "hello.txt").write_text("v1", "utf-8")
        _git(repo, "add", ".")
        _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-m", "init")

        ex = FakeExecutor(artifacts=["out/result.txt"], artifact_writer=write_result)
        orch = await make_orch(env, ex, use_worktree=True)
        task = await orch.submit("work in the repo", workspace=str(repo))
        assert await eventually(state_is(env["storage"], task.id, TaskState.accepted))

        assert ex.calls[0]["workspace"] != str(repo)
        assert "svior-worktrees" in ex.calls[0]["workspace"]
        assert not (repo / "out").exists()
        assert (repo / "hello.txt").read_text("utf-8") == "v1"

        wt = Path(task.workspace)
        assert (wt / "out" / "result.txt").read_text("utf-8") == "result body"
        details = await orch.task_details(task.id)
        assert details["retention"]["retained"] is True
        assert details["retention"]["kind"] == "git_worktree"
        # Non-pristine worktree is deliberately preserved by remove_worktree.
        assert remove_worktree(repo, wt) is False
        assert (wt / "out" / "result.txt").exists()

    async def test_worktree_cleans_up_pristine_worktree_when_keep_false(self, env, tmp_path):
        repo = tmp_path / "repo_pristine"
        repo.mkdir()
        _git(repo, "init")
        (repo / "hello.txt").write_text("v1", "utf-8")
        _git(repo, "add", ".")
        _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-m", "init")

        ex = FakeExecutor(output="read-only check")
        orch = await make_orch(env, ex, use_worktree=True, keep_worktrees=False)
        task = await orch.submit("inspect repo", workspace=str(repo))
        assert await eventually(state_is(env["storage"], task.id, TaskState.accepted))

        wt = Path(task.workspace)
        assert not wt.exists()
        details = await orch.task_details(task.id)
        assert details["retention"]["retained"] is False

    async def test_worktree_fallback_when_not_repo(self, env, tmp_path):
        plain = tmp_path / "plain"
        plain.mkdir()
        ex = FakeExecutor(artifacts=["out/result.txt"], artifact_writer=write_result)
        orch = await make_orch(env, ex, use_worktree=True)
        task = await orch.submit("plain dir", workspace=str(plain))
        assert await eventually(state_is(env["storage"], task.id, TaskState.accepted))
        assert task.workspace == str(plain)


class TestContracts:
    async def test_empty_goal_rejected(self, env):
        orch = Orchestrator(env["storage"], env["bus"], FakeExecutor(), workspace_root=env["tmp"] / "root")
        with pytest.raises(ValueError):
            await orch.submit("   ")

    async def test_cancel_unknown_task(self, env):
        orch = await make_orch(env, FakeExecutor())
        assert await orch.cancel("task-nonexistent") is False

    async def test_stop_without_start_is_noop(self, env):
        orch = Orchestrator(env["storage"], env["bus"], FakeExecutor(), workspace_root=env["tmp"] / "root")
        await orch.stop()

    async def test_double_start_guarded(self, env):
        orch = await make_orch(env, FakeExecutor())
        await orch.start()
        assert len(orch._workers) == orch.workers_count
