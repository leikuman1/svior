"""Deployment smoke regression; no host config, keys, or service changes."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("svior_linux_smoke", ROOT / "scripts/smoke_linux.py")
smoke = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(smoke)


def test_smoke_environment_does_not_inherit_credentials_or_import_paths(monkeypatch):
    for name in ("SVIOR_API_KEY", "OPENAI_API_KEY", "SVIOR_EMBED_API_KEY",
                 "LANGSMITH_ENDPOINT", "OTEL_EXPORTER_OTLP_ENDPOINT", "PYTHONPATH", "PYTHONHOME"):
        monkeypatch.setenv(name, "must-not-reach-child")
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGCHAIN_TRACING_V2", "true")
    env = smoke.isolated_env()
    assert "SVIOR_API_KEY" not in env
    assert "OPENAI_API_KEY" not in env
    assert "SVIOR_EMBED_API_KEY" not in env
    assert "LANGSMITH_ENDPOINT" not in env
    assert "OTEL_EXPORTER_OTLP_ENDPOINT" not in env
    assert "PYTHONPATH" not in env
    assert "PYTHONHOME" not in env
    assert env["LANGSMITH_TRACING"] == "false"
    assert env["LANGCHAIN_TRACING_V2"] == "false"


@pytest.mark.skipif(sys.platform != "linux", reason="Linux SIGTERM/SIGKILL subprocess acceptance requires Linux")
def test_linux_real_process_deployment_smoke():
    # The one CLI exercises ready/static/WS, duplicate lock, listener failure,
    # restart, durable queued/claimed tasks, and crash after an observed effect.
    # Completion uses observed HTTP states/events, never a guessed sleep.
    result = subprocess.run([sys.executable, str(ROOT / "scripts/smoke_linux.py"),
                             "--timeout", "45"], cwd=ROOT, capture_output=True,
                            text=True, encoding="utf-8", errors="replace", timeout=360)
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(result.stdout)
    assert report["ok"] is True
    assert not report["skipped"]
    assert report["checks"]["sigkill_recovery_without_replay"]
    assert report["checks"]["sigterm_restart_lock_released"] is True
    assert report["systemd_acceptance"] == "not performed"
