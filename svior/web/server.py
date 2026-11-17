"""FastAPI surface over the SviorApp facade. No business logic lives here.

- REST endpoints call the same facade methods the former desktop bridge used.
- WebSocket streams bus events through a bounded per-client queue; a slow or
  disconnected browser never stalls the runtime (bus drops oldest, counts).
- Errors and snapshots are credential-redacted: provider keys and tokens never
  appear in a response, only ``*_configured`` booleans.
"""
from __future__ import annotations

import asyncio
import dataclasses
from contextlib import asynccontextmanager
from pathlib import Path

from .. import __version__

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from ..types import to_json

_REDACT_HINTS = ("authorization", "api_key", "bearer", "token=")


def _collect_secrets(config) -> list[str]:
    secrets = []
    for section in ("llm", "embedding", "planner", "executor", "reviewer"):
        value = getattr(config, section, None)
        if value is not None and getattr(value, "api_key", None):
            secrets.append(value.api_key)
    if getattr(config, "napcat", None) and config.napcat.token:
        secrets.append(config.napcat.token)
    return [s for s in secrets if s]


def _redact(text: str, secrets: list[str]) -> str:
    for secret in secrets:
        text = text.replace(secret, "[已隐藏]")
    lowered = text.lower()
    if any(word in lowered for word in _REDACT_HINTS):
        return "操作失败，请检查连接与配置。"
    return text[:400] or "操作失败"


def _json(data, secrets: list[str]) -> Response:
    """Serialize, then redact the whole body: facade payloads can embed
    provider keys through user/model text, so scanning the wire form is the
    reliable place to enforce it (same guarantee the desktop renderer gave)."""
    body = to_json(data)
    for secret in secrets:
        body = body.replace(secret, "[已隐藏]")
    return Response(content=body, media_type="application/json")


def create_server(app, *, static_dir: Path | None = None, manage_lifecycle: bool = False) -> FastAPI:
    @asynccontextmanager
    async def lifespan(web):
        try:
            await app.start()
            yield
        finally:
            app.ready = False
            async with asyncio.timeout(30):
                await app.stop()

    web = FastAPI(title="svior", docs_url=None, redoc_url=None, openapi_url=None,
                  lifespan=lifespan if manage_lifecycle else None)
    secrets = _collect_secrets(app.config)

    @web.get("/health/live")
    async def live():
        return {"status": "alive", "version": __version__}

    @web.get("/health/ready")
    async def ready():
        available = False
        if getattr(app, "ready", False):
            try:
                async with asyncio.timeout(1):
                    available = await app.storage.ping()
            except Exception:
                pass
        available = available and getattr(app, "ready", False)
        return JSONResponse(status_code=200 if available else 503,
                            content={"status": "ready" if available else "not_ready",
                                     "version": __version__})

    def facade(method):
        """Call an app facade method, mapping domain errors to redacted HTTP errors."""
        async def call(*args, **kwargs):
            try:
                return await getattr(app, method)(*args, **kwargs)
            except (ValueError, PermissionError) as exc:
                raise HTTPException(status_code=403 if isinstance(exc, PermissionError) else 400,
                                    detail=_redact(str(exc), secrets)) from None
        return call

    @web.exception_handler(HTTPException)
    async def on_http_error(request, exc: HTTPException):
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})

    @web.exception_handler(Exception)
    async def on_error(request, exc: Exception):
        return JSONResponse(status_code=500, content={"detail": _redact(str(exc), secrets)})

    @web.get("/api/snapshot")
    async def snapshot():
        return _json(await app.snapshot(), secrets)

    @web.get("/api/config")
    async def config():
        # Same contract as the former bridge `ready` signal: secrets replaced
        # by *_configured booleans before leaving the runtime.
        public = dataclasses.asdict(app.config)
        for section in ("llm", "napcat", "embedding", "planner", "executor", "reviewer"):
            values = public.get(section, {})
            for key in ("api_key", "token"):
                secret = values.pop(key, None)
                if secret is not None:
                    values[f"{key}_configured"] = bool(secret)
        return public

    @web.post("/api/tasks")
    async def create_task(request: Request):
        body = await request.json()
        kwargs = {"goal": body.get("goal", ""),
                  "title": body.get("title", ""),
                  "acceptance": body.get("acceptance") or []}
        if body.get("dedupe_key"):
            kwargs["dedupe_key"] = body["dedupe_key"]
        return _json(await facade("create_task")(**kwargs), secrets)

    @web.get("/api/tasks/{task_id}")
    async def task_details(task_id: str):
        return _json(await app.task_details(task_id), secrets)

    @web.post("/api/tasks/{task_id}/cancel")
    async def cancel_task(task_id: str):
        return {"ok": await app.cancel_task(task_id)}

    @web.post("/api/tasks/{task_id}/takeover")
    async def takeover_task(task_id: str):
        return {"ok": await app.takeover_task(task_id)}

    @web.post("/api/chat")
    async def chat(request: Request):
        body = await request.json()
        await facade("chat")(text=body.get("text", ""))
        return {"ok": True}

    @web.post("/api/memories")
    async def add_memory(request: Request):
        body = await request.json()
        return _json(await facade("add_memory")(
            content=body.get("content", ""), layer=body.get("layer", "preference")), secrets)

    @web.delete("/api/memories/{memory_id}")
    async def revoke_memory(memory_id: str):
        return {"ok": await app.revoke_memory(memory_id)}

    @web.post("/api/identity/bindings")
    async def bind_identity(request: Request):
        body = await request.json()
        return await facade("bind_identity")(channel=body.get("channel", "qq"),
            external_id=body.get("external_id", ""), principal=body.get("principal", "owner"))

    @web.delete("/api/identity/bindings/{channel}/{external_id}")
    async def unbind_identity(channel: str, external_id: str):
        return await app.unbind_identity(channel, external_id)

    @web.post("/api/exploration/propose")
    async def propose_exploration():
        result = await app.propose_exploration()
        if isinstance(result, dict) and result.get("ok") is False:
            raise HTTPException(status_code=400, detail=_redact(result.get("error", "提案未生成"), secrets))
        return _json(result, secrets)

    @web.post("/api/exploration/{proposal_id}/approve")
    async def approve_exploration(proposal_id: str):
        return await app.approve_exploration(proposal_id)

    @web.post("/api/exploration/{proposal_id}/reject")
    async def reject_exploration(proposal_id: str):
        return await app.reject_exploration(proposal_id)

    @web.post("/api/settings")
    async def save_settings(request: Request):
        body = await request.json()
        return await facade("save_settings")(patch=body)

    @web.post("/api/approvals/{request_id}/resolve")
    async def resolve_approval(request_id: str, request: Request):
        body = await request.json()
        return {"ok": await app.resolve_approval(request_id, bool(body.get("allow")))}

    @web.websocket("/api/events")
    async def events(ws: WebSocket):
        await ws.accept()
        queue, unsubscribe = app.bus.subscribe_queue()
        try:
            while True:
                event = await queue.get()
                if event is None:
                    await ws.close()
                    return
                await ws.send_text(to_json(event))
        except WebSocketDisconnect:
            pass
        finally:
            unsubscribe()

    # Mounted last: /api routes above win; everything else serves the SPA.
    static = Path(static_dir) if static_dir else Path(__file__).parent / "static"
    if (static / "index.html").is_file():
        web.mount("/", StaticFiles(directory=str(static), html=True), name="static")
    else:
        @web.get("/")
        async def index():
            return JSONResponse({"detail": "前端尚未构建：在 webui/ 运行 npm run build 后重启。"})

    return web


async def serve(app, *, host: str = "127.0.0.1", port: int = 8000) -> None:
    """Let Uvicorn own signals and ASGI lifespan own application cleanup."""
    import uvicorn

    web = create_server(app, manage_lifecycle=True)
    config = uvicorn.Config(web, host=host, port=port, log_level="warning",
                            timeout_graceful_shutdown=5)
    # Await directly: a bind failure raises SystemExit in this coroutine,
    # after lifespan shutdown, rather than escaping from a detached task.
    await uvicorn.Server(config).serve()
