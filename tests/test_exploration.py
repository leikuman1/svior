"""Exploration safety contracts with fake model/orchestration and real SQLite."""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import pytest

from svior.bus import EventBus
from svior.config import SviorConfig
from svior.exploration import ExplorationManager, _KEY
from svior.storage import Storage
from svior.types import Event, EventKind, Task, TaskState


PROPOSAL = {"question": "Does a shorter resident context retain the key facts?",
            "hypothesis": "A compact fact list preserves the required answers.",
            "experiment": "Compare two local text fixtures and record evidence.",
            "acceptance": ["Report each fixture and the observed differences."],
            "expected_artifacts": ["out/evidence.json", "out/conclusion.txt"]}


class Planner:
    def __init__(self, output=None, usage=None, ok=True):
        self.output = json.dumps(PROPOSAL) if output is None else output
        self.usage = {"input_tokens": 10, "output_tokens": 10} if usage is None else usage
        self.ok = ok
        self.calls = []

    async def __call__(self, **kwargs):
        self.calls.append(kwargs)
        return {"ok": self.ok, "output": self.output, "usage": self.usage}


class Orch:
    def __init__(self, storage, root):
        self.storage = storage
        self.root = root
        self.calls = []
        self.cancelled = []
        self.hook = None

    async def submit(self, **kwargs):
        self.calls.append(kwargs)
        task = Task(**kwargs, state=TaskState.queued)
        task.workspace = str(self.root / task.id)
        Path(task.workspace).mkdir(parents=True)
        await self.storage.upsert_task(task)
        if self.hook:
            await self.hook(task)
        return task

    async def cancel(self, task_id):
        self.cancelled.append(task_id)
        task = await self.storage.get_task(task_id)
        if task and task.state not in (TaskState.accepted, TaskState.failed,
                                       TaskState.cancelled, TaskState.takeover):
            task.state = TaskState.cancelled
            await self.storage.upsert_task(task)
        return bool(task)


@pytest.fixture
async def env(tmp_path):
    storage = Storage(tmp_path / "explore.db")
    await storage.init()
    bus = EventBus()
    cfg = SviorConfig(data_dir=str(tmp_path))
    cfg.exploration.enabled = True
    cfg.exploration.goal = "Investigate compact local context fixtures"
    planner = Planner()
    orch = Orch(storage, tmp_path / "workspaces")
    manager = ExplorationManager(cfg, storage, bus, orch, planner)
    yield manager, cfg, storage, planner, orch
    await manager.stop()
    await bus.close()
    await storage.close()


async def proposed(manager):
    response = await manager.propose_now()
    assert response["ok"], response
    return response["proposal"]["id"]


async def approved(manager):
    response = await manager.approve(await proposed(manager))
    assert response["ok"], response
    return response["task_id"]


async def test_disabled_never_starts_or_calls_model(env):
    manager, cfg, _, planner, orch = env
    cfg.exploration.enabled = False
    await manager.start()
    assert not (await manager.snapshot())["running"]
    assert not (await manager.propose_now())["ok"]
    assert not planner.calls and not orch.calls


async def test_proposal_persists_before_network_and_requires_approval(env):
    manager, _, storage, planner, orch = env
    original = planner.__call__

    async def check(**kwargs):
        state = json.loads(await storage.kv_get(_KEY))
        p = state["proposals"][0]
        assert p["status"] == "proposing"
        assert p["call"]["tokens"] == kwargs["token_budget"]
        assert state["days"][p["day"]]["tokens_reserved"] > 0
        return await original(**kwargs)

    manager.planner = check
    proposal_id = await proposed(manager)
    snapshot = await manager.snapshot()
    assert snapshot["proposals"][0]["id"] == proposal_id
    assert snapshot["proposals"][0]["status"] == "pending"
    assert snapshot["approval_required"]
    assert snapshot["budget"]["task_count"] == 1
    assert snapshot["budget"]["tokens_used"] == 20
    assert not orch.calls
    assert planner.calls[0]["role"] == "exploration"


async def test_approval_contract_and_repeated_approval(env):
    manager, _, _, _, orch = env
    proposal_id = await proposed(manager)
    first, second = await asyncio.gather(manager.approve(proposal_id), manager.approve(proposal_id))
    assert first["ok"] and second["ok"]
    assert len(orch.calls) == 1
    submitted = orch.calls[0]
    assert submitted["session_id"] == f"explore:{proposal_id}"
    assert submitted["origin"] == {"channel": "local", "chat_id": "desktop",
                                    "sender_id": "local-user", "exploration_id": proposal_id,
                                    "expected_artifacts": PROPOSAL["expected_artifacts"]}
    assert PROPOSAL["hypothesis"] in submitted["goal"]
    assert PROPOSAL["experiment"] in submitted["goal"]
    assert all(a in submitted["goal"] for a in PROPOSAL["expected_artifacts"])
    assert all(a in submitted["acceptance"] for a in PROPOSAL["acceptance"])
    assert "workspace" not in submitted  # orchestrator generates the isolated workspace
    assert (await manager.snapshot())["budget"]["task_count"] == 1


async def test_multiinstance_atomic_reservation_and_approval(env):
    manager, cfg, storage, planner, orch = env
    second_store = Storage(storage.path)
    await second_store.init()
    other = ExplorationManager(cfg, second_store, manager.bus, orch, planner)
    cfg.exploration.max_tasks_per_day = 1
    try:
        responses = await asyncio.gather(manager.propose_now(), other.propose_now())
        assert sum(bool(r["ok"]) for r in responses) == 1
        assert len(planner.calls) == 1
        proposal_id = next(r["proposal"]["id"] for r in responses if r["ok"])
        await asyncio.gather(manager.approve(proposal_id), other.approve(proposal_id))
        assert len(orch.calls) == 1
        assert (await manager.snapshot())["budget"]["task_count"] == 1
    finally:
        await other.stop()
        await second_store.close()


async def test_restart_preserves_pending_proposal_and_due_time(env):
    manager, cfg, storage, planner, orch = env
    proposal_id = await proposed(manager)
    due = (await manager.snapshot())["next_due"]
    restarted = ExplorationManager(cfg, storage, manager.bus, orch, planner)
    await restarted.start()
    try:
        snapshot = await restarted.snapshot()
        assert snapshot["proposals"][0]["id"] == proposal_id
        assert snapshot["next_due"] == due
        assert len(planner.calls) == 1
        assert (await restarted.approve(proposal_id))["ok"]
    finally:
        await restarted.stop()


async def test_rejection_releases_tokens_but_not_daily_attempt(env):
    manager, _, _, _, orch = env
    proposal_id = await proposed(manager)
    assert await manager.reject(proposal_id)
    assert not await manager.reject(proposal_id)
    assert not (await manager.approve(proposal_id))["ok"]
    snapshot = await manager.snapshot()
    assert snapshot["budget"]["task_count"] == 1
    assert snapshot["budget"]["tokens_reserved"] == 0
    assert snapshot["budget"]["tokens_used"] == 20
    assert not orch.calls


@pytest.mark.parametrize("output", ["not JSON", "{}", "[]", '```json\n{}\n```',
    json.dumps({**PROPOSAL, "acceptance": []}),
    json.dumps({**PROPOSAL, "expected_artifacts": ["../escape"]}),
    json.dumps({**PROPOSAL, "expected_artifacts": ["C:/escape"]}),
    json.dumps({**PROPOSAL, "expected_artifacts": ["/escape"]}),
    json.dumps({**PROPOSAL, "expected_artifacts": ["safe\\..\\escape"]}),
    json.dumps({**PROPOSAL, "shell": "arbitrary command"})])
async def test_invalid_json_fails_closed_and_counts_attempt(env, output):
    manager, _, _, planner, orch = env
    planner.output = output
    assert not (await manager.propose_now())["ok"]
    snapshot = await manager.snapshot()
    assert snapshot["proposals"][0]["status"] == "failed"
    assert snapshot["budget"]["task_count"] == 1
    assert snapshot["budget"]["tokens_reserved"] == 0
    assert snapshot["budget"]["tokens_used"] == 20
    assert not orch.calls


async def test_failed_model_and_unknown_usage_count_full_allocation(env):
    manager, _, _, planner, _ = env
    planner.ok = False
    planner.output = "provider failed"
    planner.usage = {}
    result = await manager.propose_now()
    assert not result["ok"]
    snapshot = await manager.snapshot()
    assert snapshot["budget"]["tokens_used"] == planner.calls[0]["token_budget"]
    assert snapshot["budget"]["task_count"] == 1


async def test_budget_exhaustion_never_calls_provider(env):
    manager, cfg, _, planner, _ = env
    cfg.exploration.max_tasks_per_day = 0
    assert not (await manager.propose_now())["ok"]
    cfg.exploration.max_tasks_per_day = 3
    cfg.exploration.max_tokens_per_day = 0
    assert not (await manager.propose_now())["ok"]
    assert not planner.calls


async def test_credentials_pause_scheduler_without_busy_loop(env):
    manager, _, _, planner, _ = env
    planner.ok = False
    planner.output = "401 authentication unavailable"
    assert not (await manager.propose_now())["ok"]
    await manager.start()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert len(planner.calls) == 1
    assert "credentials" in (await manager.snapshot())["paused_reason"]
    planner.ok = True
    planner.output = json.dumps(PROPOSAL)
    assert (await manager.propose_now())["ok"]
    assert not (await manager.snapshot())["paused_reason"]


async def test_worker_can_execute_before_submit_returns(env):
    manager, _, _, _, orch = env
    seen = []
    async def raw(**kwargs):
        seen.append(kwargs["token_budget"])
        return {"ok": True, "usage": {"total_tokens": 7}, "output": "plan"}
    async def hook(task):
        result = await manager.execute(raw, task_id=task.id, role="planner", cancel_event=asyncio.Event())
        assert result["ok"]
    orch.hook = hook
    task_id = await approved(manager)
    assert seen and await manager.token_budget_for_task(task_id) > 0
    assert (await manager.snapshot())["budget"]["tokens_used"] == 27


async def test_multiple_roles_share_reservation_and_record_actual_usage(env):
    manager, _, _, _, _ = env
    task_id = await approved(manager)
    before = await manager.token_budget_for_task(task_id)
    allocations = []
    async def raw(**kwargs):
        allocations.append(kwargs["token_budget"])
        return {"ok": True, "usage": {"input_tokens": 11, "output_tokens": 2}}
    for role in ("planner", "executor", "reviewer"):
        assert (await manager.execute(raw, task_id=task_id, role=role, cancel_event=asyncio.Event()))["ok"]
    assert await manager.token_budget_for_task(task_id) == before - 39
    assert (await manager.snapshot())["budget"]["tokens_used"] == 59
    assert len(allocations) == 3 and all(0 < n <= before for n in allocations)
    assert not manager._calls and not manager._cancels


async def test_persisted_deadline_applies_across_roles(env):
    manager, _, _, _, orch = env
    task_id = await approved(manager)
    proposal_id = (await manager.snapshot())["proposals"][0]["id"]
    await manager._mutate(lambda s: manager._find(s, proposal_id).update(deadline=time.time() - 1))
    calls = []
    async def raw(**kwargs):
        calls.append(kwargs)
    cancel = asyncio.Event()
    result = await manager.execute(raw, task_id=task_id, role="executor", cancel_event=cancel)
    assert not result["ok"] and cancel.is_set()
    assert task_id in orch.cancelled and not calls


async def test_timeout_cancels_and_gathers_runner(env):
    manager, _, _, _, orch = env
    task_id = await approved(manager)
    proposal_id = (await manager.snapshot())["proposals"][0]["id"]
    await manager._mutate(lambda s: manager._find(s, proposal_id).update(deadline=time.time() + 0.04))
    cleaned = asyncio.Event()
    async def raw(**kwargs):
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()
    cancel = asyncio.Event()
    result = await manager.execute(raw, task_id=task_id, role="executor", cancel_event=cancel)
    assert not result["ok"] and result["timeout"]
    assert cleaned.is_set() and cancel.is_set() and task_id in orch.cancelled
    assert not manager._calls and not manager._cancels


async def test_stop_cancels_active_execution_and_releases_reservation(env):
    manager, _, _, _, orch = env
    task_id = await approved(manager)
    entered, cleaned = asyncio.Event(), asyncio.Event()
    async def raw(**kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()
    running = asyncio.create_task(manager.execute(raw, task_id=task_id, role="executor", cancel_event=asyncio.Event()))
    await entered.wait()
    await manager.stop()
    assert running.done() and cleaned.is_set()
    assert task_id in orch.cancelled
    assert (await manager.snapshot())["budget"]["tokens_reserved"] == 0
    assert not manager._calls and not manager._cancels


async def test_terminal_event_uses_storage_and_releases_budget(env):
    manager, _, storage, _, _ = env
    task_id = await approved(manager)
    event = Event(EventKind.task_state, {"to": "accepted"}, task_id=task_id)
    await manager.on_task_event(event)
    assert (await manager.snapshot())["proposals"][0]["status"] == "running"
    task = await storage.get_task(task_id)
    task.state = TaskState.accepted
    task.result = {"accepted": True, "output": "evidence verified"}
    await storage.upsert_task(task)
    await manager.on_task_event(event)
    snapshot = await manager.snapshot()
    assert snapshot["proposals"][0]["status"] == "accepted"
    assert snapshot["budget"]["tokens_reserved"] == 0


async def test_unknown_task_cannot_obtain_budget(env):
    manager, _, _, _, _ = env
    assert await manager.token_budget_for_task("task-unknown") == 0
    async def raw(**kwargs):
        raise AssertionError("must not call")
    assert not (await manager.execute(raw, task_id="task-unknown"))["ok"]
    assert not (await manager.approve("../bad"))["ok"]
    assert not await manager.reject("../bad")


async def test_daily_rollover_recharges_dispatch_day(env, monkeypatch):
    manager, cfg, _, _, _ = env
    cfg.exploration.max_tasks_per_day = 1
    monkeypatch.setattr("svior.exploration._day", lambda: "2026-11-07")
    proposal_id = await proposed(manager)
    monkeypatch.setattr("svior.exploration._day", lambda: "2026-11-08")
    assert (await manager.approve(proposal_id))["ok"]
    snapshot = await manager.snapshot()
    assert snapshot["budget"]["task_count"] == 1
    assert snapshot["budget"]["tokens_reserved"] > 0
    assert not (await manager.propose_now())["ok"]
    state = json.loads(await manager.storage.kv_get(_KEY))
    assert state["days"]["2026-11-07"]["tokens_reserved"] == 0


async def test_history_bounded_without_evicting_pending_proposals(env):
    manager, cfg, _, planner, _ = env
    cfg.exploration.max_tasks_per_day = 100
    cfg.exploration.max_tokens_per_day = 100000
    planner.usage = {"total_tokens": 1}
    for _ in range(50):
        await proposed(manager)
    result = await manager.propose_now()
    assert not result["ok"] and "history full" in result["error"]
    assert len(planner.calls) == 50
    snapshot = await manager.snapshot()
    assert len(snapshot["proposals"]) == 50
    assert await manager.reject(snapshot["proposals"][0]["id"])
    await proposed(manager)
    assert len((await manager.snapshot())["proposals"]) == 50


async def test_raw_runner_budget_overrun_is_accounted_and_paused(env):
    manager, _, _, _, _ = env
    task_id = await approved(manager)
    async def raw(**kwargs):
        return {"ok": True, "usage": {"total_tokens": kwargs["token_budget"] + 1}}
    result = await manager.execute(raw, task_id=task_id, role="reviewer", cancel_event=asyncio.Event())
    assert not result["ok"]
    snapshot = await manager.snapshot()
    assert "exceeded" in snapshot["paused_reason"]
    assert snapshot["budget"]["tokens_reserved"] == 0


async def test_charter_changes_require_new_proposal(env):
    manager, cfg, _, _, orch = env
    proposal_id = await proposed(manager)
    cfg.exploration.goal = "Different charter"
    assert not (await manager.approve(proposal_id))["ok"]
    assert not orch.calls


async def test_planner_missing_persists_pause_without_spending(env):
    manager, _, _, planner, _ = env
    manager.planner = None
    assert not (await manager.propose_now())["ok"]
    snapshot = await manager.snapshot()
    assert snapshot["paused_reason"] == "planner unavailable"
    assert snapshot["budget"]["task_count"] == 0
    assert not planner.calls


async def test_late_usage_settlement_corrects_terminal_event_charge(env):
    manager, _, storage, _, _ = env
    task_id = await approved(manager)
    async def raw(**kwargs):
        task = await storage.get_task(task_id)
        task.state = TaskState.failed
        await storage.upsert_task(task)
        await manager.on_task_event(Event(EventKind.task_state, {"to": "failed"}, task_id=task_id))
        return {"ok": False, "usage": {"total_tokens": 9}}
    await manager.execute(raw, task_id=task_id, role="executor", cancel_event=asyncio.Event())
    snapshot = await manager.snapshot()
    assert snapshot["budget"]["tokens_used"] == 29
    assert snapshot["budget"]["tokens_reserved"] == 0
    assert snapshot["proposals"][0]["status"] == "failed"


async def test_dispatch_exception_after_persist_cancels_orphan(env):
    manager, _, _, _, orch = env
    async def hook(task):
        raise RuntimeError("submit interrupted after task insert")
    orch.hook = hook
    result = await manager.approve(await proposed(manager))
    assert not result["ok"]
    assert len(orch.cancelled) == 1
    snapshot = await manager.snapshot()
    assert snapshot["proposals"][0]["status"] == "failed"
    assert snapshot["budget"]["tokens_reserved"] == 0


async def test_restart_recovers_dispatch_intent_without_resubmitting(env):
    manager, cfg, storage, planner, orch = env
    proposal_id = await proposed(manager)
    await manager._mutate(lambda s: manager._find(s, proposal_id).update(
        status="dispatching", deadline=time.time() + 60))
    task = await orch.submit(goal="approved work", origin={"exploration_id": proposal_id})
    restarted = ExplorationManager(cfg, storage, manager.bus, orch, planner)
    await restarted.start()
    try:
        snapshot = await restarted.snapshot()
        assert snapshot["proposals"][0]["task_id"] == task.id
        assert (await restarted.approve(proposal_id))["idempotent"]
        assert len(orch.calls) == 1
    finally:
        await restarted.stop()


async def test_deadline_watcher_cancels_queued_task_without_role_call(env):
    manager, cfg, storage, _, orch = env
    cfg.exploration.max_task_seconds = 0.03
    task_id = await approved(manager)
    watcher = next(iter(manager._watchers.values()))
    await asyncio.wait_for(asyncio.shield(watcher), 1)
    assert task_id in orch.cancelled
    assert (await storage.get_task(task_id)).state == TaskState.cancelled
    snapshot = await manager.snapshot()
    assert snapshot["budget"]["tokens_reserved"] == 0
    assert snapshot["proposals"][0]["status"] == "failed"


async def test_stop_interrupts_submit_and_cancels_created_task(env):
    manager, _, storage, _, orch = env
    entered = asyncio.Event()
    async def hook(task):
        entered.set()
        await asyncio.Event().wait()
    orch.hook = hook
    approval = asyncio.create_task(manager.approve(await proposed(manager)))
    await entered.wait()
    await manager.stop()
    assert approval.done()
    assert len(orch.cancelled) == 1
    assert not manager._dispatches and not manager._watchers
    task = await storage.get_task(orch.cancelled[0])
    assert task.state == TaskState.cancelled
