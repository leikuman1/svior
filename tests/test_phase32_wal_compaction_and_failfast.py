"""Phase 32 tests: SQLite WAL append-only context log + in-memory cache + crash
recovery, prefix-preserving compaction (with WAL checkpoint & zero false
system_changed alarms), 128K/100K config auto-upgrade, and edge-node RPC
immediate fail-fast on superseded WebSocket sessions.
"""
from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest

from svior.app import SviorApp
from svior.bus import EventBus
from svior.config import NodesConfig, SviorConfig
from svior.context import ContextHub
from svior.memory import MemoryStore
from svior.nodes import NodeOfflineError, NodeRegistry
from svior.storage import Storage


def _completion(text: str = "ok", *, prompt_tokens: int = 1000, cached_tokens: int = 900) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-p32",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": "deepseek-flash",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": text},
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": 30,
                "total_tokens": prompt_tokens + 30,
                "prompt_tokens_details": {"cached_tokens": cached_tokens},
            },
        },
    )


@pytest.mark.asyncio
async def test_wal_write_through_ram_cache_and_crash_recovery(tmp_path, monkeypatch):
    db_path = tmp_path / "wal_ctx.db"
    storage = Storage(db_path)
    await storage.init()
    bus = EventBus()
    cfg = SviorConfig(data_dir=str(tmp_path))
    mem = MemoryStore(storage, bus)
    hub = ContextHub(cfg, storage, mem, bus)
    await hub.start()

    try:
        # Append 15 turns (exceeding legacy 12-turn cap) — none should be head-trimmed!
        for i in range(15):
            await hub.record("local", f"question-{i}", f"answer-{i}")

        # Warm read MUST hit in-memory cache with 0 SQLite queries.
        async def fail_disk_read(*_a, **_kw):
            raise AssertionError("Expected warm in-memory cache hit, not SQLite read")

        monkeypatch.setattr(storage, "load_active_context_entries", fail_disk_read)
        built = await hub.build("next", "local")
        assert len(built["messages"]) == 30
        assert built["messages"][0]["content"] == "question-0"
        assert built["messages"][-1]["content"] == "answer-14"
    finally:
        await storage.close()

    # Simulate process crash & restart with fresh Storage + ContextHub from disk WAL.
    storage2 = Storage(db_path)
    await storage2.init()
    try:
        mem2 = MemoryStore(storage2, EventBus())
        hub2 = ContextHub(cfg, storage2, mem2, EventBus())
        await hub2.start()
        recovered = await hub2.build("after-restart", "local")
        assert len(recovered["messages"]) == 30
        assert recovered["messages"][0]["content"] == "question-0"
        assert recovered["messages"][-1]["content"] == "answer-14"

        # Commit a compaction checkpoint keeping last 4 turns; simulate second restart.
        ckpt = await hub2.record_compaction("local", "Summary of turns 0-10.", keep_turns=4)
        assert ckpt["compacted_turns"] == 11
        assert ckpt["kept_turns"] == 4
    finally:
        await storage2.close()

    storage3 = Storage(db_path)
    await storage3.init()
    try:
        mem3 = MemoryStore(storage3, EventBus())
        hub3 = ContextHub(cfg, storage3, mem3, EventBus())
        await hub3.start()
        after_ckpt = await hub3.build("turn-16", "local")
        # 1 compaction summary pair + 4 kept raw turns = 5 pairs = 10 messages.
        assert len(after_ckpt["messages"]) == 10
        assert "[Earlier conversation compacted]" in after_ckpt["messages"][0]["content"]
        assert "Summary of turns 0-10." in after_ckpt["messages"][0]["content"]
        assert after_ckpt["messages"][2]["content"] == "question-11"
        assert after_ckpt["messages"][-1]["content"] == "answer-14"
    finally:
        await storage3.close()


def test_legacy_config_auto_upgrades_to_128k_append_only(tmp_path):
    cfg_path = tmp_path / "svior.json"
    cfg_path.write_text(
        json.dumps(
            {
                "llm": {"max_context_chars": 48000, "model": "deepseek-flash"},
                "context": {
                    "recent_turns": 12,
                    "history_chars": 12000,
                    "resident_chars": 4000,
                    "recall_chars": 6000,
                },
                "governance": {
                    "mode": "auto",
                    "rules": [{"match": "default", "max_tokens": 32000}],
                },
            }
        ),
        encoding="utf-8",
    )
    loaded = SviorConfig.load(cfg_path)
    assert loaded.llm.context_window == 128_000
    assert loaded.llm.compact_trigger_tokens == 100_000
    assert loaded.llm.max_context_chars == 512_000
    assert loaded.context.recent_turns == 10_000
    assert loaded.context.history_chars == 2_000_000
    assert loaded.context.resident_chars == 8_000
    assert loaded.context.recall_chars == 8_000
    assert loaded.governance.rules[0].max_tokens == 500_000


@pytest.mark.asyncio
async def test_prefix_preserving_cross_turn_compaction_persists_wal_and_avoids_system_changed(tmp_path):
    cfg_path = tmp_path / "svior.json"
    cfg = SviorConfig(data_dir=str(tmp_path / "data"))
    cfg.llm.api_key = "sk-p32-compact"
    cfg.llm.model = "deepseek-flash"
    cfg.llm.context_window = 16_384
    cfg.llm.compact_trigger_tokens = 3500
    cfg.context.compact_keep_turns = 2
    cfg.save(cfg_path)

    app = SviorApp(str(cfg_path))
    await app.start()
    try:
        # Seed 6 lengthy turns (~500 tokens each -> ~3000 + ~1800 sys/tools > 3500 trigger;
        # after compacting to 2 kept turns, total drops to ~2800 < 3500 so no double-compaction).
        for i in range(6):
            await app.context.record(
                "local",
                f"Turn {i} detailed question " + ("alpha " * 140),
                f"Turn {i} detailed answer " + ("beta " * 140),
            )

        captured: list[dict] = []

        def handler(req: httpx.Request) -> httpx.Response:
            body = json.loads(req.content)
            captured.append(body)
            last_text = str(body["messages"][-1].get("content", ""))
            if "approaching the context window limit" in last_text:
                return _completion("Structured handoff summary of turns 0-3.", prompt_tokens=1500, cached_tokens=1420)
            return _completion(f"Normal reply #{len(captured)}", prompt_tokens=700, cached_tokens=640)

        app.engine.llm.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))

        # Turn 7: triggers cross-turn prefix-preserving compaction once, persists WAL checkpoint, then answers.
        r1 = await app.engine.run("Turn 7 prompt", session_id="local", include_history=True, record_context=True)
        assert r1["ok"] is True
        assert len(captured) == 2  # Call 1 = compaction, Call 2 = main chat reply

        compact_req, chat_req = captured[0], captured[1]
        # Exact same system prompt and bound tools on compaction call!
        assert compact_req["messages"][0] == chat_req["messages"][0]
        assert compact_req.get("tools") == chat_req.get("tools")
        assert compact_req.get("tools")
        assert "approaching the context window limit" in compact_req["messages"][-1]["content"]

        # Turn 8: compacted checkpoint is already persisted -> NO re-compaction!
        r2 = await app.engine.run("Turn 8 prompt", session_id="local", include_history=True, record_context=True)
        assert r2["ok"] is True
        assert len(captured) == 3  # Only 1 LLM call (no repeated compaction!)
        assert "[Earlier conversation compacted]" in captured[2]["messages"][1]["content"]

        # ContextDebugStore snapshots MUST NOT report false system_changed!
        dbg = await app.session_context_debug("legacy")
        recent = dbg["recent"]
        assert len(recent) == 3
        statuses = [s["cache_status"] for s in recent]
        assert "system_changed" not in statuses
        assert recent[-1]["call_kind"] == "compaction"
        assert recent[0]["budget"]["context_window"] == 16_384
        assert recent[0]["budget"]["compact_trigger_tokens"] == 3500
    finally:
        await app.stop()


@pytest.mark.asyncio
async def test_nodes_rpc_fails_fast_when_session_replaced(tmp_path):
    storage = Storage(tmp_path / "nodes.db")
    await storage.init()
    try:
        bus = EventBus()
        cfg = NodesConfig(enabled=True, token="tok-failfast", rpc_timeout=60.0)
        nodes = NodeRegistry(cfg, bus, storage)
        await nodes.start()

        class _HangingWs:
            def __init__(self):
                self.closed = False

            async def send_text(self, _text: str) -> None:
                return None

            async def close(self, **_kw) -> None:
                self.closed = True

        manifest = {
            "type": "hello",
            "node_id": "win_dup",
            "os": "windows-x86_64",
            "workspaces": ["antilog"],
            "tools": [{"name": "list_workspaces", "description": "list", "parameters": {}, "read_only": True}],
        }
        ws1 = _HangingWs()
        await nodes._register_hello(ws1, manifest)

        t0 = time.monotonic()
        rpc_task = asyncio.create_task(nodes._rpc("win_dup", {"type": "tool_call", "name": "list_workspaces"}))
        await asyncio.sleep(0.05)

        # A second client connects with the same node_id -> ws1 is superseded!
        ws2 = _HangingWs()
        await nodes._register_hello(ws2, manifest)

        with pytest.raises(NodeOfflineError):
            await rpc_task
        elapsed = time.monotonic() - t0
        assert elapsed < 2.0, f"Expected immediate fail-fast (<2s), took {elapsed:.2f}s"
        assert ws1.closed is True
    finally:
        await storage.close()
