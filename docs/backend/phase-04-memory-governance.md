# Phase 04 — Memory and governance

## Implemented contract

`MemoryStore(storage, bus=None, embedder=None)` uses the shared asynchronous SQLite storage API. `add`, `recall`, `context`, `remember_session`, `summarize_task`, `revoke`, `list`, and `bind_file` are asynchronous. Memory events include the operation, record ID, layer and scope, without copying content into the event bus.

`add(content, layer=MemoryLayer.semantic_fact, scope='global', meta=None)` rejects empty content and invalid scopes. Deduplication uses a deterministic SHA-256 ID over the exact scope, layer and normalized content (case-folded and whitespace-normalized). File bindings additionally include their path and content hash. The first active record wins; adding a duplicate does not overwrite metadata or extend its lifetime. The per-store lock serializes concurrent additions. The deterministic ID also prevents duplicate rows across store instances, though concurrent writers can replace metadata for an identical ID; this is not a distributed compare-and-set contract.

`recall(query, scope='global', layers=None, limit=8)` only returns records in the exact supplied scope. It never includes global records in another scope or expands one user's scope into another. `layers=None` permits all layers; `layers=[]` permits none. Unrelated queries return no records. The storage FTS API has a global candidate limit; memory filters its results to eligible IDs before scoring. A bounded FTS candidate set can reduce FTS recall in a large shared database, while the lexical path still evaluates all records in the requested scope.

The built-in retrieval method is explicitly labelled `fts+lexical_fallback`. It combines FTS membership with Unicode word and character-bigram cosine similarity. This is a local lexical approximation, not a learned semantic model. Chinese substring matches are supported by the character features. Callers may inject a synchronous or asynchronous `embedder(text)` or `embedder.embed(text)` returning a finite numeric vector. Valid embeddings add cosine similarity; unavailable or invalid embeddings degrade to local retrieval. No network embedding client is created by memory. Synchronous embedding and ranking work runs in worker threads. The retrieval method and score appear in returned metadata but are not persisted into the record.

Ranking applies the base record weight and a 90-day age half-life. Results deduplicate normalized content across layers, respect the result limit, and update hit counters through storage. The current implementation scans scoped records and, when embeddings are enabled, loads the storage embedding collection before filtering by eligible IDs. It is intended for a local SQLite deployment; it is not a vector index. An injected embedder receives only the query and newly added content supplied to that store.

`context(query, scope, layers=None, max_chars=6000)` returns bounded reference text with layer, record ID and retrieval-method annotations. It labels the lexical fallback and instructs the consumer to treat memory as reference data. It returns an empty string for no results or a nonpositive budget. This annotation does not replace the runtime's prompt and tool-policy boundaries.

`remember_session(session_id, text, scope='global')` stores session text under the supplied session ID when the scope is omitted/defaulted, to avoid publishing transcripts globally. Runtime callers should always pass the channel scope explicitly. `summarize_task(task_id, summary, scope='global')` stores a task summary in its explicit scope. No model-generated summarization is performed by these helpers.

`list(layer=None, scope=None)` returns active records. Omitting scope deliberately enables administrative enumeration across all scopes; this must not be exposed directly to untrusted channel callers. `revoke(mem_id)` hard-deletes the record, its embedding and its FTS entry through the storage delete trigger. It is an internal administrative operation; the caller must authorize the record ID.

## TTL and file context

Metadata may contain `ttl_seconds` (converted to an absolute `expires_at`) or `expires_at` (Unix seconds). Expired and metadata-revoked entries are hidden from listing and retrieval. Expiry filtering does not physically delete expired content; `revoke` does. Re-adding expired content creates a fresh active row with the same deterministic ID.

`bind_file(path, scope, ttl_seconds=3600)` reads a UTF-8 snapshot and stores `meta.file_binding` with an absolute path, exact scope, SHA-256 and finite expiry. Listing and retrieval re-read the file hash outside the event loop. A changed, missing, expired or revoked file binding cannot enter new recalled context. Retrieval re-reads record existence and revalidates bindings after optional embedding work as well, so a revocation during that wait invalidates already loaded candidates. Hash checking reflects the observed file version, not a filesystem lock against subsequent edits. File authorization belongs to the calling tool policy; this helper is not a path sandbox. Full file snapshots and hashing incur I/O proportional to file size.

## Governance

`Governance(config: GovernanceConfig, bus=None)` exposes synchronous `rule_for`, `decide`, `inbound_allowed`, `session_id_for`, and `scope_for` (`memory_scope` is an alias).

Rules resolve in order: explicit session, sender user, group, default. Both `group:123` and `group:g:123` select the same group. QQ callers must pass explicit `qq:g:<id>` or `qq:u:<id>` session namespaces. The scope helper derives those from normalized channel messages; local messages use `local:<chat_id>` (normally `local:desktop`). Legacy chat IDs prefixed `g:`/`u:` are also recognized as remote. A raw numeric chat ID without a QQ session namespace is ambiguous, so runtime integration must use the helper.

Local sessions use the configured default rule, whose standard configuration allows file tools and requires approval for `bash`. A QQ chat without an explicit matching user, group or session rule is restricted to `read`, `glob`, and `grep`, retaining any configured denies and rate limit, and disables task spawning. A broad default rule is not an implicit remote capability grant. Explicit matching rules can grant capabilities and task spawning.

`decide(tool_name, rule)` returns the shared `Decision` enum. A denied tool always wins; a tool absent from `allowed_tools` is denied, even if it appears in `approval_tools`. Allowed tools requiring approval return `Decision.approval`; other allowed tools return `Decision.allow`. Spawn tool aliases (`spawn`, `spawn_task`, `task_spawn`) also require `allow_task_spawn`. Tool registration and execution must independently enforce these decisions, and orchestration must check `allow_task_spawn` for task creation paths outside a tool invocation.

`inbound_allowed(message)` uses a sliding 60-second monotonic-clock window keyed by the channel session namespace. Group senders share the group quota, private users have separate quotas, and local channels do not collide with QQ IDs. Only accepted messages consume quota. A nonpositive quota rejects inbound traffic. Idle buckets are cleaned on inbound traffic. Rate limiting is process-local and resets on restart; it does not implement persistent deduplication or the channel adapter's group/user allowlists. Rejected traffic emits an optional governance log event without message content.

## Verification

`tests/test_memory_governance.py` exercises exact scope isolation, absence of implicit global context, layer filtering, normalized and concurrent deduplication, expiration/re-addition, hard revocation and FTS removal, lexical fallback labels and Chinese matches, optional cosine retrieval and offline degradation, age decay, context character budgets, session/task metadata, file hash/expiry/deletion checks, policy deny precedence, local versus remote defaults, selector aliases, explicit spawning, and sliding-window isolation. All tests run against temporary local SQLite databases and require no network service.

Run with the project's development environment:

```sh
uv run --extra dev pytest tests/test_memory_governance.py -q
```
