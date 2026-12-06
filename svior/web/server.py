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
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path

from .. import __version__

from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from ..types import to_json

_REDACT_HINTS = ("authorization", "api_key", "bearer", "token=")


def _collect_secrets(config) -> list[str]:
    from ..runtime.mcp_client import is_sensitive_key
    secrets = []
    for section in ("llm", "embedding", "executor"):
        value = getattr(config, section, None)
        if value is not None and getattr(value, "api_key", None):
            secrets.append(value.api_key)
    if getattr(config, "feishu", None) and config.feishu.resolve_secret():
        secrets.append(config.feishu.resolve_secret())
    if getattr(config, "nodes", None) and config.nodes.resolve_token():
        secrets.append(config.nodes.resolve_token())
    mcp_cfg = getattr(config, "mcp", None)
    if mcp_cfg is not None:
        for srv in getattr(mcp_cfg, "servers", []) or []:
            if getattr(srv, "auth_token", None):
                secrets.append(srv.auth_token)
            for h_key, h_val in (getattr(srv, "headers", None) or {}).items():
                if h_val and is_sensitive_key(h_key):
                    secrets.append(h_val)
            for e_val in (getattr(srv, "env", None) or {}).values():
                if e_val and len(e_val) >= 6 and not e_val.startswith("${"):
                    secrets.append(e_val)
    if getattr(config, "llm", None):
        secrets.append(config.llm.resolve_key())
    secrets.append(os.environ.get("SVIOR_EMBED_API_KEY", "").strip())
    return [s for s in secrets if s]


def _hide(text: str, secrets: list[str]) -> str:
    for secret in secrets:
        text = text.replace(secret, "[已隐藏]")
    return text


def _redact(text: str, secrets: list[str]) -> str:
    text = _hide(text, secrets)
    lowered = text.lower()
    if any(word in lowered for word in _REDACT_HINTS):
        return "操作失败，请检查连接与配置。"
    return text[:400] or "操作失败"


def _wire_body(data, secrets: list[str]) -> str:
    def visit(value):
        if isinstance(value, str):
            return _hide(value, secrets)
        if isinstance(value, list):
            return [visit(item) for item in value]
        if isinstance(value, dict):
            return {key: visit(item) for key, item in value.items()}
        return value

    return to_json(visit(json.loads(to_json(data))))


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
    web.add_middleware(GZipMiddleware, minimum_size=1024)

    @web.middleware("http")
    async def static_cache_headers(request: Request, call_next):
        response = await call_next(request)
        path = request.url.path
        if response.status_code == 200 and "cache-control" not in response.headers:
            if path.startswith("/assets/"):
                response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            elif path in {"/", "/index.html"}:
                response.headers["Cache-Control"] = "no-cache"
        return response

    initial_secrets = set(_collect_secrets(app.config))

    def current_secrets() -> list[str]:
        return sorted(initial_secrets.union(_collect_secrets(app.config),
                       getattr(app, "settings_secrets", ())), key=len, reverse=True)

    def redact(text: str) -> str:
        return _redact(text, current_secrets())

    def wire(data, *, headers=None) -> Response:
        return Response(content=_wire_body(data, current_secrets()), media_type="application/json", headers=headers)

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
            except (ValueError, PermissionError, LookupError) as exc:
                status = 403 if isinstance(exc, PermissionError) else 404 if isinstance(exc, LookupError) else 400
                raise HTTPException(status_code=status, detail=redact(str(exc))) from None
        return call

    @web.exception_handler(HTTPException)
    async def on_http_error(request, exc: HTTPException):
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})

    @web.exception_handler(Exception)
    async def on_error(request, exc: Exception):
        return JSONResponse(status_code=500, content={"detail": redact(str(exc))})

    @web.get("/api/snapshot")
    async def snapshot():
        return wire(await app.snapshot())

    @web.get("/api/config")
    async def config():
        # Same contract as the former bridge `ready` signal: secrets replaced
        # by *_configured booleans before leaving the runtime.
        saved, revision, pending = (app.settings_view() if hasattr(app, "settings_view") else (app.config, 0, []))
        public = dataclasses.asdict(saved)
        for section in ("llm", "feishu", "nodes", "embedding", "executor"):
            values = public.get(section, {})
            for key in ("api_key", "token", "app_secret"):
                secret = values.pop(key, None)
                if secret is not None:
                    values[f"{key}_configured"] = bool(secret)
        public["llm"]["api_key_configured"] = bool(saved.llm.resolve_key())
        if "feishu" in public:
            public["feishu"]["app_secret_configured"] = bool(saved.feishu.resolve_secret())
        if "nodes" in public:
            public["nodes"]["token_configured"] = bool(saved.nodes.resolve_token())
        if "mcp" in public and isinstance(public["mcp"].get("servers"), list):
            from ..runtime.mcp_client import is_sensitive_key
            sanitized_servers = []
            for srv in public["mcp"]["servers"]:
                entry = dict(srv)
                raw_token = entry.pop("auth_token", "")
                entry["auth_token_configured"] = bool(raw_token)
                raw_headers = entry.get("headers") or {}
                safe_headers = {}
                configured_headers = []
                for h_key, h_val in raw_headers.items():
                    if is_sensitive_key(h_key):
                        if h_val:
                            configured_headers.append(h_key)
                        safe_headers[h_key] = ""
                    else:
                        safe_headers[h_key] = h_val
                entry["headers"] = safe_headers
                entry["configured_headers"] = configured_headers
                raw_env = entry.get("env") or {}
                entry["configured_env"] = [k for k, v in raw_env.items() if v]
                entry["env"] = {k: "" for k in raw_env}
                sanitized_servers.append(entry)
            public["mcp"]["servers"] = sanitized_servers
        public["_revision"] = revision
        public["_effective"] = {"restart_required": pending}
        return wire(public, headers={"Cache-Control": "no-store"})

    async def object_body(request: Request) -> dict:
        try:
            body = await request.json()
        except ValueError:
            raise HTTPException(status_code=400, detail="需要有效的 JSON 对象") from None
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="需要有效的 JSON 对象")
        return body

    def string_field(body: dict, key: str, default: str = "", maximum: int = 24000) -> str:
        value = body.get(key, default)
        if not isinstance(value, str) or len(value) > maximum:
            raise HTTPException(status_code=400, detail=f"{key} 需要不超过 {maximum} 字符的文本")
        return value

    @web.get("/api/sessions")
    async def sessions(cursor: str = Query("", max_length=200), limit: int = Query(30, ge=1, le=100)):
        return wire(await facade("list_sessions")(cursor=cursor, limit=limit))

    @web.post("/api/sessions")
    async def create_session():
        return wire(await facade("create_session")())

    @web.get("/api/sessions/{session_id}")
    async def get_session(session_id: str):
        return wire(await facade("get_session")(session_id=session_id))

    @web.patch("/api/sessions/{session_id}")
    async def rename_session(session_id: str, request: Request):
        body = await object_body(request)
        return wire(await facade("rename_session")(
            session_id=session_id, title=string_field(body, "title", maximum=120)))

    @web.get("/api/sessions/{session_id}/messages")
    async def session_messages(session_id: str, before: int = Query(0, ge=0),
                               limit: int = Query(50, ge=1, le=100)):
        return wire(await facade("session_messages")(
            session_id=session_id, before=before, limit=limit))

    @web.get("/api/sessions/{session_id}/requests")
    async def session_requests(session_id: str):
        return wire(await facade("session_requests")(session_id=session_id))

    @web.get("/api/sessions/{session_id}/context-debug")
    async def session_context_debug(session_id: str):
        return wire(await facade("session_context_debug")(session_id=session_id))

    @web.get("/api/sessions/{session_id}/tasks")
    async def session_tasks(session_id: str, cursor: str = Query("", max_length=200),
                            limit: int = Query(30, ge=1, le=100)):
        return wire(await facade("session_tasks")(
            session_id=session_id, cursor=cursor, limit=limit))

    @web.get("/api/tasks")
    async def all_tasks(cursor: str = Query("", max_length=200), limit: int = Query(30, ge=1, le=100)):
        return wire(await facade("all_tasks")(cursor=cursor, limit=limit))

    @web.post("/api/tasks")
    async def create_task(request: Request):
        body = await object_body(request)
        string_field(body, "goal")
        string_field(body, "title", maximum=120)
        acceptance = body.get("acceptance") or []
        if (not isinstance(acceptance, list) or len(acceptance) > 100
                or any(not isinstance(item, str) or len(item) > 4000 for item in acceptance)):
            raise HTTPException(status_code=400, detail="验收标准需要有界的文本列表")
        kwargs = {"goal": body.get("goal", ""),
                  "title": body.get("title", ""),
                  "acceptance": body.get("acceptance") or []}
        if body.get("dedupe_key"):
            kwargs["dedupe_key"] = string_field(body, "dedupe_key", maximum=128)
        if "session_id" in body:
            kwargs["session_id"] = string_field(body, "session_id", maximum=100)
        return wire(await facade("create_task")(**kwargs))

    @web.get("/api/tasks/{task_id}")
    async def task_details(task_id: str):
        return wire(await app.task_details(task_id))

    @web.post("/api/tasks/{task_id}/cancel")
    async def cancel_task(task_id: str):
        return {"ok": await app.cancel_task(task_id)}

    @web.post("/api/tasks/{task_id}/takeover")
    async def takeover_task(task_id: str):
        return {"ok": await app.takeover_task(task_id)}

    @web.post("/api/chat")
    async def chat(request: Request):
        body = await object_body(request)
        kwargs = {"text": string_field(body, "text")}
        if "session_id" in body:
            kwargs["session_id"] = string_field(body, "session_id", maximum=100)
        if "client_request_id" in body:
            kwargs["client_request_id"] = string_field(body, "client_request_id", maximum=128)
        result = await facade("chat")(**kwargs)
        return wire(result if result is not None else {"ok": True})

    @web.post("/api/memories")
    async def add_memory(request: Request):
        body = await request.json()
        return wire(await facade("add_memory")(
            content=body.get("content", ""), layer=body.get("layer", "preference")))

    @web.delete("/api/memories/{memory_id}")
    async def revoke_memory(memory_id: str):
        return {"ok": await app.revoke_memory(memory_id)}

    @web.post("/api/identity/bindings")
    async def bind_identity(request: Request):
        body = await request.json()
        return await facade("bind_identity")(channel=body.get("channel", "feishu"),
            external_id=body.get("external_id", ""), principal=body.get("principal", "owner"))

    @web.delete("/api/identity/bindings/{channel}/{external_id}")
    async def unbind_identity(channel: str, external_id: str):
        return await app.unbind_identity(channel, external_id)

    @web.post("/api/settings")
    async def save_settings(request: Request):
        body = await object_body(request)
        return wire(await facade("save_settings")(patch=body))

    @web.get("/api/soul")
    async def get_soul():
        return wire(await facade("get_soul")(), headers={"Cache-Control": "no-store"})

    @web.put("/api/soul")
    async def save_soul(request: Request):
        body = await object_body(request)
        content = string_field(body, "content", maximum=8000)
        return wire(await facade("save_soul")(content=content))

    @web.post("/api/mcp/reload")
    async def reload_mcp():
        return wire(await facade("reload_mcp")())

    @web.delete("/api/nodes/{node_id}")
    async def forget_node(node_id: str):
        return {"ok": await facade("forget_node")(node_id=node_id)}

    @web.post("/api/nodes/pair")
    async def generate_node_pairing(request: Request):
        body = {}
        try:
            parsed = await request.json()
            if isinstance(parsed, dict):
                body = parsed
        except ValueError:
            pass
        host_hint = string_field(body, "host_hint", maximum=256) if "host_hint" in body else ""
        # Intentionally returns the newly minted pairing token/code once to the
        # caller; GET /api/config continues to expose only token_configured.
        result = await facade("generate_node_pairing")(host_hint=host_hint)
        return JSONResponse(content=result, headers={"Cache-Control": "no-store"})

    @web.websocket("/api/nodes/ws")
    async def nodes_ws(ws: WebSocket):
        if not hasattr(app, "nodes"):
            await ws.close(code=1011, reason="Node registry unavailable")
            return
        await app.nodes.handle_websocket(ws)

    @web.post("/api/approvals/{request_id}/resolve")
    async def resolve_approval(request_id: str, request: Request):
        body = await object_body(request)
        if type(body.get("allow")) is not bool:
            raise HTTPException(status_code=400, detail="审批决定必须是布尔值")
        if "session_id" in body:
            session = string_field(body, "session_id", maximum=100)
            return {"ok": await app.resolve_approval(request_id, body["allow"], web_session=session)}
        # The loopback-only global task page can resolve all sources.
        return {"ok": await app.resolve_approval(request_id, body["allow"])}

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
                await ws.send_text(_wire_body(event, current_secrets()))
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
                            timeout_graceful_shutdown=5, timeout_keep_alive=30,
                            proxy_headers=True, forwarded_allow_ips="127.0.0.1")
    # Await directly: a bind failure raises SystemExit in this coroutine,
    # after lifespan shutdown, rather than escaping from a detached task.
    await uvicorn.Server(config).serve()
