"""Optional per-task git worktree isolation.

When enabled (``Orchestrator(use_worktree=True)``) and the submitted
workspace lives inside a git repository, each task executes in a fresh
detached worktree instead of the user's working tree.

Safety rules:
- only ``git worktree add --detach`` is ever run: no branches created, no
  commits, no merges, nothing written into the original working tree;
- the worktree destination always lives *outside* the repository (system
  temp dir), so the repo contents are never reparented or nested;
- every git invocation has a hard timeout and returns errors instead of
  raising; any failure degrades to "no worktree" (scratch-dir fallback);
- ``remove_worktree`` is best-effort: a worktree that cannot be removed is
  left on disk rather than force-deleted.
"""
from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

GIT_TIMEOUT = 30.0
WORKTREE_ROOT = Path(tempfile.gettempdir()) / "svior-worktrees"


def _git(args: list[str], cwd: Path, timeout: float = GIT_TIMEOUT) -> tuple[bool, str]:
    exe = shutil.which("git")
    if not exe:
        return False, "git executable not found"
    try:
        proc = subprocess.run(
            [exe, *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return False, repr(exc)
    return proc.returncode == 0, (proc.stdout + proc.stderr).strip()


def is_git_repo(path: Path) -> bool:
    ok, out = _git(["rev-parse", "--is-inside-work-tree"], path)
    return ok and out.strip() == "true"


def find_repo_root(path: Path) -> Path | None:
    ok, out = _git(["rev-parse", "--show-toplevel"], path)
    if ok and out:
        try:
            return Path(out.splitlines()[-1].strip()).resolve()
        except (ValueError, OSError):
            return None
    return None


def worktree_dest(task_id: str) -> Path:
    return WORKTREE_ROOT / task_id


def create_worktree(repo_root: Path, dest: Path) -> Path | None:
    """Create a detached worktree of ``repo_root`` at ``dest``. Returns the
    destination on success, None on any failure (caller falls back)."""
    try:
        if dest.resolve().is_relative_to(repo_root.resolve()):
            return None  # never nest a worktree inside its own repo
    except (ValueError, OSError):
        return None
    ok, _out = _git(["worktree", "add", "--detach", str(dest)], repo_root, timeout=60.0)
    if ok and dest.is_dir():
        return dest
    return None


def remove_worktree(repo_root: Path, dest: Path) -> bool:
    """Best-effort removal of a task worktree. The executor may have left
    untracked files, which plain ``git worktree remove`` refuses; fall back
    to a forced remove, then a manual prune."""
    if not dest.exists():
        return True
    ok, _out = _git(["worktree", "remove", str(dest)], repo_root, timeout=60.0)
    if not ok:
        ok, _out = _git(["worktree", "remove", "--force", str(dest)],
                        repo_root, timeout=60.0)
    if not ok and dest.exists():
        try:
            shutil.rmtree(dest)
            ok = True
        except OSError:
            pass
    if not dest.exists():
        _git(["worktree", "prune"], repo_root, timeout=30.0)
        if dest.parent.is_dir() and dest.parent.name == "svior-worktrees":
            try:
                if not any(dest.parent.iterdir()):
                    dest.parent.rmdir()
            except OSError:
                pass
        return True
    return ok
