"""Phase 31 backend regression tests: reasoning_content live streaming (never
persisted to model history), tool step event metadata, Context Window debug
snapshots, cache diff diagnosis, and credential redaction."""
from __future__ import annotations

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from svior.app import SviorApp
from svior.config import NodesConfig, SviorConfig
from _edge_stub import StubNodeExecutor as NodeExecutor
from svior.web import create_server


def _sse_response(chunks: list[dict]) -> httpx.Response:
    lines = [f"data: {json.dumps(c, ensure_ascii=False)}\n\n" for c in chunks]
    lines.append("data: [DONE]\n\n")
    body = "".join(lines).encode("utf-8")
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream; charset=utf-8"},
        content=body,
    )


def _json_completion(
    content: str = "",
    *,
    tool_calls: list[dict] | None = None,
    prompt_tokens: int = 200,
    cached_tokens: int = 0,
) -> httpx.Response:
    msg: dict = {"role": "assistant", "content": content}
    finish = "stop"
    if tool_calls:
        msg["tool_calls"] = tool_calls
        finish = "tool_calls"
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-p31",
            "object": "chat.completion",
            "created": 1,
            "model": "p31-model",
            "choices": [{"index": 0, "finish_reason": finish, "message": msg}],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": 25,
                "total_tokens": prompt_tokens + 25,
                "prompt_cache_hit_tokens": cached_tokens,
            },
        },
    )


@pytest.mark.asyncio
async def test_reasoning_streams_to_ui_redacted_and_never_enters_history(tmp_path):
    cfg_path = tmp_path / "svior.json"
    cfg = SviorConfig(data_dir=str(tmp_path / "data"))
    cfg.llm.api_key = "sk-super-secret-p31-key"
    cfg.save(cfg_path)

    app = SviorApp(str(cfg_path))
    await app.start()
    try:
        deltas: list[dict] = []

        async def on_delta(ev):
            deltas.append(dict(ev.payload))

        unsub = app.bus.subscribe(on_delta, "llm_delta")
        seen_bodies: list[dict] = []

        def handler(req: httpx.Request) -> httpx.Response:
            body = json.loads(req.content)
            seen_bodies.append(body)
            if len(seen_bodies) == 1:
                return _sse_response([
                    {
                        "id": "c1",
                        "object": "chat.completion.chunk",
                        "created": 1,
                        "model": "deepseek-flash",
                        "choices": [{"index": 0, "delta": {"role": "assistant", "reasoning_content": "先思考一下，密钥 sk-super-"}, "finish_reason": None}],
                    },
                    {
                        "id": "c1",
                        "object": "chat.completion.chunk",
                        "created": 1,
                        "model": "deepseek-flash",
                        "choices": [{"index": 0, "delta": {"reasoning_content": "secret-p31-key 不能泄露。"}, "finish_reason": None}],
                    },
                    {
                        "id": "c1",
                        "object": "chat.completion.chunk",
                        "created": 1,
                        "model": "deepseek-flash",
                        "choices": [{"index": 0, "delta": {"content": "最终答案："}, "finish_reason": None}],
                    },
                    {
                        "id": "c1",
                        "object": "chat.completion.chunk",
                        "created": 1,
                        "model": "deepseek-flash",
                        "choices": [{"index": 0, "delta": {"content": "太阳系有八大行星。"}, "finish_reason": "stop"}],
                    },
                    {
                        "id": "c1",
                        "object": "chat.completion.chunk",
                        "created": 1,
                        "model": "deepseek-flash",
                        "choices": [],
                        "usage": {"prompt_tokens": 300, "completion_tokens": 40, "total_tokens": 340, "prompt_cache_hit_tokens": 0},
                    },
                ])
            return _json_completion("第二轮回复", prompt_tokens=360, cached_tokens=300)

        app.engine.llm.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            r1 = await app.engine.run(
                "介绍太阳系",
                session_id="local",
                include_history=True,
                record_context=True,
                stream_output=True,
                request_id="req-stream-1",
            )
            assert r1["ok"] is True
            assert r1["output"] == "最终答案：太阳系有八大行星。"

            # Reasoning & content channels both streamed, with cross-chunk secret redaction.
            reasoning_deltas = [d for d in deltas if d.get("channel") == "reasoning"]
            content_deltas = [d for d in deltas if d.get("channel") == "content"]
            assert len(reasoning_deltas) >= 1
            assert len(content_deltas) >= 1
            assert all(d.get("request_id") == "req-stream-1" for d in deltas)
            assert all(d.get("web_session_id") == "legacy" for d in deltas)
            combined_reasoning = "".join(d["delta"] for d in reasoning_deltas)
            assert "sk-super-secret-p31-key" not in combined_reasoning
            assert "[REDACTED]" in combined_reasoning
            assert "先思考一下" in combined_reasoning

            # Reasoning MUST NEVER be stored in WAL context_entries or sent back on Turn 2.
            entries, _ = await app.storage.load_active_context_entries("local")
            raw_history = json.dumps(entries, ensure_ascii=False)
            assert entries
            assert "先思考一下" not in raw_history
            assert "太阳系有八大行星" in raw_history

            r2 = await app.engine.run(
                "继续",
                session_id="local",
                include_history=True,
                record_context=True,
            )
            assert r2["ok"] is True
            turn2_payload = json.dumps(seen_bodies[1], ensure_ascii=False)
            assert "先思考一下" not in turn2_payload
            assert "太阳系有八大行星" in turn2_payload
        finally:
            unsub()
    finally:
        await app.stop()


@pytest.mark.asyncio
async def test_context_debug_endpoint_tool_step_events_and_cache_diagnosis(tmp_path):
    cfg_path = tmp_path / "svior.json"
    cfg = SviorConfig(data_dir=str(tmp_path / "data"))
    cfg.llm.api_key = "sk-debug-redaction-secret"
    cfg.nodes = NodesConfig(enabled=True, token="svnode_secret_token_p31")
    cfg.save(cfg_path)

    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "hello.txt").write_text("file body with sk-debug-redaction-secret", encoding="utf-8")

    app = SviorApp(str(cfg_path))
    await app.start()
    try:
        tool_events: list[tuple[str, dict]] = []
        llm_results: list[dict] = []

        async def on_tool(ev):
            tool_events.append((ev.kind.value, dict(ev.payload)))

        async def on_llm(ev):
            llm_results.append(dict(ev.payload))

        unsub_t = app.bus.subscribe(on_tool, "tool_call", "tool_result")
        unsub_l = app.bus.subscribe(on_llm, "llm_result")

        step = {"n": 0}

        def handler(req: httpx.Request) -> httpx.Response:
            step["n"] += 1
            if step["n"] == 1:
                return _json_completion(
                    tool_calls=[{
                        "id": "call-read-1",
                        "type": "function",
                        "function": {"name": "read", "arguments": json.dumps({"path": "hello.txt"})},
                    }],
                    prompt_tokens=400,
                    cached_tokens=0,
                )
            if step["n"] == 2:
                return _json_completion("读取完成。", prompt_tokens=500, cached_tokens=400)
            return _json_completion("第三步确认。", prompt_tokens=600, cached_tokens=510)

        app.engine.llm.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            r1 = await app.engine.run(
                "读取 hello.txt",
                session_id="local",
                workspace=str(ws),
                include_history=True,
                record_context=True,
                request_id="req-ctx-1",
            )
            assert r1["ok"] is True

            # Verify tool_call & tool_result carry display_name, duration_ms, request_id, web_session_id,
            # and never leak raw file content or secrets.
            call_ev = next(p for k, p in tool_events if k == "tool_call")
            res_ev = next(p for k, p in tool_events if k == "tool_result")
            assert call_ev["display_name"] == "read"
            assert call_ev["request_id"] == "req-ctx-1"
            assert call_ev["web_session_id"] == "legacy"
            assert res_ev["ok"] is True
            assert isinstance(res_ev["duration_ms"], int) and res_ev["duration_ms"] >= 0
            assert "file body" not in json.dumps(tool_events)
            assert "sk-debug-redaction-secret" not in json.dumps(tool_events)

            # Verify llm_result carries cumulative cache_stats + web_session_id.
            assert len(llm_results) == 2
            assert llm_results[-1]["web_session_id"] == "legacy"
            assert llm_results[-1]["cache_stats"]["calls"] == 2
            assert llm_results[-1]["cache_stats"]["cached_tokens"] == 400

            # Seed an edge node to trigger env_fingerprint change -> <system-reminder> + tools_changed!
            node_dir = tmp_path / "antilog"
            node_dir.mkdir()
            edge_exec = NodeExecutor({"antilog": node_dir}, allow_exec=False)
            manifest = edge_exec.hello_manifest("win_pc")
            manifest["os"] = "windows-x86_64"

            class _DummyWs:
                async def send_text(self, _t: str) -> None:
                    return None

                async def close(self, **_kw) -> None:
                    return None

            await app.nodes._register_hello(_DummyWs(), manifest)

            r2 = await app.engine.run(
                "看看我的电脑",
                session_id="local",
                workspace=str(ws),
                include_history=True,
                record_context=True,
                request_id="req-ctx-2",
            )
            assert r2["ok"] is True

            # Verify REST endpoint GET /api/sessions/legacy/context-debug.
            web = create_server(app, manage_lifecycle=False)
            with TestClient(web) as client:
                resp = client.get("/api/sessions/legacy/context-debug")
                assert resp.status_code == 200
                assert "sk-debug-redaction-secret" not in resp.text
                assert "svnode_secret_token_p31" not in resp.text
                body = resp.json()
                assert body["session_id"] == "legacy"
                assert body["cache_stats"]["calls"] == 3
                assert body["cache_stats"]["prompt_tokens"] == 1500
                assert body["cache_stats"]["cached_tokens"] == 910
                assert len(body["recent"]) == 3

                latest = body["latest"]
                assert latest["cache_status"] in {"system_changed", "tools_changed"}
                assert latest["system_prompt"]["chars"] > 0
                assert any(t["namespace"] == "node" for t in latest["tools"])
                # Latest user message must highlight the injected <system-reminder> block.
                reminder_msgs = [m for m in latest["messages"] if m["has_reminder"]]
                assert len(reminder_msgs) == 1
                assert "win_pc" in reminder_msgs[0]["reminder"]
        finally:
            unsub_t()
            unsub_l()
    finally:
        await app.stop()
