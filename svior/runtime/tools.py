"""Workspace-confined file tools and cancellable, output-bounded shell execution.

Shell approval belongs to RuntimeEngine. ToolRunner is the low-level executor;
callers must never expose it directly to untrusted requests.
"""
from __future__ import annotations

import asyncio
import fnmatch
import os
from pathlib import Path
import signal
import subprocess
import threading
import time

OUTPUT_LIMIT = 16_000
FILE_LIMIT = 1_000_000


def bounded(text: str, limit: int = OUTPUT_LIMIT) -> str:
    return text if len(text) <= limit else text[:limit] + "\n[output truncated]"


def tool_specs(names: set[str]) -> list[dict]:
    specs = {
        "read": ("Read UTF-8 text inside the workspace (bounded bytes).", {"path": {"type": "string"}, "offset": {"type": "integer"}, "limit": {"type": "integer"}}, ["path"]),
        "glob": ("List workspace files matching a relative glob; never follows symlink directories.", {"pattern": {"type": "string"}}, ["pattern"]),
        "grep": ("Find literal text in workspace files (bounded scan); pattern is not a regex.", {"pattern": {"type": "string"}, "path": {"type": "string"}}, ["pattern"]),
        "write": ("Write UTF-8 text to a workspace file.", {"path": {"type": "string"}, "content": {"type": "string"}}, ["path", "content"]),
        "edit": ("Replace one exact unique string in a workspace file.", {"path": {"type": "string"}, "old_string": {"type": "string"}, "new_string": {"type": "string"}}, ["path", "old_string", "new_string"]),
        "bash": ("Run a shell command in the workspace. Always requires human approval. On Windows uses cmd.exe; elsewhere /bin/sh. Shell is not a filesystem sandbox.", {"command": {"type": "string"}, "timeout": {"type": "number"}}, ["command"]),
    }
    return [{"type": "function", "function": {"name": name, "description": desc,
             "parameters": {"type": "object", "properties": props, "required": required,
                            "additionalProperties": False}}}
            for name, (desc, props, required) in specs.items() if name in names]


class ToolRunner:
    def __init__(self, workspace: str | Path):
        self.root = Path(workspace).resolve()
        if not self.root.is_dir():
            raise ValueError("Workspace must be an existing directory.")
        self.artifacts: list[str] = []
        self._stop = threading.Event()

    def path(self, value: str) -> Path:
        if not isinstance(value, str) or not value or "\x00" in value:
            raise ValueError("A valid workspace path is required.")
        path = (self.root / value).resolve()
        if not path.is_relative_to(self.root):
            raise PermissionError("Path escapes the workspace (including symlinks).")
        return path

    async def execute(self, name: str, args: dict) -> str:
        if name == "bash":
            return await self.shell(args.get("command", ""), args.get("timeout", 30))
        operation = asyncio.create_task(asyncio.to_thread(self._file, name, args))
        try:
            return await asyncio.shield(operation)
        except asyncio.CancelledError:
            self._stop.set()
            # Cancelling an asyncio thread wrapper does not stop the OS thread.
            # Join it before announcing completion so writes cannot arrive later.
            await asyncio.shield(asyncio.gather(operation, return_exceptions=True))
            raise

    def _files(self, root: Path):
        deadline = time.monotonic() + 3
        count = 0
        if root.is_file():
            yield self.path(str(root))
            return
        for directory, dirs, files in os.walk(root, followlinks=False):
            count += 1 + len(dirs)
            if self._stop.is_set() or count > 5000 or time.monotonic() > deadline:
                return
            dirs[:] = [d for d in dirs if not (Path(directory) / d).is_symlink()]
            for filename in files:
                count += 1
                if self._stop.is_set() or count > 5000 or time.monotonic() > deadline:
                    return
                try:
                    yield self.path(str(Path(directory) / filename))
                except (PermissionError, OSError, ValueError):
                    continue

    def _file(self, name: str, args: dict) -> str:
        if self._stop.is_set():
            raise RuntimeError("File operation cancelled.")
        if name == "workspace_entries":
            entries = []
            with os.scandir(self.root) as children:
                for entry in children:
                    if self._stop.is_set():
                        break
                    entries.append(entry.name)
                    if len(entries) >= 200:
                        break
            return bounded("\n".join(sorted(entries)))
        if name == "glob":
            pattern = args.get("pattern", "**/*")
            if not isinstance(pattern, str) or Path(pattern).is_absolute() or ".." in Path(pattern).parts:
                raise ValueError("Glob must be a relative workspace pattern.")
            results = []
            for path in self._files(self.root):
                rel = path.relative_to(self.root).as_posix()
                if fnmatch.fnmatchcase(rel, pattern) or (pattern.startswith("**/") and fnmatch.fnmatchcase(rel, pattern[3:])):
                    results.append(rel)
                    if len(results) >= 200:
                        break
            return bounded("\n".join(results))
        path = self.path(args.get("path", "."))
        if name == "grep":
            pattern = args.get("pattern")
            if not isinstance(pattern, str) or not pattern or len(pattern) > 1000:
                raise ValueError("Grep requires a nonempty literal pattern of at most 1000 characters.")
            results = []
            scanned = 0
            for file in self._files(path):
                try:
                    size = file.stat().st_size
                    if size > FILE_LIMIT:
                        continue
                    scanned += size
                    if scanned > 8_000_000:
                        break
                    text = file.read_bytes()[:FILE_LIMIT].decode("utf-8", errors="replace")
                    for number, line in enumerate(text.splitlines(), 1):
                        if pattern in line:
                            results.append(f"{file.relative_to(self.root)}:{number}:{line[:1000]}")
                            if len(results) >= 100:
                                return bounded("\n".join(results))
                except OSError:
                    continue
            return bounded("\n".join(results))
        if name == "read":
            offset = max(0, int(args.get("offset", 0)))
            limit = max(1, min(int(args.get("limit", OUTPUT_LIMIT)), OUTPUT_LIMIT))
            with path.open("rb") as stream:
                stream.seek(min(offset, FILE_LIMIT))
                return bounded(stream.read(limit).decode("utf-8", errors="replace"))
        if name in {"write", "edit"}:
            if name == "write":
                content = args.get("content")
            else:
                if path.stat().st_size > FILE_LIMIT:
                    raise ValueError("File too large to edit.")
                content = path.read_text("utf-8")
                old, new = args.get("old_string"), args.get("new_string")
                if not isinstance(old, str) or not old or not isinstance(new, str) or content.count(old) != 1:
                    raise ValueError("Edit requires a nonempty, unique old_string and string new_string.")
                content = content.replace(old, new, 1)
            if not isinstance(content, str) or len(content.encode("utf-8")) > FILE_LIMIT:
                raise ValueError("Write content must be UTF-8 text under 1 MB.")
            path.parent.mkdir(parents=True, exist_ok=True)
            # Re-resolve after creating parent directories; refuse escaping symlinks.
            path = self.path(str(path))
            if self._stop.is_set():
                raise RuntimeError("File operation cancelled before write.")
            path.write_text(content, encoding="utf-8")
            artifact = str(path.relative_to(self.root))
            if artifact not in self.artifacts:
                self.artifacts.append(artifact)
            return f"Saved {path.relative_to(self.root)} ({len(content)} characters)."
        raise ValueError("Unknown tool.")

    async def shell(self, command: str, timeout: float = 30) -> str:
        if not isinstance(command, str) or not command.strip() or len(command) > 16_000:
            raise ValueError("Shell command must be nonempty and at most 16000 characters.")
        timeout = max(.1, min(float(timeout), 120))
        env = {k: v for k, v in os.environ.items()
               if not any(word in k.upper() for word in ("API_KEY", "TOKEN", "SECRET", "PASSWORD"))}
        kwargs = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
        process = await asyncio.create_subprocess_shell(command, cwd=str(self.root), env=env,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, **kwargs)
        collected = bytearray()

        async def drain():
            while True:
                chunk = await process.stdout.read(4096)
                if not chunk:
                    return
                if len(collected) < OUTPUT_LIMIT:
                    collected.extend(chunk[:OUTPUT_LIMIT - len(collected)])

        reader = asyncio.create_task(drain())
        try:
            async with asyncio.timeout(timeout):
                await process.wait()
                await reader
        except (asyncio.CancelledError, TimeoutError):
            await asyncio.shield(self._kill_tree(process))
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
            raise
        finally:
            if not reader.done():
                reader.cancel()
        text = collected.decode("utf-8", errors="replace")
        suffix = "\n[output truncated]" if len(collected) == OUTPUT_LIMIT else ""
        return f"exit_code={process.returncode}\n{text}{suffix}"

    @staticmethod
    async def _kill_tree(process) -> None:
        if os.name == "nt":
            try:
                killer = await asyncio.create_subprocess_exec("taskkill", "/PID", str(process.pid), "/T", "/F",
                            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
                await asyncio.wait_for(killer.wait(), 5)
            except (OSError, TimeoutError):
                if process.returncode is None:
                    process.kill()
        else:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        try:
            await asyncio.wait_for(process.wait(), 5)
        except TimeoutError:
            pass
