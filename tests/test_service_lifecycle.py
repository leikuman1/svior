"""Health checks and ASGI lifecycle exercise real storage without providers."""
import asyncio
import sys
import httpx
import pytest
from fastapi.testclient import TestClient

from svior.app import SviorApp
from svior.config import SviorConfig
from svior.instance import InstanceLock
from svior.web.server import create_server, serve


@pytest.fixture
def config_path(tmp_path, monkeypatch):
    for name in ("SVIOR_API_KEY", "ZHIPU_API_KEY", "OPENAI_API_KEY", "SVIOR_EMBED_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    config = SviorConfig(data_dir=str(tmp_path / "state"))
    config.embedding.enabled = False
    path = tmp_path / "settings.json"
    config.save(path)
    return path


async def test_health_real_start_storage_failure_and_stop(config_path):
    app = SviorApp(str(config_path))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_server(app)),
                                 base_url="http://test") as client:
        assert (await client.get("/health/live")).json()["status"] == "alive"
        assert (await client.get("/health/ready")).status_code == 503
        await app.start()
        try:
            assert app.ready
            response = await client.get("/health/ready")
            assert response.status_code == 200
            assert set(response.json()) == {"status", "version"}
            await app.storage.close()
            response = await client.get("/health/ready")
            assert response.status_code == 503
            assert str(config_path) not in response.text
            await app.storage.init()
        finally:
            await app.stop()
        assert not app.ready
        assert (await client.get("/health/ready")).status_code == 503
        assert (await client.get("/health/live")).status_code == 200


def test_lifespan_starts_and_stops_real_app(config_path):
    app = SviorApp(str(config_path))
    with TestClient(create_server(app, manage_lifecycle=True)) as client:
        assert app.ready
        assert client.get("/health/ready").status_code == 200
        with pytest.raises(RuntimeError, match="另一个"):
            InstanceLock(app.data_dir / "svior.lock").acquire()
    assert not app.ready and not app._started
    lock = InstanceLock(app.data_dir / "svior.lock")
    lock.acquire()
    lock.release()


async def test_startup_failure_never_ready_and_releases_lock(config_path, monkeypatch):
    app = SviorApp(str(config_path))
    async def fail():
        await app.storage.init()
        app.running = True
        raise ValueError("startup failed")
    monkeypatch.setattr(app, "_start_services", fail)
    with pytest.raises(ValueError, match="startup failed"):
        await app.start()
    assert not app.ready and not app.running and not app._started
    lock = InstanceLock(app.data_dir / "svior.lock")
    lock.acquire()
    lock.release()


async def test_readiness_timeout_and_shutdown_race(config_path, monkeypatch):
    app = SviorApp(str(config_path))
    app.ready = True
    async def slow_ping():
        await asyncio.sleep(10)
    monkeypatch.setattr(app.storage, "ping", slow_ping)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_server(app)),
                                 base_url="http://test") as client:
        async with asyncio.timeout(2):
            assert (await client.get("/health/ready")).status_code == 503
        async def stopping_ping():
            app.ready = False
            return True
        monkeypatch.setattr(app.storage, "ping", stopping_ping)
        assert (await client.get("/health/ready")).status_code == 503


async def test_bind_failure_awaits_cleanup(config_path, monkeypatch):
    """SystemExit must propagate in the caller, not a detached asyncio task."""
    import uvicorn
    app = SviorApp(str(config_path))
    class FailedServer:
        def __init__(self, config):
            self.config = config
        async def serve(self):
            async with self.config.app.router.lifespan_context(self.config.app):
                assert app.ready
            raise SystemExit(3)
    monkeypatch.setattr(uvicorn, "Server", FailedServer)
    with pytest.raises(SystemExit) as error:
        await serve(app)
    assert error.value.code == 3
    assert not app.ready and not app._started


def test_explicit_missing_config_fails_without_creating_state(tmp_path):
    import subprocess
    result = subprocess.run([sys.executable, "-m", "svior", "--config",
                             str(tmp_path / "absent.json"), "--no-browser"],
                            capture_output=True, timeout=15)
    assert result.returncode != 0
    assert b"configuration file does not exist" in result.stderr
    assert not (tmp_path / "data").exists()
