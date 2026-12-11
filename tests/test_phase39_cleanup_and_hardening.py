"""Phase 39 regression suite: unified secret redaction and stdio MCP stderr safety."""
from __future__ import annotations

import asyncio
import sys

import pytest

from svior.bus import EventBus
from svior.config import McpServerConfig, SviorConfig
from svior.runtime import RuntimeEngine
from svior.runtime.mcp_client import StdioMcpSession
from svior.secrets import collect_config_secrets, is_sensitive_key, redact_secrets
from svior.storage import Storage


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
