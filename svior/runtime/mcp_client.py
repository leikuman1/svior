"""Lightweight JSON-RPC 2.0 MCP Client supporting stdio and Streamable HTTP / SSE.

Zero extra third-party dependencies beyond httpx (already required by Svior).
Implements the ToolProvider protocol so external MCP servers plug straight into
ToolRegistry and Governance without special cases.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from typing import Any, Callable

import httpx

from ..bus import EventBus
from ..config import McpConfig, McpServerConfig
from ..types import Event, EventKind
from .registry import ToolDescriptor, normalize_parameters_schema, sanitize_wire_name
from .tools import ToolRunner, bounded

logger = logging.getLogger(__name__)

MCP_PROTOCOL_VERSION = "2025-03-26"
_ENV_REF_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_SENSITIVE_KEY_HINTS = ("auth", "key", "token", "secret", "pass", "cookie", "cred")
_SERVER_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,32}$")


def is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    return any(hint in lowered for hint in _SENSITIVE_KEY_HINTS)


def is_valid_server_name(name: str) -> bool:
    return isinstance(name, str) and bool(_SERVER_NAME_RE.fullmatch(name))


def expand_env(value: str) -> str:
    """Resolve ${ENV_VAR} references without exposing values to logs."""
    if not value or "${" not in value:
        return value
    return _ENV_REF_RE.sub(lambda m: os.environ.get(m.group(1), ""), value)


def _format_mcp_result(result: Any) -> tuple[bool, str]:
    if not isinstance(result, dict):
        return True, bounded(json.dumps(result, ensure_ascii=False))
    is_error = bool(result.get("isError", False))
    content = result.get("content")
    parts: list[str] = []
    if isinstance(content, list):
        for item in content:
            if not isinstance(item, dict):
                continue
            kind = item.get("type")
            if kind == "text" and isinstance(item.get("text"), str):
                parts.append(item["text"])
            elif kind == "resource" and isinstance(item.get("resource"), dict):
                res = item["resource"]
                if isinstance(res.get("text"), str):
                    parts.append(res["text"])
                elif res.get("uri"):
                    parts.append(f"[resource: {res['uri']}]")
            elif kind == "image":
                mime = item.get("mimeType", "image")
                parts.append(f"[{mime} omitted]")
            else:
                parts.append(json.dumps(item, ensure_ascii=False)[:500])
    if not parts and "structuredContent" in result:
        parts.append(json.dumps(result["structuredContent"], ensure_ascii=False))
    if not parts:
        parts.append(json.dumps(result, ensure_ascii=False))
    return (not is_error), bounded("\n".join(parts))


def _parse_sse_rpc(raw_text: str, expected_id: int) -> dict[str, Any]:
    """Extract the matching JSON-RPC response object from an SSE response stream."""
    last_rpc: dict[str, Any] | None = None
    data_lines: list[str] = []

    def flush() -> dict[str, Any] | None:
        nonlocal last_rpc
        if not data_lines:
            return None
        joined = "\n".join(data_lines).strip()
        data_lines.clear()
        if not joined or joined == "[DONE]":
            return None
        try:
            obj = json.loads(joined)
        except ValueError:
            return None
        if isinstance(obj, dict):
            if obj.get("id") == expected_id:
                return obj
            if "result" in obj or "error" in obj:
                last_rpc = obj
        return None

    for line in raw_text.splitlines():
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
        elif not line.strip():
            matched = flush()
            if matched is not None:
                return matched
    matched = flush()
    if matched is not None:
        return matched
    if last_rpc is not None:
        return last_rpc
    raise RuntimeError("MCP SSE response contained no JSON-RPC payload.")


class HttpMcpSession:
    """Streamable HTTP / SSE MCP transport over httpx.AsyncClient."""

    def __init__(self, config: McpServerConfig, *, http_client: httpx.AsyncClient | None = None):
        self.config = config
        self._client = http_client
        self._owned = http_client is None
        self._session_id = ""
        self._next_id = 0
        self._lock = asyncio.Lock()

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            timeout = max(2.0, min(float(self.config.timeout or 30.0), 120.0))
            self._client = httpx.AsyncClient(timeout=timeout, follow_redirects=False)
            self._owned = True
        return self._client

    def _headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        for key, value in (self.config.headers or {}).items():
            if key and value:
                headers[str(key)] = expand_env(str(value))
        token = expand_env(self.config.auth_token or "").strip()
        if token and not any(k.lower() == "authorization" for k in headers):
            headers["Authorization"] = f"Bearer {token}"
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        return headers

    async def _rpc(self, method: str, params: dict[str, Any] | None = None, *, notify: bool = False) -> Any:
        url = self.config.url.strip()
        if not url:
            raise ValueError("MCP HTTP server URL is empty.")
        async with self._lock:
            payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
            if params is not None:
                payload["params"] = params
            req_id = 0
            if not notify:
                self._next_id += 1
                req_id = self._next_id
                payload["id"] = req_id
            resp = await self._http().post(url, headers=self._headers(), json=payload)
            sid = resp.headers.get("mcp-session-id") or resp.headers.get("Mcp-Session-Id")
            if sid:
                self._session_id = sid.strip()
            if notify:
                return None
            if resp.status_code >= 400:
                raise RuntimeError(f"MCP HTTP status {resp.status_code}")
            ctype = (resp.headers.get("content-type") or "").lower()
            if "text/event-stream" in ctype:
                body = _parse_sse_rpc(resp.text, req_id)
            else:
                body = resp.json()
            if not isinstance(body, dict):
                raise RuntimeError("Invalid MCP JSON-RPC response.")
            if "error" in body and body["error"] is not None:
                err = body["error"]
                msg = err.get("message", "MCP error") if isinstance(err, dict) else str(err)
                raise RuntimeError(f"MCP error: {msg}")
            return body.get("result")

    async def connect(self) -> list[dict[str, Any]]:
        await self._rpc(
            "initialize",
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "svior", "version": "0.1.0"},
            },
        )
        try:
            await self._rpc("notifications/initialized", {}, notify=True)
        except Exception:
            pass
        return await self.list_tools()

    async def list_tools(self) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(10):
            params = {"cursor": cursor} if cursor else {}
            result = await self._rpc("tools/list", params)
            if not isinstance(result, dict):
                break
            batch = result.get("tools") or []
            if isinstance(batch, list):
                tools.extend(item for item in batch if isinstance(item, dict))
            cursor = result.get("nextCursor")
            if not cursor or len(tools) >= 200:
                break
        return tools[:200]

    async def call_tool(self, remote_name: str, arguments: dict[str, Any]) -> tuple[bool, str]:
        result = await self._rpc("tools/call", {"name": remote_name, "arguments": arguments})
        return _format_mcp_result(result)

    async def close(self) -> None:
        if self._client is not None and self._session_id and self.config.url.strip():
            try:
                await self._client.delete(self.config.url.strip(), headers=self._headers())
            except Exception:
                pass
        if self._client is not None and self._owned:
            await self._client.aclose()
            self._client = None


class StdioMcpSession:
    """Newline-delimited JSON-RPC 2.0 MCP transport over local stdio subprocess."""

    def __init__(self, config: McpServerConfig):
        self.config = config
        self._proc: asyncio.subprocess.Process | None = None
        self._next_id = 0
        self._lock = asyncio.Lock()

    def _build_env(self) -> dict[str, str]:
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.upper().startswith("SVIOR_")
            and not any(word in k.upper() for word in ("API_KEY", "TOKEN", "SECRET", "PASSWORD"))
        }
        for key, value in (self.config.env or {}).items():
            if key:
                env[str(key)] = expand_env(str(value))
        return env

    async def _ensure_started(self) -> asyncio.subprocess.Process:
        if self._proc is not None and self._proc.returncode is None:
            return self._proc
        command = self.config.command.strip()
        if not command:
            raise ValueError("MCP stdio command is empty.")
        args = [expand_env(str(a)) for a in (self.config.args or [])]
        self._proc = await asyncio.create_subprocess_exec(
            command,
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=self._build_env(),
        )
        return self._proc

    async def _rpc(self, method: str, params: dict[str, Any] | None = None, *, notify: bool = False) -> Any:
        timeout = max(2.0, min(float(self.config.timeout or 30.0), 120.0))
        async with self._lock:
            proc = await self._ensure_started()
            assert proc.stdin is not None and proc.stdout is not None
            payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
            if params is not None:
                payload["params"] = params
            req_id = 0
            if not notify:
                self._next_id += 1
                req_id = self._next_id
                payload["id"] = req_id
            line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
            proc.stdin.write(line)
            await proc.stdin.drain()
            if notify:
                return None
            async with asyncio.timeout(timeout):
                while True:
                    raw = await proc.stdout.readline()
                    if not raw:
                        raise RuntimeError("MCP stdio server closed stdout unexpectedly.")
                    text = raw.decode("utf-8", errors="replace").strip()
                    if not text or not text.startswith("{"):
                        continue
                    try:
                        msg = json.loads(text)
                    except ValueError:
                        continue
                    if not isinstance(msg, dict) or msg.get("id") != req_id:
                        continue
                    if "error" in msg and msg["error"] is not None:
                        err = msg["error"]
                        detail = err.get("message", "MCP error") if isinstance(err, dict) else str(err)
                        raise RuntimeError(f"MCP error: {detail}")
                    return msg.get("result")

    async def connect(self) -> list[dict[str, Any]]:
        await self._rpc(
            "initialize",
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "svior", "version": "0.1.0"},
            },
        )
        try:
            await self._rpc("notifications/initialized", {}, notify=True)
        except Exception:
            pass
        return await self.list_tools()

    async def list_tools(self) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(10):
            params = {"cursor": cursor} if cursor else {}
            result = await self._rpc("tools/list", params)
            if not isinstance(result, dict):
                break
            batch = result.get("tools") or []
            if isinstance(batch, list):
                tools.extend(item for item in batch if isinstance(item, dict))
            cursor = result.get("nextCursor")
            if not cursor or len(tools) >= 200:
                break
        return tools[:200]

    async def call_tool(self, remote_name: str, arguments: dict[str, Any]) -> tuple[bool, str]:
        result = await self._rpc("tools/call", {"name": remote_name, "arguments": arguments})
        return _format_mcp_result(result)

    async def close(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except Exception:
            pass
        if proc.returncode is None:
            try:
                await asyncio.wait_for(proc.wait(), 2.0)
            except TimeoutError:
                await ToolRunner._kill_tree(proc)


class McpManager:
    """Manages configured MCP server connections and exposes discovered tools
    via the ToolProvider protocol."""

    def __init__(
        self,
        config: McpConfig,
        bus: EventBus | None = None,
        *,
        http_client_factory: Callable[[McpServerConfig], httpx.AsyncClient] | None = None,
    ):
        self.config = config
        self.bus = bus
        self._http_client_factory = http_client_factory
        self._sessions: dict[str, HttpMcpSession | StdioMcpSession] = {}
        self._descriptors: dict[str, ToolDescriptor] = {}
        self._server_states: dict[str, dict[str, Any]] = {}
        self._reload_lock = asyncio.Lock()

    async def start(self) -> None:
        await self.reload(self.config)

    async def stop(self) -> None:
        async with self._reload_lock:
            await self._close_all()

    async def _close_all(self) -> None:
        sessions = list(self._sessions.values())
        self._sessions.clear()
        self._descriptors.clear()
        if sessions:
            await asyncio.gather(*(s.close() for s in sessions), return_exceptions=True)

    async def reload(self, config: McpConfig | None = None) -> dict[str, Any]:
        async with self._reload_lock:
            if config is not None:
                self.config = config
            await self._close_all()
            self._server_states.clear()
            if not self.config.enabled:
                for srv in self.config.servers:
                    self._server_states[srv.name] = {
                        "name": srv.name,
                        "transport": srv.transport,
                        "enabled": bool(srv.enabled),
                        "state": "disabled",
                        "tool_count": 0,
                        "tools": [],
                        "last_error": "",
                    }
                return self.status_summary()

            tasks = [self._connect_server(srv) for srv in self.config.servers]
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            summary = self.status_summary()
            if self.bus is not None:
                await self.bus.publish(
                    Event(
                        EventKind.lifecycle,
                        {
                            "component": "mcp",
                            "state": "ready",
                            "connected_servers": summary["connected_servers"],
                            "total_tools": summary["total_tools"],
                        },
                    )
                )
            return summary

    async def _connect_server(self, srv: McpServerConfig) -> None:
        name = srv.name.strip()
        if not name:
            return
        if not srv.enabled:
            self._server_states[name] = {
                "name": name,
                "transport": srv.transport,
                "enabled": False,
                "state": "disabled",
                "tool_count": 0,
                "tools": [],
                "last_error": "",
            }
            return

        session: HttpMcpSession | StdioMcpSession
        if srv.transport == "stdio":
            session = StdioMcpSession(srv)
        else:
            client = self._http_client_factory(srv) if self._http_client_factory else None
            session = HttpMcpSession(srv, http_client=client)

        try:
            connect_timeout = max(3.0, min(float(srv.timeout or 30.0), 60.0))
            raw_tools = await asyncio.wait_for(session.connect(), timeout=connect_timeout)
            self._sessions[name] = session
            canonical_names: list[str] = []
            for raw in raw_tools:
                remote_name = str(raw.get("name") or "").strip()
                if not remote_name:
                    continue
                canonical = f"mcp:{name}.{remote_name}"
                wire = sanitize_wire_name("mcp", name, remote_name)
                annotations = raw.get("annotations") if isinstance(raw.get("annotations"), dict) else {}
                if "readOnlyHint" in annotations:
                    read_only = bool(annotations.get("readOnlyHint"))
                else:
                    read_only = bool(srv.read_only_default)
                high_risk = bool(annotations.get("destructiveHint", False))
                desc = ToolDescriptor(
                    wire_name=wire,
                    canonical_name=canonical,
                    namespace="mcp",
                    description=str(raw.get("description") or f"MCP tool {name}.{remote_name}"),
                    parameters=normalize_parameters_schema(raw.get("inputSchema")),
                    availability="always_on",
                    read_only=read_only,
                    high_risk=high_risk,
                    server_name=name,
                    remote_name=remote_name,
                )
                self._descriptors[wire] = desc
                canonical_names.append(canonical)
            canonical_names.sort()
            self._server_states[name] = {
                "name": name,
                "transport": srv.transport,
                "enabled": True,
                "state": "connected",
                "tool_count": len(canonical_names),
                "tools": canonical_names,
                "last_error": "",
            }
        except Exception as exc:
            await session.close()
            err_msg = f"{type(exc).__name__}: {str(exc)[:180]}"
            logger.warning("MCP server '%s' failed to connect: %s", name, type(exc).__name__)
            self._server_states[name] = {
                "name": name,
                "transport": srv.transport,
                "enabled": True,
                "state": "error",
                "tool_count": 0,
                "tools": [],
                "last_error": err_msg,
            }

    def descriptors(self) -> list[ToolDescriptor]:
        items = list(self._descriptors.values())
        items.sort(key=lambda d: d.canonical_name)
        return items

    async def execute(self, wire_name: str, args: dict[str, Any]) -> tuple[bool, str]:
        desc = self._descriptors.get(wire_name)
        if desc is None:
            raise ValueError(f"Unknown MCP tool: {wire_name}")
        session = self._sessions.get(desc.server_name)
        if session is None:
            return False, f"MCP server '{desc.server_name}' is not connected."
        try:
            return await session.call_tool(desc.remote_name, args)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            return False, f"MCP tool call failed ({type(exc).__name__}): {str(exc)[:300]}"

    def status_summary(self) -> dict[str, Any]:
        servers = list(self._server_states.values())
        connected = sum(1 for item in servers if item.get("state") == "connected")
        return {
            "enabled": bool(self.config.enabled),
            "lazy_schema_threshold": int(self.config.lazy_schema_threshold),
            "connected_servers": connected,
            "total_servers": len(servers),
            "total_tools": len(self._descriptors),
            "servers": servers,
        }
