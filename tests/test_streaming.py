"""Streaming output tests: SSE redaction across chunk boundaries."""
from __future__ import annotations

import json

import httpx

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
