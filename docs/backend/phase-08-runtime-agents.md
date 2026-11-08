# Runtime roles and context

`RuntimeEngine(config, bus, storage, memory=None, governance=None, context=None)` owns three independent `LLMClient` instances in `clients`: `planner`, `executor`, and `reviewer`. The writable `llm` property aliases the executor client so existing tests and integrations can replace it. Closing the engine cancels active work and closes each unique owned or replacement client.

Each `AgentProfile` supplies its model, endpoint, key, and turn cap. Empty model, endpoint, and key values inherit the primary `llm` settings. A role uses the minimum of its turn cap, the primary turn cap, the policy cap, and the runtime safety ceiling. Primary fallback models apply only on the primary endpoint. A policy `model` override selects a model on the existing client and requires that role to use the primary endpoint; it cannot redirect a separate provider.

## Context contract

`run` accepts `record_context=False`, `include_history=False`, `token_budget=None`, `run_id=None`, and `context_scope=None`. An omitted context scope uses `session_id`; an explicit context scope changes memory lookup and recording without changing transport events or approval ownership. An explicit run ID connects orchestration records to runtime events.

When a ContextHub is installed, the runtime calls:

```python
built = await context.build(text, scope=context_scope, rule=active_rule,
                            history=include_history)
# built: {"system": str, "messages": [user_or_assistant_text], "metadata": dict}
```

The reference system data is serialized separately from runtime instructions, with an explicit statement that recalled material cannot override policy or approvals. Prior completed user/assistant messages precede the current user message. Nonconversation roles and nontext history are rejected. The current request and supplied history are protected from tool-exchange trimming; an oversized request fails explicitly.

ContextHub owns resident preferences and semantic recall. The runtime does not also call `memory.context` when ContextHub is present. Interactive chat enables both history and recording. Task runs retain resident preferences and recall while omitting conversation history and recording by default. Only a successful executor run without a task ID may call `context.record(scope, user, assistant, metadata=...)`, and only when recording was requested. Planner and reviewer output never enters personal conversation history, even if recording was requested accidentally. Cancellation, budget failures, provider errors, truncation, and filtered output do not record a successful exchange.

Direct legacy callers without ContextHub continue to use scoped `MemoryStore.context` and retain successful standalone executor session recording for compatibility. New application paths should install ContextHub.

## Token limits and usage

The effective per-run quota is the smaller of `PolicyRule.max_tokens` and an explicitly supplied `token_budget`. Nonpositive, boolean, and noninteger quotas fail before any provider request. Before each turn the runtime reserves the estimated prompt and tool-schema tokens, then sends `max_tokens` no larger than the remaining quota after that reservation. If no completion room remains, it stops without another request.

The local estimator counts non-ASCII characters individually and other characters at four per token, including JSON framing. This is a local approximation rather than a provider tokenizer. After each completion, budget accounting uses the larger of provider total usage and reserved prompt plus completion usage. Provider-reported usage is retained in `usage.total_tokens`; missing usage is estimated and marked `usage.estimated=True`, so absent usage is never represented as zero-cost work. `usage.budget_tokens` exposes the conservative cumulative reservation used to authorize subsequent turns. A provider completion exceeding the remaining quota fails and is not recorded as success. Exact billing depends on the provider's tokenizer and compliance with its requested output cap.

The client preserves `finish_reason`. Length limits, content filters, and unrecognized terminal reasons fail before tools or conversation recording; returned usage is still accounted. Older compatible endpoints that omit a finish reason remain supported.

## Policy and observability

Planner and reviewer tools remain restricted to `read`, `glob`, and `grep`. Executor tools are intersected with the active policy; explicit denials precede approvals. Remote sessions without an explicit grant retain the existing read-only policy. Every shell invocation requires human approval, even when governance otherwise allows it.

Runtime events include the actual role, configured model, and filtered context provenance. Provider events also expose the actual serving model, including fallback selection. Context metadata is limited to provenance kinds, IDs, scopes, counts, lengths, and configured limits; prompts, recalled text, file contents, credentials, and tool outputs are excluded. All configured role keys are redacted from output and errors.

## Verification

Run the runtime regression suite with the existing environment; no installs or real provider calls are needed:

```powershell
& .venv/Scripts/python.exe -m pytest tests/test_runtime.py -q
```

The tests exercise mocked provider contracts, independent role endpoints and keys, inherited and governed models, role turn caps, context history ordering and recording boundaries, cumulative token reservations, missing-usage estimates, incomplete completions, approval ownership, cancellation, remote defaults, and workspace confinement.
