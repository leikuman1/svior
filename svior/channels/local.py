"""Desktop channel: acceptance into durable local history is its receipt."""
from __future__ import annotations

from ..types import CHANNEL_LOCAL, ChannelMessage, DeliveryReceipt, new_id
from ._common import ChannelPersistence


class LocalChannel(ChannelPersistence):
    status = "stopped"

    async def start(self) -> None:
        self.status = "connected"

    async def stop(self) -> None:
        self.status = "stopped"

    async def receive(
        self, text: str, sender_id: str = "local-user", chat_id: str = "desktop",
    ) -> None:
        if self.status != "connected":
            raise RuntimeError("local channel is not started")
        await self._dispatch(ChannelMessage(
            channel=CHANNEL_LOCAL, chat_id=chat_id, sender_id=sender_id,
            text=text, msg_key=new_id("local-in"),
        ))

    async def send(self, chat_id: str, text: str, *, association: dict | None = None) -> DeliveryReceipt:
        connected = self.status == "connected"
        receipt = DeliveryReceipt(
            ok=connected, channel=CHANNEL_LOCAL, chat_id=chat_id,
            msg_id=new_id("local-out") if connected else "",
            detail="stored locally" if connected else "local channel is not started",
        )
        await self._record_delivery(receipt, text, association)
        return receipt
