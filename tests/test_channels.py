"""Channel contract tests against a real, local OneBot forward WebSocket server."""
from __future__ import annotations

import asyncio
import json
import sys
import time
from dataclasses import asdict
from typing import Any

import pytest
import pytest_asyncio
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from svior.bus import EventBus
from svior.channels import LocalChannel, NapcatChannel
from svior.config import NapcatConfig
from svior.storage import Storage
from svior.types import CHANNEL_LOCAL, CHANNEL_QQ, ChannelMessage, EventKind, sha256_text


async def eventually(predicate, timeout: float = 2.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.005)


class OneBotPeer:
    """The test controls every API reply; no real QQ connection is involved."""

    def __init__(self):
        self.connections: asyncio.Queue = asyncio.Queue()
        self.requests: asyncio.Queue = asyncio.Queue()
        self.headers: list[Any] = []
        self.ws = None
        self.url = ""

    async def handler(self, websocket):
        self.headers.append(websocket.request.headers)
        self.ws = websocket
        await self.connections.put(websocket)
        try:
            async for raw in websocket:
                await self.requests.put((websocket, json.loads(raw)))
        except ConnectionClosed:
            pass

    async def connected(self):
        return await asyncio.wait_for(self.connections.get(), 2.0)

    async def emit(self, payload, websocket=None):
        await (websocket or self.ws).send(json.dumps(payload))

    async def request(self):
        return await asyncio.wait_for(self.requests.get(), 2.0)

    async def reply(self, request, *, message_id=101, status="ok", retcode=0, data=None):
        websocket, body = request
        if data is None:
            data = {"message_id": message_id}
        await self.emit({
            "status": status, "retcode": retcode, "data": data,
            "echo": body["echo"],
        }, websocket)


def message(message_id=1, *, group=True, segments=None, **overrides):
    payload = {
        "post_type": "message", "message_type": "group" if group else "private",
        "self_id": 999, "user_id": 42, "message_id": message_id,
        "time": 1_700_000_000,
        "sender": {"user_id": 42, "nickname": "Nickname", "card": "Group card"},
        "message": segments if segments is not None else [
            {"type": "at", "data": {"qq": "999"}},
            {"type": "text", "data": {"text": " hello"}},
        ],
    }
    if group:
        payload["group_id"] = 123
    payload.update(overrides)
    return payload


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


@pytest_asyncio.fixture
async def peer():
    bot = OneBotPeer()
    async with serve(bot.handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        bot.url = f"ws://127.0.0.1:{port}"
        yield bot


@pytest_asyncio.fixture
async def make_napcat(resources, peer):
    bus, storage = resources
    channels = []

    async def make(*, callback=None, start=True, **overrides):
        async def collect(item):
            received.append(item)

        received = []
        options = dict(
            enabled=True, ws_url=peer.url, allowed_groups=["123"],
            reconnect_min=0.03, reconnect_max=0.06, heartbeat_tolerance=30.0,
        )
        options.update(overrides)
        channel = NapcatChannel(NapcatConfig(**options), bus, storage, callback or collect)
        channels.append(channel)
        if start:
            await asyncio.wait_for(channel.start(), 0.5)
            await peer.connected()
            await eventually(lambda: channel.status == "connected")
        return channel, received

    try:
        yield make
    finally:
        for channel in reversed(channels):
            await asyncio.wait_for(channel.stop(), 2.0)


def request_text(request):
    segments = request[1]["params"]["message"]
    assert isinstance(segments, list)
    assert all(segment["type"] == "text" for segment in segments)
    return "".join(segment["data"]["text"] for segment in segments)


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


async def test_napcat_disabled_does_not_connect(make_napcat, peer):
    channel, _ = await make_napcat(enabled=False, start=False)
    assert channel.status == "stopped"
    await channel.start()
    assert channel.status == "disabled"
    receipt = await channel.send("g:123", "disabled")
    assert not receipt.ok and not receipt.msg_id
    assert peer.connections.empty()
    await channel.stop()
    assert channel.status == "stopped"


async def test_napcat_start_schedules_connection_and_sends_bearer_auth(make_napcat, peer):
    token = "integration" + "-token"
    channel, _ = await make_napcat(token=token, start=False)
    assert channel._request_timeout == 15.0
    assert channel._inbound_queue.maxsize == 128
    await asyncio.wait_for(channel.start(), 0.2)
    assert channel.status in {"connecting", "connected"}
    await peer.connected()
    await eventually(lambda: channel.status == "connected")
    assert peer.headers[0]["Authorization"] == f"Bearer {token}"
    await channel.stop()
    await channel.stop()
    assert channel.status == "stopped"


async def test_napcat_inbound_filters_and_normalizes(make_napcat, peer, resources):
    bus, storage = resources
    _, received = await make_napcat()
    rejected = [
        message(1, post_type="notice"),
        message(2, post_type="message_sent"),
        message(3, group_id=456),
        message(4, user_id=999),
        message(5, segments=[{"type": "text", "data": {"text": "ordinary group chat"}}]),
        message(6, segments=[{"type": "at", "data": {"qq": "1234"}}]),
        message(7, segments=[{"type": "text", "data": {"text": "/sviorish hello"}}]),
        message(8, segments=[{"type": "text", "data": {"text": "please /svior hello"}}]),
        message(9, segments=[{"type": "text", "data": {"text": "[CQ:at,qq=999] fake"}}]),
        message(10, segments="&#91;CQ:at,qq=999&#93; fake"),
    ]
    for item in rejected:
        await peer.emit(item)
    await peer.emit(message(11))
    await peer.emit(message(12, segments=[{"type": "text", "data": {"text": "/svior do this"}}]))
    await peer.emit(message(13, group=False, segments=[{"type": "text", "data": {"text": "private"}}]))
    await eventually(lambda: len(received) == 3)
    assert [item.chat_id for item in received] == ["g:123", "g:123", "u:42"]
    assert [item.is_group for item in received] == [True, True, False]
    assert [item.sender_id for item in received] == ["42"] * 3
    assert received[0].sender_name == "Group card"
    assert received[0].text.strip() == "hello"
    assert "do this" in received[1].text
    assert received[2].text == "private"
    assert received[0].ts == 1_700_000_000
    assert all(item.msg_key for item in received)
    assert len({item.msg_key for item in received}) == 3
    assert len(bus.history(kind=EventKind.message_in)) == 3
    assert len(await storage.recent_events(kind=EventKind.message_in)) == 3
    assert len(await storage.recent_messages(CHANNEL_QQ, "g:123")) == 2


@pytest.mark.parametrize("options", [{"allowed_groups": []}, {"allow_private": False}])
async def test_napcat_allowlists_deny_inbound(make_napcat, peer, options):
    _, received = await make_napcat(**options)
    denied_group = "allowed_groups" in options
    await peer.emit(message(1, group=denied_group))
    # An allowed message is a processing barrier for the preceding denied message.
    await peer.emit(message(2, group=not denied_group))
    await eventually(lambda: len(received) == 1)
    assert received[0].is_group is not denied_group


async def test_napcat_cq_strings_images_and_malformed_frames(make_napcat, peer):
    _, received = await make_napcat()
    for raw in ["not json", "[]", "null", '"a string"']:
        await peer.ws.send(raw)
    for index, malformed in enumerate([None, 17, [{"type": "text", "data": None}]], 10):
        await peer.emit(message(index, segments=[], message=malformed))
    await peer.emit(message(20, segments="[CQ:at,qq=999] hi &#91;literal&#93;[CQ:image,file=pic.png]"))
    await peer.emit(message(21, group=False, segments=[
        {"type": "text", "data": {"text": "look "}},
        {"type": "image", "data": {"file": "photo.jpg"}},
    ]))
    await eventually(lambda: len(received) == 2)
    assert "[literal]" in received[0].text
    assert "hi" in received[0].text
    assert "image" in received[0].text.lower() or "图片" in received[0].text
    assert "image" in received[1].text.lower() or "图片" in received[1].text
    assert "CQ:" not in received[0].text


async def test_napcat_dedup_survives_channel_and_storage_restart(make_napcat, peer, resources):
    bus, storage = resources
    channel, received = await make_napcat()
    original = message(700)
    await peer.emit(original)
    await peer.emit(original)
    await eventually(lambda: len(received) == 1)
    await channel.stop()
    await storage.close()
    reopened = Storage(storage.path)
    await reopened.init()
    restarted_messages = []

    async def callback(item):
        restarted_messages.append(item)

    restarted = NapcatChannel(NapcatConfig(
        enabled=True, ws_url=peer.url, allowed_groups=["123"], heartbeat_tolerance=30.0,
    ), bus, reopened, callback)
    try:
        await restarted.start()
        await peer.connected()
        await eventually(lambda: restarted.status == "connected")
        await peer.emit(original)
        await peer.emit(message(701))
        await eventually(lambda: len(restarted_messages) == 1)
        assert restarted_messages[0].msg_key != received[0].msg_key
        assert len(await reopened.recent_messages(CHANNEL_QQ, "g:123")) == 2
        assert len(await reopened.recent_events(kind=EventKind.message_in)) == 2
    finally:
        await restarted.stop()
        await reopened.close()


async def test_napcat_outbound_correlates_out_of_order_echoes(make_napcat, peer, resources):
    bus, storage = resources
    channel, _ = await make_napcat()
    group_send = asyncio.create_task(channel.send("g:123", "group reply"))
    private_send = asyncio.create_task(channel.send("u:42", "private reply"))
    first, second = await peer.request(), await peer.request()
    by_action = {item[1]["action"]: item for item in [first, second]}
    group = by_action["send_group_msg"]
    private = by_action["send_private_msg"]
    assert str(group[1]["params"]["group_id"]) == "123"
    assert str(private[1]["params"]["user_id"]) == "42"
    assert group[1]["echo"] != private[1]["echo"]
    assert request_text(group) == "group reply"
    assert request_text(private) == "private reply"
    await peer.emit({"status": "ok", "retcode": 0, "data": {"message_id": 9999}, "echo": "unrelated"})
    await peer.reply(private, message_id=202)
    private_receipt = await asyncio.wait_for(private_send, 1.0)
    assert not group_send.done()
    await peer.reply(group, message_id=201)
    group_receipt = await asyncio.wait_for(group_send, 1.0)
    assert group_receipt.ok and group_receipt.msg_id == "201"
    assert private_receipt.ok and private_receipt.msg_id == "202"
    for receipt, text in [(group_receipt, "group reply"), (private_receipt, "private reply")]:
        events = [event for event in bus.history(kind=EventKind.delivery)
                  if event.payload["receipt"]["msg_id"] == receipt.msg_id]
        assert_delivery(events[0], receipt, text)
    rows = await storage.recent_receipts()
    assert {row["detail"]["msg_id"] for row in rows} == {"201", "202"}


@pytest.mark.parametrize("reply", [
    {"status": "failed", "retcode": 100, "data": {}},
    {"status": "ok", "retcode": 100, "data": {"message_id": 300}},
    {"status": "ok", "retcode": 0, "data": {}},
    {"status": "ok", "retcode": 0, "data": None},
    {"status": "ok", "retcode": 0, "data": {"message_id": ""}},
    {"status": "ok", "retcode": 0, "data": {"message_id": True}},
])
async def test_napcat_failure_or_missing_id_never_claims_delivery(make_napcat, peer, resources, reply):
    bus, storage = resources
    channel, _ = await make_napcat()
    sending = asyncio.create_task(channel.send("g:123", "cannot deliver"))
    websocket, request = await peer.request()
    await peer.emit({**reply, "echo": request["echo"]}, websocket)
    receipt = await asyncio.wait_for(sending, 1.0)
    assert not receipt.ok and not receipt.msg_id
    assert receipt.detail
    assert await storage.recent_messages(CHANNEL_QQ, "g:123") == []
    assert bus.history(kind=EventKind.message_out) == []
    assert (await storage.recent_receipts())[0]["status"] == "failed"
    assert_delivery(bus.history(kind=EventKind.delivery)[0], receipt, "cannot deliver")


@pytest.mark.parametrize("ok", [True, False])
async def test_napcat_server_fields_cannot_leak_into_delivery_details(make_napcat, peer, resources, ok):
    bus, storage = resources
    channel, _ = await make_napcat()
    marker = "untrusted-server-diagnostic"
    sending = asyncio.create_task(channel.send("g:123", "sanitized reply"))
    websocket, request = await peer.request()
    await peer.emit({
        "status": "ok" if ok else "failed", "retcode": 0 if ok else 100,
        "data": {"message_id": 349} if ok else {}, "echo": request["echo"],
        "_error": marker, "message": marker, "wording": marker,
    }, websocket)
    receipt = await asyncio.wait_for(sending, 1.0)
    assert receipt.ok is ok
    assert marker not in receipt.detail
    rows = await storage.recent_receipts()
    assert marker not in json.dumps(rows)
    events = await storage.recent_events()
    assert marker not in json.dumps([event.payload for event in events])
    assert marker not in json.dumps([event.payload for event in bus.history()])


async def test_napcat_huge_timestamp_falls_back_without_interrupting_reader(make_napcat, peer):
    channel, received = await make_napcat()
    original_socket = peer.ws
    before = time.time()
    await peer.emit(message(340, time=10 ** 400))
    await peer.emit(message(341))
    await eventually(lambda: len(received) == 2)
    assert before <= received[0].ts <= time.time()
    assert received[1].ts == 1_700_000_000
    assert channel.status == "connected"
    assert peer.ws is original_socket and peer.connections.empty()
    sending = asyncio.create_task(channel.send("u:42", "reader survived"))
    await peer.reply(await peer.request(), message_id=342)
    assert (await asyncio.wait_for(sending, 1.0)).ok


async def test_malformed_cq_parser_finishes_with_repeated_unclosed_segments():
    # Isolate the parser so a quadratic regex regression cannot freeze pytest's loop.
    code = (
        "from svior.channels.napcat import _segments; "
        "text = '[CQ:text,' * 30000; "
        "parts = _segments(text); "
        "assert parts == [{'type': 'text', 'data': {'text': text}}]; "
        "print('ok')"
    )
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-c", code,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), 3.0)
    except asyncio.TimeoutError:
        process.kill()
        await process.communicate()
        pytest.fail("Parsing repeated unclosed CQ segments exceeded three seconds")
    assert process.returncode == 0, stderr.decode(errors="replace")
    assert stdout.strip() == b"ok"


async def test_napcat_cancelled_send_finishes_confirmed_receipt_journal(make_napcat, peer, resources, monkeypatch):
    bus, storage = resources
    channel, _ = await make_napcat()
    entered, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original_add_receipt = storage.add_receipt

    async def blocked_add_receipt(*args, **kwargs):
        entered.set()
        await release.wait()
        return await original_add_receipt(*args, **kwargs)

    async def send_and_signal():
        try:
            return await channel.send("g:123", "confirmed before cancellation")
        finally:
            finished.set()

    monkeypatch.setattr(storage, "add_receipt", blocked_add_receipt)
    sending = asyncio.create_task(send_and_signal())
    try:
        await peer.reply(await peer.request(), message_id=343)
        await asyncio.wait_for(entered.wait(), 1.0)
        sending.cancel()
        await asyncio.sleep(0.01)
        assert not finished.is_set(), "Send exited before the confirmed receipt journal completed"
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(sending, 1.0)
        rows = await storage.recent_receipts()
        assert len(rows) == 1 and rows[0]["status"] == "delivered"
        assert rows[0]["detail"]["msg_id"] == "343"
        messages = await storage.recent_messages(CHANNEL_QQ, "g:123")
        assert [row["text"] for row in messages] == ["confirmed before cancellation"]
        delivery = bus.history(kind=EventKind.delivery)
        assert len(delivery) == 1 and delivery[0].payload["receipt"]["msg_id"] == "343"
        assert len(await storage.recent_events(kind=EventKind.message_out)) == 1
    finally:
        release.set()
        await asyncio.gather(sending, return_exceptions=True)


async def test_napcat_reused_platform_id_preserves_each_outbound_message(make_napcat, peer, resources):
    _, storage = resources
    channel, _ = await make_napcat()
    for text in ("first account reply", "second account reply"):
        sending = asyncio.create_task(channel.send("g:123", text))
        await peer.reply(await peer.request(), message_id=344)
        assert (await asyncio.wait_for(sending, 1.0)).ok
    rows = await storage.recent_messages(CHANNEL_QQ, "g:123")
    assert [row["text"] for row in rows] == ["first account reply", "second account reply"]
    assert len(await storage.recent_receipts()) == 2


async def test_napcat_outbound_cq_is_literal_text(make_napcat, peer):
    channel, _ = await make_napcat()
    text = "[CQ:at,qq=all] [CQ:image,file=example.png]"
    sending = asyncio.create_task(channel.send("g:123", text))
    request = await peer.request()
    assert request_text(request) == text
    await peer.reply(request, message_id=350)
    receipt = await asyncio.wait_for(sending, 1.0)
    assert receipt.ok and receipt.msg_id == "350"


async def test_napcat_splits_long_text_and_persists_each_actual_chunk_receipt(make_napcat, peer, resources):
    bus, storage = resources
    channel, _ = await make_napcat()
    text = "a" * 2000 + "b" * 2000 + "尾" * 7
    sending = asyncio.create_task(channel.send("g:123", text))
    chunks = []
    for index in range(3):
        request = await peer.request()
        chunks.append(request_text(request))
        await peer.reply(request, message_id=400 + index)
    receipt = await asyncio.wait_for(sending, 1.0)
    assert receipt.ok and not receipt.msg_id
    aggregate = json.loads(receipt.detail)
    assert [item["msg_id"] for item in aggregate["receipts"]] == ["400", "401", "402"]
    assert all(item["ok"] for item in aggregate["receipts"])
    assert all(0 < len(chunk) <= 2000 for chunk in chunks)
    assert "".join(chunks) == text
    rows = await storage.recent_receipts()
    assert [row["detail"]["msg_id"] for row in rows] == ["400", "401", "402"]
    assert [row["content_hash"] for row in rows] == [sha256_text(chunk) for chunk in chunks]
    assert [row["text"] for row in await storage.recent_messages(CHANNEL_QQ, "g:123")] == chunks
    events = bus.history(kind=EventKind.delivery)
    assert [event.payload["receipt"]["msg_id"] for event in events] == ["400", "401", "402"]
    assert [event.payload["content_hash"] for event in events] == [sha256_text(chunk) for chunk in chunks]


async def test_napcat_same_chat_sends_keep_chunks_together(make_napcat, peer, resources):
    _, storage = resources
    channel, _ = await make_napcat()
    first_text = "a" * 2000 + "b" * 17
    first_send = asyncio.create_task(channel.send("g:123", first_text))
    first_request = await peer.request()
    second_send = asyncio.create_task(channel.send("g:123", "following reply"))
    try:
        # The later send must wait for the earlier chat's entire chunk sequence.
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(peer.requests.get(), 0.03)
        assert request_text(first_request) == "a" * 2000
        await peer.reply(first_request, message_id=450)
        second_chunk = await peer.request()
        assert request_text(second_chunk) == "b" * 17
        await peer.reply(second_chunk, message_id=451)
        following_request = await peer.request()
        assert request_text(following_request) == "following reply"
        await peer.reply(following_request, message_id=452)
        first_receipt, following_receipt = await asyncio.wait_for(
            asyncio.gather(first_send, second_send), 1.0,
        )
        assert first_receipt.ok and following_receipt.ok
        rows = await storage.recent_messages(CHANNEL_QQ, "g:123")
        assert [row["text"] for row in rows] == ["a" * 2000, "b" * 17, "following reply"]
    finally:
        for task in (first_send, second_send):
            if not task.done():
                task.cancel()
        await asyncio.gather(first_send, second_send, return_exceptions=True)


async def test_napcat_partial_chunk_failure_preserves_only_confirmed_output(make_napcat, peer, resources):
    bus, storage = resources
    channel, _ = await make_napcat()
    sending = asyncio.create_task(channel.send("g:123", "x" * 4500))
    first = await peer.request()
    await peer.reply(first, message_id=501)
    second = await peer.request()
    await peer.reply(second, status="failed", retcode=100, data={})
    receipt = await asyncio.wait_for(sending, 1.0)
    assert not receipt.ok and not receipt.msg_id
    aggregate = json.loads(receipt.detail)
    assert [item["ok"] for item in aggregate["receipts"]] == [True, False]
    assert [item["msg_id"] for item in aggregate["receipts"]] == ["501", ""]
    assert peer.requests.empty()
    rows = await storage.recent_receipts()
    assert [row["status"] for row in rows] == ["delivered", "failed"]
    assert rows[0]["detail"]["msg_id"] == "501"
    assert not rows[1]["detail"]["msg_id"]
    messages = await storage.recent_messages(CHANNEL_QQ, "g:123")
    assert [row["text"] for row in messages] == [request_text(first)]
    assert len(bus.history(kind=EventKind.message_out)) == 1
    assert len(bus.history(kind=EventKind.delivery)) == 2


@pytest.mark.parametrize("failure", ["timeout", "disconnect", "stop"])
async def test_napcat_pending_request_fails_without_synthetic_receipt(make_napcat, peer, resources, failure):
    _, storage = resources
    channel, _ = await make_napcat()
    channel._request_timeout = 0.1 if failure == "timeout" else 10.0
    sending = asyncio.create_task(channel.send("u:42", "pending"))
    await peer.request()
    if failure == "disconnect":
        await peer.ws.close()
    elif failure == "stop":
        await asyncio.wait_for(channel.stop(), 0.5)
    receipt = await asyncio.wait_for(sending, 0.8)
    assert not receipt.ok and not receipt.msg_id
    assert receipt.detail
    assert (await storage.recent_receipts())[0]["status"] == "failed"
    assert await storage.recent_messages(CHANNEL_QQ, "u:42") == []
    if failure == "stop":
        assert channel.status == "stopped"


async def test_napcat_stop_waits_for_pending_send_failure_journal(make_napcat, peer, resources, monkeypatch):
    bus, storage = resources
    channel, _ = await make_napcat()
    entered, release = asyncio.Event(), asyncio.Event()
    original_add_receipt = storage.add_receipt

    async def blocked_add_receipt(*args, **kwargs):
        entered.set()
        await release.wait()
        return await original_add_receipt(*args, **kwargs)

    monkeypatch.setattr(storage, "add_receipt", blocked_add_receipt)
    sending = asyncio.create_task(channel.send("u:42", "pending at shutdown"))
    stopping = None
    try:
        await peer.request()
        stopping = asyncio.create_task(channel.stop())
        await asyncio.wait_for(entered.wait(), 1.0)
        assert not stopping.done(), "stop returned before the pending receipt journal"
        assert not sending.done()
        release.set()
        await asyncio.wait_for(stopping, 1.0)
        rows = await storage.recent_receipts()
        assert len(rows) == 1 and rows[0]["status"] == "failed"
        assert not rows[0]["detail"]["ok"] and not rows[0]["detail"]["msg_id"]
        deliveries = await storage.recent_events(kind=EventKind.delivery)
        assert len(deliveries) == 1
        assert not deliveries[0].payload["receipt"]["ok"]
        assert len(bus.history(kind=EventKind.delivery)) == 1
        assert await storage.recent_messages(CHANNEL_QQ, "u:42") == []
        assert bus.history(kind=EventKind.message_out) == []
        receipt = await asyncio.wait_for(sending, 1.0)
        assert not receipt.ok and not receipt.msg_id
        assert channel.status == "stopped"
    finally:
        release.set()
        for task in (stopping, sending):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(*(task for task in (stopping, sending) if task is not None), return_exceptions=True)


async def test_napcat_stop_unblocks_permanently_blocked_socket_writer(make_napcat, resources):
    _, storage = resources
    channel, _ = await make_napcat(start=False)

    class BlockedSocket:
        def __init__(self):
            self.entered = asyncio.Event()
            self.cancelled = asyncio.Event()
            self.closed = asyncio.Event()

        async def send(self, _):
            self.entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                self.cancelled.set()

        async def close(self):
            self.closed.set()

    socket = BlockedSocket()
    channel.status = "connected"
    channel._socket = socket
    channel._request_timeout = 60.0
    sending = asyncio.create_task(channel.send("u:42", "blocked writer"))
    try:
        await asyncio.wait_for(socket.entered.wait(), 1.0)
        await asyncio.wait_for(channel.stop(), 0.5)
        receipt = await asyncio.wait_for(sending, 0.5)
        assert not receipt.ok and not receipt.msg_id
        assert socket.closed.is_set() and socket.cancelled.is_set()
        assert not channel._pending
        assert (await storage.recent_receipts())[0]["status"] == "failed"
        assert len(await storage.recent_events(kind=EventKind.delivery)) == 1
        assert channel.status == "stopped"
    finally:
        if not sending.done():
            sending.cancel()
        await asyncio.gather(sending, return_exceptions=True)


async def test_napcat_slow_callback_and_full_queue_do_not_block_api_reader(make_napcat, peer):
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow(_):
        entered.set()
        await release.wait()

    channel, _ = await make_napcat(callback=slow, start=False)
    channel._inbound_queue = asyncio.Queue(maxsize=1)
    channel._request_timeout = 0.5
    await channel.start()
    await peer.connected()
    await eventually(lambda: channel.status == "connected")
    await peer.emit(message(1))
    await asyncio.wait_for(entered.wait(), 1.0)
    try:
        for index in range(2, 8):
            await peer.emit(message(index))
        sending = asyncio.create_task(channel.send("u:42", "reader still responsive"))
        request = await peer.request()
        await peer.reply(request, message_id=601)
        receipt = await asyncio.wait_for(sending, 0.8)
        assert receipt.ok and receipt.msg_id == "601"
        assert channel._inbound_queue.qsize() <= 1
    finally:
        release.set()


async def test_napcat_stop_cancels_blocked_callback_and_drains_queue(make_napcat, peer):
    entered, cancelled = asyncio.Event(), asyncio.Event()
    calls = []

    async def blocked(item):
        calls.append(item)
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    channel, _ = await make_napcat(callback=blocked)
    websocket = peer.ws
    await peer.emit(message(1))
    await asyncio.wait_for(entered.wait(), 1.0)
    await peer.emit(message(2))
    await eventually(lambda: channel._inbound_queue.qsize() == 1)
    await asyncio.wait_for(channel.stop(), 0.5)
    assert cancelled.is_set()
    assert channel.status == "stopped"
    assert channel._inbound_queue.empty()
    assert len(calls) == 1
    await asyncio.wait_for(websocket.wait_closed(), 0.5)
    await channel.stop()


async def test_napcat_heartbeat_prevents_reconnect_then_silence_reconnects(make_napcat, peer):
    channel, _ = await make_napcat(heartbeat_tolerance=0.25)
    original = peer.ws
    for _ in range(8):
        await peer.emit({"post_type": "meta_event", "meta_event_type": "heartbeat", "interval": 50})
        await asyncio.sleep(0.05)
    assert channel.status == "connected"
    assert peer.connections.empty()
    replacement = await peer.connected()
    assert replacement is not original
    await eventually(lambda: channel.status == "connected")
    await channel.stop()
    assert channel.status == "stopped"
    await asyncio.wait_for(replacement.wait_closed(), 0.5)


async def test_napcat_disconnect_reconnects_and_stop_cancels_retry(make_napcat, peer):
    channel, _ = await make_napcat(reconnect_min=0.2, reconnect_max=0.2)
    await peer.ws.close()
    await eventually(lambda: channel.status == "reconnecting")
    replacement = await peer.connected()
    await eventually(lambda: channel.status == "connected")
    await replacement.close()
    await eventually(lambda: channel.status == "reconnecting")
    await asyncio.wait_for(channel.stop(), 0.5)
    assert channel.status == "stopped"
    # Waiting beyond the retry delay verifies stop actually cancelled reconnection.
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(peer.connections.get(), 0.3)
    assert channel.status == "stopped"
