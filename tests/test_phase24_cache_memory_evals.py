"""Phase 24 regression suite: KV-Cache prefix stability, model-managed memory tools,
cached token accounting, and offline eval harness smoke verification."""
from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from evals.runner import run_eval_suite
from svior.app import SviorApp
from svior.bus import EventBus
from svior.config import PolicyRule, SviorConfig
from svior.context import ContextHub
from svior.governance import Governance
from svior.memory import MemoryStore
from svior.runtime import RuntimeEngine
from svior.runtime.llm import completion_usage, extract_cache_tokens
from svior.runtime.memory_tools import MemoryToolRunner
from svior.storage import Storage
from svior.types import EventKind, MemoryLayer


def _json_completion(
    content: str = "",
    *,
    tool_calls: list[dict] | None = None,
    usage: dict | None = None,
) -> httpx.Response:
    msg: dict = {"role": "assistant", "content": content}
    finish = "stop"
    if tool_calls:
        msg["tool_calls"] = tool_calls
        finish = "tool_calls"
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-p24",
            "object": "chat.completion",
            "created": 1,
            "model": "p24-test",
            "choices": [{"index": 0, "finish_reason": finish, "message": msg}],
            "usage": usage or {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
        },
    )


@pytest.mark.asyncio
async def test_system_prefix_is_byte_identical_across_turns_with_dynamic_memories(tmp_path):
    cfg = SviorConfig(data_dir=str(tmp_path))
    cfg.llm.api_key = "test-key"
    cfg.embedding.enabled = False
    storage = Storage(tmp_path / "p24.db")
    await storage.init()
    bus = EventBus()
    memory = MemoryStore(storage, bus)
    context = ContextHub(cfg, storage, memory, bus)
    await context.start()
    await memory.add("请始终使用简体中文", MemoryLayer.preference, "local")
    await memory.add("我的服务器部署在 Debian 12", MemoryLayer.semantic_fact, "local")
    await memory.add("昨晚整理了 Telegram 接入调研", MemoryLayer.task_summary, "local")

    engine = RuntimeEngine(cfg, bus, storage, memory=memory, governance=Governance(cfg.governance, bus), context=context)
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return _json_completion("收到", usage={
            "prompt_tokens": 200,
            "completion_tokens": 10,
            "total_tokens": 210,
            "prompt_tokens_details": {"cached_tokens": 160 if len(seen) > 1 else 0},
        })

    engine.llm.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        r1 = await engine.run("聊聊 Debian 12", session_id="local", workspace=str(tmp_path), include_history=True, record_context=True)
        r2 = await engine.run("聊聊 Telegram 接入", session_id="local", workspace=str(tmp_path), include_history=True, record_context=True)
        assert r1["ok"] and r2["ok"]
        assert seen[0]["messages"][0]["role"] == "system"
        assert seen[0]["messages"][0]["content"] == seen[1]["messages"][0]["content"]
        # Per-query semantic facts / task summaries must not leak into system prefix.
        assert "Debian 12" not in seen[0]["messages"][0]["content"]
        assert "Telegram 接入" not in seen[1]["messages"][0]["content"]
        assert r2["usage"]["cached_tokens"] == 160
        assert r2["usage"]["cache_hit_ratio"] == 0.8
    finally:
        await engine.close()
        await bus.close()
        await storage.close()


@pytest.mark.asyncio
async def test_opt_in_auto_recall_attaches_to_user_message_tail_not_system(tmp_path):
    cfg = SviorConfig(data_dir=str(tmp_path))
    cfg.llm.api_key = "test-key"
    cfg.context.auto_recall = True
    cfg.embedding.enabled = False
    storage = Storage(tmp_path / "p24-recall.db")
    await storage.init()
    bus = EventBus()
    memory = MemoryStore(storage, bus)
    context = ContextHub(cfg, storage, memory, bus)
    await context.start()
    await memory.add("我的服务器部署在 Debian 12", MemoryLayer.semantic_fact, "local")

    engine = RuntimeEngine(cfg, bus, storage, memory=memory, governance=Governance(cfg.governance, bus), context=context)
    seen: list[dict] = []
    engine.llm.client = httpx.AsyncClient(transport=httpx.MockTransport(lambda req: (seen.append(json.loads(req.content)), _json_completion("ok"))[1]))
    try:
        res = await engine.run("Debian 12 怎么样", session_id="local", workspace=str(tmp_path), include_history=True, record_context=True)
        assert res["ok"]
        sys_msg = seen[0]["messages"][0]["content"]
        user_msg = seen[0]["messages"][-1]["content"]
        assert "Debian 12" not in sys_msg
        assert "我的服务器部署在 Debian 12" in user_msg
        # Clean original user prompt is persisted to history without duplicated recall block.
        built = await context.build("next", "local")
        assert built["messages"][0]["content"] == "Debian 12 怎么样"
    finally:
        await engine.close()
        await bus.close()
        await storage.close()


@pytest.mark.asyncio
async def test_memory_tools_end_to_end_and_strict_scope_isolation(tmp_path):
    storage = Storage(tmp_path / "memtools.db")
    await storage.init()
    memory = MemoryStore(storage)
    try:
        other_rec = await memory.add("SECRET other user note", MemoryLayer.semantic_fact, "qq:u:999")
        runner = MemoryToolRunner(
            memory,
            scope="local:web:s1",
            personal_scope="local",
            allowed_layers=["preference", "semantic_fact", "task_summary"],
            session_id="local:web:s1",
            run_id="run-1",
        )
        saved = json.loads(await runner.execute("memory_save", {
            "content": "偏好使用 uv 管理 Python 依赖",
            "layer": "preference",
            "note": "user preference",
        }))
        assert saved["saved"] is True
        assert saved["scope"] == "local"

        found = json.loads(await runner.execute("memory_search", {"query": "uv Python"}))
        assert found["count"] == 1
        assert found["scope_total"] == 1
        assert found["exhausted"] is True
        assert found["results"][0]["id"] == saved["id"]

        # Must never read or revoke records outside active scopes.
        cross_search = json.loads(await runner.execute("memory_search", {"query": "SECRET"}))
        assert cross_search["count"] == 0
        assert cross_search["scope_total"] == 1
        with pytest.raises(PermissionError):
            await runner.execute("memory_revoke", {"memory_id": other_rec.id})

        revoked = json.loads(await runner.execute("memory_revoke", {"memory_id": saved["id"]}))
        assert revoked["revoked"] is True
        assert await memory.list(MemoryLayer.preference, "local") == []
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_runtime_memory_tool_loop_and_role_restrictions(tmp_path):
    cfg = SviorConfig(data_dir=str(tmp_path))
    cfg.llm.api_key = "test-key"
    cfg.embedding.enabled = False
    storage = Storage(tmp_path / "loop.db")
    await storage.init()
    bus = EventBus()
    memory = MemoryStore(storage, bus)
    context = ContextHub(cfg, storage, memory, bus)
    await context.start()
    engine = RuntimeEngine(cfg, bus, storage, memory=memory, governance=Governance(cfg.governance, bus), context=context)

    calls = {"n": 0}
    seen_tools: list[set[str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen_tools.append({t["function"]["name"] for t in body.get("tools") or []})
        calls["n"] += 1
        if calls["n"] == 1:
            return _json_completion(tool_calls=[{
                "id": "call-mem-1",
                "type": "function",
                "function": {
                    "name": "memory_save",
                    "arguments": json.dumps({"content": "使用 Telegram Bot 作为移动入口", "layer": "semantic_fact"}, ensure_ascii=False),
                },
            }])
        return _json_completion("已记下你的渠道选择。")

    engine.llm.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        res = await engine.run("记住我打算用 Telegram Bot", session_id="local", workspace=str(tmp_path))
        assert res["ok"] is True
        facts = await memory.list(MemoryLayer.semantic_fact, "local")
        assert len(facts) == 1 and "Telegram Bot" in facts[0].content

        # Non-executor roles (planner/reviewer) may search memory but never mutate it.
        engine.clients["planner"].client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda req: (seen_tools.append({t["function"]["name"] for t in json.loads(req.content).get("tools") or []}), _json_completion("plan ok"))[1])
        )
        plan_res = await engine.run("规划一下", session_id="local", workspace=str(tmp_path), role="planner")
        assert plan_res["ok"] is True
        assert "memory_search" in seen_tools[-1]
        assert "memory_save" not in seen_tools[-1]
        assert "memory_revoke" not in seen_tools[-1]
    finally:
        await engine.close()
        await bus.close()
        await storage.close()


def test_extract_cache_tokens_supports_openai_deepseek_and_langchain():
    assert extract_cache_tokens({"prompt_tokens_details": {"cached_tokens": 512, "cache_write_tokens": 64}}) == (512, 64)
    assert extract_cache_tokens({"prompt_cache_hit_tokens": 300}) == (300, 0)
    assert extract_cache_tokens(None, {"input_token_details": {"cache_read": 250, "cache_creation": 50}}) == (250, 50)
    usage = completion_usage({"prompt_tokens": 1000, "completion_tokens": 100, "prompt_cache_hit_tokens": 750}, [], [], "")
    assert usage["cached_tokens"] == 750
    assert usage["cache_hit_ratio"] == 0.75


@pytest.mark.asyncio
async def test_streaming_usage_captures_deepseek_cache_and_falls_back_on_400(tmp_path):
    cfg = SviorConfig(data_dir=str(tmp_path))
    cfg.llm.api_key = "stream-key"
    bus = EventBus()
    engine = RuntimeEngine(cfg, bus, Storage(tmp_path / "s.db"))
    seen_bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen_bodies.append(body)
        if len(seen_bodies) == 1:
            # First request tests fallback when gateway rejects stream_options.
            assert body.get("stream_options") == {"include_usage": True}
            return httpx.Response(400, json={"error": {"message": "unsupported field: stream_options"}})
        # Second request (retried without stream_options) returns SSE with DeepSeek cache usage.
        assert "stream_options" not in body
        chunks = [
            {"id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "ds",
             "choices": [{"index": 0, "delta": {"role": "assistant", "content": "你好"}, "finish_reason": None}]},
            {"id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "ds",
             "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
             "usage": {"prompt_tokens": 400, "completion_tokens": 20, "total_tokens": 420, "prompt_cache_hit_tokens": 320}},
        ]
        payload = "".join(f"data: {json.dumps(c, ensure_ascii=False)}\n\n" for c in chunks) + "data: [DONE]\n\n"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=payload.encode("utf-8"))

    engine.llm.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        res = await engine.run("hi", session_id="local:web:s1", workspace=str(tmp_path), stream_output=True)
        assert res["ok"] is True
        assert res["output"] == "你好"
        assert res["usage"]["cached_tokens"] == 320
        assert res["usage"]["cache_hit_ratio"] == 0.8
        assert len(seen_bodies) == 2
    finally:
        await engine.close()
        await bus.close()


@pytest.mark.asyncio
async def test_eval_suite_mock_mode_passes_all_starter_cases():
    cases_file = Path(__file__).resolve().parent.parent / "evals" / "cases.jsonl"
    report = await run_eval_suite(cases_file, mode="mock")
    summary = report["summary"]
    assert summary["total"] >= 6
    assert summary["passed"] == summary["total"], report["cases"]
    assert summary["system_prefix_stable_rate"] == 1.0
    assert summary["tool_discipline_rate"] == 1.0
    assert summary["overall_cache_hit_ratio"] > 0.0
