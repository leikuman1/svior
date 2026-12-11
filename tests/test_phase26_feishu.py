"""Phase 26 regression test: Feishu inbound parsing, allowlist, and dedupe."""
from __future__ import annotations

import json

import pytest

from svior.bus import EventBus
from svior.channels.feishu import FeishuChannel
from svior.config import FeishuConfig
from svior.storage import Storage
from svior.types import ChannelMessage


def _im_payload(
    *,
    open_id: str = "ou_admin_001",
    chat_id: str = "oc_chat_001",
    chat_type: str = "p2p",
    message_id: str = "om_msg_001",
    message_type: str = "text",
    content: dict | str | None = None,
    mentions: list[dict] | None = None,
    sender_type: str = "user",
) -> dict:
    if content is None:
        content = {"text": "你好 Svior"}
    raw_content = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
    return {
        "event": {
            "sender": {
                "sender_type": sender_type,
                "sender_id": {"open_id": open_id},
            },
            "message": {
                "message_id": message_id,
                "chat_id": chat_id,
                "chat_type": chat_type,
                "message_type": message_type,
                "content": raw_content,
                "mentions": mentions or [],
            },
        }
    }


@pytest.mark.asyncio
async def test_feishu_inbound_parsing_allowlist_and_dedupe(tmp_path):
    storage = Storage(tmp_path / "feishu_in.db")
    await storage.init()
    bus = EventBus()
    received: list[ChannelMessage] = []

    async def on_msg(msg: ChannelMessage):
        received.append(msg)

    cfg = FeishuConfig(
        enabled=True,
        app_id="cli_test_app",
        app_secret="test-p26-feishu-secret",
        admin_users=["ou_admin_001"],
        allowed_groups=["oc_group_ok"],
    )
    channel = FeishuChannel(cfg, bus, storage, on_msg)
    try:
        # 1. Unlisted p2p user is rejected, but last_seen_open_id is captured for one-click adoption.
        dispatched = await channel.handle_im_payload(
            _im_payload(open_id="ou_stranger_99", chat_id="oc_p2p_99", message_id="om_1")
        )
        assert dispatched is False
        assert channel.last_seen_open_id == "ou_stranger_99"
        assert received == []

        # 2. Admin p2p text message dispatches and caches user chat_id.
        dispatched = await channel.handle_im_payload(
            _im_payload(
                open_id="ou_admin_001",
                chat_id="oc_admin_p2p",
                message_id="om_2",
                content={"text": "@_user_1 帮我看下日志"},
            )
        )
        assert dispatched is True
        assert len(received) == 1
        assert received[0].text == "帮我看下日志"
        assert received[0].channel == "feishu"
        assert received[0].is_group is False
        assert channel.target_for_admin("ou_admin_001") == ("oc_admin_p2p", "chat_id")

        # 3. Duplicate message_id is ignored by ChannelPersistence.
        await channel.handle_im_payload(
            _im_payload(open_id="ou_admin_001", chat_id="oc_admin_p2p", message_id="om_2")
        )
        assert len(received) == 1

        # 4. Rich text (post) payload extracts title + paragraphs cleanly.
        post_content = {
            "title": "部署巡检",
            "content": [[{"tag": "text", "text": "检查 Debian 服务状态"}]],
        }
        assert await channel.handle_im_payload(
            _im_payload(
                open_id="ou_admin_001",
                chat_id="oc_admin_p2p",
                message_id="om_3",
                message_type="post",
                content=post_content,
            )
        )
        assert received[-1].text == "部署巡检\n检查 Debian 服务状态"

        # 5. Group chat requires allowed_groups AND (@ mention or /svior prefix).
        assert not await channel.handle_im_payload(
            _im_payload(chat_id="oc_group_denied", chat_type="group", message_id="om_4", mentions=[{"key": "@_user_1"}])
        )
        assert not await channel.handle_im_payload(
            _im_payload(chat_id="oc_group_ok", chat_type="group", message_id="om_5", mentions=[])
        )
        assert await channel.handle_im_payload(
            _im_payload(
                open_id="ou_member_01",
                chat_id="oc_group_ok",
                chat_type="group",
                message_id="om_6",
                content={"text": "@_user_1 总结一下今天进度"},
                mentions=[{"key": "@_user_1"}],
            )
        )
        assert received[-1].is_group is True
        assert received[-1].text == "总结一下今天进度"

        # 6. Bot messages are ignored to prevent self-reply loops.
        assert not await channel.handle_im_payload(
            _im_payload(sender_type="app", message_id="om_7")
        )
    finally:
        await channel.stop()
        await bus.close()
        await storage.close()
