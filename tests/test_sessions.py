"""Phase 18 persisted conversations through the real SQLite/App/runtime stack."""
import asyncio
import json
import sqlite3

import httpx
import pytest

from svior.app import SviorApp
from svior.config import SviorConfig
from svior.storage import Storage
from svior.types import Task, TaskState, MemoryLayer


@pytest.fixture
async def app(tmp_path, monkeypatch):
    for name in ("SVIOR_API_KEY", "ZHIPU_API_KEY", "OPENAI_API_KEY", "SVIOR_EMBED_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    config = SviorConfig(data_dir=str(tmp_path / "state"))
    path = tmp_path / "config.json"
    config.save(path)
    instance = SviorApp(str(path))
    await instance.start()
    yield instance
    await instance.stop()


async def wait_until(predicate):
    async with asyncio.timeout(8):
        while not await predicate():
            await asyncio.sleep(.01)


async def request_done(app, sid):
    items = (await app.session_requests(sid))["items"]
    return bool(items) and all(r["state"] in {"completed", "failed", "interrupted"} for r in items)


def completion(content):
    return httpx.Response(200, json={"id": "mock", "object": "chat.completion", "created": 1,
        "model": "mock", "choices": [{"index": 0, "finish_reason": "stop", "message": {
        "role": "assistant", "content": content}}], "usage": {"total_tokens": 10}})


async def install_provider(app, provider):
    app.config.llm.api_key = "test-only-key"
    for client in app.engine.clients.values():
        await client.client.aclose()
        client.client = httpx.AsyncClient(transport=httpx.MockTransport(provider))


async def test_legacy_migration_on_nonempty_old_database(tmp_path):
    path = tmp_path / "old.db"
    connection = sqlite3.connect(path)
    connection.executescript("""
        CREATE TABLE messages(id INTEGER PRIMARY KEY AUTOINCREMENT,ts REAL NOT NULL,
            channel TEXT NOT NULL,chat_id TEXT NOT NULL,sender_id TEXT NOT NULL,direction TEXT NOT NULL,
            text TEXT NOT NULL DEFAULT '',msg_key TEXT,raw TEXT NOT NULL DEFAULT '{}');
        INSERT INTO messages(ts,channel,chat_id,sender_id,direction,text) VALUES
            (1,'local','desktop','user','in','old message'), (1,'qq','42','42','in','remote');
    """)
    connection.close()
    storage = Storage(path)
    await storage.init()
    task = Task(goal="old task", session_id="local", origin={"channel": "local", "chat_id": "desktop"})
    await storage.upsert_task(task)
    for _ in range(2):
        await storage.close()
        await storage.init()
        page = await storage.list_sessions()
        assert len(page["items"]) == 1
        assert page["items"][0]["id"] == "legacy"
        assert page["items"][0]["runtime_session_id"] == "local"
        messages = (await storage.message_page("local", "desktop"))["items"]
        assert messages[0]["id"] == 1 and messages[0]["text"] == "old message"
        assert messages[0]["run_id"] is None
        assert (await storage.paged_tasks("local"))["items"][0].id == task.id
    await storage.close()


async def test_session_crud_titles_paging_and_validation(app):
    a, b = await app.create_session(), await app.create_session()
    assert a["runtime_session_id"] == "local:web:" + a["id"]
    assert a["title"] == "新对话" and a["active_requests"] == 0
    before = a["updated_at"]
    renamed = await app.rename_session(a["id"], "Chosen title")
    assert renamed["updated_at"] == before and renamed["title_source"] == "manual"
    # Equal timestamps must use IDs to cross page boundaries.
    await app.storage._run(lambda c: c.execute("UPDATE web_sessions SET updated_at=5"))
    all_ids, cursor = [], ""
    while True:
        page = await app.list_sessions(cursor, 1)
        all_ids.extend(item["id"] for item in page["items"])
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert all_ids == sorted(["legacy", a["id"], b["id"]], reverse=True)
    with pytest.raises(LookupError):
        await app.chat("hello", "absent", "request")
    with pytest.raises(ValueError):
        await app.rename_session(a["id"], " \n")
    with pytest.raises(ValueError):
        await app.list_sessions("bad-cursor")
    with pytest.raises(ValueError):
        await app.session_messages(a["id"], before=-1)
    with pytest.raises(ValueError):
        await app.list_sessions(limit=101)
    await app.chat("first text", a["id"], "title-test")
    await wait_until(lambda: request_done(app, a["id"]))
    assert (await app.storage.get_session(a["id"]))["title"] == "Chosen title"


async def test_real_provider_transactional_duplicate_full_reply_and_active_guard(app):
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []
    async def provider(request):
        calls.append(json.loads(request.content))
        entered.set()
        await release.wait()
        return completion("完整结果" * 2500)
    await install_provider(app, provider)
    session = await app.create_session()
    sid = session["id"]
    results = await asyncio.gather(*(app.chat("one message", sid, "same-id") for _ in range(8)))
    await entered.wait()
    assert len({r["request_id"] for r in results}) == 1
    assert sum(not r["duplicate"] for r in results) == 1
    request = (await app.session_requests(sid))["items"][0]
    assert request["state"] == "running" and request["run_id"]
    with pytest.raises(ValueError, match="正在执行"):
        await app.chat("another", sid, "another-id")
    with pytest.raises(ValueError, match="不同"):
        await app.chat("different", sid, "same-id")
    release.set()
    await wait_until(lambda: request_done(app, sid))
    messages = (await app.session_messages(sid))["items"]
    assert len(messages) == 2 and len(calls) == 1
    assert messages[0]["id"] == results[0]["message_id"]
    assert messages[0]["request_id"] == messages[1]["request_id"] == results[0]["request_id"]
    assert messages[0]["run_id"] == messages[1]["run_id"] == request["run_id"]
    assert messages[1]["text"] == "完整结果" * 2500
    assert messages[1]["state"] == "completed"
    replay = await app.chat("one message", sid, "same-id")
    assert replay["duplicate"] and replay["state"] == "completed" and len(calls) == 1
    assert (await app.storage.get_session(sid))["title"] == "one message"


async def test_paged_history_exceeds_100_with_same_timestamps(app):
    sid = (await app.create_session())["id"]
    route = "web:" + sid
    for index in range(237):
        await app.storage.add_message("local", route, "u", "in", str(index), ts=10)
    ids, texts, cursor = [], [], 0
    while True:
        page = await app.session_messages(sid, cursor, 31)
        assert [x["id"] for x in page["items"]] == sorted(x["id"] for x in page["items"])
        ids = [x["id"] for x in page["items"]] + ids
        texts = [x["text"] for x in page["items"]] + texts
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert len(ids) == len(set(ids)) == 237
    assert texts == [str(i) for i in range(237)]
    assert not (await app.session_messages("legacy"))["items"]


async def test_web_context_isolation_shared_profile_and_qq_unchanged(app):
    seen = []
    async def provider(request):
        seen.append(json.loads(request.content))
        return completion("answer:" + seen[-1]["messages"][-1]["content"])
    await install_provider(app, provider)
    a, b = await app.create_session(), await app.create_session()
    await app.add_memory("请使用中文回复")
    await app.context.record("local", "legacy secret", "legacy answer")
    await app.chat("A secret", a["id"], "a1")
    await wait_until(lambda: request_done(app, a["id"]))
    await app.chat("B question", b["id"], "b1")
    await wait_until(lambda: request_done(app, b["id"]))
    encoded = json.dumps(seen[-1], ensure_ascii=False)
    assert "请使用中文回复" in encoded and "A secret" not in encoded and "legacy secret" not in encoded
    await app.add_memory("以后请始终简短回复", layer="preference")
    built = await app.context.build("question", b["runtime_session_id"])
    assert "以后请始终简短回复" in built["system"]
    assert len(built["messages"]) == 2 and built["messages"][0]["content"] == "B question"
    await app.memory.add("A private task", MemoryLayer.task_summary, a["runtime_session_id"])
    built = await app.context.build("A private task", b["runtime_session_id"])
    assert "A private task" not in built["system"]
    await app.bind_identity("feishu", "ou_owner42")
    from svior.types import ChannelMessage
    assert await app.context.resolve_scope(ChannelMessage(channel="feishu", chat_id="oc_p2p_42", sender_id="ou_owner42")) == "local"
    assert await app.context.resolve_scope(ChannelMessage(channel="feishu", chat_id="oc_grp_42", sender_id="ou_owner42", is_group=True)) == "feishu:g:oc_grp_42"
    assert (await app.context.snapshot("local"))["history_turns"] == 1


async def test_restart_interrupts_persisted_acceptance_without_replay(app):
    session = await app.create_session()
    queued, created = await app.storage.accept_chat(session["id"], "do not replay side effects", "persisted")
    assert created
    await app.stop()
    restarted = SviorApp(str(app.config_path))
    try:
        await restarted.start()
        calls = []
        async def provider(request):
            calls.append(request)
            return completion("new request only")
        await install_provider(restarted, provider)
        requests = (await restarted.session_requests(session["id"]))["items"]
        assert requests[0]["state"] == "interrupted"
        duplicate = await restarted.chat("do not replay side effects", session["id"], "persisted")
        assert duplicate["request_id"] == queued["id"] and duplicate["duplicate"]
        assert not calls
        assert (await restarted.storage.get_session(session["id"]))["title"] == "do not replay side effects"
        await restarted.chat("explicit new retry", session["id"], "retry")
        await wait_until(lambda: request_done(restarted, session["id"]))
        assert len(calls) == 1
    finally:
        await restarted.stop()


async def test_failed_request_real_error_and_event_association(app):
    sid = (await app.create_session())["id"]
    accepted = await app.chat("no credentials", sid, "failed")
    await wait_until(lambda: request_done(app, sid))
    request = (await app.session_requests(sid))["items"][0]
    assert request["state"] == "failed" and "API key" in request["error"]
    assert request["run_id"]
    matching = [e for e in app.bus.history() if e.run_id == request["run_id"]]
    assert matching and all(e.payload["request_id"] == accepted["request_id"] for e in matching)
    assert all(e.payload["web_session_id"] == sid for e in matching)


async def test_actual_tool_approval_tracks_request_run_and_resolves(app):
    sid = (await app.create_session())["id"]
    async def provider(request):
        payload = json.loads(request.content)
        if any(m["role"] == "tool" for m in payload["messages"]):
            return completion("approval handled")
        return httpx.Response(200, json={"id": "approval", "object": "chat.completion", "created": 1,
            "model": "mock", "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
                "role": "assistant", "content": None, "tool_calls": [{"id": "shell-approval", "type": "function",
                "function": {"name": "bash", "arguments": '{"command":"unused because denied"}'}}]}}],
            "usage": {"total_tokens": 10}})
    await install_provider(app, provider)
    accepted = await app.chat("requires approval", sid, "approval")
    async def waiting():
        return (await app.session_requests(sid))["items"][0]["state"] == "waiting_approval"
    await wait_until(waiting)
    pending = app.engine.approvals.pending()
    request = (await app.session_requests(sid))["items"][0]
    assert len(pending) == 1 and pending[0].run_id == request["run_id"]
    assert pending[0].session_id == "local:web:" + sid
    session = next(s for s in (await app.list_sessions())["items"] if s["id"] == sid)
    assert session["pending_approvals"] == 1 and session["active_requests"] == 1
    other = (await app.create_session())["id"]
    assert not await app.resolve_approval(pending[0].id, True, web_session=other)
    assert await app.resolve_approval(pending[0].id, False, web_session=sid)
    await wait_until(lambda: request_done(app, sid))
    assert (await app.session_requests(sid))["items"][0]["state"] == "completed"
    events = [e for e in app.bus.history() if e.kind.value.startswith("approval_")]
    assert events and all(e.payload["request_id"] == accepted["request_id"] for e in events)
    assert not await app.resolve_approval(pending[0].id, True)


async def test_web_auto_audits_builtin_listing_without_shell(app, monkeypatch):
    from svior.runtime.tools import ToolRunner

    async def shell(*args, **kwargs):
        pytest.fail("Auto must not start a shell")

    seen_models = []

    async def provider(request):
        payload = json.loads(request.content)
        seen_models.append(payload["model"])
        tool_results = [m for m in payload["messages"] if m["role"] == "tool"]
        if tool_results:
            assert json.loads(tool_results[0]["content"])["output"].startswith("exit_code=0\n")
            return completion("workspace listed")
        return httpx.Response(200, json={"id": "auto", "object": "chat.completion", "created": 1,
            "model": "mock", "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
                "role": "assistant", "content": None, "tool_calls": [{"id": "auto-list", "type": "function",
                "function": {"name": "bash", "arguments": '{"command":"ls"}'}}]}}],
            "usage": {"total_tokens": 10}})

    monkeypatch.setattr(ToolRunner, "shell", shell)
    await install_provider(app, provider)
    await app.save_settings({"llm": {"model": "live-test-model", "api_key": "test-only-key"},
                             "governance": {"auto_mode": True}})
    sid = (await app.create_session())["id"]
    accepted = await app.chat("List workspace entries", sid, "auto")
    await wait_until(lambda: request_done(app, sid))
    assert (await app.session_requests(sid))["items"][0]["state"] == "completed"
    assert seen_models == ["live-test-model", "live-test-model"]
    events = [e for e in await app.storage.recent_events(limit=100)
              if e.payload.get("request_id") == accepted["request_id"]]
    assert not any(e.kind.value.startswith("approval_") for e in events)
    decision, = [e for e in events if e.kind.value == "tool_decision"]
    assert decision.payload["decision_source"] == "auto_rule"
    assert decision.payload["web_session_id"] == sid


async def test_stopping_active_chat_interrupts_and_does_not_replay(app):
    sid = (await app.create_session())["id"]
    entered = asyncio.Event()
    async def provider(request):
        entered.set()
        await asyncio.Event().wait()
    await install_provider(app, provider)
    accepted = await app.chat("pending provider call", sid, "pending")
    await entered.wait()
    await app.stop()
    restarted = SviorApp(str(app.config_path))
    try:
        await restarted.start()
        request = (await restarted.session_requests(sid))["items"][0]
        assert request["id"] == accepted["request_id"] and request["state"] == "interrupted"
        assert request["run_id"]
        assert restarted._chat_count == 0 and not restarted._active_chats
    finally:
        await restarted.stop()


async def test_slash_task_attaches_origin_and_message(app):
    await app.orchestrator.stop()
    sid = (await app.create_session())["id"]
    await app.chat("/task task from conversation", sid, "slash")
    await wait_until(lambda: request_done(app, sid))
    task = (await app.session_tasks(sid))["items"][0]
    assert task["session_id"] == "local:web:" + sid and task["origin"]["chat_id"] == "web:" + sid
    messages = (await app.session_messages(sid))["items"]
    assert len(messages) == 2 and all(m["task_id"] == task["id"] for m in messages)


async def test_session_task_sql_paging_global_sources_and_delivery_dedup(app):
    a, b = await app.create_session(), await app.create_session()
    # Stop workers while populating enough genuine task rows to exceed the old snapshot cap.
    await app.orchestrator.stop()
    for index in range(112):
        task = Task(id=f"fixture-{index:04}", goal=str(index), session_id=a["runtime_session_id"],
                    origin={"channel": "local", "chat_id": "web:" + a["id"]}, created_at=5,
                    state=TaskState.accepted, result={"output": "result-" + str(index)})
        await app.storage.upsert_task(task)
    remote = Task(goal="QQ", session_id="qq:u:42", origin={"channel": "qq", "chat_id": "42"}, state=TaskState.accepted)
    await app.storage.upsert_task(remote)
    ids, cursor = [], ""
    while True:
        page = await app.session_tasks(a["id"], cursor, 17)
        ids.extend(t["id"] for t in page["items"])
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert len(ids) == len(set(ids)) == 112
    assert not (await app.session_tasks(b["id"]))["items"]
    assert (await app.all_tasks(limit=1))["items"][0]["id"] == remote.id
    await app._deliver_task("fixture-0001")
    # Simulate crash after the message was committed but before the delivered marker.
    await app.storage.kv_set("task-delivered:fixture-0001", "")
    await app.storage.kv_set("task-delivery-pending:fixture-0001", "{}")
    await app._deliver_task("fixture-0001")
    messages = (await app.session_messages(a["id"]))["items"]
    assert sum(m["task_id"] == "fixture-0001" for m in messages) == 1
    assert not (await app.session_messages(b["id"]))["items"]
    first = await app.create_task("goal", session_id=a["id"], dedupe_key="same")
    duplicate = await app.create_task("goal", session_id=a["id"], dedupe_key="same")
    other = await app.create_task("goal", session_id=b["id"], dedupe_key="same")
    assert first["id"] == duplicate["id"] != other["id"]
    assert other["origin"]["chat_id"] == "web:" + b["id"]
