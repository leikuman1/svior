"""Native OpenAI SDK client, SSE/JSON completion parsing, usage accounting, and circuit breaker."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import math
import time
from typing import Any, Callable

import httpx
import openai

from ..config import LLMConfig

DeltaHandler = Callable[[str, str], None]  # (text, channel: "content" | "reasoning")


@dataclass
class ParsedToolCall:
    """Normalized function tool call extracted from an OpenAI completion."""

    id: str
    name: str
    arguments_raw: str
    arguments: dict[str, Any] | None  # None when raw arguments are not a valid JSON object


@dataclass
class LLMCompletion:
    """Normalized assistant turn returned by ``LLMClient.complete``."""

    content: str = ""
    reasoning_content: str = ""
    tool_calls: list[ParsedToolCall] = field(default_factory=list)
    finish_reason: str | None = None
    usage: dict[str, Any] = field(default_factory=dict)

    def to_assistant_message(self, *, include_reasoning: bool = True) -> dict[str, Any]:
        """Serialize into an OpenAI wire assistant message for in-loop continuation."""
        msg: dict[str, Any] = {"role": "assistant", "content": self.content or None}
        if self.tool_calls:
            msg["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {"name": tc.name, "arguments": tc.arguments_raw},
                }
                for tc in self.tool_calls
            ]
        if include_reasoning and self.reasoning_content:
            msg["reasoning_content"] = self.reasoning_content
        return msg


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


def estimate_tokens(value: Any) -> int:
    """Conservative local reservation including JSON framing and schemas."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    non_ascii = sum(ord(char) > 127 for char in text)
    return max(1, non_ascii + math.ceil((len(text) - non_ascii) / 4))


def _nonneg_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return max(0, int(value))


def _normalize_provider_usage(raw_usage: dict | None) -> dict[str, Any]:
    """Normalize DeepSeek/Anthropic cache fields into OpenAI ``prompt_tokens_details``."""
    if not isinstance(raw_usage, dict):
        return {}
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
    return dict(raw_usage)


def extract_cache_tokens(raw_usage: dict | None, usage_metadata: dict | None = None) -> tuple[int, int]:
    """Extract ``(cached_read_tokens, cache_creation_tokens)`` across OpenAI, DeepSeek, and Anthropic schemas."""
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


def completion_usage(raw: dict | None, messages: list[dict], tools: list[dict], message: dict) -> dict[str, Any]:
    raw = raw if isinstance(raw, dict) else {}
    measured: dict[str, int] = {}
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


def provider_error(exc: BaseException) -> ProviderError:
    """Do not expose SDK exception text: it can contain provider bodies or keys."""
    status = getattr(exc, "status_code", None)
    body = getattr(exc, "body", None)
    code = body.get("code") if isinstance(body, dict) else None
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        code = body["error"].get("code", code)
    quota = status in (402, 429) or (
        status == 400 and str(code) in {"1113", "1302", "1303", "insufficient_quota"}
    )
    if status:
        return ProviderError(
            f"LLM request failed (HTTP {status}). Check endpoint, API key, model access, or account quota.",
            quota=quota,
            retryable=status >= 500,
        )
    return ProviderError(
        "LLM connection failed or timed out. Check llm.base_url and network access.",
        retryable=True,
    )


def _extract_reasoning(obj: dict[str, Any]) -> str:
    candidate = obj.get("reasoning_content")
    if not isinstance(candidate, str):
        candidate = obj.get("reasoning")
    return candidate if isinstance(candidate, str) else ""


def _parse_tool_call(raw_id: Any, raw_name: Any, raw_args: Any) -> ParsedToolCall:
    call_id = raw_id if isinstance(raw_id, str) else ""
    name = raw_name if isinstance(raw_name, str) else ""
    parsed: dict[str, Any] | None = None
    if isinstance(raw_args, dict):
        args_raw = json.dumps(raw_args, ensure_ascii=False)
        parsed = raw_args
    elif isinstance(raw_args, str):
        args_raw = raw_args
        try:
            decoded = json.loads(raw_args)
            if isinstance(decoded, dict):
                parsed = decoded
        except ValueError:
            parsed = None
    else:
        args_raw = ""
    return ParsedToolCall(id=call_id, name=name, arguments_raw=args_raw, arguments=parsed)


def _parse_json_completion(raw_json: Any) -> LLMCompletion:
    if not isinstance(raw_json, dict):
        raise ProviderError("LLM returned an invalid or empty completion.")
    choices = raw_json.get("choices") or []
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise ProviderError("LLM returned an invalid or empty completion.")
    choice = choices[0]
    message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
    raw_content = message.get("content")
    content = raw_content if isinstance(raw_content, str) else ""
    reasoning = _extract_reasoning(message)
    finish_reason = choice.get("finish_reason")
    raw_calls = message.get("tool_calls") or []
    tool_calls: list[ParsedToolCall] = []
    if isinstance(raw_calls, list):
        for tc in raw_calls:
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
            tool_calls.append(_parse_tool_call(tc.get("id"), fn.get("name"), fn.get("arguments")))
    usage = _normalize_provider_usage(raw_json.get("usage"))
    return LLMCompletion(
        content=content,
        reasoning_content=reasoning,
        tool_calls=tool_calls,
        finish_reason=finish_reason if isinstance(finish_reason, str) else None,
        usage=usage,
    )


class LLMClient:
    """Thin AsyncOpenAI wrapper owning shared httpx transport and circuit breaker state."""

    def __init__(self, config: LLMConfig, client: httpx.AsyncClient | None = None):
        self.config = config
        self.client = client or httpx.AsyncClient(follow_redirects=False, trust_env=False)
        self._owned_client = self.client
        self.breakers: dict[str, CircuitBreaker] = {}

    def _sdk(self) -> openai.AsyncOpenAI:
        timeout = max(1.0, min(float(self.config.request_timeout), 300.0))
        return openai.AsyncOpenAI(
            api_key=self.config.resolve_key(),
            base_url=self.config.base_url,
            timeout=timeout,
            max_retries=0,
            http_client=self.client,
        )

    async def complete(
        self,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        *,
        max_tokens: int | None = None,
        stream: bool = False,
        on_delta: DeltaHandler | None = None,
    ) -> LLMCompletion:
        """Execute one chat completion via official OpenAI SDK (SSE streaming or JSON)."""
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": self.config.temperature,
        }
        if tools:
            payload["tools"] = tools
        if max_tokens is not None:
            payload["max_completion_tokens"] = int(max_tokens)
        if stream:
            payload["stream"] = True
            if self.config.stream_usage:
                payload["stream_options"] = {"include_usage": True}

        sdk = self._sdk()
        try:
            raw_response = await sdk.chat.completions.with_raw_response.create(**payload)
        except openai.BadRequestError:
            # Some OpenAI-compatible gateways reject stream_options; retry once without it.
            if stream and "stream_options" in payload:
                fallback_payload = {k: v for k, v in payload.items() if k != "stream_options"}
                raw_response = await sdk.chat.completions.with_raw_response.create(**fallback_payload)
            else:
                raise

        content_type = raw_response.headers.get("content-type", "").lower()
        if not stream or "text/event-stream" not in content_type:
            await raw_response.http_response.aread()
            try:
                raw_json = raw_response.http_response.json()
            except ValueError:
                raise ProviderError("LLM returned an invalid or empty completion.") from None
            completion = _parse_json_completion(raw_json)
            if stream and on_delta is not None:
                if completion.reasoning_content:
                    on_delta(completion.reasoning_content, "reasoning")
                if completion.content:
                    on_delta(completion.content, "content")
            return completion

        return await self._consume_stream(raw_response, on_delta=on_delta)

    @staticmethod
    async def _consume_stream(raw_response: Any, *, on_delta: DeltaHandler | None = None) -> LLMCompletion:
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        finish_reason: str | None = None
        usage: dict[str, Any] = {}
        tc_acc: dict[int, dict[str, str]] = {}

        stream_response = raw_response.parse()
        async with stream_response as response:
            async for chunk in response:
                data = chunk if isinstance(chunk, dict) else chunk.model_dump()
                if isinstance(data.get("usage"), dict):
                    usage = _normalize_provider_usage(data["usage"])
                choices = data.get("choices") or []
                if not choices or not isinstance(choices[0], dict):
                    continue
                choice = choices[0]
                if isinstance(choice.get("finish_reason"), str):
                    finish_reason = choice["finish_reason"]
                delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}

                reasoning_piece = _extract_reasoning(delta)
                if reasoning_piece:
                    reasoning_parts.append(reasoning_piece)
                    if on_delta is not None:
                        on_delta(reasoning_piece, "reasoning")

                content_piece = delta.get("content")
                if isinstance(content_piece, str) and content_piece:
                    content_parts.append(content_piece)
                    if on_delta is not None:
                        on_delta(content_piece, "content")

                delta_calls = delta.get("tool_calls") or []
                if isinstance(delta_calls, list):
                    for pos, tc in enumerate(delta_calls):
                        if not isinstance(tc, dict):
                            continue
                        idx = tc.get("index")
                        slot_key = idx if isinstance(idx, int) else pos
                        slot = tc_acc.setdefault(slot_key, {"id": "", "name": "", "arguments": ""})
                        if isinstance(tc.get("id"), str) and tc["id"]:
                            slot["id"] += tc["id"]
                        fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                        if isinstance(fn.get("name"), str) and fn["name"]:
                            slot["name"] += fn["name"]
                        if isinstance(fn.get("arguments"), str) and fn["arguments"]:
                            slot["arguments"] += fn["arguments"]

        tool_calls = [
            _parse_tool_call(slot["id"], slot["name"], slot["arguments"])
            for _, slot in sorted(tc_acc.items())
        ]
        return LLMCompletion(
            content="".join(content_parts),
            reasoning_content="".join(reasoning_parts),
            tool_calls=tool_calls,
            finish_reason=finish_reason,
            usage=usage,
        )

    async def close(self) -> None:
        await self.client.aclose()
        if self._owned_client is not self.client:
            await self._owned_client.aclose()
