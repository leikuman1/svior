"""Phase 41 regression suite: Feishu local bridges (EgoLite Gemini & AGY CLI),
streaming Card 2.0 patching, standalone image push, reply-to-continue routing,
Tier-1 approval & turbo auto-resume, complete LLM context/KV-Cache isolation,
and credential redaction."""
from __future__ import annotations

import asyncio
import base64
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
from svior.bus import EventBus
from svior.channels.feishu import FeishuChannel, build_status_card
from svior.config import FeishuConfig, SviorConfig
from svior.local_bridge import (
    BridgeCommand,
    LocalBridgeService,
    _MAX_MSG_ROUTES,
    detect_high_risk_prompt,
    format_quota_markdown,
    format_utc8_time,
    parse_bridge_command,
)
from svior.secrets import redact_common_credentials
from svior.storage import Storage
from svior.types import ChannelMessage
from svior.web import create_server

# Minimal valid 1x1 PNG bytes for screenshot/image upload tests.
_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
_TINY_PNG_B64 = base64.b64encode(_TINY_PNG).decode("ascii")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _im_payload(
    *,
    open_id: str = "ou_admin_001",
    chat_id: str = "oc_p2p_001",
    chat_type: str = "p2p",
    message_id: str = "om_in_001",
    parent_id: str = "",
    root_id: str = "",
    text: str = "/quota",
    mentions: list[dict] | None = None,
) -> dict[str, Any]:
    msg: dict[str, Any] = {
        "message_id": message_id,
        "chat_id": chat_id,
        "chat_type": chat_type,
        "message_type": "text",
        "content": json.dumps({"text": text}, ensure_ascii=False),
        "mentions": mentions or [],
    }
    if parent_id:
        msg["parent_id"] = parent_id
    if root_id:
        msg["root_id"] = root_id
    return {
        "event": {
            "sender": {
                "sender_type": "user",
                "sender_id": {"open_id": open_id},
            },
            "message": msg,
        }
    }


class _FeishuMockRecorder:
    """httpx.MockTransport handler recording Feishu tenant token, messages, patches, and image uploads."""

    def __init__(self) -> None:
        self.sent_messages: list[dict[str, Any]] = []
        self.patched_cards: list[dict[str, Any]] = []
        self.uploaded_images: list[dict[str, Any]] = []
        self.token_requests: int = 0
        self._msg_seq = 0
        self._img_seq = 0

    def handler(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path.endswith("/auth/v3/tenant_access_token/internal"):
            self.token_requests += 1
            return httpx.Response(
                200,
                json={"code": 0, "tenant_access_token": "t-p41-token", "expire": 7200},
            )
        if req.method == "POST" and path.endswith("/im/v1/images"):
            assert req.headers.get("Authorization") == "Bearer t-p41-token"
            self._img_seq += 1
            img_key = f"img_p41_{self._img_seq}"
            raw_body = req.content
            self.uploaded_images.append(
                {
                    "image_key": img_key,
                    "content_type": req.headers.get("content-type", ""),
                    "body_bytes": raw_body,
                }
            )
            return httpx.Response(200, json={"code": 0, "data": {"image_key": img_key}})
        if req.method == "POST" and path.endswith("/im/v1/messages"):
            assert req.headers.get("Authorization") == "Bearer t-p41-token"
            self._msg_seq += 1
            msg_id = f"om_bot_{self._msg_seq}"
            body = json.loads(req.content)
            parsed_content = json.loads(body["content"])
            rec = {
                "message_id": msg_id,
                "receive_id": body["receive_id"],
                "receive_id_type": req.url.params.get("receive_id_type", ""),
                "msg_type": body["msg_type"],
                "content": parsed_content,
            }
            self.sent_messages.append(rec)
            return httpx.Response(200, json={"code": 0, "data": {"message_id": msg_id}})
        if req.method == "PATCH" and "/im/v1/messages/" in path:
            assert req.headers.get("Authorization") == "Bearer t-p41-token"
            msg_id = path.rsplit("/", 1)[-1]
            body = json.loads(req.content)
            parsed_content = json.loads(body["content"])
            self.patched_cards.append({"message_id": msg_id, "card": parsed_content})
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


def _extract_cancel_token(card: dict[str, Any]) -> str:
    for el in (card.get("body") or {}).get("elements") or []:
        if el.get("tag") == "column_set":
            for col in el.get("columns") or []:
                for btn in col.get("elements") or []:
                    for beh in btn.get("behaviors") or []:
                        val = beh.get("value") or {}
                        if val.get("action") == "cancel_bridge":
                            return str(val.get("token") or "")
    return ""


def _extract_approval_id(card: dict[str, Any]) -> str:
    for el in (card.get("body") or {}).get("elements") or []:
        if el.get("tag") == "column_set":
            for col in el.get("columns") or []:
                for btn in col.get("elements") or []:
                    for beh in btn.get("behaviors") or []:
                        val = beh.get("value") or {}
                        if val.get("action") == "approve" and val.get("approval_id"):
                            return str(val["approval_id"])
    return ""


async def _wait_for(predicate, *, timeout: float = 5.0, interval: float = 0.02) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(interval)
    raise AssertionError("Timed out waiting for condition")


# ----------------------------------------------------------------------
# 1. Command parsing, high-risk detection, quota formatting, redaction
# ----------------------------------------------------------------------


def test_parse_bridge_command_all_forms_and_prefixes():
    # /gem & \gem (case-insensitive)
    assert parse_bridge_command("/gem 解释一下 Rust 所有权") == BridgeCommand(
        kind="gem", prompt="解释一下 Rust 所有权", new_chat=False
    )
    assert parse_bridge_command("\\GEM new 总结今天新闻\n第二行") == BridgeCommand(
        kind="gem", prompt="总结今天新闻\n第二行", new_chat=True
    )
    assert parse_bridge_command("/gem") == BridgeCommand(kind="gem", prompt="", new_chat=False)

    # /agy use
    assert parse_bridge_command("/agy use svior") == BridgeCommand(kind="agy_use", workspace="svior")
    assert parse_bridge_command("\\AGY use @svior-desktop") == BridgeCommand(
        kind="agy_use", workspace="svior-desktop"
    )
    assert parse_bridge_command("/agy use") == BridgeCommand(kind="agy_use", workspace="")

    # /agy with flags/alias in any order
    assert parse_bridge_command("/agy @svior --turbo 修复单测") == BridgeCommand(
        kind="agy", workspace="svior", turbo=True, new_chat=False, prompt="修复单测"
    )
    assert parse_bridge_command("\\agy --turbo new @desktop 构建 release") == BridgeCommand(
        kind="agy", workspace="desktop", turbo=True, new_chat=True, prompt="构建 release"
    )
    assert parse_bridge_command("/agy new 重构路由") == BridgeCommand(
        kind="agy", workspace="", turbo=False, new_chat=True, prompt="重构路由"
    )

    # /shot, /quota, /cancel
    assert parse_bridge_command("/shot") == BridgeCommand(kind="shot", full_page=False)
    assert parse_bridge_command("/shot full") == BridgeCommand(kind="shot", full_page=True)
    assert parse_bridge_command("\\SHOT --full") == BridgeCommand(kind="shot", full_page=True)
    assert parse_bridge_command("/quota") == BridgeCommand(kind="quota")
    assert parse_bridge_command("\\Quota") == BridgeCommand(kind="quota")
    assert parse_bridge_command("/cancel") == BridgeCommand(kind="cancel", target="")
    assert parse_bridge_command("/cancel @svior") == BridgeCommand(kind="cancel", target="@svior")
    assert parse_bridge_command("\\cancel gem") == BridgeCommand(kind="cancel", target="gem")

    # Non-bridge commands return None
    assert parse_bridge_command("你好") is None
    assert parse_bridge_command("/approve appr_1") is None
    assert parse_bridge_command("/deny appr_1") is None
    assert parse_bridge_command("/new 新会话") is None
    assert parse_bridge_command("/unknown foo") is None


def test_high_risk_detector_quota_utc8_and_credential_redaction():
    assert detect_high_risk_prompt("请帮我 rm -rf build/") is not None
    assert detect_high_risk_prompt("git push --force origin main") is not None
    assert detect_high_risk_prompt("git reset --hard HEAD~1") is not None
    assert detect_high_risk_prompt("Remove-Item dist -Recurse -Force") is not None
    assert detect_high_risk_prompt("del /s /q temp") is not None
    assert detect_high_risk_prompt("DROP TABLE users;") is not None
    assert detect_high_risk_prompt("reg delete HKCU\\Software\\Test") is not None
    assert detect_high_risk_prompt("format D:") is not None
    assert detect_high_risk_prompt("帮我写一个单元测试并运行 pytest") is None

    # Quota UTC -> UTC+8 conversion
    assert format_utc8_time("2026-12-13T01:26:36Z") == "2026-12-13 09:26:36 +08:00"
    sample_quota = {
        "command": {
            "data": {
                "groups": [
                    {
                        "name": "Other Models",
                        "buckets": [
                            {
                                "id": "other-5h",
                                "name": "Five Hour Limit Remaining",
                                "remaining_fraction": 0.5,
                                "reset_time": "2026-12-13T00:00:00Z",
                            }
                        ],
                    },
                    {
                        "name": "Gemini Models",
                        "buckets": [
                            {
                                "id": "gemini-weekly",
                                "name": "Weekly Limit Remaining",
                                "remaining_fraction": 0.875,
                                "reset_time": "2026-12-13T01:26:36Z",
                            },
                            {
                                "id": "gemini-5h",
                                "name": "Five Hour Limit Remaining",
                                "remaining_fraction": 1.0,
                                "reset_time": "2026-12-12T20:15:00Z",
                            },
                        ],
                    },
                ]
            }
        }
    }
    md = format_quota_markdown(sample_quota)
    assert md.index("Gemini Models") < md.index("Other Models")
    assert "87.5%" in md
    assert "100%" in md
    assert "2026-12-13 09:26:36 +08:00" in md
    assert "2026-12-13 04:15:00 +08:00" in md

    # Credential redaction covers known secrets + common patterns
    raw_log = (
        "token=my_custom_cfg_secret_xyz "
        "openai=sk-proj-1234567890abcdef "
        "auth=Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig "
        "google=AIzaSyA1234567890abcdef1234 "
        "gh=ghp_1234567890abcdef123456 "
        "slack=xoxb-1234567890-abcdef "
        "DB_PASSWORD=supersecretpass"
    )
    redacted = redact_common_credentials(raw_log, extra_secrets=["my_custom_cfg_secret_xyz"])
    for leaked in (
        "my_custom_cfg_secret_xyz",
        "sk-proj-1234567890abcdef",
        "eyJhbGciOiJIUzI1NiJ9",
        "AIzaSyA1234567890abcdef1234",
        "ghp_1234567890abcdef123456",
        "xoxb-1234567890-abcdef",
        "supersecretpass",
    ):
        assert leaked not in redacted
    assert "[REDACTED]" in redacted


# ----------------------------------------------------------------------
# 2. FeishuChannel Phase 41 extensions: parent_id, cards, images, cancel
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_feishu_channel_parent_id_patch_card_image_and_cancel_callback(tmp_path):
    storage = Storage(tmp_path / "feishu_p41.db")
    await storage.init()
    bus = EventBus()
    received: list[ChannelMessage] = []
    cancelled_tokens: list[str] = []

    async def on_msg(msg: ChannelMessage) -> None:
        received.append(msg)

    async def on_cancel(token: str) -> bool:
        cancelled_tokens.append(token)
        return token == "brg_live_1"

    recorder = _FeishuMockRecorder()
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(recorder.handler))
    cfg = FeishuConfig(
        enabled=True,
        app_id="cli_p41",
        app_secret="test-p41-secret",
        admin_users=["ou_admin_001"],
        allowed_users=["ou_member_002"],
    )
    channel = FeishuChannel(
        cfg,
        bus,
        storage,
        on_msg,
        on_cancel=on_cancel,
        http_client=http_client,
    )
    try:
        # 1. parent_id and root_id propagate into ChannelMessage.raw
        ok = await channel.handle_im_payload(
            _im_payload(
                open_id="ou_admin_001",
                chat_id="oc_p2p_1",
                message_id="om_reply_1",
                parent_id="om_bot_prev",
                root_id="om_bot_root",
                text="继续展开第二点",
            )
        )
        assert ok is True
        assert len(received) == 1
        assert received[0].raw["parent_id"] == "om_bot_prev"
        assert received[0].raw["root_id"] == "om_bot_root"

        # 2. build_status_card + send_card + patch_card
        running_card = build_status_card(
            "正在执行…", title="AGY · @svior", template="wathet", cancel_token="brg_live_1"
        )
        assert running_card["schema"] == "2.0"
        assert _card_has_cancel_button(running_card) is True
        assert _extract_cancel_token(running_card) == "brg_live_1"

        sent_ok, _, msg_id = await channel.send_card("oc_p2p_1", running_card)
        assert sent_ok is True and msg_id == "om_bot_1"

        done_card = build_status_card("已完成", title="AGY · @svior", template="green", cancel_token="")
        assert _card_has_cancel_button(done_card) is False
        patch_ok, patch_err = await channel.patch_card(msg_id, done_card)
        assert patch_ok is True and patch_err == ""
        assert len(recorder.patched_cards) == 1
        assert recorder.patched_cards[0]["message_id"] == msg_id

        # 3. upload_image + send_image
        img_ok, img_err, img_msg_id = await channel.send_image(
            "oc_p2p_1", _TINY_PNG, filename="shot.png"
        )
        assert img_ok is True and img_err == "" and img_msg_id == "om_bot_2"
        assert len(recorder.uploaded_images) == 1
        assert b"image_type" in recorder.uploaded_images[0]["body_bytes"]
        assert b"message" in recorder.uploaded_images[0]["body_bytes"]
        assert _TINY_PNG in recorder.uploaded_images[0]["body_bytes"]
        img_sent = [m for m in recorder.sent_messages if m["msg_type"] == "image"]
        assert len(img_sent) == 1
        assert img_sent[0]["content"] == {"image_key": "img_p41_1"}

        # 4. cancel_bridge callback enforces admin_users | allowed_users
        unauth = await channel.handle_card_action_payload(
            {
                "event": {
                    "operator": {"open_id": "ou_stranger"},
                    "action": {"value": {"action": "cancel_bridge", "token": "brg_live_1"}},
                }
            }
        )
        assert unauth["toast"]["type"] == "error"
        assert cancelled_tokens == []

        allowed_resp = await channel.handle_card_action_payload(
            {
                "event": {
                    "operator": {"open_id": "ou_member_002"},
                    "action": {"value": {"action": "cancel_bridge", "token": "brg_live_1"}},
                }
            }
        )
        assert allowed_resp["toast"]["type"] == "info"
        assert cancelled_tokens == ["brg_live_1"]

        stale_resp = await channel.handle_card_action_payload(
            {
                "event": {
                    "operator": {"open_id": "ou_admin_001"},
                    "action": {"value": {"action": "cancel_bridge", "token": "brg_expired"}},
                }
            }
        )
        assert stale_resp["toast"]["type"] == "warning"
    finally:
        await http_client.aclose()
        await channel.stop()
        await bus.close()
        await storage.close()


# ----------------------------------------------------------------------
# 3. Whitelist/single-chat enforcement, KV-Cache & context_entries isolation
# ----------------------------------------------------------------------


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


# ----------------------------------------------------------------------
# 4. End-to-end live WS round-trip over /api/nodes/ws
# ----------------------------------------------------------------------


class _BridgeEdgeMockNode:
    """Simulated Windows edge node speaking Phase 41 /api/nodes/ws protocol."""

    def __init__(self, workspaces: list[str]) -> None:
        self.workspaces = workspaces
        self.calls: list[dict[str, Any]] = []
        self.cancelled_actions: list[str] = []
        self.gem_started = asyncio.Event()
        self.allow_gem_finish = asyncio.Event()
        self.agy_cancel_gate = asyncio.Event()
        self.agy_started = asyncio.Event()
        self.long_output_mode = False
        self.gem_needs_login = False
        self.gem_timeout = False
        self._cancel_events: dict[str, asyncio.Event] = {}

    def hello_manifest(self, node_id: str) -> dict[str, Any]:
        return {
            "type": "hello",
            "node_id": node_id,
            "os": "windows-x86_64",
            "hostname": "WIN-TEST-PC",
            "workspaces": self.workspaces,
            "capabilities": ["agy_run", "agy_quota", "ego_gem", "ego_shot"],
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
                ftype = frame.get("type")
                if ftype == "cancel_action":
                    aid = str(frame.get("action_id") or "")
                    self.cancelled_actions.append(aid)
                    ev = self._cancel_events.get(aid)
                    if ev is not None:
                        ev.set()
                elif ftype == "tool_call":
                    t = asyncio.create_task(self._handle_tool_call(frame, send_frame))
                    tasks.add(t)
                    t.add_done_callback(tasks.discard)

            for t in list(tasks):
                t.cancel()
            if tasks:
                await asyncio.gather(*list(tasks), return_exceptions=True)

    async def _handle_tool_call(self, frame: dict[str, Any], send_frame) -> None:
        aid = str(frame.get("action_id") or "")
        tool = str(frame.get("tool") or "")
        args = frame.get("arguments") or {}
        self.calls.append({"action_id": aid, "tool": tool, "arguments": dict(args)})
        cancel_ev = asyncio.Event()
        self._cancel_events[aid] = cancel_ev

        try:
            if tool == "agy_quota":
                await send_frame(
                    {
                        "type": "rpc_result",
                        "action_id": aid,
                        "ok": True,
                        "data": {
                            "command": {
                                "data": {
                                    "groups": [
                                        {
                                            "name": "Gemini Models",
                                            "buckets": [
                                                {
                                                    "id": "gemini-weekly",
                                                    "name": "Weekly Limit Remaining",
                                                    "remaining_fraction": 0.92,
                                                    "reset_time": "2026-12-13T01:26:36Z",
                                                },
                                                {
                                                    "id": "gemini-5h",
                                                    "name": "Five Hour Limit Remaining",
                                                    "remaining_fraction": 0.75,
                                                    "reset_time": "2026-12-12T18:00:00Z",
                                                },
                                            ],
                                        }
                                    ]
                                }
                            }
                        },
                    }
                )
                return

            if tool == "ego_shot":
                await send_frame(
                    {
                        "type": "rpc_result",
                        "action_id": aid,
                        "ok": True,
                        "data": {
                            "mime": "image/png",
                            "data_b64": _TINY_PNG_B64,
                            "url": "https://gemini.google.com/app/test123",
                            "title": "Google Gemini",
                            "size": len(_TINY_PNG),
                        },
                    }
                )
                return

            if tool == "ego_gem":
                self.gem_started.set()
                await send_frame(
                    {
                        "type": "rpc_progress",
                        "action_id": aid,
                        "stage": "sent",
                        "text": "已发送提问 (sk-live-secret-9999999999)",
                    }
                )
                if self.gem_needs_login:
                    await send_frame(
                        {
                            "type": "rpc_image",
                            "action_id": aid,
                            "mime": "image/png",
                            "data_b64": _TINY_PNG_B64,
                            "reason": "needs_login",
                            "caption": "需要人工登录",
                            "url": "https://accounts.google.com/",
                        }
                    )
                    await send_frame(
                        {
                            "type": "rpc_result",
                            "action_id": aid,
                            "ok": False,
                            "data": {
                                "response": "",
                                "url": "https://accounts.google.com/",
                                "elapsed_secs": 3.2,
                                "needs_login": True,
                                "reason": "检测到 Google 登录页",
                                "cancelled": False,
                            },
                        }
                    )
                    return

                if self.gem_timeout:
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
                    return

                # Push 60s watchdog screenshot mid-flight
                await send_frame(
                    {
                        "type": "rpc_image",
                        "action_id": aid,
                        "mime": "image/png",
                        "data_b64": _TINY_PNG_B64,
                        "reason": "watchdog_60s",
                        "caption": "生成中现场截图",
                        "url": "https://gemini.google.com/app/test123",
                    }
                )
                await send_frame(
                    {
                        "type": "rpc_progress",
                        "action_id": aid,
                        "stage": "generating",
                        "text": "正在组织答案… Bearer leaked_bearer_token_abcdef",
                    }
                )
                # Wait until test allows completion (so /shot can run concurrently!)
                await self.allow_gem_finish.wait()
                await send_frame(
                    {
                        "type": "rpc_result",
                        "action_id": aid,
                        "ok": True,
                        "data": {
                            "response": f"Gemini 完整回答（prompt={args.get('prompt')}），切勿泄露 ghp_secret1234567890abcd",
                            "url": "https://gemini.google.com/app/test123",
                            "elapsed_secs": 62.4,
                            "needs_login": False,
                            "reason": "",
                            "cancelled": False,
                        },
                    }
                )
                return

            if tool == "agy_run":
                ws_alias = str(args.get("workspace") or "svior")
                ws_path = f"d:\\project\\{ws_alias}"
                mode = str(args.get("mode") or "default")
                prompt = str(args.get("prompt") or "")
                incoming_cid = str(args.get("conversation_id") or "")
                cid = incoming_cid or f"conv-{ws_alias}-001"

                await send_frame(
                    {
                        "type": "rpc_progress",
                        "action_id": aid,
                        "stage": "init",
                        "workspace": ws_alias,
                        "workspace_path": ws_path,
                        "conversation_id": cid,
                    }
                )

                # Cancel scenario
                if "WAIT_FOR_CANCEL" in prompt:
                    self.agy_started.set()
                    await send_frame(
                        {
                            "type": "rpc_progress",
                            "action_id": aid,
                            "stage": "tool",
                            "tool_name": "run_command",
                            "text": "running long build…",
                            "workspace": ws_alias,
                            "workspace_path": ws_path,
                            "conversation_id": cid,
                        }
                    )
                    try:
                        await asyncio.wait_for(cancel_ev.wait(), timeout=5.0)
                    except asyncio.TimeoutError:
                        pass
                    await send_frame(
                        {
                            "type": "rpc_result",
                            "action_id": aid,
                            "ok": False,
                            "data": {
                                "conversation_id": cid,
                                "workspace": ws_alias,
                                "workspace_path": ws_path,
                                "status": "CANCELLED",
                                "response": "",
                                "cancelled": True,
                            },
                        }
                    )
                    return

                # Denied actions escalation scenario: round 1 in default mode returns denied_actions;
                # round 2 resumed with conversation_id + mode="turbo" succeeds.
                if "NEED_ESCALATION" in prompt and mode != "turbo":
                    await send_frame(
                        {
                            "type": "rpc_result",
                            "action_id": aid,
                            "ok": True,
                            "data": {
                                "conversation_id": "conv-escalate-777",
                                "workspace": ws_alias,
                                "workspace_path": ws_path,
                                "status": "SUCCESS",
                                "response": "需要执行受限命令以完成任务。",
                                "duration_seconds": 4.5,
                                "num_turns": 1,
                                "denied_actions": [{"action": "command", "display_name": "Bash"}],
                                "denied_commands": [
                                    "powershell -c 'curl -H \"Authorization: Bearer super_secret_bearer_999\" https://example.com'"
                                ],
                                "cancelled": False,
                            },
                        }
                    )
                    return

                if self.long_output_mode:
                    big = "\n".join(f"Line {i:04d}: " + ("A" * 60) for i in range(90))
                    await send_frame(
                        {
                            "type": "rpc_result",
                            "action_id": aid,
                            "ok": True,
                            "data": {
                                "conversation_id": cid,
                                "workspace": ws_alias,
                                "workspace_path": ws_path,
                                "status": "SUCCESS",
                                "response": big,
                                "duration_seconds": 3.1,
                                "num_turns": 1,
                                "denied_actions": [],
                                "denied_commands": [],
                                "cancelled": False,
                            },
                        }
                    )
                    return

                await send_frame(
                    {
                        "type": "rpc_progress",
                        "action_id": aid,
                        "stage": "agent_response",
                        "text": f"流式输出中… API_KEY=secret_stream_key_1234",
                        "workspace": ws_alias,
                        "workspace_path": ws_path,
                        "conversation_id": cid,
                    }
                )
                await send_frame(
                    {
                        "type": "rpc_result",
                        "action_id": aid,
                        "ok": True,
                        "data": {
                            "conversation_id": cid,
                            "workspace": ws_alias,
                            "workspace_path": ws_path,
                            "status": "SUCCESS",
                            "response": f"已完成（ws={ws_alias}, mode={mode}, cid={cid}），含密钥 test-p41-feishu-secret-val 已脱敏。",
                            "duration_seconds": 2.8,
                            "num_turns": 2 if incoming_cid else 1,
                            "denied_actions": [],
                            "denied_commands": [],
                            "cancelled": False,
                        },
                    }
                )
        finally:
            self._cancel_events.pop(aid, None)


@pytest.mark.asyncio
async def test_e2e_live_ws_quota_shot_gem_agy_approvals_reply_and_cancel(tmp_path):
    cfg_path = tmp_path / "svior.json"
    cfg = SviorConfig(data_dir=str(tmp_path / "cloud"))
    cfg.llm.api_key = "test-p41-llm-api-key-val"
    cfg.feishu.enabled = False
    cfg.feishu.app_id = "cli_p41_e2e"
    cfg.feishu.app_secret = "test-p41-feishu-secret-val"
    cfg.feishu.admin_users = ["ou_owner"]
    cfg.feishu.debounce_seconds = 0.0
    cfg.nodes.enabled = True
    cfg.nodes.token = "test-p41-ws-token"
    cfg.save(cfg_path)

    app = SviorApp(str(cfg_path))
    await app.start()
    # Speed up card patch interval for fast deterministic assertions while keeping throttling active.
    app.local_bridge.card_patch_interval = 0.02

    recorder = _FeishuMockRecorder()
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(recorder.handler))
    app.feishu._http = http_client
    app.feishu._owned_http = False

    engine_calls = {"n": 0}

    async def fail_engine(**kwargs):
        engine_calls["n"] += 1
        raise AssertionError("RuntimeEngine must stay isolated from Phase 41 bridges")

    app.engine.run = fail_engine  # type: ignore[method-assign]

    web = create_server(app, manage_lifecycle=False)
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(web, host="127.0.0.1", port=port, log_level="error"))
    srv_task = asyncio.create_task(server.serve())
    await _wait_for(lambda: server.started, timeout=5.0)

    edge = _BridgeEdgeMockNode(["svior", "svior-desktop"])
    stop_edge = asyncio.Event()
    edge_task = asyncio.create_task(
        edge.run_client(
            f"ws://127.0.0.1:{port}/api/nodes/ws",
            "test-p41-ws-token",
            "win_pc",
            stop_edge,
        )
    )

    try:
        await _wait_for(lambda: app.nodes.is_online("win_pc"), timeout=5.0)
        assert app.nodes.online_node_for_capability("agy_run") == "win_pc"

        # --------------------------------------------------------------
        # A. /quota over live WS -> Gemini Models percentages + UTC+8
        # --------------------------------------------------------------
        await app._on_message(
            ChannelMessage(channel="feishu", chat_id="oc_1", sender_id="ou_owner", text="/quota")
        )
        await _wait_for(lambda: len(recorder.sent_messages) >= 1)
        quota_md = _extract_card_markdown(recorder.sent_messages[-1]["content"])
        assert "Gemini Models" in quota_md
        assert "92%" in quota_md and "75%" in quota_md
        assert "2026-12-13 09:26:36 +08:00" in quota_md
        assert "2026-12-13 02:00:00 +08:00" in quota_md

        # --------------------------------------------------------------
        # B. /gem streaming + mid-flight 60s rpc_image + concurrent /shot
        # --------------------------------------------------------------
        before_msgs = len(recorder.sent_messages)
        await app._on_message(
            ChannelMessage(channel="feishu", chat_id="oc_1", sender_id="ou_owner", text="/gem 解释异步 IO")
        )
        await asyncio.wait_for(edge.gem_started.wait(), timeout=5.0)
        # Wait until the mid-flight 60s rpc_image is uploaded & sent as a standalone image message!
        await _wait_for(
            lambda: any(m["msg_type"] == "image" for m in recorder.sent_messages[before_msgs:])
        )
        gem_card_id = recorder.sent_messages[before_msgs]["message_id"]
        assert _card_has_cancel_button(recorder.sent_messages[before_msgs]["content"]) is True

        # While /gem is STILL running, send /shot full -> succeeds concurrently with standalone image!
        img_count_before_shot = len(
            [m for m in recorder.sent_messages if m["msg_type"] == "image"]
        )
        await app._on_message(
            ChannelMessage(channel="feishu", chat_id="oc_1", sender_id="ou_owner", text="/shot full")
        )
        await _wait_for(
            lambda: len([m for m in recorder.sent_messages if m["msg_type"] == "image"])
            >= img_count_before_shot + 1
        )
        shot_calls = [c for c in edge.calls if c["tool"] == "ego_shot"]
        assert len(shot_calls) == 1 and shot_calls[0]["arguments"]["full_page"] is True

        # Now let /gem finish and verify final patched card (no cancel button + redacted secrets).
        edge.allow_gem_finish.set()
        await _wait_for(
            lambda: not _card_has_cancel_button(recorder.last_card_for(gem_card_id))
        )
        gem_final_md = _extract_card_markdown(recorder.last_card_for(gem_card_id))
        assert "Gemini 完整回答" in gem_final_md
        assert "62.4s" in gem_final_md
        # Verify streamed & final outputs redacted every secret
        all_gem_texts = "\n".join(recorder.card_texts_for(gem_card_id))
        assert "sk-live-secret-9999999999" not in all_gem_texts
        assert "leaked_bearer_token_abcdef" not in all_gem_texts
        assert "ghp_secret1234567890abcd" not in all_gem_texts
        assert "[REDACTED]" in all_gem_texts

        # --------------------------------------------------------------
        # C. Reply-to-continue on /gem card (no prefix!) routes back to ego_gem
        # --------------------------------------------------------------
        gem_calls_before = len([c for c in edge.calls if c["tool"] == "ego_gem"])
        await app._on_message(
            ChannelMessage(
                channel="feishu",
                chat_id="oc_1",
                sender_id="ou_owner",
                text="请再举一个 Python 例子",
                raw={"parent_id": gem_card_id},
            )
        )
        await _wait_for(
            lambda: len([c for c in edge.calls if c["tool"] == "ego_gem"]) == gem_calls_before + 1
        )
        reply_gem_call = [c for c in edge.calls if c["tool"] == "ego_gem"][-1]
        assert reply_gem_call["arguments"]["new_chat"] is False
        assert reply_gem_call["arguments"]["prompt"] == "请再举一个 Python 例子"

        # --------------------------------------------------------------
        # D. /agy pre-flight high-risk/--turbo approval gate
        # --------------------------------------------------------------
        sent_before_hr = len(recorder.sent_messages)
        await app._on_message(
            ChannelMessage(
                channel="feishu",
                chat_id="oc_1",
                sender_id="ou_owner",
                text="/agy @svior --turbo 请执行 rm -rf tmp_dir",
            )
        )
        await _wait_for(
            lambda: any(
                _extract_approval_id(m["content"])
                for m in recorder.sent_messages[sent_before_hr:]
                if m["msg_type"] == "interactive"
            )
        )
        appr_card = next(
            m["content"]
            for m in recorder.sent_messages[sent_before_hr:]
            if m["msg_type"] == "interactive" and _extract_approval_id(m["content"])
        )
        hr_appr_id = _extract_approval_id(appr_card)
        # Deny pre-flight approval -> edge agy_run must NOT be called.
        agy_calls_before = len([c for c in edge.calls if c["tool"] == "agy_run"])
        assert await app.resolve_approval(hr_appr_id, False) is True
        await _wait_for(
            lambda: any(
                "未执行" in _extract_card_markdown(m["content"])
                for m in recorder.sent_messages[sent_before_hr:]
                if m["msg_type"] == "interactive"
            )
        )
        assert len([c for c in edge.calls if c["tool"] == "agy_run"]) == agy_calls_before

        # --------------------------------------------------------------
        # E. /agy denied_actions escalation -> Feishu approval -> auto-resume
        #    with EXACT conversation_id + mode="turbo" into the SAME card!
        # --------------------------------------------------------------
        sent_before_esc = len(recorder.sent_messages)
        await app._on_message(
            ChannelMessage(
                channel="feishu",
                chat_id="oc_1",
                sender_id="ou_owner",
                text="/agy @svior-desktop NEED_ESCALATION 拉取远端状态",
            )
        )
        # Wait for the escalation approval card to be pushed
        await _wait_for(
            lambda: any(
                _extract_approval_id(m["content"])
                for m in recorder.sent_messages[sent_before_esc:]
                if m["msg_type"] == "interactive"
            )
        )
        agy_card_id = recorder.sent_messages[sent_before_esc]["message_id"]
        esc_appr_card = next(
            m["content"]
            for m in recorder.sent_messages[sent_before_esc:]
            if m["msg_type"] == "interactive" and _extract_approval_id(m["content"])
        )
        esc_appr_id = _extract_approval_id(esc_appr_card)
        # Denied command secret must be redacted in both card & approval detail!
        assert "super_secret_bearer_999" not in json.dumps(esc_appr_card, ensure_ascii=False)
        assert "super_secret_bearer_999" not in "\n".join(recorder.card_texts_for(agy_card_id))

        # Round 1 ran in mode="default" (NOT "auto")
        round1 = [c for c in edge.calls if c["tool"] == "agy_run"][-1]
        assert round1["arguments"]["mode"] == "default"
        assert round1["arguments"]["workspace"] == "svior-desktop"

        # Approve escalation via Feishu card action payload -> auto-resumes into SAME card!
        card_action_resp = await app.feishu.handle_card_action_payload(
            {
                "event": {
                    "operator": {"open_id": "ou_owner"},
                    "action": {"value": {"action": "approve", "approval_id": esc_appr_id}},
                }
            }
        )
        assert card_action_resp["toast"]["type"] == "success"

        await _wait_for(
            lambda: "mode=turbo" in _extract_card_markdown(recorder.last_card_for(agy_card_id))
        )
        round2 = [c for c in edge.calls if c["tool"] == "agy_run"][-1]
        assert round2["arguments"]["mode"] == "turbo"
        assert round2["arguments"]["workspace"] == "svior-desktop"
        assert round2["arguments"]["conversation_id"] == "conv-escalate-777"

        final_agy_md = _extract_card_markdown(recorder.last_card_for(agy_card_id))
        assert "**工作区**：`@svior-desktop`" in final_agy_md
        assert "d:\\project\\svior-desktop" in final_agy_md
        assert "test-p41-feishu-secret-val" not in final_agy_md
        assert "secret_stream_key_1234" not in "\n".join(recorder.card_texts_for(agy_card_id))
        assert _card_has_cancel_button(recorder.last_card_for(agy_card_id)) is False

        # --------------------------------------------------------------
        # F. Reply-to-continue on /agy card routes back to exact workspace & conversation_id
        # --------------------------------------------------------------
        # Change default workspace to @svior first, then reply to @svior-desktop card!
        await app._on_message(
            ChannelMessage(channel="feishu", chat_id="oc_1", sender_id="ou_owner", text="/agy use svior")
        )
        await _wait_for(
            lambda: "@svior" in _extract_card_markdown(recorder.sent_messages[-1]["content"])
        )
        agy_count_before_reply = len([c for c in edge.calls if c["tool"] == "agy_run"])
        await app._on_message(
            ChannelMessage(
                channel="feishu",
                chat_id="oc_1",
                sender_id="ou_owner",
                text="顺便检查一下 Cargo.toml",
                raw={"parent_id": agy_card_id},
            )
        )
        await _wait_for(
            lambda: len([c for c in edge.calls if c["tool"] == "agy_run"]) == agy_count_before_reply + 1
        )
        reply_agy_call = [c for c in edge.calls if c["tool"] == "agy_run"][-1]
        assert reply_agy_call["arguments"]["workspace"] == "svior-desktop"
        assert reply_agy_call["arguments"]["conversation_id"] == "conv-escalate-777"
        assert reply_agy_call["arguments"]["mode"] == "default"

        # --------------------------------------------------------------
        # G. /cancel sends cancel_action over live WS and cancels running task
        # --------------------------------------------------------------
        sent_before_cancel = len(recorder.sent_messages)
        await app._on_message(
            ChannelMessage(
                channel="feishu",
                chat_id="oc_1",
                sender_id="ou_owner",
                text="/agy @svior WAIT_FOR_CANCEL",
            )
        )
        await asyncio.wait_for(edge.agy_started.wait(), timeout=5.0)
        cancel_card_id = recorder.sent_messages[sent_before_cancel]["message_id"]
        running_call = [c for c in edge.calls if c["tool"] == "agy_run"][-1]

        await app._on_message(
            ChannelMessage(channel="feishu", chat_id="oc_1", sender_id="ou_owner", text="/cancel @svior")
        )
        await _wait_for(lambda: running_call["action_id"] in edge.cancelled_actions)
        await _wait_for(
            lambda: "已取消" in _extract_card_markdown(recorder.last_card_for(cancel_card_id))
        )
        assert _card_has_cancel_button(recorder.last_card_for(cancel_card_id)) is False

        # --------------------------------------------------------------
        # H. Overflow > 3600 chars splits into follow-up cards & records routes
        # --------------------------------------------------------------
        edge.long_output_mode = True
        sent_before_long = len(recorder.sent_messages)
        await app._on_message(
            ChannelMessage(
                channel="feishu",
                chat_id="oc_1",
                sender_id="ou_owner",
                text="/agy @svior 生成超长输出",
            )
        )
        await _wait_for(
            lambda: len(
                [m for m in recorder.sent_messages[sent_before_long:] if m["msg_type"] == "interactive"]
            )
            >= 2
        )
        long_cards = [
            m for m in recorder.sent_messages[sent_before_long:] if m["msg_type"] == "interactive"
        ]
        for lc in long_cards:
            assert lc["message_id"] in app.local_bridge._msg_routes
            assert app.local_bridge._msg_routes[lc["message_id"]]["kind"] == "agy"

        # --------------------------------------------------------------
        # I. Verify total LLM & context_entries isolation after full E2E run
        # --------------------------------------------------------------
        assert engine_calls["n"] == 0
        row_count = await app.storage._run(
            lambda c: int(c.execute("SELECT COUNT(*) FROM context_entries").fetchone()[0])
        )
        assert row_count == 0
    finally:
        stop_edge.set()
        edge_task.cancel()
        await asyncio.gather(edge_task, return_exceptions=True)
        server.should_exit = True
        await asyncio.gather(srv_task, return_exceptions=True)
        await http_client.aclose()
        await app.stop()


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
    edge.gem_timeout = True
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
