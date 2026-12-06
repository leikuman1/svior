"""Unified ToolRegistry, ToolProvider protocol, built-in providers, and
on-demand schema loading for external MCP / edge-node tools."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import re
from typing import Any, Literal, Protocol

from langchain_core.tools import StructuredTool

from ..config import GovernanceConfig, PolicyRule
from ..governance import BUILTIN_CANONICAL_NAMES, Governance, READ_ONLY_TOOLS, decide_tool
from ..types import Decision
from .memory_tools import MEMORY_TOOLS, MemoryToolRunner, memory_tool_specs
from .task_tools import TASK_TOOLS, TaskToolRunner, task_tool_specs
from .tools import ToolRunner, tool_specs
from .web_tools import WEB_TOOLS, WebToolRunner, web_tool_specs

Availability = Literal["always_on", "device_bound"]
_SAFE_WIRE_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_WORKSPACE_NAMES = frozenset({"read", "glob", "grep", "write", "edit", "bash"})


def sanitize_wire_name(prefix: str, server: str, remote_name: str) -> str:
    """Produce a deterministic OpenAI/DeepSeek-valid tool name (^[a-zA-Z0-9_-]{1,64}$)."""
    safe_prefix = _SAFE_WIRE_RE.sub("_", prefix).strip("_") or "ext"
    safe_server = _SAFE_WIRE_RE.sub("_", server).strip("_") or "srv"
    safe_tool = _SAFE_WIRE_RE.sub("_", remote_name).strip("_") or "tool"
    candidate = f"{safe_prefix}__{safe_server}__{safe_tool}"
    if len(candidate) <= 64:
        return candidate
    digest = hashlib.sha256(f"{prefix}:{server}.{remote_name}".encode("utf-8")).hexdigest()[:8]
    return f"{candidate[:55].rstrip('_')}_{digest}"


def normalize_parameters_schema(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Ensure every tool schema is a valid JSON Schema object accepted by LLM gateways."""
    if not isinstance(raw, dict):
        return {"type": "object", "properties": {}}
    schema = dict(raw)
    if schema.get("type") != "object":
        schema["type"] = "object"
    if not isinstance(schema.get("properties"), dict):
        schema["properties"] = {}
    return schema


@dataclass(frozen=True)
class ToolDescriptor:
    wire_name: str
    canonical_name: str
    namespace: str
    description: str
    parameters: dict[str, Any]
    availability: Availability = "always_on"
    node_id: str = ""
    read_only: bool = False
    high_risk: bool = False
    server_name: str = ""
    remote_name: str = ""

    def summary_line(self) -> str:
        first_line = (self.description or "").strip().splitlines()[0] if self.description else ""
        clipped = first_line[:120] + ("…" if len(first_line) > 120 else "")
        tags: list[str] = []
        if self.read_only:
            tags.append("read-only")
        if self.high_risk:
            tags.append("high-risk")
        if self.availability == "device_bound":
            tags.append(f"node:{self.node_id or 'edge'}")
        tag_str = f" [{', '.join(tags)}]" if tags else ""
        return f"- {self.canonical_name}{tag_str}: {clipped or 'No description.'}"


class ToolProvider(Protocol):
    def descriptors(self) -> list[ToolDescriptor]: ...
    async def execute(self, wire_name: str, args: dict[str, Any]) -> tuple[bool, str]: ...


class WorkspaceToolProvider:
    """Built-in cloud workspace file & shell tools (namespace: cloud:*)."""

    def __init__(self, runner: ToolRunner):
        self.runner = runner
        self._descriptors = [
            ToolDescriptor(
                wire_name=spec["function"]["name"],
                canonical_name=BUILTIN_CANONICAL_NAMES[spec["function"]["name"]],
                namespace="cloud",
                description=spec["function"]["description"],
                parameters=spec["function"]["parameters"],
                availability="always_on",
                read_only=spec["function"]["name"] in READ_ONLY_TOOLS,
                high_risk=spec["function"]["name"] == "bash",
            )
            for spec in tool_specs(set(_WORKSPACE_NAMES))
        ]

    def descriptors(self) -> list[ToolDescriptor]:
        return list(self._descriptors)

    async def execute(self, wire_name: str, args: dict[str, Any]) -> tuple[bool, str]:
        output = await self.runner.execute(wire_name, args)
        ok = not (wire_name == "bash" and not output.startswith("exit_code=0\n"))
        return ok, output


class MemoryToolProvider:
    """Built-in scope-bound memory tools (namespace: memory:*)."""

    def __init__(self, runner: MemoryToolRunner):
        self.runner = runner
        self._descriptors = [
            ToolDescriptor(
                wire_name=spec["function"]["name"],
                canonical_name=BUILTIN_CANONICAL_NAMES[spec["function"]["name"]],
                namespace="memory",
                description=spec["function"]["description"],
                parameters=spec["function"]["parameters"],
                availability="always_on",
                read_only=spec["function"]["name"] in READ_ONLY_TOOLS,
            )
            for spec in memory_tool_specs(set(MEMORY_TOOLS))
        ]

    def descriptors(self) -> list[ToolDescriptor]:
        return list(self._descriptors)

    async def execute(self, wire_name: str, args: dict[str, Any]) -> tuple[bool, str]:
        output = await self.runner.execute(wire_name, args)
        return True, output


class TaskToolProvider:
    """Built-in durable background task delegation tools (namespace: task:*)."""

    def __init__(self, runner: TaskToolRunner):
        self.runner = runner
        self._descriptors = [
            ToolDescriptor(
                wire_name=spec["function"]["name"],
                canonical_name=BUILTIN_CANONICAL_NAMES[spec["function"]["name"]],
                namespace="task",
                description=spec["function"]["description"],
                parameters=spec["function"]["parameters"],
                availability="always_on",
                read_only=spec["function"]["name"] in READ_ONLY_TOOLS,
            )
            for spec in task_tool_specs(set(TASK_TOOLS))
        ]

    def descriptors(self) -> list[ToolDescriptor]:
        return list(self._descriptors)

    async def execute(self, wire_name: str, args: dict[str, Any]) -> tuple[bool, str]:
        output = await self.runner.execute(wire_name, args)
        return True, output


class WebToolProvider:
    """Built-in web search & page fetch tools via DeepSeek Tool REST APIs (namespace: web:*)."""

    def __init__(self, runner: WebToolRunner):
        self.runner = runner
        self._descriptors = [
            ToolDescriptor(
                wire_name=spec["function"]["name"],
                canonical_name=BUILTIN_CANONICAL_NAMES[spec["function"]["name"]],
                namespace="web",
                description=spec["function"]["description"],
                parameters=spec["function"]["parameters"],
                availability="always_on",
                read_only=spec["function"]["name"] in READ_ONLY_TOOLS,
            )
            for spec in web_tool_specs(set(WEB_TOOLS))
        ]

    def descriptors(self) -> list[ToolDescriptor]:
        return list(self._descriptors)

    async def execute(self, wire_name: str, args: dict[str, Any]) -> tuple[bool, str]:
        output = await self.runner.execute(wire_name, args)
        return True, output


_NAMESPACE_ORDER = {"cloud": 0, "memory": 1, "task": 2, "web": 3, "mcp": 4, "node": 5, "meta": 6}


class ToolRegistry:
    """Aggregates built-in, MCP, and future edge-node ToolProviders with
    deterministic ordering and optional on-demand schema loading."""

    def __init__(self) -> None:
        self._providers: list[ToolProvider] = []
        self._by_wire: dict[str, tuple[ToolDescriptor, ToolProvider]] = {}
        self._by_canonical: dict[str, tuple[ToolDescriptor, ToolProvider]] = {}

    def register(self, provider: ToolProvider) -> None:
        self._providers.append(provider)
        for desc in provider.descriptors():
            self._by_wire[desc.wire_name] = (desc, provider)
            self._by_canonical[desc.canonical_name] = (desc, provider)

    def all_descriptors(self) -> list[ToolDescriptor]:
        items = [pair[0] for pair in self._by_wire.values()]
        items.sort(key=lambda d: (_NAMESPACE_ORDER.get(d.namespace, 99), d.canonical_name))
        return items

    def resolve(self, name: str) -> ToolDescriptor | None:
        pair = self._by_wire.get(name) or self._by_canonical.get(name)
        return pair[0] if pair else None

    async def execute(self, name: str, args: dict[str, Any]) -> tuple[bool, str]:
        pair = self._by_wire.get(name) or self._by_canonical.get(name)
        if pair is None:
            raise ValueError(f"Unknown tool: {name}")
        desc, provider = pair
        return await provider.execute(desc.wire_name, args)

    def permitted_descriptors(
        self,
        governance: Governance | None,
        rule: PolicyRule,
        *,
        role: str = "executor",
    ) -> list[ToolDescriptor]:
        gov = governance if governance is not None else Governance(GovernanceConfig())
        permitted: list[ToolDescriptor] = []
        for desc in self.all_descriptors():
            if role != "executor" and not desc.read_only:
                continue
            decision = decide_tool(
                gov,
                desc.wire_name,
                rule,
                canonical_name=desc.canonical_name,
                read_only=desc.read_only,
                high_risk=desc.high_risk,
            )
            if decision != Decision.deny:
                permitted.append(desc)
        return permitted

    def build_run_tools(
        self,
        permitted: list[ToolDescriptor],
        *,
        lazy_schema_threshold: int = 12,
    ) -> tuple[list[StructuredTool], str, dict[str, ToolDescriptor], dict[str, ToolDescriptor]]:
        """Build LangChain StructuredTools for a run.

        When the number of external (mcp / node) tools exceeds
        ``lazy_schema_threshold``, external schemas are omitted from the tool
        definitions and replaced with a compact static catalog + ``describe_tool``
        and ``call_tool`` meta-tools to preserve context budget and KV-Cache.

        Returns ``(lc_tools, catalog_prompt, bound_descriptors, deferred_descriptors)``.
        """
        core = [d for d in permitted if d.namespace in {"cloud", "memory", "task", "web"}]
        external = [d for d in permitted if d.namespace not in {"cloud", "memory", "task", "web"}]
        threshold = max(0, int(lazy_schema_threshold))
        defer_external = len(external) > threshold and len(external) > 0

        direct_descs = core if defer_external else [*core, *external]
        deferred_descs = external if defer_external else []

        bound_map: dict[str, ToolDescriptor] = {}
        deferred_map: dict[str, ToolDescriptor] = {}
        lc_tools: list[StructuredTool] = []

        for desc in direct_descs:
            bound_map[desc.wire_name] = desc
            lc_tools.append(self._make_lc_tool(desc))

        catalog_prompt = ""
        if deferred_descs:
            for desc in deferred_descs:
                deferred_map[desc.wire_name] = desc
                deferred_map[desc.canonical_name] = desc

            desc_meta = ToolDescriptor(
                wire_name="describe_tool",
                canonical_name="meta:describe_tool",
                namespace="meta",
                description=(
                    "Load the full JSON Schema and parameter details of a deferred external tool "
                    "listed in the External Tools Catalog before calling it via call_tool."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "tool_name": {
                            "type": "string",
                            "description": "Canonical name (e.g. mcp:github.list_issues) or wire name of the tool.",
                        }
                    },
                    "required": ["tool_name"],
                    "additionalProperties": False,
                },
                read_only=True,
            )
            call_meta = ToolDescriptor(
                wire_name="call_tool",
                canonical_name="meta:call_tool",
                namespace="meta",
                description=(
                    "Invoke a deferred external tool listed in the External Tools Catalog. "
                    "Use describe_tool first if you are unsure about its arguments."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "tool_name": {
                            "type": "string",
                            "description": "Canonical name (e.g. mcp:github.list_issues) or wire name of the tool.",
                        },
                        "arguments": {
                            "type": "object",
                            "description": "JSON object of arguments matching the tool's schema.",
                        },
                    },
                    "required": ["tool_name"],
                    "additionalProperties": False,
                },
                read_only=False,
            )
            bound_map[desc_meta.wire_name] = desc_meta
            bound_map[call_meta.wire_name] = call_meta

            async def _describe(tool_name: str = "") -> str:
                target = deferred_map.get(str(tool_name).strip())
                if target is None:
                    raise ValueError(f"Deferred tool not found or not permitted: {tool_name}")
                payload = {
                    "canonical_name": target.canonical_name,
                    "wire_name": target.wire_name,
                    "description": target.description,
                    "availability": target.availability,
                    "read_only": target.read_only,
                    "high_risk": target.high_risk,
                    "parameters": target.parameters,
                }
                return json.dumps({"ok": True, "output": json.dumps(payload, ensure_ascii=False)}, ensure_ascii=False)

            async def _call(tool_name: str = "", arguments: dict[str, Any] | None = None) -> str:
                target = deferred_map.get(str(tool_name).strip())
                if target is None:
                    raise ValueError(f"Deferred tool not found or not permitted: {tool_name}")
                call_args = arguments if isinstance(arguments, dict) else {}
                ok, output = await self.execute(target.wire_name, call_args)
                return json.dumps({"ok": ok, "output": output}, ensure_ascii=False)

            lc_tools.append(
                StructuredTool.from_function(
                    coroutine=_describe,
                    name=desc_meta.wire_name,
                    description=desc_meta.description,
                    args_schema=desc_meta.parameters,
                    infer_schema=False,
                )
            )
            lc_tools.append(
                StructuredTool.from_function(
                    coroutine=_call,
                    name=call_meta.wire_name,
                    description=call_meta.description,
                    args_schema=call_meta.parameters,
                    infer_schema=False,
                )
            )
            lines = [desc.summary_line() for desc in deferred_descs]
            catalog_prompt = (
                "\nExternal Tools Catalog (on-demand schemas — call describe_tool(tool_name) to inspect "
                "parameters and call_tool(tool_name, arguments) to execute):\n"
                + "\n".join(lines)
            )

        return lc_tools, catalog_prompt, bound_map, deferred_map

    def _make_lc_tool(self, desc: ToolDescriptor) -> StructuredTool:
        wire_name = desc.wire_name

        async def _adapter(**args: Any) -> str:
            ok, output = await self.execute(wire_name, args)
            return json.dumps({"ok": ok, "output": output}, ensure_ascii=False)

        return StructuredTool.from_function(
            coroutine=_adapter,
            name=wire_name,
            description=desc.description or desc.canonical_name,
            args_schema=normalize_parameters_schema(desc.parameters),
            infer_schema=False,
        )
