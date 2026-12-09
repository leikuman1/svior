"""Feishu (Lark) custom app bot channel over official WebSocket long connection.

Requires no public webhook URL, domain, or proxy on domestic servers:
- Inbound messages (`im.message.receive_v1`) and interactive approval button
  callbacks (`card.action.trigger`) arrive over Feishu's official persistent
  WebSocket (`lark_oapi.ws.Client`) running on an isolated daemon thread.
- Outbound Markdown cards and interactive approval cards are sent via async
  httpx with cached `tenant_access_token`.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time
from typing import Any, Awaitable, Callable

import httpx

from ..bus import EventBus
from ..config import FeishuConfig
from ..storage import Storage
from ..types import ApprovalRequest, ChannelMessage, DeliveryReceipt, EventKind
from ._common import ChannelPersistence, MessageHandler

logger = logging.getLogger(__name__)

FEISHU_API_BASE = "https://open.feishu.cn/open-apis"
_MAX_CARD_CHARS = 3800
_MENTION_RE = re.compile(r"@_user_\d+\s*")

ApprovalCallback = Callable[[str, bool], Awaitable[bool]]
CancelCallback = Callable[[str], Awaitable[bool]]


def build_markdown_card(text: str, *, title: str = "") -> dict[str, Any]:
    """Build a Feishu Card 2.0 Markdown payload for crisp mobile/desktop reading."""
    card: dict[str, Any] = {
        "schema": "2.0",
        "config": {"wide_screen_mode": True},
        "body": {
            "elements": [
                {"tag": "markdown", "content": text},
            ]
        },
    }
    if title:
        card["header"] = {
            "title": {"tag": "plain_text", "content": title[:100]},
            "template": "wathet",
        }
    return card


def build_status_card(
    text: str,
    *,
    title: str = "",
    template: str = "wathet",
    cancel_token: str = "",
) -> dict[str, Any]:
    """Build a Feishu Card 2.0 status card with an optional cancel callback button."""
    elements: list[dict[str, Any]] = [
        {"tag": "markdown", "content": text},
    ]
    token = (cancel_token or "").strip()
    if token:
        elements.append(
            {
                "tag": "column_set",
                "flex_mode": "none",
                "columns": [
                    {
                        "tag": "column",
                        "width": "auto",
                        "elements": [
                            {
                                "tag": "button",
                                "text": {"tag": "plain_text", "content": "停止任务"},
                                "type": "danger",
                                "behaviors": [
                                    {
                                        "type": "callback",
                                        "value": {"action": "cancel_bridge", "token": token},
                                    }
                                ],
                            }
                        ],
                    }
                ],
            }
        )
    card: dict[str, Any] = {
        "schema": "2.0",
        "config": {"wide_screen_mode": True},
        "body": {"elements": elements},
    }
    if title:
        card["header"] = {
            "title": {"tag": "plain_text", "content": title[:100]},
            "template": template or "wathet",
        }
    return card


def build_approval_card(
    approval_id: str,
    summary: str,
    detail: str = "",
    *,
    resolved: str | None = None,
) -> dict[str, Any]:
    """Build an interactive approval card with Approve / Deny callback buttons."""
    detail_block = ""
    if detail:
        clipped = detail[:1200] + ("…" if len(detail) > 1200 else "")
        detail_block = f"\n```json\n{clipped}\n```"
    body_md = f"**请求内容**：{summary}\n**审批编号**：`{approval_id}`{detail_block}"

    elements: list[dict[str, Any]] = [
        {"tag": "markdown", "content": body_md},
    ]
    if resolved is None:
        elements.append(
            {
                "tag": "column_set",
                "flex_mode": "none",
                "columns": [
                    {
                        "tag": "column",
                        "width": "auto",
                        "elements": [
                            {
                                "tag": "button",
                                "text": {"tag": "plain_text", "content": "批准执行"},
                                "type": "primary",
                                "behaviors": [
                                    {
                                        "type": "callback",
                                        "value": {"action": "approve", "approval_id": approval_id},
                                    }
                                ],
                            }
                        ],
                    },
                    {
                        "tag": "column",
                        "width": "auto",
                        "elements": [
                            {
                                "tag": "button",
                                "text": {"tag": "plain_text", "content": "拒绝"},
                                "type": "danger",
                                "behaviors": [
                                    {
                                        "type": "callback",
                                        "value": {"action": "deny", "approval_id": approval_id},
                                    }
                                ],
                            }
                        ],
                    },
                ],
            }
        )
        header_title = "Svior 工具执行审批"
        header_template = "orange"
    else:
        elements.append({"tag": "markdown", "content": f"**处理结果**：{resolved}"})
        header_title = f"Svior 审批已处理 · {resolved}"
        header_template = "green" if "批准" in resolved else "grey"

    return {
        "schema": "2.0",
        "config": {"wide_screen_mode": True},
        "header": {
            "title": {"tag": "plain_text", "content": header_title},
            "template": header_template,
        },
        "body": {"elements": elements},
    }


def _extract_text(message_type: str, raw_content: str) -> str:
    if not isinstance(raw_content, str) or not raw_content.strip():
        return ""
    try:
        data = json.loads(raw_content)
    except ValueError:
        return ""
    if message_type == "text":
        text = str(data.get("text", ""))
        return _MENTION_RE.sub("", text).strip()
    if message_type == "post":
        parts: list[str] = []
        title = data.get("title")
        if isinstance(title, str) and title.strip():
            parts.append(title.strip())
        for line in data.get("content") or []:
            if not isinstance(line, list):
                continue
            line_parts = [
                str(node.get("text", ""))
                for node in line
                if isinstance(node, dict) and node.get("tag") in {"text", "a"}
            ]
            joined = "".join(line_parts).strip()
            if joined:
                parts.append(joined)
        return _MENTION_RE.sub("", "\n".join(parts)).strip()
    return ""


def _split_chunks(text: str, limit: int = _MAX_CARD_CHARS) -> list[str]:
    text = text.strip()
    if len(text) <= limit:
        return [text] if text else [""]
    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= limit:
            chunks.append(remaining)
            break
        cut = remaining.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    return chunks


class FeishuChannel(ChannelPersistence):
    """Feishu long-connection bot with interactive approval cards."""

    def __init__(
        self,
        config: FeishuConfig,
        bus: EventBus,
        storage: Storage,
        on_message: MessageHandler,
        *,
        on_approval: ApprovalCallback | None = None,
        on_cancel: CancelCallback | None = None,
        http_client: httpx.AsyncClient | None = None,
    ):
        super().__init__(bus, storage, on_message)
        self.config = config
        self.on_approval = on_approval
        self.on_cancel = on_cancel
        self._http = http_client
        self._owned_http = http_client is None
        self._token_lock = asyncio.Lock()
        self._tenant_token = ""
        self._token_expires_at = 0.0
        self._main_loop: asyncio.AbstractEventLoop | None = None
        self._ws_thread: threading.Thread | None = None
        self._ws_loop: asyncio.AbstractEventLoop | None = None
        self._ws_client: Any = None
        self._stopping = False
        self.status = "disabled"
        self.last_seen_open_id = ""
        self.last_error = ""
        self._approval_meta: dict[str, tuple[str, str]] = {}
        self._user_chats: dict[str, str] = {}

    def status_detail(self) -> dict[str, Any]:
        return {
            "state": self.status,
            "enabled": bool(self.config.enabled),
            "last_seen_open_id": self.last_seen_open_id,
            "last_error": self.last_error,
        }

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=15.0, follow_redirects=False)
            self._owned_http = True
        return self._http

    async def start(self) -> None:
        self._stopping = False
        self.last_error = ""
        if not self.config.enabled:
            self.status = "disabled"
            return
        app_id = self.config.app_id.strip()
        app_secret = self.config.resolve_secret()
        if not app_id or not app_secret:
            self.status = "missing_credentials"
            self.last_error = "请配置飞书 App ID 与 App Secret"
            return
        self._main_loop = asyncio.get_running_loop()
        self.status = "connecting"
        await self._event(EventKind.lifecycle, {"component": "feishu", "state": "connecting"})
        self._ws_thread = threading.Thread(
            target=self._run_ws_thread,
            args=(app_id, app_secret),
            name="svior-feishu-ws",
            daemon=True,
        )
        self._ws_thread.start()

    async def stop(self) -> None:
        self._stopping = True
        if self._ws_loop is not None and self._ws_loop.is_running():
            try:
                if self._ws_client is not None and hasattr(self._ws_client, "_disconnect"):
                    asyncio.run_coroutine_threadsafe(self._ws_client._disconnect(), self._ws_loop)
                self._ws_loop.call_soon_threadsafe(self._ws_loop.stop)
            except Exception:
                pass
        if self._ws_thread is not None and self._ws_thread.is_alive():
            self._ws_thread.join(timeout=3.0)
        self._ws_thread = None
        self._ws_client = None
        self._ws_loop = None
        if self._http is not None and self._owned_http:
            await self._http.aclose()
            self._http = None
        if self.status != "disabled":
            self.status = "stopped"

    def _run_ws_thread(self, app_id: str, app_secret: str) -> None:
        try:
            import lark_oapi as lark
            import lark_oapi.ws.client as ws_client_mod
            from lark_oapi.event.callback.model.p2_card_action_trigger import (
                P2CardActionTriggerResponse,
            )
        except Exception as exc:
            self.status = "error"
            self.last_error = f"无法加载 lark-oapi: {type(exc).__name__}"
            return

        thread_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(thread_loop)
        ws_client_mod.loop = thread_loop
        self._ws_loop = thread_loop

        def on_im_receive(data: Any) -> None:
            if self._stopping or self._main_loop is None:
                return
            try:
                raw_json = lark.JSON.marshal(data)
                payload = json.loads(raw_json) if raw_json else {}
                fut = asyncio.run_coroutine_threadsafe(
                    self.handle_im_payload(payload), self._main_loop
                )
                fut.add_done_callback(self._log_future_error)
            except Exception as exc:
                logger.warning("Feishu inbound dispatch error: %s", type(exc).__name__)

        def on_card_action(data: Any) -> Any:
            if self._stopping or self._main_loop is None:
                return P2CardActionTriggerResponse(
                    {"toast": {"type": "warning", "content": "服务正在关闭"}}
                )
            try:
                raw_json = lark.JSON.marshal(data)
                payload = json.loads(raw_json) if raw_json else {}
                fut = asyncio.run_coroutine_threadsafe(
                    self.handle_card_action_payload(payload), self._main_loop
                )
                resp_dict = fut.result(timeout=2.5)
                return P2CardActionTriggerResponse(resp_dict)
            except Exception as exc:
                logger.warning("Feishu card callback error: %s", type(exc).__name__)
                return P2CardActionTriggerResponse(
                    {"toast": {"type": "error", "content": "审批处理超时或失败，请稍后重试"}}
                )

        try:
            dispatcher = (
                lark.EventDispatcherHandler.builder("", "")
                .register_p2_im_message_receive_v1(on_im_receive)
                .register_p2_card_action_trigger(on_card_action)
                .build()
            )
            client = lark.ws.Client(
                app_id=app_id,
                app_secret=app_secret,
                event_handler=dispatcher,
                log_level=lark.LogLevel.WARNING,
                auto_reconnect=True,
            )
            self._ws_client = client
            self.status = "connected"
            if self._main_loop is not None:
                asyncio.run_coroutine_threadsafe(
                    self._event(EventKind.lifecycle, {"component": "feishu", "state": "connected"}),
                    self._main_loop,
                )
            client.start()
        except Exception as exc:
            if not self._stopping:
                self.status = "error"
                self.last_error = f"长连接异常（{type(exc).__name__}）"
                logger.warning("Feishu WS thread exited: %s", type(exc).__name__)
        finally:
            try:
                thread_loop.close()
            except Exception:
                pass

    @staticmethod
    def _log_future_error(fut: Any) -> None:
        try:
            fut.result()
        except Exception as exc:
            logger.warning("Feishu async handler failed: %s", type(exc).__name__)

    async def handle_im_payload(self, payload: dict[str, Any]) -> bool:
        """Process a parsed `im.message.receive_v1` event payload. Returns True if dispatched."""
        event = payload.get("event") if isinstance(payload.get("event"), dict) else payload
        sender = event.get("sender") or {}
        if sender.get("sender_type") not in {None, "user"}:
            return False
        sender_id_obj = sender.get("sender_id") or {}
        open_id = str(sender_id_obj.get("open_id") or "").strip()
        msg = event.get("message") or {}
        chat_id = str(msg.get("chat_id") or "").strip()
        chat_type = str(msg.get("chat_type") or "p2p").strip()
        message_id = str(msg.get("message_id") or "").strip()
        parent_id = str(msg.get("parent_id") or "").strip()
        root_id = str(msg.get("root_id") or "").strip()
        message_type = str(msg.get("message_type") or "text").strip()
        raw_content = str(msg.get("content") or "")
        mentions = msg.get("mentions") or []

        if not chat_id or not open_id:
            return False
        self.last_seen_open_id = open_id
        is_group = chat_type != "p2p"

        if not is_group:
            self._user_chats[open_id] = chat_id
            permitted = set(self.config.admin_users or []) | set(self.config.allowed_users or [])
            if open_id not in permitted:
                await self._event(
                    EventKind.log,
                    {"component": "feishu", "op": "p2p_unlisted", "open_id": open_id},
                )
                return False
        else:
            if chat_id not in set(self.config.allowed_groups or []):
                return False

        text = _extract_text(message_type, raw_content)
        if not text:
            return False
        if is_group and not mentions and not text.startswith("/svior "):
            return False

        channel_msg = ChannelMessage(
            channel="feishu",
            chat_id=chat_id,
            sender_id=open_id,
            text=text,
            is_group=is_group,
            msg_key=f"feishu:{message_id}" if message_id else "",
            raw={
                "message_id": message_id,
                "chat_type": chat_type,
                "open_id": open_id,
                "parent_id": parent_id,
                "root_id": root_id,
            },
        )
        await self._dispatch(channel_msg)
        return True

    async def handle_card_action_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Handle interactive approval button click (`card.action.trigger`)."""
        event = payload.get("event") if isinstance(payload.get("event"), dict) else payload
        operator = event.get("operator") or {}
        open_id = str(operator.get("open_id") or "").strip()
        action = event.get("action") or {}
        value = action.get("value") if isinstance(action.get("value"), dict) else {}
        verb = str(value.get("action") or "").strip()
        approval_id = str(value.get("approval_id") or "").strip()

        if verb == "cancel_bridge":
            permitted = set(self.config.admin_users or []) | set(self.config.allowed_users or [])
            if not open_id or open_id not in permitted:
                return {"toast": {"type": "error", "content": "无权操作当前任务"}}
            token = str(value.get("token") or "").strip()
            if not token:
                return {"toast": {"type": "warning", "content": "无效的任务标识"}}
            if self.on_cancel is None:
                return {"toast": {"type": "error", "content": "取消回调未就绪"}}
            cancelled = await self.on_cancel(token)
            if not cancelled:
                return {"toast": {"type": "warning", "content": "任务已结束或不存在"}}
            return {"toast": {"type": "info", "content": "已发送停止指令"}}

        if not open_id or open_id not in set(self.config.admin_users or []):
            return {"toast": {"type": "error", "content": "仅管理员可处理工具审批"}}
        if verb not in {"approve", "deny"} or not approval_id:
            return {"toast": {"type": "warning", "content": "无效的审批指令"}}
        if self.on_approval is None:
            return {"toast": {"type": "error", "content": "审批回调未就绪"}}

        allow = verb == "approve"
        ok = await self.on_approval(approval_id, allow)
        summary, detail = self._approval_meta.pop(approval_id, ("工具调用审批", ""))
        if not ok:
            return {
                "toast": {"type": "warning", "content": "审批已过期或已被处理"},
                "card": {
                    "type": "raw",
                    "data": build_approval_card(approval_id, summary, detail, resolved="已过期 / 已处理"),
                },
            }
        status_text = "已批准执行" if allow else "已拒绝执行"
        return {
            "toast": {"type": "success" if allow else "info", "content": status_text},
            "card": {
                "type": "raw",
                "data": build_approval_card(approval_id, summary, detail, resolved=status_text),
            },
        }

    async def _get_tenant_token(self) -> str:
        current = time.monotonic()
        if self._tenant_token and current < self._token_expires_at - 120:
            return self._tenant_token
        async with self._token_lock:
            current = time.monotonic()
            if self._tenant_token and current < self._token_expires_at - 120:
                return self._tenant_token
            app_id = self.config.app_id.strip()
            app_secret = self.config.resolve_secret()
            if not app_id or not app_secret:
                raise RuntimeError("Feishu credentials missing")
            resp = await self._client().post(
                f"{FEISHU_API_BASE}/auth/v3/tenant_access_token/internal",
                json={"app_id": app_id, "app_secret": app_secret},
            )
            resp.raise_for_status()
            body = resp.json()
            if body.get("code") != 0 or not body.get("tenant_access_token"):
                raise RuntimeError(f"Feishu token error code={body.get('code')}")
            self._tenant_token = str(body["tenant_access_token"])
            expire = max(300, int(body.get("expire", 7200)))
            self._token_expires_at = time.monotonic() + expire
            return self._tenant_token

    async def _post_message(
        self,
        receive_id: str,
        msg_type: str,
        content: dict[str, Any],
        *,
        receive_id_type: str = "chat_id",
    ) -> tuple[bool, str, str]:
        token = await self._get_tenant_token()
        resp = await self._client().post(
            f"{FEISHU_API_BASE}/im/v1/messages",
            params={"receive_id_type": receive_id_type},
            headers={"Authorization": f"Bearer {token}"},
            json={
                "receive_id": receive_id,
                "msg_type": msg_type,
                "content": json.dumps(content, ensure_ascii=False),
            },
        )
        if resp.status_code != 200:
            return False, f"HTTP {resp.status_code}", ""
        body = resp.json()
        if body.get("code") != 0:
            return False, f"Feishu API code={body.get('code')}", ""
        msg_id = str((body.get("data") or {}).get("message_id") or "")
        return True, "", msg_id

    async def send_card(
        self,
        chat_id: str,
        card: dict[str, Any],
        *,
        receive_id_type: str = "chat_id",
    ) -> tuple[bool, str, str]:
        try:
            return await self._post_message(
                chat_id, "interactive", card, receive_id_type=receive_id_type
            )
        except Exception as exc:
            return False, type(exc).__name__, ""

    async def patch_card(
        self,
        message_id: str,
        card: dict[str, Any],
    ) -> tuple[bool, str]:
        mid = (message_id or "").strip()
        if not mid:
            return False, "missing message_id"
        try:
            token = await self._get_tenant_token()
            resp = await self._client().patch(
                f"{FEISHU_API_BASE}/im/v1/messages/{mid}",
                headers={"Authorization": f"Bearer {token}"},
                json={"content": json.dumps(card, ensure_ascii=False)},
            )
            if resp.status_code != 200:
                return False, f"HTTP {resp.status_code}"
            body = resp.json()
            if body.get("code") != 0:
                return False, f"Feishu API code={body.get('code')}"
            return True, ""
        except Exception as exc:
            return False, type(exc).__name__

    async def upload_image(
        self,
        image_bytes: bytes,
        *,
        filename: str = "screenshot.png",
    ) -> tuple[bool, str, str]:
        if not image_bytes:
            return False, "empty image", ""
        try:
            token = await self._get_tenant_token()
            resp = await self._client().post(
                f"{FEISHU_API_BASE}/im/v1/images",
                headers={"Authorization": f"Bearer {token}"},
                data={"image_type": "message"},
                files={"image": (filename, image_bytes, "image/png")},
            )
            if resp.status_code != 200:
                return False, f"HTTP {resp.status_code}", ""
            body = resp.json()
            if body.get("code") != 0:
                return False, f"Feishu API code={body.get('code')}", ""
            image_key = str((body.get("data") or {}).get("image_key") or "")
            if not image_key:
                return False, "missing image_key", ""
            return True, "", image_key
        except Exception as exc:
            return False, type(exc).__name__, ""

    async def send_image(
        self,
        chat_id: str,
        image_bytes: bytes,
        *,
        receive_id_type: str = "chat_id",
        filename: str = "screenshot.png",
    ) -> tuple[bool, str, str]:
        ok, err, image_key = await self.upload_image(image_bytes, filename=filename)
        if not ok:
            return False, err, ""
        try:
            return await self._post_message(
                chat_id,
                "image",
                {"image_key": image_key},
                receive_id_type=receive_id_type,
            )
        except Exception as exc:
            return False, type(exc).__name__, ""

    async def send(
        self,
        chat_id: str,
        text: str,
        *,
        receive_id_type: str = "chat_id",
        title: str = "",
        association: dict | None = None,
    ) -> DeliveryReceipt:
        chunks = _split_chunks(text)
        ok = True
        detail = ""
        last_msg_id = ""
        try:
            for idx, chunk in enumerate(chunks):
                card = build_markdown_card(chunk, title=title if idx == 0 else "")
                sent_ok, sent_err, msg_id = await self._post_message(
                    chat_id, "interactive", card, receive_id_type=receive_id_type
                )
                if not sent_ok:
                    ok, detail = False, sent_err
                    break
                if msg_id:
                    last_msg_id = msg_id
        except Exception as exc:
            ok, detail = False, type(exc).__name__
        receipt = DeliveryReceipt(
            ok=ok, channel="feishu", chat_id=chat_id, msg_id=last_msg_id, detail=detail
        )
        await self._record_delivery(receipt, text, association=association)
        return receipt

    async def send_approval_card(
        self,
        target_id: str,
        approval: ApprovalRequest,
        *,
        receive_id_type: str = "chat_id",
    ) -> bool:
        self._approval_meta[approval.id] = (approval.summary, approval.detail)
        card = build_approval_card(approval.id, approval.summary, approval.detail)
        try:
            ok, _, _ = await self._post_message(
                target_id, "interactive", card, receive_id_type=receive_id_type
            )
            return ok
        except Exception as exc:
            logger.warning("Failed to send Feishu approval card: %s", type(exc).__name__)
            return False

    def target_for_admin(self, open_id: str) -> tuple[str, str]:
        """Return (receive_id, receive_id_type) preferring cached p2p chat_id."""
        chat_id = self._user_chats.get(open_id)
        if chat_id:
            return chat_id, "chat_id"
        return open_id, "open_id"
