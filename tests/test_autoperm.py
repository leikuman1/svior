"""Auto only handles exact read-only queries without invoking a subprocess."""
from types import SimpleNamespace

import pytest
from langchain_core.messages import ToolMessage

from svior.autoperm import safe_query
from svior.config import GovernanceConfig, PolicyRule
from svior.governance import Governance
from svior.runtime.approvals import ApprovalManager
from svior.runtime.middleware import RuntimeMiddleware
from svior.runtime.tools import ToolRunner


@pytest.mark.parametrize("command", ["pytest -q", "python project.py", "ls ..", "dir /s", "pwd\n", " ls"])
def test_only_exact_queries(command):
    assert safe_query("bash", {"command": command}) is None
    assert safe_query("bash", {"command": "ls", "timeout": 1}) is None
    assert safe_query("write", {"command": "ls"}) is None


async def test_auto_is_local_bounded_and_audited(tmp_path):
    (tmp_path / "report.txt").write_text("sample", encoding="utf-8")
    (tmp_path / "nested").mkdir()
    (tmp_path / "nested" / "inside.txt").touch()
    governance = Governance(GovernanceConfig(mode="ask", auto_mode=False))
    approvals = ApprovalManager()
    events = []

    async def emit(kind, data):
        events.append((kind, data))
        if kind == "approval_requested":
            approvals.resolve(data["id"], False)

    def guard(local=True, rule=None, session="local:web:test"):
        return RuntimeMiddleware(client=None, model="", usage={}, token_limit=1, turns=1,
            budget=8000, allowed={"glob", "bash"}, rule=rule or PolicyRule(), runner=ToolRunner(tmp_path),
            approvals=approvals, governance=governance, session_id=session, task_id=None, run_id="run",
            emit=emit, redact=lambda value: value, auto_local=local, rules_revision=governance.rules_revision)

    async def invoke(middleware, command="ls"):
        async def handler(_):
            pytest.fail("A subprocess must never run in this test")

        result = await middleware.awrap_tool_call(SimpleNamespace(tool_call={
            "name": "bash", "args": {"command": command}, "id": "call"}), handler)
        assert isinstance(result, ToolMessage)
        return result

    assert (await invoke(guard())).status == "error"
    governance.config.mode = "auto"
    governance.config.auto_mode = True
    governance.config.auto_policy.max_auto_per_run = 1
    governance.config.auto_policy.max_auto_per_minute = 2
    local = guard()
    listing = (await invoke(local)).content
    assert "report.txt" in listing and "nested" in listing and "inside.txt" not in listing
    assert (await invoke(guard(rule=PolicyRule(denied_tools=["glob"])))).status == "error"
    assert (await invoke(local)).status == "error"
    assert (await invoke(guard(), "pytest -q")).status == "error"
    assert (await invoke(guard(session="qq:u:42"))).status == "error"
    assert (await invoke(guard(rule=PolicyRule(denied_tools=["bash"])))).status == "error"
    switched = guard()
    assert (await invoke(switched, "pwd")).status == "success"
    assert (await invoke(guard())).status == "error"
    governance.config.auto_mode = False
    assert (await invoke(switched)).status == "error"
    decisions = [data for kind, data in events if kind == "tool_decision"]
    assert [event["reason"] for event in decisions] == ["workspace_entries", "workspace_path"]
    assert all("args_hash" in event and "command" not in event for event in decisions)
