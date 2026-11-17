#!/usr/bin/env python3
"""Offline source/venv smoke, with real app processes and a loopback model.

Usage: .venv/bin/python scripts/smoke_linux.py [--python /final/.venv/bin/python]
All configuration, databases, model responses and logs are temporary. No system
packages, systemd services or real model/QQ endpoints are used. Windows exercises
portable checks but explicitly skips Linux signal/crash checks. This is not a
browser interaction test or Debian/systemd deployment acceptance.
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import contextmanager
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import platform
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = "linux smoke evidence"


def isolated_env() -> dict[str, str]:
    env = dict(os.environ)
    for name in list(env):
        upper = name.upper()
        if (upper.endswith(("API_KEY", "API_TOKEN"))
                or upper.startswith(("LANGSMITH_", "LANGCHAIN_", "OTEL_"))
                or upper in {"PYTHONPATH", "PYTHONHOME"}):
            env.pop(name, None)
    env.update(LANGSMITH_TRACING="false", LANGCHAIN_TRACING_V2="false",
               PYTHONUNBUFFERED="1", PYTHONNOUSERSITE="1")
    return env


def unused_port() -> int:
    # The close-to-bind race is unavoidable with the CLI's fixed-port interface;
    # startup/health checks turn it into a visible failure, never a false pass.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def request(port: int, path: str, payload=None):
    body = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=body,
                                 headers={"Content-Type": "application/json"})
    # Never send even a loopback smoke through inherited proxy settings.
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=2) as response:
        return response.status, response.read(), response.headers.get("Content-Type", "")


def json_request(port: int, path: str, payload=None):
    status, body, _ = request(port, path, payload)
    if status != 200:
        raise RuntimeError(f"{path}: HTTP {status}")
    return json.loads(body)


def wait_until(check, timeout: float, description: str):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.05)
    raise RuntimeError(f"Timed out waiting for {description}")


class ServerProcess:
    def __init__(self, python: Path, config: Path, port: int, env: dict, logs: Path):
        self.port = port
        self.log = tempfile.TemporaryFile(mode="w+b", dir=logs)
        self.proc = subprocess.Popen(
            [str(python), "-m", "svior", "--config", str(config),
             "--port", str(port), "--no-browser"],
            cwd=ROOT, env=env, stdout=self.log, stderr=self.log)

    def diagnostics(self):
        self.log.flush()
        self.log.seek(0)
        return self.log.read().decode("utf-8", errors="replace")[-3000:]

    def ready(self, timeout):
        def probe():
            if self.proc.poll() is not None:
                raise RuntimeError(f"Server exited {self.proc.returncode}: {self.diagnostics()}")
            try:
                return request(self.port, "/health/ready")[0] == 200
            except (OSError, urllib.error.URLError):
                return False
        wait_until(probe, timeout, "HTTP readiness")
        json_request(self.port, "/health/live")
        snapshot = json_request(self.port, "/api/snapshot")
        if "status" not in snapshot:
            raise RuntimeError("Snapshot has no status")

    def expect_failure(self, timeout, reason):
        try:
            code = self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"{reason} did not exit: {self.diagnostics()}") from None
        if code == 0:
            raise RuntimeError(f"{reason} exited successfully: {self.diagnostics()}")
        return code

    def stop(self, timeout):
        if self.proc.poll() is not None:
            raise RuntimeError(f"Server died before stop: {self.diagnostics()}")
        started = time.monotonic()
        self.proc.terminate()
        try:
            code = self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"Server did not stop within {timeout}s: {self.diagnostics()}") from None
        if sys.platform == "linux" and code not in (0, -signal.SIGTERM):
            raise RuntimeError(f"SIGTERM failed ({code}): {self.diagnostics()}")
        return {"exit_code": code, "elapsed_seconds": round(time.monotonic() - started, 3)}

    def close(self):
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(timeout=10)
        self.log.close()


@contextmanager
def server_process(python, config, port, env, logs):
    server = ServerProcess(python, config, port, env, logs)
    try:
        yield server
    except Exception as exc:
        raise RuntimeError(f"{exc}\nServer log: {server.diagnostics()}") from exc
    finally:
        server.close()


class StaticAssets(HTMLParser):
    def __init__(self):
        super().__init__()
        self.urls = []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        url = values.get("src") if tag == "script" else values.get("href") if tag == "link" else None
        if url:
            self.urls.append(url)


def check_static(port):
    status, body, media = request(port, "/")
    if status != 200 or "text/html" not in media:
        raise RuntimeError("Built frontend HTML is not served")
    parser = StaticAssets()
    parser.feed(body.decode("utf-8"))
    if not parser.urls:
        raise RuntimeError("Frontend HTML references no built assets")
    for url in parser.urls:
        parsed = urlsplit(url)
        path = "/" + unquote(parsed.path).lstrip("/")
        if parsed.scheme or parsed.netloc or ".." in Path(path).parts:
            raise RuntimeError(f"Unsafe/nonlocal frontend asset: {url}")
        status, content, content_type = request(port, path)
        if status != 200 or not content or "text/html" in content_type:
            raise RuntimeError(f"Built asset missing: {url}")
    return len(parser.urls)


async def check_websocket(port, timeout):
    import websockets
    async with websockets.connect(f"ws://127.0.0.1:{port}/api/events",
                                  open_timeout=timeout, close_timeout=3) as ws:
        # Receiving a new, identifiable bus event proves more than a handshake.
        marker = "linux-smoke-websocket-event"
        await asyncio.to_thread(json_request, port, "/api/memories",
                                {"content": marker, "layer": "preference"})
        async with asyncio.timeout(timeout):
            while True:
                event = json.loads(await ws.recv())
                if event.get("kind") == "memory_op":
                    return True


class ModelServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), ModelHandler)
        self.hold_reviewer = threading.Event()
        self.reviewer_entered = threading.Event()
        self.release_reviewer = threading.Event()
        self.calls = []
        self.calls_lock = threading.Lock()

    def count(self):
        with self.calls_lock:
            return len(self.calls)


class ModelHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        if self.path != "/v1/chat/completions":
            self.send_error(404)
            return
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        messages = payload["messages"]
        system = str(messages[0]["content"])
        if "Svior's planner" in system:
            role = "planner"
            message = {"role": "assistant", "content": json.dumps({
                "steps": ["Write evidence.txt"], "artifacts": ["evidence.txt"]})}
        elif "Svior's reviewer" in system:
            role = "reviewer"
            message = {"role": "assistant", "content": '{"verdict":"accept","reason":"Evidence verified"}'}
        elif any(m["role"] == "tool" for m in messages):
            role = "executor-result"
            message = {"role": "assistant", "content": "Created evidence.txt"}
        else:
            role = "executor-write"
            message = {"role": "assistant", "content": None, "tool_calls": [{
                "id": "smoke-write", "type": "function", "function": {
                    "name": "write", "arguments": json.dumps({"path": "evidence.txt", "content": EVIDENCE})}}]}
        with self.server.calls_lock:
            self.server.calls.append(role)
        if role == "reviewer" and self.server.hold_reviewer.is_set():
            self.server.reviewer_entered.set()
            if not self.server.release_reviewer.wait(timeout=120):
                self.send_error(504)
                return
        body = json.dumps({"id": "chatcmpl-smoke", "object": "chat.completion",
                           "created": 1, "model": payload["model"], "choices": [{"index": 0,
                           "finish_reason": "tool_calls" if message.get("tool_calls") else "stop",
                           "message": message}], "usage": {"prompt_tokens": 100,
                           "completion_tokens": 30, "total_tokens": 130}}).encode()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass  # Expected after the deliberately killed client.


@contextmanager
def local_model():
    model = ModelServer()
    thread = threading.Thread(target=model.serve_forever, daemon=True)
    thread.start()
    try:
        yield model
    finally:
        model.release_reviewer.set()
        model.shutdown()
        model.server_close()
        thread.join(timeout=5)


SEED = """
import asyncio, json, sys
from pathlib import Path
from svior.bus import EventBus
from svior.orchestration import Orchestrator
from svior.storage import Storage
async def main():
    root = Path(sys.argv[1])
    bus = EventBus()
    storage = Storage(root / 'svior.db')
    await storage.init()
    async def forbidden(**kwargs):
        raise AssertionError('seed must never execute a role')
    orch = Orchestrator(storage, bus, forbidden, workspace_root=root / 'workspaces')
    try:
        claimed = await orch.submit('recover a committed claim before any role', dedupe_key='smoke-claimed')
        claim = await storage.claim_next('dead-smoke-worker')
        assert claim.id == claimed.id and claim.claim_owner
        queued = await orch.submit('recover durable queued work', dedupe_key='smoke-queued')
        print(json.dumps({'queued': queued.id, 'claimed': claimed.id}))
    finally:
        await bus.close()
        await storage.close()
asyncio.run(main())
"""


def wait_task(port, task_id, expected, timeout):
    def inspect():
        details = json_request(port, f"/api/tasks/{task_id}")
        state = details.get("task", {}).get("state")
        if state in {"accepted", "failed", "cancelled", "takeover"}:
            if state != expected:
                raise RuntimeError(f"Task {task_id}: expected {expected}, got {state}: {details}")
            return details
        return None
    return wait_until(inspect, timeout, f"task {task_id} to become {expected}")


def check_evidence(details, data_dir):
    workspace = Path(details["workspace"]).resolve()
    if not workspace.is_relative_to(data_dir.resolve()):
        raise RuntimeError("Task workspace escaped temporary data directory")
    evidence = workspace / "evidence.txt"
    if evidence.read_text("utf-8") != EVIDENCE:
        raise RuntimeError("Task evidence differs from local model tool request")
    return evidence


def run_smoke(python: Path, timeout: float):
    report = {"ok": False, "platform": platform.platform(), "python": str(python),
              "systemd_acceptance": "not performed", "checks": {}, "skipped": {}}
    checks = report["checks"]
    env = isolated_env()
    with tempfile.TemporaryDirectory(prefix="svior-linux-smoke-") as temporary, local_model() as model:
        home = Path(temporary)
        data = home / "data"
        data.mkdir()
        config = home / "svior.json"
        settings = {"data_dir": str(data), "llm": {"api_key": "", "fallback_models": [],
                    "base_url": f"http://127.0.0.1:{model.server_port}/v1", "request_timeout": 120,
                    "max_context_chars": 100000}, "embedding": {"enabled": False},
                    "napcat": {"enabled": False}, "exploration": {"enabled": False}}
        config.write_text(json.dumps(settings), "utf-8")
        port = unused_port()
        with server_process(python, config, port, env, home) as first:
            first.ready(timeout)
            checks["no_key_ready"] = True
            checks["static_assets"] = check_static(port)
            checks["websocket_event"] = asyncio.run(check_websocket(port, timeout))
            if model.count() != 0:
                raise RuntimeError("No-key startup/health/static/WS unexpectedly called the model")
            checks["initial_stop"] = first.stop(min(timeout, 30))
        settings["llm"]["api_key"] = "offline-smoke-only"
        config.write_text(json.dumps(settings), "utf-8")
        seed = subprocess.run([str(python), "-c", SEED, str(data)], cwd=ROOT,
                              env=env, capture_output=True, text=True, timeout=timeout)
        if seed.returncode:
            raise RuntimeError(f"Task seeding failed: {seed.stderr[-2000:]}")
        tasks = json.loads(seed.stdout)
        with server_process(python, config, port, env, home) as service:
            service.ready(timeout)
            checks["restart_and_lock_released"] = True
            for kind, task_id in tasks.items():
                details = wait_task(port, task_id, "accepted", timeout)
                check_evidence(details, data)
                checks[f"recovered_{kind}_task"] = task_id
            task_id = tasks["queued"]
            duplicate = json_request(port, "/api/tasks", {
                "goal": "retry original request", "dedupe_key": "smoke-queued"})
            if duplicate.get("id") != task_id or duplicate.get("state") != "accepted":
                raise RuntimeError("Dedupe key did not preserve the recovered task")
            checks["dedupe_after_restart"] = True
            with server_process(python, config, unused_port(), env, home) as duplicate_process:
                checks["duplicate_data_directory_exit"] = duplicate_process.expect_failure(timeout, "Duplicate data directory")
            service.ready(timeout)
            other = home / "other.json"
            other.write_text(json.dumps({**settings, "data_dir": str(home / "other-data")}), "utf-8")
            with server_process(python, other, port, env, home) as conflict:
                checks["occupied_port_exit"] = conflict.expect_failure(timeout, "Occupied port")
            service.ready(timeout)
            # This also proves the failed listener cleaned up its instance lock.
            with server_process(python, other, unused_port(), env, home) as after_conflict:
                after_conflict.ready(timeout)
                after_conflict.stop(min(timeout, 30))
                checks["listener_failure_lock_released"] = True
            if sys.platform == "linux":
                model.hold_reviewer.set()
                interrupted = json_request(port, "/api/tasks", {
                    "goal": "write evidence before interrupting review", "dedupe_key": "smoke-interrupted"})
                if not model.reviewer_entered.wait(timeout=timeout):
                    raise RuntimeError("Interrupted task never reached reviewer")
                details = json_request(port, f"/api/tasks/{interrupted['id']}")
                evidence = check_evidence(details, data)
                roles = {(s["role"], s["status"]) for s in details["stages"]}
                if not {("executor", "completed"), ("reviewer", "running")} <= roles:
                    raise RuntimeError("Crash point lacks durable completed effect/running reviewer evidence")
                service.proc.kill()
                if service.proc.wait(timeout=10) != -signal.SIGKILL:
                    raise RuntimeError("Linux crash injection did not exit via SIGKILL")
                effect_stat = evidence.stat()
                calls = model.count()
                model.release_reviewer.set()
                with server_process(python, config, port, env, home) as restarted:
                    restarted.ready(timeout)
                    recovered = wait_task(port, interrupted["id"], "takeover", timeout)
                    if not recovered["task"]["result"].get("uncertain"):
                        raise RuntimeError("Interrupted task was not classified as uncertain")
                    if model.count() != calls or evidence.stat().st_mtime_ns != effect_stat.st_mtime_ns:
                        raise RuntimeError("Interrupted task replayed provider calls or rewrote evidence")
                    wait_task(port, task_id, "accepted", timeout)
                    checks["sigkill_recovery_without_replay"] = interrupted["id"]
                    checks["linux_sigterm"] = restarted.stop(min(timeout, 30))
                # Probe lock and listener reuse after the graceful signal path.
                with server_process(python, config, port, env, home) as final:
                    final.ready(timeout)
                    wait_task(port, interrupted["id"], "takeover", timeout)
                    final.stop(min(timeout, 30))
                    checks["sigterm_restart_lock_released"] = True
            else:
                report["skipped"]["linux_signals"] = "SIGTERM graceful shutdown and SIGKILL interrupted-stage recovery require Linux"
                service.stop(min(timeout, 30))
        if sys.platform != "linux":
            with server_process(python, config, port, env, home) as persisted:
                persisted.ready(timeout)
                wait_task(port, tasks["queued"], "accepted", timeout)
                wait_task(port, tasks["claimed"], "accepted", timeout)
                persisted.stop(min(timeout, 30))
                checks["completed_tasks_survive_restart"] = True
        for name in ("svior.db", "graph-checkpoints.db"):
            if not (data / name).is_file() or not (data / name).stat().st_size:
                raise RuntimeError(f"Missing nonempty database: {name}")
        checks["both_databases"] = True
    report["ok"] = True
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--python", type=Path, default=Path(sys.executable),
                        help="Application venv Python (default: current interpreter)")
    parser.add_argument("--timeout", type=float, default=60,
                        help="Per-stage deadline in seconds (default: 60)")
    args = parser.parse_args()
    if args.timeout <= 0 or not args.timeout < float("inf"):
        parser.error("--timeout must be positive and finite")
    # Keep the venv symlink spelling; resolving it can select the base Python.
    python = args.python.absolute()
    if not python.is_file():
        parser.error(f"Python executable missing: {python}")
    try:
        report = run_smoke(python, args.timeout)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc),
                          "systemd_acceptance": "not performed"}, ensure_ascii=False))
        return 1
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
