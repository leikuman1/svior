"""Artifact verification: hash real files, reject traversal and stale outputs.

Every artifact the executor *claims* to have produced is independently
verified against the workspace on disk. An artifact counts as evidence only
when it:

- is a relative path (no absolute paths),
- contains no ``..`` traversal segments,
- resolves to a location inside the workspace (symlink-safe),
- exists as a regular file,
- was modified after the run's ``started_at`` (fresh, not pre-existing).

Anything else is marked ``exists=False`` and blocks acceptance.
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Protocol

from ..types import Artifact, sha256_file

# Filesystem mtime granularity guard: a file written a hair *before*
# started_at by clock skew still counts as fresh.
FRESHNESS_SLACK = 1.0


class FileProbe(Protocol):
    """Abstract artifact probe: hashes files locally on cloud disk or via
    lightweight edge-node RPC without uploading private file contents."""

    async def stat_and_hash(self, rel_path: str, started_at: float) -> Artifact: ...


class LocalFileProbe:
    def __init__(self, workspace: Path):
        self.workspace = Path(workspace)

    async def stat_and_hash(self, rel_path: str, started_at: float) -> Artifact:
        return await asyncio.to_thread(validate_artifact, self.workspace, rel_path, started_at)


class NodeFileProbe:
    """Cross-machine artifact probe backed by a connected svior-node RPC."""

    def __init__(self, node_registry, node_id: str, workspace_alias: str):
        self.node_registry = node_registry
        self.node_id = node_id
        self.workspace_alias = workspace_alias

    async def stat_and_hash(self, rel_path: str, started_at: float) -> Artifact:
        return await self.node_registry.probe_artifact(
            self.node_id, self.workspace_alias, rel_path, started_at
        )


async def validate_all_with_probe(
    probe: FileProbe, rel_paths: list[str], started_at: float
) -> list[Artifact]:
    return [await probe.stat_and_hash(rel, started_at) for rel in rel_paths]


def validate_artifact(workspace: Path, rel_path: str, started_at: float) -> Artifact:
    """Verify one declared artifact path. Never raises: invalid artifacts
    come back as ``Artifact(path=..., exists=False)``."""
    art = Artifact(path=rel_path)
    if not isinstance(rel_path, str) or not rel_path.strip():
        return art
    try:
        p = Path(rel_path)
    except (ValueError, OSError):
        return art
    if p.is_absolute() or ".." in p.parts:
        return art
    try:
        ws = workspace.resolve()
        full = (ws / p).resolve()
        full.relative_to(ws)  # traversal / symlink escape check
    except (ValueError, OSError):
        return art
    if not full.is_file():
        return art
    try:
        st = full.stat()
        if st.st_mtime < started_at - FRESHNESS_SLACK:
            return art  # stale: predates this run
        art.exists = True
        art.size = st.st_size
        art.sha256 = sha256_file(str(full))
    except OSError:
        return art
    return art


def validate_all(
    workspace: Path, rel_paths: list[str], started_at: float
) -> list[Artifact]:
    return [validate_artifact(workspace, r, started_at) for r in rel_paths]


def all_present(artifacts: list[Artifact]) -> bool:
    """Vacuously True when nothing was requested; otherwise every requested
    artifact must exist and be fresh."""
    return all(a.exists for a in artifacts)
