"""LangGraph-backed plan/execute/verify/review orchestration.

The workflow is a real LangGraph StateGraph (see ``graph.py``). Workers
claim tasks directly from the SQLite Task table and run a task's graph to
completion via ``astream``; nodes invoke the injected runtime executor for
planner/executor/reviewer roles and perform independent artifact
verification. LangGraph checkpoints (one per completed node) live in their
own SQLite database next to the workspace root, namespaced per task through
the checkpointer thread id. svior's Storage keeps the domain projection —
Task/Run rows, the public event log and per-stage records — and remains the
single source of truth for the app and web service.

Crash safety: a checkpoint is written only after a node completes, so a
resume would replay an interrupted node from its start. Durable stage
records make that safe — a completed record is replayed as pure state (the
role is never re-invoked, so external effects are not repeated), a record
found mid-run escalates to human takeover, and only a missing record runs
the role. Startup claims and classifies every non-terminal task against its
records and checkpoint before any Worker is allowed to claim a task. An
owner/generation claim fences all subsequent task, Run and stage writes.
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

import aiosqlite
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from ..bus import EventBus
from ..storage import ClaimLost as StorageClaimLost, Storage
from ..types import Artifact, Event, EventKind, Run, RunState, Task, TaskState, now
from .artifacts import LocalFileProbe, NodeFileProbe, all_present, validate_all, validate_all_with_probe
from .graph import GraphState, build_graph
from .reviewer import first_json_dict, parse_verdict
from .worktree import create_worktree, find_repo_root, is_git_repo, worktree_dest

Executor = Callable[..., Awaitable[dict]]
ACTIVE_STATES = (TaskState.planned, TaskState.leased, TaskState.executing,
                 TaskState.reviewing)
TERMINAL_STATES = (TaskState.accepted, TaskState.failed, TaskState.cancelled,
                   TaskState.takeover)
FRESH_STATES = (TaskState.created, TaskState.queued)
_SUMMARY_CHARS = 4000
_REVIEW_INPUT_CHARS = 8000
RECORDS_PREFIX = "orch:stages:"          # durable stage records (v2)
LEGACY_PREFIX = "orch:state:"            # pre-LangGraph orchestrator blob
CHECKPOINT_DB_NAME = "graph-checkpoints.db"
THREAD_NAMESPACE = "svior.v1"           # task ids never mix inside the DB
POLL_INTERVAL = 0.25                    # short idle poll, never a busy loop
_current_claim: ContextVar[Optional[Task]] = ContextVar(
    "svior_task_claim", default=None)


class ClaimLost(RuntimeError):
    """The task was cancelled, taken over or reclaimed while a role ran."""


def _short(text: Any, limit: int = 300) -> str:
    value = "" if text is None else str(text)
    return value if len(value) <= limit else value[:limit] + "…"


class TaskAborted(RuntimeError):
    """The task reached a terminal state outside the graph (cancel/takeover).

    Raised by nodes so the graph stops immediately instead of draining
    through the remaining nodes for an already-terminal task.
    """


class TaskSuspended(RuntimeError):
    """The task cleanly suspended into ``waiting_node`` until a device reconnects."""


class UncertainInterrupt(RuntimeError):
    """A stage record was found mid-run: external effects are uncertain."""


def thread_id(task_id: str) -> str:
    return f"{THREAD_NAMESPACE}:{task_id}"


class Orchestrator:
    def __init__(self, storage: Storage, bus: EventBus, executor: Executor,
                 workspace_root: Path, workers: int = 2, queue_size: int = 32, *,
                 max_rework: int = 1, role_timeout: float = 900.0,
                 lease_ttl: float = 60.0, heartbeat: float = 20.0,
                 use_worktree: bool = False, keep_worktrees: bool = False,
                 poll_interval: float = POLL_INTERVAL, node_registry=None):
        # lease_ttl/heartbeat are accepted for API compatibility; a short
        # poll (optionally woken by submit) replaces the in-memory queue.
        if workers < 1 or queue_size < 1 or not math.isfinite(poll_interval) or poll_interval <= 0:
            raise ValueError("workers and queue_size must be >= 1; poll_interval must be > 0")
        self.storage, self.bus, self._executor = storage, bus, executor
        self.node_registry = node_registry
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
        self.checkpoint_path = self.workspace_root.parent / CHECKPOINT_DB_NAME
        self._graph = None
        self._saver: Optional[AsyncSqliteSaver] = None
        self._conn: Optional[aiosqlite.Connection] = None
        self._started = self._stopping = False
        self._workers: list[asyncio.Task] = []
        self._wakeup = asyncio.Event()
        self._poll_interval = poll_interval
        self._cancel_events: dict[str, asyncio.Event] = {}
        self._instance = uuid.uuid4().hex
        self._owner = f"orch-{os.getpid()}-{self._instance[:8]}"

    def _claim(self) -> Optional[Task]:
        return _current_claim.get()

    def _claim_args(self, claim: Optional[Task] = None) -> dict:
        claim = claim or self._claim()
        if claim is None:
            return {"task_id": None, "expected_owner": None,
                    "expected_generation": None}
        return {"task_id": claim.id,
                "expected_owner": claim.claim_owner,
                "expected_generation": claim.claim_generation}

    async def _save_records(self, task_id: str, records: dict) -> None:
        await self.storage.kv_set(
            RECORDS_PREFIX + task_id,
            json.dumps(records, ensure_ascii=False),
            **self._claim_args())

    async def _save_run(self, run: Run, claim: Optional[Task] = None) -> None:
        await self.storage.upsert_run(run, **self._claim_args(claim))

    async def _save_task(self, task: Task, *, release: bool = False,
                         records: Optional[dict] = None,
                         runs: Iterable[Run] = ()) -> None:
        claim = self._claim()
        expected = (task.claim_owner, task.claim_generation)
        if claim is not None and claim.id == task.id:
            expected = (claim.claim_owner, claim.claim_generation)
        if not await self.storage.update_task(
                task, expected_owner=expected[0],
                expected_generation=expected[1], release=release,
                records=records, records_key=RECORDS_PREFIX + task.id
                if records is not None else None, runs=runs):
            raise ClaimLost(task.id)

    async def _refresh(self, task_id: str) -> Optional[Task]:
        """The claim token survives business-state projections in a worker."""
        claim = self._claim()
        task = await self.storage.get_task(task_id)
        if claim is not None and claim.id == task_id and task is not None:
            task.claim_owner = claim.claim_owner
            task.claim_generation = claim.claim_generation
        return task

    # ------------------------------------------------------------------
    # durable stage records (effect log + task_details projection)
    # ------------------------------------------------------------------

    async def _load_records(self, task_id: str) -> Optional[dict]:
        raw = await self.storage.kv_get(RECORDS_PREFIX + task_id)
        if raw is None:
            return None
        try:
            records = json.loads(raw)
        except ValueError as exc:
            raise UncertainInterrupt("unreadable durable stage records") from exc
        if not isinstance(records, dict) or not isinstance(records.get("stages"), dict):
            raise UncertainInterrupt("invalid durable stage records")
        return records


    @staticmethod
    def _init_records(task: Task, retention: Optional[dict] = None) -> dict:
        return {"version": 2, "seq": 0, "attempt": task.attempts,
                "runs": {}, "stages": {},
                "retention": retention or {
                    "retained": True, "workspace": task.workspace,
                    "reason": "task outputs retained; no automatic cleanup"}}

    @staticmethod
    def _public_stage(record: dict) -> dict:
        return {k: v for k, v in record.items() if k != "update"}

    # ------------------------------------------------------------------
    # facade
    # ------------------------------------------------------------------

    async def start(self) -> None:
        if self._started:
            return
        self.workspace_root.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(str(self.checkpoint_path))
        saver = AsyncSqliteSaver(conn)
        await saver.setup()
        self._conn, self._saver = conn, saver
        self._graph = build_graph(self, checkpointer=saver)
        self._started, self._stopping = True, False
        await self.storage.prepare_recovery()
        await self._recover()
        self._workers = [asyncio.create_task(self._worker(
            f"orch-{os.getpid()}-{self._instance}-{i}"))
            for i in range(self.workers_count)]
        await self._emit(EventKind.lifecycle, {
            "component": "orchestrator", "state": "started",
            "workers": self.workers_count, "queue_size": self.queue_size})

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
        if self._conn is not None:
            try:
                await self._conn.close()
            except Exception:
                pass
        self._conn = self._saver = self._graph = None
        # Records of a stage interrupted by stop deliberately survive: the
        # role may have performed effects before cancellation reached its
        # runtime, so restart must demand inspection instead of replaying.
        # Claims also survive; only startup classification may release them.
        self._started = False
        await self._emit(EventKind.lifecycle,
                         {"component": "orchestrator", "state": "stopped"})

    async def submit(self, goal: str, title: str = "",
                     acceptance: Optional[list[str]] = None,
                     origin: Optional[dict] = None, session_id: str = "local",
                     workspace: Optional[str] = None,
                     dedupe_key: Optional[str] = None,
                     mode: Optional[str] = None) -> Task:
        goal = (goal or "").strip()
        if not goal:
            raise ValueError("goal must be a non-empty string")
        if mode is not None and mode not in {"direct", "verified"}:
            raise ValueError("task mode must be 'direct' or 'verified'")
        key = (dedupe_key or "").strip() or None
        if key:
            existing = await self.storage.get_task_by_dedupe_key(key)
            if existing is not None:
                return existing
        task_origin = dict(origin or {})
        if mode is not None:
            task_origin["mode"] = mode
        elif "mode" in task_origin and task_origin["mode"] not in {"direct", "verified"}:
            raise ValueError("task mode must be 'direct' or 'verified'")
        task = Task(title=(title or goal[:60]).strip(), goal=goal,
                    acceptance=[a for a in (acceptance or [])
                                if isinstance(a, str) and a.strip()],
                    origin=task_origin, session_id=session_id,
                    max_rework=self.max_rework, dedupe_key=key)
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
        records = self._init_records(task, retention)
        submitted_id = task.id
        # A task and its initial stage records become visible together.
        task = await self.storage.create_task(
            task, records, RECORDS_PREFIX + task.id)
        if task.id != submitted_id:
            # A concurrent identical request won; its Task/record pair is
            # already complete and this submission must not emit a duplicate.
            return task
        await self._safe_emit(EventKind.task_created, {
            "component": "orchestrator", "action": "task.created",
            "title": task.title, "session_id": session_id}, task)
        self._wakeup.set()
        return task

    async def cancel(self, task_id: str) -> bool:
        return await self._interrupt(task_id, TaskState.cancelled, "cancelled by user")

    async def takeover(self, task_id: str) -> bool:
        return await self._interrupt(task_id, TaskState.takeover, "human takeover")

    @staticmethod
    def _task_mode(task: Task) -> str:
        origin = task.origin if isinstance(task.origin, dict) else {}
        return "direct" if origin.get("mode") == "direct" else "verified"

    async def task_details(self, task_id: str) -> dict:
        """Persisted role outputs, plans, usage and evidence, also after restart."""
        task = await self.storage.get_task(task_id)
        if task is None:
            return {}
        mode = self._task_mode(task)
        records = await self._load_records(task_id) or {}
        stages = sorted(records.get("stages", {}).values(),
                        key=lambda s: (s.get("attempt", 0), s.get("generation", 0)))
        stages = [self._public_stage(s) for s in stages]
        running = [s for s in stages if s.get("status") == "running"]
        if running:
            phase, status = running[0]["role"], "running"
        elif task.state == TaskState.waiting_node:
            phase, status = "waiting_node", "waiting_node"
        elif task.state in TERMINAL_STATES:
            phase, status = "finish", "terminal"
        else:
            phase = stages[-1]["role"] if stages else ("executor" if mode == "direct" else "planner")
            status = "pending"
        return {"task": asdict(task), "runs": [asdict(r) for r in
                await self.storage.list_runs(task_id)],
                "stages": stages, "phase": phase, "status": status, "mode": mode,
                "generation": records.get("seq", 0),
                "attempt": records.get("attempt", task.attempts),
                "workspace": task.workspace,
                "retention": records.get("retention", {})}

    # ------------------------------------------------------------------
    # worker pool
    # ------------------------------------------------------------------

    async def _worker(self, worker_id: str) -> None:
        while not self._stopping:
            try:
                task = await self.storage.claim_next(worker_id)
            except Exception as exc:
                await self._safe_publish(EventKind.error, {
                    "component": "orchestrator", "reason": repr(exc),
                    "worker": worker_id})
                task = None
            if task is None:
                self._wakeup.clear()
                try:
                    await asyncio.wait_for(self._wakeup.wait(),
                                           self._poll_interval)
                except asyncio.TimeoutError:
                    pass
                continue
            token = _current_claim.set(task)
            try:
                await self._run_task(task)
            except asyncio.CancelledError:
                raise
            except (ClaimLost, StorageClaimLost):
                pass  # A newer terminal state or claim already won.
            except UncertainInterrupt as exc:
                await self._best_effort_uncertain(task.id, str(exc))
            except Exception as exc:
                await self._safe_emit(EventKind.error, {
                    "component": "orchestrator", "reason": repr(exc),
                    "task_id": task.id})
                await self._best_effort_uncertain(task.id, repr(exc))
            finally:
                self._cancel_events.pop(task.id, None)
                # Completion releases the claim atomically with its result.
                # An interrupted or unprojected workflow remains claimed for
                # startup classification; it must never be blindly retried.
                _current_claim.reset(token)
                self._wakeup.set()

    async def _best_effort_uncertain(self, task_id: str, reason: str) -> None:
        try:
            snapshot = await self._graph.aget_state(
                {"configurable": {"thread_id": thread_id(task_id)}})
            outcome = (snapshot.values or {}).get("outcome") if snapshot else None
            if outcome:
                # Preserve an already durable outcome through a projection
                # outage; failed persistence leaves the claim quarantined.
                await self._project_terminal_outcome(task_id, outcome)
            else:
                await self._uncertain(task_id, reason)
        except Exception as exc:
            # Storage itself may be the failure; never kill the worker pool.
            await self._safe_publish(EventKind.error, {
                "component": "orchestrator", "reason": repr(exc),
                "task_id": task_id})

    async def _run_task(self, claim: Task) -> None:
        task_id = claim.id
        task = await self._refresh(task_id)
        if task is None or task.state in TERMINAL_STATES:
            return
        cancel = asyncio.Event()
        self._cancel_events[task_id] = cancel
        config = {"configurable": {"thread_id": thread_id(task_id)}}
        snapshot = await self._graph.aget_state(config)
        if snapshot.next:
            # Resume from the last checkpoint; completed stages replay from
            # their durable records without re-invoking any role.
            payload = None
        else:
            payload = {"task_id": task_id, "mode": self._task_mode(task),
                       "attempt": task.attempts, "max_rework": task.max_rework}
        try:
            await self._stream_graph(task_id, payload, config)
        finally:
            self._cancel_events.pop(task_id, None)

    async def _stream_graph(self, task_id: str, payload: Optional[dict],
                            config: dict) -> None:
        try:
            async for chunk in self._graph.astream(
                    payload, config, stream_mode="updates", durability="sync"):
                for node, update in (chunk or {}).items():
                    if node == "finish" and isinstance(update, dict) \
                            and update.get("outcome"):
                        await self._project_terminal_outcome(task_id, update["outcome"])
        except (TaskAborted, TaskSuspended, ClaimLost, StorageClaimLost):
            pass  # terminal or cleanly suspended waiting_node state already projected

    async def _project_terminal_outcome(self, task_id: str, outcome: dict) -> None:
        # A transient storage failure here must not convert a durably
        # accepted workflow into a takeover; the checkpointed outcome stays
        # recoverable either way.
        for attempt in range(3):
            try:
                await self._project_outcome(task_id, outcome)
                return
            except asyncio.CancelledError:
                raise
            except (ClaimLost, StorageClaimLost):
                raise  # Never retry against a newer claim or terminal state.
            except Exception:
                if attempt == 2:
                    raise
                await asyncio.sleep(0.05)

    # ------------------------------------------------------------------
    # graph nodes (planner / executor / verify / reviewer / rework / finish)
    # ------------------------------------------------------------------

    def _workspace(self, task: Task) -> Path:
        return Path(task.workspace) if task.workspace else self.workspace_root / task.id

    def _file_probe(self, task: Task):
        origin = task.origin if isinstance(task.origin, dict) else {}
        node_id = str(origin.get("node_id") or "").strip()
        if node_id and self.node_registry is not None:
            return NodeFileProbe(
                self.node_registry,
                node_id,
                str(origin.get("node_workspace") or ""),
            )
        return LocalFileProbe(self._workspace(task))

    async def _validate_artifacts(self, task: Task, rel_paths: list[str], started_at: float) -> list[Artifact]:
        probe = self._file_probe(task)
        if isinstance(probe, NodeFileProbe):
            return await validate_all_with_probe(probe, rel_paths, started_at)
        return await asyncio.to_thread(validate_all, self._workspace(task), rel_paths, started_at)

    async def _live_task(self, task_id: str) -> Task:
        task = await self._refresh(task_id)
        if task is None or task.state in TERMINAL_STATES:
            raise TaskAborted(task_id)
        return task

    async def _role_node(self, state: GraphState, role: str) -> dict:
        """Shared planner/executor/reviewer node body with replay safety."""
        task = await self._refresh(state["task_id"])
        if task is None or task.state in TERMINAL_STATES:
            raise TaskAborted(state["task_id"])
        task_id = task.id
        attempt = int(state.get("attempt", 0))
        records = await self._load_records(task_id) or self._init_records(task)
        key = f"{attempt}:{role}"
        record = records["stages"].get(key)
        if record and record.get("status") == "completed":
            # Durable completion replays as pure state; the role (and its
            # external effects) is never repeated.
            update = dict(record.get("update") or {})
        elif record and record.get("status") == "running":
            raise UncertainInterrupt(
                f"{role} interrupted without durable completion")
        else:
            ws = self._workspace(task)
            await asyncio.to_thread(ws.mkdir, parents=True, exist_ok=True)
            task.workspace = str(ws)
            update: dict = {}
            run_id = state.get("run_id")
            if not run_id:
                run = Run(task_id=task_id, state=RunState.running,
                          started_at=now(), worker=self._owner)
                run_id = run.id
                update["run_id"], update["started_at"] = run.id, run.started_at
                records.setdefault("runs", {})[str(attempt)] = {
                    "id": run.id, "started_at": run.started_at}
            records["seq"] = records.get("seq", 0) + 1
            records["stages"][key] = {
                "role": role, "attempt": attempt,
                "generation": records["seq"], "run_id": run_id,
                "status": "running", "started_at": now(), "owner": self._owner}
            records["attempt"] = attempt
            records["phase"], records["status"] = role, "running"
            # Stage "running" and its Run must be durable before effects.
            runs = [run] if not state.get("run_id") else []
            await self._save_task(task, records=records, runs=runs)
            await self._set_state(task, {"planner": TaskState.leased,
                "executor": TaskState.executing,
                "reviewer": TaskState.reviewing}[role],
                f"{role} started", run_id)
            if role == "planner":
                text = self._planner_text(task)
            elif role == "executor":
                text = self._executor_text(task, state.get("plan") or {})
            else:
                text = self._reviewer_text(task,
                    (state.get("executor_result") or {}).get("output", ""),
                    [Artifact(**a) for a in state.get("evidence", [])])
            cancel = self._cancel_events.get(task_id) or asyncio.Event()
            result = await self._call_role(role, text=text, task=task, ws=ws,
                                           cancel_event=cancel, run_id=run_id)
            # A concurrent cancel/takeover must not be overwritten by a
            # late role result: re-check terminal state before committing.
            task = await self._live_task(task_id)
            waiting_node = str(result.get("waiting_node") or "").strip()
            if waiting_node:
                previous = task.state
                records["stages"].pop(key, None)
                records["phase"], records["status"] = "waiting_node", "waiting_node"
                records["waiting_node"] = waiting_node
                task.result = {
                    "accepted": False,
                    "waiting_node": waiting_node,
                    "action_id": str(result.get("action_id") or ""),
                    "output": str(result.get("output") or ""),
                }
                task.transition(TaskState.waiting_node)
                await self._save_task(task, release=True, records=records)
                await self._safe_emit(
                    EventKind.task_state,
                    {
                        "from": previous.value,
                        "to": TaskState.waiting_node.value,
                        "reason": f"waiting for edge node '{waiting_node}'",
                        "node_id": waiting_node,
                    },
                    task,
                    run_id,
                )
                raise TaskSuspended(task_id)
            update[f"{role}_result"] = result

            if role == "planner":
                update["plan"] = self._parse_plan(result["output"])
            if not result["ok"]:
                update["failure"] = {
                    "reason": f"{role} failed: {self._failure_text(result)}",
                    "run_state": "error"}
            record = records["stages"][key]
            record.update(status="completed", ended_at=now(), result=result,
                          usage=result.get("usage"), update=update)
            if role == "planner":
                record["plan"] = update["plan"]
            records["phase"], records["status"] = role, "completed"
            run = await self._run_projection(task, attempt, records=records)
            await self._save_task(task, records=records,
                                  runs=[run] if run else ())
        # Idempotent projections run on both the fresh and the replay path.
        # A concurrent cancel/takeover wins: never project a non-terminal
        # transition or a running Run onto a terminal task.
        task = await self._refresh(task_id)
        if task is None or task.state in TERMINAL_STATES:
            raise TaskAborted(task_id)
        if role == "planner":
            await self._set_state(task, TaskState.planned, "plan produced",
                                  state.get("run_id") or update.get("run_id"))
        await self._sync_run(task, attempt)
        return update

    async def planner_node(self, state: GraphState) -> dict:
        return await self._role_node(state, "planner")

    async def executor_node(self, state: GraphState) -> dict:
        return await self._role_node(state, "executor")

    async def verify_node(self, state: GraphState) -> dict:
        """Independent artifact validation: hash real files, reject stale ones."""
        task = await self._live_task(state["task_id"])
        executor_result = state.get("executor_result") or {}
        requested = list(dict.fromkeys(
            self._expected(task) +
            self._collect_requested(executor_result, state.get("plan") or {})))
        evidence = await self._validate_artifacts(
            task, requested, float(state.get("started_at") or 0.0)
        )
        task = await self._live_task(task.id)  # cancel during validation
        evidence_dicts = [asdict(a) for a in evidence]
        records = await self._load_records(task.id) or self._init_records(task)
        executor_record = records["stages"].get(f"{int(state.get('attempt', 0))}:executor")
        if executor_record is not None and executor_record.get("evidence") != evidence_dicts:
            executor_record["evidence"] = evidence_dicts
            await self._save_records(task.id, records)
        await self._safe_emit(EventKind.artifacts, {
            "artifacts": evidence_dicts,
            "hashes": {a["path"]: a["sha256"] for a in evidence_dicts
                       if a["exists"]}}, task, state.get("run_id"))
        update: dict = {"evidence": evidence_dicts,
                        "evidence_ok": all_present(evidence)}
        if not update["evidence_ok"]:
            update["failure"] = {
                "reason": "requested artifacts missing or not fresh: "
                          + ", ".join(a["path"] for a in evidence_dicts),
                "run_state": "done"}
        return update

    async def reviewer_node(self, state: GraphState) -> dict:
        task = await self._live_task(state["task_id"])
        update = await self._role_node(state, "reviewer")
        result = update.get("reviewer_result") or {}
        if not result.get("ok"):
            # Runtime failure keeps the run-state error semantics of a
            # failed role, not the "review finished and rejected" ones.
            update["verdict"] = parse_verdict("")
            update["review_accepted"] = False
        else:
            # The reviewer/runtime may have changed files. Acceptance
            # requires the exact independently recorded evidence to remain
            # available and unchanged.
            recorded = state.get("evidence") or []
            recheck = await self._validate_artifacts(
                task,
                [a["path"] for a in recorded],
                float(state.get("started_at") or 0.0),
            )
            verdict = parse_verdict(result.get("output", ""))
            same = [asdict(a) for a in recheck] == recorded
            accepted = verdict["verdict"] == "accept" and all_present(recheck) and same
            update["verdict"] = verdict
            update["review_accepted"] = accepted
            if not accepted:
                reason = (f"reviewer rejected: {verdict['reason']}"
                          if verdict["verdict"] != "accept"
                          else "requested artifacts missing or not fresh, or changed "
                               "during review: " + ", ".join(a["path"] for a in recheck))
                update["failure"] = {"reason": reason, "run_state": "done"}
        # Persist the verdict inside the stage record so replays route the
        # same way without re-invoking the reviewer.
        task = await self._refresh(state["task_id"])
        if task is not None and task.state not in TERMINAL_STATES:
            records = await self._load_records(task.id)
            if records is not None:
                record = records["stages"].get(f"{int(state.get('attempt', 0))}:reviewer")
                if record is not None:
                    record["update"] = update
                    await self._save_records(task.id, records)
        return update

    async def rework_node(self, state: GraphState) -> dict:
        task = await self._live_task(state["task_id"])
        attempt = int(state.get("attempt", 0))
        failures = attempt + 1
        failure = state.get("failure") or {
            "reason": "rework scheduled", "run_state": "error"}
        await self._sync_run(task, attempt, RunState(failure.get("run_state", "error")),
                             {"accepted": False, "error": failure["reason"]})
        task.attempts = failures
        task.result = {"accepted": False, "error": failure["reason"],
                       "output": "", "attempts": failures}
        # Keep the Worker's claim through rework; releasing here would let
        # another Worker claim the same graph before it has finished.
        await self._set_state(task, TaskState.rework, "rework scheduled")
        return {"attempt": failures, "run_id": "", "started_at": 0.0,
                "plan": {}, "planner_result": {}, "executor_result": {},
                "evidence": [], "evidence_ok": False, "reviewer_result": {},
                "verdict": {}, "review_accepted": False, "failure": {}}

    async def finish_node(self, state: GraphState) -> dict:
        task = await self._live_task(state["task_id"])
        records = await self._load_records(state["task_id"]) or {}
        mode = state.get("mode") or self._task_mode(task)
        execution = state.get("executor_result") or {}
        if mode == "direct" and execution.get("ok"):
            outcome = {"state": TaskState.accepted.value,
                       "reason": "completed in direct mode",
                       "run_state": RunState.done.value,
                       "result": {
                           "accepted": True,
                           "mode": "direct",
                           "output": str(execution.get("output", ""))[:_SUMMARY_CHARS],
                           "artifacts": list(execution.get("artifacts") or []),
                           "usage": self._usage(state),
                           "workspace": task.workspace,
                           "retention": records.get("retention", {})}}
        elif state.get("review_accepted"):
            verdict = state.get("verdict") or {}
            outcome = {"state": TaskState.accepted.value,
                       "reason": "verified: reviewer accepted, artifacts fresh",
                       "run_state": RunState.done.value,
                       "result": {
                           "accepted": True,
                           "mode": "verified",
                           "output": str(execution.get("output", ""))[:_SUMMARY_CHARS],
                           "verdict_reason": verdict.get("reason", ""),
                           "reviewer": verdict,
                           "artifacts": state.get("evidence", []),
                           "usage": self._usage(state),
                           "workspace": task.workspace,
                           "retention": records.get("retention", {})}}
        else:
            failure = state.get("failure") or {
                "reason": "task failed", "run_state": "error"}
            failures = int(state.get("attempt", 0)) + 1
            outcome = {"state": TaskState.failed.value,
                       "reason": str(failure.get("reason", "task failed")),
                       "run_state": failure.get("run_state", RunState.error.value),
                       "attempts": failures,
                       "result": {"accepted": False,
                                  "mode": mode,
                                  "error": str(failure.get("reason", "task failed")),
                                  "output": "", "attempts": failures}}
        return {"outcome": outcome}

    # ------------------------------------------------------------------
    # terminal projection (shared by finish / interrupt / recovery)
    # ------------------------------------------------------------------

    async def _project_outcome(self, task_id: str, outcome: dict) -> None:
        task = await self._refresh(task_id)
        if task is None or task.state in TERMINAL_STATES:
            return
        records = await self._load_records(task_id) or {}
        attempt = int(outcome.get("attempts", records.get("attempt", task.attempts)))
        result = dict(outcome.get("result") or {})
        result.setdefault("attempts", attempt)
        run = await self._run_projection(
            task, min(attempt, records.get("attempt", attempt)),
            RunState(outcome.get("run_state", "error")), result)
        task.attempts = max(task.attempts, attempt)
        await self._close_task(task, TaskState(outcome["state"]),
                               outcome.get("reason", ""), result,
                               RunState(outcome.get("run_state", "error")),
                               runs=[run] if run else ())

    async def _close_task(self, task: Task, target: TaskState, reason: str,
                          result: dict, run_state: RunState,
                          run_id: Optional[str] = None,
                          records: Optional[dict] = None,
                          runs: Iterable[Run] = ()) -> None:
        previous = task.state
        task.result = result
        task.transition(target)
        await self._save_task(task, release=True, records=records, runs=runs)
        if previous != target:
            await self._safe_emit(EventKind.task_state, {
                "from": previous.value, "to": target.value, "reason": reason,
                "event_key": f"{task.id}:terminal:{target.value}"}, task, run_id)
        if target == TaskState.takeover:
            await self._safe_emit(EventKind.takeover, {"reason": reason}, task)
        if target != TaskState.accepted:
            await self._safe_emit(EventKind.lifecycle, {
                "component": "dispatch", "action": "requested", "ok": False,
                "task_id": task.id, "state": target.value, "title": task.title,
                "origin": task.origin, "session_id": task.session_id,
                "summary": reason}, task, run_id)

    async def _interrupt(self, task_id: str, target: TaskState, reason: str) -> bool:
        # Startup classification exclusively holds the claim; a concurrent
        # user cancel must fence that classifier before writing a terminal row.
        claim = await self.storage.claim_task(task_id, f"interrupt-{uuid.uuid4().hex}")
        if claim is None or claim.state in TERMINAL_STATES:
            return False
        token = _current_claim.set(claim)
        cancel = self._cancel_events.get(task_id)
        try:
            task = claim
            records = await self._load_records(task_id) or self._init_records(task)
            attempt = int(records.get("attempt", task.attempts))
            run_id = (records.get("runs", {}).get(str(attempt)) or {}).get("id")
            for record in records["stages"].values():
                if record.get("status") == "running":
                    record.update(status="interrupted", ended_at=now(), error=reason)
            run = await self._run_projection(task, attempt, RunState.cancelled,
                                             {"accepted": False, "error": reason}, records)
            # Terminal Task, stage records, Run and claim release are committed
            # together; a late Worker write can no longer win after this point.
            await self._close_task(
                task, target, reason,
                {"accepted": False, "error": reason, "output": ""},
                RunState.cancelled, run_id,
                records=records, runs=[run] if run else ())
            return True
        except (ClaimLost, StorageClaimLost):
            return False
        finally:
            # Revocation has already fenced the Worker. Stop its runtime
            # even if storing the interrupted projection failed.
            if cancel is not None:
                cancel.set()
            _current_claim.reset(token)

    async def _uncertain(self, task_id: str, reason: str) -> None:
        task = await self._refresh(task_id)
        if task is None or task.state in TERMINAL_STATES:
            return
        records = await self._load_records(task_id) or self._init_records(task)
        attempt = int(records.get("attempt", task.attempts))
        run_id = (records.get("runs", {}).get(str(attempt)) or {}).get("id")
        for record in records["stages"].values():
            if record.get("status") == "running":
                record.update(status="interrupted", ended_at=now(), error=reason)
        run = await self._run_projection(task, attempt, RunState.error,
                                         {"accepted": False, "error": reason}, records)
        task.attempts = max(task.attempts, attempt)
        await self._close_task(
            task, TaskState.takeover,
            f"recovered: {reason}; external effects uncertain, inspect retained workspace",
            {"accepted": False, "error": reason, "output": "", "uncertain": True,
             "workspace": task.workspace, "retention": records.get("retention", {})},
            RunState.error, run_id, records=records,
            runs=[run] if run else ())

    # ------------------------------------------------------------------
    # startup recovery
    # ------------------------------------------------------------------

    async def wake_waiting_node(self, node_id: str) -> int:
        """Re-queue all tasks suspended in ``waiting_node`` for ``node_id``."""
        if not self._started or self._stopping:
            return 0
        suspended = await self.storage.list_tasks(states=[TaskState.waiting_node], limit=1000)
        woken = 0
        for item in suspended:
            target = str((item.result or {}).get("waiting_node") or (item.origin or {}).get("node_id") or "").strip()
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

    async def _recover(self) -> None:
        for task in await self.storage.list_tasks(
                states=list(TERMINAL_STATES), limit=2147483647):
            await self._catch_up_terminal_events(task)
        # Keep waiting_node tasks cleanly suspended across restarts; wake if node already online.
        for suspended in await self.storage.list_tasks(
                states=[TaskState.waiting_node], limit=2147483647):
            waiting_id = str((suspended.result or {}).get("waiting_node") or "").strip()
            if waiting_id and self.node_registry is not None and self.node_registry.is_online(waiting_id):
                await self.wake_waiting_node(waiting_id)
            else:
                claim = await self.storage.claim_task(
                    suspended.id, f"recovery-{self._instance[:8]}")
                if claim is not None and claim.state == TaskState.waiting_node:
                    token = _current_claim.set(claim)
                    try:
                        await self._save_task(claim, release=True)
                    finally:
                        _current_claim.reset(token)
        # Startup recovery owns all pre-existing non-terminal claims before
        # Workers start; each classification either closes or releases one.
        pending = await self.storage.list_tasks(
            states=[*FRESH_STATES, TaskState.rework, *ACTIVE_STATES,
                    TaskState.delivered], limit=2147483647)
        for old in reversed(pending):  # oldest first
            try:
                await self._recover_task(old)
            except asyncio.CancelledError:
                raise
            except (ClaimLost, StorageClaimLost):
                pass  # A concurrent cancel/takeover won.
            except Exception as exc:
                # An unclassified task stays quarantined by its recovery
                # claim, so Workers cannot replay it.
                await self._safe_publish(EventKind.error, {
                    "component": "orchestrator", "reason": repr(exc),
                    "task_id": old.id})

    async def _catch_up_terminal_events(self, task: Task) -> None:
        """A crash between the terminal task write and its events must not
        lose the terminal notification the app reacts to."""
        events = await self.storage.recent_events(limit=200, task_id=task.id)
        if not any(e.kind == EventKind.task_state
                   and e.payload.get("to") == task.state.value for e in events):
            await self._safe_emit(EventKind.task_state, {
                "from": task.state.value, "to": task.state.value,
                "reason": str((task.result or {}).get("error", "terminal")),
                "event_key": f"{task.id}:terminal:{task.state.value}"}, task)
        if task.state != TaskState.accepted and not any(
                e.kind == EventKind.lifecycle
                and e.payload.get("component") == "dispatch"
                and e.payload.get("action") == "requested" for e in events):
            await self._safe_emit(EventKind.lifecycle, {
                "component": "dispatch", "action": "requested", "ok": False,
                "task_id": task.id, "state": task.state.value, "title": task.title,
                "origin": task.origin, "session_id": task.session_id,
                "summary": str((task.result or {}).get("error", "terminal"))}, task)

    async def _recover_task(self, task: Task) -> None:
        if task.state in TERMINAL_STATES or self._stopping:
            return
        # Only this startup classifier may advance an existing claim.
        claim = await self.storage.claim_task(
            task.id, f"recovery-{self._instance[:8]}")
        if claim is None or claim.state in TERMINAL_STATES:
            return
        token = _current_claim.set(claim)
        try:
            await self._classify_task(claim)
        finally:
            _current_claim.reset(token)

    async def _classify_task(self, task: Task) -> None:
        records = await self._load_records(task.id)
        stages = (records or {}).get("stages", {})
        if any(s.get("status") in ("running", "interrupted") for s in stages.values()):
            # A role was in flight when the process died: its external
            # effects cannot be proven complete or absent.
            await self._uncertain(task.id, "interrupted role without durable completion")
            return
        snapshot = await self._graph.aget_state(
            {"configurable": {"thread_id": thread_id(task.id)}})
        if snapshot is not None and snapshot.values:
            outcome = snapshot.values.get("outcome")
            if outcome:
                await self._project_outcome(task.id, outcome)
                return
            if snapshot.next:
                await self._resume_after_recovery(task)
                return
            await self._uncertain(task.id, "workflow ended without a durable outcome")
            return
        if stages:
            # Stages ran but the workflow checkpoint is gone: execution
            # state is unprovable, never replay the roles.
            await self._uncertain(task.id, "started workflow missing its checkpoint")
            return
        legacy = await self.storage.kv_get(LEGACY_PREFIX + task.id)
        if legacy is not None:
            try:
                blob = json.loads(legacy)
            except ValueError:
                blob = None
            blob = blob if isinstance(blob, dict) else {}
            if blob.get("terminal"):
                await self._project_outcome(task.id, blob["terminal"])
                return
            started = (blob.get("status") == "running" or blob.get("stages")
                       or blob.get("phase") not in (None, "planner")
                       or task.state in ACTIVE_STATES)
            if started:
                await self._uncertain(task.id, "legacy interrupted run")
                return
        if task.state in FRESH_STATES:
            await self._resume_after_recovery(task)
            return
        await self._uncertain(task.id, "task started without workflow state")

    async def _resume_after_recovery(self, task: Task) -> None:
        if task.state not in FRESH_STATES:
            task.transition(TaskState.queued)
        # The release is the durable scheduling handoff to Workers.
        await self._save_task(task, release=True)

    # ------------------------------------------------------------------
    # role invocation and projections
    # ------------------------------------------------------------------

    async def _call_role(self, role: str, *, text: str, task: Task,
                         ws: Path, cancel_event: asyncio.Event,
                         run_id: Optional[str] = None) -> dict:
        if cancel_event.is_set():
            raise TaskAborted(task.id)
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

    async def _run_projection(self, task: Task, attempt: int,
                              run_state: RunState = RunState.running,
                              result: Optional[dict] = None,
                              records: Optional[dict] = None) -> Optional[Run]:
        if records is None:
            records = await self._load_records(task.id)
        if records is None:
            return None
        run_meta = (records.get("runs") or {}).get(str(attempt))
        if not run_meta:
            return None
        stages = sorted((s for s in records["stages"].values()
                         if s.get("attempt") == attempt),
                        key=lambda s: s.get("generation", 0))
        execution = next((s for s in stages if s.get("role") == "executor"), None)
        planner = next((s for s in stages if s.get("role") == "planner"), None)
        run_result = dict(result or {})
        run_result["stages"] = [self._public_stage(s) for s in stages]
        run_result["plan"] = planner.get("plan") if planner else None
        usage: dict = {}
        for stage in stages:
            self._merge_usage(usage, stage.get("usage"))
        return Run(
            id=run_meta["id"], task_id=task.id, state=run_state,
            started_at=run_meta.get("started_at"),
            ended_at=now() if run_state != RunState.running else None,
            result=run_result, token_usage=usage,
            artifacts=[Artifact(**a) for a in (execution or {}).get("evidence", [])],
            worker=stages[-1].get("owner", "") if stages else "")

    async def _sync_run(self, task: Task, attempt: int,
                        run_state: RunState = RunState.running,
                        result: Optional[dict] = None) -> None:
        run = await self._run_projection(task, attempt, run_state, result)
        if run is not None:
            await self._save_run(run)

    async def _set_state(self, task: Task, target: TaskState, reason: str = "",
                         run_id: Optional[str] = None) -> None:
        previous = task.state
        if previous == target:
            return
        task.transition(target)
        await self._save_task(task)
        await self._safe_emit(EventKind.task_state,
            {"from": previous.value, "to": target.value, "reason": reason},
            task, run_id)

    async def _emit(self, kind: EventKind, payload: dict, task: Optional[Task] = None,
                    run_id: Optional[str] = None) -> None:
        event = Event(kind=kind, payload=payload, task_id=task.id if task else None,
                      run_id=run_id, session_id=task.session_id if task else None)
        await self.storage.append_event(event)
        await self.bus.publish(event)

    async def _safe_emit(self, kind: EventKind, payload: dict,
                         task: Optional[Task] = None,
                         run_id: Optional[str] = None) -> None:
        """Event emission must not kill a durably-completed stage; the
        restart catch-up and the app's delivery poller close the gap."""
        try:
            await self._emit(kind, payload, task, run_id)
        except Exception:
            await self._safe_publish(kind, payload)

    async def _safe_publish(self, kind: EventKind, payload: dict) -> None:
        try:
            await self.bus.publish(Event(kind=kind, payload=payload))
        except Exception:
            pass

    # ------------------------------------------------------------------
    # prompts / parsing (unchanged contracts)
    # ------------------------------------------------------------------

    @staticmethod
    def _usage(state: GraphState) -> dict:
        usage: dict = {}
        for key in ("planner_result", "executor_result", "reviewer_result"):
            Orchestrator._merge_usage(usage, (state.get(key) or {}).get("usage"))
        return usage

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
        steps = plan.get("steps") if isinstance(plan, dict) else None
        if not steps:
            return (
                "Complete the goal directly in the given workspace and report your concrete results.\n\n"
                f"GOAL:\n{task.goal}\n\nACCEPTANCE CRITERIA:\n{acc}"
            )
        return ("You are the executor. Complete the goal in the given workspace.\n\n"
                f"GOAL:\n{task.goal}\n\nACCEPTANCE CRITERIA:\n{acc}\n\n"
                f"PLAN:\n{json.dumps(steps, ensure_ascii=False)}\n\n"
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
