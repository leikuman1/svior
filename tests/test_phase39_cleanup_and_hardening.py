"""Phase 39 regression suite: unified secret redaction, stdio MCP stderr safety,
edge-node heartbeat timeout & outbox leak removal, API body validation, and FTS batching."""
from __future__ import annotations

import asyncio
import json
import sys
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from svior.app import SviorApp
from svior.bus import EventBus
from svior.config import McpServerConfig, NodesConfig, SviorConfig
from svior.nodes import NodeOfflineError, NodeRegistry
from svior.runtime import RuntimeEngine
from svior.runtime.mcp_client import StdioMcpSession
from svior.secrets import collect_config_secrets, is_sensitive_key, redact_secrets
from svior.storage import Storage
from svior.types import MemoryLayer, MemoryRecord
from svior.web import create_server


def test_unified_secret_collection_and_engine_redaction(tmp_path, monkeypatch):
    monkeypatch.setenv("SVIOR_EMBED_API_KEY", "sk-env-embed-secret-999")
    cfg = SviorConfig(data_dir=str(tmp_path / "data"))
    cfg.llm.api_key = "sk-llm-secret-111"
    cfg.embedding.api_key = "sk-cfg-embed-secret-222"
    cfg.executor.api_key = "sk-exec-secret-333"
    cfg.feishu.app_secret = "feishu-secret-444"
    cfg.nodes.token = "svnode-token-555"
    cfg.mcp.servers = [
        McpServerConfig(
            name="demo",
            transport="http",
            url="https://example.com/mcp",
            auth_token="mcp-bearer-666",
            headers={"X-API-Key": "mcp-header-777", "X-Normal": "public-value"},
            env={"SERVICE_SECRET": "mcp-env-888", "SHORT": "123"},
        )
    ]

    secrets = collect_config_secrets(cfg)
    for expected in (
        "sk-llm-secret-111",
        "sk-cfg-embed-secret-222",
        "sk-env-embed-secret-999",
        "sk-exec-secret-333",
        "feishu-secret-444",
        "svnode-token-555",
        "mcp-bearer-666",
        "mcp-header-777",
        "mcp-env-888",
    ):
        assert expected in secrets
    assert "public-value" not in secrets
    assert "123" not in secrets
    assert is_sensitive_key("Authorization")
    assert not is_sensitive_key("Content-Type")

    engine = RuntimeEngine(cfg, EventBus(), Storage(tmp_path / "svior.db"))
    sample = "leak sk-cfg-embed-secret-222 and sk-env-embed-secret-999 and mcp-header-777"
    redacted = engine._redact(sample)
    assert "sk-cfg-embed-secret-222" not in redacted
    assert "sk-env-embed-secret-999" not in redacted
    assert "mcp-header-777" not in redacted
    assert redact_secrets("a=secret", ["secret"], "[X]") == "a=[X]"


@pytest.mark.asyncio
async def test_stdio_mcp_does_not_deadlock_on_large_stderr():
    # Writes >128KB to stderr before responding to initialize/tools/list/tools/call.
    script = (
        "import json, sys\n"
        "sys.stderr.write('X' * 150000 + '\\n')\n"
        "sys.stderr.flush()\n"
        "for line in sys.stdin:\n"
        "    req = json.loads(line)\n"
        "    if 'id' not in req:\n"
        "        continue\n"
        "    m = req['method']\n"
        "    if m == 'initialize':\n"
        "        res = {'protocolVersion': '2025-03-26', 'capabilities': {}}\n"
        "    elif m == 'tools/list':\n"
        "        res = {'tools': [{'name': 'ping', 'description': 'ping', 'inputSchema': {'type': 'object'}}]}\n"
        "    else:\n"
        "        res = {'content': [{'type': 'text', 'text': 'pong'}]}\n"
        "    sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': req['id'], 'result': res}) + '\\n')\n"
        "    sys.stdout.flush()\n"
    )
    session = StdioMcpSession(
        McpServerConfig(name="noisy", transport="stdio", command=sys.executable, args=["-c", script], timeout=10.0)
    )
    try:
        tools = await asyncio.wait_for(session.connect(), timeout=5.0)
        assert [t["name"] for t in tools] == ["ping"]
        ok, output = await asyncio.wait_for(session.call_tool("ping", {}), timeout=5.0)
        assert ok is True
        assert output == "pong"
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_offline_node_does_not_write_outbox_kv(tmp_path):
    storage = Storage(tmp_path / "svior.db")
    await storage.init()
    try:
        registry = NodeRegistry(NodesConfig(enabled=True, token="tok-123"), EventBus(), storage)
        registry._manifests["edge1"] = {
            "node_id": "edge1",
            "os": "linux",
            "workspaces": ["proj"],
            "tools": [{"name": "read", "description": "read file", "parameters": {"type": "object"}}],
        }
        registry._rebuild_descriptors()
        wire = registry.descriptors()[0].wire_name
        with pytest.raises(NodeOfflineError):
            await registry.execute(wire, {})
        outbox_rows = await storage._run(
            lambda c: c.execute("SELECT key FROM kv WHERE key LIKE 'nodes:outbox:%'").fetchall()
        )
        assert outbox_rows == []
    finally:
        await storage.close()


@pytest.mark.asyncio
async def test_node_websocket_enforces_heartbeat_timeout():
    closed: list[tuple[int, str]] = []
    sent: list[dict] = []

    class _SilentWebSocket:
        headers = {"authorization": "Bearer tok-hb"}
        client = SimpleNamespace(host="127.0.0.1")

        def __init__(self):
            self._calls = 0

        async def accept(self):
            pass

        async def receive_text(self):
            self._calls += 1
            if self._calls == 1:
                return json.dumps({"type": "hello", "node_id": "silent_node", "os": "linux", "tools": []})
            await asyncio.sleep(5.0)
            return ""

        async def send_text(self, text: str):
            sent.append(json.loads(text))

        async def close(self, code: int = 1000, reason: str = ""):
            closed.append((code, reason))

    registry = NodeRegistry(NodesConfig(enabled=True, token="tok-hb", heartbeat_timeout=0.12), EventBus())
    ws = _SilentWebSocket()
    await asyncio.wait_for(registry.handle_websocket(ws), timeout=2.0)

    assert any(msg.get("type") == "welcome" for msg in sent)
    assert closed and closed[0][0] == 1001 and "Heartbeat" in closed[0][1]
    assert not registry.is_online("silent_node")


def test_memories_and_bindings_reject_non_object_json_with_400(tmp_path):
    cfg = SviorConfig(data_dir=str(tmp_path / "data"))
    cfg.embedding.enabled = False
    cfg_path = tmp_path / "svior.json"
    cfg.save(cfg_path)
    app = SviorApp(str(cfg_path))
    web = create_server(app, manage_lifecycle=True)

    with TestClient(web) as client:
        for endpoint in ("/api/memories", "/api/identity/bindings"):
            resp_bad = client.post(endpoint, content="{bad json", headers={"content-type": "application/json"})
            assert resp_bad.status_code == 400
            resp_list = client.post(endpoint, json=["not", "an", "object"])
            assert resp_list.status_code == 400


@pytest.mark.asyncio
async def test_storage_search_fts_batch_preserves_matches(tmp_path):
    storage = Storage(tmp_path / "svior.db")
    await storage.init()
    try:
        r1 = MemoryRecord(id="mem-1", layer=MemoryLayer.semantic_fact, scope="local", content="alpha beta rocket")
        r2 = MemoryRecord(id="mem-2", layer=MemoryLayer.semantic_fact, scope="local", content="rocket propulsion guide")
        await storage.upsert_memory(r1)
        await storage.upsert_memory(r2)
        hits = await storage.search_fts("rocket", limit=10)
        assert {h.id for h in hits} == {"mem-1", "mem-2"}
    finally:
        await storage.close()
