"""The release diagnostic must import installed framework distributions offline."""
import json

from svior.__main__ import _diagnose
from svior.config import SviorConfig


async def test_diagnose_reports_frameworks_with_isolated_storage(tmp_path, capsys):
    config = SviorConfig(data_dir=str(tmp_path / "state"))
    path = tmp_path / "config.json"
    config.save(path)
    assert await _diagnose(str(path)) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["storage"] == "ok"
    assert result["frameworks"]["deepagents"] == "0.7.34"
    assert result["frameworks"]["langgraph"] == "1.2.20"
    assert result["frameworks"]["langgraph-checkpoint-sqlite"] == "3.1.3"
    assert (tmp_path / "state" / "svior.db").is_file()
