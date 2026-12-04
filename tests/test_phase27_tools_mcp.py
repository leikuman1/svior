"""Phase 27 regression suite: ToolRegistry, fnmatch namespace governance,
Streamable HTTP/SSE and stdio MCP clients, lazy on-demand schema loading,
and MCP secret redaction / hot-reload."""
from __future__ import annotations

import json
import re
import sys

import httpx
import pytest
from fastapi.testclient import TestClient

from svior.app import SviorApp
from svior.bus import EventBus
from svior.config import GovernanceConfig, McpConfig, McpServerConfig, PolicyRule, SviorConfig
from svior.governance import Governance
from svior.runtime import McpManager, RuntimeEngine, ToolDescriptor, ToolRegistry
from svior.runtime.registry import sanitize_wire_name
from svior.storage import Storage
from svior.types import Decision
from svior.web import create_server


def _json_completion(content: str = "", *, tool_calls: list[dict] | None = None) -> httpx.Response:
    msg: dict = {"role": "assistant", "content": content}
    finish = "stop"
    if tool_calls:
        msg["tool_calls"] = tool_calls
        finish = "tool_calls"
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-p27",
            "object": "chat.completion",
            "created": 1,
            "model": "p27-test",
            "choices": [{"index": 0, "finish_reason": finish, "message": msg}],
            "usage": {"prompt_tokens": 90, "completion_tokens": 18, "total_tokens": 108},
        },
    )


def test_fnmatch_namespace_governance_and_deny_precedence():
    rule = PolicyRule(
        allowed_tools=["cloud:*", "memory:*", "mcp:github.*", "node:win_pc.read"],
        denied_tools=["mcp:github.delete_*"],
        approval_tools=["*:bash", "mcp:github.create_*"],
    )

    # auto mode (default)
    auto_gov = Governance(GovernanceConfig(mode="auto"))
    assert auto_gov.decide("read", rule) == Decision.allow
    assert auto_gov.decide("bash", rule) == Decision.approval
    assert auto_gov.decide("memory_search", rule) == Decision.allow
    assert auto_gov.decide(
        "mcp__github__list_issues", rule, canonical_name="mcp:github.list_issues", read_only=True
    ) == Decision.allow
    assert auto_gov.decide(
        "mcp__github__create_issue", rule, canonical_name="mcp:github.create_issue", read_only=False
    ) == Decision.approval
    assert auto_gov.decide(
        "mcp__github__delete_repo", rule, canonical_name="mcp:github.delete_repo", high_risk=True
    ) == Decision.deny
    assert auto_gov.decide(
        "node__win_pc__read", rule, canonical_name="node:win_pc.read", read_only=True
    ) == Decision.allow
    assert auto_gov.decide(
        "node__win_pc__open_app", rule, canonical_name="node:win_pc.open_app"
    ) == Decision.deny
    # High-risk MCP annotation forces approval in auto mode even without explicit approval_tools entry.
    assert auto_gov.decide(
        "mcp__github__force_push", rule, canonical_name="mcp:github.force_push", high_risk=True
    ) == Decision.approval

    # ask mode: read_only MCP allows, non-read-only MCP asks approval.
    ask_gov = Governance(GovernanceConfig(mode="ask"))
    assert ask_gov.decide(
        "mcp__github__list_issues", rule, canonical_name="mcp:github.list_issues", read_only=True
    ) == Decision.allow
    assert ask_gov.decide(
        "mcp__github__comment_pr", rule, canonical_name="mcp:github.comment_pr", read_only=False
    ) == Decision.approval

    # full_auto mode: allowed tools bypass approval, but denied_tools STILL denied!
    full_gov = Governance(GovernanceConfig(mode="full_auto"))
    assert full_gov.decide(
        "mcp__github__create_issue", rule, canonical_name="mcp:github.create_issue"
    ) == Decision.allow
    assert full_gov.decide(
        "mcp__github__delete_repo", rule, canonical_name="mcp:github.delete_repo"
    ) == Decision.deny

    # Wire name sanitizer always conforms to OpenAI/DeepSeek tool name grammar.
    long_wire = sanitize_wire_name("mcp", "my.company-server", "very.long.dotted/tool.name." + "x" * 60)
    assert re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", long_wire)


@pytest.mark.asyncio
async def test_http_mcp_client_supports_json_sse_pagination_and_session_header():
    seen_headers: list[dict[str, str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_headers.append({k.lower(): v for k, v in req.headers.items()})
        body = json.loads(req.content)
        method = body["method"]
        req_id = body.get("id")
        if method == "initialize":
            return httpx.Response(
                200,
                headers={"Mcp-Session-Id": "sess-mcp-01", "Content-Type": "application/json"},
                json={"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": "2025-03-26", "capabilities": {}}},
            )
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/list":
            cursor = (body.get("params") or {}).get("cursor")
            if not cursor:
                return httpx.Response(
                    200,
                    json={
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "tools": [{
                                "name": "search_docs",
                                "description": "Search cloud docs",
                                "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]},
                                "annotations": {"readOnlyHint": True},
                            }],
                            "nextCursor": "page-2",
                        },
                    },
                )
            # Return second page as SSE text/event-stream to verify SSE parsing.
            sse_payload = (
                "event: message\n"
                + "data: "
                + json.dumps({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "tools": [{
                            "name": "purge_cache",
                            "description": "Purge CDN cache",
                            "inputSchema": {"type": "object", "properties": {"zone": {"type": "string"}}},
                            "annotations": {"destructiveHint": True},
                        }]
                    },
                })
                + "\n\n"
            )
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, text=sse_payload)
        if method == "tools/call":
            tool_name = body["params"]["name"]
            q = body["params"]["arguments"].get("q", "")
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": f"hit:{tool_name}:{q}"}], "isError": False},
                },
            )
        raise AssertionError(f"Unexpected MCP RPC: {method}")

    srv = McpServerConfig(
        name="docs",
        enabled=True,
        transport="http",
        url="https://mcp.example.test/rpc",
        auth_token="test-p27-mcp-bearer-token",
    )
    manager = McpManager(
        McpConfig(enabled=True, servers=[srv]),
        http_client_factory=lambda _s: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    await manager.start()
    try:
        descs = {d.canonical_name: d for d in manager.descriptors()}
        assert set(descs) == {"mcp:docs.search_docs", "mcp:docs.purge_cache"}
        assert descs["mcp:docs.search_docs"].read_only is True
        assert descs["mcp:docs.purge_cache"].high_risk is True

        ok, output = await manager.execute(descs["mcp:docs.search_docs"].wire_name, {"q": "kv-cache"})
        assert ok is True
        assert output == "hit:search_docs:kv-cache"

        # Verify Bearer token and Mcp-Session-Id propagated after initialize.
        assert seen_headers[0]["authorization"] == "Bearer test-p27-mcp-bearer-token"
        assert seen_headers[-1]["mcp-session-id"] == "sess-mcp-01"
        summary = manager.status_summary()
        assert summary["connected_servers"] == 1
        assert summary["total_tools"] == 2
    finally:
        await manager.stop()


@pytest.mark.asyncio
async def test_stdio_mcp_client_real_subprocess_roundtrip(tmp_path):
    server_script = tmp_path / "echo_mcp_server.py"
    server_script.write_text(
        """import json, sys
for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    method = msg.get("method")
    req_id = msg.get("id")
    if method == "initialize":
        resp = {"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": "2025-03-26", "capabilities": {}}}
    elif method == "tools/list":
        resp = {"jsonrpc": "2.0", "id": req_id, "result": {"tools": [
            {"name": "ping", "description": "Ping stdio server", "inputSchema": {"type": "object", "properties": {"msg": {"type": "string"}}}, "annotations": {"readOnlyHint": True}}
        ]}}
    elif method == "tools/call":
        arg = (msg.get("params") or {}).get("arguments") or {}
        resp = {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": "pong:" + str(arg.get("msg", ""))}], "isError": False}}
    else:
        continue
    sys.stdout.write(json.dumps(resp) + "\\n")
    sys.stdout.flush()
""",
        encoding="utf-8",
    )
    srv = McpServerConfig(
        name="local_echo",
        enabled=True,
        transport="stdio",
        command=sys.executable,
        args=["-u", str(server_script)],
        timeout=15.0,
    )
    manager = McpManager(McpConfig(enabled=True, servers=[srv]))
    await manager.start()
    try:
        descs = manager.descriptors()
        assert len(descs) == 1
        assert descs[0].canonical_name == "mcp:local_echo.ping"
        ok, out = await manager.execute(descs[0].wire_name, {"msg": "hello-stdio"})
        assert ok is True
        assert out == "pong:hello-stdio"
    finally:
        await manager.stop()


class _BulkFakeProvider:
    """Fake external provider with N tools to test lazy schema catalog & governance."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self._descs = [
            ToolDescriptor(
                wire_name=f"mcp__bulk__read_{i}",
                canonical_name=f"mcp:bulk.read_{i}",
                namespace="mcp",
                description=f"Read resource {i}",
                parameters={"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
                read_only=True,
            )
            for i in range(3)
        ] + [
            ToolDescriptor(
                wire_name="mcp__bulk__danger_drop",
                canonical_name="mcp:bulk.danger_drop",
                namespace="mcp",
                description="Drop remote table",
                parameters={"type": "object", "properties": {"table": {"type": "string"}}, "required": ["table"]},
                read_only=False,
                high_risk=True,
            )
        ]

    def descriptors(self) -> list[ToolDescriptor]:
        return list(self._descs)

    async def execute(self, wire_name: str, args: dict) -> tuple[bool, str]:
        self.calls.append((wire_name, args))
        return True, f"executed:{wire_name}:{args}"


@pytest.mark.asyncio
async def test_lazy_schema_loading_and_governance_enforcement_through_call_tool(tmp_path):
    storage = Storage(tmp_path / "lazy.db")
    await storage.init()
    bus = EventBus()
    cfg = SviorConfig(data_dir=str(tmp_path))
    cfg.llm.api_key = "test-p27-lazy-key"
    cfg.mcp.lazy_schema_threshold = 2  # 4 external tools > 2 -> switch to catalog + describe_tool/call_tool

    fake_provider = _BulkFakeProvider()
    gov = Governance(GovernanceConfig(mode="auto"), bus)
    engine = RuntimeEngine(cfg, bus, storage, governance=gov, extra_providers=[fake_provider])

    approvals_seen: list[dict] = []

    async def on_approval(ev):
        approvals_seen.append(ev.payload)
        # Deny the high-risk deferred tool call to verify call_tool cannot bypass approval!
        engine.approvals.resolve(ev.payload["id"], False)

    unsub = bus.subscribe(on_approval, "approval_requested")
    requests_seen: list[dict] = []
    step = {"n": 0}

    def llm_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        requests_seen.append(body)
        step["n"] += 1
        if step["n"] == 1:
            return _json_completion(tool_calls=[{
                "id": "call-desc-1",
                "type": "function",
                "function": {"name": "describe_tool", "arguments": json.dumps({"tool_name": "mcp:bulk.read_0"})},
            }])
        if step["n"] == 2:
            return _json_completion(tool_calls=[{
                "id": "call-exec-read",
                "type": "function",
                "function": {"name": "call_tool", "arguments": json.dumps({"tool_name": "mcp:bulk.read_0", "arguments": {"id": "42"}})},
            }])
        if step["n"] == 3:
            return _json_completion(tool_calls=[{
                "id": "call-exec-danger",
                "type": "function",
                "function": {"name": "call_tool", "arguments": json.dumps({"tool_name": "mcp:bulk.danger_drop", "arguments": {"table": "users"}})},
            }])
        return _json_completion("read succeeded, danger_drop was denied")

    engine.llm.client = httpx.AsyncClient(transport=httpx.MockTransport(llm_handler))
    try:
        res = await engine.run("inspect and run bulk tools", session_id="local", workspace=str(tmp_path))
        assert res["ok"] is True

        # 1. Raw external schemas were omitted; describe_tool & call_tool were bound instead.
        bound_names = {t["function"]["name"] for t in requests_seen[0].get("tools") or []}
        assert "describe_tool" in bound_names and "call_tool" in bound_names
        assert "mcp__bulk__read_0" not in bound_names
        assert "mcp__bulk__danger_drop" not in bound_names
        # Static catalog appeared in system prompt.
        system_msg = requests_seen[0]["messages"][0]["content"]
        assert "External Tools Catalog" in system_msg
        assert "mcp:bulk.read_0" in system_msg

        # 2. describe_tool returned full parameter schema; call_tool executed read_0 cleanly.
        desc_reply = json.loads(requests_seen[1]["messages"][-1]["content"])
        assert desc_reply["ok"] is True
        assert '"id"' in desc_reply["output"]
        assert fake_provider.calls == [("mcp__bulk__read_0", {"id": "42"})]

        # 3. High-risk deferred tool triggered human approval naming the canonical target tool and was blocked on deny!
        assert len(approvals_seen) == 1
        assert "mcp:bulk.danger_drop" in approvals_seen[0]["summary"]
        danger_reply = json.loads(requests_seen[3]["messages"][-1]["content"])
        assert danger_reply["ok"] is False

        # 4. Planner role only sees read-only external tools.
        reg = ToolRegistry()
        reg.register(fake_provider)
        planner_descs = reg.permitted_descriptors(gov, PolicyRule(), role="planner")
        assert all(d.read_only for d in planner_descs)
        assert all(d.canonical_name != "mcp:bulk.danger_drop" for d in planner_descs)
    finally:
        unsub()
        await engine.close()
        await bus.close()
        await storage.close()


@pytest.mark.asyncio
async def test_svior_app_mcp_hot_reload_wildcard_rules_and_secret_redaction(tmp_path):
    cfg_path = tmp_path / "svior.json"
    cfg = SviorConfig(data_dir=str(tmp_path))
    cfg.llm.api_key = "test-p27-llm-key"
    cfg.save(cfg_path)

    app = SviorApp(str(cfg_path))
    await app.start()
    try:
        # 1. Save wildcard governance rule + disabled MCP server with secret token -> hot-reloaded, zero restart needed.
        res = await app.save_settings({
            "_revision": 0,
            "governance": {
                "rules": [{
                    "match": "default",
                    "allowed_tools": ["cloud:*", "memory:*", "task:*", "mcp:search.*"],
                    "denied_tools": ["mcp:search.admin_*"],
                    "approval_tools": ["*:bash", "mcp:search.write"],
                }]
            },
            "mcp": {
                "enabled": True,
                "lazy_schema_threshold": 10,
                "servers": [{
                    "name": "search",
                    "enabled": False,
                    "transport": "http",
                    "url": "https://search.example.test/mcp",
                    "auth_token": "test-p27-ultra-secret-token",
                    "headers": {"X-Api-Key": "test-p27-header-secret", "X-Region": "cn"},
                }],
            },
        })
        assert res["ok"] is True
        assert res["restart_required"] == []
        assert "mcp" in res["reloaded"]

        # 2. Verify /api/config & /api/snapshot never expose MCP secrets.
        web = create_server(app)
        with TestClient(web) as client:
            cfg_resp = client.get("/api/config")
            assert cfg_resp.status_code == 200
            assert "test-p27-ultra-secret-token" not in cfg_resp.text
            assert "test-p27-header-secret" not in cfg_resp.text
            srv = cfg_resp.json()["mcp"]["servers"][0]
            assert "auth_token" not in srv
            assert srv["auth_token_configured"] is True
            assert srv["headers"]["X-Region"] == "cn"
            assert srv["headers"]["X-Api-Key"] == ""
            assert "X-Api-Key" in srv["configured_headers"]

            # 3. Updating server URL without resending auth_token preserves existing saved token.
            upd = client.post(
                "/api/settings",
                json={
                    "_revision": cfg_resp.json()["_revision"],
                    "mcp": {
                        "enabled": True,
                        "lazy_schema_threshold": 10,
                        "servers": [{
                            "name": "search",
                            "enabled": False,
                            "transport": "http",
                            "url": "https://search-v2.example.test/mcp",
                        }],
                    },
                },
            )
            assert upd.status_code == 200
            assert app.config.mcp.servers[0].auth_token == "test-p27-ultra-secret-token"
            assert app.config.mcp.servers[0].url == "https://search-v2.example.test/mcp"

            # 4. /api/mcp/reload and /api/snapshot report mcp_status cleanly.
            rel = client.post("/api/mcp/reload")
            assert rel.status_code == 200
            assert rel.json()["total_servers"] == 1

            snap = client.get("/api/snapshot")
            assert snap.status_code == 200
            assert snap.json()["mcp_status"]["total_servers"] == 1
            assert "test-p27-ultra-secret-token" not in snap.text
    finally:
        await app.stop()


def test_legacy_default_allowed_tools_migrates_to_include_task_and_mcp(tmp_path):
    legacy_path = tmp_path / "legacy_svior.json"
    legacy_path.write_text(
        json.dumps({
            "governance": {
                "mode": "auto",
                "rules": [
                    {
                        "match": "default",
                        "allowed_tools": [
                            "read", "glob", "grep", "write", "edit", "bash",
                            "memory_search", "memory_save", "memory_revoke",
                        ],
                        "denied_tools": [],
                        "approval_tools": ["bash"],
                    },
                    {
                        "match": "user:guest1",
                        "allowed_tools": ["read", "glob", "grep"],
                    },
                ],
            }
        }),
        encoding="utf-8",
    )
    loaded = SviorConfig.load(legacy_path)
    default_rule = loaded.governance.rules[0]
    guest_rule = loaded.governance.rules[1]
    assert "spawn_task" in default_rule.allowed_tools
    assert "mcp:*" in default_rule.allowed_tools
    # Custom/non-default rules must never be broadened.
    assert guest_rule.allowed_tools == ["read", "glob", "grep"]

