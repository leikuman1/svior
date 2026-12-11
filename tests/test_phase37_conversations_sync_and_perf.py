"""Phase 37 regression suite: unified ConversationService, isolated per-session
ContextDebugStore with shared personal memory, and dual-end server push sync."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from svior.app import SviorApp
from svior.config import SviorConfig
from svior.types import ChannelMessage, DeliveryReceipt, EventKind, MemoryLayer


@pytest.mark.asyncio
async def test_unified_feishu_conversations_isolate_context_and_sync_both_ways(tmp_path):
    cfg_path = tmp_path / "svior.json"
    cfg = SviorConfig(data_dir=str(tmp_path / "data"))
    cfg.embedding.enabled = False
    cfg.llm.api_key = "test-p37-key"
    cfg.feishu.enabled = False  # don't launch real lark WS thread during unit test
    cfg.feishu.app_id = "cli_p37"
    cfg.feishu.app_secret = "secret_p37"
    cfg.feishu.admin_users = ["ou_owner_p37"]
    cfg.feishu.allowed_users = ["ou_bound_p37", "ou_guest_p37"]
    cfg.feishu.debounce_seconds = 0.2
    cfg.save(cfg_path)

    app = SviorApp(str(cfg_path))
    await app.start()
    try:
        # Seed a resident personal preference in "local" scope -> must be shared across all owner sessions.
        await app.memory.add("始终保持简洁中文", layer=MemoryLayer.preference, scope="local")

        seen_llm: list[dict] = []

        def llm_handler(req: httpx.Request) -> httpx.Response:
            body = json.loads(req.content)
            seen_llm.append(body)
            last_user = ""
            for m in reversed(body.get("messages", [])):
                if m.get("role") == "user":
                    last_user = str(m.get("content", ""))
                    break
            return httpx.Response(
                200,
                json={
                    "id": f"chatcmpl-p37-{len(seen_llm)}",
                    "object": "chat.completion",
                    "created": 1,
                    "model": body["model"],
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "stop",
                            "message": {"role": "assistant", "content": f"回复:{last_user[:40]}"},
                        }
                    ],
                    "usage": {"prompt_tokens": 120, "completion_tokens": 15, "total_tokens": 135},
                },
            )

        app.engine.llm.client = httpx.AsyncClient(transport=httpx.MockTransport(llm_handler))

        sent_feishu: list[dict] = []

        async def fake_feishu_send(
            chat_id: str,
            text: str,
            *,
            receive_id_type: str = "chat_id",
            title: str = "",
            association: dict | None = None,
        ) -> DeliveryReceipt:
            sent_feishu.append(
                {
                    "chat_id": chat_id,
                    "text": text,
                    "receive_id_type": receive_id_type,
                    "title": title,
                    "association": association,
                }
            )
            return DeliveryReceipt(channel="feishu", chat_id=chat_id, ok=True, msg_id=f"om_{len(sent_feishu)}")

        app.feishu.send = fake_feishu_send  # type: ignore[method-assign]

        # Track WS/bus events published during Feishu conversation.
        bus_events = []
        unsub = app.bus.subscribe(lambda ev: bus_events.append(ev))
        try:
            # 1. Owner chats on Feishu (no debounce wait when calling handle_message directly;
            #    also verify \now bypasses debounce via on_message!).
            await app._handle_message(
                ChannelMessage(
                    channel="feishu",
                    chat_id="oc_p2p_owner",
                    sender_id="ou_owner_p37",
                    text="飞书第一条测试消息",
                    msg_key="feishu:m1",
                )
            )
            assert len(sent_feishu) == 1
            assert "回复:飞书第一条测试消息" in sent_feishu[0]["text"]

            # Verify a unified session with source="feishu" was created and does NOT pollute Desktop "legacy"!
            sessions_page = await app.list_sessions(limit=20)
            feishu_sessions = [s for s in sessions_page["items"] if s.get("source") == "feishu"]
            assert len(feishu_sessions) == 1
            fs1 = feishu_sessions[0]
            assert fs1["title"].startswith("飞书第一条测试消息")

            # ContextDebugStore is strictly isolated: fs1 has snapshot, Desktop "legacy" has NONE!
            fs1_debug = await app.session_context_debug(fs1["id"])
            legacy_debug = await app.session_context_debug("legacy")
            assert fs1_debug["latest"] is not None
            assert legacy_debug["latest"] is None

            # Personal preference from "local" WAS shared into the Feishu session's system prompt!
            assert "始终保持简洁中文" in seen_llm[-1]["messages"][0]["content"]

            # Unified timeline has both inbound & outbound messages visible to Desktop!
            msgs_page = await app.session_messages(fs1["id"])
            assert [m["direction"] for m in msgs_page["items"]] == ["in", "out"]
            assert msgs_page["items"][0]["text"] == "飞书第一条测试消息"
            assert "回复:飞书第一条测试消息" in msgs_page["items"][1]["text"]

            # Bus broadcast carried exact web_session_id for real-time Desktop WS sync!
            in_events = [
                e for e in bus_events
                if e.kind == EventKind.message_in and e.payload.get("web_session_id") == fs1["id"]
            ]
            out_events = [
                e for e in bus_events
                if e.kind == EventKind.message_out and e.payload.get("web_session_id") == fs1["id"]
            ]
            assert len(in_events) == 1
            assert len(out_events) == 1

            # 2. \now command bypasses 0.2s debounce immediately via on_message!
            sent_feishu.clear()
            await app._on_message(
                ChannelMessage(
                    channel="feishu",
                    chat_id="oc_p2p_owner",
                    sender_id="ou_owner_p37",
                    text=r"\now",
                    msg_key="feishu:m_now",
                )
            )
            await asyncio.sleep(0.05)  # far shorter than 0.2s debounce_seconds!
            assert len(sent_feishu) == 1
            assert fs1["title"] in sent_feishu[0]["text"]
            assert "1 轮" in sent_feishu[0]["text"]

            # 3. /new (forward slash + custom title) opens a brand-new isolated session!
            sent_feishu.clear()
            await app._on_message(
                ChannelMessage(
                    channel="feishu",
                    chat_id="oc_p2p_owner",
                    sender_id="ou_owner_p37",
                    text="/new 独立专题讨论",
                    msg_key="feishu:m_new",
                )
            )
            await asyncio.sleep(0.05)
            assert len(sent_feishu) == 1
            assert "独立专题讨论" in sent_feishu[0]["text"]

            sessions_page2 = await app.list_sessions(limit=20)
            feishu_sessions2 = [s for s in sessions_page2["items"] if s.get("source") == "feishu"]
            assert len(feishu_sessions2) == 2
            fs2 = next(s for s in feishu_sessions2 if s["id"] != fs1["id"])
            assert fs2["title"] == "独立专题讨论"

            # 4. Dual-end server push (Desktop -> Feishu):
            #    Enable Feishu flag so Desktop pushes sync card ONLY when Desktop chats in fs2 (active Feishu session).
            app.config.feishu.enabled = True
            sent_feishu.clear()

            # 4a. Desktop chats in "legacy" (NOT active on Feishu) -> ZERO Feishu push!
            await app.chat("桌面端独立提问", session_id="legacy")
            await asyncio.gather(*list(app._active_chats))
            assert sent_feishu == []

            # 4b. Desktop chats in fs2 (active on Feishu!) -> Server actively pushes sync card to Feishu!
            await app.chat("桌面端在飞书当前会话发消息", session_id=fs2["id"])
            await asyncio.gather(*list(app._active_chats))
            assert len(sent_feishu) == 1
            assert sent_feishu[0]["chat_id"] == "oc_p2p_owner"
            assert "桌面端同步 · 独立专题讨论" in sent_feishu[0]["title"]
            assert "桌面端在飞书当前会话发消息" in sent_feishu[0]["text"]
            assert "回复:桌面端在飞书当前会话发消息" in sent_feishu[0]["text"]

            # 5. Security invariant: bound non-admin Feishu user keeps read-only rule (no privilege escalation!),
            #    and unbound guest cannot invoke \new to create owner sessions.
            await app.bind_identity("feishu", "ou_bound_p37", "owner")
            captured_rules = []
            orig_run = app.engine.run

            async def spy_run(**kwargs):
                captured_rules.append(kwargs["rule"])
                return await orig_run(**kwargs)

            app.engine.run = spy_run  # type: ignore[method-assign]
            await app._handle_message(
                ChannelMessage(
                    channel="feishu",
                    chat_id="oc_p2p_bound",
                    sender_id="ou_bound_p37",
                    text="普通绑定账号提问",
                    msg_key="feishu:m_bound",
                )
            )
            assert captured_rules[-1].allowed_tools == ["read", "glob", "grep"]
            assert captured_rules[-1].allow_task_spawn is False

            sent_feishu.clear()
            sessions_before_guest = len((await app.list_sessions(limit=50))["items"])
            await app._handle_message(
                ChannelMessage(
                    channel="feishu",
                    chat_id="oc_p2p_guest",
                    sender_id="ou_guest_p37",
                    text=r"\new 越权尝试",
                    msg_key="feishu:m_guest",
                )
            )
            assert len((await app.list_sessions(limit=50))["items"]) == sessions_before_guest
            assert "尚未绑定" in sent_feishu[-1]["text"]
        finally:
            unsub()
    finally:
        await app.stop()
