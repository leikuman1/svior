"""Runtime tool tests using temporary workspace files and mocked subprocesses."""
import asyncio

import pytest

from svior.runtime.tools import ToolRunner


async def test_file_tools_and_traversal(tmp_path):
    root = tmp_path / "work"
    root.mkdir()
    tools = ToolRunner(root)
    await tools.execute("write", {"path": "sub/a.txt", "content": "hello world"})
    await tools.execute("edit", {"path": "sub/a.txt", "old_string": "world", "new_string": "runtime"})
    assert await tools.execute("read", {"path": "sub/a.txt"}) == "hello runtime"
    assert "sub/a.txt" in await tools.execute("glob", {"pattern": "**/*.txt"})
    assert "hello runtime" in await tools.execute("grep", {"pattern": "runtime"})
    with pytest.raises(PermissionError):
        await tools.execute("read", {"path": "../outside"})
    with pytest.raises(ValueError):
        await tools.execute("edit", {"path": "sub/a.txt", "old_string": "missing", "new_string": "no"})
    assert len(tools.artifacts) == 1


async def test_shell_cancel_kills_tree(tmp_path, monkeypatch):
    started = asyncio.Event()
    killed = []
    class Process:
        returncode = None
        pid = 123
        stdout = asyncio.StreamReader()
        async def wait(self):
            started.set()
            await asyncio.Event().wait()
    async def spawn(*args, **kwargs):
        assert kwargs["cwd"] == str(tmp_path.resolve())
        assert "SVIOR_API_KEY" not in kwargs["env"]
        return Process()
    async def kill(process):
        killed.append(process.pid)
    monkeypatch.setenv("SVIOR_API_KEY", "never-inherit")
    monkeypatch.setattr(asyncio, "create_subprocess_shell", spawn)
    monkeypatch.setattr(ToolRunner, "_kill_tree", staticmethod(kill))
    task = asyncio.create_task(ToolRunner(tmp_path).shell("wait"))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert killed == [123]
