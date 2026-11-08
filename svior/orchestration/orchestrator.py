"""Durable, event-driven plan/execute/review orchestration.

Workers perform one role per dequeue. A persisted completion and outbox event
hand control back to the scheduler, which advances the next phase only after
the stage lease is released. The bus wakes reconciliation; SQLite remains the
source of truth when notifications are dropped or the application restarts.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import os
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from ..bus import EventBus
from ..storage import Storage
from ..types import Artifact, Event, EventKind, Run, RunState, Task, TaskState, now
from .artifacts import all_present, validate_all
from .lease import LeaseManager
from .reviewer import first_json_dict, parse_verdict
from .worktree import create_worktree, find_repo_root, is_git_repo, worktree_dest

Executor = Callable[..., Awaitable[dict]]
ACTIVE_STATES = (TaskState.planned, TaskState.leased, TaskState.executing,
                 TaskState.reviewing)
TERMINAL_STATES = (TaskState.accepted, TaskState.failed, TaskState.cancelled,
                   TaskState.takeover)
_SUMMARY_CHARS = 4000
_REVIEW_INPUT_CHARS = 8000
_STATE_PREFIX = "orch:state:"


def _short(text: Any, limit: int = 300) -> str:
    value = "" if text is None else str(text)
    return value if len(value) <= limit else value[:limit] + "…"


class StateConflict(RuntimeError):
    """A stale generation must never overwrite durable task control."""


class Orchestrator:
    def __init__(self, storage: Storage, bus: EventBus, executor: Executor,
                 workspace_root: Path, workers: int = 2, queue_size: int = 32, *,
                 max_rework: int = 1, role_timeout: float = 900.0,
                 lease_ttl: float = 60.0, heartbeat: float = 20.0,
                 use_worktree: bool = False, keep_worktrees: bool = False):
        if workers < 1 or queue_size < 1:
            raise ValueError("workers and queue_size must be >= 1")
        self.storage, self.bus, self._executor = storage, bus, executor
        try:
            params = inspect.signature(executor).parameters
            self._accepts_run_id = "run_id" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        except (TypeError, ValueError):
            self._accepts_run_id = False
        self.workspace_root = Path(workspace_root)
        self.workers_count, self.queue_size = workers, queue_size
        self.max_rework, self.role_timeout = max_rework, role_timeout
        self.use_worktree, self.keep_worktrees = use_worktree, keep_worktrees
        self.leases = LeaseManager(storage, ttl=lease_ttl, heartbeat=heartbeat)
        self._queue: asyncio.Queue[tuple[str, int, str]] = asyncio.Queue(queue_size)
        self._workers: list[asyncio.Task] = []
        self._scheduler: Optional[asyncio.Task] = None
        self._unsubscribe: Optional[Callable] = None
        self._started = self._stopping = False
        self._wake = asyncio.Event()
        self._queued: set[str] = set()
        self._inflight: set[str] = set()
        self._terminal_pending: set[str] = set()
        self._cancel_events: dict[str, asyncio.Event] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._instance = uuid.uuid4().hex

    def _lock(self, task_id: str) -> asyncio.Lock:
        return self._locks.setdefault(task_id, asyncio.Lock())

    async def _load(self, task_id: str) -> Optional[dict]:
        raw = await self.storage.kv_get(_STATE_PREFIX + task_id)
        if raw is None:
            return None
        state = json.loads(raw)
        state["_expected"] = raw
        return state

    async def _save(self, task_id: str, state: dict) -> None:
        raw = json.dumps({k: v for k, v in state.items() if k != "_expected"},
                         ensure_ascii=False)
        if not await self.storage.kv_compare_set(
                _STATE_PREFIX + task_id, state.get("_expected"), raw):
            raise StateConflict(task_id)
        state["_expected"] = raw

    @staticmethod
    def _initial(task: Task, retention: Optional[dict] = None) -> dict:
        return {"version": 1, "generation": 0, "attempt": task.attempts,
                "phase": "planner", "status": "pending", "stages": {},
                "run_id": None, "retention": retention or {
                    "retained": True, "workspace": task.workspace,
                    "reason": "task outputs retained; no automatic cleanup"},
                "outbox": {"action": "task.created", "generation": 0}}

    async def start(self) -> None:
        if self._started:
            return
        self.workspace_root.mkdir(parents=True, exist_ok=True)
        self._started, self._stopping = True, False
        self._unsubscribe = self.bus.subscribe(
            self._on_event, EventKind.task_created.value, EventKind.lifecycle.value)
        self._workers = [asyncio.create_task(self._worker(
            f"orch-{os.getpid()}-{self._instance}-{i}"))
            for i in range(self.workers_count)]
        # Terminal task rows may have landed before their final event. Scan
        # them once at startup; periodic work only revisits incomplete ones.
        for task in await self.storage.list_tasks(states=TERMINAL_STATES, limit=2147483647):
            state = await self._load(task.id)
            if state and state.get("terminal") and not state.get("projected"):
                self._terminal_pending.add(task.id)
        await self._reconcile()
        self._scheduler = asyncio.create_task(self._schedule_loop())
        await self._emit(EventKind.lifecycle, {
            "component": "orchestrator", "state": "started",
            "workers": self.workers_count, "queue_size": self.queue_size})

    async def stop(self) -> None:
        if not self._started:
            return
        self._stopping = True
        if self._unsubscribe:
            self._unsubscribe()
            self._unsubscribe = None
        for event in self._cancel_events.values():
            event.set()
        tasks = [*self._workers]
        if self._scheduler:
            tasks.append(self._scheduler)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._workers = []
        self._scheduler = None
        # Running stage markers deliberately survive stop. An interrupted role
        # may have performed effects before cancellation reached its runtime.
        self._queue = asyncio.Queue(self.queue_size)
        self._queued.clear()
        self._started = False
        await self._emit(EventKind.lifecycle,
                         {"component": "orchestrator", "state": "stopped"})

    async def submit(self, goal: str, title: str = "",
                     acceptance: Optional[list[str]] = None,
                     origin: Optional[dict] = None, session_id: str = "local",
                     workspace: Optional[str] = None) -> Task:
        goal = (goal or "").strip()
        if not goal:
            raise ValueError("goal must be a non-empty string")
        task = Task(title=(title or goal[:60]).strip(), goal=goal,
                    acceptance=[a for a in (acceptance or [])
                                if isinstance(a, str) and a.strip()],
                    origin=dict(origin or {}), session_id=session_id,
                    max_rework=self.max_rework)
        ws = Path(workspace) if workspace else self.workspace_root / task.id
        await asyncio.to_thread(ws.mkdir, parents=True, exist_ok=True)
        retention = None
        if self.use_worktree and await asyncio.to_thread(is_git_repo, ws):
            repo = await asyncio.to_thread(find_repo_root, ws)
            if repo:
                wt = await asyncio.to_thread(create_worktree, repo, worktree_dest(task.id))
                if wt:
                    ws = wt
                    retention = {"retained": True, "workspace": str(wt),
                                 "repo": str(repo), "kind": "git_worktree",
                                 "reason": "produced outputs retained for inspection"}
        task.workspace = str(ws)
        task.transition(TaskState.queued)
        async with self._lock(task.id):
            state = self._initial(task, retention)
            await self.storage.upsert_task(task)
            await self._save(task.id, state)
            await self._flush_outbox(task, state)
            if not self._enqueue(task.id, state):
                await self._finish(task, state, TaskState.failed, "task queue full",
                                   {"accepted": False, "error": "task queue full",
                                    "output": ""})
        self._wake.set()
        return task

    async def cancel(self, task_id: str) -> bool:
        return await self._interrupt(task_id, TaskState.cancelled, "cancelled by user")

    async def takeover(self, task_id: str) -> bool:
        return await self._interrupt(task_id, TaskState.takeover, "human takeover")

    async def _interrupt(self, task_id: str, target: TaskState, reason: str) -> bool:
        async with self._lock(task_id):
            task = await self.storage.get_task(task_id)
            if task is None or task.state in TERMINAL_STATES:
                return False
            state = await self._load(task_id) or self._initial(task)
            if state["status"] == "terminal":
                await self._project_terminal(task, state)
                return False
            event = self._cancel_events.get(task_id)
            if event:
                event.set()
            await self._finish(task, state, target, reason,
                               {"accepted": False, "error": reason, "output": ""},
                               RunState.cancelled)
            return True

    async def task_details(self, task_id: str) -> dict:
        """Persisted role outputs, plans, usage and evidence, also after restart."""
        async with self._lock(task_id):
            task = await self.storage.get_task(task_id)
            if task is None:
                return {}
            state = await self._load(task_id) or {}
            return {"task": asdict(task), "runs": [asdict(r) for r in
                    await self.storage.list_runs(task_id)],
                    "stages": list(state.get("stages", {}).values()),
                    "phase": state.get("phase"), "status": state.get("status"),
                    "generation": state.get("generation", 0),
                    "attempt": state.get("attempt", task.attempts),
                    "workspace": task.workspace,
                    "retention": state.get("retention", {})}

    async def _on_event(self, event: Event) -> None:
        if event.kind == EventKind.task_created or (
                event.payload.get("component") == "orchestrator"
                and event.payload.get("action")):
            self._wake.set()

    async def _schedule_loop(self) -> None:
        while not self._stopping:
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=0.2)
            except asyncio.TimeoutError:
                pass
            self._wake.clear()
            try:
                await self._reconcile()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await self._emit(EventKind.error,
                                 {"component": "orchestrator", "reason": repr(exc)})

    async def _reconcile(self) -> None:
        for task_id in list(self._terminal_pending):
            async with self._lock(task_id):
                task = await self.storage.get_task(task_id)
                state = await self._load(task_id)
                if task and state and state.get("terminal"):
                    await self._project_terminal(task, state)
        tasks = await self.storage.list_tasks(
            states=[TaskState.created, TaskState.queued, TaskState.rework,
                    *ACTIVE_STATES], limit=2147483647)
        # Oldest first prevents a full recovery queue from starving old tasks.
        for old in reversed(tasks):
            if old.id in self._inflight or self._stopping:
                continue
            async with self._lock(old.id):
                task = await self.storage.get_task(old.id)
                if task is None or task.state in TERMINAL_STATES:
                    continue
                if not await self.leases.is_claimable(task.id):
                    continue
                state = await self._load(task.id)
                if state is None:
                    state = self._initial(task)
                    await self._save(task.id, state)
                    if task.state in ACTIVE_STATES:
                        await self._uncertain(task, state, "legacy interrupted run")
                        continue
                if state["status"] == "terminal":
                    await self._project_terminal(task, state)
                    continue
                if state["status"] == "running":
                    await self._uncertain(task, state, "interrupted role without durable completion")
                    continue
                await self._flush_outbox(task, state)
                if state["status"] == "completed":
                    await self._advance(task, state)
                if state["status"] == "pending":
                    self._enqueue(task.id, state)

    def _enqueue(self, task_id: str, state: dict) -> bool:
        if task_id in self._queued or task_id in self._inflight:
            return True
        try:
            self._queue.put_nowait((task_id, state["generation"], state["phase"]))
        except asyncio.QueueFull:
            return False
        self._queued.add(task_id)
        return True

    async def _flush_outbox(self, task: Task, state: dict) -> None:
        pending = state.get("outbox")
        if not pending:
            return
        # append_event and the kv acknowledgement are separate commits. A
        # crash in between may repeat this notification; event_key makes the
        # replay explicit and phase/generation checks prevent role replay.
        action = pending["action"]
        await self._emit(EventKind.task_created if action == "task.created"
                         else EventKind.lifecycle,
                         {"component": "orchestrator", "action": action,
                          "generation": pending["generation"],
                          "attempt": state["attempt"], "phase": state["phase"],
                          "event_key": f"{task.id}:{pending['generation']}:{action}",
                          "title": task.title}, task, state.get("run_id"))
        state["outbox"] = None
        await self._save(task.id, state)

    async def _worker(self, worker_id: str) -> None:
        while not self._stopping:
            task_id, generation, phase = await self._queue.get()
            self._queued.discard(task_id)
            # No await between removing the queued marker and claiming local
            # inflight ownership: reconciliation cannot enqueue a duplicate.
            if task_id in self._inflight:
                self._queue.task_done()
                continue
            self._inflight.add(task_id)
            owner = f"{worker_id}:{uuid.uuid4().hex}"
            claimed = False
            try:
                if self._stopping:
                    return
                claimed = await self.leases.acquire(task_id, owner) is not None
                if claimed:
                    await self._run_stage(task_id, generation, phase, owner)
            except asyncio.CancelledError:
                raise
            except StateConflict:
                pass  # a newer durable generation owns control
            except Exception as exc:
                await self._emit(EventKind.error, {
                    "component": "orchestrator", "reason": repr(exc),
                    "phase": phase}, run_id=None)
                # A running marker is left intact; reconciliation escalates
                # ambiguous effects instead of automatically retrying them.
            finally:
                try:
                    if claimed:
                        await self.leases.release(task_id, owner)
                except Exception:
                    # A transient DB failure must not kill the worker or pin
                    # local inflight ownership forever. TTL fences recovery.
                    pass
                finally:
                    self._cancel_events.pop(task_id, None)
                    self._inflight.discard(task_id)
                    self._queue.task_done()
                    self._wake.set()

    async def _run_stage(self, task_id: str, generation: int, phase: str,
                         owner: str) -> None:
        cancel = asyncio.Event()
        async with self._lock(task_id):
            task = await self.storage.get_task(task_id)
            state = await self._load(task_id)
            if (task is None or task.state in TERMINAL_STATES or state is None
                    or state["status"] != "pending"
                    or state["generation"] != generation or state["phase"] != phase):
                return
            if not await self.leases.owns(task_id, owner):
                return
            ws = Path(task.workspace) if task.workspace else self.workspace_root / task_id
            await asyncio.to_thread(ws.mkdir, parents=True, exist_ok=True)
            task.workspace = str(ws)
            task.attempts = state["attempt"]
            state["retention"]["workspace"] = str(ws)
            if not state["run_id"]:
                run = Run(task_id=task_id, state=RunState.running,
                          started_at=now(), worker=owner)
                state["run_id"], state["started_at"] = run.id, run.started_at
            key = f"{state['attempt']}:{phase}"
            stage = {"role": phase, "attempt": state["attempt"],
                     "generation": generation, "run_id": state["run_id"],
                     "status": "running", "started_at": now(), "owner": owner}
            state["stages"][key] = stage
            state["status"] = "running"
            await self._save(task_id, state)
            await self._sync_run(task, state)
            await self._set_state(task, {"planner": TaskState.leased,
                "executor": TaskState.executing, "reviewer": TaskState.reviewing}[phase],
                f"{phase} started", state["run_id"])
            self._cancel_events[task_id] = cancel
            if phase == "planner":
                text = self._planner_text(task)
            elif phase == "executor":
                text = self._executor_text(task, self._plan(state))
            else:
                execution = state["stages"][f"{state['attempt']}:executor"]
                text = self._reviewer_text(task, execution["result"]["output"],
                    [Artifact(**a) for a in execution.get("evidence", [])])
        heartbeat = asyncio.create_task(self._heartbeat_loop(task_id, owner, cancel))
        try:
            result = await self._call_role(phase, text=text, task=task, ws=ws,
                                           cancel_event=cancel, run_id=state["run_id"])
            evidence = []
            if phase == "executor" and result["ok"] and not cancel.is_set():
                # origin expected_artifacts are an independent machine
                # contract: enforced even when the planner is silent/wrong.
                requested = list(dict.fromkeys(
                    self._expected(task) + self._collect_requested(result, self._plan(state))))
                evidence = await asyncio.to_thread(validate_all, ws,
                    requested, state["started_at"])
            async with self._lock(task_id):
                fresh = await self.storage.get_task(task_id)
                current = await self._load(task_id)
                if (fresh is None or current is None or fresh.state in TERMINAL_STATES
                        or current["generation"] != generation
                        or current["status"] != "running"):
                    return
                if cancel.is_set() or not await self.leases.owns(task_id, owner):
                    # Lease loss cannot authorize any result/state projection.
                    return
                stage = current["stages"][key]
                stage.update(status="completed", ended_at=now(), result=result,
                             usage=result["usage"])
                if phase == "planner":
                    stage["plan"] = self._parse_plan(result["output"])
                if phase == "executor":
                    stage["evidence"] = [asdict(a) for a in evidence]
                current["status"] = "completed"
                current["outbox"] = {"action": f"{phase}.completed", "generation": generation}
                await self._save(task_id, current)
                await self._sync_run(fresh, current)
        finally:
            heartbeat.cancel()
            await asyncio.gather(heartbeat, return_exceptions=True)

    def _plan(self, state: dict) -> dict:
        return state["stages"][f"{state['attempt']}:planner"].get("plan", {})

    async def _advance(self, task: Task, state: dict) -> None:
        phase = state["phase"]
        stage = state["stages"][f"{state['attempt']}:{phase}"]
        result = stage["result"]
        if not result["ok"]:
            await self._fail_or_rework(task, state,
                f"{phase} failed: {self._failure_text(result)}", RunState.error)
            return
        if phase == "planner":
            await self._set_state(task, TaskState.planned, "plan produced", state["run_id"])
            next_phase = "executor"
        elif phase == "executor":
            evidence = stage.get("evidence", [])
            await self._emit(EventKind.artifacts, {"artifacts": evidence,
                "hashes": {a["path"]: a["sha256"] for a in evidence if a["exists"]}},
                task, state["run_id"])
            next_phase = "reviewer"
        else:
            verdict = parse_verdict(result["output"])
            execution = state["stages"][f"{state['attempt']}:executor"]
            # The reviewer/runtime may have changed files. Acceptance requires
            # the exact independently recorded evidence to remain available.
            evidence = await asyncio.to_thread(validate_all, Path(task.workspace),
                [a["path"] for a in execution.get("evidence", [])], state["started_at"])
            recorded = execution.get("evidence", [])
            same = [asdict(a) for a in evidence] == recorded
            if verdict["verdict"] == "accept" and all_present(evidence) and same:
                await self._finish(task, state, TaskState.accepted,
                    "verified: reviewer accepted, artifacts fresh", {
                        "accepted": True, "output": execution["result"]["output"][:_SUMMARY_CHARS],
                        "verdict_reason": verdict["reason"], "reviewer": verdict,
                        "artifacts": recorded, "usage": self._usage(state),
                        "workspace": task.workspace, "retention": state["retention"]},
                    RunState.done)
            else:
                reason = (f"reviewer rejected: {verdict['reason']}" if verdict["verdict"] != "accept"
                          else "requested artifacts missing or not fresh, or changed during review: "
                          + ", ".join(a.path for a in evidence))
                await self._fail_or_rework(task, state, reason, RunState.done)
            return
        state.update(phase=next_phase, status="pending", generation=state["generation"] + 1)
        await self._save(task.id, state)

    async def _fail_or_rework(self, task: Task, state: dict, reason: str,
                              run_state: RunState) -> None:
        # Failure counters derive from durable attempt identity, so replaying
        # a completion cannot consume multiple attempts.
        failures = state["attempt"] + 1
        await self._sync_run(task, state, run_state, {"accepted": False, "error": reason})
        task.attempts = failures
        task.result = {"accepted": False, "error": reason, "output": "", "attempts": failures}
        if failures <= task.max_rework:
            state.update(attempt=failures, generation=state["generation"] + 1,
                         phase="planner", status="pending", run_id=None,
                         outbox={"action": "rework.scheduled", "generation": state["generation"] + 1})
            await self._save(task.id, state)
            await self._set_state(task, TaskState.queued, "rework scheduled")
            await self._flush_outbox(task, state)
        else:
            await self._finish(task, state, TaskState.failed, reason, task.result, run_state)

    async def _finish(self, task: Task, state: dict, target: TaskState,
                      reason: str, result: dict, run_state: RunState = RunState.error) -> None:
        task.attempts = max(task.attempts, state["attempt"])
        state.update(status="terminal", generation=state["generation"] + 1, outbox=None,
                     projected=False,
                     terminal={"state": target.value, "from": task.state.value,
                               "reason": reason, "result": result,
                               "run_state": run_state.value, "attempts": task.attempts})
        for stage in state["stages"].values():
            if stage["status"] == "running":
                stage.update(status="interrupted", ended_at=now(), error=reason)
        await self._save(task.id, state)
        self._terminal_pending.add(task.id)
        await self._project_terminal(task, state)

    async def _project_terminal(self, task: Task, state: dict) -> None:
        if state.get("projected"):
            self._terminal_pending.discard(task.id)
            return
        terminal = state["terminal"]
        target = TaskState(terminal["state"])
        await self._sync_run(task, state, RunState(terminal["run_state"]), terminal["result"])
        task.result = terminal["result"]
        task.attempts = terminal["attempts"]
        task.transition(target)
        await self.storage.upsert_task(task)
        await self._emit(EventKind.task_state, {
            "from": terminal.get("from", target.value), "to": target.value,
            "reason": terminal["reason"],
            "event_key": f"{task.id}:{state['generation']}:terminal"},
            task, state.get("run_id"))
        if target == TaskState.takeover:
            await self._emit(EventKind.takeover, {"reason": terminal["reason"]}, task)
        if target != TaskState.accepted:
            await self._emit(EventKind.lifecycle, {
                "component": "dispatch", "action": "requested", "ok": False,
                "task_id": task.id, "state": target.value, "title": task.title,
                "origin": task.origin, "session_id": task.session_id,
                "summary": terminal["reason"]}, task, state.get("run_id"))
        state["projected"] = True
        await self._save(task.id, state)
        self._terminal_pending.discard(task.id)

    async def _uncertain(self, task: Task, state: dict, reason: str) -> None:
        await self._finish(task, state, TaskState.takeover,
            f"recovered: {reason}; external effects uncertain, inspect retained workspace",
            {"accepted": False, "error": reason, "output": "", "uncertain": True,
             "workspace": task.workspace, "retention": state["retention"]}, RunState.error)

    @staticmethod
    def _usage(state: dict) -> dict:
        usage: dict = {}
        for stage in state["stages"].values():
            if stage["attempt"] == state["attempt"]:
                Orchestrator._merge_usage(usage, stage.get("usage"))
        return usage

    async def _sync_run(self, task: Task, state: dict,
                        run_state: RunState = RunState.running,
                        result: Optional[dict] = None) -> None:
        if not state.get("run_id"):
            return
        stages = [s for s in state["stages"].values() if s["attempt"] == state["attempt"]]
        execution = next((s for s in stages if s["role"] == "executor"), {})
        run_result = dict(result or {})
        run_result["stages"] = stages
        planner = next((s for s in stages if s["role"] == "planner"), {})
        run_result["plan"] = planner.get("plan")
        await self.storage.upsert_run(Run(
            id=state["run_id"], task_id=task.id, state=run_state,
            started_at=state["started_at"],
            ended_at=now() if run_state != RunState.running else None,
            result=run_result, token_usage=self._usage(state),
            artifacts=[Artifact(**a) for a in execution.get("evidence", [])],
            worker=stages[-1].get("owner", "") if stages else ""))

    async def _heartbeat_loop(self, task_id: str, owner: str,
                              cancel: asyncio.Event) -> None:
        while True:
            await asyncio.sleep(self.leases.heartbeat_interval)
            try:
                renewed = await self.leases.renew(task_id, owner)
            except Exception:
                renewed = False
            if not renewed:
                cancel.set()
                return

    async def _call_role(self, role: str, *, text: str, task: Task,
                         ws: Path, cancel_event: asyncio.Event,
                         run_id: Optional[str] = None) -> dict:
        kwargs = dict(text=text, session_id=task.session_id or "local", task_id=task.id,
                      workspace=str(ws), cancel_event=cancel_event, role=role)
        if self._accepts_run_id:
            kwargs["run_id"] = run_id
        exec_task = asyncio.create_task(self._executor(**kwargs))
        cancel_task = asyncio.create_task(cancel_event.wait())
        try:
            done, _ = await asyncio.wait({exec_task, cancel_task},
                timeout=self.role_timeout, return_when=asyncio.FIRST_COMPLETED)
            if exec_task in done:
                try:
                    result = exec_task.result()
                except asyncio.CancelledError:
                    result = {"ok": False, "output": f"{role} runtime cancelled"}
                except Exception as exc:
                    result = {"ok": False, "output": f"executor raised: {exc!r}"}
                return self._normalize_result(result)
            if cancel_task in done:
                return self._normalize_result({"ok": False, "cancelled": True,
                                              "output": f"{role} aborted by cancellation"})
            return self._normalize_result({"ok": False, "timeout": True,
                "output": f"{role} timed out after {self.role_timeout:g}s"})
        finally:
            for pending in (exec_task, cancel_task):
                if not pending.done():
                    pending.cancel()
            await asyncio.gather(exec_task, cancel_task, return_exceptions=True)

    @staticmethod
    def _normalize_result(res: Any) -> dict:
        out = dict(res) if isinstance(res, dict) else {"output": repr(res)}
        out["ok"] = bool(out.get("ok", False))
        out["output"] = str(out.get("output", "") or out.get("error", ""))
        if not isinstance(out.get("usage"), dict):
            out["usage"] = {}
        if not isinstance(out.get("artifacts"), list):
            out["artifacts"] = []
        return out

    @staticmethod
    def _failure_text(res: dict) -> str:
        return _short(res.get("output") or res.get("error") or "unknown error")

    @staticmethod
    def _merge_usage(total: dict, usage: Any) -> None:
        if not isinstance(usage, dict):
            return
        for key, value in usage.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                total[key] = value
            elif isinstance(total.get(key), (int, float)) and not isinstance(total.get(key), bool):
                total[key] += value
            else:
                total[key] = value

    @staticmethod
    def _expected(task: Task) -> list[str]:
        origin = task.origin if isinstance(task.origin, dict) else {}
        return [p.strip() for p in (origin.get("expected_artifacts") or [])
                if isinstance(p, str) and p.strip()]

    @staticmethod
    def _collect_requested(exec_res: dict, plan: dict) -> list[str]:
        return list(dict.fromkeys(p.strip() for p in
            list(exec_res.get("artifacts") or []) + list(plan.get("artifacts") or [])
            if isinstance(p, str) and p.strip()))

    @staticmethod
    def _parse_plan(output: str) -> dict:
        data = first_json_dict(output)
        if data is not None:
            plan, arts = data.get("plan") or data.get("steps") or [], data.get("artifacts") or []
            if isinstance(plan, list) and isinstance(arts, list):
                return {"steps": [str(s) for s in plan],
                        "artifacts": [a for a in arts if isinstance(a, str)], "raw": data}
        return {"steps": [output], "artifacts": [], "raw": None}

    def _planner_text(self, task: Task) -> str:
        acc = "\n".join(f"- {a}" for a in task.acceptance) or "- (none specified)"
        return ("You are the planner. Produce a concrete, short execution plan.\n\n"
                f"GOAL:\n{task.goal}\n\nACCEPTANCE CRITERIA:\n{acc}\n\n"
                'Respond with ONLY a JSON object: {"steps": ["step 1", ...], '
                '"artifacts": ["relative/path/within/workspace", ...]}. '
                "Name every file the executor must produce inside the workspace.")

    def _executor_text(self, task: Task, plan: dict) -> str:
        acc = "\n".join(f"- {a}" for a in task.acceptance) or "- (none specified)"
        return ("You are the executor. Complete the goal in the given workspace.\n\n"
                f"GOAL:\n{task.goal}\n\nACCEPTANCE CRITERIA:\n{acc}\n\n"
                f"PLAN:\n{json.dumps(plan.get('steps'), ensure_ascii=False)}\n\n"
                "Produce every artifact listed in the plan inside the workspace "
                "and report their relative paths.")

    def _reviewer_text(self, task: Task, output: str, evidence: list) -> str:
        acc = "\n".join(f"- {a}" for a in task.acceptance) or "- (none specified)"
        return ("You are an independent reviewer. Judge ONLY from the evidence "
                "below; do not trust the executor's claims.\n\n"
                f"GOAL:\n{task.goal}\n\nACCEPTANCE CRITERIA:\n{acc}\n\n"
                f"EXECUTION OUTPUT:\n{output[:_REVIEW_INPUT_CHARS]}\n\n"
                "ARTIFACT EVIDENCE (independently verified on disk):\n"
                f"{json.dumps([asdict(a) for a in evidence], ensure_ascii=False)}\n\n"
                'Respond with ONLY a JSON object: {"verdict": "accept" | "fail", '
                '"reason": "..."}. Use "fail" unless the evidence proves every '
                "acceptance criterion.")

    async def _emit(self, kind: EventKind, payload: dict, task: Optional[Task] = None,
                    run_id: Optional[str] = None) -> None:
        event = Event(kind=kind, payload=payload, task_id=task.id if task else None,
                      run_id=run_id, session_id=task.session_id if task else None)
        await self.storage.append_event(event)
        await self.bus.publish(event)

    async def _set_state(self, task: Task, target: TaskState, reason: str = "",
                         run_id: Optional[str] = None) -> None:
        previous = task.state
        task.transition(target)
        await self.storage.upsert_task(task)
        if previous != target:
            await self._emit(EventKind.task_state,
                {"from": previous.value, "to": target.value, "reason": reason}, task, run_id)
