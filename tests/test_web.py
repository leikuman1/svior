"""Web API tests over the real FastAPI surface with an injected fake facade.
No model, network or browser required. Credential redaction, error mapping,
bounded queues and the WS event stream are the contracts under test.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient

from svior.bus import EventBus
from svior.config import SviorConfig
from svior.types import Event, EventKind
from svior.web import create_server


class FakeApp:
    """Same facade shape as SviorApp; records calls and returns canned data."""

    def __init__(self):
        self.config = SviorConfig()
        self.config.llm.api_key = "private-existing-key"
        self.config.embedding.api_key = "private-embedding-key"
        self.config.planner.api_key = "private-planner-key"
        self.config.napcat.token = "private-napcat-token"
        self.running = True
        self.calls: list[tuple] = []
        self.tasks: list[dict] = []
        self.memories: list[dict] = []
        self.messages: list[dict] = []
        self.bindings: list[dict] = []
        self.proposals: list[dict] = []
        self.bus = EventBus()

    async def start(self):
        self.running = True

    async def stop(self):
        self.running = False

    async def snapshot(self):
        return {
            "status": {"running": self.running, "components": {}, "tasks_active": 1, "token_total": 5},
            "identity": {"id": "persistent-test-agent", "name": "svior", "owner_id": "owner",
                         "bindings": list(self.bindings)},
            "context": {"history_turns": 4, "preferences": [{"content": "中文", "meta": {"source": "local"}}]},
            "embedding": {"state": "ready", "model": "test-embed"},
            "exploration": {"enabled": False, "proposals": list(self.proposals), "budget": {}},
            "agents": {"reviewer": {"model": "check-model", "max_turns": 8}},
            "tasks": list(self.tasks), "events": [
                {"id": i, "ts": i, "kind": "log", "payload": {"text": "private-existing-key"}}
                for i in range(300)],
            "approvals": [], "memories": list(self.memories),
            "messages": list(self.messages), "napcat_status": "disabled",
        }

    async def create_task(self, goal, title="", acceptance=None):
        if not goal.strip():
            raise ValueError("请填写目标")
        self.calls.append(("create_task", goal, title, acceptance))
        task = {"id": "task-test", "goal": goal, "title": title,
                "acceptance": acceptance or [], "state": "queued"}
        self.tasks.append(task)
        return task

    async def task_details(self, task_id):
        self.calls.append(("task_details", task_id))
        return {"phase": "reviewer", "status": "running", "stages": [
            {"role": "planner", "status": "completed", "result": "规划证据 private-embedding-key"}],
            "task": {"id": task_id}}

    async def cancel_task(self, task_id):
        return True

    async def takeover_task(self, task_id):
        return False

    async def chat(self, text):
        if not text.strip():
            raise ValueError("消息不能为空")
        if len(text) > 24000:
            raise ValueError("消息最长 24000 字符")
        self.calls.append(("chat", text))
        self.messages.append({"ts": 1, "direction": "in", "text": text})

    async def add_memory(self, content, layer="preference"):
        self.calls.append(("add_memory", content, layer))
        memory = {"id": "mem-test", "content": content, "layer": layer}
        self.memories.append(memory)
        return dict(memory)

    async def revoke_memory(self, memory_id):
        self.calls.append(("revoke_memory", memory_id))
        self.memories.clear()
        return True

    async def bind_identity(self, channel, external_id, principal="owner"):
        self.calls.append(("bind_identity", channel, external_id, principal))
        self.bindings.append({"channel": channel, "external_id": external_id, "principal": principal})
        return {"bound": True}

    async def unbind_identity(self, channel, external_id):
        self.calls.append(("unbind_identity", channel, external_id))
        self.bindings.clear()
        return True

    async def propose_exploration(self):
        self.calls.append(("propose_exploration",))
        self.proposals.append({"id": "explore-test", "status": "pending",
                               "proposal": {"question": "如何改善本地检索？"}})
        return dict(self.proposals[0])

    async def approve_exploration(self, proposal_id):
        self.calls.append(("approve_exploration", proposal_id))
        self.proposals[0]["status"] = "running"
        return {"ok": True}

    async def reject_exploration(self, proposal_id):
        self.calls.append(("reject_exploration", proposal_id))
        self.proposals[0]["status"] = "rejected"
        return {"ok": True}

    async def resolve_approval(self, request_id, allow):
        self.calls.append(("resolve_approval", request_id, allow))
        return True

    async def save_settings(self, patch):
        self.calls.append(("save_settings", patch))
        return {"ok": True, "message": "设置已保存，重启 svior 后生效。", "restart_required": True}


@pytest.fixture
def client():
    fake = FakeApp()
    web = create_server(fake)
    transport = ASGITransport(app=web)
    return fake, web, AsyncClient(transport=transport, base_url="http://test")


async def test_snapshot_and_config_redact_all_credentials(client):
    fake, web, http = client
    async with http:
        r = await http.get("/api/snapshot")
        assert r.status_code == 200
        body = r.text
        for secret in ("private-existing-key", "private-embedding-key",
                       "private-planner-key", "private-napcat-token"):
            assert secret not in body
        assert body.count("[已隐藏]") >= 1
        r = await http.get("/api/config")
        config = r.json()
        assert config["_revision"] == 0
        assert config["_effective"]["restart_required"] == []
        assert "api_key" not in config["llm"] and "token" not in config["napcat"]
        assert config["llm"]["api_key_configured"] and config["napcat"]["token_configured"]
        assert config["embedding"]["api_key_configured"] and config["planner"]["api_key_configured"]


async def test_task_creation_chat_and_validation_errors(client):
    fake, web, http = client
    async with http:
        r = await http.post("/api/tasks", json={"goal": "   "})
        assert r.status_code == 400 and "请填写目标" in r.json()["detail"]
        r = await http.post("/api/tasks", json={"goal": "整理交付说明", "title": "交付",
                                                "acceptance": ["包含验证结果", "列出未完成项"]})
        assert r.status_code == 200 and r.json()["id"] == "task-test"
        assert fake.calls[0] == ("create_task", "整理交付说明", "交付",
                                 ["包含验证结果", "列出未完成项"])
        r = await http.post("/api/chat", json={"text": "你好"})
        assert r.json() == {"ok": True}
        r = await http.post("/api/chat", json={"text": ""})
        assert r.status_code == 400
        r = await http.post("/api/chat", json={"text": "x" * 24001})
        assert r.status_code == 400 and "24000" in r.json()["detail"]
        r = await http.get("/api/tasks/task-test")
        assert r.json()["phase"] == "reviewer"
        assert "private-embedding-key" not in r.text


async def test_memory_add_revoke_and_settings_restart(client):
    fake, web, http = client
    async with http:
        r = await http.post("/api/memories", json={"content": "偏好中文回复"})
        assert r.json()["id"] == "mem-test"
        r = await http.post("/api/settings", content="not-json")
        assert r.status_code == 400
        r = await http.post("/api/settings", json=[])
        assert r.status_code == 400
        r = await http.post("/api/settings", json={"llm": {"api_key": "new-typed-secret"}})
        assert r.json()["restart_required"] is True
        assert fake.calls[-1][1]["llm"]["api_key"] == "new-typed-secret"
        r = await http.delete("/api/memories/mem-test")
        assert r.json() == {"ok": True} and fake.memories == []


async def test_identity_binding_lifecycle(client):
    fake, web, http = client
    async with http:
        r = await http.post("/api/identity/bindings",
                            json={"channel": "qq", "external_id": "123456789", "principal": "owner"})
        assert r.status_code == 200
        assert fake.calls[-1] == ("bind_identity", "qq", "123456789", "owner")
        r = await http.delete("/api/identity/bindings/qq/123456789")
        assert r.status_code == 200 and fake.bindings == []


async def test_exploration_propose_approve_reject(client):
    fake, web, http = client
    async with http:
        r = await http.post("/api/exploration/propose")
        assert r.json()["id"] == "explore-test"
        r = await http.post("/api/exploration/explore-test/approve")
        assert r.json() == {"ok": True} and fake.proposals[0]["status"] == "running"
        r = await http.post("/api/exploration/explore-test/reject")
        assert fake.proposals[0]["status"] == "rejected"


async def test_proposal_failure_maps_to_redacted_400(client):
    fake, web, http = client
    async def denied():
        return {"ok": False, "error": "探索预算不足 private-embedding-key"}
    fake.propose_exploration = denied
    async with http:
        r = await http.post("/api/exploration/propose")
        assert r.status_code == 400
        assert "探索预算不足" in r.json()["detail"]
        assert "private-embedding-key" not in r.text


async def test_approval_resolution(client):
    fake, web, http = client
    async with http:
        invalid = await http.post("/api/approvals/approval-test/resolve", json={"allow": "false"})
        assert invalid.status_code == 400
        assert not fake.calls
        r = await http.post("/api/approvals/approval-test/resolve", json={"allow": True})
        assert r.json() == {"ok": True}
        assert fake.calls[-1] == ("resolve_approval", "approval-test", True)


async def test_permission_error_maps_to_403(client):
    fake, web, http = client
    async def denied(**kwargs):
        raise PermissionError("当前策略禁止创建任务 private-existing-key")
    fake.create_task = denied
    async with http:
        r = await http.post("/api/tasks", json={"goal": "x"})
        assert r.status_code == 403
        assert "禁止创建任务" in r.json()["detail"]
        assert "private-existing-key" not in r.text


async def test_ws_events_stream_and_unsubscribe(client):
    fake, web, http = client
    with TestClient(web) as sync:
        with sync.websocket_connect("/api/events") as ws:
            event = Event(EventKind.lifecycle, {"hello": "svior", "text": "private-existing-key"})
            sync.portal.call(fake.bus.publish, event)
            received = json.loads(ws.receive_text())
            assert received["kind"] == "lifecycle"
            assert received["payload"]["hello"] == "svior"
            assert received["payload"]["text"] == "[已隐藏]"
        # The unsubscribe ran on disconnect: a later publish fans out to nobody.
        assert len(fake.bus._subs) == 0


def test_static_fallback_without_frontend(tmp_path):
    fake = FakeApp()
    web = create_server(fake, static_dir=tmp_path / "missing")
    with TestClient(web) as sync:
        r = sync.get("/")
        assert r.status_code == 200 and "前端尚未构建" in r.json()["detail"]
    # A built static directory is served as the SPA root.
    (tmp_path / "index.html").write_text("<html><body>svior</body></html>", "utf-8")
    web = create_server(fake, static_dir=tmp_path)
    with TestClient(web) as sync:
        r = sync.get("/")
        assert "svior" in r.text
