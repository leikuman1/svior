"""Lightweight in-memory edge-node loopback stub for server-side tests.

The production Windows/macOS edge node runs natively in Rust inside
``svior-desktop`` (``src-tauri/src/node_engine.rs``). This small helper lets
Python pytest suites exercise ``NodeRegistry``, ``waiting_node`` resume,
Context Guard, and Context Debug without duplicating a production agent.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any


class StubNodeExecutor:
    """Minimal loopback handler matching NodeRegistry RPC & probe_artifact wire protocol."""

    def __init__(self, workspaces: dict[str, Path], *, allow_exec: bool = False):
        self.workspaces = {alias: Path(p).resolve() for alias, p in workspaces.items()}
        self.allow_exec = allow_exec
        self._ledger: dict[str, dict[str, Any]] = {}

    def hello_manifest(self, node_id: str) -> dict[str, Any]:
        tools = [
            {
                "name": "list_workspaces",
                "description": "List whitelisted folders.",
                "parameters": {"type": "object", "properties": {}},
                "read_only": True,
                "high_risk": False,
            },
            {
                "name": "read",
                "description": "Read a file in workspace.",
                "parameters": {
                    "type": "object",
                    "properties": {"workspace": {"type": "string"}, "path": {"type": "string"}},
                    "required": ["workspace", "path"],
                },
                "read_only": True,
                "high_risk": False,
            },
            {
                "name": "glob",
                "description": "Glob files in workspace.",
                "parameters": {
                    "type": "object",
                    "properties": {"workspace": {"type": "string"}, "pattern": {"type": "string"}},
                    "required": ["workspace", "pattern"],
                },
                "read_only": True,
                "high_risk": False,
            },
            {
                "name": "write",
                "description": "Write a file in workspace.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "workspace": {"type": "string"},
                        "path": {"type": "string"},
                        "content": {"type": "string"},
                    },
                    "required": ["workspace", "path", "content"],
                },
                "read_only": False,
                "high_risk": False,
            },
        ]
        return {
            "type": "hello",
            "node_id": node_id,
            "os": "windows-x86_64",
            "hostname": node_id,
            "workspaces": sorted(self.workspaces.keys()),
            "tools": tools,
        }

    def _safe_path(self, workspace: str, rel: str) -> Path:
        if workspace not in self.workspaces:
            raise ValueError(f"Unknown workspace: {workspace}")
        root = self.workspaces[workspace]
        target = (root / rel).resolve()
        if target != root and root not in target.parents:
            raise PermissionError("Path escapes whitelisted workspace")
        return target

    async def handle_frame(self, frame: dict[str, Any]) -> dict[str, Any] | None:
        msg_type = frame.get("type")
        action_id = str(frame.get("action_id") or "")
        if msg_type == "probe_artifact":
            ws = str(frame.get("workspace") or "")
            rel = str(frame.get("rel_path") or frame.get("path") or "")
            started_at = float(frame.get("started_at") or 0.0)
            try:
                p = self._safe_path(ws, rel)
                if not p.is_file():
                    return {"type": "rpc_result", "action_id": action_id, "ok": True, "data": {"exists": False}}
                mtime = p.stat().st_mtime
                if started_at > 0 and mtime < started_at - 1.0:
                    return {"type": "rpc_result", "action_id": action_id, "ok": True, "data": {"exists": False}}
                data = p.read_bytes()
                return {
                    "type": "rpc_result",
                    "action_id": action_id,
                    "ok": True,
                    "data": {
                        "exists": True,
                        "size": len(data),
                        "mtime": mtime,
                        "sha256": hashlib.sha256(data).hexdigest(),
                    },
                }
            except Exception as exc:
                return {"type": "rpc_result", "action_id": action_id, "ok": False, "error": str(exc)}

        if msg_type != "tool_call":
            return None

        if action_id and action_id in self._ledger:
            return {**self._ledger[action_id], "deduped": True}

        name = str(frame.get("tool") or frame.get("name") or "")
        args = frame.get("arguments") if isinstance(frame.get("arguments"), dict) else {}
        try:
            if name == "list_workspaces":
                out = json.dumps({"workspaces": sorted(self.workspaces.keys())}, ensure_ascii=False)
            elif name == "read":
                p = self._safe_path(str(args["workspace"]), str(args["path"]))
                out = p.read_text(encoding="utf-8")
            elif name == "glob":
                root = self.workspaces[str(args["workspace"])]
                matches = sorted(str(m.relative_to(root)).replace("\\", "/") for m in root.glob(str(args["pattern"])))
                out = json.dumps({"matches": matches}, ensure_ascii=False)
            elif name == "write":
                p = self._safe_path(str(args["workspace"]), str(args["path"]))
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(str(args.get("content", "")), encoding="utf-8")
                out = f"wrote {args['path']}"
            else:
                raise ValueError(f"Unsupported stub tool: {name}")
            reply = {"type": "rpc_result", "action_id": action_id, "ok": True, "output": out}
        except Exception as exc:
            reply = {"type": "rpc_result", "action_id": action_id, "ok": False, "output": str(exc)}

        if action_id:
            self._ledger[action_id] = reply
        return reply
