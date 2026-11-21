"""Bounded OpenAI-compatible embeddings; optional failures degrade in MemoryStore."""
from __future__ import annotations

import asyncio
import json
import math
import os
from urllib.parse import urlsplit

import httpx

from .config import SviorConfig
from .types import Event, EventKind


class EmbeddingError(RuntimeError):
    """Safe diagnostic: never contains credentials, endpoint URLs or input text."""


class EmbeddingClient:
    MAX_RESPONSE_BYTES = 1_048_576
    MAX_DIMENSIONS = 16_384

    def __init__(self, config: SviorConfig, bus=None):
        self.config = config
        self.bus = bus
        self._semaphore = asyncio.Semaphore(max(1, min(16, config.embedding.concurrency)))
        self._client: httpx.AsyncClient | None = None
        self._closed = False
        self.waiting_for_restart = False
        self._state = "idle"
        self._calls = 0
        self._failures = 0
        self._dimensions: int | None = None

    @property
    def status(self) -> dict:
        cfg = self.config.embedding
        available = bool(self._key()) and cfg.enabled and not (self._closed or self.waiting_for_restart)
        state = self._state if available else ("missing_key" if cfg.enabled else "disabled")
        if self._closed:
            state = "closed"
        elif self.waiting_for_restart:
            state = "waiting_for_restart"
        return {"enabled": cfg.enabled, "available": available, "state": state,
                "model": cfg.model, "calls": self._calls, "failures": self._failures,
                "dimensions": self._dimensions}

    def _key(self) -> str:
        return (os.environ.get("SVIOR_EMBED_API_KEY", "").strip() or
                self.config.embedding.api_key.strip() or self.config.llm.resolve_key())

    async def __call__(self, text: str) -> list[float]:
        cfg = self.config.embedding
        if self._closed:
            raise EmbeddingError("embedding client is closed")
        if self.waiting_for_restart:
            raise EmbeddingError("embedding endpoint change is pending restart; lexical fallback is available")
        if not cfg.enabled:
            raise EmbeddingError("embeddings are disabled; lexical fallback is available")
        key = self._key()
        if not key:
            raise EmbeddingError("embedding API key is missing; lexical fallback is available")
        if not isinstance(text, str) or not text.strip():
            raise EmbeddingError("embedding input must be nonempty text")
        base = (cfg.base_url or self.config.llm.base_url).rstrip("/")
        parsed = urlsplit(base)
        if parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise EmbeddingError("invalid embedding endpoint configuration")
        timeout = max(0.05, min(30.0, float(cfg.request_timeout)))
        limit = max(1, min(32_000, int(cfg.max_input_chars)))
        try:
            # Includes queue time: overload cannot create an unbounded wait.
            async with asyncio.timeout(timeout):
                async with self._semaphore:
                    if self._closed:
                        raise EmbeddingError("embedding client is closed")
                    if self._client is None:
                        self._client = httpx.AsyncClient(timeout=timeout, follow_redirects=False)
                    self._calls += 1
                    async with self._client.stream(
                        "POST", base + "/embeddings",
                        headers={"Authorization": "Bearer " + key},
                        json={"model": cfg.model, "input": text[:limit]},
                    ) as response:
                        if response.status_code != 200:
                            raise EmbeddingError(f"embedding service returned HTTP {response.status_code}")
                        body = bytearray()
                        async for chunk in response.aiter_bytes():
                            if len(body) + len(chunk) > self.MAX_RESPONSE_BYTES:
                                raise EmbeddingError("embedding response exceeded size limit")
                            body.extend(chunk)
                    payload = json.loads(body)
                    raw = payload["data"][0]["embedding"]
                    if not isinstance(raw, list) or not 1 <= len(raw) <= self.MAX_DIMENSIONS:
                        raise EmbeddingError("embedding response has invalid vector dimensions")
                    if any(isinstance(v, bool) or not isinstance(v, (float, int)) for v in raw):
                        raise EmbeddingError("embedding response must contain numeric values")
                    vector = [float(v) for v in raw]
                    if not all(math.isfinite(v) and abs(v) <= 3.4028234663852886e38 for v in vector) or not any(vector):
                        raise EmbeddingError("embedding response must contain a finite nonzero vector")
                    if self._dimensions is not None and self._dimensions != len(vector):
                        raise EmbeddingError("embedding response changed vector dimensions")
                    self._dimensions = len(vector)
                    self._state = "ready"
                    return vector
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._failures += 1
            self._state = "degraded"
            # Provider bodies/exception strings may echo secrets or user input.
            safe = str(exc) if isinstance(exc, EmbeddingError) else (
                "embedding request timed out" if isinstance(exc, (TimeoutError, httpx.TimeoutException))
                else "embedding request failed or returned an invalid response")
            if self.bus is not None:
                await self.bus.publish(Event(EventKind.memory_op, {
                    "op": "embedding_degraded", "reason": safe,
                }))
            raise EmbeddingError(safe) from None

    async def close(self) -> None:
        self._closed = True
        if self._client is not None:
            await self._client.aclose()
            self._client = None
