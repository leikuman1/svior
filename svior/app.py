"""Personal hub composition shared by the native desktop and headless CLI."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import sys
import time
from copy import deepcopy
from dataclasses import asdict, replace
from pathlib import Path

from .bus import EventBus
from .config import McpServerConfig, PolicyRule, SviorConfig, _merge, dataclass_like
from .storage import Storage
from .sessions import session_route, web_session_id
from .types import ChannelMessage, Event, EventKind, MemoryLayer, TaskState, new_id, sha256_text, to_json

_SETTINGS_SECTIONS = {"llm", "feishu", "napcat", "mcp", "nodes", "embedding", "context", "identity",
                      "planner", "executor", "reviewer", "governance"}
_RESTART_FIELDS = {
    "embedding": {"enabled", "base_url", "api_key", "model", "concurrency", "request_timeout"},
    "feishu": {"enabled", "app_id", "app_secret"},
    "napcat": {"enabled", "ws_url", "token", "reconnect_min", "reconnect_max", "heartbeat_tolerance"},
}

logger = logging.getLogger(__name__)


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
        self.storage = Storage(self.data_dir / "svior.db")
        self._config_revision = 0
        self._saved_config = deepcopy(self.config)
        self._restart_required: list[str] = []
        self._embedding_start_base = (self.config.embedding.base_url or self.config.llm.base_url).rstrip("/")
        self.settings_secrets: set[str] = set()
        self.bus = EventBus(journal=self._persist_event)
        self.running = False
        self.ready = False
        self._subscriptions = []
        self._active_chats: set[asyncio.Task] = set()
        self._chat_slots = asyncio.Semaphore(4)
        self._chat_count = 0
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._tokens = 0
        self._prompt_tokens = 0
        self._cached_tokens = 0
        self._delivery_locks: dict[str, asyncio.Lock] = {}
        self._delivery_job = None
        self._settings_lock = asyncio.Lock()
        self._accept_lock = asyncio.Lock()
        self._chat_runs: dict[str, tuple[str, str]] = {}
        self._debounce_buffers: dict[tuple[str, str, str], list[ChannelMessage]] = {}
        self._debounce_timers: dict[tuple[str, str, str], asyncio.Task] = {}
        from .instance import InstanceLock
        self._instance = InstanceLock(self.data_dir / "svior.lock")
        self._started = False

    async def start(self):
        if self.running:
            return
        self._instance.acquire()
        self._started = True
        try:
            await self._start_services()
            self.ready = True
            from . import __version__
            logger.info("Application ready version=%s", __version__)
        except BaseException:
            self.ready = False
            logger.error("Application startup failed")
            await self.stop()
            raise

    async def _start_services(self):
        from .memory import MemoryStore
        from .governance import Governance
        from .runtime import McpManager, RuntimeEngine
        from .nodes import NodeRegistry
        from .orchestration import Orchestrator
        from .channels import FeishuChannel, LocalChannel, NapcatChannel
        from .context import ContextHub
        from .embedding import EmbeddingClient

        await self.storage.init()
        await self.storage.interrupt_chats()
        self.embedding = EmbeddingClient(self.config, self.bus)
        self.memory = MemoryStore(self.storage, self.bus,
                                  embedder=self.embedding if self.config.embedding.enabled else None)
        self.context = ContextHub(self.config, self.storage, self.memory, self.bus)
        await self.context.start()
        self.governance = Governance(self.config.governance, self.bus,
                                     feishu_admins=self.config.feishu.admin_users)
        self.mcp = McpManager(self.config.mcp, self.bus)
        self.nodes = NodeRegistry(self.config.nodes, self.bus, self.storage)
        self.orchestrator = Orchestrator(self.storage, self.bus, self._execute,
                                         workspace_root=self.data_dir / "workspaces",
                                         node_registry=self.nodes)
        self.nodes.add_online_hook(self.orchestrator.wake_waiting_node)
        self.engine = RuntimeEngine(self.config, self.bus, self.storage,
                                    memory=self.memory, governance=self.governance,
                                    context=self.context, orchestrator=self.orchestrator,
                                    mcp=self.mcp, nodes=self.nodes)
        self.local = LocalChannel(self.bus, self.storage, self._on_message)
        self.feishu = FeishuChannel(self.config.feishu, self.bus, self.storage,
                                    self._on_message, on_approval=self.resolve_approval)
        self.napcat = NapcatChannel(self.config.napcat, self.bus, self.storage, self._on_message)
        self._subscriptions.append(self.bus.subscribe(self._task_event, EventKind.task_state.value))
        self._subscriptions.append(self.bus.subscribe(self._approval_event, EventKind.approval_requested.value))
        self.running = True
        await self.local.start()
        await self.mcp.start()
        await self.nodes.start()
        await self.feishu.start()
        await self.napcat.start()
        await self.orchestrator.start()
        self._delivery_job = asyncio.create_task(self._reconcile_deliveries())
        await self.bus.publish(Event(EventKind.lifecycle, {"component": "svior", "state": "running"}))

    async def _persist_event(self, event: Event):
        runtime = event.session_id
        if not runtime and event.payload.get("channel") == "local":
            chat = event.payload.get("chat_id", "")
            if chat == "desktop":
                runtime = "local"
            elif chat.startswith("web:"):
                runtime = session_route(chat[4:])[1]
        sid = web_session_id(runtime)
        if sid:
            event.payload.setdefault("web_session_id", sid)
            event.session_id = runtime
        association = self._chat_runs.get(event.run_id or "") if not event.task_id else None
        if association:
            rid, sid = association
            event.payload.setdefault("request_id", rid)
            event.payload.setdefault("web_session_id", sid)
            if event.kind in {EventKind.approval_requested, EventKind.approval_resolved}:
                await self.storage.update_chat_request(rid,
                    "waiting_approval" if event.kind == EventKind.approval_requested else "running", event.run_id)
        if event.id is None:
            await self.storage.append_event(event)
        if event.kind == EventKind.llm_result:
            turn_usage = event.payload.get("usage") or {}
            self._tokens += int(turn_usage.get("total_tokens", 0) or 0)
            self._prompt_tokens += int(turn_usage.get("prompt_tokens", 0) or 0)
            self._cached_tokens += int(turn_usage.get("cached_tokens", 0) or 0)

    def _origin_rule(self, origin: dict, session: str):
        return self.governance.rule_for(origin.get("chat_id", "desktop"),
                                        origin.get("sender_id", "local-user"), session)

    async def _origin_scope(self, origin: dict, session: str):
        channel = origin.get("channel")
        if channel not in {"qq", "feishu"}:
            return session
        return await self.context.resolve_scope(ChannelMessage(
            channel=channel, chat_id=origin.get("chat_id", ""), sender_id=origin.get("sender_id", ""),
            text="", is_group=session.startswith(("qq:g:", "feishu:g:"))))

    async def _execute(self, **kwargs):
        return await self._raw_execute(**kwargs)

    async def _raw_execute(self, **kwargs):
        task_id = kwargs.get("task_id")
        task = await self.storage.get_task(task_id) if task_id else None
        origin = task.origin if task else {}
        session = kwargs.get("session_id", "local")
        rule = self._origin_rule(origin, session)
        kwargs["rule"] = rule
        kwargs["rules_revision"] = self.governance.rules_revision
        kwargs["context_scope"] = await self._origin_scope(origin, session)
        if task and origin.get("channel") == "local":
            kwargs["auto_local"] = True
        return await self.engine.run(**kwargs)

    async def _on_message(self, message: ChannelMessage):
        if not self.governance.inbound_allowed(message):
            return
        if self._chat_count >= 32:
            await self._send(message.channel, message.chat_id, "当前队列已满，请稍后重试。")
            return
        # Colleague-style rapid-fire message coalescing (debounce) for Feishu IM chats.
        stripped = message.text.strip()
        debounce_sec = float(getattr(self.config.feishu, "debounce_seconds", 0.0) or 0.0)
        if (message.channel == "feishu" and debounce_sec > 0
                and not stripped.startswith(("/approve ", "/deny ", "/task "))):
            key = (message.channel, message.chat_id, message.sender_id)
            self._debounce_buffers.setdefault(key, []).append(message)
            existing = self._debounce_timers.get(key)
            if existing is not None and not existing.done():
                existing.cancel()
            timer = asyncio.create_task(self._flush_debounced(key, debounce_sec))
            self._debounce_timers[key] = timer
            return
        self._schedule_message(message)

    def _schedule_message(self, message: ChannelMessage) -> None:
        self._chat_count += 1
        job = asyncio.create_task(self._handle_message(message))
        self._active_chats.add(job)
        job.add_done_callback(self._active_chats.discard)

    async def _flush_debounced(self, key: tuple[str, str, str], delay: float) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        items = self._debounce_buffers.pop(key, [])
        self._debounce_timers.pop(key, None)
        if not items or not self.running:
            return
        merged = items[-1]
        if len(items) > 1:
            combined_text = "\n".join(item.text.strip() for item in items if item.text.strip())
            merged = replace(merged, text=combined_text)
        self._schedule_message(merged)

    async def _handle_message(self, message: ChannelMessage):
        request_id = message.raw.get("request_id") if message.channel == "local" else None
        try:
            if message.channel == "local" and (message.chat_id == "desktop" or message.chat_id.startswith("web:")):
                session = session_route(message.chat_id[4:] if message.chat_id.startswith("web:") else "legacy")[1]
            else:
                session = self.governance.session_id_for(message)
            # Approval control must bypass both execution locks and occupied chat slots.
            if message.text.strip().startswith(("/approve ", "/deny ")):
                await self._respond(message, session)
                if request_id:
                    await self.storage.update_chat_request(request_id, "completed")
                return
            scope = await self.context.resolve_scope(message) if message.channel in {"qq", "feishu"} else session
            async with self._chat_slots:
                async with self._session_locks.setdefault(scope, asyncio.Lock()):
                    if request_id:
                        await self.storage.update_chat_request(request_id, "running")
                    await self._respond(message, session, scope)
                    if request_id:
                        await self.storage.update_chat_request(request_id, "completed")
        except asyncio.CancelledError:
            if request_id:
                await self.storage.update_chat_request(request_id, "interrupted", error="聊天已中断，请作为新请求重试。")
            raise
        except Exception as exc:
            error = f"处理失败（{type(exc).__name__}），请查看本地执行记录。"
            if request_id:
                await self.storage.update_chat_request(request_id, "failed", error=error)
            await self.bus.publish(Event(EventKind.error, {"component": "chat", "error": type(exc).__name__,
                "request_id": request_id}, session_id=session))
            await self._send(message.channel, message.chat_id, error,
                             association={"request_id": request_id} if request_id else None)
        finally:
            self._chat_count -= 1

    async def _respond(self, message: ChannelMessage, session: str, scope: str | None = None):
        text = message.text.strip()
        rule = self.governance.rule_for(message.chat_id, message.sender_id, session)
        if text.startswith(("/approve ", "/deny ")):
            if message.channel == "qq":
                if message.is_group or message.sender_id not in self.config.napcat.admin_users:
                    await self._send(message.channel, message.chat_id, "请使用管理员私聊或本地窗口处理审批。")
                    return
                request_id = text.split(maxsplit=1)[1].strip()
                request = next((r for r in self.engine.approvals.pending() if r.id == request_id), None)
                if request is None or request.session_id != session:
                    await self._send(message.channel, message.chat_id, "该审批不属于当前会话，请在本地窗口处理。")
                    return
            elif message.channel == "feishu":
                if message.is_group or message.sender_id not in self.config.feishu.admin_users:
                    await self._send(message.channel, message.chat_id, "请使用管理员私聊或审批卡片处理。")
                    return
            approved = await self.resolve_approval(text.split(maxsplit=1)[1].strip(), text.startswith("/approve "))
            await self._send(message.channel, message.chat_id, "已处理审批。" if approved else "审批不存在或已经过期。",
                association={"request_id": message.raw["request_id"]} if message.channel == "local" and message.raw.get("request_id") else None)
            return
        if text.startswith("/svior "):
            text = text[7:].strip()
        if text.startswith("/task "):
            if not rule.allow_task_spawn:
                await self._send(message.channel, message.chat_id, "当前会话没有创建后台任务的权限。",
                    association={"request_id": message.raw["request_id"]} if message.channel == "local" and message.raw.get("request_id") else None)
                return
            task = await self.orchestrator.submit(text[6:].strip(), origin={
                "channel": message.channel, "chat_id": message.chat_id, "sender_id": message.sender_id,
            }, session_id=session, mode="direct")
            if message.raw.get("request_id"):
                await self.storage.link_chat_task(message.raw["request_id"], task.id)
            await self._send(message.channel, message.chat_id, f"任务已排队：{task.id}",
                association={"request_id": message.raw.get("request_id"), "task_id": task.id} if message.channel == "local" else None)
            return
        rules_revision = self.governance.rules_revision
        workspace = self.data_dir / "workspaces" / sha256_text(session)[:16]
        await asyncio.to_thread(workspace.mkdir, parents=True, exist_ok=True)
        request_id = message.raw.get("request_id") if message.channel == "local" else None
        run_id = new_id("run")
        if request_id:
            await self.storage.update_chat_request(request_id, "running", run_id)
            self._chat_runs[run_id] = (request_id, web_session_id(session))
        try:
            is_local_web_chat = message.channel == "local" and request_id is not None
            result = await self.engine.run(text=text, session_id=session, context_scope=scope or session,
                                           workspace=str(workspace), rule=rule, run_id=run_id,
                                           include_history=True, record_context=True,
                                           auto_local=is_local_web_chat,
                                           rules_revision=rules_revision,
                                           stream_output=is_local_web_chat,
                                           request_id=request_id,
                                           task_origin={"channel": message.channel, "chat_id": message.chat_id, "sender_id": message.sender_id})
            reply = result.get("output") or result.get("error") or "未生成回复。"
            # Local and Feishu admin chats keep full markdown replies; untrusted remote chats obey cap.
            is_feishu_admin = (message.channel == "feishu" and not message.is_group
                               and message.sender_id in self.config.feishu.admin_users)
            body = str(reply) if (message.channel == "local" or is_feishu_admin) else str(reply)[:rule.max_reply_chars]
            await self._send(message.channel, message.chat_id, body,
                association={"request_id": request_id, "run_id": run_id} if request_id else None)
            if request_id:
                state = "completed" if result.get("ok") else "failed"
                if not self.running or asyncio.current_task().cancelling():
                    state = "interrupted"
                await self.storage.update_chat_request(request_id, state, run_id,
                    str(result.get("error", "")))
        finally:
            self._chat_runs.pop(run_id, None)

    async def _send(self, channel: str, chat_id: str, text: str, association: dict | None = None):
        if channel == "feishu":
            return await self.feishu.send(chat_id, text, association=association)
        if channel == "qq":
            return await self.napcat.send(chat_id, text)
        return await self.local.send(chat_id, text, association=association)

    async def _approval_event(self, event: Event):
        """Proactively push interactive approval cards to Feishu when enabled."""
        if not getattr(self, "feishu", None) or not self.config.feishu.enabled:
            return
        approval_id = str(event.payload.get("id") or "")
        if not approval_id:
            return
        pending = next((item for item in self.engine.approvals.pending() if item.id == approval_id), None)
        if pending is None:
            return
        session_id = str(pending.session_id or "")
        target_id = ""
        target_type = "chat_id"
        if session_id.startswith("feishu:u:"):
            open_id = session_id[len("feishu:u:"):]
            target_id, target_type = self.feishu.target_for_admin(open_id)
        elif session_id.startswith("feishu:g:"):
            target_id, target_type = session_id[len("feishu:g:"):], "chat_id"
        elif self.config.feishu.admin_users:
            target_id, target_type = self.feishu.target_for_admin(self.config.feishu.admin_users[0])
        if target_id:
            await self.feishu.send_approval_card(target_id, pending, receive_id_type=target_type)

    async def _task_event(self, event: Event):
        state = event.payload.get("to", event.payload.get("state", ""))
        if state not in ("accepted", "failed", "takeover", "cancelled"):
            return
        task_id = event.task_id or event.payload.get("task_id")
        if task_id:
            logger.info("Task finished task_id=%s state=%s", task_id, state)
            await self._deliver_task(task_id)

    async def _deliver_task(self, task_id: str):
        async with self._delivery_locks.setdefault(task_id, asyncio.Lock()):
            if await self.storage.kv_get(f"task-delivered:{task_id}"):
                return
            task = await self.storage.get_task(task_id)
            if task is None or task.state not in {TaskState.accepted, TaskState.failed, TaskState.takeover, TaskState.cancelled}:
                return
            pending_key = f"task-delivery-pending:{task_id}"
            pending = json.loads(await self.storage.kv_get(pending_key) or "{}")
            if pending.get("retry_at", 0) > time.time():
                return
            await self.storage.kv_set(pending_key, to_json({"retry_at": time.time() + 30, "state": "sending"}))
            origin = task.origin
            rule = self._origin_rule(origin, task.session_id or "local")
            output = task.result.get("output", task.result.get("error", ""))
            body = f"任务 {task.title or task.id}：{task.state.value}\n{output}"
            if origin.get("channel") == "qq":
                body = body[:rule.max_reply_chars]
            receipt = await self._send(origin.get("channel", "local"), origin.get("chat_id", "desktop"), body,
                association={"task_id": task.id, "delivery_key": f"task-result:{task.id}"})
            if receipt.ok:
                await self.storage.kv_set(f"task-delivered:{task_id}", to_json({"hash": sha256_text(body), "receipt": receipt}))
                # Quiet colleague push: also notify Feishu admin on terminal local tasks when Feishu is active.
                if (origin.get("channel", "local") == "local"
                        and getattr(self, "feishu", None)
                        and self.config.feishu.enabled
                        and self.config.feishu.admin_users):
                    admin_target, target_type = self.feishu.target_for_admin(self.config.feishu.admin_users[0])
                    await self.feishu.send(
                        admin_target,
                        body,
                        receive_id_type=target_type,
                        title=f"后台任务完成 · {task.title or task.id}",
                        association={"task_id": task.id, "delivery_key": f"feishu-notify:{task.id}"},
                    )
            scope = await self._origin_scope(origin, task.session_id or "local")
            await self.memory.summarize_task(task.id, body[:6000], scope=scope)

    async def _reconcile_deliveries(self):
        while self.running:
            try:
                offset = 0
                while self.running:
                    tasks = await self.storage.list_tasks(states=[TaskState.accepted, TaskState.failed,
                        TaskState.takeover, TaskState.cancelled], limit=100, offset=offset)
                    for task in tasks:
                        try:
                            await self._deliver_task(task.id)
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            await self.bus.publish(Event(EventKind.error, {"component": "delivery", "error": type(exc).__name__}))
                    if len(tasks) < 100:
                        break
                    offset += len(tasks)
            except asyncio.CancelledError:
                raise
            await asyncio.sleep(5)

    async def _session_output(self, item: dict) -> dict:
        activity = await self.storage.session_activity(item["runtime_session_id"], item["id"])
        pending = sum(r.session_id == item["runtime_session_id"] for r in self.engine.approvals.pending())
        return {**item, **activity, "pending_approvals": pending}

    async def list_sessions(self, cursor: str = "", limit: int = 30):
        page = await self.storage.list_sessions(cursor, limit)
        page["items"] = [await self._session_output(item) for item in page["items"]]
        return page

    async def get_session(self, session_id: str):
        return await self._session_output(await self.storage.get_session(session_id))

    async def create_session(self):
        return await self._session_output(await self.storage.create_session())

    async def rename_session(self, session_id: str, title: str):
        return await self._session_output(await self.storage.rename_session(session_id, title))

    async def session_messages(self, session_id: str, before: int = 0, limit: int = 50):
        session = await self.storage.get_session(session_id)
        return await self.storage.message_page("local", session["chat_id"], before, limit)

    async def session_requests(self, session_id: str):
        await self.storage.get_session(session_id)
        return {"items": await self.storage.chat_requests(session_id)}

    async def session_context_debug(self, session_id: str):
        session = await self.storage.get_session(session_id)
        scope = session["runtime_session_id"]
        data = await self.engine.context_debug.get(scope)
        return {"session_id": session_id, **data}

    @staticmethod
    def _task_output(task):
        return {**asdict(task), "web_session_id": web_session_id(task.session_id)}

    async def session_tasks(self, session_id: str, cursor: str = "", limit: int = 30):
        session = await self.storage.get_session(session_id)
        page = await self.storage.paged_tasks(session["runtime_session_id"], cursor, limit)
        page["items"] = [self._task_output(task) for task in page["items"]]
        return page

    async def all_tasks(self, cursor: str = "", limit: int = 30):
        page = await self.storage.paged_tasks(cursor=cursor, limit=limit)
        page["items"] = [self._task_output(task) for task in page["items"]]
        return page

    async def chat(self, text: str, session_id: str = "legacy", client_request_id: str = ""):
        if not isinstance(text, str) or not text.strip() or len(text) > 24000:
            raise ValueError("消息须为 1 到 24000 个字符")
        if not isinstance(client_request_id, str) or len(client_request_id) > 128 or any(ord(c) < 32 for c in client_request_id):
            raise ValueError("无效的请求 ID")
        session = await self.storage.get_session(session_id)
        client_request_id = client_request_id or new_id("client")
        # Shield the short acceptance + scheduling section: HTTP disconnect must
        # not leave a persisted accepted request stranded without its worker.
        operation = asyncio.create_task(self._accept_chat(text, session, client_request_id))
        try:
            return await asyncio.shield(operation)
        except asyncio.CancelledError:
            await operation
            raise

    async def _accept_chat(self, text: str, session: dict, client_request_id: str):
        async with self._accept_lock:
            if not self.running:
                raise ValueError("服务尚未启动")
            existing = await self.storage.get_chat_request_by_client(session["id"], client_request_id)
            if not existing and self._chat_count >= 32:
                raise ValueError("当前队列已满，请稍后重试")
            if not existing and not self.governance.inbound_allowed(ChannelMessage(
                    channel="local", chat_id=session["chat_id"], sender_id="local-user", text=text)):
                raise PermissionError("当前会话发送过于频繁或已被策略禁用")
            request, created = await self.storage.accept_chat(session["id"], text, client_request_id)
            if created:
                message = ChannelMessage(channel="local", chat_id=session["chat_id"], sender_id="local-user",
                    text=text, raw={"request_id": request["id"], "web_session_id": session["id"], "message_id": request["message_id"]})
                self._chat_count += 1
                job = asyncio.create_task(self._handle_message(message))
                self._active_chats.add(job)
                job.add_done_callback(self._active_chats.discard)
                await self.bus.publish(Event(EventKind.message_in,
                    {**asdict(message), **message.raw}, session_id=session["runtime_session_id"]))
            return {"ok": True, "message_id": request["message_id"], "request_id": request["id"],
                    "session_id": session["id"], "state": request["state"], "run_id": request["run_id"], "duplicate": not created}

    async def create_task(self, goal: str, title: str = "", acceptance=None,
                          dedupe_key: str = "", session_id: str = "legacy",
                          mode: str | None = None):
        session = await self.storage.get_session(session_id)
        if not isinstance(goal, str) or not goal.strip() or len(goal) > 24000:
            raise ValueError("目标须为 1 到 24000 个字符")
        if not isinstance(title, str) or len(title) > 120:
            raise ValueError("任务标题最长 120 字符")
        if not isinstance(dedupe_key, str) or len(dedupe_key) > 128:
            raise ValueError("无效的任务请求 ID")
        if mode is not None and mode not in {"direct", "verified"}:
            raise ValueError("任务模式仅支持 direct 或 verified")
        if acceptance is not None and (not isinstance(acceptance, list) or len(acceptance) > 100
                or any(not isinstance(x, str) or len(x) > 4000 for x in acceptance)):
            raise ValueError("无效的验收标准")
        resolved_mode = mode or ("verified" if acceptance else "direct")
        origin = {"channel": "local", "chat_id": session["chat_id"], "sender_id": "local-user", "mode": resolved_mode}
        if not self._origin_rule(origin, session["runtime_session_id"]).allow_task_spawn:
            raise PermissionError("当前策略禁止创建任务")
        # Preserve old keys for legacy, namespace new keys by immutable runtime scope.
        key = (f"web-task:{session_id}:{dedupe_key}" if session_id != "legacy" and dedupe_key else dedupe_key) or None
        task = await self.orchestrator.submit(goal, title=title, acceptance=acceptance,
                    origin=origin, session_id=session["runtime_session_id"], dedupe_key=key,
                    mode=resolved_mode)
        task_chat = task.origin.get("chat_id", "desktop" if session_id == "legacy" else None)
        if (task.session_id != session["runtime_session_id"] or task_chat != session["chat_id"]
                or task.origin.get("channel", "local") != "local"):
            raise ValueError("任务请求 ID 已用于其他来源")
        return self._task_output(task)

    async def task_details(self, task_id: str):
        details = await self.orchestrator.task_details(task_id)
        if details.get("task"):
            details["task"]["web_session_id"] = web_session_id(details["task"].get("session_id"))
        return details

    async def cancel_task(self, task_id: str):
        return await self.orchestrator.cancel(task_id)

    async def takeover_task(self, task_id: str):
        return await self.orchestrator.takeover(task_id)

    async def resolve_approval(self, request_id: str, allow: bool, *, web_session: str | None = None):
        if web_session is not None:
            _, scope = session_route(web_session)
            if not any(item.id == request_id and item.session_id == scope
                       for item in self.engine.approvals.pending()):
                return False
        result = self.engine.approvals.resolve(request_id, allow)
        return await result if asyncio.iscoroutine(result) else result

    async def bind_identity(self, channel: str, external_id: str, principal: str = "owner"):
        return await self.context.bind_identity(channel, external_id, principal)

    async def unbind_identity(self, channel: str, external_id: str):
        return await self.context.unbind_identity(channel, external_id)

    async def add_memory(self, content: str, layer: str = "preference"):
        return asdict(await self.memory.add(content, layer=MemoryLayer(layer), scope="local"))

    async def revoke_memory(self, memory_id: str):
        return await self.memory.revoke(memory_id)

    async def reload_mcp(self):
        if not hasattr(self, "mcp"):
            return {"enabled": False, "servers": [], "connected_servers": 0, "total_servers": 0, "total_tools": 0}
        return await self.mcp.reload(self.config.mcp)

    async def forget_node(self, node_id: str):
        if not hasattr(self, "nodes"):
            return False
        return await self.nodes.forget_node(node_id)

    async def generate_node_pairing(self, *, host_hint: str = ""):
        """Generate and persist a fresh high-entropy pairing token + pair_code."""
        import base64
        import secrets

        token = "svnode_" + secrets.token_urlsafe(24)
        async with self._settings_lock:
            revision = self._config_revision
        await self.save_settings({
            "_revision": revision,
            "nodes": {"enabled": True, "token": token},
        })
        payload: dict[str, object] = {"v": 1, "token": token}
        clean_host = (host_hint or "").strip()
        if clean_host.startswith(("http://", "https://")):
            payload["mode"] = "direct"
            payload["url"] = clean_host.rstrip("/")
        elif clean_host:
            payload["mode"] = "ssh"
            payload["ssh_host"] = clean_host
        encoded = base64.urlsafe_b64encode(
            json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        ).decode("ascii").rstrip("=")
        return {
            "ok": True,
            "token": token,
            "pair_code": f"svior-pair:{encoded}",
            "revision": self._config_revision,
        }

    def settings_view(self):
        return self._saved_config, self._config_revision, self._restart_required

    async def save_settings(self, patch: dict):
        if not isinstance(patch, dict):
            raise ValueError("设置载荷须为 JSON 对象")
        operation = asyncio.create_task(self._commit_settings(patch))
        try:
            return await asyncio.shield(operation)
        except asyncio.CancelledError:
            await operation
            raise

    async def _commit_settings(self, patch: dict):
        async with self._settings_lock:
            revision = patch.get("_revision", self._config_revision)
            if type(revision) is not int or revision != self._config_revision:
                raise ValueError("配置已更新，请重新载入后再保存")
            patch = {key: value for key, value in patch.items() if key != "_revision"}
            if patch.keys() - _SETTINGS_SECTIONS:
                raise ValueError("包含未知设置或仅能在启动时修改的字段")
            candidate = deepcopy(self._saved_config)
            self._validate_patch(candidate, patch)
            if "owner_id" in patch.get("identity", {}):
                raise ValueError("所有者不能在运行时修改")
            # Preserve existing MCP server secrets when omitted from UI patch.
            mcp_patch = patch.get("mcp")
            if isinstance(mcp_patch, dict) and isinstance(mcp_patch.get("servers"), list):
                existing_servers = {srv.name: srv for srv in self._saved_config.mcp.servers}
                merged_servers = []
                for item in mcp_patch["servers"]:
                    entry = dict(item)
                    prev = existing_servers.get(str(entry.get("name", "")))
                    if prev is not None:
                        if "auth_token" not in entry:
                            entry["auth_token"] = prev.auth_token
                        if "headers" not in entry:
                            entry["headers"] = dict(prev.headers)
                        if "env" not in entry:
                            entry["env"] = dict(prev.env)
                    merged_servers.append(entry)
                patch = {**patch, "mcp": {**mcp_patch, "servers": merged_servers}}
            _merge(candidate, patch)
            # Keep auto_mode aligned when caller switches the 3-tier permission mode.
            gov_patch = patch.get("governance") if isinstance(patch.get("governance"), dict) else {}
            if "mode" in gov_patch and "auto_mode" not in gov_patch:
                candidate.governance.auto_mode = candidate.governance.mode != "ask"
            self._validate_settings(candidate)
            old, new = self._saved_config.to_dict(), candidate.to_dict()
            changed = {section: {key: value for key, value in new[section].items()
                                 if old[section][key] != value} for section in patch}
            effective = {section: {key: value for key, value in values.items()
                                   if key not in _RESTART_FIELDS.get(section, ())}
                         for section, values in changed.items()}
            effective = {section: values for section, values in effective.items() if values}
            reloaded: list[str] = []
            if any(changed.values()):
                await asyncio.to_thread(candidate.save, self.config_path)
                # Rotate the redaction set before publishing config or making it effective.
                from .runtime.mcp_client import is_sensitive_key
                for config in (self._saved_config, candidate, self.config):
                    self.settings_secrets.update(filter(None, [config.llm.resolve_key(),
                        config.embedding.api_key, config.feishu.resolve_secret(), config.napcat.token,
                        config.nodes.resolve_token(),
                        config.planner.api_key, config.executor.api_key, config.reviewer.api_key]))
                    for srv in getattr(config.mcp, "servers", []) or []:
                        if srv.auth_token:
                            self.settings_secrets.add(srv.auth_token)
                        for h_key, h_val in (srv.headers or {}).items():
                            if h_val and is_sensitive_key(h_key):
                                self.settings_secrets.add(h_val)
                        for e_val in (srv.env or {}).values():
                            if e_val and len(e_val) >= 6 and not e_val.startswith("${"):
                                self.settings_secrets.add(e_val)
                _merge(self.config, effective)
                self._saved_config = candidate
                self._config_revision += 1
                governance = getattr(self, "governance", None)
                if governance:
                    governance.feishu_admins = self.config.feishu.admin_users
                    if "rules" in effective.get("governance", {}) or "mode" in effective.get("governance", {}):
                        governance.rules_revision += 1
                        self.engine.approvals.reject_pending()
                    if effective.get("governance"):
                        governance.auto_revision += 1
                if ("feishu" in effective and "admin_users" in effective["feishu"]
                        and hasattr(self, "engine")):
                    self.engine.approvals.reject_pending()
                if "napcat" in effective and "admin_users" in effective["napcat"] and hasattr(self, "engine"):
                    self.engine.approvals.reject_pending()
                if "mcp" in effective and hasattr(self, "mcp"):
                    await self.mcp.reload(self.config.mcp)
                    reloaded.append("mcp")
                if "nodes" in effective and hasattr(self, "nodes"):
                    self.nodes.config = self.config.nodes
                    reloaded.append("nodes")
            current = self.config.to_dict()
            pending = [f"{section}.{key}" for section, fields in _RESTART_FIELDS.items()
                       for key in fields if current[section][key] != new[section][key]]
            # The chat endpoint can change live, but inherited embeddings must
            # not silently switch providers while using the same vector index.
            embedding = current["embedding"]
            inherited_endpoint_changed = (embedding["enabled"] and not embedding["base_url"]
                and current["llm"]["base_url"].rstrip("/") != self._embedding_start_base)
            if inherited_endpoint_changed:
                pending.append("embedding.base_url (继承主模型)")
            if hasattr(self, "embedding"):
                self.embedding.waiting_for_restart = inherited_endpoint_changed
            self._restart_required = sorted(pending)
            result = {"ok": True, "revision": self._config_revision, "applied": sorted(effective),
                      "reloaded": reloaded, "restart_required": self._restart_required,
                      "message": "设置已保存，标注的字段将在服务重启后生效。" if self._restart_required
                                 else "设置已保存，后续操作立即使用新设置。"}
            if any(changed.values()):
                await self.bus.publish(Event(EventKind.config_updated,
                    {key: result[key] for key in ("revision", "applied", "restart_required")}))
            return result

    @classmethod
    def _validate_patch(cls, target, patch):
        for key, value in patch.items():
            if key not in target.__dataclass_fields__:
                raise ValueError("未知设置字段")
            sample = getattr(target, key)
            if dataclass_like(sample) and isinstance(value, dict):
                cls._validate_patch(sample, value)
            elif isinstance(sample, list) and isinstance(value, list) and len(value) <= 100:
                if key == "rules":
                    for rule in value:
                        if not isinstance(rule, dict):
                            raise ValueError("权限规则须为对象")
                        cls._validate_patch(PolicyRule(), rule)
                elif key == "servers":
                    for server in value:
                        if not isinstance(server, dict):
                            raise ValueError("MCP 服务配置须为对象")
                        cls._validate_patch(McpServerConfig(), server)
                elif any(type(item) is not str or len(item) > 4000 for item in value):
                    raise ValueError("设置列表需要有界文本")
            elif isinstance(sample, dict) and isinstance(value, dict) and len(value) <= 50:
                if any(type(k) is not str or len(k) > 200 or type(v) is not str or len(v) > 4000
                       for k, v in value.items()):
                    raise ValueError("映射配置需要有界键值文本")
            elif type(sample) is float and type(value) in (float, int) and abs(value) <= 10_000_000:
                continue
            elif type(sample) is int and type(value) is int and abs(value) <= 10_000_000:
                continue
            elif type(sample) is str and type(value) is str and len(value) <= 24000:
                continue
            elif type(sample) is bool and type(value) is bool:
                continue
            else:
                raise ValueError("设置字段类型不正确或超出范围")

    @staticmethod
    def _validate_settings(cfg):
        from urllib.parse import urlsplit
        for endpoint in [cfg.llm.base_url, cfg.embedding.base_url, cfg.planner.base_url,
                         cfg.executor.base_url, cfg.reviewer.base_url]:
            if endpoint:
                parsed = urlsplit(endpoint)
                if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
                    raise ValueError("模型接口需要有效的 http/https 地址")
        if urlsplit(cfg.napcat.ws_url).scheme not in {"ws", "wss"}:
            raise ValueError("NapCat 需要 ws/wss 地址")
        if not math.isfinite(cfg.feishu.debounce_seconds) or not (0 <= cfg.feishu.debounce_seconds <= 30):
            raise ValueError("飞书连发防抖间隔须在 0 到 30 秒之间")
        for value in [cfg.llm.request_timeout, cfg.embedding.request_timeout]:
            if not math.isfinite(value) or value <= 0:
                raise ValueError("时限和间隔必须为正有限数")
        for value in [cfg.llm.max_turns, cfg.embedding.concurrency, cfg.embedding.max_input_chars]:
            if value <= 0:
                raise ValueError("预算和循环上限必须大于零")
        if not (2048 <= cfg.llm.context_window <= 2_000_000):
            raise ValueError("模型上下文窗口须在 2,048 到 2,000,000 tokens 之间")
        if not (512 <= cfg.llm.compact_trigger_tokens < cfg.llm.context_window):
            raise ValueError("自动压缩阈值须大于等于 512 且小于上下文窗口上限")
        for value in asdict(cfg.context).values():
            if not isinstance(value, bool) and value < 0:
                raise ValueError("上下文预算不能为负")
        from .governance import PERMISSION_MODES, is_valid_tool_pattern
        if cfg.governance.mode not in PERMISSION_MODES:
            raise ValueError("权限模式仅支持 ask、auto 或 full_auto")
        for rule in cfg.governance.rules:
            if not (rule.match == "default" or rule.match.startswith(("session:", "user:", "group:"))):
                raise ValueError("权限规则需要 default/session:/user:/group: 选择器")
            for pattern in rule.allowed_tools + rule.denied_tools + rule.approval_tools:
                if not is_valid_tool_pattern(pattern):
                    raise ValueError("权限规则包含无效工具匹配模式")
            if rule.max_tokens <= 0 or rule.max_turns <= 0 or rule.max_reply_chars <= 0 or rule.rate_per_minute < 0:
                raise ValueError("权限预算无效")
        from .runtime.mcp_client import is_valid_server_name
        if not (0 <= cfg.mcp.lazy_schema_threshold <= 200):
            raise ValueError("MCP 按需加载阈值须在 0 到 200 之间")
        seen_servers: set[str] = set()
        for srv in cfg.mcp.servers:
            if not is_valid_server_name(srv.name):
                raise ValueError("MCP 服务名称仅允许字母、数字、下划线或连字符（1-32 字符）")
            if srv.name in seen_servers:
                raise ValueError("MCP 服务名称不能重复")
            seen_servers.add(srv.name)
            if srv.transport not in {"http", "stdio"}:
                raise ValueError("MCP 传输模式仅支持 http 或 stdio")
            if not math.isfinite(srv.timeout) or not (1 <= srv.timeout <= 120):
                raise ValueError("MCP 超时时间须在 1 到 120 秒之间")
            if srv.transport == "http":
                if srv.url:
                    parsed = urlsplit(srv.url)
                    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                        raise ValueError("MCP HTTP 服务需要有效的 http/https 地址")
                elif srv.enabled:
                    raise ValueError("启用的 MCP HTTP 服务必须填写接口地址")
            elif srv.enabled and not srv.command.strip():
                raise ValueError("启用的 MCP Stdio 服务必须填写启动命令")
        if not math.isfinite(cfg.nodes.rpc_timeout) or not (2 <= cfg.nodes.rpc_timeout <= 300):
            raise ValueError("边缘节点 RPC 超时须在 2 到 300 秒之间")
        if not math.isfinite(cfg.nodes.heartbeat_timeout) or not (10 <= cfg.nodes.heartbeat_timeout <= 600):
            raise ValueError("边缘节点心跳超时须在 10 到 600 秒之间")
        auto = cfg.governance.auto_policy
        if auto.max_auto_per_run <= 0 or auto.max_auto_per_minute <= 0:
            raise ValueError("自动权限次数上限必须大于零")

    async def snapshot(self):
        tasks = await self.storage.list_tasks(limit=100)
        terminal = {TaskState.accepted, TaskState.cancelled, TaskState.failed, TaskState.takeover}
        context = await self.context.snapshot("local")
        identity = await self.context.identity()
        identity.update(id=identity["uuid"], owner_id=identity["owner"], bindings=await self.context.list_bindings())
        mcp_summary = self.mcp.status_summary() if hasattr(self, "mcp") else {
            "enabled": False, "lazy_schema_threshold": self.config.mcp.lazy_schema_threshold,
            "connected_servers": 0, "total_servers": 0, "total_tools": 0, "servers": [],
        }
        nodes_summary = self.nodes.status_summary() if hasattr(self, "nodes") else {
            "enabled": False, "token_configured": False, "online_nodes": 0,
            "total_nodes": 0, "total_tools": 0, "nodes": [],
        }
        return json.loads(to_json({
            "status": {"running": self.running, "components": {"runtime": "ready" if self.config.llm.resolve_key() else "needs_api_key",
                       "feishu": self.feishu.status, "qq": self.napcat.status,
                       "mcp": f"{mcp_summary['connected_servers']}/{mcp_summary['total_servers']}" if mcp_summary["total_servers"] else "idle",
                       "nodes": f"{nodes_summary['online_nodes']}/{nodes_summary['total_nodes']}" if nodes_summary["total_nodes"] else "idle"},
                       "tasks_active": sum(t.state not in terminal for t in tasks), "token_total": self._tokens,
                       "prompt_tokens_total": self._prompt_tokens, "cached_tokens_total": self._cached_tokens,
                       "cache_hit_ratio": round(min(1.0, self._cached_tokens / self._prompt_tokens), 4) if self._prompt_tokens > 0 else 0.0},
            "identity": identity, "context": context, "embedding": self.embedding.status,
            "agents": {role: {"model": getattr(self.config, role).model or self.config.llm.model,
                               "max_turns": getattr(self.config, role).max_turns} for role in ("planner", "executor", "reviewer")},
            "tasks": tasks, "events": await self.storage.recent_events(limit=250),
            "approvals": self.engine.approvals.pending(),
            "memories": await self.storage.list_memories(scope="local", limit=200),
            "messages": await self.storage.recent_messages("local", "desktop", limit=100),
            "feishu_status": self.feishu.status_detail(),
            "mcp_status": mcp_summary,
            "nodes_status": nodes_summary,
            "napcat_status": self.napcat.status,
        }))

    async def export_events(self, path: str):
        events = await self.storage.recent_events(limit=10000)
        await asyncio.to_thread(Path(path).write_text, "\n".join(to_json(e) for e in events), encoding="utf-8")
        return {"ok": True, "count": len(events)}

    async def stop(self):
        self.ready = False
        if not self._started:
            return
        self.running = False
        logger.info("Application stopping")
        errors = []
        async def close_component(name, method):
            component = getattr(self, name, None)
            if component is not None:
                try:
                    await getattr(component, method)()
                except Exception as exc:
                    logger.error("Component shutdown failed: %s", name)
                    errors.append(exc)
        try:
            for timer in list(self._debounce_timers.values()):
                timer.cancel()
            if self._debounce_timers:
                await asyncio.gather(*self._debounce_timers.values(), return_exceptions=True)
            self._debounce_timers.clear()
            self._debounce_buffers.clear()
            await close_component("feishu", "stop")
            await close_component("napcat", "stop")
            await close_component("nodes", "stop")
            await close_component("mcp", "stop")
            if self._delivery_job:
                self._delivery_job.cancel()
                await asyncio.gather(self._delivery_job, return_exceptions=True)
            for job in list(self._active_chats):
                job.cancel()
            if self._active_chats:
                await asyncio.gather(*self._active_chats, return_exceptions=True)
            if self.storage._conn is not None:
                await self.storage.interrupt_chats()
            await close_component("orchestrator", "stop")
            await close_component("engine", "close")
            await close_component("bus", "drain")
            await close_component("embedding", "close")
            await close_component("local", "stop")
            for unsubscribe in self._subscriptions:
                unsubscribe()
            await close_component("bus", "close")
            await close_component("storage", "close")
        finally:
            self._instance.release()
            self._started = False
            logger.info("Application stopped")
        if errors:
            raise errors[0]
