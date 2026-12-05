"""Offline Phase-12 framework workflow regression through the real facade."""
import json

from svior.diagnostics import framework_smoke


async def test_framework_smoke_executes_real_roles(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    for name in ("SVIOR_API_KEY", "ZHIPU_API_KEY", "OPENAI_API_KEY", "SVIOR_EMBED_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    assert await framework_smoke() == 0
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] is True
    assert result["framework_task"] == "accepted"
    assert result["model_calls"] >= 2
    assert result["artifact_verified"] is True
    assert result["stages"] >= 1
