"""Cloud-side edge node gateway and NodeRegistry (ToolProvider).

Edge nodes (e.g. Windows ``svior-node``) initiate an authenticated reverse
WebSocket connection to ``/api/nodes/ws`` and publish a manifest of
``device_bound`` tools under ``node:<node_id>.<tool>``.

Design invariants:
- Fail-closed authentication: empty token or disabled config rejects all nodes.
- Single source of truth: cloud owns memory & task state; edge node owns local
  files and executes bounded tools + SHA-256 artifact probing without uploading
  private file contents.
- Offline resilience: known manifests persist in SQLite KV so background tasks
  calling an offline node's tool suspend cleanly into ``waiting_node`` instead
  of failing, and resume automatically when the node reconnects.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import hmac
import ipaddress
import json
import logging
import re
import time
from typing import Any, Awaitable, Callable

from fastapi import WebSocket, WebSocketDisconnect

from .bus import EventBus
from .config import NodesConfig
from .storage import Storage
from .types import Artifact, Event, EventKind, new_id, now

logger = logging.getLogger(__name__)

_NODE_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,32}$")
_MANIFESTS_KV_KEY = "nodes:known_manifests"

NodeOnlineHook = Callable[[str], Awaitable[None]]
ProgressCallback = Callable[[dict[str, Any]], Awaitable[None]]


_TAILSCALE_NETS = (
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("fd7a:115c:a1e0::/48"),
)


def _is_trusted_tailscale_peer(host: str) -> bool:
    if not host:
        return False
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    return addr.is_loopback or any(addr in net for net in _TAILSCALE_NETS)


def is_valid_node_id(node_id: str) -> bool:
    return isinstance(node_id, str) and bool(_NODE_ID_RE.fullmatch(node_id))


class NodeOfflineError(RuntimeError):
    """Raised when a device_bound tool targets an edge node that is offline."""

    def __init__(self, node_id: str, canonical_name: str, action_id: str = "", arguments: dict | None = None):
        self.node_id = node_id
        self.canonical_name = canonical_name
        self.action_id = action_id
        self.arguments = dict(arguments or {})
        super().__init__(
            f"Edge node '{node_id}' is currently offline (tool {canonical_name})."
        )


from .runtime.registry import ToolDescriptor, normalize_parameters_schema, sanitize_wire_name  # noqa: E402
from .runtime.tools import bounded  # noqa: E402


@dataclass
class _NodeConnection:
    node_id: str
    ws: Any
    connected_at: float = field(default_factory=now)
    last_seen: float = field(default_factory=now)
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def send_json(self, payload: dict[str, Any]) -> None:
        async with self.send_lock:
            await self.ws.send_text(json.dumps(payload, ensure_ascii=False))


class NodeRegistry:
    """Tracks connected edge nodes, persists known manifests, dispatches
    idempotent tool/artifact RPCs, and implements ToolProvider."""

    def __init__(
        self,
        config: NodesConfig,
        bus: EventBus | None = None,
        storage: Storage | None = None,
    ):
        self.config = config
        self.bus = bus
        self.storage = storage
        self._online: dict[str, _NodeConnection] = {}
        self._manifests: dict[str, dict[str, Any]] = {}
        self._descriptors: dict[str, ToolDescriptor] = {}
        self._pending: dict[str, tuple[str, asyncio.Future]] = {}
        self._pending_conn: dict[str, _NodeConnection] = {}
        self._progress_callbacks: dict[str, ProgressCallback] = {}
        self._progress_tasks: set[asyncio.Task[Any]] = set()
        self._action_progress_tasks: dict[str, set[asyncio.Task[Any]]] = {}
        self._on_online: list[NodeOnlineHook] = []
        self._last_disconnect_at: dict[str, float] = {}
        self._online_waiters: dict[str, list[asyncio.Event]] = {}
        self._stopping: bool = False

    def add_online_hook(self, hook: NodeOnlineHook) -> None:
        self._on_online.append(hook)

    def is_online(self, node_id: str) -> bool:
        return node_id in self._online

    def online_node_for_capability(self, capability: str) -> str | None:
        cap = (capability or "").strip()
        if not cap:
            return None
        for node_id in sorted(self._online):
            manifest = self._manifests.get(node_id)
            if isinstance(manifest, dict) and cap in (manifest.get("capabilities") or []):
                return node_id
        return None

    def node_workspaces(self, node_id: str) -> list[str]:
        manifest = self._manifests.get(node_id)
        if not isinstance(manifest, dict):
            return []
        return [str(w) for w in (manifest.get("workspaces") or []) if isinstance(w, str)]

    def verify_token(self, authorization_header: str | None) -> bool:
        if not self.config.enabled:
            return False
        expected = self.config.resolve_token()
        if not expected:
            return False
        raw = (authorization_header or "").strip()
        if not raw.lower().startswith("bearer "):
            return False
        supplied = raw[7:].strip()
        if not supplied:
            return False
        return hmac.compare_digest(supplied, expected)

    def verify_websocket(self, ws: WebSocket) -> bool:
        """Authorize an edge-node WebSocket via Bearer token OR trusted loopback
        Tailscale Serve identity header (``Tailscale-User-Login`` injected only
        by local ``tailscaled`` over 127.0.0.1 / ::1).
        """
        if not self.config.enabled:
            return False
        if self.verify_token(ws.headers.get("authorization")):
            return True
        if getattr(self.config, "trust_tailscale_serve", True):
            client_host = getattr(getattr(ws, "client", None), "host", "") or ""
            ts_user = (ws.headers.get("tailscale-user-login") or "").strip()
            if _is_trusted_tailscale_peer(client_host) and ts_user:
                return True
        return False

    async def start(self) -> None:
        if self.storage is None:
            return
        raw = await self.storage.kv_get(_MANIFESTS_KV_KEY)
        if not raw:
            return
        try:
            saved = json.loads(raw)
        except ValueError:
            return
        if isinstance(saved, dict):
            for node_id, manifest in saved.items():
                if is_valid_node_id(node_id) and isinstance(manifest, dict):
                    self._manifests[node_id] = manifest
            self._rebuild_descriptors()

    def _fail_pending_for_conn(self, dead: _NodeConnection, reason: str = "rpc") -> None:
        """Immediately fail any in-flight RPCs sent over a closed or superseded WS."""
        for action_id, target_conn in list(self._pending_conn.items()):
            if target_conn is dead:
                self._pending_conn.pop(action_id, None)
                self._progress_callbacks.pop(action_id, None)
                pair = self._pending.pop(action_id, None)
                if pair is not None and not pair[1].done():
                    pair[1].set_exception(NodeOfflineError(pair[0], reason, action_id))

    def _notify_online_waiters(self, node_id: str) -> None:
        waiters = self._online_waiters.pop(node_id, ())
        for ev in waiters:
            ev.set()

    def _reconnect_grace(self, node_id: str) -> float:
        """Return how long to wait for a recently-disconnected node to reconnect.

        Only applies to nodes that were live in this server process and dropped
        recently, so permanently offline or never-connected devices still fail fast.
        """
        if self._stopping:
            return 0.0
        grace = max(0.0, min(float(getattr(self.config, "reconnect_grace_seconds", 8.0) or 0.0), 30.0))
        if grace <= 0.0:
            return 0.0
        disconnected_at = self._last_disconnect_at.get(node_id)
        if disconnected_at is None:
            return 0.0
        recent_window = max(30.0, grace * 4.0)
        if (time.monotonic() - disconnected_at) > recent_window:
            return 0.0
        return grace

    async def wait_for_reconnect(self, node_id: str, timeout: float) -> bool:
        """Wait up to ``timeout`` seconds for ``node_id`` to register online."""
        if self.is_online(node_id):
            return True
        if self._stopping or timeout <= 0.0:
            return False
        ev = asyncio.Event()
        self._online_waiters.setdefault(node_id, []).append(ev)
        try:
            if self.is_online(node_id):
                return True
            try:
                await asyncio.wait_for(ev.wait(), timeout=timeout)
            except TimeoutError:
                return self.is_online(node_id)
            return self.is_online(node_id)
        finally:
            bucket = self._online_waiters.get(node_id)
            if bucket is not None:
                try:
                    bucket.remove(ev)
                except ValueError:
                    pass
                if not bucket:
                    self._online_waiters.pop(node_id, None)

    async def stop(self) -> None:
        self._stopping = True
        for node_id in list(self._online_waiters):
            self._notify_online_waiters(node_id)
        self._pending_conn.clear()
        self._progress_callbacks.clear()
        for task in list(self._progress_tasks):
            if not task.done():
                task.cancel()
        if self._progress_tasks:
            await asyncio.gather(*list(self._progress_tasks), return_exceptions=True)
            self._progress_tasks.clear()
        self._action_progress_tasks.clear()
        for action_id in list(self._pending):
            node_id, fut = self._pending.pop(action_id)
            if not fut.done():
                fut.set_exception(NodeOfflineError(node_id, "rpc", action_id))
        connections = list(self._online.values())
        self._online.clear()
        for conn in connections:
            try:
                await conn.ws.close(code=1001, reason="Server shutting down")
            except Exception:
                pass

    async def _persist_manifests(self) -> None:
        if self.storage is None:
            return
        try:
            await self.storage.kv_set(
                _MANIFESTS_KV_KEY,
                json.dumps(self._manifests, ensure_ascii=False),
            )
        except Exception:
            pass

    def manifest_summary(self, node_id: str) -> dict[str, Any] | None:
        """Return static, KV-Cache-safe manifest metadata for a known node.

        Volatile fields (online status, last_seen) are deliberately excluded so
        system-prompt prefixes remain byte-identical across device reconnects.
        """
        manifest = self._manifests.get(node_id)
        if not isinstance(manifest, dict):
            return None
        return {
            "node_id": node_id,
            "os": str(manifest.get("os") or "unknown"),
            "hostname": str(manifest.get("hostname") or ""),
            "workspaces": sorted(str(w) for w in (manifest.get("workspaces") or []) if isinstance(w, str)),
        }

    def _rebuild_descriptors(self) -> None:
        rebuilt: dict[str, ToolDescriptor] = {}
        for node_id, manifest in sorted(self._manifests.items()):
            os_label = str(manifest.get("os") or "edge").strip()
            ws_list = ", ".join(
                sorted(str(w) for w in (manifest.get("workspaces") or []) if isinstance(w, str))
            ) or "none"
            desc_prefix = f"[Paired {os_label} device '{node_id}', workspaces: {ws_list}] "
            for raw in manifest.get("tools") or []:
                if not isinstance(raw, dict):
                    continue
                remote_name = str(raw.get("name") or "").strip()
                if not remote_name:
                    continue
                canonical = f"node:{node_id}.{remote_name}"
                wire = sanitize_wire_name("node", node_id, remote_name)
                raw_desc = str(raw.get("description") or f"Edge node {node_id} tool {remote_name}").strip()
                description = raw_desc if raw_desc.startswith("[Paired ") else (desc_prefix + raw_desc)
                desc = ToolDescriptor(
                    wire_name=wire,
                    canonical_name=canonical,
                    namespace="node",
                    description=description,
                    parameters=normalize_parameters_schema(raw.get("parameters")),
                    availability="device_bound",
                    node_id=node_id,
                    read_only=bool(raw.get("read_only", False)),
                    high_risk=bool(raw.get("high_risk", False)),
                    server_name=node_id,
                    remote_name=remote_name,
                )
                rebuilt[wire] = desc
        self._descriptors = rebuilt

    async def _register_hello(self, ws: Any, frame: dict[str, Any]) -> _NodeConnection:
        node_id = str(frame.get("node_id") or "").strip()
        if not is_valid_node_id(node_id):
            raise ValueError("Invalid node_id (requires 1-32 chars of [a-zA-Z0-9_-]).")
        raw_tools = frame.get("tools") or []
        if not isinstance(raw_tools, list) or len(raw_tools) > 100:
            raise ValueError("Invalid tools manifest.")
        raw_workspaces = frame.get("workspaces") or []
        if isinstance(raw_workspaces, dict):
            workspaces = sorted(str(k)[:64] for k in raw_workspaces.keys())
        elif isinstance(raw_workspaces, list):
            workspaces = sorted(str(w)[:64] for w in raw_workspaces if isinstance(w, str))
        else:
            workspaces = []
        raw_capabilities = frame.get("capabilities") or []
        capabilities: list[str] = []
        if isinstance(raw_capabilities, list):
            seen_caps: set[str] = set()
            for item in raw_capabilities:
                if not isinstance(item, str):
                    continue
                cap = item.strip()[:64]
                if cap and cap not in seen_caps:
                    seen_caps.add(cap)
                    capabilities.append(cap)
                    if len(capabilities) >= 32:
                        break

        manifest = {
            "node_id": node_id,
            "os": str(frame.get("os") or "unknown")[:80],
            "hostname": str(frame.get("hostname") or "")[:80],
            "workspaces": workspaces[:50],
            "capabilities": capabilities,
            "tools": [
                {
                    "name": str(t.get("name") or "")[:64],
                    "description": str(t.get("description") or "")[:500],
                    "parameters": normalize_parameters_schema(t.get("parameters")),
                    "read_only": bool(t.get("read_only", False)),
                    "high_risk": bool(t.get("high_risk", False)),
                }
                for t in raw_tools
                if isinstance(t, dict) and str(t.get("name") or "").strip()
            ],
            "last_seen": now(),
        }

        previous = self._online.get(node_id)
        if previous is not None and previous.ws is not ws:
            # Fail-fast any RPC already sent over the superseded WS instead of
            # waiting for the 60s RPC timeout.
            self._fail_pending_for_conn(previous, "session_replaced")
            try:
                await previous.ws.close(code=1000, reason="Replaced by newer node session")
            except Exception:
                pass

        conn = _NodeConnection(node_id=node_id, ws=ws)
        self._online[node_id] = conn
        self._last_disconnect_at.pop(node_id, None)
        self._manifests[node_id] = manifest
        self._rebuild_descriptors()
        await self._persist_manifests()
        await conn.send_json({"type": "welcome", "node_id": node_id, "server_time": now()})
        self._notify_online_waiters(node_id)
        logger.info(
            "Edge node '%s' online (workspaces=%s, tools=%d)",
            node_id,
            ",".join(manifest["workspaces"]) or "none",
            len(manifest["tools"]),
        )
        if self.bus is not None:
            await self.bus.publish(
                Event(
                    EventKind.node_state,
                    {
                        "node_id": node_id,
                        "state": "online",
                        "os": manifest["os"],
                        "workspaces": manifest["workspaces"],
                        "tool_count": len(manifest["tools"]),
                    },
                )
            )
        for hook in list(self._on_online):
            try:
                await hook(node_id)
            except Exception as exc:
                logger.warning("Node online hook failed for %s: %s", node_id, type(exc).__name__)
        return conn

    async def handle_websocket(self, ws: WebSocket) -> None:
        if not self.verify_websocket(ws):
            await ws.close(code=1008, reason="Unauthorized")
            return
        await ws.accept()
        conn: _NodeConnection | None = None
        try:
            first_raw = await asyncio.wait_for(ws.receive_text(), timeout=10.0)
            first = json.loads(first_raw)
            if not isinstance(first, dict) or first.get("type") != "hello":
                await ws.close(code=1008, reason="Expected hello manifest")
                return
            conn = await self._register_hello(ws, first)
            while True:
                hb_timeout = max(0.05, float(self.config.heartbeat_timeout or 90.0))
                try:
                    raw = await asyncio.wait_for(ws.receive_text(), timeout=hb_timeout)
                except TimeoutError:
                    logger.warning("Edge node '%s' heartbeat timed out after %gs", conn.node_id, hb_timeout)
                    try:
                        await ws.close(code=1001, reason="Heartbeat timeout")
                    except Exception:
                        pass
                    break
                frame = json.loads(raw)
                if not isinstance(frame, dict):
                    continue
                conn.last_seen = now()
                if conn.node_id in self._manifests:
                    self._manifests[conn.node_id]["last_seen"] = conn.last_seen
                msg_type = frame.get("type")
                if msg_type == "ping":
                    await conn.send_json({"type": "pong", "ts": now()})
                elif msg_type == "hello":
                    conn = await self._register_hello(ws, frame)
                elif msg_type in {"rpc_progress", "rpc_image"}:
                    action_id = str(frame.get("action_id") or "")
                    cb = self._progress_callbacks.get(action_id)
                    if cb is not None:
                        self._schedule_progress(cb, frame)
                elif msg_type == "rpc_result":
                    action_id = str(frame.get("action_id") or "")
                    self._pending_conn.pop(action_id, None)
                    self._progress_callbacks.pop(action_id, None)
                    pair = self._pending.pop(action_id, None)
                    if pair is not None and not pair[1].done():
                        pair[1].set_result(frame)
        except WebSocketDisconnect as exc:
            if conn is not None:
                logger.info(
                    "Edge node '%s' WS disconnected (code=%s, reason=%s)",
                    conn.node_id,
                    getattr(exc, "code", None),
                    getattr(exc, "reason", "") or "",
                )
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.warning("Edge node WS closed with error: %s", type(exc).__name__)
            try:
                await ws.close(code=1011, reason=type(exc).__name__)
            except Exception:
                pass
        finally:
            if conn is not None:
                self._fail_pending_for_conn(conn, "disconnected")
            if conn is not None and self._online.get(conn.node_id) is conn:
                del self._online[conn.node_id]
                self._last_disconnect_at[conn.node_id] = time.monotonic()
                if self.bus is not None:
                    await self.bus.publish(
                        Event(
                            EventKind.node_state,
                            {"node_id": conn.node_id, "state": "offline"},
                        )
                    )

    async def forget_node(self, node_id: str) -> bool:
        """Remove an offline node from persisted known manifests."""
        if node_id in self._online:
            conn = self._online.pop(node_id)
            self._fail_pending_for_conn(conn, "node_removed")
            try:
                await conn.ws.close(code=1000, reason="Node removed")
            except Exception:
                pass
        self._last_disconnect_at.pop(node_id, None)
        existed = self._manifests.pop(node_id, None) is not None
        if existed:
            self._rebuild_descriptors()
            await self._persist_manifests()
        return existed

    def _schedule_progress(self, cb: ProgressCallback, frame: dict[str, Any]) -> None:
        action_id = str(frame.get("action_id") or "")

        async def _run() -> None:
            try:
                await cb(frame)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "Edge node progress callback failed (type=%s, action_id=%s): %s",
                    frame.get("type"),
                    frame.get("action_id"),
                    type(exc).__name__,
                )

        task = asyncio.create_task(_run())
        self._progress_tasks.add(task)
        if action_id:
            self._action_progress_tasks.setdefault(action_id, set()).add(task)

        def _cleanup(done: asyncio.Task[Any]) -> None:
            self._progress_tasks.discard(done)
            if action_id:
                bucket = self._action_progress_tasks.get(action_id)
                if bucket is not None:
                    bucket.discard(done)
                    if not bucket:
                        self._action_progress_tasks.pop(action_id, None)

        task.add_done_callback(_cleanup)

    async def wait_progress(self, action_id: str, *, timeout: float = 10.0) -> None:
        """Wait for all scheduled progress/image callbacks of ``action_id`` to finish."""
        aid = (action_id or "").strip()
        if not aid:
            return
        deadline = time.monotonic() + max(0.05, float(timeout))
        while True:
            tasks = list(self._action_progress_tasks.get(aid) or ())
            if not tasks:
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            try:
                await asyncio.wait_for(
                    asyncio.gather(*tasks, return_exceptions=True),
                    timeout=remaining,
                )
            except TimeoutError:
                return

    async def _rpc(
        self,
        node_id: str,
        payload: dict[str, Any],
        *,
        canonical_name: str = "rpc",
        timeout: float | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> dict[str, Any]:
        action_id = str(payload.get("action_id") or new_id("act"))
        payload = {**payload, "action_id": action_id}
        conn = self._online.get(node_id)
        if conn is None:
            raise NodeOfflineError(node_id, canonical_name, action_id, payload.get("arguments"))
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        self._pending[action_id] = (node_id, fut)
        self._pending_conn[action_id] = conn
        if on_progress is not None:
            self._progress_callbacks[action_id] = on_progress
        if timeout is None:
            rpc_timeout = max(2.0, min(float(self.config.rpc_timeout or 60.0), 300.0))
        else:
            rpc_timeout = max(2.0, min(float(timeout), 900.0))
        try:
            await conn.send_json(payload)
            return await asyncio.wait_for(fut, timeout=rpc_timeout)
        except TimeoutError:
            raise TimeoutError(f"Edge node '{node_id}' RPC timed out after {rpc_timeout:g}s.") from None
        finally:
            self._pending.pop(action_id, None)
            self._pending_conn.pop(action_id, None)
            self._progress_callbacks.pop(action_id, None)

    async def call_streaming_tool(
        self,
        node_id: str,
        tool: str,
        arguments: dict[str, Any],
        *,
        timeout: float = 300.0,
        on_progress: ProgressCallback | None = None,
        action_id: str | None = None,
    ) -> dict[str, Any]:
        """Invoke a bridge/streaming tool on an online edge node and return the full rpc_result frame."""
        aid = (action_id or "").strip() or new_id("act")
        clamped_timeout = max(5.0, min(float(timeout), 900.0))
        canonical = f"node:{node_id}.{tool}"
        args = dict(arguments or {})
        if not self.is_online(node_id):
            grace = self._reconnect_grace(node_id)
            if grace <= 0.0 or not await self.wait_for_reconnect(node_id, grace):
                raise NodeOfflineError(node_id, canonical, aid, args)
        payload = {
            "type": "tool_call",
            "action_id": aid,
            "tool": tool,
            "arguments": args,
        }
        return await self._rpc(
            node_id,
            payload,
            canonical_name=canonical,
            timeout=clamped_timeout,
            on_progress=on_progress,
        )

    async def cancel_action(self, node_id: str, action_id: str) -> bool:
        """Send an asynchronous cancel_action control frame to a connected edge node."""
        aid = (action_id or "").strip()
        if not aid:
            return False
        conn = self._online.get(node_id)
        if conn is None:
            return False
        try:
            await conn.send_json({"type": "cancel_action", "action_id": aid})
            return True
        except Exception as exc:
            logger.warning(
                "Failed to send cancel_action '%s' to node '%s': %s",
                aid,
                node_id,
                type(exc).__name__,
            )
            return False

    # ------------------------------------------------------------------
    # ToolProvider protocol + cross-machine artifact probe
    # ------------------------------------------------------------------

    def descriptors(self) -> list[ToolDescriptor]:
        items = list(self._descriptors.values())
        items.sort(key=lambda d: d.canonical_name)
        return items

    async def execute(self, wire_name: str, args: dict[str, Any]) -> tuple[bool, str]:
        desc = self._descriptors.get(wire_name)
        if desc is None:
            raise ValueError(f"Unknown edge node tool: {wire_name}")
        action_id = new_id("act")
        payload = {
            "type": "tool_call",
            "action_id": action_id,
            "tool": desc.remote_name,
            "arguments": args,
        }
        if not self.is_online(desc.node_id):
            grace = self._reconnect_grace(desc.node_id)
            if grace <= 0.0 or not await self.wait_for_reconnect(desc.node_id, grace):
                raise NodeOfflineError(desc.node_id, desc.canonical_name, action_id, args)

        try:
            result = await self._rpc(
                desc.node_id,
                payload,
                canonical_name=desc.canonical_name,
            )
        except NodeOfflineError:
            # Handle transient mid-flight drop or session replacement: wait briefly
            # for the node to come back and retry once using the exact same action_id
            # (read-only tools are stateless; mutating tools are deduplicated by the
            # edge node's IdempotencyLedger).
            grace = max(
                0.0,
                min(float(getattr(self.config, "reconnect_grace_seconds", 8.0) or 0.0), 30.0),
            )
            if self._stopping or grace <= 0.0:
                raise
            if not self.is_online(desc.node_id) and not await self.wait_for_reconnect(desc.node_id, grace):
                raise
            result = await self._rpc(
                desc.node_id,
                payload,
                canonical_name=desc.canonical_name,
            )
        ok = bool(result.get("ok", False))
        output = bounded(str(result.get("output") or result.get("error") or ""))
        return ok, output

    async def probe_artifact(
        self,
        node_id: str,
        workspace_alias: str,
        rel_path: str,
        started_at: float,
        *,
        raise_if_offline: bool = False,
    ) -> Artifact:
        """Hash an artifact on the remote node without transferring file bytes."""
        try:
            resp = await self._rpc(
                node_id,
                {
                    "type": "probe_artifact",
                    "action_id": new_id("probe"),
                    "workspace": workspace_alias,
                    "rel_path": rel_path,
                    "started_at": started_at,
                },
                canonical_name=f"node:{node_id}.probe_artifact",
            )
        except NodeOfflineError:
            if raise_if_offline:
                raise
            return Artifact(path=rel_path, exists=False)
        except Exception:
            return Artifact(path=rel_path, exists=False)
        data = resp.get("data") if isinstance(resp.get("data"), dict) else {}
        if not resp.get("ok") or not data.get("exists"):
            return Artifact(path=rel_path, exists=False)
        return Artifact(
            path=rel_path,
            exists=True,
            size=int(data.get("size", 0) or 0),
            sha256=str(data.get("sha256", "") or ""),
        )

    def status_summary(self) -> dict[str, Any]:
        nodes: list[dict[str, Any]] = []
        for node_id, manifest in sorted(self._manifests.items()):
            conn = self._online.get(node_id)
            tool_names = sorted(
                f"node:{node_id}.{t['name']}"
                for t in (manifest.get("tools") or [])
                if isinstance(t, dict) and t.get("name")
            )
            nodes.append(
                {
                    "node_id": node_id,
                    "online": conn is not None,
                    "os": manifest.get("os", "unknown"),
                    "hostname": manifest.get("hostname", ""),
                    "workspaces": list(manifest.get("workspaces") or []),
                    "tool_count": len(tool_names),
                    "tools": tool_names,
                    "last_seen": conn.last_seen if conn is not None else manifest.get("last_seen", 0),
                }
            )
        return {
            "enabled": bool(self.config.enabled),
            "token_configured": bool(self.config.resolve_token()),
            "online_nodes": sum(1 for n in nodes if n["online"]),
            "total_nodes": len(nodes),
            "total_tools": len(self._descriptors),
            "nodes": nodes,
        }
