"""Lightweight durable background task orchestrator.

Workers claim queued tasks from SQLite with owner/generation fencing, execute a
single-role runtime loop (with optional detached git worktree isolation via
``worktree.py``), support clean cancel/takeover and ``waiting_node`` suspend/
auto-resume when an edge device goes offline, and escalate interrupted in-flight
tasks on restart to ``takeover`` rather than blindly replaying side effects.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import math
import os
import uuid
from contextvars import ContextVar
from dataclasses import asdict
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable, Optional

from ..bus import EventBus
from ..storage import ClaimLost as StorageClaimLost, Storage
from ..types import Event, EventKind, Run, RunState, Task, TaskState, now
from .worktree import create_worktree, find_repo_root, is_git_repo, remove_worktree, worktree_dest

Executor = Callable[..., Awaitable[dict]]
ACTIVE_STATES = (TaskState.planned, TaskState.leased, TaskState.executing, TaskState.reviewing)
TERMINAL_STATES = (TaskState.accepted, TaskState.failed, TaskState.cancelled, TaskState.takeover)
FRESH_STATES = (TaskState.created, TaskState.queued)
_SUMMARY_CHARS = 4000
RECORDS_PREFIX = "orch:stages:"
POLL_INTERVAL = 0.25
_current_claim: ContextVar[Optional[Task]] = ContextVar("svior_task_claim", default=None)


class ClaimLost(RuntimeError):
    """The task was cancelled, taken over, or reclaimed while executing."""


class TaskAborted(RuntimeError):
    """The task reached a terminal state concurrently (cancel/takeover)."""


def _short(text: Any, limit: int = 300) -> str:
    value = "" if text is None else str(text)
    return value if len(value) <= limit else value[:limit] + "…"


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
        role_timeout: float = 900.0,
        use_worktree: bool = False,
        keep_worktrees: bool = False,
        poll_interval: float = POLL_INTERVAL,
        node_registry=None,
    ):
        if workers < 1 or queue_size < 1 or not math.isfinite(poll_interval) or poll_interval <= 0:
            raise ValueError("workers and queue_size must be >= 1; poll_interval must be > 0")
        self.storage, self.bus, self._executor = storage, bus, executor
        self.node_registry = node_registry
        try:
            params = inspect.signature(executor).parameters
            self._accepts_run_id = "run_id" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
        except (TypeError, ValueError):
            self._accepts_run_id = False
        self.workspace_root = Path(workspace_root)
        self.workers_count, self.queue_size = workers, queue_size
        self.role_timeout = role_timeout
        self.use_worktree, self.keep_worktrees = use_worktree, keep_worktrees
        self._started = self._stopping = False
        self._workers: list[asyncio.Task] = []
        self._wakeup = asyncio.Event()
        self._poll_interval = poll_interval
        self._cancel_events: dict[str, asyncio.Event] = {}
        self._instance = uuid.uuid4().hex
        self._owner = f"orch-{os.getpid()}-{self._instance[:8]}"

    # ------------------------------------------------------------------
    # claim fencing & durable record helpers
    # ------------------------------------------------------------------

    def _claim(self) -> Optional[Task]:
        return _current_claim.get()

    async def _save_task(
        self,
        task: Task,
        *,
        release: bool = False,
        records: Optional[dict] = None,
        runs: Iterable[Run] = (),
    ) -> None:
        claim = self._claim()
        expected = (task.claim_owner, task.claim_generation)
        if claim is not None and claim.id == task.id:
            expected = (claim.claim_owner, claim.claim_generation)
        ok = await self.storage.update_task(
            task,
            expected_owner=expected[0],
            expected_generation=expected[1],
            release=release,
            records=records,
            records_key=RECORDS_PREFIX + task.id if records is not None else None,
            runs=runs,
        )
        if not ok:
            raise ClaimLost(task.id)

    async def _refresh(self, task_id: str) -> Optional[Task]:
        claim = self._claim()
        task = await self.storage.get_task(task_id)
        if claim is not None and claim.id == task_id and task is not None:
            task.claim_owner = claim.claim_owner
            task.claim_generation = claim.claim_generation
        return task

    async def _live_task(self, task_id: str) -> Task:
        task = await self._refresh(task_id)
        if task is None or task.state in TERMINAL_STATES:
            raise TaskAborted(task_id)
        return task

    async def _load_records(self, task_id: str) -> dict:
        raw = await self.storage.kv_get(RECORDS_PREFIX + task_id)
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _init_records(task: Task, retention: Optional[dict] = None) -> dict:
        return {
            "version": 3,
            "seq": 0,
            "runs": {},
            "stages": {},
            "retention": retention or {
                "retained": True,
                "workspace": task.workspace,
                "reason": "task outputs retained for inspection",
            },
        }

    # ------------------------------------------------------------------
    # public facade
    # ------------------------------------------------------------------

    async def start(self) -> None:
        if self._started:
            return
        self.workspace_root.mkdir(parents=True, exist_ok=True)
        self._started, self._stopping = True, False
        await self.storage.prepare_recovery()
        await self._recover()
        self._workers = [
            asyncio.create_task(self._worker(f"orch-{os.getpid()}-{self._instance}-{i}"))
            for i in range(self.workers_count)
        ]
        await self._emit(
            EventKind.lifecycle,
            {
                "component": "orchestrator",
                "state": "started",
                "workers": self.workers_count,
                "queue_size": self.queue_size,
            },
        )

    async def stop(self) -> None:
        if not self._started:
            return
        self._stopping = True
        for event in self._cancel_events.values():
            event.set()
        self._wakeup.set()
        for worker in self._workers:
            worker.cancel()
        await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers = []
        self._started = False
        await self._emit(EventKind.lifecycle, {"component": "orchestrator", "state": "stopped"})

    async def submit(
        self,
        goal: str,
        title: str = "",
        acceptance: Optional[list[str]] = None,
        origin: Optional[dict] = None,
        session_id: str = "local",
        workspace: Optional[str] = None,
        dedupe_key: Optional[str] = None,
    ) -> Task:
        goal = (goal or "").strip()
        if not goal:
            raise ValueError("goal must be a non-empty string")
        key = (dedupe_key or "").strip() or None
        if key:
            existing = await self.storage.get_task_by_dedupe_key(key)
            if existing is not None:
                return existing
        task = Task(
            title=(title or goal[:60]).strip(),
            goal=goal,
            acceptance=[a.strip() for a in (acceptance or []) if isinstance(a, str) and a.strip()],
            origin=dict(origin or {}),
            session_id=session_id,
            max_rework=0,
            dedupe_key=key,
        )
        ws = Path(workspace) if workspace else self.workspace_root / task.id
        await asyncio.to_thread(ws.mkdir, parents=True, exist_ok=True)
        retention = None
        if self.use_worktree and await asyncio.to_thread(is_git_repo, ws):
            repo = await asyncio.to_thread(find_repo_root, ws)
            if repo:
                wt = await asyncio.to_thread(create_worktree, repo, worktree_dest(task.id))
                if wt:
                    ws = wt
                    retention = {
                        "retained": True,
                        "workspace": str(wt),
                        "repo": str(repo),
                        "kind": "git_worktree",
                        "reason": "git worktree isolated from main working tree",
                    }
        task.workspace = str(ws)
        task.transition(TaskState.queued)
        records = self._init_records(task, retention)
        submitted_id = task.id
        task = await self.storage.create_task(task, records, RECORDS_PREFIX + task.id)
        if task.id != submitted_id:
            return task
        await self._safe_emit(
            EventKind.task_created,
            {
                "component": "orchestrator",
                "action": "task.created",
                "title": task.title,
                "session_id": session_id,
            },
            task,
        )
        self._wakeup.set()
        return task

    async def cancel(self, task_id: str) -> bool:
        return await self._interrupt(task_id, TaskState.cancelled, "cancelled by user")

    async def takeover(self, task_id: str) -> bool:
        return await self._interrupt(task_id, TaskState.takeover, "human takeover")

    async def task_details(self, task_id: str) -> dict:
        task = await self.storage.get_task(task_id)
        if task is None:
            return {}
        records = await self._load_records(task_id)
        stages = sorted(
            (records.get("stages") or {}).values(),
            key=lambda s: int(s.get("generation", 0)),
        )
        running = [s for s in stages if s.get("status") == "running"]
        if running:
            phase, status = running[0].get("role", "executor"), "running"
        elif task.state == TaskState.waiting_node:
            phase, status = "waiting_node", "waiting_node"
        elif task.state in TERMINAL_STATES:
            phase, status = "finish", "terminal"
        else:
            phase, status = "executor", "pending"
        return {
            "task": asdict(task),
            "runs": [asdict(r) for r in await self.storage.list_runs(task_id)],
            "stages": stages,
            "phase": phase,
            "status": status,
            "workspace": task.workspace,
            "retention": records.get("retention", {}),
        }

    # ------------------------------------------------------------------
    # worker loop & direct execution
    # ------------------------------------------------------------------

    async def _worker(self, worker_id: str) -> None:
        while not self._stopping:
            try:
                task = await self.storage.claim_next(worker_id)
            except Exception as exc:
                await self._safe_publish(
                    EventKind.error,
                    {"component": "orchestrator", "reason": repr(exc), "worker": worker_id},
                )
                task = None
            if task is None:
                self._wakeup.clear()
                try:
                    await asyncio.wait_for(self._wakeup.wait(), self._poll_interval)
                except asyncio.TimeoutError:
                    pass
                continue
            token = _current_claim.set(task)
            try:
                await self._run_task(task)
            except asyncio.CancelledError:
                raise
            except (TaskAborted, ClaimLost, StorageClaimLost):
                pass
            except Exception as exc:
                await self._safe_emit(
                    EventKind.error,
                    {"component": "orchestrator", "reason": repr(exc), "task_id": task.id},
                )
                await self._mark_uncertain(task.id, repr(exc))
            finally:
                self._cancel_events.pop(task.id, None)
                _current_claim.reset(token)
                self._wakeup.set()

    async def _run_task(self, claim: Task) -> None:
        task = await self._live_task(claim.id)
        ws = Path(task.workspace) if task.workspace else self.workspace_root / task.id
        await asyncio.to_thread(ws.mkdir, parents=True, exist_ok=True)
        task.workspace = str(ws)

        records = await self._load_records(task.id) or self._init_records(task)
        run = Run(task_id=task.id, state=RunState.running, started_at=now(), worker=self._owner)
        seq = int(records.get("seq", 0)) + 1
        stage_key = f"{seq}:executor"
        records["seq"] = seq
        records.setdefault("runs", {})[str(seq)] = {"id": run.id, "started_at": run.started_at}
        records.setdefault("stages", {})[stage_key] = {
            "role": "executor",
            "generation": seq,
            "run_id": run.id,
            "status": "running",
            "started_at": run.started_at,
            "owner": self._owner,
        }
        records["phase"], records["status"] = "executor", "running"

        previous = task.state
        task.transition(TaskState.executing)
        await self._save_task(task, records=records, runs=[run])
        if previous != TaskState.executing:
            await self._safe_emit(
                EventKind.task_state,
                {"from": previous.value, "to": TaskState.executing.value, "reason": "executor started"},
                task,
                run.id,
            )

        cancel = asyncio.Event()
        self._cancel_events[task.id] = cancel
        result = await self._call_executor(
            text=self._executor_text(task),
            task=task,
            ws=ws,
            cancel_event=cancel,
            run_id=run.id,
        )

        # Re-check live state so a concurrent cancel/takeover always wins.
        task = await self._live_task(task.id)

        waiting_node = str(result.get("waiting_node") or "").strip()
        if waiting_node:
            records["stages"].pop(stage_key, None)
            records["phase"], records["status"] = "waiting_node", "waiting_node"
            records["waiting_node"] = waiting_node
            task.result = {
                "accepted": False,
                "waiting_node": waiting_node,
                "action_id": str(result.get("action_id") or ""),
                "output": str(result.get("output") or ""),
            }
            prev_state = task.state
            task.transition(TaskState.waiting_node)
            await self._save_task(task, release=True, records=records)
            await self._safe_emit(
                EventKind.task_state,
                {
                    "from": prev_state.value,
                    "to": TaskState.waiting_node.value,
                    "reason": f"waiting for edge node '{waiting_node}'",
                    "node_id": waiting_node,
                },
                task,
                run.id,
            )
            return

        ended = now()
        records["stages"][stage_key].update(
            status="completed",
            ended_at=ended,
            result=result,
            usage=result.get("usage"),
        )
        records["phase"], records["status"] = "finish", "completed"

        retention = dict(records.get("retention") or {})
        if (
            self.use_worktree
            and not self.keep_worktrees
            and retention.get("kind") == "git_worktree"
            and retention.get("repo")
            and retention.get("workspace")
        ):
            removed = await asyncio.to_thread(
                remove_worktree, Path(retention["repo"]), Path(retention["workspace"])
            )
            if removed:
                retention["retained"] = False
                retention["reason"] = "pristine git worktree cleaned up after task completion"
                records["retention"] = retention

        ok = bool(result.get("ok"))
        run_state = RunState.done if ok else RunState.error
        if ok:
            task_result = {
                "accepted": True,
                "output": str(result.get("output", ""))[:_SUMMARY_CHARS],
                "artifacts": list(result.get("artifacts") or []),
                "usage": dict(result.get("usage") or {}),
                "workspace": task.workspace,
                "retention": retention,
            }
            target_state, reason = TaskState.accepted, "completed"
        else:
            err = _short(result.get("output") or result.get("error") or "unknown error")
            task_result = {
                "accepted": False,
                "error": f"executor failed: {err}",
                "output": "",
                "usage": dict(result.get("usage") or {}),
                "workspace": task.workspace,
                "retention": retention,
            }
            target_state, reason = TaskState.failed, task_result["error"]

        finished_run = Run(
            id=run.id,
            task_id=task.id,
            state=run_state,
            started_at=run.started_at,
            ended_at=ended,
            result=task_result,
            token_usage=dict(result.get("usage") or {}),
            worker=self._owner,
        )
        task.attempts += 1
        await self._close_task(
            task,
            target_state,
            reason,
            task_result,
            run_id=run.id,
            records=records,
            runs=[finished_run],
        )

    async def _call_executor(
        self,
        *,
        text: str,
        task: Task,
        ws: Path,
        cancel_event: asyncio.Event,
        run_id: str,
    ) -> dict:
        if cancel_event.is_set():
            raise TaskAborted(task.id)
        kwargs: dict[str, Any] = {
            "text": text,
            "session_id": task.session_id or "local",
            "task_id": task.id,
            "workspace": str(ws),
            "cancel_event": cancel_event,
            "role": "executor",
        }
        if self._accepts_run_id:
            kwargs["run_id"] = run_id
        exec_task = asyncio.create_task(self._executor(**kwargs))
        cancel_task = asyncio.create_task(cancel_event.wait())
        try:
            done, _ = await asyncio.wait(
                {exec_task, cancel_task},
                timeout=self.role_timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if exec_task in done:
                try:
                    raw = exec_task.result()
                except asyncio.CancelledError:
                    raw = {"ok": False, "output": "executor cancelled"}
                except Exception as exc:
                    raw = {"ok": False, "output": f"executor raised: {exc!r}"}
                return self._normalize_result(raw)
            if cancel_task in done:
                return self._normalize_result(
                    {"ok": False, "cancelled": True, "output": "executor aborted by cancellation"}
                )
            return self._normalize_result(
                {"ok": False, "timeout": True, "output": f"executor timed out after {self.role_timeout:g}s"}
            )
        finally:
            for pending in (exec_task, cancel_task):
                if not pending.done():
                    pending.cancel()
            await asyncio.gather(exec_task, cancel_task, return_exceptions=True)

    # ------------------------------------------------------------------
    # terminal transitions, cancel/takeover & edge-node wake
    # ------------------------------------------------------------------

    async def _close_task(
        self,
        task: Task,
        target: TaskState,
        reason: str,
        result: dict,
        *,
        run_id: Optional[str] = None,
        records: Optional[dict] = None,
        runs: Iterable[Run] = (),
    ) -> None:
        previous = task.state
        task.result = result
        task.transition(target)
        await self._save_task(task, release=True, records=records, runs=runs)
        if previous != target:
            await self._safe_emit(
                EventKind.task_state,
                {
                    "from": previous.value,
                    "to": target.value,
                    "reason": reason,
                    "event_key": f"{task.id}:terminal:{target.value}",
                },
                task,
                run_id,
            )
        if target == TaskState.takeover:
            await self._safe_emit(EventKind.takeover, {"reason": reason}, task)
        if target != TaskState.accepted:
            await self._safe_emit(
                EventKind.lifecycle,
                {
                    "component": "dispatch",
                    "action": "requested",
                    "ok": False,
                    "task_id": task.id,
                    "state": target.value,
                    "title": task.title,
                    "origin": task.origin,
                    "session_id": task.session_id,
                    "summary": reason,
                },
                task,
                run_id,
            )

    async def _interrupt(self, task_id: str, target: TaskState, reason: str) -> bool:
        claim = await self.storage.claim_task(task_id, f"interrupt-{uuid.uuid4().hex}")
        if claim is None or claim.state in TERMINAL_STATES:
            return False
        token = _current_claim.set(claim)
        cancel = self._cancel_events.get(task_id)
        try:
            records = await self._load_records(task_id) or self._init_records(claim)
            run_id = None
            runs: list[Run] = []
            for stage in (records.get("stages") or {}).values():
                if stage.get("status") == "running":
                    stage.update(status="interrupted", ended_at=now(), error=reason)
                    run_id = stage.get("run_id")
                    if run_id:
                        runs.append(
                            Run(
                                id=run_id,
                                task_id=task_id,
                                state=RunState.cancelled,
                                started_at=stage.get("started_at"),
                                ended_at=now(),
                                result={"accepted": False, "error": reason},
                                worker=stage.get("owner", ""),
                            )
                        )
            await self._close_task(
                claim,
                target,
                reason,
                {"accepted": False, "error": reason, "output": ""},
                run_id=run_id,
                records=records,
                runs=runs,
            )
            return True
        except (ClaimLost, StorageClaimLost):
            return False
        finally:
            if cancel is not None:
                cancel.set()
            _current_claim.reset(token)

    async def _mark_uncertain(self, task_id: str, reason: str) -> None:
        try:
            task = await self._refresh(task_id)
            if task is None or task.state in TERMINAL_STATES:
                return
            records = await self._load_records(task_id) or self._init_records(task)
            run_id = None
            runs: list[Run] = []
            for stage in (records.get("stages") or {}).values():
                if stage.get("status") == "running":
                    stage.update(status="interrupted", ended_at=now(), error=reason)
                    run_id = stage.get("run_id")
                    if run_id:
                        runs.append(
                            Run(
                                id=run_id,
                                task_id=task_id,
                                state=RunState.error,
                                started_at=stage.get("started_at"),
                                ended_at=now(),
                                result={"accepted": False, "error": reason},
                                worker=stage.get("owner", ""),
                            )
                        )
            await self._close_task(
                task,
                TaskState.takeover,
                f"recovered: {reason}; external effects uncertain, inspect retained workspace",
                {
                    "accepted": False,
                    "error": reason,
                    "output": "",
                    "uncertain": True,
                    "workspace": task.workspace,
                    "retention": records.get("retention", {}),
                },
                run_id=run_id,
                records=records,
                runs=runs,
            )
        except Exception as exc:
            await self._safe_publish(
                EventKind.error,
                {"component": "orchestrator", "reason": repr(exc), "task_id": task_id},
            )

    async def wake_waiting_node(self, node_id: str) -> int:
        """Re-queue all tasks suspended in ``waiting_node`` for ``node_id``."""
        if not self._started or self._stopping:
            return 0
        suspended = await self.storage.list_tasks(states=[TaskState.waiting_node], limit=1000)
        woken = 0
        for item in suspended:
            target = str(
                (item.result or {}).get("waiting_node")
                or (item.origin or {}).get("node_id")
                or ""
            ).strip()
            if target != node_id:
                continue
            claim = await self.storage.claim_task(item.id, f"wake-{uuid.uuid4().hex[:8]}")
            if claim is None or claim.state != TaskState.waiting_node:
                continue
            token = _current_claim.set(claim)
            try:
                records = await self._load_records(claim.id) or self._init_records(claim)
                records.pop("waiting_node", None)
                records["status"] = "queued"
                claim.transition(TaskState.queued)
                await self._save_task(claim, release=True, records=records)
                await self._safe_emit(
                    EventKind.task_state,
                    {
                        "from": TaskState.waiting_node.value,
                        "to": TaskState.queued.value,
                        "reason": f"edge node '{node_id}' online; resuming task",
                        "node_id": node_id,
                    },
                    claim,
                )
                woken += 1
            except (ClaimLost, StorageClaimLost):
                pass
            finally:
                _current_claim.reset(token)
        if woken:
            self._wakeup.set()
        return woken

    # ------------------------------------------------------------------
    # startup recovery
    # ------------------------------------------------------------------

    async def _recover(self) -> None:
        for task in await self.storage.list_tasks(states=list(TERMINAL_STATES), limit=2147483647):
            await self._catch_up_terminal_events(task)
        for suspended in await self.storage.list_tasks(states=[TaskState.waiting_node], limit=2147483647):
            waiting_id = str((suspended.result or {}).get("waiting_node") or "").strip()
            if waiting_id and self.node_registry is not None and self.node_registry.is_online(waiting_id):
                await self.wake_waiting_node(waiting_id)
            else:
                claim = await self.storage.claim_task(suspended.id, f"recovery-{self._instance[:8]}")
                if claim is not None and claim.state == TaskState.waiting_node:
                    token = _current_claim.set(claim)
                    try:
                        await self._save_task(claim, release=True)
                    finally:
                        _current_claim.reset(token)
        pending = await self.storage.list_tasks(
            states=[*FRESH_STATES, TaskState.rework, *ACTIVE_STATES, TaskState.delivered],
            limit=2147483647,
        )
        for old in reversed(pending):
            if old.state in TERMINAL_STATES or self._stopping:
                continue
            claim = await self.storage.claim_task(old.id, f"recovery-{self._instance[:8]}")
            if claim is None or claim.state in TERMINAL_STATES:
                continue
            token = _current_claim.set(claim)
            try:
                records = await self._load_records(claim.id)
                stages = (records or {}).get("stages") or {}
                has_started = bool(stages) or claim.state not in FRESH_STATES
                if has_started:
                    await self._mark_uncertain(claim.id, "interrupted in-flight task on restart")
                else:
                    if claim.state != TaskState.queued:
                        claim.transition(TaskState.queued)
                    await self._save_task(claim, release=True)
            except (ClaimLost, StorageClaimLost):
                pass
            finally:
                _current_claim.reset(token)

    async def _catch_up_terminal_events(self, task: Task) -> None:
        events = await self.storage.recent_events(limit=200, task_id=task.id)
        if not any(
            e.kind == EventKind.task_state and e.payload.get("to") == task.state.value
            for e in events
        ):
            await self._safe_emit(
                EventKind.task_state,
                {
                    "from": task.state.value,
                    "to": task.state.value,
                    "reason": str((task.result or {}).get("error", "terminal")),
                    "event_key": f"{task.id}:terminal:{task.state.value}",
                },
                task,
            )

    # ------------------------------------------------------------------
    # event & prompt helpers
    # ------------------------------------------------------------------

    async def _emit(
        self,
        kind: EventKind,
        payload: dict,
        task: Optional[Task] = None,
        run_id: Optional[str] = None,
    ) -> None:
        event = Event(
            kind=kind,
            payload=payload,
            task_id=task.id if task else None,
            run_id=run_id,
            session_id=task.session_id if task else None,
        )
        await self.storage.append_event(event)
        await self.bus.publish(event)

    async def _safe_emit(
        self,
        kind: EventKind,
        payload: dict,
        task: Optional[Task] = None,
        run_id: Optional[str] = None,
    ) -> None:
        try:
            await self._emit(kind, payload, task, run_id)
        except Exception:
            await self._safe_publish(kind, payload)

    async def _safe_publish(self, kind: EventKind, payload: dict) -> None:
        try:
            await self.bus.publish(Event(kind=kind, payload=payload))
        except Exception:
            pass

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
    def _executor_text(task: Task) -> str:
        acc = "\n".join(f"- {a}" for a in task.acceptance)
        body = f"Complete the goal directly in the given workspace and report your concrete results.\n\nGOAL:\n{task.goal}"
        if acc:
            body += f"\n\nACCEPTANCE CRITERIA:\n{acc}"
        return body
