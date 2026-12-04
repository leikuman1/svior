"""Phase 28 regression suite: standalone svior-node client, fail-closed WSS
reverse gateway, local idempotency ledger, cross-machine SHA-256 FileProbe,
and waiting_node offline suspend + reconnect auto-resume."""
from __future__ import annotations

import asyncio
import json
import socket
import time

import httpx
import pytest
import uvicorn

from svior.app import SviorApp
from svior.bus import EventBus
from svior.config import NodesConfig, SviorConfig
from svior.governance import Governance
from svior.node_agent import IdempotencyLedger, NodeAgentClient, NodeExecutor
from svior.nodes import NodeRegistry
from svior.orchestration import Orchestrator
from svior.orchestration.artifacts import NodeFileProbe
from svior.runtime import RuntimeEngine
from svior.storage import Storage
from svior.types import TaskState, sha256_text
from svior.web import create_server


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _json_completion(content: str = "", *, tool_calls: list[dict] | None = None) -> httpx.Response:
    msg: dict = {"role": "assistant", "content": content}
    finish = "stop"
    if tool_calls:
        msg["tool_calls"] = tool_calls
        finish = "tool_calls"
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-p28",
            "object": "chat.completion",
            "created": 1,
            "model": "p28-test",
            "choices": [{"index": 0, "finish_reason": finish, "message": msg}],
            "usage": {"prompt_tokens": 90, "completion_tokens": 18, "total_tokens": 108},
        },
    )


@pytest.mark.asyncio
async def test_node_executor_whitelist_confinement_idempotency_and_sha256_probe(tmp_path):
    ws = tmp_path / "antilog"
    ws.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("top-secret-outside", encoding="utf-8")

    ledger_path = tmp_path / "ledger.json"
    executor = NodeExecutor({"antilog": ws}, allow_exec=False, ledger=IdempotencyLedger(ledger_path))

    # 1. Path traversal & unlisted workspace alias blocked.
    bad_alias = await executor.handle_frame({
        "type": "tool_call", "action_id": "a1", "tool": "read",
        "arguments": {"workspace": "other", "path": "a.txt"},
    })
    assert bad_alias is not None and bad_alias["ok"] is False

    traversal = await executor.handle_frame({
        "type": "tool_call", "action_id": "a2", "tool": "read",
        "arguments": {"workspace": "antilog", "path": "../secret.txt"},
    })
    assert traversal is not None and traversal["ok"] is False
    assert "top-secret-outside" not in traversal["output"]

    # 2. exec rejected when allow_exec=False.
    no_exec = await executor.handle_frame({
        "type": "tool_call", "action_id": "a3", "tool": "exec",
        "arguments": {"workspace": "antilog", "command": "echo hi"},
    })
    assert no_exec is not None and no_exec["ok"] is False

    # 3. Write + edit + idempotency replay across ledger reload.
    started_at = time.time() - 0.2
    w_res = await executor.handle_frame({
        "type": "tool_call", "action_id": "act-write-1", "tool": "write",
        "arguments": {"workspace": "antilog", "path": "note.md", "content": "hello edge"},
    })
    assert w_res is not None and w_res["ok"] is True
    assert (ws / "note.md").read_text("utf-8") == "hello edge"

    # Mutate file externally, then replay same action_id -> ledger returns cached receipt without overwriting!
    (ws / "note.md").write_text("externally-updated", encoding="utf-8")
    reloaded_exec = NodeExecutor({"antilog": ws}, allow_exec=False, ledger=IdempotencyLedger(ledger_path))
    replay = await reloaded_exec.handle_frame({
        "type": "tool_call", "action_id": "act-write-1", "tool": "write",
        "arguments": {"workspace": "antilog", "path": "note.md", "content": "should-not-overwrite"},
    })
    assert replay is not None and replay["ok"] is True and replay.get("deduped") is True
    assert (ws / "note.md").read_text("utf-8") == "externally-updated"

    # 4. probe_artifact returns exact SHA-256 + size without sending file body.
    probe = await reloaded_exec.handle_frame({
        "type": "probe_artifact", "action_id": "probe-1",
        "workspace": "antilog", "rel_path": "note.md", "started_at": started_at,
    })
    assert probe is not None and probe["ok"] is True
    assert probe["data"]["exists"] is True
    assert probe["data"]["sha256"] == sha256_text("externally-updated")
    assert "externally-updated" not in json.dumps(probe)


@pytest.mark.asyncio
async def test_live_websocket_node_auth_rpc_and_artifact_probe(tmp_path):
    cfg_path = tmp_path / "svior.json"
    cfg = SviorConfig(data_dir=str(tmp_path / "cloud"))
    cfg.llm.api_key = "test-p28-llm-key"
    cfg.nodes.enabled = True
    cfg.nodes.token = "test-p28-pair-secret-token"
    cfg.save(cfg_path)

    edge_ws = tmp_path / "win_docs"
    edge_ws.mkdir()
    (edge_ws / "diary.md").write_text("private local diary content", encoding="utf-8")

    app = SviorApp(str(cfg_path))
    await app.start()
    web = create_server(app, manage_lifecycle=False)
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(web, host="127.0.0.1", port=port, log_level="error"))
    srv_task = asyncio.create_task(server.serve())
    for _ in range(100):
        if server.started:
            break
        await asyncio.sleep(0.02)
    assert server.started

    node_client = NodeAgentClient(
        f"ws://127.0.0.1:{port}/api/nodes/ws",
        "test-p28-pair-secret-token",
        "win_pc",
        NodeExecutor({"docs": edge_ws}, allow_exec=False),
        heartbeat_interval=10.0,
    )
    node_task = None
    try:
        # 1. Fail-closed auth: wrong token must be rejected.
        import websockets
        with pytest.raises(Exception):
            async with websockets.connect(
                f"ws://127.0.0.1:{port}/api/nodes/ws",
                additional_headers={"Authorization": "Bearer wrong-token"},
            ) as bad_ws:
                await bad_ws.recv()

        # 2. Valid token connects and registers node:win_pc.* tools.
        node_task = asyncio.create_task(node_client.run_once())
        for _ in range(100):
            if app.nodes.is_online("win_pc"):
                break
            await asyncio.sleep(0.02)
        assert app.nodes.is_online("win_pc")

        # 3. Execute remote read & write via NodeRegistry ToolProvider.
        descs = {d.canonical_name: d for d in app.nodes.descriptors()}
        assert "node:win_pc.read" in descs and "node:win_pc.write" in descs
        assert descs["node:win_pc.read"].availability == "device_bound"

        ok, content = await app.nodes.execute(
            descs["node:win_pc.read"].wire_name,
            {"workspace": "docs", "path": "diary.md"},
        )
        assert ok is True and "private local diary content" in content

        started = time.time() - 0.2
        ok_w, _ = await app.nodes.execute(
            descs["node:win_pc.write"].wire_name,
            {"workspace": "docs", "path": "report.md", "content": "synced-from-cloud"},
        )
        assert ok_w is True

        # 4. Cross-machine NodeFileProbe verifies remote SHA-256 without transferring file contents.
        probe = NodeFileProbe(app.nodes, "win_pc", "docs")
        art = await probe.stat_and_hash("report.md", started)
        assert art.exists is True
        assert art.sha256 == sha256_text("synced-from-cloud")

        # 5. /api/config & /api/snapshot redact node token and expose online status.
        async with httpx.AsyncClient() as client:
            cfg_r = await client.get(f"http://127.0.0.1:{port}/api/config")
            assert cfg_r.status_code == 200
            assert "test-p28-pair-secret-token" not in cfg_r.text
            assert cfg_r.json()["nodes"]["token_configured"] is True

            snap_r = await client.get(f"http://127.0.0.1:{port}/api/snapshot")
            assert snap_r.status_code == 200
            assert "test-p28-pair-secret-token" not in snap_r.text
            assert snap_r.json()["nodes_status"]["online_nodes"] == 1
    finally:
        node_client.stop()
        if node_task is not None:
            node_task.cancel()
            await asyncio.gather(node_task, return_exceptions=True)
        server.should_exit = True
        await asyncio.gather(srv_task, return_exceptions=True)
        await app.stop()


@pytest.mark.asyncio
async def test_waiting_node_suspend_and_auto_resume_when_device_reconnects(tmp_path):
    storage = Storage(tmp_path / "wait.db")
    await storage.init()
    bus = EventBus()
    cfg = SviorConfig(data_dir=str(tmp_path))
    cfg.llm.api_key = "test-p28-wait-key"
    cfg.nodes = NodesConfig(enabled=True, token="test-p28-wait-token")

    edge_ws = tmp_path / "edge_local"
    edge_ws.mkdir()
    (edge_ws / "todo.txt").write_text("buy milk & ship v2", encoding="utf-8")

    nodes = NodeRegistry(cfg.nodes, bus, storage)
    await nodes.start()
    gov = Governance(cfg.governance, bus)

    # Seed persisted manifest for win_pc while it is OFFLINE (simulating laptop lid closed).
    edge_exec = NodeExecutor({"local": edge_ws}, allow_exec=False)
    manifest = edge_exec.hello_manifest("win_pc")
    nodes._manifests["win_pc"] = {
        "node_id": "win_pc",
        "os": manifest["os"],
        "hostname": manifest["hostname"],
        "workspaces": manifest["workspaces"],
        "tools": manifest["tools"],
        "last_seen": time.time(),
    }
    nodes._rebuild_descriptors()
    await nodes._persist_manifests()
    assert not nodes.is_online("win_pc")

    llm_calls = {"n": 0}

    def llm_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        llm_calls["n"] += 1
        # Turn 1 (offline attempt) and Turn 2 (resumed after node online): call node__win_pc__read.
        last_msg = body["messages"][-1]
        if last_msg["role"] == "tool":
            return _json_completion("Read from Windows node: " + last_msg["content"])
        return _json_completion(tool_calls=[{
            "id": f"call-node-read-{llm_calls['n']}",
            "type": "function",
            "function": {
                "name": "node__win_pc__read",
                "arguments": json.dumps({"workspace": "local", "path": "todo.txt"}),
            },
        }])

    engine = RuntimeEngine(cfg, bus, storage, governance=gov, nodes=nodes)
    engine.llm.client = httpx.AsyncClient(transport=httpx.MockTransport(llm_handler))

    async def execute_role(**kwargs):
        return await engine.run(**kwargs)

    orch = Orchestrator(storage, bus, execute_role, workspace_root=tmp_path / "ws",
                        poll_interval=0.05, node_registry=nodes)
    nodes.add_online_hook(orch.wake_waiting_node)
    await orch.start()
    try:
        # 1. Submit direct background task while win_pc is offline -> suspends into waiting_node!
        task = await orch.submit("Read todo.txt from win_pc", session_id="local", mode="direct")
        for _ in range(120):
            cur = await storage.get_task(task.id)
            if cur and cur.state == TaskState.waiting_node:
                break
            await asyncio.sleep(0.02)
        cur = await storage.get_task(task.id)
        assert cur is not None and cur.state == TaskState.waiting_node
        assert cur.result.get("waiting_node") == "win_pc"
        details = await orch.task_details(task.id)
        assert details["status"] == "waiting_node"

        # 2. Simulate win_pc coming back online with an in-memory paired WS stub.
        class _LoopbackWs:
            async def send_text(self, text: str) -> None:
                frame = json.loads(text)
                if frame.get("type") in {"tool_call", "probe_artifact"}:
                    reply = await edge_exec.handle_frame(frame)
                    if reply is not None:
                        aid = str(reply.get("action_id") or "")
                        pair = nodes._pending.pop(aid, None)
                        if pair is not None and not pair[1].done():
                            pair[1].set_result(reply)

            async def close(self, **_kw) -> None:
                return None

        await nodes._register_hello(_LoopbackWs(), manifest)
        assert nodes.is_online("win_pc")

        # 3. Orchestrator automatically woke the suspended task and completed it!
        for _ in range(150):
            cur = await storage.get_task(task.id)
            if cur and cur.state == TaskState.accepted:
                break
            await asyncio.sleep(0.02)
        cur = await storage.get_task(task.id)
        assert cur is not None and cur.state == TaskState.accepted
        assert "buy milk & ship v2" in str(cur.result.get("output", ""))
    finally:
        await orch.stop()
        await engine.close()
        await nodes.stop()
        await bus.close()
        await storage.close()


def test_phase27_legacy_default_migrates_to_include_node_wildcard(tmp_path):
    p27_path = tmp_path / "p27_svior.json"
    p27_path.write_text(
        json.dumps({
            "governance": {
                "rules": [{
                    "match": "default",
                    "allowed_tools": [
                        "read", "glob", "grep", "write", "edit", "bash",
                        "memory_search", "memory_save", "memory_revoke",
                        "spawn_task", "check_task", "cancel_task",
                        "mcp:*",
                    ],
                }]
            }
        }),
        encoding="utf-8",
    )
    loaded = SviorConfig.load(p27_path)
    assert "node:*" in loaded.governance.rules[0].allowed_tools


@pytest.mark.asyncio
async def test_node_pair_endpoint_mints_token_and_keeps_config_redacted(tmp_path):
    import base64
    from fastapi.testclient import TestClient

    cfg_path = tmp_path / "svior.json"
    cfg = SviorConfig(data_dir=str(tmp_path))
    cfg.llm.api_key = "test-p28-pair-api-key"
    cfg.save(cfg_path)

    app = SviorApp(str(cfg_path))
    await app.start()
    try:
        web = create_server(app)
        with TestClient(web) as client:
            res = client.post("/api/nodes/pair", json={"host_hint": "svior-agent"})
            assert res.status_code == 200
            body = res.json()
            assert body["ok"] is True
            token = body["token"]
            pair_code = body["pair_code"]
            assert token.startswith("svnode_")
            assert pair_code.startswith("svior-pair:")

            # Decode pair_code payload and verify structure.
            raw_b64 = pair_code[len("svior-pair:"):]
            padded = raw_b64 + "=" * (-len(raw_b64) % 4)
            decoded = json.loads(base64.urlsafe_b64decode(padded))
            assert decoded["token"] == token
            assert decoded["ssh_host"] == "svior-agent"

            # Verify live NodeRegistry accepts minted token immediately.
            assert app.nodes.verify_token(f"Bearer {token}") is True

            # GET /api/config must NEVER leak the raw minted token.
            cfg_res = client.get("/api/config")
            assert cfg_res.status_code == 200
            assert token not in cfg_res.text
            assert cfg_res.json()["nodes"]["token_configured"] is True
    finally:
        await app.stop()


@pytest.mark.asyncio
async def test_edge_node_system_prompt_is_static_and_explains_paired_device(tmp_path):
    storage = Storage(tmp_path / "sys_prompt.db")
    await storage.init()
    bus = EventBus()
    cfg = SviorConfig(data_dir=str(tmp_path))
    cfg.llm.api_key = "test-p28-sys-key"
    cfg.nodes = NodesConfig(enabled=True, token="test-p28-sys-token")

    edge_ws = tmp_path / "antilog"
    edge_ws.mkdir()
    nodes = NodeRegistry(cfg.nodes, bus, storage)
    await nodes.start()
    gov = Governance(cfg.governance, bus)

    edge_exec = NodeExecutor({"antilog": edge_ws}, allow_exec=False)
    manifest = edge_exec.hello_manifest("laptop-win")
    manifest["os"] = "windows-x86_64"
    nodes._manifests["laptop-win"] = {
        "node_id": "laptop-win",
        "os": "windows-x86_64",
        "hostname": "LAPTOP-WIN",
        "workspaces": ["antilog"],
        "tools": manifest["tools"],
        "last_seen": 1000.0,
    }
    nodes._rebuild_descriptors()

    captured: list[dict] = []

    def llm_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        captured.append(body)
        return _json_completion("ok")

    engine = RuntimeEngine(cfg, bus, storage, governance=gov, nodes=nodes)
    engine.llm.client = httpx.AsyncClient(transport=httpx.MockTransport(llm_handler))
    try:
        # Run 1: node is offline.
        res1 = await engine.run("Can you connect to my Windows PC?", session_id="local")
        assert res1["ok"] is True

        # Run 2: node comes online with a newer last_seen timestamp.
        class _DummyWs:
            async def send_text(self, _text: str) -> None:
                return None

            async def close(self, **_kw) -> None:
                return None

        await nodes._register_hello(_DummyWs(), manifest)
        assert nodes.is_online("laptop-win")

        res2 = await engine.run("Can you connect to my Windows PC?", session_id="local")
        assert res2["ok"] is True

        assert len(captured) == 2
        sys1 = captured[0]["messages"][0]["content"]
        sys2 = captured[1]["messages"][0]["content"]
        # KV-Cache invariant: system prompt must be byte-identical across offline/online flaps.
        assert sys1 == sys2
        assert "laptop-win" in sys1
        assert "windows-x86_64" in sys1
        assert "antilog" in sys1
        assert "node__laptop-win__*" in sys1
        assert "list_workspaces" in sys1

        tool_descs = {
            t["function"]["name"]: t["function"]["description"]
            for t in captured[1]["tools"]
        }
        assert "[Paired windows-x86_64 device 'laptop-win', workspaces: antilog]" in tool_descs["node__laptop-win__read"]
    finally:
        await engine.close()
        await nodes.stop()
        await bus.close()
        await storage.close()


