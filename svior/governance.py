"""Synchronous policy decisions and channel-scoped inbound rate limits."""
from __future__ import annotations

import time
from collections import deque
from dataclasses import replace

from .config import GovernanceConfig, PolicyRule
from .types import ChannelMessage, Decision, Event, EventKind

PERMISSION_MODES = frozenset({"ask", "auto", "full_auto"})
READ_ONLY_TOOLS = frozenset({"read", "glob", "grep", "memory_search", "check_task"})
HIGH_RISK_TOOLS = frozenset({"bash"})


class Governance:
    """Explicit QQ rules grant capabilities; local sessions use the default rule.

    ``default`` is deliberately not an implicit grant to a remote chat. A QQ
    user, group or session selector must match before its capabilities apply.
    """

    def __init__(self, config: GovernanceConfig, bus=None, *, feishu_admins: list[str] | None = None):
        self.config = config
        self.bus = bus
        self.feishu_admins = feishu_admins
        self._arrivals: dict[str, deque[float]] = {}
        self._auto_arrivals: deque[float] = deque()
        self.rules_revision = 0
        self.auto_revision = 0

    @staticmethod
    def session_id_for(message: ChannelMessage) -> str:
        if message.channel == "qq":
            kind = "g" if message.is_group or message.chat_id.startswith("g:") else "u"
            identity = message.chat_id if kind == "g" else message.sender_id
            if identity.startswith(("g:", "u:")):
                identity = identity[2:]
            return f"qq:{kind}:{identity}"
        if message.channel == "feishu":
            if message.is_group:
                return f"feishu:g:{message.chat_id}"
            return f"feishu:u:{message.sender_id or message.chat_id}"
        return f"local:{message.chat_id or 'desktop'}"

    @staticmethod
    def scope_for(message: ChannelMessage) -> str:
        """Use the channel namespace as the exact memory isolation boundary."""
        return Governance.session_id_for(message)

    memory_scope = scope_for

    @staticmethod
    def _selector(selector: str) -> str:
        if selector.startswith("group:g:"):
            return "group:" + selector[len("group:g:"):]
        if selector.startswith("user:u:"):
            return "user:" + selector[len("user:u:"):]
        return selector

    def rule_for(self, chat_id: str, sender_id: str, session_id: str = "") -> PolicyRule:
        """Resolve session > user > group > default, normalizing group aliases.

        Callers should always pass the explicit ``qq:g:...``, ``qq:u:...`` or
        ``local:...`` session namespace. Legacy ``g:``/``u:`` chat IDs are also
        treated as remote, never as local desktop sessions.
        """
        rules = {}
        for rule in self.config.rules:
            # Defensive while loading older configs; config owns deserialization.
            if isinstance(rule, dict):
                rule = PolicyRule(**rule)
            rules[self._selector(rule.match)] = rule
        remote = session_id.startswith(("qq:", "feishu:")) or chat_id.startswith(("g:", "u:"))
        group = session_id.startswith(("qq:g:", "feishu:g:")) or chat_id.startswith("g:")
        if session_id.startswith("qq:g:"):
            group_id = session_id[len("qq:g:"):]
        elif session_id.startswith("feishu:g:"):
            group_id = session_id[len("feishu:g:"):]
        else:
            group_id = chat_id.removeprefix("g:")
        user_id = sender_id.removeprefix("u:")
        selectors = [f"session:{session_id}"] if session_id else []
        selectors.append(f"user:{user_id}")
        if group:
            selectors.append(f"group:{group_id}")
        for selector in selectors:
            if selector in rules:
                return replace(rules[selector])
        default = rules.get("default", PolicyRule())
        # Configured Feishu admin in a private (p2p) chat shares owner permissions.
        if (session_id.startswith("feishu:u:") and not group
                and user_id and user_id in (self.feishu_admins or [])):
            return replace(default)
        if remote:
            return replace(default, allowed_tools=["read", "glob", "grep"],
                           approval_tools=[], allow_task_spawn=False,
                           knowledge_scopes=[])
        return replace(default)

    def decide(self, tool_name: str, rule: PolicyRule) -> Decision:
        """Deny beats allow/approval; permission mode controls approval gates.

        Modes:
        - ``ask``: read-only tools allow; all mutating/exec tools require approval.
        - ``auto`` (default): read + routine edits/memory/task tools allow; high-risk tools (bash) require approval.
        - ``full_auto``: all allowlisted tools run directly without approval prompts.
        """
        if tool_name in rule.denied_tools or tool_name not in rule.allowed_tools:
            return Decision.deny
        if tool_name in {"spawn", "spawn_task", "task_spawn", "cancel_task"} and not rule.allow_task_spawn:
            return Decision.deny
        mode = getattr(self.config, "mode", "auto")
        if mode == "full_auto":
            return Decision.allow
        if mode == "ask":
            if tool_name in READ_ONLY_TOOLS and tool_name not in rule.approval_tools:
                return Decision.allow
            return Decision.approval
        # Default "auto" mode: require approval for high-risk or explicitly gated tools.
        if tool_name in HIGH_RISK_TOOLS or tool_name in rule.approval_tools:
            return Decision.approval
        return Decision.allow

    def reserve_auto(self, used: int) -> bool:
        policy = self.config.auto_policy
        mode = getattr(self.config, "mode", "auto")
        if mode == "ask" or self.config.auto_mode is not True or used >= policy.max_auto_per_run:
            return False
        current = time.monotonic()
        while self._auto_arrivals and self._auto_arrivals[0] <= current - 60:
            self._auto_arrivals.popleft()
        if len(self._auto_arrivals) >= policy.max_auto_per_minute:
            return False
        self._auto_arrivals.append(current)
        return True

    def inbound_allowed(self, message: ChannelMessage) -> bool:
        """Sliding 60-second rate limit, isolated by channel and chat identity.

        Counts accepted messages, using a monotonic clock rather than untrusted
        channel timestamps. A nonpositive rate disables inbound traffic.
        """
        key = self.session_id_for(message)
        rule = self.rule_for(message.chat_id, message.sender_id, key)
        current = time.monotonic()
        # Remove idle buckets so chats do not accumulate forever.
        for old_key in list(self._arrivals):
            bucket = self._arrivals[old_key]
            while bucket and bucket[0] <= current - 60:
                bucket.popleft()
            if not bucket:
                del self._arrivals[old_key]
        bucket = self._arrivals.setdefault(key, deque())
        allowed = rule.rate_per_minute > 0 and len(bucket) < rule.rate_per_minute
        if allowed:
            bucket.append(current)
        elif self.bus is not None:
            self.bus.publish_nowait(Event(
                EventKind.log, {"component": "governance", "op": "rate_limited", "scope": key},
                session_id=key,
            ))
        return allowed
