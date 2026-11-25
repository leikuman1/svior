"""In-process async event bus.

- Topics are ``EventKind`` values (plus ``"*"`` wildcards).
- Each subscriber gets a bounded queue; overflow drops the oldest event and
  counts the drop (observability), so a slow UI can never stall the runtime.
- A small ring buffer keeps recent events for late joiners (UI reconnect).
"""
from __future__ import annotations

import asyncio
import collections
from typing import Any, Awaitable, Callable, Optional

from .types import Event, EventKind

Handler = Callable[[Event], Awaitable[None]]


class _Subscriber:
    __slots__ = ("handler", "queue", "patterns", "dropped", "task")

    def __init__(self, handler: Handler, patterns: tuple[str, ...], maxlen: int):
        self.handler = handler
        self.queue: asyncio.Queue[Optional[Event]] = asyncio.Queue(maxsize=maxlen)
        self.patterns = patterns
        self.dropped = 0
        self.task: Optional[asyncio.Task] = None


class EventBus:
    def __init__(self, queue_maxlen: int = 512, history_size: int = 1000, journal: Handler | None = None):
        self._subs: list[_Subscriber] = []
        self._queue_maxlen = queue_maxlen
        self._history: collections.deque[Event] = collections.deque(maxlen=history_size)
        self._history_size = history_size
        self._closed = False
        self._journal = journal

    # -- publish ---------------------------------------------------------
    def _fanout(self, event: Event) -> None:
        """Enqueue an event to all matching subscribers without blocking."""
        for sub in self._subs:
            if not self._match(sub, event):
                continue
            try:
                sub.queue.put_nowait(event)
            except asyncio.QueueFull:
                # drop oldest, enqueue newest: runtime never blocks on UI
                try:
                    sub.queue.get_nowait()
                    sub.queue.task_done()
                except asyncio.QueueEmpty:
                    pass
                sub.dropped += 1
                try:
                    sub.queue.put_nowait(event)
                except asyncio.QueueFull:
                    pass

    async def publish(self, event: Event) -> None:
        if self._closed:
            return
        if self._journal is not None:
            await self._journal(event)
        self._history.append(event)
        self._fanout(event)

    def publish_ephemeral(self, event: Event) -> None:
        """Deliver live events (e.g. streamed tokens) without journaling or history bloat."""
        if self._closed:
            return
        self._fanout(event)

    def publish_nowait(self, event: Event) -> None:
        """Fire-and-forget publish from sync code running inside the loop."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        loop.create_task(self.publish(event))

    @staticmethod
    def _match(sub: _Subscriber, event: Event) -> bool:
        if "*" in sub.patterns:
            return True
        return event.kind.value in sub.patterns

    # -- subscribe --------------------------------------------------------
    def subscribe(self, handler: Handler, *patterns: str) -> Callable[[], None]:
        """Returns an unsubscribe function."""
        pats = patterns or ("*",)
        sub = _Subscriber(handler, tuple(pats), self._queue_maxlen)
        self._subs.append(sub)
        sub.task = asyncio.get_running_loop().create_task(self._pump(sub))

        def _unsub() -> None:
            self._unsubscribe(sub)

        return _unsub

    def subscribe_queue(self, *patterns: str) -> tuple[asyncio.Queue, Callable[[], None]]:
        """Subscribe by receiving an event queue directly (no handler task)."""
        pats = patterns or ("*",)
        sub = _Subscriber(None, tuple(pats), self._queue_maxlen)  # type: ignore[arg-type]
        self._subs.append(sub)

        def _unsub() -> None:
            self._unsubscribe(sub)

        return sub.queue, _unsub

    async def _pump(self, sub: _Subscriber) -> None:
        while True:
            event = await sub.queue.get()
            if event is None:  # poison pill on close
                break
            try:
                await sub.handler(event)
            except Exception:
                import traceback

                traceback.print_exc()
            finally:
                sub.queue.task_done()

    async def drain(self) -> None:
        """Wait for handler subscribers to finish already queued events."""
        await asyncio.gather(*(s.queue.join() for s in self._subs if s.task and not s.task.done()))

    def _unsubscribe(self, sub: _Subscriber) -> None:
        if sub in self._subs:
            self._subs.remove(sub)
        if sub.task:
            sub.task.cancel()

    # -- introspection -----------------------------------------------------
    def history(self, limit: int = 100, kind: Optional[EventKind] = None) -> list[Event]:
        items = list(self._history)
        if kind is not None:
            items = [e for e in items if e.kind == kind]
        return items[-limit:]

    def dropped_counts(self) -> dict[int, int]:
        return {id(s): s.dropped for s in self._subs}

    async def close(self) -> None:
        self._closed = True
        for sub in list(self._subs):
            if sub.task:
                sub.task.cancel()
        self._subs.clear()
