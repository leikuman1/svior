"""Phase 27 regression test: fnmatch namespace governance and deny precedence."""
from __future__ import annotations

import re

from svior.config import GovernanceConfig, PolicyRule
from svior.governance import Governance
from svior.runtime.registry import sanitize_wire_name
from svior.types import Decision


def test_fnmatch_namespace_governance_and_deny_precedence():
    rule = PolicyRule(
        allowed_tools=["cloud:*", "memory:*", "mcp:github.*", "node:win_pc.read"],
        denied_tools=["mcp:github.delete_*"],
        approval_tools=["*:bash", "mcp:github.create_*"],
    )

    # auto mode (default)
    auto_gov = Governance(GovernanceConfig(mode="auto"))
    assert auto_gov.decide("read", rule) == Decision.allow
    assert auto_gov.decide("bash", rule) == Decision.approval
    assert auto_gov.decide("memory_search", rule) == Decision.allow
    assert auto_gov.decide(
        "mcp__github__list_issues", rule, canonical_name="mcp:github.list_issues", read_only=True
    ) == Decision.allow
    assert auto_gov.decide(
        "mcp__github__create_issue", rule, canonical_name="mcp:github.create_issue", read_only=False
    ) == Decision.approval
    assert auto_gov.decide(
        "mcp__github__delete_repo", rule, canonical_name="mcp:github.delete_repo", high_risk=True
    ) == Decision.deny
    assert auto_gov.decide(
        "node__win_pc__read", rule, canonical_name="node:win_pc.read", read_only=True
    ) == Decision.allow
    assert auto_gov.decide(
        "node__win_pc__open_app", rule, canonical_name="node:win_pc.open_app"
    ) == Decision.deny
    # High-risk MCP annotation forces approval in auto mode even without explicit approval_tools entry.
    assert auto_gov.decide(
        "mcp__github__force_push", rule, canonical_name="mcp:github.force_push", high_risk=True
    ) == Decision.approval

    # ask mode: read_only MCP allows, non-read-only MCP asks approval.
    ask_gov = Governance(GovernanceConfig(mode="ask"))
    assert ask_gov.decide(
        "mcp__github__list_issues", rule, canonical_name="mcp:github.list_issues", read_only=True
    ) == Decision.allow
    assert ask_gov.decide(
        "mcp__github__comment_pr", rule, canonical_name="mcp:github.comment_pr", read_only=False
    ) == Decision.approval

    # full_auto mode: allowed tools bypass approval, but denied_tools STILL denied!
    full_gov = Governance(GovernanceConfig(mode="full_auto"))
    assert full_gov.decide(
        "mcp__github__create_issue", rule, canonical_name="mcp:github.create_issue"
    ) == Decision.allow
    assert full_gov.decide(
        "mcp__github__delete_repo", rule, canonical_name="mcp:github.delete_repo"
    ) == Decision.deny

    # Wire name sanitizer always conforms to OpenAI/DeepSeek tool name grammar.
    long_wire = sanitize_wire_name("mcp", "my.company-server", "very.long.dotted/tool.name." + "x" * 60)
    assert re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", long_wire)
