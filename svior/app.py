"""Application composition shared by the native desktop and headless CLI."""
from __future__ import annotations

import asyncio
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path

from .bus import EventBus
from .config import SviorConfig, _merge, sys_exe_dir
from .storage import Storage
from .types import ChannelMessage, Event, EventKind, MemoryLayer, TaskState, sha256_text, to_json


class SviorApp:
    def __init__(self, config_path: str | None = None):
        if getattr(sys, "frozen", False):
            base = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "svior"
        else:
            base = Path.cwd() / "data"
        self.config_path = Path(config_path) if config_path else base / "svior.json"
        self.config = SviorConfig.load(self.config_path)
        if not config_path:
            self.config.data_dir = str(base)
        self.data_dir = self.config.resolve_data_dir()
        self.bus = EventBus()
        self.storage = Storage(self.data_dir / "svior.db")
        self.running = False
        self._subscriptions = []
        self._active_chats: set[asyncio.Task] = set()
        self._chat_slots = asyncio.Semaphore(4)
        self._chat_count = 0
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._tokens = 0
        self._delivery_locks: dict[str, asyncio.Lock] = {}

    async def start(self):
        if self.running:
            return
        from .memory import MemoryStore
        from .governance import Governance
        from .runtime import RuntimeEngine
        from .orchestration import Orchestrator
        from .channels import LocalChannel, NapcatChannel

        await self.storage.init()
        self._subscriptions.append(self.bus.subscribe(self._persist_event))
        self.memory = MemoryStore(self.storage, self.bus)
        self.governance = Governance(self.config.governance, self.bus)
        self.engine = RuntimeEngine(self.config, self.bus, self.storage,
                                    memory=self.memory, governance=self.governance)
        self.orchestrator = Orchestrator(self.storage, self.bus, self._execute,
                                         workspace_root=self.data_dir / "workspaces")
        self.local = LocalChannel(self.bus, self.storage, self._on_message)
        self.napcat = NapcatChannel(self.config.napcat, self.bus, self.storage, self._on_message)
        self._subscriptions.append(self.bus.subscribe(self._task_event, EventKind.task_state.value))
        self.running = True
        await self.local.start()
        await self.napcat.start()
        await self.orchestrator.start()
        await self.bus.publish(Event(EventKind.lifecycle, {"component": "svior", "state": "running"}))

    async def _persist_event(self, event: Event):
        # Subsystems that journal synchronously assign id before publication.
        if event.id is None:
            await self.storage.append_event(event)
        if event.kind == EventKind.llm_result:
            usage = event.payload.get("usage", {})
            self._tokens += int(usage.get("total_tokens", 0) or 0)

    async def _execute(self, **kwargs):
        task_id = kwargs.get("task_id")
        task = await self.storage.get_task(task_id) if task_id else None
        if task and task.origin.get("channel") == "qq":
            origin = task.origin
            rule = self.governance.rule_for(origin["chat_id"], origin["sender_id"], task.session_id or "")
            kwargs["rule"] = rule
        else:
            kwargs["rule"] = self.governance.rule_for("desktop", "local-user", kwargs.get("session_id", "local"))
        return await self.engine.run(**kwargs)

    async def _on_message(self, message: ChannelMessage):
        if not self.governance.inbound_allowed(message):
            return
        if self._chat_count >= 32:
            await self._send(message.channel, message.chat_id, "当前队列已满，请稍后重试。")
            return
        self._chat_count += 1
        job = asyncio.create_task(self._handle_message(message))
        self._active_chats.add(job)
        job.add_done_callback(self._active_chats.discard)

    async def _handle_message(self, message: ChannelMessage):
        try:
            async with self._chat_slots:
                session = "local" if message.channel == "local" else self.governance.session_id_for(message)
                lock = self._session_locks.setdefault(session, asyncio.Lock())
                async with lock:
                    await self._respond(message, session)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self.bus.publish(Event(EventKind.error, {"component": "chat", "error": type(exc).__name__}))
            await self._send(message.channel, message.chat_id, "处理失败，请查看本地执行记录。")
        finally:
            self._chat_count -= 1

    async def _respond(self, message: ChannelMessage, session: str):
        text = message.text.strip()
        rule = self.governance.rule_for(message.chat_id, message.sender_id, session)
        if text.startswith("/approve ") or text.startswith("/deny "):
            if message.channel == "qq":
                # Group conversations are shared identities; never grant private approvals there.
                if message.is_group or message.sender_id not in self.config.napcat.admin_users:
                    await self._send(message.channel, message.chat_id, "请使用管理员私聊或本地窗口处理审批。")
                    return
                request_id = text.split(maxsplit=1)[1].strip()
                requests = self.engine.approvals.pending()
                request = next((r for r in requests if r.id == request_id), None)
                if request is None or request.session_id != session:
                    await self._send(message.channel, message.chat_id, "该审批不属于当前会话，请在本地窗口处理。")
                    return
            approved = await self.resolve_approval(text.split(maxsplit=1)[1].strip(), text.startswith("/approve "))
            await self._send(message.channel, message.chat_id, "已处理审批。" if approved else "审批不存在或已经过期。")
            return
        for prefix in ("/svior ",):
            if text.startswith(prefix):
                text = text[len(prefix):].strip()
        if text.startswith("/task "):
            if not rule.allow_task_spawn:
                await self._send(message.channel, message.chat_id, "当前会话没有创建后台任务的权限。")
                return
            task = await self.orchestrator.submit(text[6:].strip(), origin={
                "channel": message.channel, "chat_id": message.chat_id, "sender_id": message.sender_id,
            }, session_id=session)
            await self._send(message.channel, message.chat_id, f"任务已排队：{task.id}")
            return
        workspace = self.data_dir / "workspaces" / sha256_text(session)[:16]
        await asyncio.to_thread(workspace.mkdir, parents=True, exist_ok=True)
        result = await self.engine.run(text=text, session_id=session,
                                       workspace=str(workspace), rule=rule)
        reply = result.get("output") or result.get("error") or "未生成回复。"
        await self._send(message.channel, message.chat_id, str(reply)[:rule.max_reply_chars])

    async def _send(self, channel: str, chat_id: str, text: str):
        return await (self.napcat if channel == "qq" else self.local).send(chat_id, text)

    async def _task_event(self, event: Event):
        state = event.payload.get("to", event.payload.get("state", ""))
        if state not in (TaskState.accepted.value, TaskState.failed.value, TaskState.takeover.value):
            return
        task_id = event.task_id or event.payload.get("task_id")
        if not task_id:
            return
        async with self._delivery_locks.setdefault(task_id, asyncio.Lock()):
            if await self.storage.kv_get(f"task-delivered:{task_id}"):
                return
            task = await self.storage.get_task(task_id)
            if task is None:
                return
            output = task.result.get("output", task.result.get("error", ""))
            body = f"任务 {task.title or task.id}：{task.state.value}\n{output}"
            origin = task.origin
            receipt = await self._send(origin.get("channel", "local"), origin.get("chat_id", "desktop"), body[:12000])
            if receipt.ok:
                await self.storage.kv_set(f"task-delivered:{task_id}", to_json({"hash": sha256_text(body), "receipt": receipt}))
            await self.memory.summarize_task(task.id, body[:6000], scope=task.session_id or "local")

    async def chat(self, text: str):
        if not text.strip():
            return
        if len(text) > 24000:
            raise ValueError("消息最长 24000 字符")
        await self.local.receive(text)

    async def create_task(self, goal: str, title: str = "", acceptance=None):
        if not goal.strip():
            raise ValueError("请填写目标")
        return asdict(await self.orchestrator.submit(goal, title=title, acceptance=acceptance,
                             origin={"channel": "local", "chat_id": "desktop", "sender_id": "local-user"}, session_id="local"))

    async def cancel_task(self, task_id: str):
        return await self.orchestrator.cancel(task_id)

    async def takeover_task(self, task_id: str):
        return await self.orchestrator.takeover(task_id)

    async def resolve_approval(self, request_id: str, allow: bool):
        result = self.engine.approvals.resolve(request_id, allow)
        return await result if asyncio.iscoroutine(result) else result

    async def add_memory(self, content: str, layer: str = "preference"):
        return asdict(await self.memory.add(content, layer=MemoryLayer(layer), scope="local"))

    async def revoke_memory(self, memory_id: str):
        return await self.memory.revoke(memory_id)

    async def save_settings(self, patch: dict):
        # Desktop only: do not expose arbitrary filesystem/governance settings through UI.
        filtered = {k: v for k, v in patch.items() if k in ("llm", "napcat") and isinstance(v, dict)}
        candidate = SviorConfig()
        _merge(candidate, self.config.to_dict())
        _merge(candidate, filtered)
        from urllib.parse import urlparse
        if urlparse(candidate.llm.base_url).scheme not in ("http", "https"):
            raise ValueError("模型接口需要 http/https 地址")
        if urlparse(candidate.napcat.ws_url).scheme not in ("ws", "wss"):
            raise ValueError("NapCat 需要 ws/wss 地址")
        # Persist first; changed settings apply after restart to avoid racing active runs.
        await asyncio.to_thread(candidate.save, self.config_path)
        return {"ok": True, "message": "设置已保存，重启 svior 后生效。", "restart_required": True}

    async def snapshot(self):
        tasks = await self.storage.list_tasks(limit=100)
        terminal = {TaskState.accepted, TaskState.cancelled, TaskState.failed, TaskState.takeover}
        return json.loads(to_json({
            "status": {"running": self.running, "components": {"runtime": "ready" if self.config.llm.resolve_key() else "needs_api_key", "qq": self.napcat.status},
                       "tasks_active": sum(t.state not in terminal for t in tasks), "token_total": self._tokens},
            "tasks": tasks,
            "events": await self.storage.recent_events(limit=250),
            "approvals": self.engine.approvals.pending(),
            "memories": await self.storage.list_memories(scope="local", limit=200),
            "messages": await self.storage.recent_messages("local", "desktop", limit=100),
            "napcat_status": self.napcat.status,
        }))

    async def export_events(self, path: str):
        events = await self.storage.recent_events(limit=10000)
        await asyncio.to_thread(Path(path).write_text, "\n".join(to_json(e) for e in events), encoding="utf-8")
        return {"ok": True, "count": len(events)}

    async def stop(self):
        if not self.running:
            return
        self.running = False
        await self.napcat.stop()
        for job in list(self._active_chats):
            job.cancel()
        if self._active_chats:
            await asyncio.gather(*self._active_chats, return_exceptions=True)
        await self.orchestrator.stop()
        await self.engine.close()
        await self.bus.drain()
        await self.local.stop()
        for unsubscribe in self._subscriptions:
            unsubscribe()
        await self.bus.close()
        await self.storage.close()
