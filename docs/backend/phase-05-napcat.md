# Phase 05 — Local and Napcat channels

Status: implemented, with verification against a local fake OneBot WebSocket server. No live Napcat instance or QQ account has been tested. A platform receipt confirms API acceptance and a message ID; it does not prove that a human read the message.

## Public integration contract

```python
from svior.channels import LocalChannel, NapcatChannel

local = LocalChannel(bus, storage, on_message)
qq = NapcatChannel(config.napcat, bus, storage, on_message)

await local.start()
await qq.start()
# async def on_message(message: ChannelMessage) -> None
await local.receive("hello", sender_id="local-user", chat_id="desktop")
receipt = await qq.send("u:123456", "hello")
await qq.stop()
await local.stop()
```

Storage must be initialized before starting channels, and remain available until channels and application-owned send tasks have stopped. Callbacks must be async. The channel persists an accepted incoming message and publishes `message_in` before invoking the callback. Local `receive` awaits callback completion; QQ callbacks run serially on a separate worker so model latency cannot block receiving API responses or heartbeats.

`NapcatChannel(config: NapcatConfig, bus: EventBus, storage: Storage, on_message)` exposes async `start()`, `stop()`, and `send(chat_id: str, text: str) -> DeliveryReceipt`, and a string `status`. `start()` schedules connection rather than waiting for the server. Status values are `stopped`, `disabled`, `connecting`, `connected`, and `reconnecting`. A disabled config does not open a connection. Local status is `connected` after `start()` and `stopped` after `stop()`; receiving while stopped raises `RuntimeError`, and sending while stopped records a failed receipt.

QQ conversation IDs are `g:<group_id>` and `u:<user_id>`. Local conversations default to `desktop`. Channels do not initialize or close the shared bus or storage.

## Connection and configuration

Napcat must expose a OneBot 11 **forward WebSocket server**. Configure its URL as `napcat.ws_url`, set `napcat.enabled=true`, and configure the matching access token as `napcat.token`. The client sends `Authorization: Bearer <token>` during the handshake; it does not add credentials to query strings or log connection exceptions, server failure text, or headers. Both modern `websockets` (`additional_headers`) and older versions (`extra_headers`) are supported.

Application-level OneBot heartbeat events must arrive within `heartbeat_tolerance` seconds. Lack of heartbeats reconnects even if other messages continue arriving. WebSocket ping/pong is also enabled. Disconnects and connection failures use bounded exponential backoff between `reconnect_min` and `reconnect_max`; a stable connection resets the delay. Reconnection never replays outbound API requests.

**An empty `allowed_groups` list denies every group.** Configure explicit numeric group IDs (or `g:`-prefixed IDs) to receive group commands. `allow_private` controls private reception independently. The original comment beside `NapcatConfig.allowed_groups` in `svior/config.py` said that an empty list permitted all groups. The configuration owner corrected it to `empty = deny all groups` during integration; this matches the channel behavior.

## Incoming messages and command safety

Only OneBot events with `post_type="message"` and message type `group` or `private` can reach the application. Notices, request events, sent-message notifications, heartbeats, and API response envelopes never become user messages. Sender IDs must be numeric. Self-originated events are ignored.

An allowlisted group message additionally requires either an actual OneBot `at` segment addressed to the event's `self_id`, or a leading `/svior` command. `/svior` is removed before callback dispatch, so `/svior /approve ...` reaches the application as `/approve ...`. A group message that directly mentions the bot can likewise contain `/approve ...`. Unaddressed group chatter and `@all` alone are ignored. Private messages need no mention or prefix when private reception is enabled.

Text segments remain text: a literal `[CQ:at,qq=...]` inside a text segment cannot cause dispatch. Legacy CQ strings are parsed before entity decoding, so escaped CQ text cannot turn into a mention either. Actual image segments become `[image]`; attachment URLs and image binaries are not fetched. Other supported media become simple labels. Bot mentions are removed, other mentions become `[mention]`; no outbound mention or CQ directive is generated from user or model text.

**QQ approvals remain an application authorization boundary.** Before resolving any `/approve` command, the application must verify the normalized `sender_id` against `config.napcat.admin_users`, validate the pending approval and requested decision, and reject unauthorized users. Passing channel reception filters is not approval authority. The channel forwards commands and never resolves approvals itself.

Deduplication uses `Storage.add_message` with a key scoped by QQ account, conversation, direction, and OneBot message ID. This survives channel and process restarts. Once a message is persisted, callback failure does not make replay safe: the adapter reports dispatch failure and does not automatically retry side effects.

The QQ inbound queue holds at most 128 messages. A full queue drops new arrivals without persisting their dedup markers, increments `dropped_inbound`, and emits an error on the bus. A dropped event can be processed if the platform later replays it. This is bounded overload behavior, not a durable inbox or a guarantee of lossless reception. `stop()` cancels connection and dispatch workers, fails pending requests, waits for active sends to journal their attempted-chunk receipts, and discards queued unprocessed messages. New sends while stopping or stopped produce disconnected failure receipts without network traffic.

## Outbound delivery and receipts

`send()` uses correlated OneBot `echo` requests to `send_group_msg` or `send_private_msg`, with structured text segments. A success requires `status="ok"`, integer `retcode=0`, and a nonempty server-provided `data.message_id`. Missing IDs, API failures, invalid chat IDs, timeouts, disconnects, and sends while disconnected produce failed receipts. Raw server error strings are not stored, avoiding credential leakage through unexpected server responses. Pending requests fail promptly when a connection closes or the channel stops; the request deadline defaults to 15 seconds.

Texts longer than 2,000 Python characters are split into sequential chunks. Sends to the same chat are serialized so concurrent replies cannot interleave their chunks; different chats remain independent. Every attempted chunk has its own stored receipt, SHA-256 content hash, and `delivery` event. Confirmed chunks also produce a stored outbound message and a `message_out` event with the actual platform message ID. Sending stops at the first failed chunk. No unattempted chunk is claimed as sent.

For one chunk, the returned `DeliveryReceipt.msg_id` is that real platform ID. For multiple chunks, the aggregate has an empty `msg_id`; `detail` is JSON containing `chunks_total`, `chunks_attempted`, and a `receipts` array with every attempted chunk's actual receipt. The aggregate is successful only when all chunks succeeded. Earlier successful chunks remain visible if a later chunk fails.

Receipts are recorded with `kind` equal to the channel name (`qq` or `local`), `target` equal to `chat_id`, status `delivered` or `failed`, and a flat serialized `DeliveryReceipt` in `detail`. Delivery events contain `channel`, `chat_id`, `receipt`, and `content_hash`. Incoming events contain normalized `ChannelMessage` fields plus `content_hash`. Local receipt IDs identify durable local acceptance, not remote platform delivery.

Delivery journaling completes before propagating task cancellation, so the application can await its send tasks before closing storage. The shared Storage API commits receipt, message, and event records separately: a storage error can leave partial journal records and is raised to the caller rather than being presented as a successful send.

A timeout or disconnect is an **unconfirmed delivery**, because the server might have accepted the message before the response was lost. There is no automatic outbound retry. The application owns outbound authorization/governance and must handle any decision to retry or display partial delivery. Group allowlisting applies to incoming events; sending to an explicit target remains an application decision.

## Verification boundary

`tests/test_channels.py` uses real local WebSocket connections and temporary SQLite storage to exercise channel behavior without QQ credentials. The project virtual environment passed all 35 channel tests with `python -m pytest tests/test_channels.py -q`; channel modules also passed Python compilation. It covers local receive/send persistence, handshake authorization, OneBot filters and normalization, deny-by-default groups, persistent deduplication, actual API echo receipts, chunk failures, pending request failures, heartbeat reconnection, and callback isolation. The channel implementation does not claim live QQ delivery or browser performance verification.
