"""Channel message dispatch, Feishu burst debouncing, approvals and task delivery."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import asdict, replace

from .conversations import parse_feishu_command
from .sessions import session_route, web_session_id
from .types import ChannelMessage, Event, EventKind, TaskState, new_id, sha256_text, to_json

logger = logging.getLogger(__name__)


class ChatRouter:
    """Routes local and Feishu messages, executes chat turns and delivers task outcomes."""

    def __init__(self, app):
        self._app = app
        self.active_chats: set[asyncio.Task] = set()
        self.chat_slots = asyncio.Semaphore(4)
        self.chat_count = 0
        self.session_locks: dict[str, asyncio.Lock] = {}
        self.delivery_locks: dict[str, asyncio.Lock] = {}
        self.delivery_job: asyncio.Task | None = None
        self.accept_lock = asyncio.Lock()
        self.chat_runs: dict[str, tuple[str, str]] = {}
        self.debounce_buffers: dict[tuple[str, str, str], list[ChannelMessage]] = {}
        self.debounce_timers: dict[tuple[str, str, str], asyncio.Task] = {}

    def start_reconciler(self) -> None:
        self.delivery_job = asyncio.create_task(self._reconcile_deliveries())

    async def stop(self) -> None:
        for timer in list(self.debounce_timers.values()):
            timer.cancel()
        if self.debounce_timers:
            await asyncio.gather(*self.debounce_timers.values(), return_exceptions=True)
        self.debounce_timers.clear()
        self.debounce_buffers.clear()
        if self.delivery_job:
            self.delivery_job.cancel()
            await asyncio.gather(self.delivery_job, return_exceptions=True)
            self.delivery_job = None
        for job in list(self.active_chats):
            job.cancel()
        if self.active_chats:
            await asyncio.gather(*self.active_chats, return_exceptions=True)

    # ------------------------------------------------------------------
    # inbound chat & debouncing
    # ------------------------------------------------------------------

    async def on_message(self, message: ChannelMessage) -> None:
        app = self._app
        if not app.governance.inbound_allowed(message):
            return
        if self.chat_count >= 32:
            await self.send(message.channel, message.chat_id, "当前队列已满，请稍后重试。")
            return
        stripped = message.text.strip()
        debounce_sec = float(getattr(app.config.feishu, "debounce_seconds", 0.0) or 0.0)
        bridge = getattr(app, "local_bridge", None)
        if (
            message.channel == "feishu"
            and debounce_sec > 0
            and not (bridge is not None and bridge.is_bridge_message(message))
            and not stripped.startswith(("/approve ", "/deny ", "/task "))
            and parse_feishu_command(stripped) is None
        ):
            key = (message.channel, message.chat_id, message.sender_id)
            self.debounce_buffers.setdefault(key, []).append(message)
            existing = self.debounce_timers.get(key)
            if existing is not None and not existing.done():
                existing.cancel()
            self.debounce_timers[key] = asyncio.create_task(self._flush_debounced(key, debounce_sec))
            return
        self.schedule_message(message)

    def schedule_message(self, message: ChannelMessage) -> None:
        self.chat_count += 1
        job = asyncio.create_task(self.handle_message(message))
        self.active_chats.add(job)
        job.add_done_callback(self.active_chats.discard)

    async def _flush_debounced(self, key: tuple[str, str, str], delay: float) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        items = self.debounce_buffers.pop(key, [])
        self.debounce_timers.pop(key, None)
        if not items or not self._app.running:
            return
        merged = items[-1]
        if len(items) > 1:
            combined_text = "\n".join(item.text.strip() for item in items if item.text.strip())
            merged = replace(merged, text=combined_text)
        self.schedule_message(merged)

    async def accept_local_chat(self, text: str, session: dict, client_request_id: str) -> dict:
        app = self._app
        async with self.accept_lock:
            if not app.running:
                raise ValueError("服务尚未启动")
            existing = await app.storage.get_chat_request_by_client(session["id"], client_request_id)
            if not existing and self.chat_count >= 32:
                raise ValueError("当前队列已满，请稍后重试")
            if not existing and not app.governance.inbound_allowed(
                ChannelMessage(channel="local", chat_id=session["chat_id"], sender_id="local-user", text=text)
            ):
                raise PermissionError("当前会话发送过于频繁或已被策略禁用")
            request, created = await app.storage.accept_chat(session["id"], text, client_request_id)
            if created:
                message = ChannelMessage(
                    channel="local",
                    chat_id=session["chat_id"],
                    sender_id="local-user",
                    text=text,
                    raw={
                        "request_id": request["id"],
                        "web_session_id": session["id"],
                        "message_id": request["message_id"],
                    },
                )
                self.schedule_message(message)
                await app.bus.publish(
                    Event(
                        EventKind.message_in,
                        {**asdict(message), **message.raw},
                        session_id=session["runtime_session_id"],
                    )
                )
            return {
                "ok": True,
                "message_id": request["message_id"],
                "request_id": request["id"],
                "session_id": session["id"],
                "state": request["state"],
                "run_id": request["run_id"],
                "duplicate": not created,
            }

    async def handle_message(self, message: ChannelMessage) -> None:
        app = self._app
        request_id = message.raw.get("request_id") if message.channel == "local" else None
        session = "local"
        try:
            if message.channel == "local" and (message.chat_id == "desktop" or message.chat_id.startswith("web:")):
                policy_session = session_route(message.chat_id[4:] if message.chat_id.startswith("web:") else "legacy")[1]
            else:
                policy_session = app.governance.session_id_for(message)
            session = policy_session

            # Approval control bypasses execution locks and occupied chat slots.
            if message.text.strip().startswith(("/approve ", "/deny ")):
                await self._respond(message, session, policy_session=policy_session)
                if request_id:
                    await app.storage.update_chat_request(request_id, "completed")
                return

            if (
                message.channel == "feishu"
                and getattr(app, "local_bridge", None) is not None
                and await app.local_bridge.try_handle(message)
            ):
                return

            unified_session: dict | None = None
            if message.channel == "feishu":
                cmd = parse_feishu_command(message.text)
                is_owner = await app.conversations.is_owner_feishu(message)
                if cmd is not None:
                    if is_owner:
                        verb, arg = cmd
                        if verb == "new":
                            created = await app.conversations.start_new_feishu_session(
                                message.sender_id, message.chat_id, arg
                            )
                            await self.send(
                                "feishu",
                                message.chat_id,
                                f"已开启新对话：**{created['title']}**\n后续消息将在独立上下文中继续，并与桌面端实时同步。",
                            )
                        else:
                            summary = await app.conversations.describe_feishu_session(
                                message.sender_id, message.chat_id
                            )
                            await self.send("feishu", message.chat_id, summary)
                        return
                    if not message.is_group:
                        await self.send(
                            "feishu",
                            message.chat_id,
                            "当前账号尚未绑定为个人主账号，暂不支持独立多会话命令。",
                        )
                        return
                if is_owner:
                    unified_session = await app.conversations.resolve_feishu_session(
                        message.sender_id, message.chat_id
                    )
                    session = unified_session["runtime_session_id"]
                    scope = session
                else:
                    scope = await app.context.resolve_scope(message)
            else:
                scope = session

            async with self.chat_slots:
                async with self.session_locks.setdefault(scope, asyncio.Lock()):
                    if request_id:
                        await app.storage.update_chat_request(request_id, "running")
                    await self._respond(
                        message,
                        session,
                        scope,
                        policy_session=policy_session,
                        unified_session=unified_session,
                    )
                    if request_id:
                        await app.storage.update_chat_request(request_id, "completed")
        except asyncio.CancelledError:
            if request_id:
                await app.storage.update_chat_request(
                    request_id, "interrupted", error="聊天已中断，请作为新请求重试。"
                )
            raise
        except Exception as exc:
            error = f"处理失败（{type(exc).__name__}），请查看本地执行记录。"
            if request_id:
                await app.storage.update_chat_request(request_id, "failed", error=error)
            await app.bus.publish(
                Event(
                    EventKind.error,
                    {"component": "chat", "error": type(exc).__name__, "request_id": request_id},
                    session_id=session,
                )
            )
            await self.send(
                message.channel,
                message.chat_id,
                error,
                association={"request_id": request_id} if request_id else None,
            )
        finally:
            self.chat_count -= 1

    async def _respond(
        self,
        message: ChannelMessage,
        session: str,
        scope: str | None = None,
        *,
        policy_session: str | None = None,
        unified_session: dict | None = None,
    ) -> None:
        app = self._app
        text = message.text.strip()
        rule = app.governance.rule_for(message.chat_id, message.sender_id, policy_session or session)
        local_req = (
            {"request_id": message.raw["request_id"]}
            if message.channel == "local" and message.raw.get("request_id")
            else None
        )
        if text.startswith(("/approve ", "/deny ")):
            if message.channel == "feishu":
                if message.is_group or message.sender_id not in app.config.feishu.admin_users:
                    await self.send(message.channel, message.chat_id, "请使用管理员私聊或审批卡片处理。")
                    return
            approved = await app.resolve_approval(text.split(maxsplit=1)[1].strip(), text.startswith("/approve "))
            await self.send(
                message.channel,
                message.chat_id,
                "已处理审批。" if approved else "审批不存在或已经过期。",
                association=local_req,
            )
            return
        if text.startswith("/svior "):
            text = text[7:].strip()
        if text.startswith("/task "):
            if not rule.allow_task_spawn:
                await self.send(message.channel, message.chat_id, "当前会话没有创建后台任务的权限。", association=local_req)
                return
            task = await app.orchestrator.submit(
                text[6:].strip(),
                origin={
                    "channel": message.channel,
                    "chat_id": message.chat_id,
                    "sender_id": message.sender_id,
                    "is_group": message.is_group,
                    **({"web_session_id": unified_session["id"]} if unified_session else {}),
                },
                session_id=session,
            )
            if message.raw.get("request_id"):
                await app.storage.link_chat_task(message.raw["request_id"], task.id)
            await self.send(
                message.channel,
                message.chat_id,
                f"任务已排队：{task.id}",
                association={"request_id": message.raw.get("request_id"), "task_id": task.id}
                if message.channel == "local"
                else None,
            )
            return

        rules_revision = app.governance.rules_revision
        workspace = app.data_dir / "workspaces" / sha256_text(session)[:16]
        await asyncio.to_thread(workspace.mkdir, parents=True, exist_ok=True)
        request_id = message.raw.get("request_id") if message.channel == "local" else None
        run_id = new_id("run")
        if request_id:
            await app.storage.update_chat_request(request_id, "running", run_id)
            self.chat_runs[run_id] = (request_id, web_session_id(session))
        if unified_session is not None:
            await app.conversations.record_feishu_turn_in(unified_session, message)
        try:
            is_local_web_chat = message.channel == "local" and request_id is not None
            result = await app.engine.run(
                text=text,
                session_id=session,
                context_scope=scope or session,
                workspace=str(workspace),
                rule=rule,
                run_id=run_id,
                include_history=True,
                record_context=True,
                auto_local=is_local_web_chat,
                rules_revision=rules_revision,
                stream_output=is_local_web_chat or (unified_session is not None),
                request_id=request_id,
                task_origin={
                    "channel": message.channel,
                    "chat_id": message.chat_id,
                    "sender_id": message.sender_id,
                    "is_group": message.is_group,
                    **({"web_session_id": unified_session["id"]} if unified_session else {}),
                },
            )
            reply = result.get("output") or result.get("error") or "未生成回复。"
            is_feishu_admin = (
                message.channel == "feishu"
                and not message.is_group
                and message.sender_id in app.config.feishu.admin_users
            )
            body = str(reply) if (message.channel == "local" or is_feishu_admin) else str(reply)[: rule.max_reply_chars]
            await self.send(
                message.channel,
                message.chat_id,
                body,
                association={"request_id": request_id, "run_id": run_id} if request_id else None,
            )
            if unified_session is not None:
                await app.conversations.record_feishu_turn_out(unified_session, body, run_id=run_id)
            if request_id:
                state = "completed" if result.get("ok") else "failed"
                if not app.running or asyncio.current_task().cancelling():
                    state = "interrupted"
                await app.storage.update_chat_request(request_id, state, run_id, str(result.get("error", "")))
                local_sid = web_session_id(session)
                if local_sid and state == "completed":
                    await app.conversations.push_desktop_turn_to_feishu(
                        local_sid, text, body, run_id=run_id
                    )
        finally:
            self.chat_runs.pop(run_id, None)

    async def send(self, channel: str, chat_id: str, text: str, association: dict | None = None):
        app = self._app
        if channel == "feishu":
            return await app.feishu.send(chat_id, text, association=association)
        return await app.local.send(chat_id, text, association=association)

    # ------------------------------------------------------------------
    # proactive approval cards & task delivery reconciliation
    # ------------------------------------------------------------------

    async def on_approval_event(self, event: Event) -> None:
        app = self._app
        if not getattr(app, "feishu", None) or not app.config.feishu.enabled:
            return
        approval_id = str(event.payload.get("id") or "")
        if not approval_id:
            return
        pending = next((item for item in app.engine.approvals.pending() if item.id == approval_id), None)
        if pending is None:
            return
        session_id = str(pending.session_id or "")
        target_id, target_type = "", "chat_id"
        if session_id.startswith("feishu:u:"):
            target_id, target_type = app.feishu.target_for_admin(session_id[len("feishu:u:") :])
        elif session_id.startswith("feishu:g:"):
            target_id, target_type = session_id[len("feishu:g:") :], "chat_id"
        else:
            local_sid = web_session_id(session_id)
            if local_sid and hasattr(app, "conversations"):
                targets = await app.conversations.feishu_sync_targets(local_sid)
                if targets:
                    open_id, cached_chat_id = targets[0]
                    if cached_chat_id:
                        target_id, target_type = cached_chat_id, "chat_id"
                    else:
                        target_id, target_type = app.feishu.target_for_admin(open_id)
            if not target_id and app.config.feishu.admin_users:
                target_id, target_type = app.feishu.target_for_admin(app.config.feishu.admin_users[0])
        if target_id:
            await app.feishu.send_approval_card(target_id, pending, receive_id_type=target_type)

    async def on_task_event(self, event: Event) -> None:
        state = event.payload.get("to", event.payload.get("state", ""))
        if state not in ("accepted", "failed", "takeover", "cancelled"):
            return
        task_id = event.task_id or event.payload.get("task_id")
        if task_id:
            logger.info("Task finished task_id=%s state=%s", task_id, state)
            await self.deliver_task(task_id)

    async def deliver_task(self, task_id: str) -> None:
        app = self._app
        async with self.delivery_locks.setdefault(task_id, asyncio.Lock()):
            if await app.storage.kv_get(f"task-delivered:{task_id}"):
                return
            task = await app.storage.get_task(task_id)
            if task is None or task.state not in {
                TaskState.accepted,
                TaskState.failed,
                TaskState.takeover,
                TaskState.cancelled,
            }:
                return
            pending_key = f"task-delivery-pending:{task_id}"
            pending = json.loads(await app.storage.kv_get(pending_key) or "{}")
            if pending.get("retry_at", 0) > time.time():
                return
            await app.storage.kv_set(pending_key, to_json({"retry_at": time.time() + 30, "state": "sending"}))
            origin = task.origin
            output = task.result.get("output", task.result.get("error", ""))
            body = f"任务 {task.title or task.id}：{task.state.value}\n{output}"
            receipt = await self.send(
                origin.get("channel", "local"),
                origin.get("chat_id", "desktop"),
                body,
                association={"task_id": task.id, "delivery_key": f"task-result:{task.id}"},
            )
            if receipt.ok:
                await app.storage.kv_set(
                    f"task-delivered:{task_id}",
                    to_json({"hash": sha256_text(body), "receipt": receipt}),
                )
                if (
                    origin.get("channel", "local") == "local"
                    and getattr(app, "feishu", None)
                    and app.config.feishu.enabled
                    and app.config.feishu.admin_users
                ):
                    admin_target, target_type = app.feishu.target_for_admin(app.config.feishu.admin_users[0])
                    await app.feishu.send(
                        admin_target,
                        body,
                        receive_id_type=target_type,
                        title=f"后台任务完成 · {task.title or task.id}",
                        association={"task_id": task.id, "delivery_key": f"feishu-notify:{task.id}"},
                    )
            scope = await app._origin_scope(origin, task.session_id or "local")
            await app.memory.summarize_task(task.id, body[:6000], scope=scope)

    async def _reconcile_deliveries(self) -> None:
        app = self._app
        while app.running:
            try:
                offset = 0
                while app.running:
                    tasks = await app.storage.list_tasks(
                        states=[TaskState.accepted, TaskState.failed, TaskState.takeover, TaskState.cancelled],
                        limit=100,
                        offset=offset,
                    )
                    for task in tasks:
                        try:
                            await self.deliver_task(task.id)
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            await app.bus.publish(
                                Event(EventKind.error, {"component": "delivery", "error": type(exc).__name__})
                            )
                    if len(tasks) < 100:
                        break
                    offset += len(tasks)
            except asyncio.CancelledError:
                raise
            await asyncio.sleep(5)
