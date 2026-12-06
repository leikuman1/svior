"""Real Deep Agents graphs, mocked SDK transport, no external provider calls."""
import asyncio
import json

import httpx
import pytest

from svior.bus import EventBus
from svior.config import PolicyRule, SviorConfig
from svior.runtime import RuntimeEngine
from svior.runtime.tools import ToolRunner
from svior.storage import Storage
from svior.types import EventKind


def response(text=None, calls=None):
    return httpx.Response(200, json={"id": "chat-framework", "object": "chat.completion",
        "created": 0, "model": "framework-test", "choices": [{"index": 0,
        "finish_reason": "tool_calls" if calls else "stop", "message": {
            "role": "assistant", "content": text, "tool_calls": calls or []}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13}})


def call(name, args, id):
    return {"id": id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


@pytest.fixture
async def engine(tmp_path):
    config = SviorConfig()
    config.llm.api_key = "fake-framework-key"
    config.llm.max_turns = 16
    config.data_dir = str(tmp_path)
    runtime = RuntimeEngine(config, EventBus(), Storage(tmp_path / "unused.db"))
    yield runtime
    await runtime.close()
    await runtime.bus.close()


@pytest.mark.parametrize("name,args", [
    ("execute", {"command": "unsafe"}), ("task", {"description": "bypass"}),
    ("read_file", {"file_path": "/private"}), ("write_file", {"file_path": "/bad", "content": "bad"}),
    ("ls", {"path": "/"}), ("delete", {"file_path": "/private"}),
])
async def test_builtin_attempts_denied_in_graph(engine, tmp_path, monkeypatch, name, args):
    requests = []
    def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        assert {t["function"]["name"] for t in body["tools"]} == {"read", "write", "edit", "glob", "grep", "bash"}
        if len(requests) == 1:
            return response(calls=[call(name, args, "unsafe")])
        results = [m for m in body["messages"] if m["role"] == "tool"]
        assert results and all(json.loads(m["content"])["ok"] is False for m in results)
        return response("denied")
    async def fail(*args, **kwargs):
        pytest.fail("Forbidden builtin reached workspace tool runner")
    monkeypatch.setattr(ToolRunner, "execute", fail)
    engine.llm.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    result = await engine.run("go", workspace=str(tmp_path))
    assert result["ok"] and result["output"] == "denied"
    assert not engine.approvals.pending()
    assert engine.bus.history(kind=EventKind.tool_result)[0].payload["ok"] is False


async def test_framework_compaction_is_metered_and_run_private(engine, tmp_path):
    engine.config.llm.max_context_chars = 12000
    (tmp_path / "data.txt").write_text("evidence " * 300, encoding="utf-8")
    summaries = []
    normal_calls = []
    def handler(request):
        body = json.loads(request.content)
        messages = body["messages"]
        if messages[-1]["role"] == "user" and "approaching the context window limit" in str(messages[-1].get("content", "")):
            # Prefix-preserving compaction MUST keep original system prompt and bound tools!
            assert messages[0]["role"] == "system"
            assert messages[0]["content"].startswith("<identity>\nYou are Svior,")
            assert body.get("tools")
            summaries.append(body)
            return response("User requested inspection; prior reads found evidence.")
        normal_calls.append(body)
        if len(normal_calls) < 9:
            return response(calls=[call("read", {"path": "data.txt"}, f"read-{len(normal_calls)}")])
        return response("complete")
    engine.llm.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    result = await engine.run("Inspect evidence repeatedly", workspace=str(tmp_path),
                              rule=PolicyRule(max_tokens=100000))
    assert result["ok"], result
    assert summaries
    assert result["usage"]["calls"] == len(normal_calls) + len(summaries)
    assert result["usage"]["total_tokens"] == 13 * result["usage"]["calls"]
    assert any("[Earlier conversation compacted]" in json.dumps(body["messages"]) for body in normal_calls)
    assert not (tmp_path / "conversation_history").exists()
    assert result["artifacts"] == []
    # No checkpointer or global backend is reused across invocations.
    normal_calls.clear()
    summaries.clear()
    result = await engine.run("New scope request", workspace=str(tmp_path),
                              rule=PolicyRule(allowed_tools=[]))
    # Handler's intentionally invalid read calls are denied; it eventually ends.
    assert result["ok"], result
    assert "prior reads" not in json.dumps(normal_calls[0]["messages"])


async def test_summary_calls_obey_total_turn_limit(engine, tmp_path):
    engine.config.llm.max_context_chars = 12000
    engine.config.llm.max_turns = 5
    (tmp_path / "data.txt").write_text("evidence " * 300, encoding="utf-8")
    requests = []
    def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        if body["messages"][-1]["role"] == "user" and "approaching the context window limit" in str(body["messages"][-1].get("content", "")):
            return response("summary")
        return response(calls=[call("read", {"path": "data.txt"}, f"read-{len(requests)}")])
    engine.llm.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    result = await engine.run("go", workspace=str(tmp_path), rule=PolicyRule(max_tokens=100000))
    assert not result["ok"] and "maximum of 5 turns" in result["error"]
    assert result["usage"]["calls"] == len(requests) == 5


async def test_cancellation_before_first_request_has_no_side_effects(engine, tmp_path):
    cancel = asyncio.Event()
    cancel.set()
    engine.llm.client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: pytest.fail("Already-cancelled run sent a provider request")))
    result = await engine.run("go", workspace=str(tmp_path), cancel_event=cancel)
    assert not result["ok"] and "cancelled" in result["error"]
