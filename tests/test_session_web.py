"""Session HTTP contracts: forwarding, bounds and redaction across all new routes."""
from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from svior.config import SviorConfig
from svior.web.server import create_server


class SessionFacade:
    def __init__(self):
        self.config = SviorConfig()
        self.config.llm.api_key = "session-test-private-key"
        self.calls = []

    async def list_sessions(self, **kwargs):
        self.calls.append(("list", kwargs))
        return {"items": [{"id": "a", "title": self.config.llm.api_key}], "next_cursor": ""}

    async def create_session(self):
        return {"id": "a", "title": "新对话"}

    async def get_session(self, session_id):
        if session_id == "missing":
            raise LookupError("会话不存在")
        return {"id": session_id, "title": "可恢复标题"}

    async def rename_session(self, **kwargs):
        if kwargs["session_id"] == "missing":
            raise LookupError("会话不存在")
        self.calls.append(("rename", kwargs))
        return {"id": kwargs["session_id"], "title": kwargs["title"]}

    async def session_messages(self, **kwargs):
        self.calls.append(("messages", kwargs))
        return {"items": [{"id": 10, "text": "完整正文"}], "next_cursor": 10}

    async def session_requests(self, **kwargs):
        self.calls.append(("requests", kwargs))
        return {"items": [{"request_id": "r", "state": "running"}]}

    async def session_tasks(self, **kwargs):
        self.calls.append(("tasks", kwargs))
        return {"items": [], "next_cursor": ""}

    async def all_tasks(self, **kwargs):
        self.calls.append(("all", kwargs))
        return {"items": [], "next_cursor": ""}

    async def chat(self, **kwargs):
        self.calls.append(("chat", kwargs))
        return {"ok": True, "message_id": 10, "request_id": "r", "state": "queued", "duplicate": False}

    async def create_task(self, **kwargs):
        self.calls.append(("create_task", kwargs))
        return {"id": "t", "web_session_id": kwargs["session_id"]}


@pytest.fixture
async def session_http():
    app = SessionFacade()
    async with AsyncClient(transport=ASGITransport(app=create_server(app)), base_url="http://test") as client:
        yield app, client


async def test_session_routes_forward_and_redact(session_http):
    app, client = session_http
    response = await client.get("/api/sessions?limit=12&cursor=abc")
    assert response.status_code == 200
    assert app.config.llm.api_key not in response.text
    assert app.calls[-1] == ("list", {"limit": 12, "cursor": "abc"})
    assert (await client.post("/api/sessions")).json()["id"] == "a"
    assert (await client.get("/api/sessions/a")).json()["title"] == "可恢复标题"
    assert (await client.get("/api/sessions/missing")).status_code == 404
    assert (await client.patch("/api/sessions/a", json={"title": "标题"})).json()["title"] == "标题"
    assert (await client.patch("/api/sessions/missing", json={"title": "标题"})).status_code == 404
    result = await client.get("/api/sessions/a/messages?before=50&limit=20")
    assert result.json()["items"][0]["id"] == 10
    assert app.calls[-1] == ("messages", {"session_id": "a", "before": 50, "limit": 20})
    assert (await client.get("/api/sessions/a/requests")).json()["items"][0]["state"] == "running"
    await client.get("/api/sessions/a/tasks?cursor=x&limit=2")
    assert app.calls[-1] == ("tasks", {"session_id": "a", "cursor": "x", "limit": 2})
    await client.get("/api/tasks?limit=40")
    assert app.calls[-1] == ("all", {"cursor": "", "limit": 40})
    result = await client.post("/api/chat", json={"session_id": "a", "text": "hello", "client_request_id": "retry-1"})
    assert result.json()["request_id"] == "r"
    assert app.calls[-1] == ("chat", {"session_id": "a", "text": "hello", "client_request_id": "retry-1"})
    result = await client.post("/api/tasks", json={"session_id": "a", "goal": "goal", "dedupe_key": "task-1"})
    assert result.json()["web_session_id"] == "a"
    assert app.calls[-1][1]["dedupe_key"] == "task-1"


@pytest.mark.parametrize("path", [
    "/api/sessions?limit=0", "/api/sessions?limit=101",
    "/api/sessions/a/messages?before=-1", "/api/sessions/a/messages?limit=101",
    "/api/sessions/a/tasks?limit=101", "/api/tasks?limit=0",
])
async def test_invalid_page_bounds(session_http, path):
    _, client = session_http
    assert (await client.get(path)).status_code == 422


@pytest.mark.parametrize("payload", [[], None, {"text": []}, {"text": "x", "session_id": []},
                                      {"text": "x", "client_request_id": "x" * 201}])
async def test_chat_rejects_non_text_and_non_objects(session_http, payload):
    _, client = session_http
    assert (await client.post("/api/chat", json=payload)).status_code == 400


async def test_invalid_task_and_title_types(session_http):
    _, client = session_http
    for body in ({"goal": []}, {"goal": "x", "acceptance": "wrong"},
                 {"goal": "x", "acceptance": [[]]}, {"goal": "x", "title": "a" * 121}):
        assert (await client.post("/api/tasks", json=body)).status_code == 400
    assert (await client.patch("/api/sessions/a", json={"title": {}})).status_code == 400
    assert (await client.post("/api/chat", content="not-json")).status_code == 400


async def test_real_app_session_http_roundtrip(tmp_path, monkeypatch):
    from svior.app import SviorApp
    import asyncio

    for name in ("SVIOR_API_KEY", "ZHIPU_API_KEY", "OPENAI_API_KEY", "SVIOR_EMBED_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    config = SviorConfig(data_dir=str(tmp_path / "state"))
    config.embedding.enabled = False
    config_path = tmp_path / "settings.json"
    config.save(config_path)
    app = SviorApp(str(config_path))
    await app.start()
    try:
        async with AsyncClient(transport=ASGITransport(app=create_server(app)), base_url="http://test") as client:
            sid = (await client.post("/api/sessions")).json()["id"]
            assert (await client.patch(f"/api/sessions/{sid}", json={"title": "HTTP 会话"})).status_code == 200
            assert (await client.get(f"/api/sessions/{sid}")).json()["title"] == "HTTP 会话"
            accepted = (await client.post("/api/chat", json={"session_id": sid, "text": "无密钥失败可恢复", "client_request_id": "http-real-1"})).json()
            assert accepted["ok"] and accepted["message_id"]
            async with asyncio.timeout(10):
                while True:
                    items = (await client.get(f"/api/sessions/{sid}/requests")).json()["items"]
                    if items and items[0]["state"] == "failed":
                        break
                    await asyncio.sleep(.01)
            duplicate = (await client.post("/api/chat", json={"session_id": sid, "text": "无密钥失败可恢复", "client_request_id": "http-real-1"})).json()
            assert duplicate["duplicate"] and duplicate["message_id"] == accepted["message_id"]
            page = (await client.get(f"/api/sessions/{sid}/messages")).json()
            assert len([m for m in page["items"] if m["direction"] == "in"]) == 1
            assert (await client.get("/api/sessions/nonexistent/messages")).status_code == 404
            assert not (await client.get("/api/sessions/legacy/messages")).json()["items"]
            # Pre-session task creation allowed an empty local origin. Retrying
            # its old key must retain the original task rather than reject it.
            from svior.types import Task, TaskState
            old = Task(goal="legacy task", state=TaskState.accepted, session_id="local", dedupe_key="old-task-key")
            await app.storage.upsert_task(old)
            retried = await client.post("/api/tasks", json={"goal": "retry", "dedupe_key": "old-task-key"})
            assert retried.status_code == 200 and retried.json()["id"] == old.id
    finally:
        await app.stop()
