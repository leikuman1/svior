"""Phase 40 regression suite: native OpenAI SDK ReAct loop, intra-turn
reasoning_content continuation with cross-turn stripping, atomic compaction
boundaries, chunked SSE tool-call assembly, and zero LangChain/DeepAgents imports."""
from __future__ import annotations

import json
import sys

import httpx
import pytest

from svior.app import SviorApp
from svior.bus import EventBus
from svior.config import SviorConfig
from svior.runtime import RuntimeEngine
from svior.runtime.loop import _split_atomic_blocks
from svior.storage import Storage


def _sse(chunks: list[dict]) -> httpx.Response:
    lines = [f"data: {json.dumps(c, ensure_ascii=False)}\n\n" for c in chunks]
    lines.append("data: [DONE]\n\n")
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream; charset=utf-8"},
        content="".join(lines).encode("utf-8"),
    )


def _json_resp(content: str | None = None, *, reasoning: str = "", tool_calls: list[dict] | None = None) -> httpx.Response:
    msg: dict = {"role": "assistant", "content": content}
    if reasoning:
        msg["reasoning_content"] = reasoning
    finish = "stop"
    if tool_calls:
        msg["tool_calls"] = tool_calls
        finish = "tool_calls"
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-p40",
            "object": "chat.completion",
            "created": 1,
            "model": "deepseek-reasoner",
            "choices": [{"index": 0, "finish_reason": finish, "message": msg}],
            "usage": {"prompt_tokens": 80, "completion_tokens": 20, "total_tokens": 100},
        },
    )


@pytest.mark.asyncio
async def test_intra_turn_reasoning_replayed_in_loop_and_stripped_on_completion(tmp_path):
    cfg_path = tmp_path / "svior.json"
    cfg = SviorConfig(data_dir=str(tmp_path / "data"))
    cfg.llm.api_key = "sk-p40-key"
    cfg.embedding.enabled = False
    cfg.save(cfg_path)

    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.txt").write_text("ALPHA", encoding="utf-8")
    (ws / "b.txt").write_text("BETA", encoding="utf-8")

    app = SviorApp(str(cfg_path))
    await app.start()
    try:
        seen_bodies: list[dict] = []

        def handler(req: httpx.Request) -> httpx.Response:
            body = json.loads(req.content)
            seen_bodies.append(body)
            step = len(seen_bodies)
            if step == 1:
                return _sse([
                    {
                        "id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "deepseek-reasoner",
                        "choices": [{"index": 0, "delta": {"role": "assistant", "reasoning_content": "step1: read a.txt first"}, "finish_reason": None}],
                    },
                    {
                        "id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "deepseek-reasoner",
                        "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "call-a", "type": "function", "function": {"name": "read", "arguments": "{\"path\":"}}]}, "finish_reason": None}],
                    },
                    {
                        "id": "c1", "object": "chat.completion.chunk", "created": 1, "model": "deepseek-reasoner",
                        "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": "\"a.txt\"}"}}]}, "finish_reason": "tool_calls"}],
                        "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
                    },
                ])
            if step == 2:
                return _json_resp(
                    None,
                    reasoning="step2: now read b.txt",
                    tool_calls=[{"id": "call-b", "type": "function", "function": {"name": "read", "arguments": json.dumps({"path": "b.txt"})}}],
                )
            if step == 3:
                return _json_resp("Final summary: ALPHA + BETA", reasoning="step3: combine both values")
            return _json_resp("Turn 2 reply")

        app.engine.llm.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

        r1 = await app.engine.run(
            "Read a.txt and b.txt",
            session_id="local",
            workspace=str(ws),
            include_history=True,
            record_context=True,
            stream_output=True,
        )
        assert r1["ok"] is True
        assert r1["output"] == "Final summary: ALPHA + BETA"

        # Step 2 must replay Step 1's reasoning_content on the assistant(tool_calls) message.
        step2_assts = [m for m in seen_bodies[1]["messages"] if m.get("role") == "assistant"]
        assert len(step2_assts) == 1
        assert step2_assts[0].get("reasoning_content") == "step1: read a.txt first"

        # Step 3 must replay both Step 1 and Step 2 reasoning_content in-loop.
        step3_assts = [m for m in seen_bodies[2]["messages"] if m.get("role") == "assistant"]
        assert [m.get("reasoning_content") for m in step3_assts] == [
            "step1: read a.txt first",
            "step2: now read b.txt",
        ]

        # Persisted WAL history stores ONLY the final completion output, never reasoning_content.
        entries, _ = await app.storage.load_active_context_entries("local")
        raw_wal = json.dumps(entries, ensure_ascii=False)
        assert "Final summary: ALPHA + BETA" in raw_wal
        assert "step1: read a.txt first" not in raw_wal
        assert "step2: now read b.txt" not in raw_wal
        assert "step3: combine both values" not in raw_wal

        # Next user turn receives only the final answer in history, with zero reasoning_content.
        r2 = await app.engine.run(
            "Follow-up question",
            session_id="local",
            workspace=str(ws),
            include_history=True,
            record_context=True,
        )
        assert r2["ok"] is True
        turn2_msgs = seen_bodies[3]["messages"]
        assert all("reasoning_content" not in m for m in turn2_msgs)
        turn2_dump = json.dumps(turn2_msgs, ensure_ascii=False)
        assert "Final summary: ALPHA + BETA" in turn2_dump
        assert "step1:" not in turn2_dump and "step2:" not in turn2_dump and "step3:" not in turn2_dump
    finally:
        await app.stop()


def test_split_atomic_blocks_never_orphans_tool_replies():
    msgs = [
        {"role": "user", "content": "q1"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "read", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "name": "read", "content": "r1"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "c2", "type": "function", "function": {"name": "read", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c2", "name": "read", "content": "r2"},
    ]
    older, kept = _split_atomic_blocks(msgs, keep_messages=1)
    assert kept[0]["role"] == "assistant"
    assert kept[0]["tool_calls"][0]["id"] == "c2"
    assert kept[1]["role"] == "tool" and kept[1]["tool_call_id"] == "c2"
    assert len(older) == 3


def test_runtime_has_zero_langchain_or_deepagents_imports():
    forbidden = ("deepagents", "langchain", "langchain_core", "langchain_openai", "langgraph", "langsmith")
    loaded = [mod for mod in sys.modules if any(mod == f or mod.startswith(f + ".") for f in forbidden)]
    assert loaded == [], f"Unexpected legacy framework modules imported: {loaded}"
