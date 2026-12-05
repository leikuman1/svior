"""Channel contract tests for LocalChannel persistence, events and delivery receipts."""
from __future__ import annotations

import asyncio
from dataclasses import asdict

import pytest_asyncio

from svior.bus import EventBus
from svior.channels import LocalChannel
from svior.storage import Storage
from svior.types import CHANNEL_LOCAL, ChannelMessage, EventKind, sha256_text


@pytest_asyncio.fixture
async def resources(tmp_path):
    bus = EventBus()
    storage = Storage(tmp_path / "channels.db")
    await storage.init()
    try:
        yield bus, storage
    finally:
        await bus.close()
        await storage.close()


def assert_delivery(event, receipt, text):
    assert event.payload["receipt"] == asdict(receipt)
    assert event.payload["content_hash"] == sha256_text(text)


async def test_local_receive_awaits_persistence_event_and_callback(resources):
    bus, storage = resources
    entered, release = asyncio.Event(), asyncio.Event()
    received = []

    async def callback(item):
        assert await storage.recent_messages(CHANNEL_LOCAL, "desktop")
        assert bus.history(kind=EventKind.message_in)
        assert await storage.recent_events(kind=EventKind.message_in)
        received.append(item)
        entered.set()
        await release.wait()

    channel = LocalChannel(bus, storage, callback)
    assert channel.status == "stopped"
    await channel.start()
    assert channel.status == "connected"
    pending = asyncio.create_task(channel.receive("local hello"))
    try:
        await asyncio.wait_for(entered.wait(), 1.0)
        assert not pending.done()
        release.set()
        await asyncio.wait_for(pending, 1.0)
        item = received[0]
        assert isinstance(item, ChannelMessage)
        assert (item.channel, item.chat_id, item.sender_id, item.text) == (
            CHANNEL_LOCAL, "desktop", "local-user", "local hello",
        )
        assert item.msg_key
        assert not item.is_group
        event = bus.history(kind=EventKind.message_in)[0]
        assert event.payload["text"] == item.text
        assert event.payload["content_hash"] == sha256_text(item.text)
    finally:
        release.set()
        await pending
        await channel.stop()
    assert channel.status == "stopped"


async def test_local_send_persists_real_receipt_and_events(resources):
    bus, storage = resources

    async def callback(_):
        pass

    channel = LocalChannel(bus, storage, callback)
    await channel.start()
    try:
        receipt = await channel.send("desktop", "reply")
        assert receipt.ok and receipt.msg_id
        assert (receipt.channel, receipt.chat_id) == (CHANNEL_LOCAL, "desktop")
        messages = await storage.recent_messages(CHANNEL_LOCAL, "desktop")
        assert [(row["direction"], row["text"]) for row in messages] == [("out", "reply")]
        rows = await storage.recent_receipts()
        assert rows[0]["detail"] == asdict(receipt)
        assert rows[0]["status"] == "delivered"
        assert rows[0]["content_hash"] == sha256_text("reply")
        assert_delivery(bus.history(kind=EventKind.delivery)[0], receipt, "reply")
        assert_delivery((await storage.recent_events(kind=EventKind.delivery))[0], receipt, "reply")
        assert bus.history(kind=EventKind.message_out)[0].payload["text"] == "reply"
    finally:
        await channel.stop()
    failed = await channel.send("desktop", "after stop")
    assert not failed.ok and not failed.msg_id
    assert len(await storage.recent_messages(CHANNEL_LOCAL, "desktop")) == 1
