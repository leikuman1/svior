"""Task leases backed by ``storage.kv_compare_set`` (atomic CAS in SQLite).

A lease is the kv value ``{"worker": <id>, "expires": <ts>}`` under key
``orch:lease:<task_id>``. A worker acquires a lease only when the current
value is claimable (absent, released, unparseable, or expired) — the CAS
makes the claim atomic even across processes sharing the database. While
running, the owner renews the lease (heartbeat) before the TTL lapses; if a
renew fails the lease was stolen and the run must abort.
"""
from __future__ import annotations

import json
import math
import time
from typing import Optional

from ..storage import Storage

LEASE_PREFIX = "orch:lease:"


class LeaseManager:
    def __init__(self, storage: Storage, ttl: float = 60.0, heartbeat: float = 20.0):
        self.storage = storage
        self.ttl = max(ttl, 0.01)
        self.heartbeat_interval = max(0.001, min(heartbeat, self.ttl / 3))

    @staticmethod
    def key(task_id: str) -> str:
        return LEASE_PREFIX + task_id

    @staticmethod
    def _encode(worker: str, expires: float) -> str:
        return json.dumps({"worker": worker, "expires": expires})

    @staticmethod
    def _claimable(value: Optional[str], now_ts: float) -> bool:
        if value is None:
            return True
        try:
            data = json.loads(value)
        except ValueError:
            return True  # corrupt value: treat as free
        if not isinstance(data, dict):
            return True
        if data.get("released"):
            return True
        try:
            expires = float(data.get("expires", 0))
            return not math.isfinite(expires) or expires <= now_ts
        except (TypeError, ValueError):
            return True

    async def acquire(self, task_id: str, worker: str) -> Optional[dict]:
        """Atomically claim the task lease. Returns the lease record or None."""
        key = self.key(task_id)
        current = await self.storage.kv_get(key)
        if not self._claimable(current, time.time()):
            return None
        lease = {"worker": worker, "expires": time.time() + self.ttl}
        ok = await self.storage.kv_compare_set(
            key, current, self._encode(worker, lease["expires"])
        )
        return lease if ok else None

    async def renew(self, task_id: str, worker: str) -> bool:
        """Heartbeat: extend the TTL, but only while we still own the lease."""
        key = self.key(task_id)
        current = await self.storage.kv_get(key)
        try:
            data = json.loads(current) if current else None
        except ValueError:
            data = None
        if (not isinstance(data, dict) or data.get("worker") != worker
                or self._claimable(current, time.time())):
            return False
        new_value = self._encode(worker, time.time() + self.ttl)
        return await self.storage.kv_compare_set(key, current, new_value)

    async def owns(self, task_id: str, worker: str) -> bool:
        """Validate ownership and TTL immediately before committing stage results."""
        current = await self.storage.kv_get(self.key(task_id))
        try:
            data = json.loads(current) if current else None
        except ValueError:
            return False
        return (isinstance(data, dict) and data.get("worker") == worker
                and not self._claimable(current, time.time()))

    async def release(self, task_id: str, worker: str) -> None:
        """Release the lease if (and only if) we still own it."""
        key = self.key(task_id)
        current = await self.storage.kv_get(key)
        try:
            data = json.loads(current) if current else None
        except ValueError:
            data = None
        if isinstance(data, dict) and data.get("worker") == worker:
            await self.storage.kv_compare_set(
                key, current, json.dumps({"released": True, "worker": worker})
            )

    async def is_claimable(self, task_id: str) -> bool:
        """True when no valid (non-expired) lease exists. Used by startup
        recovery so a live process's lease is never stolen."""
        value = await self.storage.kv_get(self.key(task_id))
        return self._claimable(value, time.time())

    async def force_release(self, task_id: str) -> None:
        """Startup recovery: drop any lease left behind by a dead process."""
        await self.storage.kv_set(self.key(task_id), json.dumps({"released": True}))
