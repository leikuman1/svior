"""Personal hub composition shared by the native desktop and headless CLI."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import sys
import time
from dataclasses import asdict, replace
from pathlib import Path

from .bus import EventBus
from .config import SviorConfig, _merge
from .storage import Storage
from .types import ChannelMessage, Event, EventKind, MemoryLayer, TaskState, sha256_text, to_json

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
        self.bus = EventBus(journal=self._persist_event)
        self.running = False
        self.ready = False
        self._subscriptions = []
        self._active_chats: set[asyncio.Task] = set()
        self._chat_slots = asyncio.Semaphore(4)
        self._chat_count = 0
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._tokens = 0
        self._delivery_locks: dict[str, asyncio.Lock] = {}
        self._delivery_job = None
        self._settings_lock = asyncio.Lock()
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
        from .runtime import RuntimeEngine
        from .orchestration import Orchestrator
        from .channels import LocalChannel, NapcatChannel
        from .context import ContextHub
        from .embedding import EmbeddingClient
        from .exploration import ExplorationManager

        await self.storage.init()
        self.embedding = EmbeddingClient(self.config, self.bus)
        self.memory = MemoryStore(self.storage, self.bus,
                                  embedder=self.embedding if self.config.embedding.enabled else None)
        self.context = ContextHub(self.config, self.storage, self.memory, self.bus)
        await self.context.start()
        self.governance = Governance(self.config.governance, self.bus)
        self.engine = RuntimeEngine(self.config, self.bus, self.storage,
                                    memory=self.memory, governance=self.governance, context=self.context)
        self.orchestrator = Orchestrator(self.storage, self.bus, self._execute,
                                         workspace_root=self.data_dir / "workspaces")
        self.exploration = ExplorationManager(self.config, self.storage, self.bus,
                                              self.orchestrator, planner=self._plan_exploration)
        self.local = LocalChannel(self.bus, self.storage, self._on_message)
        self.napcat = NapcatChannel(self.config.napcat, self.bus, self.storage, self._on_message)
        self._subscriptions.append(self.bus.subscribe(self._task_event, EventKind.task_state.value))
        self.running = True
        await self.local.start()
        await self.napcat.start()
        await self.orchestrator.start()
        await self.exploration.start()
        self._delivery_job = asyncio.create_task(self._reconcile_deliveries())
        await self.bus.publish(Event(EventKind.lifecycle, {"component": "svior", "state": "running"}))

    async def _persist_event(self, event: Event):
        if event.id is None:
            await self.storage.append_event(event)
        if event.kind == EventKind.llm_result:
            self._tokens += int(event.payload.get("usage", {}).get("total_tokens", 0) or 0)

    def _origin_rule(self, origin: dict, session: str):
        return self.governance.rule_for(origin.get("chat_id", "desktop"),
                                        origin.get("sender_id", "local-user"), session)

    async def _origin_scope(self, origin: dict, session: str):
        if origin.get("channel") != "qq":
            return session
        return await self.context.resolve_scope(ChannelMessage(
            channel="qq", chat_id=origin.get("chat_id", ""), sender_id=origin.get("sender_id", ""),
            text="", is_group=session.startswith("qq:g:")))

    async def _execute(self, **kwargs):
        task_id = kwargs.get("task_id")
        task = await self.storage.get_task(task_id) if task_id else None
        if task and task.origin.get("exploration_id"):
            return await self.exploration.execute(self._raw_execute, **kwargs)
        return await self._raw_execute(**kwargs)

    async def _raw_execute(self, **kwargs):
        task_id = kwargs.get("task_id")
        task = await self.storage.get_task(task_id) if task_id else None
        origin = task.origin if task else {}
        session = kwargs.get("session_id", "local")
        rule = self._origin_rule(origin, session)
        if task and task.origin.get("exploration_id"):
            allowed = set(self.config.exploration.allowed_tools) & {"read", "glob", "grep", "write", "edit"}
            rule = replace(rule, allowed_tools=sorted(allowed), allow_task_spawn=False,
                           max_turns=min(rule.max_turns, self.config.exploration.max_turns))
        kwargs["rule"] = rule
        kwargs["context_scope"] = await self._origin_scope(origin, session)
        return await self.engine.run(**kwargs)

    async def _plan_exploration(self, **kwargs):
        kwargs["role"] = "planner"
        rule = self.governance.rule_for("desktop", "local-user", "local")
        kwargs["rule"] = replace(rule, allowed_tools=["read", "glob", "grep"],
                                 approval_tools=[], allow_task_spawn=False,
                                 max_turns=min(rule.max_turns, self.config.exploration.max_turns))
        workspace = self.data_dir / "workspaces" / "exploration-planning"
        await asyncio.to_thread(workspace.mkdir, parents=True, exist_ok=True)
        kwargs["workspace"] = str(workspace)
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
            session = ("local" if message.channel == "local" and message.chat_id == "desktop"
                       else self.governance.session_id_for(message))
            # Approval control must bypass both execution locks and occupied chat slots.
            if message.text.strip().startswith(("/approve ", "/deny ")):
                await self._respond(message, session)
                return
            scope = await self.context.resolve_scope(message) if message.channel == "qq" else session
            async with self._chat_slots:
                async with self._session_locks.setdefault(scope, asyncio.Lock()):
                    await self._respond(message, session, scope)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self.bus.publish(Event(EventKind.error, {"component": "chat", "error": type(exc).__name__}))
            await self._send(message.channel, message.chat_id, "处理失败，请查看本地执行记录。")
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
            approved = await self.resolve_approval(text.split(maxsplit=1)[1].strip(), text.startswith("/approve "))
            await self._send(message.channel, message.chat_id, "已处理审批。" if approved else "审批不存在或已经过期。")
            return
        if text.startswith("/svior "):
            text = text[7:].strip()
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
        result = await self.engine.run(text=text, session_id=session, context_scope=scope or session,
                                       workspace=str(workspace), rule=rule,
                                       include_history=True, record_context=True)
        reply = result.get("output") or result.get("error") or "未生成回复。"
        await self._send(message.channel, message.chat_id, str(reply)[:rule.max_reply_chars])

    async def _send(self, channel: str, chat_id: str, text: str):
        return await (self.napcat if channel == "qq" else self.local).send(chat_id, text)

    async def _task_event(self, event: Event):
        await self.exploration.on_task_event(event)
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
            body = f"任务 {task.title or task.id}：{task.state.value}\n{output}"[:rule.max_reply_chars]
            receipt = await self._send(origin.get("channel", "local"), origin.get("chat_id", "desktop"), body)
            if receipt.ok:
                await self.storage.kv_set(f"task-delivered:{task_id}", to_json({"hash": sha256_text(body), "receipt": receipt}))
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

    async def chat(self, text: str):
        if not text.strip():
            return
        if len(text) > 24000:
            raise ValueError("消息最长 24000 字符")
        await self.local.receive(text)

    async def create_task(self, goal: str, title: str = "", acceptance=None,
                          dedupe_key: str = ""):
        if not goal.strip():
            raise ValueError("请填写目标")
        if not self._origin_rule({}, "local").allow_task_spawn:
            raise PermissionError("当前策略禁止创建任务")
        return asdict(await self.orchestrator.submit(goal, title=title, acceptance=acceptance,
                             origin={"channel": "local", "chat_id": "desktop", "sender_id": "local-user"},
                             session_id="local", dedupe_key=dedupe_key or None))

    async def task_details(self, task_id: str):
        return await self.orchestrator.task_details(task_id)

    async def cancel_task(self, task_id: str):
        return await self.orchestrator.cancel(task_id)

    async def takeover_task(self, task_id: str):
        return await self.orchestrator.takeover(task_id)

    async def resolve_approval(self, request_id: str, allow: bool):
        result = self.engine.approvals.resolve(request_id, allow)
        return await result if asyncio.iscoroutine(result) else result

    async def bind_identity(self, channel: str, external_id: str, principal: str = "owner"):
        return await self.context.bind_identity(channel, external_id, principal)

    async def unbind_identity(self, channel: str, external_id: str):
        return await self.context.unbind_identity(channel, external_id)

    async def propose_exploration(self):
        return await self.exploration.propose_now()

    async def approve_exploration(self, proposal_id: str):
        return await self.exploration.approve(proposal_id)

    async def reject_exploration(self, proposal_id: str):
        return await self.exploration.reject(proposal_id)

    async def add_memory(self, content: str, layer: str = "preference"):
        return asdict(await self.memory.add(content, layer=MemoryLayer(layer), scope="local"))

    async def revoke_memory(self, memory_id: str):
        return await self.memory.revoke(memory_id)

    async def save_settings(self, patch: dict):
        sections = {"llm", "napcat", "embedding", "context", "identity", "exploration",
                    "planner", "executor", "reviewer", "governance"}
        filtered = {k: v for k, v in patch.items() if k in sections and isinstance(v, dict)}
        async with self._settings_lock:
            candidate = await asyncio.to_thread(SviorConfig.load, self.config_path)
            if not self.config_path.is_file():
                _merge(candidate, self.config.to_dict())
            _merge(candidate, filtered)
            self._validate_settings(candidate)
            await asyncio.to_thread(candidate.save, self.config_path)
        return {"ok": True, "message": "设置已保存，重启 svior 后生效。", "restart_required": True}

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
        for value in [cfg.llm.request_timeout, cfg.embedding.request_timeout, cfg.exploration.interval_seconds,
                      cfg.exploration.max_task_seconds]:
            if not math.isfinite(value) or value <= 0:
                raise ValueError("时限和间隔必须为正有限数")
        for value in [cfg.llm.max_turns, cfg.embedding.concurrency, cfg.embedding.max_input_chars,
                      cfg.exploration.max_tasks_per_day, cfg.exploration.max_tokens_per_day, cfg.exploration.max_turns]:
            if value <= 0:
                raise ValueError("预算和循环上限必须大于零")
        for value in asdict(cfg.context).values():
            if not isinstance(value, bool) and value < 0:
                raise ValueError("上下文预算不能为负")
        tools = {"read", "glob", "grep", "write", "edit", "bash"}
        for rule in cfg.governance.rules:
            if not (rule.match == "default" or rule.match.startswith(("session:", "user:", "group:"))):
                raise ValueError("权限规则需要 default/session:/user:/group: 选择器")
            if set(rule.allowed_tools + rule.denied_tools + rule.approval_tools) - tools:
                raise ValueError("权限规则包含未知工具")
            if rule.max_tokens <= 0 or rule.max_turns <= 0 or rule.max_reply_chars <= 0 or rule.rate_per_minute < 0:
                raise ValueError("权限预算无效")

    async def snapshot(self):
        tasks = await self.storage.list_tasks(limit=100)
        terminal = {TaskState.accepted, TaskState.cancelled, TaskState.failed, TaskState.takeover}
        context = await self.context.snapshot("local")
        identity = await self.context.identity()
        identity.update(id=identity["uuid"], owner_id=identity["owner"], bindings=await self.context.list_bindings())
        return json.loads(to_json({
            "status": {"running": self.running, "components": {"runtime": "ready" if self.config.llm.resolve_key() else "needs_api_key", "qq": self.napcat.status},
                       "tasks_active": sum(t.state not in terminal for t in tasks), "token_total": self._tokens},
            "identity": identity, "context": context, "embedding": self.embedding.status,
            "exploration": await self.exploration.snapshot(),
            "agents": {role: {"model": getattr(self.config, role).model or self.config.llm.model,
                               "max_turns": getattr(self.config, role).max_turns} for role in ("planner", "executor", "reviewer")},
            "tasks": tasks, "events": await self.storage.recent_events(limit=250),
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
            await close_component("exploration", "stop")
            await close_component("napcat", "stop")
            if self._delivery_job:
                self._delivery_job.cancel()
                await asyncio.gather(self._delivery_job, return_exceptions=True)
            for job in list(self._active_chats):
                job.cancel()
            if self._active_chats:
                await asyncio.gather(*self._active_chats, return_exceptions=True)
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
