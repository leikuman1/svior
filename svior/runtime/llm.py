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
import openai
from langchain_core.messages import AIMessageChunk, BaseMessageChunk
from langchain_core.outputs import ChatGenerationChunk
from langchain_openai import ChatOpenAI
from langchain_openai.chat_models.base import (
    _astream_with_chunk_timeout,
    _handle_openai_api_error,
    _handle_openai_bad_request,
)
from deepagents.profiles import (GeneralPurposeSubagentProfile, HarnessProfile,
                                 register_harness_profile)

from ..config import LLMConfig


# A distinct harness provider avoids changing other OpenAI agents in this process.
# Runtime supplies a metered summarizer and a run-local StateBackend.
register_harness_profile("svior", HarnessProfile(
    general_purpose_subagent=GeneralPurposeSubagentProfile(enabled=False)))


def _normalize_provider_usage(raw_usage: dict | None) -> dict | None:
    """Normalize DeepSeek/Anthropic cache fields into OpenAI prompt_tokens_details."""
    if not isinstance(raw_usage, dict):
        return raw_usage
    cached = raw_usage.get("prompt_cache_hit_tokens")
    if cached is None:
        cached = raw_usage.get("cache_read_input_tokens")
    details = raw_usage.get("prompt_tokens_details")
    if cached is not None and not (isinstance(details, dict) and details.get("cached_tokens") is not None):
        normalized = dict(raw_usage)
        merged_details = dict(details) if isinstance(details, dict) else {}
        merged_details["cached_tokens"] = cached
        normalized["prompt_tokens_details"] = merged_details
        return normalized
    return raw_usage


def _build_chunk_from_json_completion(model: ChatOpenAI, raw_json: dict) -> ChatGenerationChunk:
    """Convert a non-streaming OpenAI JSON payload into a single ChatGenerationChunk."""
    if isinstance(raw_json, dict) and isinstance(raw_json.get("usage"), dict):
        raw_json = {**raw_json, "usage": _normalize_provider_usage(raw_json["usage"])}
    chat_result = model._create_chat_result(raw_json)
    generation = chat_result.generations[0]
    message = generation.message
    raw_choices = raw_json.get("choices") or []
    raw_message = raw_choices[0].get("message", {}) if raw_choices else {}
    raw_tool_calls = raw_message.get("tool_calls") or []
    tool_call_chunks = [
        {
            "name": (tc.get("function") or {}).get("name"),
            "args": (tc.get("function") or {}).get("arguments", ""),
            "id": tc.get("id"),
            "index": idx,
            "type": "tool_call_chunk",
        }
        for idx, tc in enumerate(raw_tool_calls)
    ]
    additional_kwargs = dict(message.additional_kwargs)
    additional_kwargs.pop("tool_calls", None)
    chunk_message = AIMessageChunk(
        content=message.content,
        additional_kwargs=additional_kwargs,
        response_metadata=dict(message.response_metadata),
        usage_metadata=getattr(message, "usage_metadata", None),
        tool_call_chunks=tool_call_chunks,
    )
    return ChatGenerationChunk(
        message=chunk_message,
        generation_info=dict(generation.generation_info or {}),
    )


class SviorChatOpenAI(ChatOpenAI):
    def _get_ls_params(self, stop=None, **kwargs):
        return {**super()._get_ls_params(stop=stop, **kwargs), "ls_provider": "svior"}

    async def _astream(self, messages, stop=None, run_manager=None, *, stream_usage=None, **kwargs):
        """Stream SSE chunks from OpenAI-compatible endpoints, with JSON fallback."""
        kwargs["stream"] = True
        use_stream_usage = self._should_stream_usage(stream_usage, **kwargs)
        if use_stream_usage:
            kwargs["stream_options"] = {"include_usage": use_stream_usage}
        payload = self._get_request_payload(messages, stop=stop, **kwargs)
        default_chunk_class: type[BaseMessageChunk] = AIMessageChunk

        try:
            raw_response = await self.async_client.with_raw_response.create(**payload)
        except openai.BadRequestError as exc:
            # Some OpenAI-compatible gateways reject stream_options; retry once without it.
            if use_stream_usage and "stream_options" in payload:
                fallback_payload = {k: v for k, v in payload.items() if k != "stream_options"}
                try:
                    raw_response = await self.async_client.with_raw_response.create(**fallback_payload)
                except openai.BadRequestError as retry_exc:
                    _handle_openai_bad_request(retry_exc)
                    raise
                except openai.APIError as retry_exc:
                    _handle_openai_api_error(retry_exc)
                    raise
            else:
                _handle_openai_bad_request(exc)
                raise
        except openai.APIError as exc:
            _handle_openai_api_error(exc)
            raise

        content_type = raw_response.headers.get("content-type", "").lower()
        if "text/event-stream" not in content_type:
            await raw_response.http_response.aread()
            raw_json = raw_response.http_response.json()
            generation_chunk = _build_chunk_from_json_completion(self, raw_json)
            if run_manager and generation_chunk.text:
                await run_manager.on_llm_new_token(generation_chunk.text, chunk=generation_chunk)
            yield generation_chunk
            return

        try:
            stream_response = raw_response.parse()
            async with stream_response as response:
                is_first_chunk = True
                async for chunk in _astream_with_chunk_timeout(
                    response,
                    self.stream_chunk_timeout,
                    model_name=self.model_name,
                ):
                    if not isinstance(chunk, dict):
                        chunk = chunk.model_dump()
                    if isinstance(chunk.get("usage"), dict):
                        chunk = {**chunk, "usage": _normalize_provider_usage(chunk["usage"])}
                    # Extract reasoning deltas (e.g. DeepSeek reasoning_content) for
                    # live UI display ONLY — never appended to AIMessage.content or history.
                    reasoning_piece = ""
                    raw_choices = chunk.get("choices") or []
                    if raw_choices and isinstance(raw_choices[0], dict):
                        raw_delta = raw_choices[0].get("delta")
                        if isinstance(raw_delta, dict):
                            candidate = raw_delta.get("reasoning_content")
                            if not isinstance(candidate, str):
                                candidate = raw_delta.get("reasoning")
                            if isinstance(candidate, str):
                                reasoning_piece = candidate
                    generation_chunk = self._convert_chunk_to_generation_chunk(
                        chunk,
                        default_chunk_class,
                        {},
                    )
                    if generation_chunk is None:
                        if not reasoning_piece:
                            continue
                        generation_chunk = ChatGenerationChunk(
                            message=default_chunk_class(content=""),
                            generation_info={"reasoning_content": reasoning_piece},
                        )
                    elif reasoning_piece:
                        gen_info = dict(generation_chunk.generation_info or {})
                        gen_info["reasoning_content"] = reasoning_piece
                        generation_chunk.generation_info = gen_info
                    default_chunk_class = generation_chunk.message.__class__
                    logprobs = (generation_chunk.generation_info or {}).get("logprobs")
                    if run_manager:
                        await run_manager.on_llm_new_token(
                            generation_chunk.text,
                            chunk=generation_chunk,
                            logprobs=logprobs,
                        )
                    is_first_chunk = False
                    yield generation_chunk
        except openai.BadRequestError as exc:
            _handle_openai_bad_request(exc)
        except openai.APIError as exc:
            _handle_openai_api_error(exc)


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


def _nonneg_int(value) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return max(0, int(value))


def extract_cache_tokens(raw_usage: dict | None, usage_metadata: dict | None = None) -> tuple[int, int]:
    """Extract (cached_read_tokens, cache_creation_tokens) across OpenAI, DeepSeek, and LangChain schemas."""
    raw = raw_usage if isinstance(raw_usage, dict) else {}
    meta = usage_metadata if isinstance(usage_metadata, dict) else {}
    prompt_details = raw.get("prompt_tokens_details") if isinstance(raw.get("prompt_tokens_details"), dict) else {}
    input_details = meta.get("input_token_details") if isinstance(meta.get("input_token_details"), dict) else {}

    read_candidates = [
        raw.get("cached_tokens"),
        prompt_details.get("cached_tokens"),
        raw.get("prompt_cache_hit_tokens"),
        raw.get("cache_read_input_tokens"),
        input_details.get("cache_read"),
        input_details.get("priority_cache_read"),
        input_details.get("flex_cache_read"),
    ]
    create_candidates = [
        raw.get("cache_creation_tokens"),
        prompt_details.get("cache_write_tokens"),
        raw.get("cache_creation_input_tokens"),
        input_details.get("cache_creation"),
        input_details.get("priority_cache_creation"),
        input_details.get("flex_cache_creation"),
    ]
    cached_read = next((v for item in read_candidates if (v := _nonneg_int(item)) is not None), 0)
    cached_create = next((v for item in create_candidates if (v := _nonneg_int(item)) is not None), 0)
    return cached_read, cached_create


def completion_usage(raw, messages, tools, message) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    measured = {}
    for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
        val = _nonneg_int(raw.get(key))
        if val is not None:
            measured[key] = val
    estimated = not all(key in measured for key in ("prompt_tokens", "completion_tokens"))
    prompt = measured.get("prompt_tokens", estimate_tokens({"messages": messages, "tools": tools}))
    output = measured.get("completion_tokens", estimate_tokens(message))
    cached_read, cached_create = extract_cache_tokens(raw, raw)
    cached_read = min(cached_read, prompt) if prompt > 0 else 0
    hit_ratio = round(cached_read / prompt, 4) if prompt > 0 else 0.0
    return {
        "prompt_tokens": prompt,
        "completion_tokens": output,
        "total_tokens": max(measured.get("total_tokens", 0), prompt + output),
        "cached_tokens": cached_read,
        "cache_creation_tokens": cached_create,
        "cache_hit_ratio": hit_ratio,
        "estimated": estimated,
    }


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

    def model(self, name: str, *, streaming: bool = False):
        return SviorChatOpenAI(model=name, base_url=self.config.base_url,
            api_key=self.config.resolve_key(), temperature=self.config.temperature,
            timeout=max(1.0, min(float(self.config.request_timeout), 300.0)),
            max_retries=0, http_async_client=self.client, use_responses_api=False,
            stream_usage=bool(self.config.stream_usage), streaming=streaming,
            # The async transport is svior's own (trust_env=False); opting out
            # of keepalive injection keeps the default sync client proxy-neutral
            # instead of warning about shadowed system proxies.
            http_socket_options=())

    async def close(self) -> None:
        await self.client.aclose()
        if self._owned_client is not self.client:
            await self._owned_client.aclose()
