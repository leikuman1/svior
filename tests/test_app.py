"""Application-level integration with a deterministic local HTTP provider."""
import asyncio
import json

import httpx
import pytest

from svior.app import SviorApp
from svior.config import SviorConfig, PolicyRule
from svior.types import ChannelMessage, TaskState


@pytest.fixture
async def app(tmp_path, monkeypatch):
    monkeypatch.delenv("SVIOR_API_KEY", raising=False)
    monkeypatch.delenv("ZHIPU_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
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
    result = await app.save_settings({"llm": {"model": "test-model"}, "data_dir": "bad"})
    assert result["restart_required"]
    assert app.config.llm.model != "test-model"
    assert SviorConfig.load(app.config_path).llm.model == "test-model"


async def test_mock_provider_chat_scoped_memory(app):
    app.config.llm.api_key = "fixture-key"
    async def handler(request):
        payload = json.loads(request.content)
        assert payload["model"]
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "你好，我是 svior。"}}],
                                         "usage": {"prompt_tokens": 10, "completion_tokens": 6, "total_tokens": 16}})
    await app.engine.llm.client.aclose()
    app.engine.llm.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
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
        return httpx.Response(200, json={"choices": [{"message": message}], "usage": {"total_tokens": 10}})

    await app.engine.llm.client.aclose()
    app.engine.llm.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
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
