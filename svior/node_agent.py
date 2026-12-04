"""Lightweight standalone edge node client (``svior-node``).

Runs on the user's personal machine (Windows / macOS / Linux) with zero LLM
keys, zero SQLite database, and zero frontend. Initiates an authenticated
reverse WebSocket connection to the cloud Svior Core (``/api/nodes/ws``),
exposes workspace-confined local file/command tools, maintains a local
idempotency ledger keyed by ``action_id``, and computes SHA-256 artifact
hashes locally without uploading private files.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
from pathlib import Path
import platform
import re
import socket
import sys
import time
from typing import Any

from .orchestration.artifacts import validate_artifact
from .runtime.tools import ToolRunner

logger = logging.getLogger("svior.node_agent")

_ALIAS_RE = re.compile(r"^[a-zA-Z0-9_-]{1,32}$")
_MUTATING_TOOLS = frozenset({"write", "edit", "exec"})
_MAX_LEDGER_ENTRIES = 500


class IdempotencyLedger:
    """Bounded local ledger preventing duplicate side effects across reconnects."""

    def __init__(self, path: Path | None = None):
        self.path = path
        self._entries: dict[str, dict[str, Any]] = {}
        if path is not None and path.is_file():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self._entries = {str(k): v for k, v in raw.items() if isinstance(v, dict)}
            except Exception:
                self._entries = {}

    def get(self, action_id: str) -> dict[str, Any] | None:
        return self._entries.get(action_id)

    def record(self, action_id: str, ok: bool, output: str) -> None:
        if not action_id:
            return
        self._entries[action_id] = {"ok": bool(ok), "output": output, "ts": time.time()}
        if len(self._entries) > _MAX_LEDGER_ENTRIES:
            oldest = sorted(self._entries.items(), key=lambda kv: kv[1].get("ts", 0))
            for key, _ in oldest[: len(self._entries) - _MAX_LEDGER_ENTRIES]:
                self._entries.pop(key, None)
        if self.path is not None:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_name(self.path.name + ".tmp")
                tmp.write_text(json.dumps(self._entries, ensure_ascii=False), encoding="utf-8")
                tmp.replace(self.path)
            except OSError:
                pass


class NodeExecutor:
    """Executes workspace-confined local tools and artifact hash probes."""

    def __init__(
        self,
        workspaces: dict[str, str | Path],
        *,
        allow_exec: bool = False,
        ledger: IdempotencyLedger | None = None,
    ):
        self.workspaces: dict[str, Path] = {}
        for alias, raw_path in workspaces.items():
            clean_alias = str(alias).strip()
            if not _ALIAS_RE.fullmatch(clean_alias):
                raise ValueError(f"Invalid workspace alias: {alias!r}")
            resolved = Path(raw_path).expanduser().resolve()
            if not resolved.is_dir():
                raise ValueError(f"Workspace path for '{clean_alias}' is not an existing directory: {resolved}")
            self.workspaces[clean_alias] = resolved
        if not self.workspaces:
            raise ValueError("At least one whitelisted workspace (alias=path) is required.")
        self.allow_exec = bool(allow_exec)
        self.ledger = ledger or IdempotencyLedger()

    def _default_alias(self) -> str:
        return next(iter(self.workspaces))

    def _resolve_workspace(self, alias: str | None) -> Path:
        key = str(alias or "").strip() or self._default_alias()
        ws = self.workspaces.get(key)
        if ws is None:
            raise PermissionError(f"Workspace alias '{key}' is not whitelisted on this edge node.")
        return ws

    def tool_manifests(self) -> list[dict[str, Any]]:
        aliases = sorted(self.workspaces.keys())
        ws_prop = {
            "type": "string",
            "enum": aliases,
            "description": f"Whitelisted local workspace alias ({', '.join(aliases)}).",
        }
        tools: list[dict[str, Any]] = [
            {
                "name": "list_workspaces",
                "description": "List whitelisted workspace aliases available on this local edge node.",
                "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
                "read_only": True,
                "high_risk": False,
            },
            {
                "name": "read",
                "description": "Read UTF-8 text from a file inside a whitelisted local workspace.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "workspace": ws_prop,
                        "path": {"type": "string"},
                        "offset": {"type": "integer"},
                        "limit": {"type": "integer"},
                    },
                    "required": ["path"],
                    "additionalProperties": False,
                },
                "read_only": True,
                "high_risk": False,
            },
            {
                "name": "glob",
                "description": "List relative files matching a glob pattern inside a whitelisted local workspace.",
                "parameters": {
                    "type": "object",
                    "properties": {"workspace": ws_prop, "pattern": {"type": "string"}},
                    "required": ["pattern"],
                    "additionalProperties": False,
                },
                "read_only": True,
                "high_risk": False,
            },
            {
                "name": "grep",
                "description": "Search literal text inside a whitelisted local workspace.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "workspace": ws_prop,
                        "pattern": {"type": "string"},
                        "path": {"type": "string"},
                    },
                    "required": ["pattern"],
                    "additionalProperties": False,
                },
                "read_only": True,
                "high_risk": False,
            },
            {
                "name": "write",
                "description": "Write UTF-8 text to a file inside a whitelisted local workspace.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "workspace": ws_prop,
                        "path": {"type": "string"},
                        "content": {"type": "string"},
                    },
                    "required": ["path", "content"],
                    "additionalProperties": False,
                },
                "read_only": False,
                "high_risk": False,
            },
            {
                "name": "edit",
                "description": "Replace one exact unique string inside a whitelisted local workspace file.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "workspace": ws_prop,
                        "path": {"type": "string"},
                        "old_string": {"type": "string"},
                        "new_string": {"type": "string"},
                    },
                    "required": ["path", "old_string", "new_string"],
                    "additionalProperties": False,
                },
                "read_only": False,
                "high_risk": False,
            },
        ]
        if self.allow_exec:
            tools.append(
                {
                    "name": "exec",
                    "description": "Run a bounded shell command inside a whitelisted local workspace (requires approval).",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "workspace": ws_prop,
                            "command": {"type": "string"},
                            "timeout": {"type": "number"},
                        },
                        "required": ["command"],
                        "additionalProperties": False,
                    },
                    "read_only": False,
                    "high_risk": True,
                }
            )
        return tools

    def hello_manifest(self, node_id: str) -> dict[str, Any]:
        return {
            "type": "hello",
            "node_id": node_id,
            "os": f"{platform.system()}-{platform.release()}",
            "hostname": socket.gethostname()[:64],
            "workspaces": sorted(self.workspaces.keys()),
            "tools": self.tool_manifests(),
        }

    async def handle_frame(self, frame: dict[str, Any]) -> dict[str, Any] | None:
        msg_type = frame.get("type")
        action_id = str(frame.get("action_id") or "")
        if msg_type == "probe_artifact":
            return await self._handle_probe(action_id, frame)
        if msg_type == "tool_call":
            return await self._handle_tool_call(action_id, frame)
        return None

    async def _handle_probe(self, action_id: str, frame: dict[str, Any]) -> dict[str, Any]:
        try:
            ws = self._resolve_workspace(frame.get("workspace"))
            rel_path = str(frame.get("rel_path") or "")
            started_at = float(frame.get("started_at") or 0.0)
            art = await asyncio.to_thread(validate_artifact, ws, rel_path, started_at)
            return {
                "type": "rpc_result",
                "action_id": action_id,
                "ok": True,
                "data": {
                    "path": art.path,
                    "exists": art.exists,
                    "size": art.size,
                    "sha256": art.sha256,
                },
            }
        except Exception as exc:
            return {
                "type": "rpc_result",
                "action_id": action_id,
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
                "data": {"exists": False},
            }

    async def _handle_tool_call(self, action_id: str, frame: dict[str, Any]) -> dict[str, Any]:
        tool = str(frame.get("tool") or "").strip()
        args = frame.get("arguments") if isinstance(frame.get("arguments"), dict) else {}

        if tool in _MUTATING_TOOLS and action_id:
            cached = self.ledger.get(action_id)
            if cached is not None:
                return {
                    "type": "rpc_result",
                    "action_id": action_id,
                    "ok": bool(cached["ok"]),
                    "output": str(cached["output"]),
                    "deduped": True,
                }

        try:
            if tool == "list_workspaces":
                output = json.dumps({"workspaces": sorted(self.workspaces.keys())}, ensure_ascii=False)
                ok = True
            elif tool == "exec":
                if not self.allow_exec:
                    raise PermissionError("Local exec is disabled on this svior-node (start with --allow-exec to enable).")
                ws = self._resolve_workspace(args.get("workspace"))
                runner = ToolRunner(ws)
                output = await runner.execute("bash", {"command": args.get("command", ""), "timeout": args.get("timeout", 30)})
                ok = output.startswith("exit_code=0\n")
            elif tool in {"read", "glob", "grep", "write", "edit"}:
                ws = self._resolve_workspace(args.get("workspace"))
                runner = ToolRunner(ws)
                clean_args = {k: v for k, v in args.items() if k != "workspace"}
                output = await runner.execute(tool, clean_args)
                ok = True
            else:
                raise ValueError(f"Unknown edge node tool: {tool}")
        except (OSError, ValueError, PermissionError, TimeoutError, TypeError) as exc:
            ok = False
            output = str(exc) if isinstance(exc, (ValueError, PermissionError)) else f"Node tool error ({type(exc).__name__})"

        if tool in _MUTATING_TOOLS and action_id:
            self.ledger.record(action_id, ok, output)

        return {
            "type": "rpc_result",
            "action_id": action_id,
            "ok": ok,
            "output": output,
        }


class NodeAgentClient:
    """Resilient reverse-WebSocket loop connecting svior-node to cloud Svior."""

    def __init__(
        self,
        url: str,
        token: str,
        node_id: str,
        executor: NodeExecutor,
        *,
        heartbeat_interval: float = 25.0,
    ):
        self.url = url.strip()
        self.token = token.strip()
        self.node_id = node_id.strip()
        self.executor = executor
        self.heartbeat_interval = max(5.0, heartbeat_interval)
        self._stop = asyncio.Event()

    def stop(self) -> None:
        self._stop.set()

    async def run_once(self) -> None:
        import websockets

        headers = {"Authorization": f"Bearer {self.token}"}
        connect_kwargs: dict[str, Any] = {"ping_interval": 20, "ping_timeout": 20}
        try:
            cm = websockets.connect(self.url, additional_headers=headers, **connect_kwargs)
        except TypeError:
            cm = websockets.connect(self.url, extra_headers=headers, **connect_kwargs)

        async with cm as ws:
            await ws.send(json.dumps(self.executor.hello_manifest(self.node_id), ensure_ascii=False))
            welcome_raw = await asyncio.wait_for(ws.recv(), timeout=10.0)
            welcome = json.loads(welcome_raw)
            if not isinstance(welcome, dict) or welcome.get("type") != "welcome":
                raise RuntimeError("Cloud server did not acknowledge node hello.")
            logger.info("Connected to cloud Svior as node_id=%s (%d workspaces)", self.node_id, len(self.executor.workspaces))

            send_lock = asyncio.Lock()

            async def send_safe(payload: dict[str, Any]) -> None:
                async with send_lock:
                    await ws.send(json.dumps(payload, ensure_ascii=False))

            async def heartbeat_loop() -> None:
                while not self._stop.is_set():
                    await asyncio.sleep(self.heartbeat_interval)
                    await send_safe({"type": "ping"})

            hb_task = asyncio.create_task(heartbeat_loop())
            in_flight: set[asyncio.Task] = set()
            try:
                async for raw in ws:
                    if self._stop.is_set():
                        break
                    try:
                        frame = json.loads(raw)
                    except ValueError:
                        continue
                    if not isinstance(frame, dict) or frame.get("type") == "pong":
                        continue

                    async def dispatch(msg: dict[str, Any]) -> None:
                        reply = await self.executor.handle_frame(msg)
                        if reply is not None:
                            await send_safe(reply)

                    job = asyncio.create_task(dispatch(frame))
                    in_flight.add(job)
                    job.add_done_callback(in_flight.discard)
            finally:
                hb_task.cancel()
                for job in list(in_flight):
                    job.cancel()
                await asyncio.gather(hb_task, *in_flight, return_exceptions=True)

    async def run_forever(self) -> None:
        delay = 1.0
        while not self._stop.is_set():
            try:
                await self.run_once()
                delay = 1.0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Node connection lost (%s); reconnecting in %.1fs", type(exc).__name__, delay)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=delay)
            except TimeoutError:
                pass
            delay = min(delay * 2.0, 30.0)


def parse_workspace_specs(specs: list[str]) -> dict[str, str]:
    result: dict[str, str] = {}
    for item in specs:
        if "=" not in item:
            raise ValueError(f"Workspace must be formatted as alias=path, got: {item!r}")
        alias, raw_path = item.split("=", 1)
        result[alias.strip()] = raw_path.strip()
    return result


def default_node_id() -> str:
    raw = re.sub(r"[^a-zA-Z0-9_-]+", "_", socket.gethostname()).strip("_")
    return (raw or "edge_node")[:32]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="svior-node",
        description="Lightweight edge node agent connecting local workspaces to cloud Svior over reverse WebSocket.",
    )
    parser.add_argument(
        "--url",
        default=os.environ.get("SVIOR_NODE_URL", "ws://127.0.0.1:8000/api/nodes/ws"),
        help="Cloud Svior node WebSocket endpoint (default: ws://127.0.0.1:8000/api/nodes/ws)",
    )
    parser.add_argument(
        "--token",
        default=os.environ.get("SVIOR_NODE_TOKEN", ""),
        help="Shared pairing token matching cloud nodes.token (or env SVIOR_NODE_TOKEN)",
    )
    parser.add_argument(
        "--node-id",
        default=os.environ.get("SVIOR_NODE_ID", "") or default_node_id(),
        help="Unique node identifier (1-32 chars [a-zA-Z0-9_-], default: sanitized hostname)",
    )
    parser.add_argument(
        "--workspace",
        action="append",
        default=[],
        help="Whitelisted local workspace as alias=path (repeatable; or env SVIOR_NODE_WORKSPACES)",
    )
    parser.add_argument(
        "--allow-exec",
        action="store_true",
        help="Expose bounded local shell execution tool (always subject to cloud approval in ask/auto mode)",
    )
    parser.add_argument(
        "--ledger",
        default=str(Path.home() / ".svior-node" / "ledger.json"),
        help="Path to local JSON idempotency ledger",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

    if not args.token.strip():
        print("Error: --token (or SVIOR_NODE_TOKEN) is required.", file=sys.stderr)
        return 2
    ws_specs = list(args.workspace or [])
    if not ws_specs and os.environ.get("SVIOR_NODE_WORKSPACES"):
        ws_specs = [part for part in os.environ["SVIOR_NODE_WORKSPACES"].split(";") if part.strip()]
    if not ws_specs:
        print("Error: at least one --workspace alias=path is required.", file=sys.stderr)
        return 2

    try:
        workspaces = parse_workspace_specs(ws_specs)
        ledger = IdempotencyLedger(Path(args.ledger)) if args.ledger else IdempotencyLedger()
        executor = NodeExecutor(workspaces, allow_exec=args.allow_exec, ledger=ledger)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    client = NodeAgentClient(args.url, args.token, args.node_id, executor)
    try:
        asyncio.run(client.run_forever())
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
