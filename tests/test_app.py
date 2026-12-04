"""Application-level integration with a deterministic local HTTP provider."""
import asyncio
import json

import httpx
import pytest

from svior.app import SviorApp
from svior.config import SviorConfig, PolicyRule
from svior.types import ChannelMessage, Event, EventKind, TaskState


@pytest.fixture
async def app(tmp_path, monkeypatch):
    monkeypatch.delenv("SVIOR_API_KEY", raising=False)
    monkeypatch.delenv("ZHIPU_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("SVIOR_EMBED_API_KEY", raising=False)
    monkeypatch.setenv("LANGSMITH_TRACING", "false")
    monkeypatch.setenv("LANGCHAIN_TRACING_V2", "false")
    async def offline(request):
        return httpx.Response(503, json={"error": "test provider is offline"})
    original_init = httpx.AsyncClient.__init__
    def isolated_client(self, *args, **kwargs):
        kwargs.setdefault("transport", httpx.MockTransport(offline))
        original_init(self, *args, **kwargs)
    monkeypatch.setattr(httpx.AsyncClient, "__init__", isolated_client)
    config = SviorConfig(data_dir=str(tmp_path / "state"))
    path = tmp_path / "settings.json"
    config.save(path)
    instance = SviorApp(str(path))
    await instance.start()
    yield instance
    await instance.stop()


async def wait_for(predicate, timeout=3):
    async with asyncio.timeout(timeout):
        while not await predicate():
            await asyncio.sleep(.02)


async def test_empty_start_and_no_key_chat(app):
    assert (await app.snapshot())["tasks"] == []
    await app.chat("你好")

    async def replied():
        return len(await app.storage.recent_messages("local", "desktop")) >= 2
    await wait_for(replied)
    snapshot = await app.snapshot()
    assert snapshot["messages"][-1]["direction"] == "out"
    assert "API" in snapshot["messages"][-1]["text"]
    assert snapshot["napcat_status"] == "disabled"


async def test_local_memory_and_settings_restart(app):
    record = await app.add_memory("请使用中文回复")
    snapshot = await app.snapshot()
    assert snapshot["memories"][0]["id"] == record["id"]
    assert snapshot["memories"][0]["scope"] == "local"
    await app.revoke_memory(record["id"])
    assert not (await app.snapshot())["memories"]
    result = await app.save_settings({"llm": {"model": "test-model"}})
    assert not result["restart_required"]
    assert app.config.llm.model == "test-model"
    assert SviorConfig.load(app.config_path).llm.model == "test-model"


async def test_settings_apply_immediately_and_validate(app):
    result = await app.save_settings({"identity": {"name": "即时生效"},
                                      "context": {"recent_turns": 9},
                                      "governance": {"auto_mode": True}})
    assert result["ok"] and result["revision"] > 0
    assert result["restart_required"] == []
    assert app.config.identity.name == "即时生效"
    assert app.config.context.recent_turns == 9
    assert app.config.governance.auto_mode is True
    events = await app.storage.recent_events(limit=20)
    assert any(e.kind.value == "config_updated" for e in events)
    assert all("secret" not in str(e.payload).lower() for e in events)

    before = app.config.identity.name
    with pytest.raises(ValueError):
        await app.save_settings({"identity": {"name": "bad"}, "context": {"recent_turns": -1}})
    assert app.config.identity.name == before
    with pytest.raises(ValueError):
        await app.save_settings({"data_dir": "elsewhere"})
    assert SviorConfig.load(app.config_path).identity.name == before


async def test_mock_provider_chat_scoped_memory(app):
    app.config.llm.api_key = "fixture-key"
    async def handler(request):
        payload = json.loads(request.content)
        assert payload["model"]
        return httpx.Response(200, json={"id": "chatcmpl-chat", "object": "chat.completion",
            "created": 1, "model": payload["model"], "choices": [{"index": 0, "finish_reason": "stop",
            "message": {"role": "assistant", "content": "你好，我是 svior。"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 6, "total_tokens": 16}})
    for client in app.engine.clients.values():
        await client.client.aclose()
        client.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    await app.chat("你好")
    async def replied():
        return any(x["direction"] == "out" for x in await app.storage.recent_messages("local", "desktop"))
    await wait_for(replied)
    snapshot = await app.snapshot()
    assert snapshot["messages"][-1]["text"] == "你好，我是 svior。"
    assert snapshot["status"]["token_total"] == 16
    assert await app.memory.context("你好", scope="qq:u:1") == ""


async def test_qq_default_cannot_spawn(app):
    replies = []
    async def send(chat_id, text):
        replies.append(text)
    app.napcat.send = send
    await app._on_message(ChannelMessage(channel="qq", chat_id="g:123", sender_id="42", text="/task change files", is_group=True))
    async def replied():
        return bool(replies)
    await wait_for(replied)
    assert "权限" in replies[0]
    assert not await app.storage.list_tasks()


async def test_task_without_credentials_fails_honestly(app):
    task = await app.create_task("构建测试文件")
    async def finished():
        record = await app.storage.get_task(task["id"])
        return record.state in {TaskState.failed, TaskState.takeover, TaskState.cancelled}
    await wait_for(finished)
    record = await app.storage.get_task(task["id"])
    assert record.state != TaskState.accepted


async def test_full_task_provider_tools_verification_and_receipt(app):
    app.config.llm.api_key = "fixture-key"

    async def handler(request):
        payload = json.loads(request.content)
        messages = payload["messages"]
        role = messages[0]["content"]
        if "Svior's planner" in role:
            message = {"role": "assistant", "content": json.dumps({"steps": ["Write report.txt"], "artifacts": ["report.txt"]})}
        elif "Svior's reviewer" in role:
            message = {"role": "assistant", "content": '{"verdict":"accept","reason":"Report hash and content verified"}'}
        elif any(m["role"] == "tool" for m in messages):
            message = {"role": "assistant", "content": "Created report.txt with the requested content."}
        else:
            message = {"role": "assistant", "content": None, "tool_calls": [{"id": "write-1", "type": "function", "function": {
                "name": "write", "arguments": json.dumps({"path": "report.txt", "content": "svior integration evidence"})}}]}
        return httpx.Response(200, json={"id": "chatcmpl-task", "object": "chat.completion",
            "created": 1, "model": payload["model"], "choices": [{"index": 0,
            "finish_reason": "tool_calls" if message.get("tool_calls") else "stop", "message": message}],
            "usage": {"total_tokens": 10}})

    for client in app.engine.clients.values():
        await client.client.aclose()
        client.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    task = await app.create_task("Write report.txt", acceptance=["report.txt contains svior integration evidence"])

    async def delivered():
        return bool(await app.storage.kv_get(f"task-delivered:{task['id']}"))
    try:
        await wait_for(delivered, timeout=5)
    except TimeoutError:
        pytest.fail(json.dumps(await app.snapshot(), ensure_ascii=False, indent=2))
    record = await app.storage.get_task(task["id"])
    assert record.state == TaskState.accepted, json.dumps(record.result, ensure_ascii=False)
    assert (app.data_dir / "workspaces" / task["id"] / "report.txt").read_text("utf-8") == "svior integration evidence"
    runs = await app.storage.list_runs(task["id"])
    assert runs[0].artifacts[0].sha256
    assert any(r["status"] == "delivered" for r in await app.storage.recent_receipts())


async def test_export_records(app, tmp_path):
    await app.chat("测试")
    await asyncio.sleep(.1)
    target = tmp_path / "events.jsonl"
    result = await app.export_events(str(target))
    assert result["ok"] and target.exists()
    for line in target.read_text("utf-8").splitlines():
        assert json.loads(line)["kind"]


async def install_provider(app, handler):
    app.config.llm.api_key = "test-local-provider"
    for client in app.engine.clients.values():
        await client.client.aclose()
        client.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))


def completion(content, tokens=10):
    return httpx.Response(200, json={"id": "chatcmpl-test", "object": "chat.completion",
        "created": 1, "model": "test-model", "choices": [{"index": 0,
        "finish_reason": "stop", "message": {"role": "assistant", "content": content}}],
        "usage": {"total_tokens": tokens}})


async def test_history_preferences_and_identity_survive_app_restart(app):
    seen = []
    await app.add_memory("以后请始终使用中文回复", layer="preference")
    async def provider(request):
        if request.url.path.endswith("/embeddings"):
            return httpx.Response(200, json={"data": [{"embedding": [1.0, .5]}]})
        seen.append(json.loads(request.content))
        return completion("好的，已记住。")
    await install_provider(app, provider)
    await app.chat("以后请始终使用中文回复")
    async def remembered():
        return (await app.context.snapshot())["history_turns"] == 1
    await wait_for(remembered)
    identity = (await app.snapshot())["identity"]["id"]
    await app.stop()
    restarted = SviorApp(str(app.config_path))
    try:
        await restarted.start()
        await install_provider(restarted, provider)
        await restarted.chat("继续昨天的计划")
        async def resumed():
            return (await restarted.context.snapshot())["history_turns"] == 2
        await wait_for(resumed)
        assert (await restarted.snapshot())["identity"]["id"] == identity
        messages = seen[-1]["messages"]
        assert any(m["role"] == "user" and m["content"] == "以后请始终使用中文回复" for m in messages)
        assert "Resident user preferences" in messages[0]["content"]
        assert "以后请始终使用中文回复" in messages[0]["content"]
    finally:
        await restarted.stop()


async def test_owner_binding_shares_context_without_tool_or_group_grants(app):
    await app.add_memory("owner-private-preference")
    await app.bind_identity("qq", "42")
    seen = []
    async def provider(request):
        if request.url.path.endswith("/embeddings"):
            return httpx.Response(200, json={"data": [{"embedding": [1.0, .5]}]})
        seen.append(json.loads(request.content))
        return completion("received")
    await install_provider(app, provider)
    async def send(chat_id, text):
        return None
    app.napcat.send = send
    private = ChannelMessage(channel="qq", chat_id="42", sender_id="42", text="hello")
    await app._on_message(private)
    async def first_done():
        return app._chat_count == 0
    await wait_for(first_done)
    assert "owner-private-preference" in seen[-1]["messages"][0]["content"]
    assert {t["function"]["name"] for t in seen[-1]["tools"]} <= {"read", "glob", "grep"}
    await app._on_message(ChannelMessage(channel="qq", chat_id="g:123", sender_id="42", text="hello", is_group=True))
    await wait_for(first_done)
    assert "owner-private-preference" not in seen[-1]["messages"][0]["content"]
    assert (await app.context.snapshot("qq:g:123"))["history_turns"] == 1


async def test_qq_approval_bypasses_busy_session_lock_and_slots(app):
    from svior.types import ApprovalRequest
    app.config.napcat.admin_users = ["42"]
    request = ApprovalRequest(session_id="qq:u:42", kind="bash", summary="approved command")
    waiting = asyncio.create_task(app.engine.approvals.request(request, lambda: asyncio.sleep(0)))
    await asyncio.sleep(0)
    lock = app._session_locks.setdefault("qq:u:42", asyncio.Lock())
    await lock.acquire()
    for _ in range(4):
        await app._chat_slots.acquire()
    async def send(chat_id, text):
        return None
    app.napcat.send = send
    try:
        await app._on_message(ChannelMessage(channel="qq", chat_id="42", sender_id="42", text=f"/approve {request.id}"))
        assert await asyncio.wait_for(waiting, 1)
    finally:
        lock.release()
        for _ in range(4):
            app._chat_slots.release()


async def test_separate_settings_saves_preserve_previous_changes(app):
    result = await app.save_settings({"embedding": {"model": "embed-custom"}, "planner": {"model": "plan-custom"}})
    assert result["restart_required"] == ["embedding.model"]
    assert result["applied"] == ["planner"]
    result = await app.save_settings({"exploration": {"goal": "bounded local analysis"}})
    assert result["restart_required"] == ["embedding.model"]
    saved = SviorConfig.load(app.config_path)
    assert saved.embedding.model == "embed-custom"
    assert saved.planner.model == "plan-custom"
    assert saved.exploration.goal == "bounded local analysis"
    assert app.config.embedding.model != "embed-custom"
    assert app.settings_view()[0].embedding.model == "embed-custom"
    with pytest.raises(ValueError):
        await app.save_settings({"governance": {"rules": [{"match": "user:42", "max_tokens": 0}]}})


async def test_settings_revision_and_secret_rotation(app, monkeypatch):
    from httpx import ASGITransport, AsyncClient
    from svior.web import create_server

    fallback = 'phase19-environment-example'
    first_key, second_key = 'phase19-key-before-rotation', 'phase19-key-after-rotation'
    monkeypatch.setenv('SVIOR_API_KEY', fallback)
    async with AsyncClient(transport=ASGITransport(app=create_server(app)), base_url='http://test') as http:
        initial = (await http.get('/api/config')).json()
        assert initial['llm']['api_key_configured'] is True
        revision = initial['_revision']
        replies = await asyncio.gather(*(
            http.post('/api/settings', json={'_revision': revision, 'llm': {'model': model}})
            for model in ('one-model', 'other-model')
        ))
        assert sorted(reply.status_code for reply in replies) == [200, 400]
        assert SviorConfig.load(app.config_path).llm.api_key == ''
        for key in (first_key, second_key):
            response = await http.post('/api/settings', json={'llm': {'api_key': key}})
            assert response.status_code == 200
        await app.bus.publish(Event(EventKind.log, {"text": " ".join((fallback, first_key, second_key))}))
        snapshot = await http.get('/api/snapshot')
        assert all(key not in snapshot.text for key in (fallback, first_key, second_key))
        assert '[已隐藏]' in snapshot.text
        assert 'no-store' in (await http.get('/api/config')).headers['cache-control']


async def test_inherited_embedding_endpoint_change_uses_lexical_fallback(app):
    from svior.embedding import EmbeddingError

    original = app.config.llm.base_url
    result = await app.save_settings({'llm': {'base_url': 'https://phase19.example/v1'}})
    assert result['applied'] == ['llm']
    assert result['restart_required'] == ['embedding.base_url (继承主模型)']
    assert app.config.llm.base_url != original
    assert app.embedding.status['state'] == 'waiting_for_restart'
    with pytest.raises(EmbeddingError, match='pending restart'):
        await app.embedding('example')
    result = await app.save_settings({'llm': {'base_url': original}})
    assert not result['restart_required']
    assert not app.embedding.waiting_for_restart


async def test_exploration_real_runtime_roles_artifact_and_budget(app):
    app.config.exploration.enabled = True
    app.config.exploration.goal = "Test local report generation"
    app.config.exploration.max_tokens_per_day = 100000
    app.config.exploration.max_tasks_per_day = 2
    app.config.exploration.interval_seconds = 86400
    seen_roles = []
    proposal = {"question": "Can we write evidence?", "hypothesis": "A report can record evidence",
                "experiment": "Write result.txt with observed evidence", "acceptance": ["report contains evidence"],
                "expected_artifacts": ["result.txt"]}
    async def provider(request):
        if request.url.path.endswith("/embeddings"):
            return httpx.Response(200, json={"data": [{"embedding": [1.0, .5]}]})
        payload = json.loads(request.content)
        messages = payload["messages"]
        role = messages[0]["content"]
        seen_roles.append(role)
        assert "bash" not in {t["function"]["name"] for t in payload["tools"]}
        if "USER CHARTER" in messages[-1]["content"]:
            return completion(json.dumps(proposal))
        if "Svior's planner" in role:
            return completion('{"steps":["Write result.txt"],"artifacts":[]}')
        if "Svior's reviewer" in role:
            return completion('{"verdict":"accept","reason":"Evidence exists"}')
        if any(m["role"] == "tool" for m in messages):
            return completion("Created evidence report")
        return httpx.Response(200, json={"id": "chatcmpl-exploration", "object": "chat.completion",
            "created": 1, "model": payload["model"], "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
            "role": "assistant", "content": None, "tool_calls": [{"id": "evidence-write", "type": "function",
            "function": {"name": "write", "arguments": json.dumps({"path": "result.txt", "content": "observed evidence"})}}]}}],
            "usage": {"total_tokens": 10}})
    await install_provider(app, provider)
    generated = await app.propose_exploration()
    assert generated["ok"], generated
    assert not await app.storage.list_tasks()
    approved = await app.approve_exploration(generated["proposal"]["id"])
    assert approved["ok"], approved
    async def finished():
        task = await app.storage.get_task(approved["task_id"])
        return task.state in {TaskState.accepted, TaskState.failed, TaskState.cancelled, TaskState.takeover}
    await wait_for(finished, 5)
    task = await app.storage.get_task(approved["task_id"])
    assert task.state == TaskState.accepted, task.result
    assert (app.data_dir / "workspaces" / task.id / "result.txt").read_text("utf-8") == "observed evidence"
    snapshot = await app.exploration.snapshot()
    assert snapshot["proposals"][0]["tokens_used"] > 0
    assert any("Svior's reviewer" in r for r in seen_roles)
    assert (await app.context.snapshot())["history_turns"] == 0


async def test_terminal_delivery_replays_after_restart_without_event(app):
    from svior.types import Task
    task = Task(title="Recovered result", goal="persisted task", state=TaskState.accepted,
                result={"output": "verified evidence"}, session_id="local",
                origin={"channel": "local", "chat_id": "desktop", "sender_id": "local-user"})
    await app.stop()
    await app.storage.init()
    await app.storage.upsert_task(task)
    await app.storage.close()
    restarted = SviorApp(str(app.config_path))
    try:
        await restarted.start()
        async def delivered():
            return bool(await restarted.storage.kv_get(f"task-delivered:{task.id}"))
        await wait_for(delivered)
        messages = await restarted.storage.recent_messages("local", "desktop")
        assert sum("verified evidence" in m["text"] for m in messages) == 1
        await restarted._deliver_task(task.id)
        messages = await restarted.storage.recent_messages("local", "desktop")
        assert sum("verified evidence" in m["text"] for m in messages) == 1
    finally:
        await restarted.stop()


async def test_default_embedding_client_is_wired_to_memory(app):
    calls = []
    app.config.embedding.api_key = "{{SECRET_tcfbjg9r}}"
    async def embeddings(request):
        assert request.url.path.endswith("/embeddings")
        calls.append(json.loads(request.content))
        return httpx.Response(200, json={"data": [{"embedding": [1.0, .25, .5]}]})
    app.embedding._client = httpx.AsyncClient(transport=httpx.MockTransport(embeddings))
    record = await app.add_memory("Always use the user's chosen language")
    assert calls and calls[0]["model"] == app.config.embedding.model
    stored = await app.storage.all_embeddings()
    assert any(item[0].id == record["id"] for item in stored)
    assert (await app.snapshot())["embedding"]["state"] == "ready"


async def test_second_hub_instance_rejected_until_first_stops(app):
    second = SviorApp(str(app.config_path))
    with pytest.raises(RuntimeError, match="另一个"):
        await second.start()
    assert app.running
    await app.stop()
    try:
        await second.start()
        assert second.running
    finally:
        await second.stop()
