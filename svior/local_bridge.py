"""Feishu local bridge router & orchestration for EgoLite Gemini and AGY CLI.

Phase 41 isolates local bridge commands (`/gem`, `/agy`, `/shot`, `/quota`,
`/cancel`) and Feishu reply-to-continue threads completely from Svior's main
LLM conversation context:
- Never writes to ``context_entries`` or invokes ``RuntimeEngine``.
- Persists lightweight routing and per-user workspace state exclusively in
  SQLite KV (``bridge:msg_routes`` and ``bridge:user_state:<open_id>``).
- Enforces single-chat (p2p) + ``admin_users | allowed_users`` authorization.
"""
from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import logging
import re
import time
from typing import Any, Iterable

from .channels.feishu import build_status_card
from .nodes import NodeOfflineError
from .secrets import collect_config_secrets, redact_common_credentials
from .types import ApprovalRequest, ChannelMessage, new_id, now

logger = logging.getLogger(__name__)

_MSG_ROUTES_KV_KEY = "bridge:msg_routes"
_USER_STATE_KV_PREFIX = "bridge:user_state:"
_MAX_MSG_ROUTES = 500
_MAX_BRIDGE_CARD_CHARS = 3600
_DEFAULT_PATCH_INTERVAL = 1.6
_TZ_UTC8 = timezone(timedelta(hours=8))

_CMD_HEAD_RE = re.compile(r"^[/\\]([a-zA-Z]+)(?:\s+(.*))?$", re.DOTALL)
_TOKEN_RE = re.compile(r"^(\S+)(?:\s+(.*))?$", re.DOTALL)
_AGY_USE_RE = re.compile(r"^use(?:\s+@?([a-zA-Z0-9_.-]+))?\s*$", re.IGNORECASE)
_GEM_NEW_RE = re.compile(r"^new(?:\s+(.*))?$", re.IGNORECASE | re.DOTALL)

_HIGH_RISK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("rm -rf", re.compile(r"\brm\s+-[a-zA-Z]*[rf][a-zA-Z]*", re.IGNORECASE)),
    ("git push --force", re.compile(r"\bgit\s+push\b[^\n]*(?:--force(?:-with-lease)?\b|\s-f\b)", re.IGNORECASE)),
    ("git reset --hard", re.compile(r"\bgit\s+reset\s+--hard\b", re.IGNORECASE)),
    ("git clean -f", re.compile(r"\bgit\s+clean\s+-[a-zA-Z]*f", re.IGNORECASE)),
    ("Remove-Item -Force", re.compile(r"\bremove-item\b[^\n]*-force\b", re.IGNORECASE)),
    ("del /s", re.compile(r"\b(?:del|erase)\s+/[sqf]", re.IGNORECASE)),
    ("rmdir /s", re.compile(r"\b(?:rd|rmdir)\s+/[sq]", re.IGNORECASE)),
    ("drop table/database", re.compile(r"\bdrop\s+(?:table|database|schema)\b", re.IGNORECASE)),
    ("truncate table", re.compile(r"\btruncate\s+table\b", re.IGNORECASE)),
    ("format", re.compile(r"(?:^|[\s;&|`'\"])format\s+(?:[a-zA-Z]:|/|\S*(?:disk|vol|drive)\b)", re.IGNORECASE)),
    ("reg delete", re.compile(r"\breg\s+delete\b", re.IGNORECASE)),
    ("diskpart", re.compile(r"\bdiskpart\b", re.IGNORECASE)),
    ("mkfs", re.compile(r"\bmkfs(?:\.[a-z0-9]+)?\b", re.IGNORECASE)),
    ("dd if=", re.compile(r"\bdd\s+if=", re.IGNORECASE)),
)


@dataclass
class BridgeCommand:
    kind: str  # "gem" | "agy" | "agy_use" | "shot" | "quota" | "cancel"
    prompt: str = ""
    new_chat: bool = False
    workspace: str = ""
    turbo: bool = False
    full_page: bool = False
    target: str = ""


def parse_bridge_command(text: str) -> BridgeCommand | None:
    """Parse a Feishu local bridge command supporting `/` and `\\` prefixes."""
    stripped = (text or "").strip()
    if not stripped or stripped[0] not in {"/", "\\"}:
        return None
    head = _CMD_HEAD_RE.match(stripped)
    if not head:
        return None
    verb = head.group(1).lower()
    rest = (head.group(2) or "").strip()

    if verb == "gem":
        new_match = _GEM_NEW_RE.match(rest)
        if new_match:
            return BridgeCommand(kind="gem", new_chat=True, prompt=(new_match.group(1) or "").strip())
        return BridgeCommand(kind="gem", prompt=rest)

    if verb == "agy":
        use_match = _AGY_USE_RE.match(rest)
        if use_match:
            alias = (use_match.group(1) or "").strip().lstrip("@")
            return BridgeCommand(kind="agy_use", workspace=alias)
        new_chat = False
        workspace = ""
        turbo = False
        rem = rest
        while rem:
            tok_match = _TOKEN_RE.match(rem)
            if not tok_match:
                break
            tok = tok_match.group(1)
            after = (tok_match.group(2) or "").strip()
            low = tok.lower()
            if low == "new" and not new_chat:
                new_chat = True
                rem = after
            elif low == "--turbo" and not turbo:
                turbo = True
                rem = after
            elif tok.startswith("@") and len(tok) > 1 and not workspace:
                workspace = tok[1:]
                rem = after
            else:
                break
        return BridgeCommand(
            kind="agy",
            prompt=rem.strip(),
            new_chat=new_chat,
            workspace=workspace,
            turbo=turbo,
        )

    if verb == "shot":
        tokens = [t.lower() for t in rest.split()]
        full_page = any(t in {"full", "--full", "all"} for t in tokens)
        return BridgeCommand(kind="shot", full_page=full_page)

    if verb == "quota":
        return BridgeCommand(kind="quota")

    if verb == "cancel":
        return BridgeCommand(kind="cancel", target=rest)

    return None


def detect_high_risk_prompt(prompt: str) -> str | None:
    """Return the matched high-risk pattern label if prompt contains destructive commands."""
    text = prompt or ""
    for label, pattern in _HIGH_RISK_PATTERNS:
        if pattern.search(text):
            return label
    return None


def format_utc8_time(iso_str: str) -> str:
    """Convert an ISO-8601 timestamp (typically UTC ``...Z``) to ``UTC+8``."""
    raw = str(iso_str or "").strip()
    if not raw:
        return "未知"
    try:
        normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(_TZ_UTC8).strftime("%Y-%m-%d %H:%M:%S +08:00")
    except ValueError:
        return raw


def _format_fraction_pct(value: Any) -> str:
    if value is None:
        return "未知"
    try:
        num = float(value)
    except (TypeError, ValueError):
        return str(value)
    pct = max(0.0, min(100.0, num * 100.0 if num <= 1.0 else num))
    rounded = round(pct, 1)
    return f"{int(rounded)}%" if rounded == int(rounded) else f"{rounded:.1f}%"


def format_quota_markdown(payload: dict[str, Any]) -> str:
    """Format ``agy usage --json`` payload highlighting Gemini Models in UTC+8."""
    groups: list[dict[str, Any]] = []
    if isinstance(payload, dict):
        cmd_data = (payload.get("command") or {}).get("data") if isinstance(payload.get("command"), dict) else None
        if isinstance(cmd_data, dict) and isinstance(cmd_data.get("groups"), list):
            groups = [g for g in cmd_data["groups"] if isinstance(g, dict)]
        elif isinstance(payload.get("data"), dict) and isinstance(payload["data"].get("groups"), list):
            groups = [g for g in payload["data"]["groups"] if isinstance(g, dict)]
        elif isinstance(payload.get("groups"), list):
            groups = [g for g in payload["groups"] if isinstance(g, dict)]

    if not groups:
        return "未从 `agy usage --json` 响应中解析到额度分组数据。"

    gemini_groups = [g for g in groups if "gemini" in str(g.get("name") or "").lower()]
    other_groups = [g for g in groups if g not in gemini_groups]
    ordered = gemini_groups + other_groups

    sections: list[str] = []
    for group in ordered:
        g_name = str(group.get("name") or "Unknown Group").strip()
        buckets = [b for b in (group.get("buckets") or []) if isinstance(b, dict)]
        lines = [f"**{g_name}**"]
        if not buckets:
            lines.append("- （无配额项）")
        for bucket in buckets:
            b_id = str(bucket.get("id") or "").strip().lower()
            b_name = str(bucket.get("name") or bucket.get("id") or "Limit").strip()
            if "weekly" in b_id or "weekly" in b_name.lower():
                label = "Weekly（周额度剩余）"
            elif "5h" in b_id or "five hour" in b_name.lower() or "5-hour" in b_name.lower():
                label = "5-Hour（5小时额度剩余）"
            else:
                label = b_name
            pct = _format_fraction_pct(bucket.get("remaining_fraction"))
            reset = format_utc8_time(str(bucket.get("reset_time") or ""))
            lines.append(f"- **{label}**：`{pct}`（重置时间：`{reset}`）")
        sections.append("\n".join(lines))

    return "\n\n".join(sections)


def _split_bridge_chunks(text: str, limit: int = _MAX_BRIDGE_CARD_CHARS) -> list[str]:
    cleaned = (text or "").strip()
    if len(cleaned) <= limit:
        return [cleaned] if cleaned else [""]
    chunks: list[str] = []
    remaining = cleaned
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


def _clip_streaming_body(text: str, limit: int = _MAX_BRIDGE_CARD_CHARS) -> str:
    if len(text) <= limit:
        return text
    marker = "\n…（输出较长，完成后将自动拆卡展示完整内容）…\n"
    keep_head = min(400, limit // 4)
    keep_tail = max(200, limit - keep_head - len(marker))
    return text[:keep_head].rstrip() + marker + text[-keep_tail:].lstrip()


def _format_denied_items(
    denied_actions: list[Any],
    denied_commands: list[Any],
    secrets: Iterable[str],
) -> str:
    lines: list[str] = []
    for cmd in denied_commands or []:
        cleaned = redact_common_credentials(str(cmd).strip(), secrets)
        if cleaned:
            lines.append(f"- `{cleaned}`")
    if not lines:
        for item in denied_actions or []:
            if isinstance(item, dict):
                name = str(item.get("display_name") or item.get("action") or item.get("tool") or "action").strip()
                detail = str(item.get("command") or item.get("detail") or "").strip()
                if detail:
                    lines.append(f"- {name}: `{redact_common_credentials(detail, secrets)}`")
                else:
                    lines.append(f"- {name}")
            else:
                cleaned = redact_common_credentials(str(item).strip(), secrets)
                if cleaned:
                    lines.append(f"- {cleaned}")
    return "\n".join(lines) or "- （未返回具体被拦截命令）"


@dataclass
class _ActiveBridgeTask:
    token: str
    kind: str  # "gem" | "agy"
    node_id: str
    action_id: str
    workspace: str
    open_id: str
    chat_id: str
    task: asyncio.Task | None = None
    approval_id: str = ""
    cancelled: bool = False
    started_at: float = field(default_factory=time.monotonic)


class _BridgeCardController:
    """Manages one streaming Feishu status card with >=1.6s throttling & overflow splitting."""

    def __init__(
        self,
        service: LocalBridgeService,
        chat_id: str,
        *,
        title: str,
        template: str = "wathet",
        cancel_token: str = "",
        route_kind: str = "",
        route_workspace: str = "",
        route_conversation_id: str = "",
        patch_interval: float = _DEFAULT_PATCH_INTERVAL,
    ):
        self._service = service
        self._chat_id = chat_id
        self.title = title
        self.template = template
        self.cancel_token = cancel_token
        self.route_kind = route_kind
        self.route_workspace = route_workspace
        self.route_conversation_id = route_conversation_id
        self._patch_interval = max(0.0, float(patch_interval))

        self.message_id: str = ""
        self.sent_message_ids: list[str] = []
        self._lock = asyncio.Lock()
        self._last_patch_at: float = 0.0
        self._last_rendered: tuple[str, str, str, str] | None = None
        self._pending: tuple[str, str, str] | None = None
        self._flush_task: asyncio.Task | None = None
        self._finished = False

    async def start(self, initial_text: str) -> str:
        redacted = self._service._redact(initial_text)
        clipped = _clip_streaming_body(redacted)
        card = build_status_card(
            clipped,
            title=self.title,
            template=self.template,
            cancel_token=self.cancel_token,
        )
        ok, _, msg_id = await self._service._app.feishu.send_card(
            self._chat_id, card, receive_id_type="chat_id"
        )
        self._last_patch_at = time.monotonic()
        self._last_rendered = (clipped, self.title, self.template, self.cancel_token)
        if ok and msg_id:
            self.message_id = msg_id
            self.sent_message_ids.append(msg_id)
            await self._record_route(msg_id)
        return self.message_id

    async def set_route_conversation(self, conversation_id: str) -> None:
        if not conversation_id or conversation_id == self.route_conversation_id:
            return
        self.route_conversation_id = conversation_id
        for mid in list(self.sent_message_ids):
            await self._record_route(mid)

    async def _record_route(self, message_id: str) -> None:
        if not message_id or not self.route_kind:
            return
        await self._service.record_message_route(
            message_id,
            kind=self.route_kind,
            workspace=self.route_workspace,
            conversation_id=self.route_conversation_id,
        )

    async def update(
        self,
        text: str,
        *,
        title: str | None = None,
        template: str | None = None,
    ) -> None:
        if self._finished:
            return
        use_title = self.title if title is None else title
        use_template = self.template if template is None else template
        redacted = _clip_streaming_body(self._service._redact(text))
        async with self._lock:
            if self._finished:
                return
            elapsed = time.monotonic() - self._last_patch_at
            if elapsed >= self._patch_interval:
                self._cancel_deferred()
                await self._apply_patch_locked(redacted, use_title, use_template, self.cancel_token)
            else:
                self._pending = (redacted, use_title, use_template)
                if self._flush_task is None or self._flush_task.done():
                    delay = max(0.01, self._patch_interval - elapsed)
                    self._flush_task = asyncio.create_task(self._deferred_flush(delay))

    async def _deferred_flush(self, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        async with self._lock:
            if self._finished or self._pending is None:
                return
            text, title, template = self._pending
            self._pending = None
            await self._apply_patch_locked(text, title, template, self.cancel_token)

    def _cancel_deferred(self) -> None:
        self._pending = None
        if self._flush_task is not None and not self._flush_task.done():
            self._flush_task.cancel()
        self._flush_task = None

    async def _apply_patch_locked(
        self,
        text: str,
        title: str,
        template: str,
        cancel_token: str,
    ) -> None:
        state = (text, title, template, cancel_token)
        if state == self._last_rendered:
            return
        card = build_status_card(text, title=title, template=template, cancel_token=cancel_token)
        if self.message_id:
            await self._service._app.feishu.patch_card(self.message_id, card)
        else:
            ok, _, msg_id = await self._service._app.feishu.send_card(
                self._chat_id, card, receive_id_type="chat_id"
            )
            if ok and msg_id:
                self.message_id = msg_id
                self.sent_message_ids.append(msg_id)
                await self._record_route(msg_id)
        self._last_patch_at = time.monotonic()
        self._last_rendered = state

    async def patch_now(
        self,
        text: str,
        *,
        title: str | None = None,
        template: str | None = None,
        cancel_token: str | None = None,
    ) -> None:
        """Immediately patch the card without finishing it (e.g. approval pause or watchdog)."""
        async with self._lock:
            if self._finished:
                return
            self._cancel_deferred()
            use_title = self.title if title is None else title
            use_template = self.template if template is None else template
            use_token = self.cancel_token if cancel_token is None else cancel_token
            self.title = use_title
            self.template = use_template
            self.cancel_token = use_token
            redacted = _clip_streaming_body(self._service._redact(text))
            await self._apply_patch_locked(redacted, use_title, use_template, use_token)

    async def reopen(self, *, cancel_token: str, title: str | None = None, template: str = "wathet") -> None:
        async with self._lock:
            self._finished = False
            self.cancel_token = cancel_token
            if title is not None:
                self.title = title
            self.template = template

    async def finish(
        self,
        text: str,
        *,
        title: str | None = None,
        template: str = "green",
    ) -> None:
        async with self._lock:
            self._finished = True
            self._cancel_deferred()
            use_title = self.title if title is None else title
            self.title = use_title
            self.template = template
            self.cancel_token = ""
            redacted = self._service._redact(text)
            chunks = _split_bridge_chunks(redacted, _MAX_BRIDGE_CARD_CHARS)
            await self._apply_patch_locked(chunks[0], use_title, template, "")
            if self.message_id:
                await self._record_route(self.message_id)
            total = len(chunks)
            for idx in range(1, total):
                cont_title = f"{use_title}（续 {idx + 1}/{total}）" if use_title else f"续 {idx + 1}/{total}"
                cont_card = build_status_card(
                    chunks[idx],
                    title=cont_title,
                    template=template,
                    cancel_token="",
                )
                ok, _, extra_id = await self._service._app.feishu.send_card(
                    self._chat_id, cont_card, receive_id_type="chat_id"
                )
                if ok and extra_id:
                    self.sent_message_ids.append(extra_id)
                    await self._record_route(extra_id)


class LocalBridgeService:
    """Orchestrates Feishu local bridge commands and reply-to-continue threads."""

    def __init__(self, app: Any, *, card_patch_interval: float = _DEFAULT_PATCH_INTERVAL):
        self._app = app
        self.card_patch_interval = card_patch_interval
        self._initial_secrets: set[str] = set(collect_config_secrets(getattr(app, "config", None)))
        self._msg_routes: dict[str, dict[str, Any]] = {}
        self._loaded = False
        self._routes_lock = asyncio.Lock()
        self._user_state_lock = asyncio.Lock()
        self._active_by_token: dict[str, _ActiveBridgeTask] = {}

    async def start(self) -> None:
        """Load persisted Feishu message route map from SQLite KV into memory."""
        self._loaded = True
        storage = getattr(self._app, "storage", None)
        if storage is None:
            return
        raw = await storage.kv_get(_MSG_ROUTES_KV_KEY)
        if not raw:
            return
        try:
            parsed = json.loads(raw)
        except ValueError:
            return
        if isinstance(parsed, dict):
            self._msg_routes = {
                str(k): v
                for k, v in parsed.items()
                if isinstance(k, str) and k and isinstance(v, dict)
            }

    async def stop(self) -> None:
        """Cancel any active bridge waiter tasks on shutdown."""
        for active in list(self._active_by_token.values()):
            active.cancelled = True
            if active.approval_id:
                try:
                    self._app.engine.approvals.resolve(active.approval_id, False)
                except Exception:
                    pass
            if active.task is not None and not active.task.done():
                active.task.cancel()
        self._active_by_token.clear()

    def _permitted_users(self) -> set[str]:
        cfg = self._app.config.feishu
        return set(cfg.admin_users or []) | set(cfg.allowed_users or [])

    def _all_secrets(self) -> list[str]:
        combined = set(self._initial_secrets)
        cfg = getattr(self._app, "config", None)
        if cfg is not None:
            combined.update(collect_config_secrets(cfg))
        combined.update(getattr(self._app, "settings_secrets", ()) or ())
        return sorted((s for s in combined if s), key=len, reverse=True)

    def _redact(self, text: str) -> str:
        return redact_common_credentials(str(text or ""), self._all_secrets())

    def is_bridge_message(self, message: ChannelMessage) -> bool:
        """Fast synchronous check used by ChatRouter.on_message() to skip debouncing."""
        if message.channel != "feishu":
            return False
        if parse_bridge_command(message.text) is not None:
            return True
        if not message.is_group:
            parent_id = str((message.raw or {}).get("parent_id") or "").strip()
            if parent_id and parent_id in self._msg_routes:
                return True
        return False

    async def record_message_route(
        self,
        feishu_msg_id: str,
        *,
        kind: str,
        workspace: str = "",
        conversation_id: str = "",
    ) -> None:
        if not feishu_msg_id:
            return
        async with self._routes_lock:
            self._msg_routes[feishu_msg_id] = {
                "kind": kind,
                "workspace": workspace,
                "conversation_id": conversation_id,
                "ts": now(),
            }
            if len(self._msg_routes) > _MAX_MSG_ROUTES:
                sorted_items = sorted(
                    self._msg_routes.items(),
                    key=lambda kv: float(kv[1].get("ts") or 0.0),
                    reverse=True,
                )
                self._msg_routes = dict(sorted_items[:_MAX_MSG_ROUTES])
            storage = getattr(self._app, "storage", None)
            if storage is not None:
                await storage.kv_set(
                    _MSG_ROUTES_KV_KEY,
                    json.dumps(self._msg_routes, ensure_ascii=False),
                )

    async def _load_user_state(self, open_id: str) -> dict[str, Any]:
        storage = getattr(self._app, "storage", None)
        if storage is None or not open_id:
            return {"default_workspace": "", "agy_sessions": {}}
        raw = await storage.kv_get(f"{_USER_STATE_KV_PREFIX}{open_id}")
        if not raw:
            return {"default_workspace": "", "agy_sessions": {}}
        try:
            data = json.loads(raw)
        except ValueError:
            return {"default_workspace": "", "agy_sessions": {}}
        if not isinstance(data, dict):
            return {"default_workspace": "", "agy_sessions": {}}
        sessions = data.get("agy_sessions")
        return {
            "default_workspace": str(data.get("default_workspace") or ""),
            "agy_sessions": dict(sessions) if isinstance(sessions, dict) else {},
        }

    async def _save_user_state(self, open_id: str, state: dict[str, Any]) -> None:
        storage = getattr(self._app, "storage", None)
        if storage is None or not open_id:
            return
        await storage.kv_set(
            f"{_USER_STATE_KV_PREFIX}{open_id}",
            json.dumps(state, ensure_ascii=False),
        )

    async def _save_agy_session(self, open_id: str, workspace: str, conversation_id: str) -> None:
        if not open_id or not workspace or not conversation_id:
            return
        async with self._user_state_lock:
            state = await self._load_user_state(open_id)
            state.setdefault("agy_sessions", {})[workspace] = conversation_id
            await self._save_user_state(open_id, state)

    async def _send_simple_card(
        self,
        chat_id: str,
        text: str,
        *,
        title: str = "",
        template: str = "wathet",
        route_kind: str = "",
        route_workspace: str = "",
        route_conversation_id: str = "",
    ) -> str:
        redacted = self._redact(text)
        chunks = _split_bridge_chunks(redacted, _MAX_BRIDGE_CARD_CHARS)
        first_id = ""
        for idx, chunk in enumerate(chunks):
            chunk_title = title if idx == 0 else (f"{title}（续 {idx + 1}/{len(chunks)}）" if title else "")
            card = build_status_card(chunk, title=chunk_title, template=template, cancel_token="")
            ok, _, msg_id = await self._app.feishu.send_card(chat_id, card, receive_id_type="chat_id")
            if ok and msg_id:
                if not first_id:
                    first_id = msg_id
                if route_kind:
                    await self.record_message_route(
                        msg_id,
                        kind=route_kind,
                        workspace=route_workspace,
                        conversation_id=route_conversation_id,
                    )
        return first_id

    # ------------------------------------------------------------------
    # Entry point & cancel callback
    # ------------------------------------------------------------------

    async def try_handle(self, message: ChannelMessage) -> bool:
        """Handle explicit bridge commands or replies to recorded bridge cards."""
        if message.channel != "feishu":
            return False
        if not self._loaded:
            await self.start()

        cmd = parse_bridge_command(message.text)
        parent_id = str((message.raw or {}).get("parent_id") or "").strip()
        reply_route = self._msg_routes.get(parent_id) if parent_id else None

        if cmd is None and reply_route is None:
            return False

        # Enforce single-chat (p2p) + admin_users | allowed_users whitelist.
        if message.is_group:
            if cmd is not None:
                await self._send_simple_card(
                    message.chat_id,
                    "本地桥接命令仅支持管理员/白名单单聊使用，群聊中不可调用。",
                    title="本地桥接限制",
                    template="orange",
                )
            return True

        if message.sender_id not in self._permitted_users():
            await self._send_simple_card(
                message.chat_id,
                "当前账号不在飞书白名单中，无法使用本地桥接命令。",
                title="权限受限",
                template="red",
            )
            return True

        if cmd is None and reply_route is not None:
            route_kind = str(reply_route.get("kind") or "")
            prompt = message.text.strip()
            if not prompt:
                return True
            if route_kind == "gem":
                await self._handle_gem(message, BridgeCommand(kind="gem", prompt=prompt))
                return True
            if route_kind == "agy":
                await self._handle_agy(
                    message,
                    BridgeCommand(kind="agy", prompt=prompt),
                    reply_route=reply_route,
                )
                return True
            return False

        assert cmd is not None
        if cmd.kind == "gem":
            await self._handle_gem(message, cmd)
        elif cmd.kind == "agy_use":
            await self._handle_agy_use(message, cmd)
        elif cmd.kind == "agy":
            await self._handle_agy(message, cmd, reply_route=reply_route)
        elif cmd.kind == "shot":
            await self._handle_shot(message, cmd)
        elif cmd.kind == "quota":
            await self._handle_quota(message)
        elif cmd.kind == "cancel":
            await self._handle_cancel(message, cmd)
        return True

    async def handle_cancel_callback(self, token: str) -> bool:
        """Invoked by FeishuChannel when user clicks the '停止任务' card button."""
        active = self._active_by_token.get(token)
        if active is None or active.cancelled:
            return False
        await self._cancel_active(active)
        return True

    async def _cancel_active(self, active: _ActiveBridgeTask) -> None:
        active.cancelled = True
        if active.approval_id:
            try:
                self._app.engine.approvals.resolve(active.approval_id, False)
            except Exception:
                pass
        if active.node_id and active.action_id:
            try:
                await self._app.nodes.cancel_action(active.node_id, active.action_id)
            except Exception as exc:
                logger.warning("Failed to send cancel_action (%s): %s", active.action_id, type(exc).__name__)
        if active.task is not None and not active.task.done():
            active.task.cancel()

    # ------------------------------------------------------------------
    # /cancel
    # ------------------------------------------------------------------

    async def _handle_cancel(self, message: ChannelMessage, cmd: BridgeCommand) -> None:
        all_active = [a for a in self._active_by_token.values() if not a.cancelled]
        candidates = [a for a in all_active if a.open_id == message.sender_id]
        if not candidates and message.sender_id in set(self._app.config.feishu.admin_users or []):
            candidates = all_active

        if not candidates:
            await self._send_simple_card(
                message.chat_id,
                "当前没有运行中的本地桥接任务。",
                title="取消任务",
                template="grey",
            )
            return

        target = cmd.target.strip()
        selected: list[_ActiveBridgeTask] = []
        if not target:
            if len(candidates) == 1:
                selected = [candidates[0]]
            else:
                listing = "\n".join(
                    f"- `{'gem' if a.kind == 'gem' else '@' + a.workspace}`"
                    for a in candidates
                )
                await self._send_simple_card(
                    message.chat_id,
                    f"当前有多个运行中的任务，请指定要取消的目标：\n{listing}\n\n示例：`/cancel gem`、`/cancel @工作区` 或 `/cancel all`",
                    title="请选择要取消的任务",
                    template="orange",
                )
                return
        elif target.lower() == "all":
            selected = list(candidates)
        elif target.lower() == "gem":
            selected = [a for a in candidates if a.kind == "gem"]
        elif target.lower() == "agy":
            agy_tasks = [a for a in candidates if a.kind == "agy"]
            if len(agy_tasks) == 1:
                selected = agy_tasks
            elif len(agy_tasks) > 1:
                listing = ", ".join(f"`@{a.workspace}`" for a in agy_tasks)
                await self._send_simple_card(
                    message.chat_id,
                    f"当前有多个 AGY 任务在运行：{listing}，请使用 `/cancel @别名` 指定工作区。",
                    title="请指定工作区",
                    template="orange",
                )
                return
        else:
            ws_target = target.lstrip("@").lower()
            selected = [a for a in candidates if a.kind == "agy" and a.workspace.lower() == ws_target]

        if not selected:
            listing = ", ".join(
                f"`{'gem' if a.kind == 'gem' else '@' + a.workspace}`"
                for a in candidates
            )
            await self._send_simple_card(
                message.chat_id,
                f"未找到匹配的运行中任务 `{target}`。当前活动任务：{listing}",
                title="取消任务",
                template="orange",
            )
            return

        labels: list[str] = []
        for item in selected:
            await self._cancel_active(item)
            labels.append("Gemini" if item.kind == "gem" else f"AGY @{item.workspace}")
        await self._send_simple_card(
            message.chat_id,
            f"已发送取消指令：{', '.join(labels)}。",
            title="任务已取消",
            template="grey",
        )

    # ------------------------------------------------------------------
    # /quota
    # ------------------------------------------------------------------

    async def _handle_quota(self, message: ChannelMessage) -> None:
        node_id = self._app.nodes.online_node_for_capability("agy_quota")
        if not node_id:
            await self._send_simple_card(
                message.chat_id,
                "当前没有在线的支持 AGY 额度查询的本地 Windows 节点，请先启动 `svior-desktop`。",
                title="AGY 额度查询",
                template="red",
            )
            return
        try:
            resp = await self._app.nodes.call_streaming_tool(
                node_id,
                "agy_quota",
                {},
                timeout=30.0,
            )
        except (NodeOfflineError, TimeoutError, Exception) as exc:
            await self._send_simple_card(
                message.chat_id,
                f"查询 AGY 额度失败：{type(exc).__name__}: {exc}",
                title="AGY 额度查询失败",
                template="red",
            )
            return

        if not resp.get("ok"):
            err = resp.get("error") or resp.get("output") or "未知错误"
            await self._send_simple_card(
                message.chat_id,
                f"查询 AGY 额度失败：{err}",
                title="AGY 额度查询失败",
                template="red",
            )
            return

        data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
        body = format_quota_markdown(data)
        await self._send_simple_card(
            message.chat_id,
            body,
            title="AGY 账号额度 · Gemini Models",
            template="wathet",
        )

    # ------------------------------------------------------------------
    # /shot [full]
    # ------------------------------------------------------------------

    async def _handle_shot(self, message: ChannelMessage, cmd: BridgeCommand) -> None:
        node_id = self._app.nodes.online_node_for_capability("ego_shot")
        if not node_id:
            await self._send_simple_card(
                message.chat_id,
                "当前没有在线的支持 EgoLite 截图的本地 Windows 节点，请先启动 `svior-desktop`。",
                title="页面截图",
                template="red",
            )
            return
        try:
            resp = await self._app.nodes.call_streaming_tool(
                node_id,
                "ego_shot",
                {"full_page": bool(cmd.full_page), "space_name": "svior-gemini"},
                timeout=40.0,
            )
        except (NodeOfflineError, TimeoutError, Exception) as exc:
            await self._send_simple_card(
                message.chat_id,
                f"截取本机 Gemini 页面失败：{type(exc).__name__}: {exc}",
                title="页面截图失败",
                template="red",
            )
            return

        data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
        data_b64 = str(data.get("data_b64") or "").strip()
        if not resp.get("ok") or not data_b64:
            err = resp.get("error") or resp.get("output") or "未获取到截图数据"
            await self._send_simple_card(
                message.chat_id,
                f"截取本机 Gemini 页面失败：{err}",
                title="页面截图失败",
                template="red",
            )
            return

        try:
            image_bytes = base64.b64decode(data_b64)
        except Exception:
            await self._send_simple_card(
                message.chat_id,
                "截图数据解码失败。",
                title="页面截图失败",
                template="red",
            )
            return

        filename = "gemini_full.png" if cmd.full_page else "gemini_shot.png"
        ok, err, _ = await self._app.feishu.send_image(
            message.chat_id,
            image_bytes,
            receive_id_type="chat_id",
            filename=filename,
        )
        if not ok:
            await self._send_simple_card(
                message.chat_id,
                f"截图已生成，但上传/发送到飞书失败：{err}",
                title="图片发送失败",
                template="red",
            )

    # ------------------------------------------------------------------
    # /gem [new] <prompt>
    # ------------------------------------------------------------------

    async def _handle_gem(self, message: ChannelMessage, cmd: BridgeCommand) -> None:
        if not cmd.prompt:
            await self._send_simple_card(
                message.chat_id,
                "用法：`/gem <问题>` 续聊，或 `/gem new <问题>` 开启新对话。\n也可直接回复 Gemini 卡片继续对话，或发 `/shot` 截屏。",
                title="Gemini 桥接用法",
                template="wathet",
            )
            return

        node_id = self._app.nodes.online_node_for_capability("ego_gem")
        if not node_id:
            await self._send_simple_card(
                message.chat_id,
                "当前没有在线的支持 EgoLite Gemini 的本地 Windows 节点，请先启动 `svior-desktop`。",
                title="Gemini 离线",
                template="red",
            )
            return

        token = new_id("brg")
        action_id = new_id("act")
        title = "Gemini · 新对话" if cmd.new_chat else "Gemini"
        card = _BridgeCardController(
            self,
            message.chat_id,
            title=title,
            template="wathet",
            cancel_token=token,
            route_kind="gem",
            patch_interval=self.card_patch_interval,
        )
        await card.start("状态：正在连接本机 EgoLite Gemini 页面…")

        active = _ActiveBridgeTask(
            token=token,
            kind="gem",
            node_id=node_id,
            action_id=action_id,
            workspace="",
            open_id=message.sender_id,
            chat_id=message.chat_id,
        )
        self._active_by_token[token] = active
        status_note = ""
        in_flight_images: set[asyncio.Task] = set()

        async def _push_image(img_bytes: bytes, filename: str) -> None:
            try:
                await self._app.feishu.send_image(
                    message.chat_id,
                    img_bytes,
                    receive_id_type="chat_id",
                    filename=filename,
                )
            except Exception as exc:
                logger.warning("Failed to push Gemini rpc_image: %s", type(exc).__name__)

        async def on_progress(frame: dict[str, Any]) -> None:
            nonlocal status_note
            ftype = frame.get("type")
            if ftype == "rpc_image":
                data_b64 = str(frame.get("data_b64") or "").strip()
                reason = str(frame.get("reason") or "").strip()
                caption = self._redact(str(frame.get("caption") or "").strip())
                if data_b64:
                    try:
                        img_bytes = base64.b64decode(data_b64)
                    except Exception as exc:
                        logger.warning("Failed to decode Gemini rpc_image: %s", type(exc).__name__)
                    else:
                        img_task = asyncio.create_task(
                            _push_image(img_bytes, f"gemini_{reason or 'snap'}.png")
                        )
                        in_flight_images.add(img_task)
                        img_task.add_done_callback(in_flight_images.discard)
                        await img_task
                if reason == "needs_login":
                    status_note = "⚠️ 检测到需要登录或人机验证，已推送现场截图，请在电脑端 EgoLite 窗口处理。"
                    await card.patch_now(status_note, title="Gemini · 需要登录/验证", template="orange")
                elif reason == "timeout":
                    extra = caption or "Gemini 生成超时，已推送当前页面现场截图。"
                    status_note = f"⏱️ {extra}"
                    await card.patch_now(status_note, title="Gemini · 超时", template="orange")
                else:
                    extra = caption or "仍在等待 Gemini 生成回复，可随时点击「停止任务」。"
                    status_note = f"⏱️ 等待已达 60 秒，已推送现场截图。\n{extra}"
                    await card.patch_now(status_note, title=title, template="wathet")
                return

            if ftype == "rpc_progress":
                stage = str(frame.get("stage") or "").strip()
                preview = str(frame.get("text") or "").strip()
                stage_label = {
                    "started": "已接入 Gemini 页面",
                    "sent": "已发送提问，等待回复…",
                    "generating": "Gemini 正在生成回复…",
                }.get(stage, stage or "处理中…")
                parts = [f"状态：{stage_label}"]
                if status_note:
                    parts.append(status_note)
                if preview:
                    parts.append(preview)
                await card.update("\n\n".join(parts), title=title, template="wathet")

        rpc_task = asyncio.create_task(
            self._app.nodes.call_streaming_tool(
                node_id,
                "ego_gem",
                {
                    "prompt": cmd.prompt,
                    "new_chat": bool(cmd.new_chat),
                    "timeout_secs": 300,
                    "watchdog_secs": 60,
                    "space_name": "svior-gemini",
                },
                timeout=330.0,
                on_progress=on_progress,
                action_id=action_id,
            )
        )
        active.task = rpc_task

        try:
            resp = await rpc_task
            wait_progress = getattr(self._app.nodes, "wait_progress", None)
            if callable(wait_progress):
                await wait_progress(action_id, timeout=10.0)
            else:
                await asyncio.sleep(0)
            if in_flight_images:
                await asyncio.gather(*list(in_flight_images), return_exceptions=True)
        except asyncio.CancelledError:
            if active.cancelled:
                await card.finish("任务已取消。", title="Gemini · 已取消", template="grey")
                return
            raise
        except (NodeOfflineError, TimeoutError, Exception) as exc:
            await card.finish(f"执行失败：{type(exc).__name__}: {exc}", title="Gemini · 失败", template="red")
            return
        finally:
            self._active_by_token.pop(token, None)

        data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
        if active.cancelled or data.get("cancelled"):
            await card.finish("任务已取消。", title="Gemini · 已取消", template="grey")
            return

        if not resp.get("ok") and (resp.get("error") == "busy" or data.get("busy")):
            await card.finish(
                "本机 Gemini 页面正在处理另一条对话，请稍候或发送 `/cancel gem` 中断当前任务。",
                title="Gemini · 忙碌",
                template="orange",
            )
            return

        if data.get("needs_login"):
            reason = str(data.get("reason") or "需要登录或人机验证")
            url = str(data.get("url") or "").strip()
            url_line = f"\n页面：`{url}`" if url else ""
            await card.finish(
                f"⚠️ **需要电脑端人工处理**（{reason}）{url_line}\n请在本机 EgoLite 窗口完成操作后，直接回复此卡片重试。",
                title="Gemini · 需要登录/验证",
                template="orange",
            )
            return

        if not resp.get("ok"):
            err = str(resp.get("error") or data.get("reason") or resp.get("output") or "未知错误")
            if data.get("reason") == "timeout":
                partial = str(data.get("response") or "").strip()
                body = f"执行失败：{err}"
                if partial:
                    body += f"\n\n已生成的部分内容：\n\n{partial}"
                await card.finish(body, title="Gemini · 超时", template="orange")
                return
            await card.finish(f"执行失败：{err}", title="Gemini · 失败", template="red")
            return

        reply_text = str(data.get("response") or resp.get("output") or "").strip()
        elapsed = data.get("elapsed_secs")
        try:
            elapsed_val = float(elapsed) if elapsed is not None else (time.monotonic() - active.started_at)
        except (TypeError, ValueError):
            elapsed_val = time.monotonic() - active.started_at
        body = reply_text or "（未提取到回复正文，可发送 `/shot` 查看页面现场）"
        final_text = f"{body}\n\n---\n耗时：`{elapsed_val:.1f}s` · 回复此卡片可继续对话"
        await card.finish(final_text, title="Gemini", template="green")

    # ------------------------------------------------------------------
    # /agy use <alias>
    # ------------------------------------------------------------------

    async def _handle_agy_use(self, message: ChannelMessage, cmd: BridgeCommand) -> None:
        node_id = self._app.nodes.online_node_for_capability("agy_run")
        if not node_id:
            await self._send_simple_card(
                message.chat_id,
                "当前没有在线的支持 AGY 的本地 Windows 节点，请先启动 `svior-desktop`。",
                title="AGY 工作区",
                template="red",
            )
            return

        workspaces = self._app.nodes.node_workspaces(node_id)
        ws_display = ", ".join(f"`@{w}`" for w in workspaces) or "（无）"

        if not cmd.workspace:
            state = await self._load_user_state(message.sender_id)
            current = state.get("default_workspace") or (workspaces[0] if workspaces else "未设置")
            await self._send_simple_card(
                message.chat_id,
                f"**当前默认工作区**：`@{current}`\n**可用工作区**：{ws_display}\n\n切换命令：`/agy use <别名>`",
                title="AGY 工作区",
                template="wathet",
            )
            return

        if cmd.workspace not in workspaces:
            await self._send_simple_card(
                message.chat_id,
                f"未找到工作区 `@{cmd.workspace}`。\n在线节点 `{node_id}` 可用工作区：{ws_display}",
                title="工作区不存在",
                template="orange",
            )
            return

        async with self._user_state_lock:
            state = await self._load_user_state(message.sender_id)
            state["default_workspace"] = cmd.workspace
            await self._save_user_state(message.sender_id, state)

        await self._send_simple_card(
            message.chat_id,
            f"已将默认工作区切换为 `@{cmd.workspace}`。\n后续 `/agy <任务>` 将默认在该工作区执行。",
            title="AGY 默认工作区已更新",
            template="green",
        )

    # ------------------------------------------------------------------
    # /agy [new] [@alias] [--turbo] <prompt>
    # ------------------------------------------------------------------

    @staticmethod
    def _ws_header(workspace: str, workspace_path: str = "", mode: str = "default") -> str:
        path_suffix = f"（`{workspace_path}`）" if workspace_path else ""
        mode_suffix = " · 模式：`turbo`" if mode == "turbo" else ""
        return f"**工作区**：`@{workspace}`{path_suffix}{mode_suffix}"

    async def _request_bridge_approval(
        self,
        message: ChannelMessage,
        *,
        summary: str,
        detail: str,
        active: _ActiveBridgeTask | None = None,
    ) -> bool:
        req = ApprovalRequest(
            session_id=f"feishu:u:{message.sender_id}",
            kind="local_bridge",
            summary=summary,
            detail=self._redact(detail),
        )
        if active is not None:
            active.approval_id = req.id

        async def notify() -> None:
            await self._app.feishu.send_approval_card(
                message.chat_id,
                req,
                receive_id_type="chat_id",
            )

        try:
            return bool(await self._app.engine.approvals.request(req, notify))
        finally:
            if active is not None and active.approval_id == req.id:
                active.approval_id = ""

    async def _handle_agy(
        self,
        message: ChannelMessage,
        cmd: BridgeCommand,
        *,
        reply_route: dict[str, Any] | None = None,
    ) -> None:
        node_id = self._app.nodes.online_node_for_capability("agy_run")
        if not node_id:
            await self._send_simple_card(
                message.chat_id,
                "当前没有在线的支持 AGY 的本地 Windows 节点，请先启动 `svior-desktop`。",
                title="AGY 离线",
                template="red",
            )
            return

        workspaces = self._app.nodes.node_workspaces(node_id)
        ws_display = ", ".join(f"`@{w}`" for w in workspaces) or "（无）"

        if not cmd.prompt:
            await self._send_simple_card(
                message.chat_id,
                f"用法：`/agy [new] [@别名] [--turbo] <任务>` 或 `/agy use <别名>`\n可用工作区：{ws_display}",
                title="AGY 用法",
                template="wathet",
            )
            return

        if not workspaces:
            await self._send_simple_card(
                message.chat_id,
                f"在线节点 `{node_id}` 未配置任何工作区白名单，请先在 `svior-desktop` 中配置 `workspaces`。",
                title="AGY 未配置工作区",
                template="orange",
            )
            return

        user_state = await self._load_user_state(message.sender_id)
        route_ws = str((reply_route or {}).get("workspace") or "")
        default_ws = str(user_state.get("default_workspace") or "")

        # Priority: explicit @alias > reply card workspace > default_workspace > first node workspace.
        workspace = cmd.workspace or route_ws or default_ws or workspaces[0]
        if workspace not in workspaces:
            if not cmd.workspace and not route_ws and default_ws and workspaces:
                workspace = workspaces[0]
            else:
                await self._send_simple_card(
                    message.chat_id,
                    f"工作区 `@{workspace}` 不在节点 `{node_id}` 的白名单中。\n可用工作区：{ws_display}",
                    title="工作区无效",
                    template="orange",
                )
                return

        if cmd.new_chat:
            conv_id = ""
        elif reply_route and route_ws == workspace and reply_route.get("conversation_id"):
            conv_id = str(reply_route["conversation_id"])
        else:
            conv_id = str((user_state.get("agy_sessions") or {}).get(workspace) or "")

        # Tier-1 pre-flight safety gate: explicit --turbo OR destructive regex.
        high_risk = detect_high_risk_prompt(cmd.prompt)
        if cmd.turbo or high_risk:
            reasons: list[str] = []
            if cmd.turbo:
                reasons.append("显式启用 --turbo（跳过本地权限确认）")
            if high_risk:
                reasons.append(f"命中高危操作模式：{high_risk}")
            approved = await self._request_bridge_approval(
                message,
                summary=f"AGY 高风险操作确认（工作区 @{workspace}）",
                detail=(
                    f"原因：{'；'.join(reasons)}\n"
                    f"工作区：@{workspace}\n"
                    f"任务：{cmd.prompt[:800]}"
                ),
            )
            if not approved:
                await self._send_simple_card(
                    message.chat_id,
                    f"{self._ws_header(workspace)}\n\n审批已拒绝或超时，未执行该 AGY 任务。",
                    title=f"AGY · @{workspace} · 未批准",
                    template="grey",
                )
                return

        mode = "turbo" if cmd.turbo else "default"
        workspace_path = ""
        title = f"AGY · @{workspace}"
        token = new_id("brg")

        card = _BridgeCardController(
            self,
            message.chat_id,
            title=title,
            template="wathet",
            cancel_token=token,
            route_kind="agy",
            route_workspace=workspace,
            route_conversation_id=conv_id,
            patch_interval=self.card_patch_interval,
        )
        await card.start(f"{self._ws_header(workspace, workspace_path, mode)}\n\n状态：正在连接本机 AGY 并启动任务…")

        async def _execute_agy_round(
            round_prompt: str,
            round_mode: str,
            round_conv_id: str,
            round_token: str,
        ) -> tuple[dict[str, Any] | None, _ActiveBridgeTask, str | None]:
            nonlocal workspace_path, conv_id
            action_id = new_id("act")
            active = _ActiveBridgeTask(
                token=round_token,
                kind="agy",
                node_id=node_id,
                action_id=action_id,
                workspace=workspace,
                open_id=message.sender_id,
                chat_id=message.chat_id,
            )
            self._active_by_token[round_token] = active
            streamed_text = ""
            last_tool = ""

            async def on_progress(frame: dict[str, Any]) -> None:
                nonlocal workspace_path, conv_id, streamed_text, last_tool
                if frame.get("type") != "rpc_progress":
                    return
                if frame.get("workspace_path"):
                    workspace_path = str(frame["workspace_path"])
                if frame.get("conversation_id"):
                    new_cid = str(frame["conversation_id"])
                    if new_cid and new_cid != conv_id:
                        conv_id = new_cid
                        await self._save_agy_session(message.sender_id, workspace, conv_id)
                        await card.set_route_conversation(conv_id)
                stage = str(frame.get("stage") or "").strip()
                tool_name = str(frame.get("tool_name") or "").strip()
                text_chunk = str(frame.get("text") or "").strip()
                if tool_name:
                    last_tool = tool_name
                if stage == "agent_response" and text_chunk:
                    streamed_text = text_chunk
                elif text_chunk and stage not in {"init"}:
                    streamed_text = text_chunk

                ws_line = self._ws_header(workspace, workspace_path, round_mode)
                status_parts = []
                if stage == "init":
                    status_parts.append("状态：已初始化工作区会话")
                elif last_tool:
                    status_parts.append(f"状态：执行工具 `{last_tool}`…")
                else:
                    status_parts.append(f"状态：{stage or '执行中…'}")
                if streamed_text:
                    status_parts.append(streamed_text)
                await card.update(f"{ws_line}\n\n" + "\n\n".join(status_parts), title=title, template="wathet")

            arguments: dict[str, Any] = {
                "workspace": workspace,
                "prompt": round_prompt,
                "mode": round_mode,
                "timeout_secs": 600,
            }
            if round_conv_id:
                arguments["conversation_id"] = round_conv_id

            rpc_task = asyncio.create_task(
                self._app.nodes.call_streaming_tool(
                    node_id,
                    "agy_run",
                    arguments,
                    timeout=630.0,
                    on_progress=on_progress,
                    action_id=action_id,
                )
            )
            active.task = rpc_task
            try:
                resp = await rpc_task
                return resp, active, None
            except asyncio.CancelledError:
                if active.cancelled:
                    return None, active, "cancelled"
                raise
            except (NodeOfflineError, TimeoutError, Exception) as exc:
                return None, active, f"{type(exc).__name__}: {exc}"
            finally:
                self._active_by_token.pop(round_token, None)

        # Round 1
        resp, active, err_msg = await _execute_agy_round(cmd.prompt, mode, conv_id, token)
        if err_msg == "cancelled" or active.cancelled:
            await card.finish(
                f"{self._ws_header(workspace, workspace_path, mode)}\n\n任务已取消。",
                title=f"AGY · @{workspace} · 已取消",
                template="grey",
            )
            return
        if err_msg is not None or resp is None:
            await card.finish(
                f"{self._ws_header(workspace, workspace_path, mode)}\n\n执行失败：{err_msg or '未知错误'}",
                title=f"AGY · @{workspace} · 失败",
                template="red",
            )
            return

        data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
        if data.get("workspace_path"):
            workspace_path = str(data["workspace_path"])
        if data.get("conversation_id"):
            conv_id = str(data["conversation_id"])
            await self._save_agy_session(message.sender_id, workspace, conv_id)
            await card.set_route_conversation(conv_id)

        if data.get("cancelled"):
            await card.finish(
                f"{self._ws_header(workspace, workspace_path, mode)}\n\n任务已取消。",
                title=f"AGY · @{workspace} · 已取消",
                template="grey",
            )
            return

        if not resp.get("ok") and (resp.get("error") == "busy" or data.get("busy")):
            busy_summary = str(data.get("summary") or "").strip()
            extra = f"\n当前任务：{busy_summary}" if busy_summary else ""
            await card.finish(
                f"{self._ws_header(workspace, workspace_path, mode)}\n\n"
                f"工作区 `@{workspace}` 正在执行其他任务，请稍候或发送 `/cancel @{workspace}` 中断。{extra}",
                title=f"AGY · @{workspace} · 忙碌",
                template="orange",
            )
            return

        # Tier-1 post-flight escalation: if denied_actions is non-empty, ask approval and auto-resume in turbo mode.
        denied_actions = data.get("denied_actions") or []
        denied_commands = data.get("denied_commands") or []
        if (denied_actions or denied_commands) and mode != "turbo":
            secrets = self._all_secrets()
            denied_md = _format_denied_items(denied_actions, denied_commands, secrets)
            partial_reply = str(data.get("response") or "").strip()
            partial_block = f"\n\n{partial_reply}" if partial_reply else ""
            await card.patch_now(
                f"{self._ws_header(workspace, workspace_path, mode)}{partial_block}\n\n"
                f"⚠️ **操作被本地沙箱拦截，等待飞书审批**\n{denied_md}\n\n"
                f"请在下方审批卡片点击「批准执行」，批准后将自动续接会话以 `turbo` 模式继续。",
                title=f"AGY · @{workspace} · 等待审批",
                template="orange",
                cancel_token="",
            )
            approved = await self._request_bridge_approval(
                message,
                summary=f"AGY 沙箱拦截提权审批（工作区 @{workspace}）",
                detail=(
                    f"工作区：@{workspace}\n"
                    f"会话：{conv_id or '当前'}\n"
                    f"被拦截操作：\n{denied_md}"
                ),
            )
            if not approved:
                await card.finish(
                    f"{self._ws_header(workspace, workspace_path, mode)}{partial_block}\n\n"
                    f"⚠️ 被拦截操作未获批准（已拒绝或超时）：\n{denied_md}",
                    title=f"AGY · @{workspace} · 审批未通过",
                    template="grey",
                )
                return

            # Approved -> auto-resume exact conversation_id with mode="turbo" into the SAME card.
            mode = "turbo"
            resume_token = new_id("brg")
            await card.reopen(cancel_token=resume_token, title=title, template="wathet")
            await card.patch_now(
                f"{self._ws_header(workspace, workspace_path, mode)}\n\n"
                f"状态：审批已通过，正在续接会话以 `turbo` 模式继续执行…",
                title=title,
                template="wathet",
                cancel_token=resume_token,
            )
            resume_prompt = (
                "上述被沙箱拦截的操作已获用户批准，请直接继续执行并完成原任务。"
                if conv_id
                else cmd.prompt
            )
            resp, active, err_msg = await _execute_agy_round(resume_prompt, "turbo", conv_id, resume_token)
            if err_msg == "cancelled" or active.cancelled:
                await card.finish(
                    f"{self._ws_header(workspace, workspace_path, mode)}\n\n任务已取消。",
                    title=f"AGY · @{workspace} · 已取消",
                    template="grey",
                )
                return
            if err_msg is not None or resp is None:
                await card.finish(
                    f"{self._ws_header(workspace, workspace_path, mode)}\n\n续跑失败：{err_msg or '未知错误'}",
                    title=f"AGY · @{workspace} · 失败",
                    template="red",
                )
                return
            data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
            if data.get("workspace_path"):
                workspace_path = str(data["workspace_path"])
            if data.get("conversation_id"):
                conv_id = str(data["conversation_id"])
                await self._save_agy_session(message.sender_id, workspace, conv_id)
                await card.set_route_conversation(conv_id)
            if data.get("cancelled"):
                await card.finish(
                    f"{self._ws_header(workspace, workspace_path, mode)}\n\n任务已取消。",
                    title=f"AGY · @{workspace} · 已取消",
                    template="grey",
                )
                return

        # Final render
        ok = bool(resp.get("ok"))
        response_text = str(data.get("response") or resp.get("output") or "").strip()
        if not ok and not response_text:
            response_text = f"执行失败：{resp.get('error') or '未知错误'}"
        if not response_text:
            response_text = "（任务已结束，无文本输出）"

        meta_bits: list[str] = []
        duration = data.get("duration_seconds")
        if duration is not None:
            try:
                meta_bits.append(f"耗时 `{float(duration):.1f}s`")
            except (TypeError, ValueError):
                pass
        num_turns = data.get("num_turns")
        if num_turns:
            meta_bits.append(f"轮次 `{num_turns}`")
        if conv_id:
            meta_bits.append(f"会话 `{conv_id[:8]}`")
        meta_bits.append("回复此卡片可继续当前工作区会话")

        final_body = f"{self._ws_header(workspace, workspace_path, mode)}\n\n{response_text}\n\n---\n{' · '.join(meta_bits)}"
        await card.finish(
            final_body,
            title=title if ok else f"AGY · @{workspace} · 失败",
            template="green" if ok else "red",
        )
