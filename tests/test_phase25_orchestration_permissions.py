"""Phase 25 regression suite: direct/verified orchestration, sparse task tools,
3-mode permissions (ask / auto / full_auto), and exploration removal compatibility."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from svior.bus import EventBus
from svior.config import GovernanceConfig, PolicyRule, SviorConfig
from svior.governance import Governance
from svior.orchestration import Orchestrator
from svior.runtime import RuntimeEngine
from svior.storage import Storage
from svior.types import Decision, TaskState


def _json_completion(content: str = "", *, tool_calls: list[dict] | None = None) -> httpx.Response:
    msg: dict = {"role": "assistant", "content": content}
    finish = "stop"
    if tool_calls:
        msg["tool_calls"] = tool_calls
        finish = "tool_calls"
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-p25",
            "object": "chat.completion",
            "created": 1,
            "model": "p25-test",
            "choices": [{"index": 0, "finish_reason": finish, "message": msg}],
            "usage": {"prompt_tokens": 80, "completion_tokens": 16, "total_tokens": 96},
        },
    )


def test_three_permission_modes_enforce_expected_gates():
    rule = PolicyRule()

    # Default mode is "auto": routine edits/memory/task allow, bash requires approval.
    auto_gov = Governance(GovernanceConfig())
    assert auto_gov.config.mode == "auto"
    assert auto_gov.decide("read", rule) == Decision.allow
    assert auto_gov.decide("write", rule) == Decision.allow
    assert auto_gov.decide("memory_save", rule) == Decision.allow
    assert auto_gov.decide("spawn_task", rule) == Decision.allow
    assert auto_gov.decide("bash", rule) == Decision.approval

    # "ask" mode: only read-only tools allow; mutating/exec tools require approval.
    ask_gov = Governance(GovernanceConfig(mode="ask"))
    assert ask_gov.decide("read", rule) == Decision.allow
    assert ask_gov.decide("memory_search", rule) == Decision.allow
    assert ask_gov.decide("check_task", rule) == Decision.allow
    assert ask_gov.decide("write", rule) == Decision.approval
    assert ask_gov.decide("memory_save", rule) == Decision.approval
    assert ask_gov.decide("spawn_task", rule) == Decision.approval
    assert ask_gov.decide("bash", rule) == Decision.approval

    # "full_auto" mode: allowlisted tools (including bash) run directly; denied_tools still blocked.
    full_gov = Governance(GovernanceConfig(mode="full_auto"))
    assert full_gov.decide("bash", rule) == Decision.allow
    assert full_gov.decide("write", rule) == Decision.allow
    assert full_gov.decide("bash", PolicyRule(denied_tools=["bash"])) == Decision.deny


@pytest.mark.asyncio
async def test_full_auto_runs_bash_without_approval_while_ask_blocks_write(tmp_path):
    storage = Storage(tmp_path / "perm.db")
    await storage.init()
    bus = EventBus()

    # 1. full_auto executes bash directly without emitting approval_requested.
    cfg_full = SviorConfig(data_dir=str(tmp_path))
    cfg_full.llm.api_key = "test-p25-full-key"
    cfg_full.governance.mode = "full_auto"
    eng_full = RuntimeEngine(cfg_full, bus, storage, governance=Governance(cfg_full.governance, bus))
    step = {"n": 0}

    def bash_handler(_req):
        step["n"] += 1
        if step["n"] == 1:
            return _json_completion(tool_calls=[{
                "id": "call-bash-1",
                "type": "function",
                "function": {"name": "bash", "arguments": json.dumps({"command": "echo full-auto-ok"})},
            }])
        return _json_completion("done")

    eng_full.llm.client = httpx.AsyncClient(transport=httpx.MockTransport(bash_handler))
    try:
        res = await eng_full.run("run echo", session_id="local", workspace=str(tmp_path))
        assert res["ok"] is True
        assert not [e for e in bus.history() if e.kind.value == "approval_requested"]
    finally:
        await eng_full.close()

    # 2. ask mode requests approval for write and denies when rejected.
    cfg_ask = SviorConfig(data_dir=str(tmp_path))
    cfg_ask.llm.api_key = "test-p25-ask-key"
    cfg_ask.governance.mode = "ask"
    eng_ask = RuntimeEngine(cfg_ask, bus, storage, governance=Governance(cfg_ask.governance, bus))
    approvals_seen = []

    async def on_approval(ev):
        approvals_seen.append(ev.payload)
        eng_ask.approvals.resolve(ev.payload["id"], False)

    unsub = bus.subscribe(on_approval, "approval_requested")
    ask_step = {"n": 0}

    def write_handler(_req):
        ask_step["n"] += 1
        if ask_step["n"] == 1:
            return _json_completion(tool_calls=[{
                "id": "call-write-1",
                "type": "function",
                "function": {"name": "write", "arguments": json.dumps({"path": "a.txt", "content": "hi"})},
            }])
        return _json_completion("write was denied")

    eng_ask.llm.client = httpx.AsyncClient(transport=httpx.MockTransport(write_handler))
    try:
        res = await eng_ask.run("write file", session_id="local", workspace=str(tmp_path))
        assert res["ok"] is True
        assert len(approvals_seen) == 1
        assert not (tmp_path / "a.txt").exists()
    finally:
        unsub()
        await eng_ask.close()
        await bus.close()
        await storage.close()


@pytest.mark.asyncio
async def test_direct_mode_skips_planner_and_reviewer(tmp_path):
    storage = Storage(tmp_path / "orch.db")
    await storage.init()
    bus = EventBus()
    roles_called: list[str] = []

    async def fake_executor(**kwargs):
        roles_called.append(kwargs["role"])
        return {"ok": True, "output": "direct answer", "usage": {"total_tokens": 42}, "artifacts": ["notes.md"]}

    orch = Orchestrator(storage, bus, fake_executor, workspace_root=tmp_path / "ws")
    await orch.start()
    try:
        task = await orch.submit("Add docstrings", session_id="local", mode="direct")
        for _ in range(100):
            latest = await storage.get_task(task.id)
            if latest and latest.state == TaskState.accepted:
                break
            await asyncio.sleep(0.02)
        latest = await storage.get_task(task.id)
        assert latest is not None and latest.state == TaskState.accepted
        assert roles_called == ["executor"]
        assert latest.result["mode"] == "direct"
        assert latest.result["output"] == "direct answer"
        details = await orch.task_details(task.id)
        assert details["mode"] == "direct"
    finally:
        await orch.stop()
        await bus.close()
        await storage.close()


@pytest.mark.asyncio
async def test_main_agent_can_spawn_and_check_background_task_without_worker_recursion(tmp_path):
    storage = Storage(tmp_path / "spawn.db")
    await storage.init()
    bus = EventBus()
    cfg = SviorConfig(data_dir=str(tmp_path))
    cfg.llm.api_key = "test-p25-spawn-key"

    async def fake_worker(**kwargs):
        return {"ok": True, "output": "worker done", "usage": {"total_tokens": 10}, "artifacts": []}

    orch = Orchestrator(storage, bus, fake_worker, workspace_root=tmp_path / "ws")
    await orch.start()
    gov = Governance(cfg.governance, bus)
    engine = RuntimeEngine(cfg, bus, storage, governance=gov, orchestrator=orch)

    seen_tools_main: list[set[str]] = []
    seen_tools_worker: list[set[str]] = []
    step = {"n": 0}

    def main_handler(req):
        body = json.loads(req.content)
        seen_tools_main.append({t["function"]["name"] for t in body.get("tools") or []})
        step["n"] += 1
        if step["n"] == 1:
            return _json_completion(tool_calls=[{
                "id": "call-spawn-1",
                "type": "function",
                "function": {"name": "spawn_task", "arguments": json.dumps({"goal": "Summarize logs", "title": "Log summary"})},
            }])
        if step["n"] == 2:
            tool_out = json.loads(body["messages"][-1]["content"])
            spawned_id = json.loads(tool_out["output"])["task_id"]
            return _json_completion(tool_calls=[{
                "id": "call-check-1",
                "type": "function",
                "function": {"name": "check_task", "arguments": json.dumps({"task_id": spawned_id})},
            }])
        return _json_completion("Task delegated and checked.")

    engine.llm.client = httpx.AsyncClient(transport=httpx.MockTransport(main_handler))
    try:
        res = await engine.run("Please summarize logs in background", session_id="local", workspace=str(tmp_path))
        assert res["ok"] is True
        assert {"spawn_task", "check_task", "cancel_task"} <= seen_tools_main[0]

        # Background worker (task_id is set) must NOT receive task spawning tools.
        engine.llm.client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda req: (
                seen_tools_worker.append({t["function"]["name"] for t in json.loads(req.content).get("tools") or []}),
                _json_completion("worker ok"),
            )[1])
        )
        worker_res = await engine.run("inside worker", session_id="local", task_id="task-123", workspace=str(tmp_path))
        assert worker_res["ok"] is True
        assert "spawn_task" not in seen_tools_worker[0]
    finally:
        await engine.close()
        await orch.stop()
        await bus.close()
        await storage.close()


def test_legacy_config_with_exploration_section_loads_cleanly(tmp_path):
    legacy = tmp_path / "svior.json"
    legacy.write_text(json.dumps({
        "llm": {"model": "deepseek-flash"},
        "exploration": {"enabled": False, "goal": "legacy"},
        "governance": {"auto_mode": True},
    }), encoding="utf-8")
    cfg = SviorConfig.load(legacy)
    assert cfg.llm.model == "deepseek-flash"
    assert cfg.governance.mode == "auto"
    assert not hasattr(cfg, "exploration")
