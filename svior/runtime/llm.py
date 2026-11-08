"""Bounded OpenAI-compatible HTTP requests and per-model circuit breakers."""
from __future__ import annotations

import asyncio
import json
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import httpx

from ..config import LLMConfig


class ProviderError(RuntimeError):
    def __init__(self, message: str, *, quota: bool = False, retryable: bool = False):
        super().__init__(message)
        self.quota = quota
        self.retryable = retryable


@dataclass
class CircuitBreaker:
    threshold: int = 3
    cooldown: float = 30.0
    failures: int = 0
    opened_at: float | None = None
    probe: bool = False

    @property
    def state(self) -> str:
        if self.opened_at is None:
            return "closed"
        return "half_open" if time.monotonic() - self.opened_at >= self.cooldown else "open"

    def acquire(self) -> bool:
        if self.state == "open" or (self.state == "half_open" and self.probe):
            return False
        if self.state == "half_open":
            self.probe = True
        return True

    def success(self) -> None:
        self.failures = 0
        self.opened_at = None
        self.probe = False

    def failure(self) -> None:
        self.failures += 1
        if self.probe or self.failures >= self.threshold:
            self.opened_at = time.monotonic()
        self.probe = False

    def release(self) -> None:
        self.probe = False


def estimate_tokens(value) -> int:
    """Local reservation: four Latin characters/token, one non-ASCII/token.

    This intentionally includes JSON framing and schemas. It is an estimate,
    not a provider tokenizer; actual usage remains visible separately.
    """
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    non_ascii = sum(ord(char) > 127 for char in text)
    return max(1, non_ascii + math.ceil((len(text) - non_ascii) / 4))


def completion_usage(raw, messages, tools, message) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    measured = {key: max(0, int(value)) for key, value in raw.items()
                if key in {"prompt_tokens", "completion_tokens", "total_tokens"}
                and isinstance(value, (int, float)) and math.isfinite(value)}
    estimated = not all(key in measured for key in ("prompt_tokens", "completion_tokens"))
    prompt = measured.get("prompt_tokens", estimate_tokens({"messages": messages, "tools": tools}))
    output = measured.get("completion_tokens", estimate_tokens(message))
    return {"prompt_tokens": prompt, "completion_tokens": output,
            "total_tokens": max(measured.get("total_tokens", 0), prompt + output),
            "estimated": estimated}


class LLMClient:
    def __init__(self, config: LLMConfig, client: httpx.AsyncClient | None = None):
        self.config = config
        self.client = client or httpx.AsyncClient(follow_redirects=False, trust_env=False)
        self.breakers: dict[str, CircuitBreaker] = {}

    async def close(self) -> None:
        await self.client.aclose()

    async def complete(self, messages: list[dict], tools: list[dict],
                       emit: Callable[[str, dict], Awaitable[None]], *,
                       model: str | None = None, max_tokens: int | None = None) -> dict:
        if max_tokens is not None and (isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens <= 0):
            raise ValueError("max_tokens must be a positive integer.")
        key = self.config.resolve_key()
        if not key:
            raise ProviderError("No LLM API key configured. Set SVIOR_API_KEY (or ZHIPU_API_KEY / OPENAI_API_KEY), or llm.api_key in svior.json.")
        models = list(dict.fromkeys([model or self.config.model, *self.config.fallback_models]))[:8]
        last_error = "No LLM model is configured."
        for index, model in enumerate(models):
            breaker = self.breakers.setdefault(model, CircuitBreaker())
            before = breaker.state
            if not breaker.acquire():
                last_error = f"LLM circuit is open for {model}; retry after cooldown."
                await emit("breaker", {"model": model, "state": before})
                continue
            if before == "half_open":
                await emit("breaker", {"model": model, "state": "half_open"})
            await emit("llm_call", {"model": model, "degraded": index > 0})
            try:
                payload = {"model": model, "messages": messages,
                           "temperature": self.config.temperature, "stream": False}
                if max_tokens is not None:
                    payload["max_tokens"] = max_tokens
                if tools:
                    payload["tools"] = tools
                timeout = max(1.0, min(float(self.config.request_timeout), 300.0))
                url = self.config.base_url.rstrip("/") + "/chat/completions"
                # Streaming reads also cap unexpected HTML/errors or huge provider output.
                async with asyncio.timeout(timeout):
                    async with self.client.stream("POST", url, json=payload,
                                                  headers={"Authorization": f"Bearer {key}"},
                                                  timeout=timeout) as response:
                        body = bytearray()
                        async for chunk in response.aiter_bytes():
                            body.extend(chunk)
                            if len(body) > 2_000_000:
                                raise ProviderError("LLM response exceeded the 2 MB limit.")
                        if response.is_error:
                            quota = response.status_code in (402, 429)
                            # Some GLM quota failures arrive as HTTP 400.
                            if response.status_code == 400:
                                import json
                                try:
                                    code = str(json.loads(body).get("error", {}).get("code", ""))
                                    quota = code in {"1113", "1302", "1303", "insufficient_quota"}
                                except (ValueError, AttributeError, TypeError):
                                    pass
                            raise ProviderError(f"LLM request failed (HTTP {response.status_code}). Check endpoint, API key, model access, or account quota.", quota=quota, retryable=response.status_code >= 500)
                        import json
                        try:
                            data = json.loads(body)
                            choice = data["choices"][0]
                            finish_reason = choice.get("finish_reason")
                            message = choice["message"]
                            if not isinstance(message, dict):
                                raise ValueError("invalid message")
                            if not isinstance(message.get("content"), (str, type(None))):
                                raise ValueError("invalid content")
                            calls = message.get("tool_calls", [])
                            if not isinstance(calls, list) or len(calls) > 16:
                                raise ValueError("too many or invalid tool calls")
                            if not message.get("content") and not calls:
                                raise ValueError("empty response")
                        except (ValueError, KeyError, IndexError, TypeError):
                            raise ProviderError("LLM returned an invalid or empty completion.") from None
                breaker.success()
                if before != "closed":
                    await emit("breaker", {"model": model, "state": "closed"})
                usage = completion_usage(data.get("usage"), messages, tools, message)
                await emit("llm_result", {"model": model, "usage": usage, "degraded": index > 0})
                return {"message": message, "usage": usage, "model": model,
                        "finish_reason": finish_reason}
            except asyncio.CancelledError:
                breaker.release()
                raise
            except (httpx.HTTPError, TimeoutError, ProviderError) as exc:
                breaker.failure()
                await emit("breaker", {"model": model, "state": breaker.state, "failures": breaker.failures})
                error = exc if isinstance(exc, ProviderError) else ProviderError("LLM connection failed or timed out. Check llm.base_url and network access.")
                last_error = str(error)
                if error.quota:
                    await emit("quota", {"model": model, "degraded": True, "note": "Quota exhausted; trying fallback model."})
                elif isinstance(exc, ProviderError) and not error.retryable:
                    raise error from None
        raise ProviderError(last_error)
