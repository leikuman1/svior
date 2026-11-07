"""OneBot 11 forward WebSocket adapter with bounded inbound dispatch."""
from __future__ import annotations

import asyncio
import inspect
import json
import re
import time
import weakref
from dataclasses import asdict
from typing import Any

import websockets

from ..bus import EventBus
from ..config import NapcatConfig
from ..storage import Storage
from ..types import CHANNEL_QQ, ChannelMessage, DeliveryReceipt, Event, EventKind, new_id
from ._common import ChannelPersistence, MessageHandler

_CQ = re.compile(r"\[CQ:([a-zA-Z0-9_]+)((?:,[^\[\]]*)?)\]")
_COMMAND = re.compile(r"^/svior(?:\s|$)", re.IGNORECASE)
_ID = re.compile(r"[0-9]+\Z")


def _unescape(text: str) -> str:
    # Decode ampersand last; nested encodings must never become executable CQ.
    return text.replace("&#91;", "[").replace("&#93;", "]").replace("&#44;", ",").replace("&amp;", "&")


def _segments(message: Any) -> list[dict]:
    if isinstance(message, list):
        return [part for part in message if isinstance(part, dict)]
    if not isinstance(message, str):
        return []
    parts: list[dict] = []
    end = 0
    for match in _CQ.finditer(message):
        parts.append({"type": "text", "data": {"text": _unescape(message[end:match.start()])}})
        data = {}
        for item in match.group(2).lstrip(",").split(","):
            key, sep, value = item.partition("=")
            if sep:
                data[key] = _unescape(value)
        parts.append({"type": match.group(1), "data": data})
        end = match.end()
    parts.append({"type": "text", "data": {"text": _unescape(message[end:])}})
    return parts


class NapcatChannel(ChannelPersistence):
    """``start`` schedules reconnecting; ``status == 'connected'`` means ready.

    A successful receipt requires a correlated API response containing an actual
    message_id. Multi-part sends stop on first failure and expose every attempted
    chunk receipt in the returned receipt's JSON detail. They are never retried
    automatically: timeout/disconnect may mean an unconfirmed platform delivery.
    """

    def __init__(
        self, config: NapcatConfig, bus: EventBus, storage: Storage,
        on_message: MessageHandler,
    ):
        super().__init__(bus, storage, on_message)
        self.config = config
        self.status = "stopped"
        self._socket: Any = None
        self._runner: asyncio.Task | None = None
        self._worker: asyncio.Task | None = None
        self._inbound_queue: asyncio.Queue[ChannelMessage] = asyncio.Queue(maxsize=128)
        self._pending: dict[str, asyncio.Future] = {}
        self._active_sends: set[asyncio.Task] = set()
        self._chat_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()
        self._request_timeout = 15.0
        self._max_message_chars = 2000
        self._last_heartbeat = 0.0
        self._stopping = False
        self.dropped_inbound = 0

    async def start(self) -> None:
        if self._runner and not self._runner.done():
            return
        if not self.config.enabled:
            self.status = "disabled"
            return
        self._stopping = False
        self.status = "connecting"
        self._worker = asyncio.create_task(self._dispatch_loop(), name="napcat-dispatch")
        self._runner = asyncio.create_task(self._connection_loop(), name="napcat-websocket")

    async def stop(self) -> None:
        self._stopping = True
        self.status = "stopped"
        self._fail_pending("channel stopped; delivery unconfirmed")
        tasks = [task for task in (self._runner, self._worker) if task and task is not asyncio.current_task()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self._socket is not None:
            await self._socket.close()
        self._socket = None
        self._runner = self._worker = None
        sends = [task for task in self._active_sends if task is not asyncio.current_task()]
        await asyncio.gather(*sends, return_exceptions=True)
        while not self._inbound_queue.empty():
            self._inbound_queue.get_nowait()
            self._inbound_queue.task_done()

    def _fail_pending(self, detail: str) -> None:
        for future in self._pending.values():
            if not future.done():
                future.set_result({"_error": detail})
        self._pending.clear()

    async def _connection_loop(self) -> None:
        minimum = max(0.01, self.config.reconnect_min)
        maximum = max(minimum, self.config.reconnect_max)
        backoff = minimum
        while not self._stopping:
            connected_at = 0.0
            try:
                headers = {"Authorization": f"Bearer {self.config.token}"} if self.config.token else {}
                header_arg = "additional_headers" if "additional_headers" in inspect.signature(websockets.connect).parameters else "extra_headers"
                async with websockets.connect(
                    self.config.ws_url, **{header_arg: headers},
                    open_timeout=10, close_timeout=2, ping_interval=20,
                    ping_timeout=20, max_queue=32, max_size=1024 * 1024,
                ) as socket:
                    self._socket = socket
                    self.status = "connected"
                    connected_at = self._last_heartbeat = time.monotonic()
                    await self._receive_loop(socket)
            except asyncio.CancelledError:
                raise
            except Exception:
                # Never expose exception strings: handshake errors can include
                # URLs, access tokens and authorization headers.
                pass
            finally:
                self._socket = None
                self._fail_pending("connection closed; delivery unconfirmed")
            if self._stopping:
                break
            self.status = "reconnecting"
            if connected_at and time.monotonic() - connected_at >= max(minimum, self.config.heartbeat_tolerance):
                backoff = minimum
            await asyncio.sleep(backoff)
            backoff = min(maximum, backoff * 2)

    async def _receive_loop(self, socket: Any) -> None:
        tolerance = max(0.01, self.config.heartbeat_tolerance)
        while not self._stopping:
            remaining = tolerance - (time.monotonic() - self._last_heartbeat)
            if remaining <= 0:
                raise TimeoutError("heartbeat expired")
            packet = await asyncio.wait_for(socket.recv(), timeout=remaining)
            try:
                event = json.loads(packet)
            except (ValueError, TypeError, UnicodeDecodeError):
                continue
            if not isinstance(event, dict):
                continue
            # Events cannot impersonate correlated API response envelopes.
            if "post_type" not in event and isinstance(event.get("echo"), str):
                future = self._pending.pop(event["echo"], None)
                if future and not future.done():
                    # Only protocol fields cross into delivery handling; an
                    # arbitrary server field cannot impersonate local errors.
                    future.set_result({key: event.get(key) for key in ("status", "retcode", "data")})
                continue
            if event.get("post_type") == "meta_event" and event.get("meta_event_type") == "heartbeat":
                self._last_heartbeat = time.monotonic()
                continue
            message = self._normalize(event)
            if message is None:
                continue
            try:
                self._inbound_queue.put_nowait(message)
            except asyncio.QueueFull:
                self.dropped_inbound += 1
                await self.bus.publish(Event(kind=EventKind.error, payload={
                    "channel": CHANNEL_QQ, "error": "inbound queue full",
                    "dropped_inbound": self.dropped_inbound,
                }))

    def _normalize(self, event: dict) -> ChannelMessage | None:
        if event.get("post_type") != "message":
            return None
        kind = event.get("message_type")
        if kind not in ("group", "private"):
            return None
        user = str(event.get("user_id", ""))
        self_id = str(event.get("self_id", ""))
        message_id = event.get("message_id")
        if not _ID.fullmatch(user) or user == self_id or type(message_id) not in (int, str) or str(message_id) == "":
            return None
        is_group = kind == "group"
        if is_group:
            group = str(event.get("group_id", ""))
            allowed = {str(value).removeprefix("g:") for value in self.config.allowed_groups}
            if not _ID.fullmatch(group) or group not in allowed:
                return None
            chat_id = f"g:{group}"
        else:
            if not self.config.allow_private:
                return None
            chat_id = f"u:{user}"
        parts = _segments(event.get("message"))
        text: list[str] = []
        addressed = False
        for part in parts:
            data = part.get("data")
            if not isinstance(data, dict):
                continue
            segment_type = part.get("type")
            if segment_type == "text":
                value = data.get("text", "")
                if isinstance(value, str):
                    text.append(value)
            elif segment_type == "at":
                target = str(data.get("qq", ""))
                if self_id and target == self_id:
                    addressed = True
                else:
                    text.append("[mention]")
            elif segment_type == "image":
                text.append("[image]")
            elif segment_type in ("record", "video", "file", "face", "reply", "forward"):
                text.append(f"[{segment_type}]")
        normalized = "".join(text).strip()
        command = _COMMAND.match(normalized)
        if is_group and not (addressed or command):
            return None
        if command:
            normalized = normalized[command.end():].strip()
        if not normalized:
            return None
        sender = event.get("sender")
        sender = sender if isinstance(sender, dict) else {}
        name = sender.get("card") or sender.get("nickname") or user
        raw = {key: event[key] for key in ("self_id", "message_id", "message_type", "group_id", "user_id") if key in event}
        timestamp = event.get("time")
        if type(timestamp) not in (int, float) or not 0 < timestamp < 1e12:
            timestamp = time.time()
        return ChannelMessage(
            channel=CHANNEL_QQ, chat_id=chat_id, sender_id=user,
            sender_name=str(name), text=normalized, is_group=is_group, ts=timestamp,
            # Global storage dedup index: include channel, account, conversation.
            msg_key=f"qq:in:{self_id}:{chat_id}:{message_id}", raw=raw,
        )

    async def _dispatch_loop(self) -> None:
        while not self._stopping:
            message = await self._inbound_queue.get()
            try:
                await self._dispatch(message)
            except asyncio.CancelledError:
                raise
            except Exception:
                payload = {
                    "channel": CHANNEL_QQ, "chat_id": message.chat_id,
                    "error": "inbound dispatch failed",
                }
                try:
                    await self._event(EventKind.error, payload)
                except Exception:
                    # Storage failure must not permanently kill the consumer.
                    await self.bus.publish(Event(kind=EventKind.error, payload=payload))
            finally:
                self._inbound_queue.task_done()

    async def _request(self, action: str, params: dict) -> dict:
        socket = self._socket
        if self.status != "connected" or socket is None:
            return {"_error": "channel disconnected"}
        echo = new_id("onebot")
        future = asyncio.get_running_loop().create_future()
        self._pending[echo] = future
        writer = asyncio.create_task(socket.send(json.dumps({"action": action, "params": params, "echo": echo}, ensure_ascii=False)))
        try:
            async with asyncio.timeout(self._request_timeout):
                await asyncio.wait((writer, future), return_when=asyncio.FIRST_COMPLETED)
                if future.done():
                    return future.result()
                await writer
                return await future
        except TimeoutError:
            return {"_error": "request timed out; delivery unconfirmed"}
        except asyncio.CancelledError:
            raise
        except Exception:
            return {"_error": "request failed; delivery unconfirmed"}
        finally:
            self._pending.pop(echo, None)
            if not writer.done():
                writer.cancel()
            await asyncio.gather(writer, return_exceptions=True)
            if not future.done():
                future.cancel()

    async def send(self, chat_id: str, text: str) -> DeliveryReceipt:
        if self._stopping or self.status in ("stopped", "disabled"):
            receipt = DeliveryReceipt(False, CHANNEL_QQ, chat_id, detail="channel stopped")
            await self._record_delivery(receipt, text)
            return receipt
        task = asyncio.create_task(self._send_serialized(chat_id, text))
        self._active_sends.add(task)
        try:
            return await task
        finally:
            self._active_sends.discard(task)

    async def _send_serialized(self, chat_id: str, text: str) -> DeliveryReceipt:
        lock = self._chat_locks.get(chat_id)
        if lock is None:
            lock = asyncio.Lock()
            self._chat_locks[chat_id] = lock
        async with lock:
            return await self._send_locked(chat_id, text)

    async def _send_locked(self, chat_id: str, text: str) -> DeliveryReceipt:
        kind, separator, target = chat_id.partition(":")
        invalid = not separator or kind not in ("g", "u") or not _ID.fullmatch(target)
        if invalid or not text:
            receipt = DeliveryReceipt(False, CHANNEL_QQ, chat_id, detail="invalid chat id" if invalid else "empty message")
            await self._record_delivery(receipt, text)
            return receipt
        chunks = [text[index:index + self._max_message_chars] for index in range(0, len(text), self._max_message_chars)]
        receipts: list[DeliveryReceipt] = []
        for chunk in chunks:
            params = {
                "group_id" if kind == "g" else "user_id": int(target),
                # Structured text prevents CQ injection, including at-all.
                "message": [{"type": "text", "data": {"text": chunk}}],
            }
            try:
                response = await self._request("send_group_msg" if kind == "g" else "send_private_msg", params)
            except asyncio.CancelledError:
                receipt = DeliveryReceipt(False, CHANNEL_QQ, chat_id, detail="send cancelled; delivery unconfirmed")
                await self._record_delivery(receipt, chunk)
                raise
            data = response.get("data")
            message_id = data.get("message_id") if isinstance(data, dict) else None
            ok = response.get("status") == "ok" and type(response.get("retcode")) is int and response["retcode"] == 0 and isinstance(message_id, (str, int)) and not isinstance(message_id, bool) and str(message_id) != ""
            detail = response.get("_error") or ("confirmed by OneBot" if ok else "OneBot rejected message or omitted message_id")
            receipt = DeliveryReceipt(ok, CHANNEL_QQ, chat_id, str(message_id) if ok else "", detail)
            receipts.append(receipt)
            await self._record_delivery(receipt, chunk)
            if not ok:
                break
        if len(chunks) == 1:
            return receipts[0]
        ok = len(receipts) == len(chunks) and all(receipt.ok for receipt in receipts)
        # A list of platform IDs is never presented as one platform message_id.
        return DeliveryReceipt(ok, CHANNEL_QQ, chat_id, detail=json.dumps({
            "chunks_total": len(chunks), "chunks_attempted": len(receipts),
            "receipts": [asdict(receipt) for receipt in receipts],
        }, ensure_ascii=False))
