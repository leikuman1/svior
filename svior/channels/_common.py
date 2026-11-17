"""Persistence and event contracts shared by channel adapters."""
from __future__ import annotations

import asyncio
from dataclasses import asdict
from typing import Awaitable, Callable

from ..bus import EventBus
from ..storage import Storage
from ..types import ChannelMessage, DeliveryReceipt, Event, EventKind, sha256_text

MessageHandler = Callable[[ChannelMessage], Awaitable[None]]


class ChannelPersistence:
    def __init__(self, bus: EventBus, storage: Storage, on_message: MessageHandler):
        self.bus = bus
        self.storage = storage
        self.on_message = on_message

    async def _event(self, kind: EventKind, payload: dict) -> None:
        event = Event(kind=kind, payload=payload, task_id=payload.get("task_id"), run_id=payload.get("run_id"))
        await self.storage.append_event(event)
        await self.bus.publish(event)

    async def _dispatch(self, message: ChannelMessage) -> None:
        inserted = await self.storage.add_message(
            message.channel, message.chat_id, message.sender_id, "in", message.text,
            msg_key=message.msg_key, raw=message.raw, ts=message.ts,
        )
        if not inserted:
            return
        await self._event(EventKind.message_in, {
            **asdict(message), "content_hash": sha256_text(message.text),
        })
        await self.on_message(message)

    async def _record_delivery(self, receipt: DeliveryReceipt, text: str, association: dict | None = None) -> None:
        # Complete journaling before cancellation can return control to a caller
        # that may close storage. This is bounded local persistence, no network.
        task = asyncio.create_task(self._write_delivery(receipt, text, association))
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            raise

    async def _write_delivery(self, receipt: DeliveryReceipt, text: str, association: dict | None = None) -> None:
        content_hash = sha256_text(text)
        payload = {
            "channel": receipt.channel, "chat_id": receipt.chat_id,
            "receipt": asdict(receipt), "content_hash": content_hash,
            **(association or {}),
        }
        await self.storage.add_receipt(
            receipt.channel, receipt.chat_id, content_hash,
            "delivered" if receipt.ok else "failed", asdict(receipt),
        )
        if receipt.ok:
            inserted = await self.storage.add_message(
                receipt.channel, receipt.chat_id, "self", "out", text,
                # Incoming platform replays need dedup; outgoing requests are
                # distinct attempts and IDs may collide across QQ accounts.
                raw=payload, ts=receipt.ts, msg_key=(association or {}).get("delivery_key", ""),
                **{k: v for k, v in (association or {}).items() if k in {"request_id", "task_id", "run_id"}},
            )
            if inserted:
                await self._event(EventKind.message_out, {**payload, "text": text})
        await self._event(EventKind.delivery, payload)
