"""Streaming output tests: SSE deltas, ephemeral bus delivery, redaction, and JSON fallback."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from svior.bus import EventBus
from svior.config import SviorConfig
from svior.runtime import RuntimeEngine
from svior.storage import Storage
from svior.types import EventKind


def sse_response(chunks: list[str], *, finish_reason: str = "stop") -> httpx.Response:
    lines: list[str] = []
    for index, piece in enumerate(chunks):
        payload = {
            "id": "chatcmpl-stream",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "stream-test",
            "choices": [{
                "index": 0,
                "delta": {"role": "assistant", "content": piece} if index == 0 else {"content": piece},
                "finish_reason": None,
            }],
        }
        lines.append(f"data: {json.dumps(payload, ensure_ascii=False)}\n\n")
    final_payload = {
        "id": "chatcmpl-stream",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "stream-test",
        "choices": [{
            "index": 0,
            "delta": {},
            "finish_reason": finish_reason,
        }],
    }
    lines.append(f"data: {json.dumps(final_payload, ensure_ascii=False)}\n\n")
    lines.append("data: [DONE]\n\n")
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream; charset=utf-8"},
        content="".join(lines).encode("utf-8"),
    )


def json_response(text: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-json",
            "object": "chat.completion",
            "created": 1,
            "model": "json-fallback-test",
            "choices": [{
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": text},
            }],
            "usage": {"prompt_tokens": 8, "completion_tokens": 4, "total_tokens": 12},
        },
    )


async def test_sse_streaming_emits_ephemeral_deltas_without_journal_bloat(tmp_path):
    journaled: list[EventKind] = []

    async def journal(event):
        journaled.append(event.kind)

    config = SviorConfig(data_dir=str(tmp_path))
    config.llm.api_key = "stream-secret-token-xyz"
    bus = EventBus(journal=journal)
    runtime = RuntimeEngine(config, bus, Storage(tmp_path / "unused.db"))
    queue, unsubscribe = bus.subscribe_queue(EventKind.llm_delta.value)

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body.get("stream") is True
        return sse_response(["你好，", "这是流式", "输出。"])

    runtime.llm.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        result = await runtime.run(
            "测试流式",
            session_id="local:web:sess-1",
            workspace=str(tmp_path),
            stream_output=True,
            request_id="req-stream-1",
        )
        assert result["ok"] is True
        assert result["output"] == "你好，这是流式输出。"

        received = []
        while not queue.empty():
            received.append(queue.get_nowait())

        assert [item.payload["delta"] for item in received] == ["你好，", "这是流式", "输出。"]
        assert all(item.payload["request_id"] == "req-stream-1" for item in received)
        assert all(item.payload["web_session_id"] == "sess-1" for item in received)
        assert EventKind.llm_delta not in journaled
        assert bus.history(kind=EventKind.llm_delta) == []
    finally:
        unsubscribe()
        await runtime.close()
        await bus.close()


async def test_streaming_redacts_secrets_split_across_chunks(tmp_path):
    config = SviorConfig(data_dir=str(tmp_path))
    config.llm.api_key = "super-secret-value"
    bus = EventBus()
    runtime = RuntimeEngine(config, bus, Storage(tmp_path / "unused.db"))
    queue, unsubscribe = bus.subscribe_queue(EventKind.llm_delta.value)

    def handler(_request: httpx.Request) -> httpx.Response:
        return sse_response(["prefix ", "super-sec", "ret-value", " suffix"])

    runtime.llm.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        result = await runtime.run(
            "check redaction",
            session_id="local:web:sess-redact",
            workspace=str(tmp_path),
            stream_output=True,
            request_id="req-redact",
        )
        assert result["ok"] is True
        assert "super-secret-value" not in result["output"]
        assert "[REDACTED]" in result["output"]

        reconstructed = ""
        while not queue.empty():
            event = queue.get_nowait()
            assert "super-secret-value" not in event.payload["delta"]
            if event.payload.get("reset"):
                reconstructed = event.payload["delta"]
            else:
                reconstructed += event.payload["delta"]
        assert reconstructed == "prefix [REDACTED] suffix"
    finally:
        unsubscribe()
        await runtime.close()
        await bus.close()


async def test_streaming_gracefully_handles_non_streaming_json_response(tmp_path):
    config = SviorConfig(data_dir=str(tmp_path))
    config.llm.api_key = "fallback-key"
    bus = EventBus()
    runtime = RuntimeEngine(config, bus, Storage(tmp_path / "unused.db"))
    queue, unsubscribe = bus.subscribe_queue(EventKind.llm_delta.value)

    runtime.llm.client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: json_response("完整回退响应"))
    )
    try:
        result = await runtime.run(
            "fallback test",
            session_id="local:web:sess-fallback",
            workspace=str(tmp_path),
            stream_output=True,
            request_id="req-fallback",
        )
        assert result["ok"] is True
        assert result["output"] == "完整回退响应"
        event = queue.get_nowait()
        assert event.payload["delta"] == "完整回退响应"
    finally:
        unsubscribe()
        await runtime.close()
        await bus.close()
