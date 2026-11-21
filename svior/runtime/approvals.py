"""In-process, expiring approvals. Nothing is allowed by timeout or shutdown."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from ..types import ApprovalRequest


class ApprovalManager:
    def __init__(self, ttl: float = 120.0):
        self.ttl = ttl
        self._pending: dict[str, tuple[ApprovalRequest, asyncio.Future]] = {}
        self._closed = False

    def pending(self) -> list[ApprovalRequest]:
        return [request for request, future in self._pending.values() if not future.done()]

    def resolve(self, id: str, allow: bool) -> bool:
        item = self._pending.get(id)
        if item is None or item[1].done():
            return False
        request, future = item
        request.resolved = True
        request.decision = "allow" if allow else "deny"
        future.set_result(bool(allow))
        return True

    async def request(self, request: ApprovalRequest,
                      notify: Callable[[], Awaitable[None]]) -> bool:
        if self._closed:
            return False
        future = asyncio.get_running_loop().create_future()
        self._pending[request.id] = (request, future)
        try:
            await notify()
            try:
                return await asyncio.wait_for(asyncio.shield(future), max(.01, min(self.ttl, 600)))
            except asyncio.TimeoutError:
                return False
        finally:
            request.resolved = True
            if request.decision is None:
                request.decision = "deny"
            if not future.done():
                future.cancel()
            self._pending.pop(request.id, None)

    def reject_pending(self) -> None:
        for id in list(self._pending):
            self.resolve(id, False)

    def close(self) -> None:
        self._closed = True
        self.reject_pending()
