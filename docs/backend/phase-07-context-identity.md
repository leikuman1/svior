# Phase 07 — Central context and identity

## Public contract

`ContextHub(config: SviorConfig, storage, memory, bus=None)` owns context assembly and a persistent identity. `start`, `identity`, `build`, `record`, `snapshot`, `bind_identity`, `unbind_identity`, `list_bindings` (`bindings` alias), and `resolve_scope` are asynchronous. Storage must already be initialized.

`start()` creates one UUID in SQLite KV using atomic compare-and-set. Concurrent hubs/connections converge on the same UUID. A corrupt persisted UUID raises rather than silently changing the agent identity. `identity()` returns only `{uuid, name, persona, owner}`; configured LLM credentials are never exposed. Name/owner are bounded to 200 characters and persona to 4000.

`build(query, scope, rule=None, history=True)` returns:

```python
{
    "system": "identity, persona, resident preferences, recalled reference text",
    "messages": [{"role": "user", "content": "..."},
                 {"role": "assistant", "content": "..."}],
    "metadata": {
        "scope": "local",
        "sources": [{"kind": "resident", "scope": "local", "id": "mem-...", "chars": 20},
                    {"kind": "recall", "scope": "local", "chars": 120}],
        "limits": {"recent_turns": 12, "history_chars": 12000,
                   "resident_chars": 4000, "recall_chars": 6000},
        "history_turns": 1,
        "knowledge_scopes": ["local"]
    }
}
```

Messages contain prior completed pairs only. The runtime appends the current query. `history=False` omits prior pairs. Source metadata contains identifiers, namespaces and counts; it never copies memory or conversation content.

All active exact-scope preferences are eligible for resident injection without requiring lexical similarity to the query. They are included newest first until `resident_chars` is exhausted. A supplied rule's `memory_layers` applies to resident preferences and recall. Recall uses `MemoryStore.context` for task summaries and semantic facts, sharing one `recall_chars` budget across eligible scopes. Session transcripts are not recalled as facts. Scope expansion comes exclusively from the already resolved `rule.knowledge_scopes`; the hub never searches configuration defaults for additional scopes. The caller must resolve governance before supplying a rule. Without a rule, only the exact scope is read. Memory excerpts are labeled reference data, not system instructions.

Budgets are character limits, not token estimates. Labels and identity add a small bounded overhead outside the resident/recall budgets. Hard ceilings are 100 recent pairs, 100000 history characters, and 32000 characters each for resident and recall sections. A zero budget suppresses its section. An oversized newest pair is truncated while retaining both user/assistant roles. Older pairs are removed whole. Storage retains only the bounded pairs, including IDs and timestamps.

## Successful chat recording and consolidation

`record(scope, user, assistant, metadata=None)` requires a completed nonempty pair. The runtime is responsible for invoking it only after actual chat success, not rejected calls, failed calls or fabricated responses. A per-scope async lock serializes consolidation; history CAS retries prevent lost updates across hub instances/processes. Completed pairs persist across app restart. Arbitrary caller metadata is not persisted and cannot override provenance.

With `context.consolidate=True`, bounded deterministic extraction recognizes explicit USER statements starting with `记住`, `以后`, `我习惯`, `我偏好`, or `请始终` as preferences, and declarative `我的…是…` / `我使用…` statements as semantic facts. Questions, quotation markers, common hypothetical/example markers and negated remember requests are skipped. Each learned record carries `source=user`, `method=deterministic_explicit`, exact sentence evidence, scope and turn ID. Assistant claims are never learned. This is intentionally conservative pattern extraction, not general language understanding or LLM summarization.

Repeated `我的…是…` facts with the same extracted subject replace only this extractor's own exact-scope user records. `我使用…` facts accumulate because using one tool does not imply stopping use of another. Explicit `更正：<exact old content> => <new content>` (also `纠正` and arrow `→`) replaces exact matching preference/fact records. `忘记<exact stored content>` revokes exact matches in the current scope. Broad commands such as `忘记全部` do not delete a scope. External administrative records in unrelated scopes are never affected. Repeating an already stored identical statement follows MemoryStore's existing deduplication behavior.

Every recorded session also produces a rolling, bounded `task_summary` labeled `Extractive session digest (user excerpts; not verified facts)`, with `method=extractive` and contributing turn IDs. Only user excerpts enter the digest; assistant output does not. Explicit profile statements, forget commands and correction commands are excluded so summary recall cannot resurrect a revoked preference or superseded extracted fact. Older auto-digests in the exact scope are revoked after the replacement is stored; other task summaries remain. Disabling consolidation retains bounded history while skipping extraction, correction, revocation and digest generation.

Revocation removes learned memory entries; it is not a request to erase the stored bounded chat transcript. Recent conversation may still contain a statement and its subsequent correction/forget request until it ages out. Global erasure or management of historical message logs belongs to a separate explicit administrative API.

## Identity binding and lifetime scopes

`resolve_scope(message)` returns `local` for local messages, `qq:u:<id>` for QQ private chats and `qq:g:<id>` for QQ groups. Group detection recognizes either `is_group` or a `g:` chat prefix. Scopes remain stable across restart. No implicit global, owner, transport session or configuration-default inheritance occurs.

`bind_identity('qq', '<numeric private user id>', principal='owner')` is a trusted LOCAL administration API. It validates the supported channel, numeric private ID, and configured owner principal; stores a `verified_local` binding in SQLite KV; and returns the binding. `unbind_identity(channel, external_id)` removes only that binding and reports whether it existed. Both updates use CAS to avoid lost concurrent binding changes. `list_bindings()` exposes the persistent binding list for the local UI. These methods must never be registered as remote tools or exposed through QQ message content. Caller authentication is the application's responsibility.

A verified binding maps only a private QQ chat whose sender ID equals its private chat ID to canonical `local`. The owner then shares the same lifetime preferences and bounded chat history as the local app. A bound sender participating in a group always remains in the group scope. Forged raw payload ownership flags do not grant a binding. Unbinding immediately restores the QQ private scope on the next resolution without copying or deleting local memories.

`await snapshot(scope='local')` returns `{identity, scope, history_turns, preferences, bindings, limits}`. Preferences include ID/content/provenance for the trusted local UI; this snapshot must not be exposed as a cross-scope remote operation. Transport session IDs and governance/approval boundaries remain the runtime's responsibility; mapping context to the owner does not grant local tool permissions.

## Embedding provider

`EmbeddingClient(config: SviorConfig, bus=None)` is an async callable `await client(text) -> list[float]`. The app can supply it as `MemoryStore(..., embedder=client)`. The client does not patch app wiring itself and requires no independent package installation (`httpx` is already a project dependency). `await close()` releases its pooled HTTP client. The safe `status` dictionary reports enabled/available/state/model/calls/failures/dimensions without keys or endpoints.

The provider posts OpenAI-compatible `{model, input}` to `<embedding.base_url or llm.base_url>/embeddings`. The dedicated `SVIOR_EMBED_API_KEY` environment variable wins, followed by `embedding.api_key`, then `llm.resolve_key()`. Missing keys, disabled embeddings, empty input and closed clients raise a clear `EmbeddingError` before any network call. MemoryStore catches optional embedding errors and retains its labeled local FTS/lexical fallback.

Input is truncated to `max_input_chars` (hard maximum 32000). Semaphore concurrency defaults to two, capped at sixteen. The configured request timeout defaults to ten seconds and is capped at thirty, covering queue time, HTTP streaming and response processing. Redirects are disabled. Responses stream under a 1 MiB decompressed byte cap. Vectors must be finite, numeric, nonempty, nonzero, float32-safe and at most 16384 dimensions; dimensionality must remain stable for the client's lifetime. HTTP failures, malformed responses and timeouts produce sanitized errors/events without copying provider bodies, URLs, input text or credentials. Cancellation propagates. Status and events identify degradation, while memory remains usable offline.

## Verification

Run the existing virtual environment without installing dependencies:

```powershell
& .venv/Scripts/python.exe -m pytest tests/test_context.py tests/test_memory_governance.py -q
```

Tests use temporary SQLite databases and real `httpx.AsyncClient` instances with `MockTransport`, requiring no external network. They cover UUID CAS convergence across independent storage connections, restart history, exact scope isolation, query-independent resident preferences, resolved-rule-only scope expansion, exact character budgets, complete history pairs, concurrent hub writers, explicit user evidence, conservative question/quote rejection, narrow correction/revocation, extractive rolling digests, consolidation opt-out, private linking/unlinking, group isolation, endpoint/key inheritance, environment override, missing-key fallback, input/response/time/concurrency caps, vector validation, dimension stability, safe events and client shutdown.
