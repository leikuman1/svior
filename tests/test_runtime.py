"""Runtime tests use fake HTTP and temporary workspace files; no provider calls."""
import asyncio
import json
import os
from pathlib import Path
import time

import httpx
import pytest

from svior.bus import EventBus
from svior.config import PolicyRule, SviorConfig
from svior.runtime import CircuitBreaker, RuntimeEngine
from svior.runtime.tools import ToolRunner
from svior.storage import Storage
from svior.types import Decision, EventKind


def completion(content="done", calls=None, usage=None):
    return {"id": "chat-test", "object": "chat.completion", "created": 0, "model": "test-model",
            "choices": [{"index": 0, "finish_reason": "tool_calls" if calls else "stop",
                         "message": {"role": "assistant", "content": content, "tool_calls": calls or []}}],
            "usage": usage or {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13}}


def tool(name, args, id="call-1"):
    return {"id": id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


@pytest.fixture
async def runtime(tmp_path):
    cfg = SviorConfig()
    cfg.llm.api_key = "runtime-fixture-value"
    cfg.llm.max_turns = 4
    cfg.data_dir = str(tmp_path)
    engine = RuntimeEngine(cfg, EventBus(), Storage(tmp_path / "unused.db"))
    yield engine
    await engine.close()
    await engine.bus.close()


def mock_http(engine, handler):
    for client in engine.clients.values():
        client.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def wait_pending(engine):
    async with asyncio.timeout(2):
        while not engine.approvals.pending():
            await asyncio.sleep(.001)
    return engine.approvals.pending()[0]


async def test_no_key_actionable_and_no_fake_success(runtime, monkeypatch, tmp_path):
    runtime.config.llm.api_key = ""
    for key in ("SVIOR_API_KEY", "ZHIPU_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    result = await runtime.run("hello", workspace=str(tmp_path))
    assert not result["ok"]
    assert "SVIOR_API_KEY" in result["error"]
    assert not result["output"]
    assert result["usage"]["calls"] == 0


async def test_http_contract_usage_and_events(runtime, tmp_path):
    def handler(request):
        assert request.url.path.endswith("/chat/completions")
        assert request.headers["authorization"] == "Bearer runtime-fixture-value"
        payload = json.loads(request.content)
        assert payload["model"] == "glm-4.6"
        assert {t["function"]["name"] for t in payload["tools"]} == {"read", "glob", "grep", "write", "edit", "bash"}
        return httpx.Response(200, json=completion("answer"))
    mock_http(runtime, handler)
    result = await runtime.run("hello", workspace=str(tmp_path))
    assert result["ok"] and result["output"] == "answer"
    assert result["usage"]["total_tokens"] == 13
    assert EventKind.llm_result in [e.kind for e in runtime.bus.history()]
    assert "runtime-fixture-value" not in str([e.payload for e in runtime.bus.history()])


@pytest.mark.parametrize("status,body", [(429, {}), (402, {}), (400, {"error": {"code": "1113"}}), (503, {})])
async def test_quota_fallback(runtime, tmp_path, status, body):
    models = []
    def handler(request):
        models.append(json.loads(request.content)["model"])
        return httpx.Response(status, json=body) if len(models) == 1 else httpx.Response(200, json=completion())
    mock_http(runtime, handler)
    result = await runtime.run("hello", workspace=str(tmp_path))
    assert result["ok"]
    assert models == ["glm-4.6", "glm-4-flash"]
    if status != 503:
        assert runtime.bus.history(kind=EventKind.quota)


async def test_auth_error_does_not_echo_provider_body(runtime, tmp_path):
    mock_http(runtime, lambda request: httpx.Response(401, json={"error": "runtime-fixture-value should never be logged"}))
    result = await runtime.run("hello", workspace=str(tmp_path))
    assert not result["ok"] and "HTTP 401" in result["error"]
    assert "runtime-fixture-value" not in str(result)
    assert "runtime-fixture-value" not in str([e.payload for e in runtime.bus.history()])


@pytest.mark.parametrize("exit_code", [0, 1])
async def test_shell_always_approval_even_policy_allow(runtime, tmp_path, monkeypatch, exit_code):
    requests = 0
    executed = []
    def handler(request):
        nonlocal requests
        requests += 1
        return httpx.Response(200, json=completion(None, [tool("bash", {"command": "test command"})]) if requests == 1 else completion("executed"))
    async def execute(self, name, args):
        executed.append((name, args))
        return f"exit_code={exit_code}\noutput"
    monkeypatch.setattr(ToolRunner, "execute", execute)
    mock_http(runtime, handler)
    task = asyncio.create_task(runtime.run("run", workspace=str(tmp_path), rule=PolicyRule(approval_tools=[])))
    approval = await wait_pending(runtime)
    assert not executed
    assert runtime.approvals.resolve(approval.id, True)
    assert not runtime.approvals.resolve(approval.id, True)
    result = await task
    assert result["ok"] and len(executed) == 1
    assert not runtime.approvals.pending()
    assert runtime.bus.history(kind=EventKind.approval_resolved)[0].payload["decision"] == "allow"
    assert runtime.bus.history(kind=EventKind.tool_result)[0].payload["ok"] == (exit_code == 0)


@pytest.mark.parametrize("mode", ["deny", "expire"])
async def test_shell_denial_and_ttl_never_execute(runtime, tmp_path, monkeypatch, mode):
    requests = 0
    async def execute(*args):
        pytest.fail("Denied shell executed")
    def handler(request):
        nonlocal requests
        requests += 1
        return httpx.Response(200, json=completion(None, [tool("bash", {"command": "unsafe"})]) if requests == 1 else completion("Cannot execute denied command"))
    monkeypatch.setattr(ToolRunner, "execute", execute)
    mock_http(runtime, handler)
    runtime.approvals.ttl = .03
    task = asyncio.create_task(runtime.run("run", workspace=str(tmp_path)))
    approval = await wait_pending(runtime)
    if mode == "deny":
        assert runtime.approvals.resolve(approval.id, False)
    await task
    assert not runtime.approvals.pending()
    assert runtime.bus.history(kind=EventKind.approval_resolved)[0].payload["decision"] == "deny"


@pytest.mark.parametrize("role", ["planner", "reviewer"])
async def test_roles_readonly_even_malicious_model(runtime, tmp_path, role):
    requests = 0
    def handler(request):
        nonlocal requests
        requests += 1
        body = json.loads(request.content)
        assert {t["function"]["name"] for t in body["tools"]} == {"read", "glob", "grep"}
        if requests == 1:
            return httpx.Response(200, json=completion(None, [tool("write", {"path": "bad", "content": "bad"}), tool("bash", {"command": "bad"}, "call-2")]))
        assert all('"ok": false' in m["content"] for m in body["messages"] if m["role"] == "tool")
        return httpx.Response(200, json=completion())
    mock_http(runtime, handler)
    result = await runtime.run("plan", workspace=str(tmp_path), role=role)
    assert result["ok"] and not (tmp_path / "bad").exists()
    assert not runtime.approvals.pending()


async def test_explicit_deny_precedes_approval(runtime, tmp_path):
    class Governance:
        def decide(self, name, rule):
            return Decision.deny
    runtime.governance = Governance()
    requests = 0
    def handler(request):
        nonlocal requests
        requests += 1
        return httpx.Response(200, json=completion(None, [tool("bash", {"command": "bad"})]) if requests == 1 else completion())
    mock_http(runtime, handler)
    assert (await runtime.run("go", workspace=str(tmp_path)))["ok"]
    assert not runtime.bus.history(kind=EventKind.approval_requested)


async def test_max_turns_and_invalid_arguments(runtime, tmp_path):
    runtime.config.llm.max_turns = 2
    call = tool("read", {})
    call["function"]["arguments"] = "not json"
    mock_http(runtime, lambda request: httpx.Response(200, json=completion(None, [call])))
    result = await runtime.run("go", workspace=str(tmp_path))
    assert not result["ok"]
    assert "maximum of 2 turns" in result["error"]
    assert result["usage"]["calls"] == 2


async def test_context_budget_rejects_instead_of_dropping_request(runtime, tmp_path):
    runtime.config.llm.max_context_chars = 4000
    mock_http(runtime, lambda request: pytest.fail("Over-budget context was sent"))
    result = await runtime.run("x" * 5000, workspace=str(tmp_path))
    assert not result["ok"] and "Context budget" in result["error"]


async def test_cancel_during_approval(runtime, tmp_path):
    mock_http(runtime, lambda request: httpx.Response(200, json=completion(None, [tool("bash", {"command": "wait"})])))
    cancel = asyncio.Event()
    task = asyncio.create_task(runtime.run("go", workspace=str(tmp_path), cancel_event=cancel))
    await wait_pending(runtime)
    cancel.set()
    result = await task
    assert not result["ok"] and "cancelled" in result["error"]
    assert not runtime.approvals.pending()
    assert runtime.bus.history(kind=EventKind.approval_resolved)[0].payload["decision"] == "deny"


async def test_close_cancels_active_http(runtime, tmp_path):
    started = asyncio.Event()
    async def handler(request):
        started.set()
        await asyncio.Event().wait()
    mock_http(runtime, handler)
    task = asyncio.create_task(runtime.run("go", workspace=str(tmp_path)))
    await started.wait()
    await runtime.close()
    assert not (await task)["ok"]


def test_circuit_breaker_half_open_single_probe():
    breaker = CircuitBreaker(threshold=1, cooldown=.01)
    assert breaker.acquire()
    breaker.failure()
    assert breaker.state == "open" and not breaker.acquire()
    breaker.opened_at = time.monotonic() - 1
    assert breaker.state == "half_open" and breaker.acquire()
    assert not breaker.acquire()
    breaker.failure()
    assert breaker.state == "open"
    breaker.opened_at = time.monotonic() - 1
    assert breaker.acquire()
    breaker.success()
    assert breaker.state == "closed" and breaker.failures == 0


async def test_file_tools_and_traversal(tmp_path):
    root = tmp_path / "work"
    root.mkdir()
    tools = ToolRunner(root)
    await tools.execute("write", {"path": "sub/a.txt", "content": "hello world"})
    await tools.execute("edit", {"path": "sub/a.txt", "old_string": "world", "new_string": "runtime"})
    assert await tools.execute("read", {"path": "sub/a.txt"}) == "hello runtime"
    assert "sub/a.txt" in await tools.execute("glob", {"pattern": "**/*.txt"})
    assert "hello runtime" in await tools.execute("grep", {"pattern": "runtime"})
    with pytest.raises(PermissionError):
        await tools.execute("read", {"path": "../outside"})
    with pytest.raises(ValueError):
        await tools.execute("edit", {"path": "sub/a.txt", "old_string": "missing", "new_string": "no"})
    assert len(tools.artifacts) == 1


async def test_symlink_escape(tmp_path):
    root, outside = tmp_path / "work", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (outside / "secret").write_text("secret")
    try:
        (root / "link").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("OS does not grant symlink creation")
    tools = ToolRunner(root)
    with pytest.raises(PermissionError):
        await tools.execute("read", {"path": "link/secret"})
    with pytest.raises(PermissionError):
        await tools.execute("write", {"path": "link/new", "content": "bad"})
    assert not await tools.execute("glob", {"pattern": "**/*"})


async def test_shell_cancel_kills_tree(tmp_path, monkeypatch):
    started = asyncio.Event()
    killed = []
    class Process:
        returncode = None
        pid = 123
        stdout = asyncio.StreamReader()
        async def wait(self):
            started.set()
            await asyncio.Event().wait()
    async def spawn(*args, **kwargs):
        assert kwargs["cwd"] == str(tmp_path.resolve())
        assert "SVIOR_API_KEY" not in kwargs["env"]
        return Process()
    async def kill(process):
        killed.append(process.pid)
    monkeypatch.setenv("SVIOR_API_KEY", "never-inherit")
    monkeypatch.setattr(asyncio, "create_subprocess_shell", spawn)
    monkeypatch.setattr(ToolRunner, "_kill_tree", staticmethod(kill))
    task = asyncio.create_task(ToolRunner(tmp_path).shell("wait"))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert killed == [123]


async def test_cancel_joins_file_worker_before_return(tmp_path, monkeypatch):
    import threading
    runner = ToolRunner(tmp_path)
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    def worker(name, args):
        started.set()
        release.wait(2)
        finished.set()
        return "done"
    monkeypatch.setattr(runner, "_file", worker)
    task = asyncio.create_task(runner.execute("write", {}))
    async with asyncio.timeout(2):
        while not started.is_set():
            await asyncio.sleep(.001)
    task.cancel()
    await asyncio.sleep(.01)
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished.is_set() and runner._stop.is_set()


async def test_empty_directory_scan_bound(tmp_path, monkeypatch):
    visited = []
    def walk(*args, **kwargs):
        for i in range(10_000):
            visited.append(i)
            yield str(tmp_path), [], []
    monkeypatch.setattr(os, "walk", walk)
    assert await ToolRunner(tmp_path).execute("glob", {"pattern": "**/*"}) == ""
    assert len(visited) <= 5001


async def test_full_shell_command_visible_for_approval(runtime, tmp_path):
    command = "safe " + "x" * 5000 + " ; dangerous_suffix"
    mock_http(runtime, lambda request: httpx.Response(200, json=completion(None, [tool("bash", {"command": command})])))
    cancel = asyncio.Event()
    task = asyncio.create_task(runtime.run("go", workspace=str(tmp_path), cancel_event=cancel))
    approval = await wait_pending(runtime)
    assert json.loads(approval.detail)["command"] == command
    cancel.set()
    assert not (await task)["ok"]


async def test_remote_default_is_readonly_without_explicit_rule(runtime, tmp_path):
    def handler(request):
        payload = json.loads(request.content)
        assert {t["function"]["name"] for t in payload["tools"]} == {"read", "glob", "grep"}
        return httpx.Response(200, json=completion())
    mock_http(runtime, handler)
    assert (await runtime.run("go", session_id="qq:g:123", workspace=str(tmp_path)))["ok"]


async def test_memory_scope_is_session(runtime, tmp_path):
    scopes = []
    class Memory:
        async def context(self, query, scope, layers, max_chars):
            scopes.append(scope)
            return "context"
        async def remember_session(self, session_id, text, scope):
            scopes.append(scope)
    runtime.config.context.auto_recall = True
    runtime.memory = Memory()
    mock_http(runtime, lambda request: httpx.Response(200, json=completion()))
    assert (await runtime.run("go", session_id="qq:g:123", workspace=str(tmp_path)))["ok"]
    assert scopes == ["qq:g:123", "qq:g:123"]


class FakeContext:
    def __init__(self):
        self.builds = []
        self.records = []

    async def build(self, text, *, scope, rule, history):
        self.builds.append((text, scope, rule, history))
        return {"system": "private recalled preference", "messages": [
                    {"role": "user", "content": "old question"},
                    {"role": "assistant", "content": "old answer"}],
                "metadata": {"scope": scope,
                             "sources": [{"kind": "resident", "scope": scope, "id": "mem-test", "chars": 12}],
                             "history_turns": 1, "limits": {"history_chars": 12000},
                             "content": "private metadata text"}}

    async def record(self, scope, user, assistant, metadata=None):
        self.records.append((scope, user, assistant, metadata))


async def test_context_history_and_record_only_success(runtime, tmp_path):
    context = runtime.context = FakeContext()
    class NoLegacyMemory:
        async def context(self, *args, **kwargs):
            pytest.fail("ContextHub must replace legacy memory injection")
        async def remember_session(self, *args, **kwargs):
            pytest.fail("ContextHub must replace legacy recording")
    runtime.memory = NoLegacyMemory()
    def handler(request):
        messages = json.loads(request.content)["messages"]
        assert "reference data" in messages[0]["content"]
        assert "private recalled preference" in messages[0]["content"]
        assert messages[1:] == [{"role": "user", "content": "old question"},
                                {"role": "assistant", "content": "old answer"},
                                {"role": "user", "content": "current question"}]
        return httpx.Response(200, json=completion("current answer"))
    mock_http(runtime, handler)
    result = await runtime.run("current question", session_id="local:desktop", context_scope="local",
                               workspace=str(tmp_path), include_history=True, record_context=True,
                               run_id="shared-run")
    assert result["ok"] and result["run_id"] == "shared-run"
    assert context.builds[0][1:] == ("local", runtime.config.governance.rules[0], True)
    assert context.records[0][:3] == ("local", "current question", "current answer")
    for event in runtime.bus.history():
        assert event.run_id == "shared-run" and event.session_id == "local:desktop"
        assert event.payload["role"] == "executor"
        assert "private" not in json.dumps(event.payload)
    assert runtime.bus.history(kind=EventKind.llm_result)[0].payload["context"]["sources"]


@pytest.mark.parametrize("role,task_id,record", [("planner", None, True), ("reviewer", None, True),
                                                ("executor", "task-test", True), ("executor", None, False)])
async def test_task_roles_never_record_personal_conversation(runtime, tmp_path, role, task_id, record):
    runtime.context = FakeContext()
    def handler(request):
        messages = json.loads(request.content)["messages"]
        assert len(messages) == 2
        assert "private recalled preference" in messages[0]["content"]
        return httpx.Response(200, json=completion())
    mock_http(runtime, handler)
    assert (await runtime.run("task", workspace=str(tmp_path), role=role, task_id=task_id,
                              record_context=record))["ok"]
    assert not runtime.context.records
    assert not runtime.context.builds[0][-1]


@pytest.mark.parametrize("finish_reason", ["length", "content_filter", "unknown"])
async def test_incomplete_completion_fails_without_context_record(runtime, tmp_path, finish_reason):
    runtime.context = FakeContext()
    body = completion("partial", [tool("write", {"path": "bad", "content": "bad"})])
    body["choices"][0]["finish_reason"] = finish_reason
    mock_http(runtime, lambda request: httpx.Response(200, json=body))
    result = await runtime.run("go", workspace=str(tmp_path), record_context=True)
    assert not result["ok"] and result["usage"]["total_tokens"] == 13
    assert not runtime.context.records and not (tmp_path / "bad").exists()


async def test_independent_role_http_clients_and_profiles(runtime, tmp_path):
    requests = []
    for index, role in enumerate(("planner", "executor", "reviewer")):
        profile = getattr(runtime.config, role)
        profile.model = role + "-model"
        profile.base_url = f"https://{role}.example.test/v1"
        profile.api_key = role + "-key"
        def handler(request, expected_role=role):
            payload = json.loads(request.content)
            assert request.url.host == expected_role + ".example.test"
            assert payload["model"] == expected_role + "-model"
            assert request.headers["authorization"] == "Bearer " + expected_role + "-key"
            requests.append(expected_role)
            return httpx.Response(200, json=completion(expected_role + "-key"))
        runtime.clients[role].client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        result = await runtime.run("go", workspace=str(tmp_path), role=role)
        assert result["ok"] and result["output"] == "[REDACTED]"
    assert len({id(c) for c in runtime.clients.values()}) == 3
    assert runtime.llm is runtime.clients["executor"]
    assert requests == ["planner", "executor", "reviewer"]


async def test_rule_model_override_reuses_primary_client(runtime, tmp_path):
    identity = id(runtime.llm)
    def handler(request):
        assert json.loads(request.content)["model"] == "governed-model"
        return httpx.Response(200, json=completion())
    mock_http(runtime, handler)
    assert (await runtime.run("go", workspace=str(tmp_path), rule=PolicyRule(model="governed-model")))["ok"]
    assert id(runtime.llm) == identity
    runtime.config.executor.base_url = "https://other.example.test/v1"
    result = await runtime.run("go", workspace=str(tmp_path), rule=PolicyRule(model="governed-model"))
    assert not result["ok"] and "primary LLM endpoint" in result["error"]


async def test_role_turn_limit(runtime, tmp_path):
    runtime.config.planner.max_turns = 1
    mock_http(runtime, lambda request: httpx.Response(200, json=completion(None, [tool("read", {"path": "missing"})])))
    result = await runtime.run("go", workspace=str(tmp_path), role="planner")
    assert not result["ok"] and "maximum of 1 turns" in result["error"]
    assert result["usage"]["calls"] == 1


@pytest.mark.parametrize("quota,rule_quota", [(0, 10000), (-1, 10000), (True, 10000), (10, 0)])
async def test_nonpositive_token_budgets_rejected(runtime, tmp_path, quota, rule_quota):
    mock_http(runtime, lambda request: pytest.fail("Invalid budget sent HTTP"))
    result = await runtime.run("go", workspace=str(tmp_path), token_budget=quota,
                               rule=PolicyRule(max_tokens=rule_quota))
    assert not result["ok"] and "positive integers" in result["error"]


@pytest.mark.parametrize("quota,rule_quota", [(1800, 2000), (2000, 1800)])
async def test_quota_reserves_prompt_and_cumulative_turns(runtime, tmp_path, quota, rule_quota):
    from svior.runtime.llm import estimate_tokens
    requests = []
    accounted = 0
    def handler(request):
        nonlocal accounted
        body = json.loads(request.content)
        prompt = estimate_tokens({"messages": body["messages"], "tools": body.get("tools", [])})
        assert accounted + prompt + body["max_completion_tokens"] <= 1800
        requests.append(body)
        response = completion(None, [tool("read", {"path": "missing"})],
                              usage={"prompt_tokens": prompt, "completion_tokens": 40,
                                     "total_tokens": prompt + 40})
        accounted += prompt + 40
        return httpx.Response(200, json=response)
    mock_http(runtime, handler)
    result = await runtime.run("go", workspace=str(tmp_path), token_budget=quota,
                               rule=PolicyRule(max_tokens=rule_quota))
    assert not result["ok"] and "Token budget exhausted" in result["error"]
    assert result["usage"]["calls"] == len(requests) >= 1
    assert result["usage"]["budget_tokens"] <= 1800


async def test_missing_usage_is_estimated_and_budgeted(runtime, tmp_path):
    body = completion("你好世界")
    body.pop("usage")
    mock_http(runtime, lambda request: httpx.Response(200, json=body))
    result = await runtime.run("你好", workspace=str(tmp_path), token_budget=5000)
    assert result["ok"] and result["usage"]["estimated"]
    assert result["usage"]["prompt_tokens"] > 0
    assert result["usage"]["completion_tokens"] >= 4
    assert result["usage"]["total_tokens"] > 4
    event_usage = runtime.bus.history(kind=EventKind.llm_result)[0].payload["usage"]
    assert event_usage["estimated"] and event_usage["total_tokens"] > 0


async def test_prompt_over_token_quota_sends_no_request(runtime, tmp_path):
    mock_http(runtime, lambda request: pytest.fail("Over-quota prompt sent HTTP"))
    result = await runtime.run("中文" * 100, workspace=str(tmp_path), token_budget=100)
    assert not result["ok"] and "Token budget exhausted" in result["error"]
    assert result["usage"]["calls"] == 0


async def test_close_unique_clients_including_alias_replacement(runtime):
    calls = []
    class FakeClient:
        async def close(self):
            calls.append(self)
    fake = FakeClient()
    runtime.llm = fake
    runtime.clients["planner"] = fake
    await runtime.close()
    assert calls == [fake]
