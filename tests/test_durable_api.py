"""The task API forwards an optional stable request key to the app facade."""
import httpx

from svior.web.server import create_server
from test_web import FakeApp


async def test_task_api_forwards_dedupe_key():
    app = FakeApp()
    received = []

    async def create_task(**kwargs):
        received.append(kwargs)
        return {"id": "task-existing", "state": "queued"}

    app.create_task = create_task
    web = create_server(app)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web),
                                base_url="http://test") as client:
        response = await client.post("/api/tasks", json={
            "goal": "one persisted request", "dedupe_key": "request-123"})
    assert response.status_code == 200
    assert received == [{"goal": "one persisted request", "title": "",
                         "acceptance": [], "dedupe_key": "request-123"}]
