"""Persistence: one SQLite database (WAL) + FTS5 full-text index.

Split by domain across ``base``, ``sessions``, ``tasks``, ``memory``, and
``context_log`` while preserving ``from svior.storage import Storage``.
"""
from __future__ import annotations

from .base import (
    CLAIMABLE_TASK_STATES,
    RECOVERY_OWNER,
    SCHEMA,
    TERMINAL_TASK_STATES,
    ClaimLost,
    StorageBase,
)
from .context_log import ContextLogStorageMixin
from .memory import MemoryStorageMixin, fts_query, pack_floats, unpack_floats
from .sessions import SessionStorageMixin
from .tasks import TaskStorageMixin


class Storage(
    SessionStorageMixin,
    TaskStorageMixin,
    MemoryStorageMixin,
    ContextLogStorageMixin,
    StorageBase,
):
    """Unified async facade over SQLite WAL storage."""


__all__ = [
    "CLAIMABLE_TASK_STATES",
    "ClaimLost",
    "RECOVERY_OWNER",
    "SCHEMA",
    "Storage",
    "TERMINAL_TASK_STATES",
    "fts_query",
    "pack_floats",
    "unpack_floats",
]
