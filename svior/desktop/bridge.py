"""Qt/asyncio boundary. No application work runs on the GUI thread."""
from __future__ import annotations

import asyncio
import dataclasses
import inspect
import threading
import uuid
from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QObject, QThread, QTimer, Signal, Slot


class _RuntimeThread(QThread):
    ready = Signal(dict)
    completed = Signal(str, str, object)
    failed = Signal(str, str, str)
    snapshot = Signal(dict)

    def __init__(self, factory: Callable[[], Any], parent: QObject):
        super().__init__(parent)
        self.factory = factory
        self.loop: asyncio.AbstractEventLoop | None = None
        self.app: Any = None
        self.stop_event: asyncio.Event | None = None
        self.closing = threading.Event()
        self.accepting = threading.Event()
        self.pending: set[asyncio.Task] = set()
        self.secrets: list[str] = []
        self.snapshot_pending = False

    def run(self) -> None:
        asyncio.run(self._lifecycle())

    async def _call(self, method: str, *args: Any, **kwargs: Any) -> Any:
        value = getattr(self.app, method)(*args, **kwargs)
        return await value if inspect.isawaitable(value) else value

    def _safe_error(self, exc: Exception) -> str:
        text = str(exc)
        for secret in self.secrets:
            if secret:
                text = text.replace(secret, "[已隐藏]")
        # HTTP errors may embed arbitrary request bodies. Keep UI errors useful
        # without forwarding provider responses or typed credentials.
        if any(word in text.lower() for word in ("authorization", "api_key", "bearer", "token=")):
            return f"{type(exc).__name__}：操作失败，请检查连接与配置。"
        return text[:350] or type(exc).__name__

    async def _lifecycle(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.stop_event = asyncio.Event()
        try:
            self.app = self.factory()
            cfg = self.app.config
            public = dataclasses.asdict(cfg)
            for section in ("llm", "napcat", "embedding", "planner", "executor", "reviewer"):
                values = public.get(section, {})
                for key in ("api_key", "token"):
                    secret = values.pop(key, None)
                    if secret is not None:
                        values[f"{key}_configured"] = bool(secret)
                        if secret:
                            self.secrets.append(secret)
            self.ready.emit(public)
            if self.closing.is_set():
                return
            starting = asyncio.create_task(self._call("start"))
            stopping = asyncio.create_task(self.stop_event.wait())
            try:
                await asyncio.wait((starting, stopping), return_when=asyncio.FIRST_COMPLETED)
                if self.closing.is_set():
                    starting.cancel()
                    await asyncio.gather(starting, return_exceptions=True)
                    return
                await starting
                self.accepting.set()
                await self.stop_event.wait()
            finally:
                stopping.cancel()
                await asyncio.gather(stopping, return_exceptions=True)
        except Exception as exc:
            self.failed.emit("", "start", self._safe_error(exc))
        finally:
            self.accepting.clear()
            for task in tuple(self.pending):
                task.cancel()
            if self.pending:
                await asyncio.gather(*self.pending, return_exceptions=True)
            if self.app is not None:
                try:
                    await asyncio.wait_for(self._call("stop"), timeout=12)
                except Exception as exc:
                    self.failed.emit("", "stop", self._safe_error(exc))
            self.loop = None

    async def dispatch(self, token: str, method: str, args: tuple, kwargs: dict) -> None:
        task = asyncio.current_task()
        self.pending.add(task)
        try:
            if method == "save_settings":
                for section, key in (("llm", "api_key"), ("napcat", "token"), ("embedding", "api_key"), ("planner", "api_key"), ("executor", "api_key"), ("reviewer", "api_key")):
                    secret = args[0].get(section, {}).get(key)
                    if secret:
                        self.secrets.append(secret)
            result = await self._call(method, *args, **kwargs)
            if isinstance(result, dict) and result.get("ok") is False:
                raise ValueError(str(result.get("error") or result.get("message") or "操作未生效。"))
            if method == "snapshot":
                self.snapshot.emit(result)
            else:
                # Mutations only acknowledge success. Explicit task inspection
                # returns data to the UI's redacted text renderer.
                acknowledgement = None
                if method == "save_settings" and isinstance(result, dict):
                    acknowledgement = {"restart_required": bool(result.get("restart_required"))}
                elif method == "task_details" and isinstance(result, dict):
                    acknowledgement = result
                if result is False:
                    raise ValueError("操作未生效，对象可能已结束或不存在。")
                self.completed.emit(token, method, acknowledgement)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            self.failed.emit(token, method, self._safe_error(exc))
        finally:
            self.pending.discard(task)
            if method == "snapshot":
                self.snapshot_pending = False

    def request_stop(self) -> None:
        # Single-use: once shutdown is requested no further GUI actions are accepted.
        self.closing.set()
        self.accepting.clear()
        loop = self.loop
        if loop is not None and not loop.is_closed() and self.stop_event is not None:
            loop.call_soon_threadsafe(self.stop_event.set)


class DesktopBridge(QObject):
    """Submit named facade operations and receive queued Qt signals.

    ``app_factory`` is invoked inside the worker. Facade methods can be async
    or synchronous, but synchronous methods must remain cheap to the event loop.
    """

    ready = Signal(dict)
    completed = Signal(str, str, object)
    failed = Signal(str, str, str)
    snapshot = Signal(dict)
    stopped = Signal()

    def __init__(self, app_factory: Callable[[], Any], parent: QObject | None = None):
        super().__init__(parent)
        self.worker = _RuntimeThread(app_factory, self)
        self.worker.ready.connect(self.ready)
        self.worker.completed.connect(self.completed)
        self.worker.failed.connect(self.failed)
        self.worker.snapshot.connect(self.snapshot)
        self.worker.finished.connect(self.stopped)

    def start(self) -> None:
        self.worker.start()

    def submit(self, method: str, *args: Any, **kwargs: Any) -> str:
        token = uuid.uuid4().hex
        worker = self.worker
        if worker.closing.is_set() or not worker.accepting.is_set() or worker.loop is None:
            QTimer.singleShot(0, lambda: self.failed.emit(token, method, "运行时尚未就绪，请稍候重试。"))
            return token
        try:
            asyncio.run_coroutine_threadsafe(worker.dispatch(token, method, args, kwargs), worker.loop)
        except RuntimeError:
            QTimer.singleShot(0, lambda: self.failed.emit(token, method, "运行时正在退出，操作已取消。"))
        return token

    @Slot()
    def poll(self) -> None:
        if self.worker.accepting.is_set() and not self.worker.closing.is_set() and not self.worker.snapshot_pending:
            self.worker.snapshot_pending = True
            self.submit("snapshot")

    @Slot()
    def shutdown(self) -> None:
        self.worker.request_stop()
