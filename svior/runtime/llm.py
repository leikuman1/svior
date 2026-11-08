"""LangChain model configuration and provider failure classification.

The OpenAI SDK owns the wire protocol. This module only supplies role-specific
models, transport injection, local token estimates and circuit breaker state.
"""
from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass

import httpx
from langchain_openai import ChatOpenAI
from deepagents.profiles import (GeneralPurposeSubagentProfile, HarnessProfile,
                                 register_harness_profile)

from ..config import LLMConfig


# A distinct harness provider avoids changing other OpenAI agents in this process.
# Runtime supplies a metered summarizer and a run-local StateBackend.
register_harness_profile("svior", HarnessProfile(
    general_purpose_subagent=GeneralPurposeSubagentProfile(enabled=False)))


class SviorChatOpenAI(ChatOpenAI):
    def _get_ls_params(self, stop=None, **kwargs):
        return {**super()._get_ls_params(stop=stop, **kwargs), "ls_provider": "svior"}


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
    """Conservative local reservation including JSON framing and schemas."""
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


def provider_error(exc) -> ProviderError:
    """Do not expose SDK exception text: it can contain provider bodies or keys."""
    status = getattr(exc, "status_code", None)
    body = getattr(exc, "body", None)
    code = body.get("code") if isinstance(body, dict) else None
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        code = body["error"].get("code", code)
    quota = status in (402, 429) or (status == 400 and str(code) in
             {"1113", "1302", "1303", "insufficient_quota"})
    if status:
        return ProviderError(f"LLM request failed (HTTP {status}). Check endpoint, API key, model access, or account quota.",
                             quota=quota, retryable=status >= 500)
    return ProviderError("LLM connection failed or timed out. Check llm.base_url and network access.", retryable=True)


class LLMClient:
    def __init__(self, config: LLMConfig, client: httpx.AsyncClient | None = None):
        self.config = config
        self.client = client or httpx.AsyncClient(follow_redirects=False, trust_env=False)
        self._owned_client = self.client
        self.breakers: dict[str, CircuitBreaker] = {}

    def model(self, name: str):
        return SviorChatOpenAI(model=name, base_url=self.config.base_url,
            api_key=self.config.resolve_key(), temperature=self.config.temperature,
            timeout=max(1.0, min(float(self.config.request_timeout), 300.0)),
            max_retries=0, http_async_client=self.client, use_responses_api=False,
            stream_usage=False,
            # The async transport is svior's own (trust_env=False); opting out
            # of keepalive injection keeps the default sync client proxy-neutral
            # instead of warning about shadowed system proxies.
            http_socket_options=())

    async def close(self) -> None:
        await self.client.aclose()
        if self._owned_client is not self.client:
            await self._owned_client.aclose()
