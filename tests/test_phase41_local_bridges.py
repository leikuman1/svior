"""Phase 41 regression suite: Feishu local bridges security boundaries,
KV-Cache & context isolation, and live WS timeout screenshot upload."""
from __future__ import annotations

import asyncio
import json
import socket
import time
from typing import Any

import httpx
import pytest
import uvicorn
import websockets

from _edge_stub import StubNodeExecutor
from svior.app import SviorApp
from svior.config import SviorConfig
from svior.local_bridge import LocalBridgeService, _MAX_MSG_ROUTES
from svior.types import ChannelMessage
from svior.web import create_server

# Minimal valid 1x1 PNG (base64) for timeout screenshot upload test.
_TINY_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _FeishuMockRecorder:
    """httpx.MockTransport handler recording Feishu tenant token, messages, patches, and image uploads."""

    def __init__(self) -> None:
        self.sent_messages: list[dict[str, Any]] = []
        self.patched_cards: list[dict[str, Any]] = []
        self._msg_seq = 0
        self._img_seq = 0

    def handler(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path.endswith("/auth/v3/tenant_access_token/internal"):
            return httpx.Response(
                200,
                json={"code": 0, "tenant_access_token": "t-p41-token", "expire": 7200},
            )
        if req.method == "POST" and path.endswith("/im/v1/images"):
            assert req.headers.get("Authorization") == "Bearer t-p41-token"
            self._img_seq += 1
            return httpx.Response(200, json={"code": 0, "data": {"image_key": f"img_p41_{self._img_seq}"}})
        if req.method == "POST" and path.endswith("/im/v1/messages"):
            assert req.headers.get("Authorization") == "Bearer t-p41-token"
            self._msg_seq += 1
            msg_id = f"om_bot_{self._msg_seq}"
            body = json.loads(req.content)
            rec = {
                "message_id": msg_id,
                "receive_id": body["receive_id"],
                "receive_id_type": req.url.params.get("receive_id_type", ""),
                "msg_type": body["msg_type"],
                "content": json.loads(body["content"]),
            }
            self.sent_messages.append(rec)
            return httpx.Response(200, json={"code": 0, "data": {"message_id": msg_id}})
        if req.method == "PATCH" and "/im/v1/messages/" in path:
            assert req.headers.get("Authorization") == "Bearer t-p41-token"
            msg_id = path.rsplit("/", 1)[-1]
            body = json.loads(req.content)
            self.patched_cards.append({"message_id": msg_id, "card": json.loads(body["content"])})
            return httpx.Response(200, json={"code": 0, "data": {}})
        raise AssertionError(f"Unexpected Feishu API request: {req.method} {req.url}")

    def card_texts_for(self, message_id: str) -> list[str]:
        texts: list[str] = []
        for m in self.sent_messages:
            if m["message_id"] == message_id and m["msg_type"] == "interactive":
                texts.append(_extract_card_markdown(m["content"]))
        for p in self.patched_cards:
            if p["message_id"] == message_id:
                texts.append(_extract_card_markdown(p["card"]))
        return texts

    def last_card_for(self, message_id: str) -> dict[str, Any]:
        for p in reversed(self.patched_cards):
            if p["message_id"] == message_id:
                return p["card"]
        for m in reversed(self.sent_messages):
            if m["message_id"] == message_id and m["msg_type"] == "interactive":
                return m["content"]
        raise AssertionError(f"No card found for {message_id}")


def _extract_card_markdown(card: dict[str, Any]) -> str:
    elements = (card.get("body") or {}).get("elements") or []
    parts = [str(el.get("content") or "") for el in elements if el.get("tag") == "markdown"]
    return "\n".join(parts)


def _card_has_cancel_button(card: dict[str, Any]) -> bool:
    for el in (card.get("body") or {}).get("elements") or []:
        if el.get("tag") == "column_set":
            for col in el.get("columns") or []:
                for btn in col.get("elements") or []:
                    for beh in btn.get("behaviors") or []:
                        if (beh.get("value") or {}).get("action") == "cancel_bridge":
                            return True
    return False


async def _wait_for(predicate, *, timeout: float = 5.0, interval: float = 0.02) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(interval)
    raise AssertionError("Timed out waiting for condition")


@pytest.mark.asyncio
async def test_bridge_security_boundaries_debounce_bypass_and_llm_isolation(tmp_path):
    cfg_path = tmp_path / "svior.json"
    cfg = SviorConfig(data_dir=str(tmp_path))
    cfg.llm.api_key = "test-p41-llm-key"
    cfg.feishu.enabled = False
    cfg.feishu.app_id = "cli_p41_iso"
    cfg.feishu.app_secret = "test-p41-feishu-secret"
    cfg.feishu.admin_users = ["ou_admin"]
    cfg.feishu.allowed_users = ["ou_allowed"]
    cfg.feishu.debounce_seconds = 0.25
    cfg.nodes.enabled = True
    cfg.nodes.token = "test-p41-node-token"
    cfg.save(cfg_path)

    app = SviorApp(str(cfg_path))
    await app.start()
    recorder = _FeishuMockRecorder()
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(recorder.handler))
    app.feishu._http = http_client
    app.feishu._owned_http = False

    engine_called = {"count": 0}

    async def fail_if_engine_called(**kwargs):
        engine_called["count"] += 1
        raise AssertionError(f"RuntimeEngine.run must NOT be called for bridge traffic: {kwargs}")

    app.engine.run = fail_if_engine_called  # type: ignore[method-assign]

    try:
        # 1. Register edge node with hello.capabilities and assert NO LLM ToolDescriptor pollution.
        ws_dir = tmp_path / "svior_ws"
        ws_dir.mkdir()
        stub = StubNodeExecutor({"svior": ws_dir})
        manifest = stub.hello_manifest("win_pc")
        manifest["capabilities"] = ["agy_run", "agy_quota", "ego_gem", "ego_shot"]

        class _DummyWs:
            async def send_text(self, _text: str) -> None:
                return None

            async def close(self, **_kw) -> None:
                return None

        await app.nodes._register_hello(_DummyWs(), manifest)
        assert app.nodes.online_node_for_capability("agy_run") == "win_pc"
        assert app.nodes.online_node_for_capability("ego_gem") == "win_pc"
        assert app.nodes.node_workspaces("win_pc") == ["svior"]

        descriptor_names = {d.canonical_name for d in app.nodes.descriptors()}
        for cap in ("agy_run", "agy_quota", "ego_gem", "ego_shot"):
            assert f"node:win_pc.{cap}" not in descriptor_names
        # manifest_summary stays clean of bridge capabilities (KV-Cache prefix stability)
        summary = app.nodes.manifest_summary("win_pc")
        assert summary is not None
        assert "capabilities" not in summary
        assert "agy_run" not in json.dumps(summary) and "ego_gem" not in json.dumps(summary)

        # 2. Group chat bridge command is rejected with warning card & never touches engine/context.
        t0 = time.monotonic()
        await app._on_message(
            ChannelMessage(
                channel="feishu",
                chat_id="oc_group_1",
                sender_id="ou_admin",
                text="/quota",
                is_group=True,
            )
        )
        await _wait_for(lambda: len(recorder.sent_messages) >= 1, timeout=1.0)
        # Debounce (0.25s) was bypassed immediately.
        assert time.monotonic() - t0 < 0.2
        assert "单聊" in _extract_card_markdown(recorder.sent_messages[-1]["content"])

        # 3. Unlisted p2p user is rejected cleanly.
        await app._on_message(
            ChannelMessage(
                channel="feishu",
                chat_id="oc_stranger",
                sender_id="ou_stranger",
                text="/agy use svior",
                is_group=False,
            )
        )
        await _wait_for(lambda: len(recorder.sent_messages) >= 2, timeout=1.0)
        assert "白名单" in _extract_card_markdown(recorder.sent_messages[-1]["content"])

        # 4. Allowed user (non-admin) can run /agy use svior and persists to SQLite KV only.
        await app._on_message(
            ChannelMessage(
                channel="feishu",
                chat_id="oc_allowed",
                sender_id="ou_allowed",
                text="/agy use svior",
                is_group=False,
            )
        )
        await _wait_for(lambda: len(recorder.sent_messages) >= 3, timeout=1.0)
        assert "@svior" in _extract_card_markdown(recorder.sent_messages[-1]["content"])

        # 5. Route pruning at _MAX_MSG_ROUTES (500) + reload across LocalBridgeService restart.
        for i in range(_MAX_MSG_ROUTES + 5):
            await app.local_bridge.record_message_route(
                f"om_prune_{i}", kind="gem", workspace="", conversation_id=""
            )
        reloaded = LocalBridgeService(app)
        await reloaded.start()
        assert len(reloaded._msg_routes) == _MAX_MSG_ROUTES
        assert reloaded.is_bridge_message(
            ChannelMessage(
                channel="feishu",
                chat_id="oc_allowed",
                sender_id="ou_allowed",
                text="普通续聊文本",
                raw={"parent_id": f"om_prune_{_MAX_MSG_ROUTES + 4}"},
            )
        ) is True

        # 6. Verify ZERO LLM calls and ZERO context_entries rows across all scopes.
        assert engine_called["count"] == 0
        row_count = await app.storage._run(
            lambda c: int(c.execute("SELECT COUNT(*) FROM context_entries").fetchone()[0])
        )
        assert row_count == 0
    finally:
        await http_client.aclose()
        await app.stop()


class _BridgeEdgeMockNode:
    """Minimal Windows edge node mock for /gem timeout rpc_image delivery over /api/nodes/ws."""

    def __init__(self, workspaces: list[str]) -> None:
        self.workspaces = workspaces

    def hello_manifest(self, node_id: str) -> dict[str, Any]:
        return {
            "type": "hello",
            "node_id": node_id,
            "os": "windows-x86_64",
            "hostname": "WIN-TEST-PC",
            "workspaces": self.workspaces,
            "capabilities": ["ego_gem"],
            "tools": [
                {
                    "name": "list_workspaces",
                    "description": "List whitelisted folders.",
                    "parameters": {"type": "object", "properties": {}},
                    "read_only": True,
                    "high_risk": False,
                }
            ],
        }

    async def run_client(self, url: str, token: str, node_id: str, stop: asyncio.Event) -> None:
        async with websockets.connect(url, additional_headers={"Authorization": f"Bearer {token}"}) as ws:
            send_lock = asyncio.Lock()
            tasks: set[asyncio.Task] = set()

            async def send_frame(frame: dict[str, Any]) -> None:
                async with send_lock:
                    await ws.send(json.dumps(frame, ensure_ascii=False))

            await send_frame(self.hello_manifest(node_id))

            while not stop.is_set():
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=0.05)
                except asyncio.TimeoutError:
                    continue
                except websockets.ConnectionClosed:
                    break
                frame = json.loads(raw)
                if frame.get("type") == "tool_call":
                    t = asyncio.create_task(self._handle_tool_call(frame, send_frame))
                    tasks.add(t)
                    t.add_done_callback(tasks.discard)

            for t in list(tasks):
                t.cancel()
            if tasks:
                await asyncio.gather(*list(tasks), return_exceptions=True)

    async def _handle_tool_call(self, frame: dict[str, Any], send_frame) -> None:
        if frame.get("tool") != "ego_gem":
            return
        aid = str(frame.get("action_id") or "")
        await send_frame(
            {
                "type": "rpc_progress",
                "action_id": aid,
                "stage": "sent",
                "text": "已发送提问 (sk-live-secret-9999999999)",
            }
        )
        await send_frame(
            {
                "type": "rpc_image",
                "action_id": aid,
                "mime": "image/png",
                "data_b64": _TINY_PNG_B64,
                "reason": "timeout",
                "caption": "Gemini 超时（300s），附上当前页面截图",
                "url": "https://gemini.google.com/app/timeout123",
            }
        )
        await send_frame(
            {
                "type": "rpc_result",
                "action_id": aid,
                "ok": False,
                "error": "Gemini timed out after 300s.",
                "output": "Gemini timed out after 300s.",
                "data": {
                    "response": "已生成一半的《原神》介绍",
                    "url": "https://gemini.google.com/app/timeout123",
                    "elapsed_secs": 300.1,
                    "needs_login": False,
                    "reason": "timeout",
                    "cancelled": False,
                },
            }
        )


@pytest.mark.asyncio
async def test_gem_timeout_rpc_image_waits_for_upload_and_avoids_60s_watchdog_text(tmp_path):
    cfg_path = tmp_path / "svior.json"
    cfg = SviorConfig(data_dir=str(tmp_path / "cloud"))
    cfg.llm.api_key = "test-p41-llm-timeout"
    cfg.feishu.enabled = False
    cfg.feishu.app_id = "cli_p41_timeout"
    cfg.feishu.app_secret = "test-p41-timeout-secret"
    cfg.feishu.admin_users = ["ou_owner"]
    cfg.feishu.debounce_seconds = 0.0
    cfg.nodes.enabled = True
    cfg.nodes.token = "test-p41-timeout-ws-token"
    cfg.save(cfg_path)

    app = SviorApp(str(cfg_path))
    await app.start()
    app.local_bridge.card_patch_interval = 0.02

    recorder = _FeishuMockRecorder()
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(recorder.handler))
    app.feishu._http = http_client
    app.feishu._owned_http = False

    web = create_server(app, manage_lifecycle=False)
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(web, host="127.0.0.1", port=port, log_level="error"))
    srv_task = asyncio.create_task(server.serve())
    await _wait_for(lambda: server.started, timeout=5.0)

    edge = _BridgeEdgeMockNode(["svior"])
    stop_edge = asyncio.Event()
    edge_task = asyncio.create_task(
        edge.run_client(
            f"ws://127.0.0.1:{port}/api/nodes/ws",
            "test-p41-timeout-ws-token",
            "win_pc",
            stop_edge,
        )
    )

    try:
        await _wait_for(lambda: app.nodes.is_online("win_pc"), timeout=5.0)
        await app._on_message(
            ChannelMessage(channel="feishu", chat_id="oc_t1", sender_id="ou_owner", text="/gem 超时测试")
        )
        await _wait_for(lambda: len(recorder.sent_messages) >= 1)
        card_id = recorder.sent_messages[0]["message_id"]
        await _wait_for(
            lambda: not _card_has_cancel_button(recorder.last_card_for(card_id))
        )
        # Standalone timeout screenshot MUST have been uploaded & sent before finish settled.
        img_msgs = [m for m in recorder.sent_messages if m["msg_type"] == "image"]
        assert len(img_msgs) == 1

        all_texts = "\n".join(recorder.card_texts_for(card_id))
        assert "等待已达 60 秒" not in all_texts
        final_card = recorder.last_card_for(card_id)
        assert final_card["header"]["title"]["content"] == "Gemini · 超时"
        assert final_card["header"]["template"] == "orange"
        final_md = _extract_card_markdown(final_card)
        assert "Gemini timed out after 300s." in final_md
        assert "已生成一半的《原神》介绍" in final_md
    finally:
        stop_edge.set()
        edge_task.cancel()
        await asyncio.gather(edge_task, return_exceptions=True)
        server.should_exit = True
        await asyncio.gather(srv_task, return_exceptions=True)
        await http_client.aclose()
        await app.stop()
