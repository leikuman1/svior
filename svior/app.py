"""Personal hub composition shared by the web service and headless CLI."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from dataclasses import asdict
from pathlib import Path

from .bus import EventBus
from .chat_router import ChatRouter
from .config import SviorConfig
from .sessions import session_route, web_session_id
from .settings_service import (
    RESTART_FIELDS as _RESTART_FIELDS,
    SETTINGS_SECTIONS as _SETTINGS_SECTIONS,
    SettingsService,
    validate_patch,
    validate_settings,
)
from .storage import Storage
from .types import ChannelMessage, Event, EventKind, MemoryLayer, TaskState, new_id, to_json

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
        self._settings = SettingsService(self)
        self._router = ChatRouter(self)
        self.bus = EventBus(journal=self._persist_event)
        self.running = False
        self.ready = False
        self._subscriptions = []
        self._tokens = 0
        self._prompt_tokens = 0
        self._cached_tokens = 0
        from .instance import InstanceLock

        self._instance = InstanceLock(self.data_dir / "svior.lock")
        self._started = False

    # -- compatibility accessors for settings & router state ----------------
    @property
    def settings_secrets(self) -> set[str]:
        return self._settings.secrets

    @property
    def _chat_count(self) -> int:
        return self._router.chat_count

    @_chat_count.setter
    def _chat_count(self, value: int) -> None:
        self._router.chat_count = value

    @property
    def _active_chats(self) -> set[asyncio.Task]:
        return self._router.active_chats

    @property
    def _chat_runs(self) -> dict[str, tuple[str, str]]:
        return self._router.chat_runs

    @classmethod
    def _validate_patch(cls, target, patch):
        return validate_patch(target, patch)

    @staticmethod
    def _validate_settings(cfg):
        return validate_settings(cfg)

    # -- lifecycle ----------------------------------------------------------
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
        from .channels import FeishuChannel, LocalChannel
        from .context import ContextHub
        from .embedding import EmbeddingClient
        from .governance import Governance
        from .memory import MemoryStore
        from .nodes import NodeRegistry
        from .orchestration import Orchestrator
        from .runtime import McpManager, RuntimeEngine
        from .soul import SoulStore

        await self.storage.init()
        await self.storage.interrupt_chats()
        self.soul = SoulStore(self.data_dir / "SOUL.md", legacy_persona=self.config.identity.persona)
        await self.soul.load()
        self.embedding = EmbeddingClient(self.config, self.bus)
        self.memory = MemoryStore(
            self.storage,
            self.bus,
            embedder=self.embedding if self.config.embedding.enabled else None,
        )
        self.context = ContextHub(self.config, self.storage, self.memory, self.bus)
        await self.context.start()
        self.governance = Governance(
            self.config.governance,
            self.bus,
            feishu_admins=self.config.feishu.admin_users,
        )
        self.mcp = McpManager(self.config.mcp, self.bus)
        self.nodes = NodeRegistry(self.config.nodes, self.bus, self.storage)
        self.orchestrator = Orchestrator(
            self.storage,
            self.bus,
            self._execute,
            workspace_root=self.data_dir / "workspaces",
            node_registry=self.nodes,
        )
        self.nodes.add_online_hook(self.orchestrator.wake_waiting_node)
        self.engine = RuntimeEngine(
            self.config,
            self.bus,
            self.storage,
            memory=self.memory,
            governance=self.governance,
            context=self.context,
            orchestrator=self.orchestrator,
            mcp=self.mcp,
            nodes=self.nodes,
            soul=self.soul,
        )
        self.local = LocalChannel(self.bus, self.storage, self._on_message)
        self.feishu = FeishuChannel(
            self.config.feishu,
            self.bus,
            self.storage,
            self._on_message,
            on_approval=self.resolve_approval,
        )
        self._subscriptions.append(self.bus.subscribe(self._task_event, EventKind.task_state.value))
        self._subscriptions.append(self.bus.subscribe(self._approval_event, EventKind.approval_requested.value))
        self.running = True
        await self.local.start()
        await self.mcp.start()
        await self.nodes.start()
        await self.feishu.start()
        await self.orchestrator.start()
        self._router.start_reconciler()
        await self.bus.publish(Event(EventKind.lifecycle, {"component": "svior", "state": "running"}))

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
            await close_component("feishu", "stop")
            await close_component("nodes", "stop")
            await close_component("mcp", "stop")
            await self._router.stop()
            if self.storage._conn is not None:
                await self.storage.interrupt_chats()
            await close_component("orchestrator", "stop")
            await close_component("engine", "close")
            await close_component("bus", "drain")
            await close_component("embedding", "close")
            await close_component("local", "stop")
            for unsubscribe in self._subscriptions:
                unsubscribe()
            self._subscriptions.clear()
            await close_component("bus", "close")
            await close_component("storage", "close")
        finally:
            self._instance.release()
            self._started = False
            logger.info("Application stopped")
        if errors:
            raise errors[0]

    # -- event journaling & runtime execution -------------------------------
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
        association = self._router.chat_runs.get(event.run_id or "") if not event.task_id else None
        if association:
            rid, sid = association
            event.payload.setdefault("request_id", rid)
            event.payload.setdefault("web_session_id", sid)
            if event.kind in {EventKind.approval_requested, EventKind.approval_resolved}:
                await self.storage.update_chat_request(
                    rid,
                    "waiting_approval" if event.kind == EventKind.approval_requested else "running",
                    event.run_id,
                )
        if event.id is None:
            await self.storage.append_event(event)
        if event.kind == EventKind.llm_result:
            turn_usage = event.payload.get("usage") or {}
            self._tokens += int(turn_usage.get("total_tokens", 0) or 0)
            self._prompt_tokens += int(turn_usage.get("prompt_tokens", 0) or 0)
            self._cached_tokens += int(turn_usage.get("cached_tokens", 0) or 0)

    def _origin_rule(self, origin: dict, session: str):
        return self.governance.rule_for(
            origin.get("chat_id", "desktop"),
            origin.get("sender_id", "local-user"),
            session,
        )

    async def _origin_scope(self, origin: dict, session: str):
        channel = origin.get("channel")
        if channel != "feishu":
            return session
        return await self.context.resolve_scope(
            ChannelMessage(
                channel=channel,
                chat_id=origin.get("chat_id", ""),
                sender_id=origin.get("sender_id", ""),
                text="",
                is_group=session.startswith("feishu:g:"),
            )
        )

    async def _execute(self, **kwargs):
        return await self._raw_execute(**kwargs)

    async def _raw_execute(self, **kwargs):
        task_id = kwargs.get("task_id")
        task = await self.storage.get_task(task_id) if task_id else None
        origin = task.origin if task else {}
        session = kwargs.get("session_id", "local")
        kwargs["rule"] = self._origin_rule(origin, session)
        kwargs["rules_revision"] = self.governance.rules_revision
        kwargs["context_scope"] = await self._origin_scope(origin, session)
        if task and origin.get("channel") == "local":
            kwargs["auto_local"] = True
        return await self.engine.run(**kwargs)

    # -- channel / router delegation ----------------------------------------
    async def _on_message(self, message: ChannelMessage):
        return await self._router.on_message(message)

    async def _handle_message(self, message: ChannelMessage):
        return await self._router.handle_message(message)

    async def _send(self, channel: str, chat_id: str, text: str, association: dict | None = None):
        return await self._router.send(channel, chat_id, text, association=association)

    async def _approval_event(self, event: Event):
        return await self._router.on_approval_event(event)

    async def _task_event(self, event: Event):
        return await self._router.on_task_event(event)

    async def _deliver_task(self, task_id: str):
        return await self._router.deliver_task(task_id)

    # -- web / facade methods -----------------------------------------------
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
        data = await self.engine.context_debug.get(session["runtime_session_id"])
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
        if not isinstance(client_request_id, str) or len(client_request_id) > 128 or any(
            ord(c) < 32 for c in client_request_id
        ):
            raise ValueError("无效的请求 ID")
        session = await self.storage.get_session(session_id)
        client_request_id = client_request_id or new_id("client")
        operation = asyncio.create_task(self._router.accept_local_chat(text, session, client_request_id))
        try:
            return await asyncio.shield(operation)
        except asyncio.CancelledError:
            await operation
            raise

    async def create_task(
        self,
        goal: str,
        title: str = "",
        acceptance=None,
        dedupe_key: str = "",
        session_id: str = "legacy",
    ):
        session = await self.storage.get_session(session_id)
        if not isinstance(goal, str) or not goal.strip() or len(goal) > 24000:
            raise ValueError("目标须为 1 到 24000 个字符")
        if not isinstance(title, str) or len(title) > 120:
            raise ValueError("任务标题最长 120 字符")
        if not isinstance(dedupe_key, str) or len(dedupe_key) > 128:
            raise ValueError("无效的任务请求 ID")
        if acceptance is not None and (
            not isinstance(acceptance, list)
            or len(acceptance) > 100
            or any(not isinstance(x, str) or len(x) > 4000 for x in acceptance)
        ):
            raise ValueError("无效的验收标准")
        origin = {"channel": "local", "chat_id": session["chat_id"], "sender_id": "local-user"}
        if not self._origin_rule(origin, session["runtime_session_id"]).allow_task_spawn:
            raise PermissionError("当前策略禁止创建任务")
        key = (f"web-task:{session_id}:{dedupe_key}" if session_id != "legacy" and dedupe_key else dedupe_key) or None
        task = await self.orchestrator.submit(
            goal,
            title=title,
            acceptance=acceptance,
            origin=origin,
            session_id=session["runtime_session_id"],
            dedupe_key=key,
        )
        task_chat = task.origin.get("chat_id", "desktop" if session_id == "legacy" else None)
        if (
            task.session_id != session["runtime_session_id"]
            or task_chat != session["chat_id"]
            or task.origin.get("channel", "local") != "local"
        ):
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
            if not any(
                item.id == request_id and item.session_id == scope
                for item in self.engine.approvals.pending()
            ):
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
        return await self._settings.generate_node_pairing(host_hint=host_hint)

    def settings_view(self):
        return self._settings.view()

    async def save_settings(self, patch: dict):
        return await self._settings.save(patch)

    async def get_soul(self):
        if not hasattr(self, "soul"):
            from .soul import SoulStore

            self.soul = SoulStore(self.data_dir / "SOUL.md", legacy_persona=self.config.identity.persona)
            await self.soul.load()
        return self.soul.view()

    async def save_soul(self, content: str):
        if not hasattr(self, "soul"):
            from .soul import SoulStore

            self.soul = SoulStore(self.data_dir / "SOUL.md", legacy_persona=self.config.identity.persona)
            await self.soul.load()
        view = await self.soul.save(content)
        await self.bus.publish(Event(EventKind.config_updated, {"applied": ["soul"], "restart_required": []}))
        return {"ok": True, **view}

    async def snapshot(self):
        tasks = await self.storage.list_tasks(limit=100)
        terminal = {TaskState.accepted, TaskState.cancelled, TaskState.failed, TaskState.takeover}
        context = await self.context.snapshot("local")
        identity = await self.context.identity()
        identity.update(id=identity["uuid"], owner_id=identity["owner"], bindings=await self.context.list_bindings())
        mcp_summary = (
            self.mcp.status_summary()
            if hasattr(self, "mcp")
            else {
                "enabled": False,
                "lazy_schema_threshold": self.config.mcp.lazy_schema_threshold,
                "connected_servers": 0,
                "total_servers": 0,
                "total_tools": 0,
                "servers": [],
            }
        )
        nodes_summary = (
            self.nodes.status_summary()
            if hasattr(self, "nodes")
            else {
                "enabled": False,
                "token_configured": False,
                "online_nodes": 0,
                "total_nodes": 0,
                "total_tools": 0,
                "nodes": [],
            }
        )
        return json.loads(
            to_json(
                {
                    "status": {
                        "running": self.running,
                        "components": {
                            "runtime": "ready" if self.config.llm.resolve_key() else "needs_api_key",
                            "feishu": self.feishu.status,
                            "mcp": (
                                f"{mcp_summary['connected_servers']}/{mcp_summary['total_servers']}"
                                if mcp_summary["total_servers"]
                                else "idle"
                            ),
                            "nodes": (
                                f"{nodes_summary['online_nodes']}/{nodes_summary['total_nodes']}"
                                if nodes_summary["total_nodes"]
                                else "idle"
                            ),
                        },
                        "tasks_active": sum(t.state not in terminal for t in tasks),
                        "token_total": self._tokens,
                        "prompt_tokens_total": self._prompt_tokens,
                        "cached_tokens_total": self._cached_tokens,
                        "cache_hit_ratio": (
                            round(min(1.0, self._cached_tokens / self._prompt_tokens), 4)
                            if self._prompt_tokens > 0
                            else 0.0
                        ),
                    },
                    "identity": identity,
                    "context": context,
                    "embedding": self.embedding.status,
                    "agents": {
                        "executor": {
                            "model": self.config.executor.model or self.config.llm.model,
                            "max_turns": self.config.executor.max_turns,
                        }
                    },
                    "tasks": tasks,
                    "events": await self.storage.recent_events(limit=250),
                    "approvals": self.engine.approvals.pending(),
                    "memories": await self.storage.list_memories(scope="local", limit=200),
                    "messages": await self.storage.recent_messages("local", "desktop", limit=100),
                    "feishu_status": self.feishu.status_detail(),
                    "mcp_status": mcp_summary,
                    "nodes_status": nodes_summary,
                }
            )
        )

    async def export_events(self, path: str):
        events = await self.storage.recent_events(limit=10000)
        await asyncio.to_thread(Path(path).write_text, "\n".join(to_json(e) for e in events), encoding="utf-8")
        return {"ok": True, "count": len(events)}
