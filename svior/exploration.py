"""Opt-in local exploration: propose -> explicit approval -> verified task.

All money-bearing intentions live in one CAS-protected KV document. An async
process lock reduces contention; SQLite CAS is the multi-process authority.
Injected model runners MUST enforce the supplied total token_budget (input,
output, retries and all turns), and the app enforces the tool charter.
"""
from __future__ import annotations

import asyncio
import copy
import json
import math
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Awaitable, Callable

from .config import SviorConfig
from .types import Event, EventKind

_KEY = "exploration:v1"
_ID = re.compile(r"explore-[a-f0-9]{32}\Z")
_SAFE_TOOLS = frozenset({"read", "glob", "grep", "write", "edit"})
_TERMINAL = frozenset({"accepted", "failed", "cancelled", "takeover", "rejected"})
_ACTIVE = frozenset({"proposing", "pending", "dispatching", "running"})
Runner = Callable[..., Awaitable[dict]]


def _day() -> str:
    return datetime.fromtimestamp(time.time(), timezone.utc).date().isoformat()


def _usage_tokens(usage: Any) -> int | None:
    if not isinstance(usage, dict):
        return None
    def number(value):
        return (isinstance(value, (int, float)) and not isinstance(value, bool)
                and math.isfinite(value) and value >= 0)
    if number(usage.get("total_tokens")):
        accounted = usage.get("budget_tokens", 0)
        return math.ceil(max(usage["total_tokens"], accounted if number(accounted) else 0))
    keys = ("input_tokens", "output_tokens", "prompt_tokens", "completion_tokens")
    if not any(k in usage for k in keys):
        return None
    if any(not number(usage[k]) for k in keys if k in usage):
        return None
    # Accept either common naming scheme, never count aliases twice.
    return math.ceil(max(usage.get("input_tokens", 0), usage.get("prompt_tokens", 0))
                     + max(usage.get("output_tokens", 0), usage.get("completion_tokens", 0))
                     + sum(usage.get(k, 0) for k in (
                         "cache_creation_input_tokens", "cache_read_input_tokens")
                         if number(usage.get(k))))


def _validate(output: Any) -> dict:
    if not isinstance(output, str) or len(output) > 40000:
        raise ValueError("proposal must be a JSON object under 40000 characters")
    data = json.loads(output)
    required = {"question", "hypothesis", "experiment", "acceptance", "expected_artifacts"}
    if not isinstance(data, dict) or set(data) != required:
        raise ValueError("proposal fields must be question, hypothesis, experiment, acceptance, expected_artifacts")
    for key in ("question", "hypothesis", "experiment"):
        if not isinstance(data[key], str) or not data[key].strip() or len(data[key]) > 8000:
            raise ValueError(f"invalid {key}")
        data[key] = data[key].strip()
    for key in ("acceptance", "expected_artifacts"):
        values = data[key]
        if (not isinstance(values, list) or not 1 <= len(values) <= 20
                or any(not isinstance(v, str) or not v.strip() or len(v) > 2000 for v in values)):
            raise ValueError(f"invalid {key}")
        data[key] = [v.strip() for v in values]
    for artifact in data["expected_artifacts"]:
        posix, windows = PurePosixPath(artifact), PureWindowsPath(artifact)
        if (posix.is_absolute() or windows.is_absolute() or windows.drive
                or "\\" in artifact or ":" in artifact or "\x00" in artifact
                or any(p in ("..", ".") for p in artifact.split("/"))
                or any(not p for p in artifact.split("/"))):
            raise ValueError("artifact paths must stay inside the task workspace")
    return data


class ExplorationManager:
    def __init__(self, config: SviorConfig, storage, bus, orchestrator,
                 planner: Runner | None = None):
        self.config = config
        self.storage = storage
        self.bus = bus
        self.orchestrator = orchestrator
        self.planner = planner
        self._lock = asyncio.Lock()
        self._scheduler: asyncio.Task | None = None
        self._settings_changed = asyncio.Event()
        self._watchers: dict[str, asyncio.Task] = {}
        self._calls: set[asyncio.Task] = set()
        self._operations: set[asyncio.Task] = set()
        self._dispatches: set[asyncio.Task] = set()
        self._cancels: dict[asyncio.Task, asyncio.Event] = {}
        self._stopping = False

    @property
    def settings(self):
        return self.config.exploration

    @property
    def allowed_tools(self) -> list[str]:
        return [v for v in self.settings.allowed_tools if v in _SAFE_TOOLS]

    def _enabled(self) -> bool:
        return self.settings.enabled is True and bool(self.settings.goal.strip())

    async def _load(self) -> dict:
        raw = await self.storage.kv_get(_KEY)
        if raw is None:
            return {"version": 1, "proposals": [], "days": {}, "next_due": 0,
                    "paused_reason": "", "revision": 0}
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get("version") != 1:
            raise ValueError("invalid persisted exploration state")
        return data

    async def _mutate(self, change):
        async with self._lock:
            for _ in range(100):
                raw = await self.storage.kv_get(_KEY)
                state = (json.loads(raw) if raw is not None else {
                    "version": 1, "proposals": [], "days": {}, "next_due": 0,
                    "paused_reason": "", "revision": 0})
                if not isinstance(state, dict) or state.get("version") != 1:
                    raise ValueError("invalid persisted exploration state")
                result = change(state)
                state["revision"] += 1
                # Keep ledgers referenced by active reservations plus recent days.
                referenced = {p["day"] for p in state["proposals"] if p["status"] in _ACTIVE}
                keep = set(sorted(state["days"])[-7:]) | referenced
                state["days"] = {d: v for d, v in state["days"].items() if d in keep}
                new = json.dumps(state, ensure_ascii=False, sort_keys=True)
                if await self.storage.kv_compare_set(_KEY, raw, new):
                    return copy.deepcopy(result)
                await asyncio.sleep(0)
            raise RuntimeError("exploration state contention; retry later")

    @staticmethod
    def _find(state, proposal_id):
        return next((p for p in state["proposals"] if p["id"] == proposal_id), None)

    @staticmethod
    def _ledger(state, day):
        return state["days"].setdefault(day, {"task_count": 0, "tokens_used": 0,
                                             "tokens_reserved": 0})

    def _reserve(self, state, p, *, transfer=False):
        today = _day()
        ledger = self._ledger(state, today)
        max_tasks = max(0, int(self.settings.max_tasks_per_day))
        available = max(0, int(self.settings.max_tokens_per_day)
                        - ledger["tokens_used"] - ledger["tokens_reserved"])
        slots = max_tasks - ledger["task_count"]
        if slots <= 0 or available <= 0:
            raise ValueError("daily exploration budget exhausted")
        amount = available // slots
        if transfer:
            amount = min(p["remaining_tokens"], amount)
        if amount <= 0:
            raise ValueError("daily exploration token budget exhausted")
        if transfer:
            self._ledger(state, p["day"])["tokens_reserved"] -= p["remaining_tokens"]
        ledger["task_count"] += 1
        ledger["tokens_reserved"] += amount
        p.update(day=today, remaining_tokens=amount)

    @staticmethod
    def _close(state, p, status, error=""):
        if p.get("call"):
            call = p.pop("call")
            p["closed_call"] = call  # a late result may replace the conservative charge
            ledger = ExplorationManager._ledger(state, call["day"])
            ledger["tokens_reserved"] -= call["tokens"]
            ledger["tokens_used"] += call["tokens"]  # unknown outcome: full charge
            p["tokens_used"] += call["tokens"]
        ledger = ExplorationManager._ledger(state, p["day"])
        ledger["tokens_reserved"] -= p["remaining_tokens"]
        p.update(remaining_tokens=0, status=status, error=error,
                 updated_at=time.time())

    async def start(self) -> None:
        self._stopping = False
        await self._reconcile()
        self.settings_changed()

    def settings_changed(self) -> None:
        self._settings_changed.set()
        if self._enabled() and not self._stopping and (not self._scheduler or self._scheduler.done()):
            self._scheduler = asyncio.create_task(self._schedule(), name="exploration-scheduler")

    async def stop(self) -> None:
        self._stopping = True
        if self._scheduler:
            self._scheduler.cancel()
        for watcher in tuple(self._watchers.values()):
            watcher.cancel()
        for event in tuple(self._cancels.values()):
            event.set()
        for task in tuple(self._calls | self._dispatches | self._operations):
            task.cancel()
        waiting = list(self._calls | self._dispatches | self._operations) + list(self._watchers.values())
        if self._scheduler:
            waiting.append(self._scheduler)
        await asyncio.gather(*waiting, return_exceptions=True)
        self._watchers.clear()
        self._scheduler = None
        state = await self._load()
        for p in state["proposals"]:
            if p["status"] in ("running", "dispatching") and p.get("task_id"):
                await self.orchestrator.cancel(p["task_id"])
                await self._finish(p["id"], "cancelled", "exploration stopped")

    async def _schedule(self):
        try:
            while self._enabled() and not self._stopping:
                self._settings_changed.clear()
                state = await self._load()
                if not self._enabled():
                    return
                if state["paused_reason"]:
                    # Wait for a settings change or the operator's manual retry.
                    delay = 60.0
                else:
                    delay = max(0, state["next_due"] - time.time())
                if delay:
                    try:
                        await asyncio.wait_for(self._settings_changed.wait(), min(delay, 60))
                    except TimeoutError:
                        pass
                    continue
                await self._reconcile()
                await self.propose_now(_scheduled=True)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._mutate(lambda s: s.update(paused_reason=f"scheduler failed: {exc}"))

    async def propose_now(self, *, _scheduled=False) -> dict:
        operation = asyncio.current_task()
        self._operations.add(operation)
        try:
            return await self._propose(_scheduled=_scheduled)
        finally:
            self._operations.discard(operation)

    async def _propose(self, *, _scheduled=False) -> dict:
        if not self._enabled() or self._stopping:
            return {"ok": False, "error": "exploration requires explicit local opt-in and a goal"}
        if self.planner is None:
            await self._mutate(lambda s: s.update(paused_reason="planner unavailable"))
            return {"ok": False, "error": "planner unavailable"}
        proposal_id = "explore-" + uuid.uuid4().hex
        def reserve(state):
            if _scheduled and state["next_due"] > time.time():
                return None
            state["next_due"] = time.time() + max(1.0, self.settings.interval_seconds)
            # Pending proposals count toward the bounded history: never evict active work.
            if len(state["proposals"]) >= 50:
                old = next((p for p in state["proposals"]
                            if p["status"] in _TERMINAL and not p.get("closed_call")), None)
                if old is None:
                    return {"error": "proposal history full; review existing proposals"}
                state["proposals"].remove(old)
            p = {"id": proposal_id, "status": "proposing", "created_at": time.time(),
                 "updated_at": time.time(), "task_id": "", "tokens_used": 0,
                 "remaining_tokens": 0, "day": _day(), "error": "",
                 "deadline": time.time() + max(0.001, self.settings.max_task_seconds),
                 "charter": self.settings.goal, "proposal": None}
            try:
                self._reserve(state, p)
            except ValueError as exc:
                return {"error": str(exc)}
            state["paused_reason"] = ""
            state["proposals"].append(p)
            return p
        p = await self._mutate(reserve)
        if p is None:
            return {"ok": False, "error": "not due"}
        if "error" in p and "id" not in p:
            return {"ok": False, **p}
        cancel = asyncio.Event()
        workspace = Path(self.config.data_dir).resolve() / "exploration" / proposal_id
        try:
            await asyncio.to_thread(workspace.mkdir, parents=True, exist_ok=True)
            result = await self._invoke(
                self.planner, p["id"], planning=True, text=self._prompt(p["charter"]),
                session_id=f"explore:{proposal_id}", task_id=proposal_id,
                workspace=str(workspace), cancel_event=cancel, role="exploration")
            if not result.get("ok"):
                raise ValueError(result.get("error") or result.get("output") or "proposal planner failed")
            proposal = _validate(result.get("output"))
            def pending(state):
                item = self._find(state, proposal_id)
                if item["status"] != "proposing":
                    return {"ok": False, "error": item["error"] or "proposal interrupted"}
                item.update(proposal=proposal, status="pending", updated_at=time.time(), deadline=0)
                return {"ok": True, "proposal": item}
            response = await self._mutate(pending)
        except asyncio.CancelledError:
            await self._finish(proposal_id, "cancelled", "proposal cancelled")
            raise
        except Exception as exc:
            error = str(exc)[:1000]
            await self._finish(proposal_id, "failed", error)
            if any(word in error.lower() for word in ("credential", "api key", "api_key", "unauthorized", "authentication", "401", "403")):
                await self._mutate(lambda s: s.update(paused_reason="planner credentials unavailable; retry locally after configuring"))
            response = {"ok": False, "error": error, "proposal_id": proposal_id}
        await self._emit("proposal", proposal_id)
        return response

    @staticmethod
    def _prompt(goal):
        return (
            "Choose one useful, bounded local research question within the user's exploration charter. "
            "State a testable hypothesis, a file-only experiment, concrete acceptance criteria and "
            "relative artifact paths. A human must approve before execution. Do not execute commands, "
            "write files, contact people, publish, or request shell/network tools. "
            "Return ONLY JSON with exactly question (string), hypothesis (string), experiment (string), "
            "acceptance (nonempty string list), expected_artifacts (nonempty relative path list).\n"
            f"USER CHARTER:\n{goal}"
        )

    async def approve(self, proposal_id: str) -> dict:
        if not isinstance(proposal_id, str) or not _ID.fullmatch(proposal_id):
            return {"ok": False, "error": "invalid proposal id"}
        if not self._enabled() or self._stopping:
            return {"ok": False, "error": "exploration disabled"}
        def claim(state):
            p = self._find(state, proposal_id)
            if p is None:
                return {"error": "proposal not found"}
            if p["status"] != "pending":
                return {"existing": p}
            if p["charter"] != self.settings.goal:
                return {"error": "charter changed; generate a new proposal"}
            try:
                if p["day"] != _day():
                    self._reserve(state, p, transfer=True)
                if p["remaining_tokens"] <= 0:
                    raise ValueError("proposal token budget exhausted")
            except ValueError as exc:
                return {"error": str(exc)}
            p.update(status="dispatching", updated_at=time.time(),
                     deadline=time.time() + max(0.001, self.settings.max_task_seconds))
            return {"claimed": p}
        result = await self._mutate(claim)
        if "error" in result:
            return {"ok": False, **result}
        if "existing" in result:
            p = result["existing"]
            return {"ok": p["status"] in ("running", "accepted", "dispatching"),
                    "proposal": p, "task_id": p.get("task_id", ""), "idempotent": True}
        p = result["claimed"]
        self._watch(p)
        proposal = p["proposal"]
        artifacts = proposal["expected_artifacts"]
        goal = (
            f"EXPLORATION QUESTION: {proposal['question']}\n"
            f"HYPOTHESIS: {proposal['hypothesis']}\n"
            f"APPROVED EXPERIMENT: {proposal['experiment']}\n"
            f"EXPECTED ARTIFACTS: {json.dumps(artifacts, ensure_ascii=False)}\n"
            "Test the hypothesis using only the permitted local file tools. "
            "Produce every expected artifact in this task's workspace and a reviewable conclusion "
            "supported by evidence, including negative results. No shell, external communications, or publication."
        )
        acceptance = list(proposal["acceptance"]) + [f"Artifact exists with evidence: {a}" for a in artifacts]
        dispatch = asyncio.current_task()
        self._dispatches.add(dispatch)
        try:
            task = await self.orchestrator.submit(
                goal=goal, title=proposal["question"][:80], acceptance=acceptance,
                origin={"channel": "local", "chat_id": "desktop", "sender_id": "local-user",
                        "exploration_id": proposal_id, "expected_artifacts": list(artifacts)},
                session_id=f"explore:{proposal_id}")
            def bind(state):
                item = self._find(state, proposal_id)
                item["task_id"] = task.id
                if item["status"] == "dispatching":
                    item["status"] = "running"
                item["updated_at"] = time.time()
                return item
            item = await self._mutate(bind)
            await self._reconcile()
            await self._emit("approved", proposal_id)
            fresh = self._find(await self._load(), proposal_id)
            return {"ok": fresh["status"] not in ("failed", "cancelled"),
                    "proposal": fresh, "task_id": task.id}
        except asyncio.CancelledError:
            await self._recover_dispatch(proposal_id, cancel=True)
            await self._finish(proposal_id, "cancelled", "dispatch interrupted")
            raise
        except Exception as exc:
            await self._recover_dispatch(proposal_id, cancel=True)
            await self._finish(proposal_id, "failed", f"dispatch failed: {exc}")
            return {"ok": False, "error": str(exc), "proposal_id": proposal_id}
        finally:
            self._dispatches.discard(dispatch)

    async def _recover_dispatch(self, proposal_id, *, cancel=False):
        tasks = await self.storage.list_tasks(limit=1000)
        task = next((t for t in tasks if t.origin.get("exploration_id") == proposal_id), None)
        if task:
            await self._resolve(task.id)
            if cancel:
                await self._cancel_task(task.id)
        return task

    async def reject(self, proposal_id: str) -> bool:
        if not isinstance(proposal_id, str) or not _ID.fullmatch(proposal_id):
            return False
        def reject(state):
            p = self._find(state, proposal_id)
            if p is None or p["status"] != "pending":
                return False
            self._close(state, p, "rejected")
            return True
        return await self._mutate(reject)

    async def _resolve(self, task_id: str) -> str | None:
        state = await self._load()
        p = next((p for p in state["proposals"] if p.get("task_id") == task_id), None)
        if p:
            return p["id"]
        # submit persists and queues before returning; a worker can enter here first.
        task = await self.storage.get_task(task_id)
        proposal_id = task.origin.get("exploration_id") if task else None
        if not isinstance(proposal_id, str) or not _ID.fullmatch(proposal_id):
            return None
        def bind(s):
            item = self._find(s, proposal_id)
            if (item is None or item["status"] not in ("dispatching", "running")
                    or item.get("task_id") not in ("", task_id)):
                return None
            item["task_id"] = task_id
            item["status"] = "running"
            return item["id"]
        return await self._mutate(bind)

    async def token_budget_for_task(self, task_id: str) -> int:
        proposal_id = await self._resolve(task_id)
        if proposal_id is None:
            return 0
        p = self._find(await self._load(), proposal_id)
        if p["status"] != "running" or p["deadline"] <= time.time() or p.get("call"):
            return 0
        return p["remaining_tokens"]

    async def record_usage(self, task_id: str, usage: Any) -> None:
        """Record a direct integration's usage; execute() does this automatically.

        Callers must not record a second time after execute(). Unknown usage
        consumes the full remaining reservation, rather than implying zero.
        """
        proposal_id = await self._resolve(task_id)
        if proposal_id is None:
            return
        def record(state):
            p = self._find(state, proposal_id)
            if p.get("call"):
                raise ValueError("execute() owns this in-flight usage reservation")
            tokens = _usage_tokens(usage)
            tokens = p["remaining_tokens"] if tokens is None else tokens
            reserved = min(tokens, p["remaining_tokens"])
            p["remaining_tokens"] -= reserved
            p["tokens_used"] += tokens
            ledger = self._ledger(state, p["day"])
            ledger["tokens_reserved"] -= reserved
            ledger["tokens_used"] += tokens
        await self._mutate(record)

    async def execute(self, execute_callable: Runner, **kwargs) -> dict:
        """Enforce a single persisted wall deadline and token pool across roles."""
        proposal_id = await self._resolve(kwargs.get("task_id", ""))
        if proposal_id is None:
            return {"ok": False, "error": "unreserved exploration task", "output": "", "usage": {}}
        return await self._invoke(execute_callable, proposal_id, **kwargs)

    async def _invoke(self, runner, proposal_id, *, planning=False, **kwargs):
        call_id = uuid.uuid4().hex
        def claim(state):
            p = self._find(state, proposal_id)
            expected = ("proposing",) if planning else ("dispatching", "running")
            if p is None or p["status"] not in expected or p.get("call"):
                return {"error": "exploration call unavailable or already in flight"}
            if not self._enabled() or self._stopping or p["deadline"] <= time.time():
                return {"error": "exploration disabled, stopped, or deadline exceeded"}
            if p["day"] != _day():
                try:
                    self._reserve(state, p, transfer=True)
                except ValueError as exc:
                    return {"error": str(exc)}
            remaining = p["remaining_tokens"]
            # Preserve shares for execution and review; unused tokens return to pool.
            if planning:
                amount = min(2048, max(1, remaining // 4))
            elif kwargs.get("role") == "planner":
                amount = max(1, remaining // 4)
            elif kwargs.get("role") == "executor":
                amount = max(1, remaining * 2 // 3)
            else:
                amount = remaining
            if remaining <= 0:
                return {"error": "exploration token budget exhausted"}
            p["remaining_tokens"] -= amount
            p["call"] = {"id": call_id, "tokens": amount, "day": p["day"]}
            return {"tokens": amount, "timeout": p["deadline"] - time.time()}
        allocation = await self._mutate(claim)
        cancel = kwargs.get("cancel_event") or asyncio.Event()
        if "error" in allocation:
            if not planning:
                cancel.set()
                await self._cancel_task(kwargs.get("task_id"))
            return {"ok": False, "error": allocation["error"], "output": "", "usage": {}}
        current = asyncio.current_task()
        self._calls.add(current)
        self._cancels[current] = cancel
        result = None
        invoke_task = cancel_task = None
        try:
            if cancel.is_set():
                return {"ok": False, "error": "exploration cancelled", "cancelled": True, "usage": {}}
            kwargs["token_budget"] = allocation["tokens"]
            invoke_task = asyncio.create_task(runner(**kwargs))
            cancel_task = asyncio.create_task(cancel.wait())
            done, _ = await asyncio.wait({invoke_task, cancel_task},
                                        timeout=max(0.001, allocation["timeout"]),
                                        return_when=asyncio.FIRST_COMPLETED)
            if cancel_task in done or invoke_task not in done:
                cancel.set()
                if not planning:
                    await self._cancel_task(kwargs.get("task_id"))
                result = {"ok": False, "error": "exploration cancelled or wall deadline exceeded",
                          "timeout": cancel_task not in done, "cancelled": True, "usage": {}}
            else:
                result = invoke_task.result()
                if not isinstance(result, dict):
                    result = {"ok": False, "error": "invalid runner result", "usage": {}}
                actual = _usage_tokens(result.get("usage"))
                if actual is not None and actual > allocation["tokens"]:
                    result = {**result, "ok": False, "error": "runner exceeded allocated token budget"}
                    cancel.set()
                    if not planning:
                        await self._cancel_task(kwargs.get("task_id"))
            return result
        except asyncio.CancelledError:
            cancel.set()
            raise
        except Exception as exc:
            result = {"ok": False, "error": str(exc)[:1000], "output": "", "usage": {}}
            return result
        finally:
            for t in (invoke_task, cancel_task):
                if t is not None and not t.done():
                    t.cancel()
            await asyncio.gather(*(t for t in (invoke_task, cancel_task) if t), return_exceptions=True)
            try:
                await self._settle(proposal_id, call_id, result)
            finally:
                self._calls.discard(current)
                self._cancels.pop(current, None)

    async def _settle(self, proposal_id, call_id, result):
        def settle(state):
            p = self._find(state, proposal_id)
            call = p.get("call") if p else None
            closed = False
            if not call and p:
                call = p.get("closed_call")
                closed = True
            if not call or call["id"] != call_id:
                return
            p.pop("closed_call" if closed else "call")
            tokens = _usage_tokens(result.get("usage")) if result else None
            tokens = call["tokens"] if tokens is None else tokens
            ledger = self._ledger(state, call["day"])
            if closed:
                # Terminal events can race the finally block. Correct the full
                # provisional charge without resurrecting released reservations.
                ledger["tokens_used"] += tokens - call["tokens"]
                p["tokens_used"] += tokens - call["tokens"]
            else:
                ledger["tokens_reserved"] -= tokens
                ledger["tokens_used"] += tokens
                p["tokens_used"] += tokens
                p["remaining_tokens"] += call["tokens"] - tokens
                if p["remaining_tokens"] < 0:
                    ledger["tokens_reserved"] -= p["remaining_tokens"]
                    p["remaining_tokens"] = 0
            if tokens > call["tokens"]:
                state["paused_reason"] = "runner exceeded allocated token budget"
        await self._mutate(settle)

    async def _cancel_task(self, task_id):
        if task_id:
            await self.orchestrator.cancel(task_id)

    def _watch(self, proposal):
        proposal_id = proposal["id"]
        if self._stopping or proposal_id in self._watchers:
            return
        watcher = asyncio.create_task(self._deadline_watch(proposal_id),
                                      name=f"exploration-deadline-{proposal_id}")
        self._watchers[proposal_id] = watcher
        def discard(completed):
            if self._watchers.get(proposal_id) is completed:
                self._watchers.pop(proposal_id, None)
        watcher.add_done_callback(discard)

    async def _deadline_watch(self, proposal_id):
        try:
            while not self._stopping:
                p = self._find(await self._load(), proposal_id)
                if not p or p["status"] in _TERMINAL or p["status"] == "pending":
                    return
                remaining = p["deadline"] - time.time()
                if remaining <= 0:
                    if p.get("task_id"):
                        await self._cancel_task(p["task_id"])
                    await self._finish(proposal_id, "failed", "exploration wall deadline exceeded")
                    return
                await asyncio.sleep(min(remaining, 60))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._mutate(lambda s: s.update(paused_reason=f"deadline watcher failed: {exc}"))

    async def _finish(self, proposal_id, status, error=""):
        watcher = self._watchers.get(proposal_id)
        if watcher and watcher is not asyncio.current_task():
            watcher.cancel()
        def finish(state):
            p = self._find(state, proposal_id)
            if p and p["status"] not in _TERMINAL:
                self._close(state, p, status, error)
        await self._mutate(finish)

    async def on_task_event(self, event: Event) -> None:
        if event.kind != EventKind.task_state or not event.task_id:
            return
        status = event.payload.get("to")
        if status not in _TERMINAL:
            return
        proposal_id = await self._resolve(event.task_id)
        if proposal_id:
            # The persisted task is authoritative; an event alone cannot fabricate acceptance.
            task = await self.storage.get_task(event.task_id)
            if task and task.state.value in _TERMINAL:
                await self._finish(proposal_id, task.state.value,
                                   str(task.result.get("error", ""))[:1000])

    async def _reconcile(self):
        state = await self._load()
        for p in state["proposals"]:
            if p["status"] not in _ACTIVE or p["status"] == "pending":
                continue
            task = await self.storage.get_task(p["task_id"]) if p.get("task_id") else None
            if task is None and p["status"] == "dispatching":
                tasks = await self.storage.list_tasks(limit=1000)
                task = next((t for t in tasks if t.origin.get("exploration_id") == p["id"]), None)
                if task:
                    await self._resolve(task.id)
            if task and task.state.value in _TERMINAL:
                await self._finish(p["id"], task.state.value, str(task.result.get("error", ""))[:1000])
            elif p["deadline"] <= time.time():
                if task:
                    await self._cancel_task(task.id)
                await self._finish(p["id"], "failed", "exploration interrupted or wall deadline exceeded")
            else:
                self._watch(p)

    async def snapshot(self) -> dict:
        await self._reconcile()
        state = await self._load()
        ledger = self._ledger(state, _day())
        return {"enabled": self.settings.enabled is True, "goal": self.settings.goal,
                "running": bool(self._scheduler and not self._scheduler.done()),
                "paused_reason": state["paused_reason"], "next_due": state["next_due"],
                "approval_required": True, "allowed_tools": self.allowed_tools,
                "budget": {"day": _day(), **ledger,
                           "max_tasks_per_day": self.settings.max_tasks_per_day,
                           "max_tokens_per_day": self.settings.max_tokens_per_day,
                           "tokens_available": max(0, self.settings.max_tokens_per_day
                                                   - ledger["tokens_used"] - ledger["tokens_reserved"])},
                "proposals": list(reversed(state["proposals"][-50:]))}

    async def _emit(self, action, proposal_id):
        event = Event(EventKind.lifecycle, {"component": "exploration", "action": action,
                                           "proposal_id": proposal_id})
        await self.storage.append_event(event)
        await self.bus.publish(event)
