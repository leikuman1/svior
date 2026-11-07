"""Task orchestration: bounded queue, worker pool, leases, and the
plan -> execute -> review pipeline.

Contract summary
----------------
- ``Orchestrator(storage, bus, executor, workspace_root, workers=2,
  queue_size=32)`` where ``executor`` is an injected async callable invoked
  with kwargs ``text, session_id, task_id, workspace, cancel_event, role``
  and returning ``{"ok": bool, "output": str, "usage": dict,
  "artifacts": [str]}``. The engine behind it is external; this module only
  orchestrates.
- Public API: ``start()``, ``stop()``, ``submit(...)``, ``cancel(task_id)``,
  ``takeover(task_id)``; task listing goes through ``storage.list_tasks``.
- Pipeline per attempt: planner (produces the actual plan) -> executor
  (produces output + artifacts) -> reviewer (independent review of the
  execution output and artifact evidence, explicit JSON verdict parsed
  fail-closed). A task is accepted only when the reviewer verdict is
  "accept" AND every requested artifact exists, is fresh (modified after
  run start) and hashes are stored on the Run.
- Persistence: every state change is appended to storage events AND
  published on the bus. The bus copy carries ``event.id`` set, so an app
  that persists bus events "only when id is None" will never double-append.
  Acceptance is verified-only: the ``task_state -> accepted`` event is the
  app's cue to perform the real channel delivery and store the receipt.
  Orchestration never emits a premature ``delivered``/``delivery`` event;
  failure/queue-full/cancel/takeover use ``message_out`` cues.
- No fake success: an absent/failing provider surfaces as executor
  ``ok=False`` -> the task goes through bounded rework and ends "failed".
  Acceptance is never synthesized.

Event persistence contract (per coordinator): orchestration persists events
itself via ``storage.append_event`` and then publishes the *same* event
instance to the bus with ``id`` set; the app appends bus events only when
``event.id is None``.
"""
from __future__ import annotations

import asyncio
import os
from dataclasses import asdict
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from ..bus import EventBus
from ..storage import Storage
from ..types import (
    Event,
    EventKind,
    Run,
    RunState,
    Task,
    TaskState,
    now,
)
from .artifacts import all_present, validate_all
from .lease import LeaseManager
from .reviewer import first_json_dict, parse_verdict
from .worktree import (
    create_worktree,
    find_repo_root,
    is_git_repo,
    remove_worktree,
    worktree_dest,
)

Executor = Callable[..., Awaitable[dict]]

# States that imply a run was in flight when the process died.
ACTIVE_STATES = (
    TaskState.planned,
    TaskState.leased,
    TaskState.executing,
    TaskState.reviewing,
)
TERMINAL_STATES = (
    TaskState.accepted,
    TaskState.failed,
    TaskState.cancelled,
    TaskState.takeover,
)

_SUMMARY_CHARS = 4000
_REVIEW_INPUT_CHARS = 8000


def _short(text: Any, limit: int = 300) -> str:
    s = "" if text is None else str(text)
    return s if len(s) <= limit else s[:limit] + "…"


class Orchestrator:
    def __init__(
        self,
        storage: Storage,
        bus: EventBus,
        executor: Executor,
        workspace_root: Path,
        workers: int = 2,
        queue_size: int = 32,
        *,
        max_rework: int = 1,
        role_timeout: float = 900.0,
        lease_ttl: float = 60.0,
        heartbeat: float = 20.0,
        use_worktree: bool = False,
        keep_worktrees: bool = False,
    ):
        if workers < 1:
            raise ValueError("workers must be >= 1")
        if queue_size < 1:
            raise ValueError("queue_size must be >= 1")
        self.storage = storage
        self.bus = bus
        self._executor = executor
        self.workspace_root = Path(workspace_root)
        self.workers_count = workers
        self.queue_size = queue_size
        self.max_rework = max_rework
        self.role_timeout = role_timeout
        self.use_worktree = use_worktree
        self.keep_worktrees = keep_worktrees

        self.leases = LeaseManager(storage, ttl=lease_ttl, heartbeat=heartbeat)
        self._queue: asyncio.Queue[Optional[str]] = asyncio.Queue(maxsize=queue_size)
        self._workers: list[asyncio.Task] = []
        self._started = False
        self._stopping = False
        self._cancel_events: dict[str, asyncio.Event] = {}
        self._inflight: set[str] = set()
        self._lease_lost: set[str] = set()
        # Rework re-enqueue happens AFTER the lease is released (see
        # _process), otherwise another worker pops the entry immediately,
        # fails the lease CAS and the task is stuck queued forever.
        self._pending_requeue: set[str] = set()
        # Tracked lease-contention retry timers (cancelled on stop).
        self._retry_tasks: set[asyncio.Task] = set()
        # task_id -> (repo_root, worktree_path) for optional cleanup
        self._worktrees: dict[str, tuple[Path, Path]] = {}

    # ------------------------------------------------------------------
    # lifecycle
    # ------------------------------------------------------------------
    async def start(self) -> None:
        if self._started:
            return
        self._started = True
        self._stopping = False
        self.workspace_root.mkdir(parents=True, exist_ok=True)
        await self._recover()
        self._workers = [
            asyncio.create_task(self._worker(f"orch-{os.getpid()}-{i}"))
            for i in range(self.workers_count)
        ]
        await self._emit(
            EventKind.lifecycle,
            {"component": "orchestrator", "state": "started",
             "workers": self.workers_count, "queue_size": self.queue_size},
        )

    async def stop(self) -> None:
        if not self._started:
            return
        self._stopping = True
        for ev in list(self._cancel_events.values()):
            ev.set()  # well-behaved executors return promptly
        for w in self._workers:
            w.cancel()
        await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers = []
        for rt in list(self._retry_tasks):
            rt.cancel()
        if self._retry_tasks:
            await asyncio.gather(*self._retry_tasks, return_exceptions=True)
        self._retry_tasks.clear()
        # Close out runs left dangling by the interrupted tasks; the tasks
        # themselves stay mid-flight in storage and are recovered on next
        # start().
        for task_id in list(self._inflight):
            try:
                runs = await self.storage.list_runs(task_id)
                if runs and runs[-1].state == RunState.running:
                    runs[-1].state = RunState.error
                    runs[-1].ended_at = now()
                    runs[-1].result = {"error": "orchestrator stopped mid-run"}
                    await self.storage.upsert_run(runs[-1])
            except Exception:
                pass
        self._started = False
        await self._emit(
            EventKind.lifecycle, {"component": "orchestrator", "state": "stopped"}
        )

    # ------------------------------------------------------------------
    # public API
    # ------------------------------------------------------------------
    async def submit(
        self,
        goal: str,
        title: str = "",
        acceptance: Optional[list[str]] = None,
        origin: Optional[dict] = None,
        session_id: str = "local",
        workspace: Optional[str] = None,
    ) -> Task:
        goal = (goal or "").strip()
        if not goal:
            raise ValueError("goal must be a non-empty string")
        task = Task(
            title=(title or goal[:60]).strip(),
            goal=goal,
            acceptance=[a for a in (acceptance or []) if isinstance(a, str) and a.strip()],
            origin=dict(origin or {}),
            session_id=session_id,
            max_rework=self.max_rework,
        )
        ws = Path(workspace) if workspace else self.workspace_root / task.id
        ws.mkdir(parents=True, exist_ok=True)
        final_ws = ws
        if self.use_worktree and is_git_repo(ws):
            repo = find_repo_root(ws)
            if repo is not None:
                dest = worktree_dest(task.id)
                wt = create_worktree(repo, dest)
                if wt is not None:
                    final_ws = wt
                    self._worktrees[task.id] = (repo, wt)
        task.workspace = str(final_ws)
        task.transition(TaskState.queued)
        await self.storage.upsert_task(task)
        await self._emit(EventKind.task_created, {"title": task.title}, task)

        if not self._enqueue(task.id):
            # Never leave a task silently orphaned: fail it explicitly and
            # notify subscribers so the origin channel gets a refusal.
            task.result = {"accepted": False, "error": "task queue full",
                           "output": ""}
            await self._set_state(task, TaskState.failed, "task queue full")
            await self._cleanup_worktree(task.id)
            await self._notify_origin(task, ok=False, summary="task queue full")
        return task

    async def cancel(self, task_id: str) -> bool:
        task = await self.storage.get_task(task_id)
        if task is None or task.state in TERMINAL_STATES:
            return False
        ev = self._cancel_events.get(task_id)
        if ev is not None:
            ev.set()  # propagates into the in-flight executor call
        await self._set_state(task, TaskState.cancelled, "cancelled by user")
        if task_id not in self._inflight:
            # Not mid-run: the pipeline will never finalize; notify now.
            await self._notify_origin(task, ok=False, summary="cancelled")
        return True

    async def takeover(self, task_id: str) -> bool:
        task = await self.storage.get_task(task_id)
        if task is None or task.state in TERMINAL_STATES:
            return False
        ev = self._cancel_events.get(task_id)
        if ev is not None:
            ev.set()
        await self._set_state(task, TaskState.takeover, "human takeover")
        await self._emit(EventKind.takeover, {"task_id": task_id}, task)
        if task_id not in self._inflight:
            await self._notify_origin(task, ok=False, summary="taken over by human")
        return True

    # ------------------------------------------------------------------
    # queue / workers
    # ------------------------------------------------------------------
    def _enqueue(self, task_id: str) -> bool:
        try:
            self._queue.put_nowait(task_id)
            return True
        except asyncio.QueueFull:
            return False

    async def _worker(self, worker_id: str) -> None:
        while True:
            task_id = await self._queue.get()
            try:
                if task_id is None or self._stopping:
                    return
                try:
                    await self._process(task_id, worker_id)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # worker must never die silently
                    await self._crash_fail(task_id, exc)
            finally:
                self._queue.task_done()

    async def _process(self, task_id: str, worker_id: str) -> None:
        task = await self.storage.get_task(task_id)
        if task is None or task.state in TERMINAL_STATES:
            return
        lease = await self.leases.acquire(task_id, worker_id)
        if lease is None:
            # Someone else holds the lease (e.g. a duplicate queue entry
            # popped early). Safety net: re-check after a delay so the task
            # cannot sit queued forever; normally the lease owner either
            # finishes it or re-enqueues rework itself after release.
            t = asyncio.create_task(self._retry_later(task_id))
            self._retry_tasks.add(t)
            t.add_done_callback(self._retry_tasks.discard)
            return
        self._inflight.add(task_id)
        try:
            task = await self.storage.get_task(task_id)
            if task is None or task.state in TERMINAL_STATES:
                return
            await self._run_pipeline(task, worker_id)
        finally:
            self._inflight.discard(task_id)
            await self.leases.release(task_id, worker_id)
            # Re-enqueue rework only AFTER the lease is released: enqueuing
            # earlier let another worker pop the entry, fail the lease CAS
            # and leave the task queued forever.
            if task_id in self._pending_requeue:
                self._pending_requeue.discard(task_id)
                if not self._enqueue(task_id):
                    t = await self.storage.get_task(task_id)
                    if t is not None and t.state not in TERMINAL_STATES:
                        t.result = {"accepted": False,
                                    "error": "rework queue full", "output": ""}
                        await self._set_state(t, TaskState.failed,
                                              "rework queue full")
                        await self._notify_origin(t, ok=False,
                                                  summary="rework queue full")

    async def _retry_later(self, task_id: str, delay: float = 1.0) -> None:
        await asyncio.sleep(delay)
        if self._stopping:
            return
        try:
            t = await self.storage.get_task(task_id)
            if t is None or t.state in TERMINAL_STATES:
                return  # finished
            if task_id in self._inflight or task_id in self._pending_requeue:
                return  # owned by a live worker / scheduled for re-enqueue
            if t.state in (TaskState.queued, TaskState.created, TaskState.rework):
                self._enqueue(task_id)
        except Exception:
            pass

    async def _crash_fail(self, task_id: str, exc: Exception) -> None:
        try:
            task = await self.storage.get_task(task_id)
            if task is not None and task.state not in TERMINAL_STATES:
                task.result = {
                    "accepted": False,
                    "error": f"orchestrator worker crash: {exc!r}",
                    "output": "",
                }
                await self._set_state(task, TaskState.failed, repr(exc))
                await self._notify_origin(task, ok=False, summary=repr(exc))
            await self._emit(EventKind.error,
                             {"reason": f"worker crash on {task_id}: {exc!r}"})
        except Exception:
            pass

    # ------------------------------------------------------------------
    # pipeline
    # ------------------------------------------------------------------
    async def _run_pipeline(self, task: Task, worker_id: str) -> None:
        ws = Path(task.workspace) if task.workspace else self.workspace_root / task.id
        ws.mkdir(parents=True, exist_ok=True)
        run = Run(task_id=task.id, state=RunState.running,
                  started_at=now(), worker=worker_id)
        await self.storage.upsert_run(run)
        await self._emit(EventKind.run_state,
                         {"run_id": run.id, "state": RunState.running.value},
                         task, run.id)

        cancel_event = asyncio.Event()
        self._cancel_events[task.id] = cancel_event
        hb = asyncio.create_task(
            self._heartbeat_loop(task.id, worker_id, run.id)
        )
        usage: dict[str, Any] = {}
        try:
            await self._set_state(task, TaskState.leased,
                                  f"leased by {worker_id}", run.id)

            # ---- 1. planner: produce the actual plan ----
            plan_res = await self._call_role(
                "planner", text=self._planner_text(task), task=task, ws=ws,
                cancel_event=cancel_event)
            self._merge_usage(usage, plan_res.get("usage"))
            if await self._abort_check(task, run, usage, plan_res):
                return
            if not plan_res.get("ok"):
                await self._fail_or_rework(
                    task, run, usage,
                    f"planner failed: {self._failure_text(plan_res)}",
                    RunState.error)
                return
            plan = self._parse_plan(plan_res.get("output") or "")
            await self._set_state(task, TaskState.planned, "plan produced", run.id)

            # ---- 2. executor: do the work ----
            await self._set_state(task, TaskState.executing, "executing plan", run.id)
            exec_res = await self._call_role(
                "executor", text=self._executor_text(task, plan), task=task, ws=ws,
                cancel_event=cancel_event)
            self._merge_usage(usage, exec_res.get("usage"))
            if await self._abort_check(task, run, usage, exec_res):
                return
            if not exec_res.get("ok"):
                await self._fail_or_rework(
                    task, run, usage,
                    f"executor failed: {self._failure_text(exec_res)}",
                    RunState.error)
                return

            # ---- 3. verify artifacts on disk (hashing off the loop) ----
            requested = self._collect_requested(exec_res, plan)
            evidence = await asyncio.to_thread(
                validate_all, ws, requested, run.started_at)
            await self._emit(EventKind.artifacts, {
                "run_id": run.id,
                "artifacts": [asdict(a) for a in evidence],
                "hashes": {a.path: a.sha256 for a in evidence if a.exists},
            }, task, run.id)

            # ---- 4. reviewer: independent review, fail-closed verdict ----
            await self._set_state(task, TaskState.reviewing, "reviewing execution", run.id)
            rev_res = await self._call_role(
                "reviewer",
                text=self._reviewer_text(task, exec_res.get("output") or "", evidence),
                task=task, ws=ws, cancel_event=cancel_event)
            self._merge_usage(usage, rev_res.get("usage"))
            if await self._abort_check(task, run, usage, rev_res):
                return
            if rev_res.get("ok"):
                verdict = parse_verdict(rev_res.get("output") or "")
            else:
                verdict = {"verdict": "fail", "explicit": False,
                           "reason": "reviewer unavailable (fail-closed): "
                                     + self._failure_text(rev_res)}
            artifacts_ok = all_present(evidence)

            if verdict["verdict"] == "accept" and artifacts_ok:
                await self._accept(task, run, usage,
                                   exec_res.get("output") or "", verdict, evidence)
            else:
                if verdict["verdict"] != "accept":
                    reason = f"reviewer rejected: {verdict['reason']}"
                else:
                    missing = [a.path for a in evidence if not a.exists]
                    reason = ("requested artifacts missing or not fresh: "
                              + ", ".join(missing))
                await self._fail_or_rework(task, run, usage, reason, RunState.done)
        finally:
            await self._cleanup_worktree(task.id)
            self._cancel_events.pop(task.id, None)
            self._lease_lost.discard(task.id)
            hb.cancel()
            await asyncio.gather(hb, return_exceptions=True)

    async def _abort_check(self, task: Task, run: Run, usage: dict,
                           res: dict) -> bool:
        """Called after each role. Handles lease loss and user interruption.
        Returns True when the pipeline must stop."""
        if task.id in self._lease_lost:
            await self._run_error(task, run, usage, "lease lost mid-run")
            return True
        cancel_event = self._cancel_events.get(task.id)
        if cancel_event is not None and cancel_event.is_set():
            await self._finalize_interrupted(task, run, usage)
            return True
        return False

    async def _accept(self, task: Task, run: Run, usage: dict, output: str,
                      verdict: dict, evidence: list) -> None:
        run.state = RunState.done
        run.ended_at = now()
        run.token_usage = usage
        run.result = {"accepted": True, "verdict": verdict["reason"],
                      "reviewer": verdict}
        run.artifacts = list(evidence)
        await self.storage.upsert_run(run)
        await self._emit(EventKind.run_state,
                         {"run_id": run.id, "state": RunState.done.value},
                         task, run.id)
        task.result = {
            "accepted": True,
            "output": output[:_SUMMARY_CHARS],
            "verdict_reason": verdict["reason"],
            "artifacts": [asdict(a) for a in evidence],
            "usage": usage,
        }
        # accepted == verified (reviewer verdict + fresh artifact evidence).
        # The task_state -> accepted event is the app's cue to perform the
        # real channel delivery and store the receipt; orchestration does
        # not emit any premature "delivered" event.
        await self._set_state(task, TaskState.accepted,
                              "verified: reviewer accepted, artifacts fresh",
                              run.id)

    async def _fail_or_rework(self, task: Task, run: Run, usage: dict,
                              reason: str, run_state: RunState) -> None:
        task.attempts += 1
        run.state = run_state
        run.ended_at = now()
        run.token_usage = usage
        run.result = {"accepted": False, "error": reason}
        await self.storage.upsert_run(run)
        await self._emit(EventKind.run_state,
                         {"run_id": run.id, "state": run_state.value,
                          "reason": reason},
                         task, run.id)
        if task.attempts <= task.max_rework:
            task.result = {"accepted": False, "error": reason, "output": "",
                           "attempt": task.attempts}
            await self._set_state(task, TaskState.rework, reason, run.id)
            await self._set_state(task, TaskState.queued, "rework scheduled", run.id)
            # Not enqueued here: the current worker still holds the lease.
            # _process re-enqueues after releasing it.
            self._pending_requeue.add(task.id)
        else:
            task.result = {"accepted": False, "error": reason, "output": "",
                           "attempts": task.attempts}
            await self._set_state(task, TaskState.failed, reason, run.id)
            await self._notify_origin(task, ok=False, summary=reason)

    async def _run_error(self, task: Task, run: Run, usage: dict,
                         reason: str) -> None:
        """Infra-level failure that should NOT burn a rework attempt: leave
        the task for startup recovery."""
        run.state = RunState.error
        run.ended_at = now()
        run.token_usage = usage
        run.result = {"accepted": False, "error": reason}
        await self.storage.upsert_run(run)
        await self._emit(EventKind.run_state,
                         {"run_id": run.id, "state": RunState.error.value,
                          "reason": reason}, task, run.id)
        await self._emit(EventKind.error, {"reason": reason}, task, run.id)

    async def _finalize_interrupted(self, task: Task, run: Run,
                                    usage: dict) -> None:
        fresh = await self.storage.get_task(task.id)
        taken_over = fresh is not None and fresh.state == TaskState.takeover
        run.state = RunState.cancelled
        run.ended_at = now()
        run.token_usage = usage
        run.result = ({"taken_over": True} if taken_over
                      else {"cancelled": True})
        await self.storage.upsert_run(run)
        await self._emit(EventKind.run_state,
                         {"run_id": run.id, "state": RunState.cancelled.value},
                         task, run.id)
        # cancel()/takeover() already persisted the terminal state and, for
        # non-inflight tasks, emitted the origin notification; here we only
        # add the notification for the in-flight case.
        await self._notify_origin(fresh or task, ok=False,
                                  summary=("taken over by human" if taken_over
                                           else "cancelled"))

    async def _heartbeat_loop(self, task_id: str, worker_id: str,
                              run_id: str) -> None:
        while True:
            await asyncio.sleep(self.leases.heartbeat_interval)
            ok = await self.leases.renew(task_id, worker_id)
            if not ok:
                self._lease_lost.add(task_id)
                ev = self._cancel_events.get(task_id)
                if ev is not None:
                    ev.set()  # abort the in-flight executor call
                await self._emit(EventKind.error,
                                 {"reason": "lease lost, run aborted",
                                  "task_id": task_id, "run_id": run_id})
                return

    # ------------------------------------------------------------------
    # executor invocation
    # ------------------------------------------------------------------
    async def _call_role(self, role: str, *, text: str, task: Task,
                         ws: Path, cancel_event: asyncio.Event) -> dict:
        """Invoke the injected executor for one role, racing it against
        cancellation and the role timeout. Cancellation propagates into the
        executor call (its task is cancelled), so uncooperative executors
        cannot stall the pipeline."""
        loop = asyncio.get_running_loop()
        exec_task = loop.create_task(self._invoke_executor(
            role=role, text=text, task=task, ws=ws, cancel_event=cancel_event))
        cancel_task = loop.create_task(cancel_event.wait())
        try:
            done, _pending = await asyncio.wait(
                {exec_task, cancel_task},
                timeout=self.role_timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if exec_task in done:
                try:
                    res = exec_task.result()
                except asyncio.CancelledError:
                    res: dict = {}
                except Exception as exc:
                    res = {"ok": False, "output": f"executor raised: {exc!r}",
                           "usage": {}, "artifacts": []}
                res = self._normalize_result(res)
                res["cancelled"] = bool(cancel_task in done)
                return res
            if cancel_task in done:
                return {"ok": False, "cancelled": True,
                        "output": f"{role} aborted by cancellation",
                        "usage": {}, "artifacts": []}
            return {"ok": False, "cancelled": False,
                    "output": f"{role} timed out after {self.role_timeout:.0f}s",
                    "usage": {}, "artifacts": [], "timeout": True}
        finally:
            for t in (exec_task, cancel_task):
                if not t.done():
                    t.cancel()
            await asyncio.gather(exec_task, cancel_task, return_exceptions=True)

    async def _invoke_executor(self, *, role: str, text: str, task: Task,
                               ws: Path, cancel_event: asyncio.Event) -> dict:
        return await self._executor(
            text=text,
            session_id=task.session_id or "local",
            task_id=task.id,
            workspace=str(ws),
            cancel_event=cancel_event,
            role=role,
        )

    @staticmethod
    def _normalize_result(res: Any) -> dict:
        # Keep unknown fields (e.g. "error") so failure reasons survive;
        # only coerce the contract keys.
        out = dict(res) if isinstance(res, dict) else {"output": repr(res)}
        out["ok"] = bool(out.get("ok", False))
        out["output"] = str(out.get("output", "") or out.get("error", ""))
        if not isinstance(out.get("usage"), dict):
            out["usage"] = {}
        if not isinstance(out.get("artifacts"), list):
            out["artifacts"] = []
        if out.get("timeout"):
            out["timeout"] = True
        return out

    @staticmethod
    def _failure_text(res: dict) -> str:
        """Human-readable failure reason; engine errors live in ``error``."""
        return _short(res.get("output") or res.get("error") or "unknown error")

    @staticmethod
    def _merge_usage(total: dict, usage: Any) -> None:
        if not isinstance(usage, dict):
            return
        for k, v in usage.items():
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                total[k] = v
            elif isinstance(total.get(k), (int, float)) and not isinstance(total.get(k), bool):
                total[k] = total[k] + v
            else:
                total[k] = v

    @staticmethod
    def _collect_requested(exec_res: dict, plan: dict) -> list[str]:
        requested: list[str] = []
        for p in list(exec_res.get("artifacts") or []) + list(plan.get("artifacts") or []):
            if isinstance(p, str):
                p = p.strip()
                if p and p not in requested:
                    requested.append(p)
        return requested

    @staticmethod
    def _parse_plan(output: str) -> dict:
        data = first_json_dict(output)
        if data is not None:
            plan = data.get("plan") or data.get("steps") or []
            arts = data.get("artifacts") or []
            if isinstance(plan, list) and isinstance(arts, list):
                return {
                    "steps": [str(s) for s in plan],
                    "artifacts": [str(a) for a in arts if isinstance(a, str)],
                    "raw": data,
                }
        return {"steps": [output], "artifacts": [], "raw": None}

    # ------------------------------------------------------------------
    # prompts
    # ------------------------------------------------------------------
    def _planner_text(self, task: Task) -> str:
        acc = "\n".join(f"- {a}" for a in task.acceptance) or "- (none specified)"
        return (
            "You are the planner. Produce a concrete, short execution plan.\n\n"
            f"GOAL:\n{task.goal}\n\n"
            f"ACCEPTANCE CRITERIA:\n{acc}\n\n"
            'Respond with ONLY a JSON object: {"steps": ["step 1", ...], '
            '"artifacts": ["relative/path/within/workspace", ...]}. '
            "The artifacts list must name every file the executor has to "
            "produce inside the workspace."
        )

    def _executor_text(self, task: Task, plan: dict) -> str:
        import json as _json

        acc = "\n".join(f"- {a}" for a in task.acceptance) or "- (none specified)"
        return (
            "You are the executor. Complete the goal in the given workspace.\n\n"
            f"GOAL:\n{task.goal}\n\n"
            f"ACCEPTANCE CRITERIA:\n{acc}\n\n"
            f"PLAN:\n{_json.dumps(plan.get('steps'), ensure_ascii=False)}\n\n"
            "Produce every artifact listed in the plan inside the workspace "
            "and report their relative paths."
        )

    def _reviewer_text(self, task: Task, output: str, evidence: list) -> str:
        import json as _json

        acc = "\n".join(f"- {a}" for a in task.acceptance) or "- (none specified)"
        return (
            "You are an independent reviewer. Judge ONLY from the evidence "
            "below; do not trust the executor's claims.\n\n"
            f"GOAL:\n{task.goal}\n\n"
            f"ACCEPTANCE CRITERIA:\n{acc}\n\n"
            f"EXECUTION OUTPUT:\n{output[:_REVIEW_INPUT_CHARS]}\n\n"
            "ARTIFACT EVIDENCE (independently verified on disk):\n"
            f"{_json.dumps([asdict(a) for a in evidence], ensure_ascii=False)}\n\n"
            'Respond with ONLY a JSON object: {"verdict": "accept" | "fail", '
            '"reason": "..."}. Use "fail" unless the evidence proves every '
            "acceptance criterion."
        )

    # ------------------------------------------------------------------
    # events / recovery / cleanup
    # ------------------------------------------------------------------
    async def _emit(self, kind: EventKind, payload: dict, task: Optional[Task] = None,
                    run_id: Optional[str] = None) -> None:
        event = Event(
            kind=kind,
            payload=payload,
            task_id=task.id if task else None,
            run_id=run_id,
            session_id=task.session_id if task else None,
        )
        # Persist first (assigns event.id), then publish the same instance:
        # bus subscribers that persist "only when id is None" will skip it,
        # so no event is ever double-appended.
        await self.storage.append_event(event)
        await self.bus.publish(event)

    async def _notify_origin(self, task: Task, *, ok: bool, summary: str,
                             run_id: Optional[str] = None) -> None:
        """Outbound notification event for the origin channel. Real delivery
        and receipt storage stay with the app; this is only the cue."""
        await self._emit(EventKind.message_out, {
            "task_id": task.id,
            "title": task.title,
            "state": task.state.value,
            "ok": ok,
            "session_id": task.session_id,
            "origin": task.origin,
            "summary": summary,
        }, task, run_id)

    async def _set_state(self, task: Task, to: TaskState, reason: str = "",
                         run_id: Optional[str] = None) -> None:
        frm = task.state
        task.transition(to)
        await self.storage.upsert_task(task)
        await self._emit(EventKind.task_state,
                         {"from": frm.value, "to": to.value, "reason": reason},
                         task, run_id)

    async def _recover(self) -> None:
        """Startup recovery: requeue interrupted work, fail exhausted tasks,
        re-enqueue everything already waiting."""
        tasks = await self.storage.list_tasks(limit=1000)
        for t in tasks:
            if t.state in (TaskState.queued, TaskState.rework, TaskState.created):
                if not self._enqueue(t.id):
                    t.result = {"accepted": False,
                                "error": "recovery queue full", "output": ""}
                    await self._set_state(t, TaskState.failed, "recovery queue full")
            elif t.state in ACTIVE_STATES:
                # Run was in flight when *some* process died. Only reclaim
                # the lease when it is no longer valid (expired/released/
                # corrupt): a live process sharing the DB keeps ownership.
                if not await self.leases.is_claimable(t.id):
                    continue
                await self.leases.force_release(t.id)
                if t.attempts < t.max_rework:
                    t.attempts += 1
                    await self._set_state(t, TaskState.queued,
                                          "recovered from interrupted run")
                    if not self._enqueue(t.id):
                        t.result = {"accepted": False,
                                    "error": "recovery queue full", "output": ""}
                        await self._set_state(t, TaskState.failed,
                                              "recovery queue full")
                else:
                    t.result = {
                        "accepted": False,
                        "error": "recovered: rework attempts exhausted",
                        "output": "",
                    }
                    await self._set_state(t, TaskState.failed,
                                          "recovered: attempts exhausted")
                    await self._notify_origin(t, ok=False,
                                              summary="recovered task failed")

    async def _cleanup_worktree(self, task_id: str) -> None:
        entry = self._worktrees.pop(task_id, None)
        if entry is None or self.keep_worktrees:
            return
        repo, dest = entry
        remove_worktree(repo, dest)
