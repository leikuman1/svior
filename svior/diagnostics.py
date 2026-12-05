"""Offline release verification through the actual application and frameworks."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import tempfile


async def framework_smoke() -> int:
    # This explicit diagnostic never inherits real provider or tracing credentials.
    for name in list(os.environ):
        if name.upper().endswith(("API_KEY", "API_TOKEN")):
            os.environ.pop(name, None)
    os.environ["LANGSMITH_TRACING"] = "false"
    os.environ["LANGCHAIN_TRACING_V2"] = "false"
    import httpx
    from .app import SviorApp
    from .config import SviorConfig
    from .types import TaskState

    calls = []

    async def provider(request):
        payload = json.loads(request.content)
        calls.append(payload)
        messages = payload["messages"]
        if any(m["role"] == "tool" for m in messages):
            message = {"role": "assistant", "content": "Created evidence.txt"}
        else:
            message = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "diagnostic-write",
                        "type": "function",
                        "function": {
                            "name": "write",
                            "arguments": json.dumps(
                                {"path": "evidence.txt", "content": "framework execution verified"}
                            ),
                        },
                    }
                ],
            }
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-diagnostic",
                "object": "chat.completion",
                "created": 1,
                "model": payload["model"],
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "tool_calls" if message.get("tool_calls") else "stop",
                        "message": message,
                    }
                ],
                "usage": {"prompt_tokens": 100, "completion_tokens": 30, "total_tokens": 130},
            },
        )

    with tempfile.TemporaryDirectory(prefix="svior-framework-smoke-") as temporary:
        root = Path(temporary)
        cfg = SviorConfig(data_dir=str(root / "data"))
        cfg.embedding.enabled = False
        cfg.llm.base_url = "http://127.0.0.1:9/v1"
        cfg.llm.api_key = "offline-diagnostic"
        cfg.llm.fallback_models = []
        cfg.llm.max_context_chars = 100000
        config_path = root / "svior.json"
        cfg.save(config_path)
        app = SviorApp(str(config_path))
        try:
            await app.start()
            for client in app.engine.clients.values():
                await client.client.aclose()
                client.client = httpx.AsyncClient(transport=httpx.MockTransport(provider))
            task = await app.create_task(
                "Write evidence.txt with framework execution verified",
                acceptance=["evidence.txt contains framework execution verified"],
            )
            async with asyncio.timeout(30):
                while not await app.storage.kv_get(f"task-delivered:{task['id']}"):
                    await asyncio.sleep(0.02)
            result = await app.storage.get_task(task["id"])
            details = await app.task_details(task["id"])
            evidence = Path(result.workspace) / "evidence.txt"
            if result.state != TaskState.accepted:
                raise RuntimeError("offline task was not accepted: " + str(result.result.get("error", "")))
            if evidence.read_text("utf-8") != "framework execution verified":
                raise RuntimeError("offline artifact content did not match")
            if len(calls) < 2 or not details.get("stages"):
                raise RuntimeError("offline execution progression was incomplete")
            print(
                json.dumps(
                    {
                        "ok": True,
                        "framework_task": "accepted",
                        "provider": "httpx.MockTransport",
                        "model_calls": len(calls),
                        "artifact_verified": True,
                        "stages": len(details["stages"]),
                        "delivery_receipt": True,
                    }
                )
            )
            return 0
        finally:
            await app.stop()
