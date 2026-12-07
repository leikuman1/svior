"""BUG-09 regression tests: transient edge-node disconnect grace wait, in-flight
idempotent retry with identical action_id, fast-fail for cold offline nodes,
and Uvicorn WebSocket ping/timeout configuration alignment."""
from __future__ import annotations

import asyncio
import json
import time

import pytest

from svior.bus import EventBus
from svior.config import NodesConfig
from svior.nodes import NodeOfflineError, NodeRegistry
from svior.storage import Storage


def _manifest(node_id: str = "win_laptop") -> dict:
    return {
        "type": "hello",
        "node_id": node_id,
        "os": "windows-x86_64",
        "workspaces": ["antilog"],
        "tools": [
            {"name": "read", "description": "read file", "parameters": {}, "read_only": True},
            {"name": "write", "description": "write file", "parameters": {}, "read_only": False},
        ],
    }


class _ReplyWs:
    """In-memory fake WebSocket that resolves pending RPCs on the registry."""

    def __init__(self, registry: NodeRegistry, reply_text: str = "ok-content"):
        self.registry = registry
        self.reply_text = reply_text
        self.received_action_ids: list[str] = []
        self.closed = False

    async def send_text(self, text: str) -> None:
        frame = json.loads(text)
        if frame.get("type") == "tool_call":
            aid = str(frame.get("action_id") or "")
            self.received_action_ids.append(aid)
            pair = self.registry._pending.pop(aid, None)
            self.registry._pending_conn.pop(aid, None)
            if pair is not None and not pair[1].done():
                pair[1].set_result(
                    {"type": "rpc_result", "action_id": aid, "ok": True, "output": self.reply_text}
                )

    async def close(self, **_kw) -> None:
        self.closed = True


class _DroppingWs:
    """In-memory fake WebSocket that accepts tool_call, records action_id, and hangs."""

    def __init__(self):
        self.received_action_ids: list[str] = []
        self.closed = False

    async def send_text(self, text: str) -> None:
        frame = json.loads(text)
        if frame.get("type") == "tool_call":
            self.received_action_ids.append(str(frame.get("action_id") or ""))

    async def close(self, **_kw) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_execute_waits_for_recently_disconnected_node_to_reconnect(tmp_path):
    storage = Storage(tmp_path / "b09_grace.db")
    await storage.init()
    try:
        cfg = NodesConfig(enabled=True, token="tok-b09", reconnect_grace_seconds=3.0)
        nodes = NodeRegistry(cfg, EventBus(), storage)
        await nodes.start()

        # Connect once, then simulate a recent transient disconnect.
        ws1 = _ReplyWs(nodes, "first")
        await nodes._register_hello(ws1, _manifest("win_laptop"))
        del nodes._online["win_laptop"]
        nodes._last_disconnect_at["win_laptop"] = time.monotonic()

        wire = next(d.wire_name for d in nodes.descriptors() if d.remote_name == "read")

        async def reconnect_soon():
            await asyncio.sleep(0.15)
            ws2 = _ReplyWs(nodes, "recovered-after-blip")
            await nodes._register_hello(ws2, _manifest("win_laptop"))

        reconnector = asyncio.create_task(reconnect_soon())
        try:
            ok, output = await nodes.execute(wire, {"workspace": "antilog", "path": "README.md"})
        finally:
            await reconnector

        assert ok is True
        assert output == "recovered-after-blip"
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_execute_retries_in_flight_drop_with_identical_action_id(tmp_path):
    storage = Storage(tmp_path / "b09_inflight.db")
    await storage.init()
    try:
        cfg = NodesConfig(enabled=True, token="tok-b09-2", reconnect_grace_seconds=3.0)
        nodes = NodeRegistry(cfg, EventBus(), storage)
        await nodes.start()

        ws1 = _DroppingWs()
        conn1 = await nodes._register_hello(ws1, _manifest("win_laptop"))
        wire = next(d.wire_name for d in nodes.descriptors() if d.remote_name == "write")

        ws2 = _ReplyWs(nodes, "written-once")

        async def drop_then_reconnect():
            await asyncio.sleep(0.05)
            # Simulate abrupt WS close mid-flight.
            nodes._fail_pending_for_conn(conn1, "disconnected")
            if nodes._online.get("win_laptop") is conn1:
                del nodes._online["win_laptop"]
                nodes._last_disconnect_at["win_laptop"] = time.monotonic()
            await asyncio.sleep(0.15)
            await nodes._register_hello(ws2, _manifest("win_laptop"))

        driver = asyncio.create_task(drop_then_reconnect())
        try:
            ok, output = await nodes.execute(
                wire, {"workspace": "antilog", "path": "note.md", "content": "hi"}
            )
        finally:
            await driver

        assert ok is True
        assert output == "written-once"
        assert len(ws1.received_action_ids) == 1
        assert len(ws2.received_action_ids) == 1
        # Exact same action_id guarantees edge IdempotencyLedger deduplication.
        assert ws1.received_action_ids[0] == ws2.received_action_ids[0]
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_execute_fails_fast_for_cold_offline_node_and_respects_grace_expiry(tmp_path):
    storage = Storage(tmp_path / "b09_cold.db")
    await storage.init()
    try:
        cfg = NodesConfig(enabled=True, token="tok-b09-3", reconnect_grace_seconds=0.25)
        nodes = NodeRegistry(cfg, EventBus(), storage)
        await nodes.start()

        # Seed persisted manifest for a device that was NEVER online in this process.
        nodes._manifests["cold_pc"] = {**_manifest("cold_pc"), "last_seen": time.time()}
        nodes._rebuild_descriptors()
        wire = next(d.wire_name for d in nodes.descriptors() if d.remote_name == "read")

        t0 = time.monotonic()
        with pytest.raises(NodeOfflineError):
            await nodes.execute(wire, {"workspace": "antilog", "path": "a.md"})
        assert (time.monotonic() - t0) < 0.15

        # If it DID disconnect recently but never comes back, grace expires cleanly.
        nodes._last_disconnect_at["cold_pc"] = time.monotonic()
        t1 = time.monotonic()
        with pytest.raises(NodeOfflineError):
            await nodes.execute(wire, {"workspace": "antilog", "path": "a.md"})
        elapsed = time.monotonic() - t1
        assert 0.2 <= elapsed < 1.0
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_serve_configures_relaxed_uvicorn_ws_ping_timeouts(monkeypatch):
    import uvicorn
    from svior.web import server as web_server

    captured: dict = {}

    class _FakeServer:
        def __init__(self, config):
            captured["config"] = config

        async def serve(self):
            return None

    monkeypatch.setattr(uvicorn, "Server", _FakeServer)
    monkeypatch.setattr(web_server, "create_server", lambda app, manage_lifecycle=True: object())

    await web_server.serve(object(), host="127.0.0.1", port=18080)
    cfg = captured["config"]
    assert cfg.ws_ping_interval == 30.0
    assert cfg.ws_ping_timeout == 60.0
