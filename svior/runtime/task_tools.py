"""Background durable task delegation tools for the main chat agent."""
from __future__ import annotations

import json

TASK_TOOLS = frozenset({"spawn_task", "check_task", "cancel_task"})


def task_tool_specs(names: set[str]) -> list[dict]:
    specs = {
        "spawn_task": (
            "Delegate a long-running, multi-step, or parallel job to a durable background worker "
            "so the main conversation stays responsive. Handle quick questions and direct "
            "single-step edits inline instead of spawning a task.",
            {
                "goal": {"type": "string", "description": "Clear objective for the background worker."},
                "title": {"type": "string", "description": "Optional short title (max 120 chars)."},
                "acceptance": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional acceptance criteria.",
                },
            },
            ["goal"],
        ),
        "check_task": (
            "Check the current state, phase, and summary output of a background task in this session.",
            {
                "task_id": {"type": "string", "description": "Task ID returned by spawn_task."},
            },
            ["task_id"],
        ),
        "cancel_task": (
            "Cancel an active background task in this session.",
            {
                "task_id": {"type": "string", "description": "Task ID to cancel."},
            },
            ["task_id"],
        ),
    }
    return [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": desc,
                "parameters": {
                    "type": "object",
                    "properties": props,
                    "required": required,
                    "additionalProperties": False,
                },
            },
        }
        for name, (desc, props, required) in specs.items()
        if name in names
    ]


class TaskToolRunner:
    """Executes background task tools strictly within the caller's session boundary."""

    def __init__(self, orchestrator, storage, *, session_id: str, origin: dict | None = None):
        self.orchestrator = orchestrator
        self.storage = storage
        self.session_id = session_id
        self.origin = dict(origin or {"channel": "local", "chat_id": "desktop", "sender_id": "local-user"})

    def _visible(self, task_session_id: str) -> bool:
        if task_session_id == self.session_id:
            return True
        if self.session_id.startswith("local") and task_session_id.startswith("local"):
            return True
        return False

    async def execute(self, name: str, args: dict) -> str:
        if name == "spawn_task":
            return await self._spawn(args)
        if name == "check_task":
            return await self._check(args)
        if name == "cancel_task":
            return await self._cancel(args)
        raise ValueError(f"Unknown task tool: {name}")

    async def _spawn(self, args: dict) -> str:
        goal = args.get("goal")
        if not isinstance(goal, str) or not goal.strip():
            raise ValueError("goal must be a nonempty string.")
        title = args.get("title", "")
        if not isinstance(title, str) or len(title) > 120:
            raise ValueError("title must be a string up to 120 characters.")
        acceptance = args.get("acceptance") or []
        if not isinstance(acceptance, list) or any(not isinstance(x, str) for x in acceptance):
            raise ValueError("acceptance must be a list of strings.")
        task = await self.orchestrator.submit(
            goal.strip(),
            title=title.strip(),
            acceptance=[a.strip() for a in acceptance if a.strip()],
            origin=dict(self.origin),
            session_id=self.session_id,
        )
        return json.dumps(
            {
                "task_id": task.id,
                "title": task.title,
                "state": task.state.value,
            },
            ensure_ascii=False,
        )

    async def _check(self, args: dict) -> str:
        task_id = args.get("task_id")
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("task_id must be a nonempty string.")
        details = await self.orchestrator.task_details(task_id.strip())
        task = details.get("task")
        if not task:
            raise ValueError("Task not found.")
        if not self._visible(str(task.get("session_id", ""))):
            raise PermissionError("Cannot inspect a task outside this session.")
        result = task.get("result") or {}
        return json.dumps(
            {
                "task_id": task["id"],
                "title": task.get("title", ""),
                "state": task.get("state", ""),
                "phase": details.get("phase", ""),
                "output": str(result.get("output", ""))[:1500],
                "error": str(result.get("error", ""))[:500],
            },
            ensure_ascii=False,
        )

    async def _cancel(self, args: dict) -> str:
        task_id = args.get("task_id")
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("task_id must be a nonempty string.")
        task = await self.storage.get_task(task_id.strip())
        if task is None:
            raise ValueError("Task not found.")
        if not self._visible(task.session_id):
            raise PermissionError("Cannot cancel a task outside this session.")
        ok = await self.orchestrator.cancel(task.id)
        return json.dumps({"task_id": task.id, "cancelled": bool(ok)}, ensure_ascii=False)
