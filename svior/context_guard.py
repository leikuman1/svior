"""Runtime environment fingerprinting, event-driven <system-reminder> rendering,
prompt-injection tag sanitization, and write-time repeated-error rate limiting.

Design invariants:
- KV-Cache preservation: environment state is tracked via a deterministic
  ``env_fingerprint`` hash across restarts and turns. When unchanged, zero
  reminder text is injected so prompt prefixes remain byte-identical.
- Byte-frozen replay: rendered reminders contain no volatile timestamps and are
  persisted verbatim alongside the turn in model-only history.
- Untrusted boundary hygiene: user input, tool outputs, and recalled/resident
  memory text are sanitized to prevent forged ``<system-reminder>`` tags.
"""
from __future__ import annotations

from collections import OrderedDict
import json
import re
from typing import Any, Iterable

from .types import sha256_text

_REMINDER_TAG_RE = re.compile(r"(?is)<\s*(/?)\s*system-reminder([^>]*)>")
_DEFAULT_MAX_STREAK_ENTRIES = 512
_FULL_ERROR_ALLOWANCE = 2


def sanitize_system_reminders(text: str) -> str:
    """Neutralize any literal <system-reminder> / </system-reminder> tags in
    untrusted text (user input, tool outputs, or recalled memories)."""
    if not isinstance(text, str) or not text:
        return "" if text is None else str(text)
    if "system-reminder" not in text.lower():
        return text
    return _REMINDER_TAG_RE.sub(r"&lt;\1system-reminder\2&gt;", text)


def build_env_snapshot(
    *,
    nodes: Any | None,
    permitted: Iterable[Any],
) -> tuple[str, dict[str, Any]]:
    """Compute a deterministic ``(env_fingerprint, env_state)`` from currently
    permitted external tools (edge nodes + MCP) and live node connectivity.

    Only nodes with at least one permitted tool are included so restricted
    sessions cannot observe private devices denied by governance.
    """
    permitted_list = list(permitted)
    permitted_node_tools: dict[str, list[str]] = {}
    mcp_tools: list[str] = []
    for desc in permitted_list:
        ns = getattr(desc, "namespace", "")
        canon = str(getattr(desc, "canonical_name", "") or "")
        if not canon:
            continue
        if ns == "node":
            nid = str(getattr(desc, "node_id", "") or "")
            if nid:
                permitted_node_tools.setdefault(nid, []).append(canon)
        elif ns == "mcp":
            mcp_tools.append(canon)

    live_by_id: dict[str, dict[str, Any]] = {}
    if nodes is not None and hasattr(nodes, "status_summary"):
        summary = nodes.status_summary() or {}
        for item in summary.get("nodes") or []:
            if isinstance(item, dict) and item.get("node_id"):
                live_by_id[str(item["node_id"])] = item

    node_entries: list[dict[str, Any]] = []
    for nid in sorted(permitted_node_tools):
        info = live_by_id.get(nid) or {}
        node_entries.append(
            {
                "node_id": nid,
                "online": bool(info.get("online", False)),
                "os": str(info.get("os") or "unknown"),
                "workspaces": sorted(
                    str(w) for w in (info.get("workspaces") or []) if isinstance(w, str)
                ),
                "tools": sorted(set(permitted_node_tools[nid])),
            }
        )

    env_state: dict[str, Any] = {
        "nodes": node_entries,
        "mcp_tools": sorted(set(mcp_tools)),
    }
    encoded = json.dumps(env_state, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    env_fingerprint = sha256_text(encoded)[:16]
    return env_fingerprint, env_state


def _all_tools_from_state(state: dict[str, Any] | None) -> set[str]:
    if not isinstance(state, dict):
        return set()
    tools: set[str] = set(str(t) for t in (state.get("mcp_tools") or []) if isinstance(t, str))
    for node in state.get("nodes") or []:
        if isinstance(node, dict):
            tools.update(str(t) for t in (node.get("tools") or []) if isinstance(t, str))
    return tools


def _nodes_by_id(state: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    if not isinstance(state, dict):
        return {}
    result: dict[str, dict[str, Any]] = {}
    for node in state.get("nodes") or []:
        if isinstance(node, dict) and node.get("node_id"):
            result[str(node["node_id"])] = node
    return result


def _format_node_line(node: dict[str, Any]) -> str:
    nid = node["node_id"]
    status = "CONNECTED" if node.get("online") else "DISCONNECTED"
    os_name = node.get("os") or "unknown"
    ws = ", ".join(node.get("workspaces") or []) or "none"
    return f"- Node '{nid}': {status} (os={os_name}, workspaces=[{ws}])"


def render_env_reminder(
    *,
    current_fp: str,
    current_state: dict[str, Any],
    previous_env: dict[str, Any] | None,
    has_history: bool,
) -> str:
    """Render a byte-frozen ``<system-reminder>`` block when environment state
    has changed relative to the session's last recorded baseline.

    Rules:
    - Brand-new session (``previous_env is None`` and ``not has_history``):
      return ``""`` (silent baseline capture).
    - Pre-existing legacy session (``previous_env is None`` and ``has_history``):
      emit one baseline sync reminder summarizing live nodes and external tools.
    - Tracked session with identical fingerprint: return ``""`` (zero injection).
    - Tracked session with changed fingerprint: emit exact node & tool diffs.
    """
    if previous_env is None:
        if not has_history:
            return ""
        lines = [
            f"Runtime environment baseline sync (env_fingerprint={current_fp}).",
        ]
        nodes = current_state.get("nodes") or []
        if nodes:
            lines.append("Current paired edge nodes:")
            lines.extend(_format_node_line(n) for n in nodes)
        else:
            lines.append("Current paired edge nodes: none.")
        ext_tools = sorted(_all_tools_from_state(current_state))
        if ext_tools:
            lines.append(f"Current external tools ({len(ext_tools)}): {', '.join(ext_tools)}")
        else:
            lines.append("Current external tools: none.")
        lines.append(
            "Earlier turns predated environment tracking. Any earlier claims about "
            "disconnected devices or missing tools may be outdated; rely on your "
            "currently available tools and verify live status before refusing."
        )
        return "<system-reminder>\n" + "\n".join(lines) + "\n</system-reminder>"

    prev_fp = str(previous_env.get("fingerprint") or "")
    if prev_fp == current_fp:
        return ""

    prev_state = previous_env.get("state") if isinstance(previous_env.get("state"), dict) else {}
    prev_nodes = _nodes_by_id(prev_state)
    curr_nodes = _nodes_by_id(current_state)

    changes: list[str] = []
    for nid in sorted(set(prev_nodes) | set(curr_nodes)):
        old_n = prev_nodes.get(nid)
        new_n = curr_nodes.get(nid)
        if old_n is None and new_n is not None:
            status = "CONNECTED" if new_n.get("online") else "DISCONNECTED"
            ws = ", ".join(new_n.get("workspaces") or []) or "none"
            changes.append(
                f"- Node '{nid}' paired: {status} (os={new_n.get('os', 'unknown')}, workspaces=[{ws}])"
            )
        elif old_n is not None and new_n is None:
            changes.append(f"- Node '{nid}' removed")
        elif old_n is not None and new_n is not None:
            old_online = bool(old_n.get("online"))
            new_online = bool(new_n.get("online"))
            old_ws = list(old_n.get("workspaces") or [])
            new_ws = list(new_n.get("workspaces") or [])
            if old_online != new_online:
                transition = "DISCONNECTED -> CONNECTED" if new_online else "CONNECTED -> DISCONNECTED"
                ws = ", ".join(new_ws) or "none"
                changes.append(
                    f"- Node '{nid}' status changed: {transition} (os={new_n.get('os', 'unknown')}, workspaces=[{ws}])"
                )
            elif old_ws != new_ws:
                changes.append(
                    f"- Node '{nid}' workspaces changed: [{', '.join(old_ws) or 'none'}] -> [{', '.join(new_ws) or 'none'}]"
                )

    prev_tools = _all_tools_from_state(prev_state)
    curr_tools = _all_tools_from_state(current_state)
    added_tools = sorted(curr_tools - prev_tools)
    removed_tools = sorted(prev_tools - curr_tools)

    lines = [
        f"Runtime environment changed (env_fingerprint={prev_fp or 'none'} -> {current_fp}).",
    ]
    if changes:
        lines.extend(changes)
    if added_tools:
        lines.append(f"- Added tools: {', '.join(added_tools)}")
    if removed_tools:
        lines.append(f"- Removed tools: {', '.join(removed_tools)}")
    if curr_nodes:
        lines.append("Current paired edge nodes:")
        lines.extend(_format_node_line(curr_nodes[nid]) for nid in sorted(curr_nodes))
    lines.append(
        "Earlier connection errors or capability refusals from previous environment states are outdated. "
        "Rely on your currently available tools and probe live state rather than repeating past refusals."
    )
    return "<system-reminder>\n" + "\n".join(lines) + "\n</system-reminder>"


def classify_tool_error(
    *,
    exc: BaseException | None,
    output: str,
    desc: Any | None,
    fallback_name: str,
) -> tuple[str, str]:
    """Return a stable ``(resource_key, error_kind)`` pair for write-time
    repeated-error rate limiting (C.2)."""
    exc_name = type(exc).__name__ if exc is not None else ""
    lowered = (output or "").lower()

    if exc_name == "NodeOfflineError" or "is currently offline" in lowered:
        error_kind = "NODE_OFFLINE"
    elif isinstance(exc, TimeoutError) or "timed out" in lowered or "timeout" in lowered or "timeout" in exc_name.lower():
        error_kind = "TIMEOUT"
    elif (
        isinstance(exc, PermissionError)
        or "401" in lowered
        or "403" in lowered
        or "unauthorized" in lowered
        or "forbidden" in lowered
    ):
        error_kind = "AUTH_ERROR"
    elif any(tok in lowered for tok in ("connection", "connect", "refused", "unreachable", "disconnected")):
        error_kind = "CONN_ERROR"
    elif exc is not None:
        error_kind = f"TOOL_ERROR:{exc_name}"
    else:
        error_kind = "TOOL_ERROR"

    ns = getattr(desc, "namespace", "") if desc is not None else ""
    if ns == "node" and error_kind in {"NODE_OFFLINE", "TIMEOUT", "AUTH_ERROR", "CONN_ERROR"}:
        resource_key = f"node:{getattr(desc, 'node_id', '') or fallback_name}"
    elif ns == "mcp" and error_kind in {"TIMEOUT", "AUTH_ERROR", "CONN_ERROR"}:
        resource_key = f"mcp:{getattr(desc, 'server_name', '') or fallback_name}"
    elif desc is not None and getattr(desc, "canonical_name", ""):
        resource_key = str(desc.canonical_name)
    else:
        resource_key = fallback_name
    return resource_key, error_kind


class ErrorStreakTracker:
    """Bounded in-memory consecutive failure tracker keyed by
    ``(scope, env_fingerprint, resource_key, error_kind)``.

    The first ``full_allowance`` (default 2) consecutive failures keep full
    diagnostic output; from the 3rd consecutive failure onward within the same
    ``env_fingerprint``, returns a compact structured deduplication notice so
    retry loops cannot flood the context window.
    """

    def __init__(
        self,
        *,
        full_allowance: int = _FULL_ERROR_ALLOWANCE,
        max_entries: int = _DEFAULT_MAX_STREAK_ENTRIES,
    ) -> None:
        self.full_allowance = max(1, int(full_allowance))
        self.max_entries = max(32, int(max_entries))
        self._counts: OrderedDict[tuple[str, str, str, str], int] = OrderedDict()

    def record_success(self, scope: str, env_fingerprint: str, resource_key: str) -> None:
        stale_keys = [
            key
            for key in self._counts
            if key[0] == scope and key[1] == env_fingerprint and key[2] == resource_key
        ]
        for key in stale_keys:
            self._counts.pop(key, None)

    def record_failure(
        self,
        scope: str,
        env_fingerprint: str,
        resource_key: str,
        error_kind: str,
        raw_output: str,
    ) -> tuple[int, str]:
        key = (scope, env_fingerprint, resource_key, error_kind)
        count = self._counts.get(key, 0) + 1
        self._counts[key] = count
        self._counts.move_to_end(key)
        while len(self._counts) > self.max_entries:
            self._counts.popitem(last=False)

        if count <= self.full_allowance:
            return count, raw_output

        compact = (
            f"[Repeated error rate-limited] resource={resource_key} "
            f"error_code={error_kind} repeat_count={count} env={env_fingerprint}. "
            "Stop retrying the same failing operation and inform the user to update "
            "configuration or restore connectivity."
        )
        return count, compact
