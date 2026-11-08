# Phase 09: durable event orchestration

The orchestrator is a persisted stage machine. A worker dequeues one `(task_id, generation, phase)` entry, obtains a TTL lease, invokes exactly one role, and saves its completion. It releases the lease before the scheduler consumes that completion and queues the successor. Planner, executor, and reviewer remain separate runtime calls and clients; they no longer share a sequential worker pipeline.

## Public contract

`Orchestrator(storage, bus, executor, workspace_root, workers=2, queue_size=32, **existing_options)` retains `start()`, `stop()`, `submit(goal, title, acceptance, origin, session_id, workspace)`, `cancel(task_id)` and `takeover(task_id)`. `await task_details(task_id)` returns a dictionary containing the task, runs, persisted stages, current phase/status/generation/attempt, workspace, and retention metadata; an unknown task returns `{}`.

The injected async executor receives `text`, `session_id`, `task_id`, `workspace`, `cancel_event`, and `role`. If its callable signature accepts `run_id` or arbitrary keyword arguments, the persisted attempt run ID is also forwarded. Existing executors with the six original keyword parameters remain compatible. Results use `ok`, `output`, `usage`, and `artifacts`; provider absence, malformed results, and exceptions remain failures rather than synthesized success. The app wrapper owns total task token budget enforcement and cancellation; no provider/model configuration changes belong here.

Callers may set `origin.expected_artifacts` to a list of workspace-relative paths. These are mandatory independently of what the planner or executor declares. The orchestrator unions all three sources before checking real files, freshness, traversal/symlink containment, sizes, and SHA-256 hashes.

## Durable control and events

`orch:state:<task_id>` in `Storage.kv` contains versioned control metadata:

- `generation`, `attempt`, `phase` (`planner`, `executor`, `reviewer`), and `status` (`pending`, `running`, `completed`, `terminal`).
- `stages`, keyed by `<attempt>:<role>`, with timestamps, run ID, owner, output/result, usage, parsed plan, and executor artifact evidence.
- A pending `outbox` action, attempt run ID/start timestamp, terminal decision, and retained workspace metadata.

Every update uses `kv_compare_set` against the exact previously read value. A stale queue entry or result cannot overwrite a newer generation. Each attempt has one Run containing its role snapshots, plan, artifact evidence, and aggregate usage; all role attempts remain inspectable in the task control record.

The progression is:

1. Persist task and initial pending planner record with `task.created` outbox action.
2. Persist and publish `EventKind.task_created` with `action=task.created`; admit the initial stage to the bounded queue.
3. A worker saves a role's complete result plus `<role>.completed` outbox action, then releases its stage lease.
4. The scheduler persists/publishes that completion, acknowledges its outbox entry, and consumes the saved result to select the next phase, bounded rework, or terminal decision.
5. The next phase receives a new generation and is queued for another one-role worker dequeue.

Shared `EventKind` values are unchanged: role progress uses `EventKind.lifecycle`, `component=orchestrator`, and `action=planner.completed`, `executor.completed`, or `reviewer.completed`. Payloads include phase, generation, attempt, and deterministic `event_key=<task_id>:<generation>:<action>`. Task-state, artifact, and takeover events retain their existing vocabulary.

The scheduler subscribes to task-created and orchestration lifecycle events as wakeups. It also reconciles durable state every 200 ms, so dropped bus notifications and a full in-memory queue cannot strand a saved stage. Recovery scans nonterminal tasks independently of terminal history, oldest first. Recovered stages wait for queue capacity rather than failing due to overflow. New submissions still get an explicit `task queue full` failure if initial admission is full.

Events are appended before bus publication and carry their assigned event ID. The event append and outbox acknowledgement are separate SQLite commits, so a crash between them may repeat a progress notification. Consumers must tolerate duplicate `event_key` values. Phase/generation checks and persisted completed stage results prevent duplicate notifications from invoking a role again. This is durable at-least-once notification with stage idempotency, not an exactly-once external effects guarantee.

## Leases, cancellation, and recovery

A worker uses a unique owner token for each dequeue. The lease spans one role, renews at no more than one third of its TTL, and is validated again before committing completion. Expired owners cannot renew themselves. Malformed lease expiration values are claimable rather than crashing recovery. Reconciliation skips live foreign leases and revisits them after expiry.

Cancellation and takeover serialize with scheduler state changes and stage completion through the task lock. They persist a terminal control decision and increment generation before projecting task/run state. A late result cannot replace that decision or schedule another role. An interrupted running stage is marked `interrupted`, and its workspace remains available.

Startup handles distinct boundaries:

- **Pending phase:** safely enqueue the saved phase.
- **Completed phase:** replay any pending progress event and advance from the saved output. Do not call that role again, including a completed executor whose external effects already happened.
- **Running phase without durable completion:** transition to human takeover after its lease expires. The role may have produced files or performed another external effect immediately before the crash. Automatic retry would be ambiguous, so inspection is required. This also applies to older active tasks lacking phase metadata.
- **Saved terminal decision with incomplete task/run/event projection:** a persisted `projected=false` marker survives the terminal task write. Startup scans terminal rows once and retries unacknowledged projections; the live scheduler retains incomplete projections for retry. Replayed terminal events carry a stable event key and may be duplicated if the previous event append succeeded before acknowledgement. No role is invoked.

`stop()` cancels workers and role calls and releases owned leases, but deliberately preserves uncertain running markers. Restart treats these as interrupted work requiring inspection. Recovery does not burn retry attempts or automatically repeat effects. Explicit role failures and reviewer rejection still use bounded rework, with a separate stage identity and Run for every attempt.

The application enforces single-instance ownership. This module uses durable CAS and stage leases for fencing; it does not implement a distributed scheduler or cross-process transaction protocol across every task/run/event write.

## Acceptance, artifact retention, and delivery

Acceptance requires an explicit independent reviewer `accept` verdict, all requested artifacts present and fresh, and the same hashes/sizes still present at final verification. A reviewer that modifies or removes an artifact cannot bless stale evidence. Garbage reviewer output fails closed.

Task workspaces and git worktrees are retained on accepted, failed, cancelled, and takeover paths, including between rework attempts. `task_details.retention` records the workspace and reason, plus repository and worktree kind for isolated tasks. Accepted task results also carry the retained workspace, evidence, and retention metadata so the app can show usable output paths after completion and restart. The compatibility `keep_worktrees` option remains accepted; retention is always the safe default.

No automatic cleanup removes a produced artifact. The explicit `remove_worktree(repo_root, dest)` helper only removes a registered, pristine linked worktree. It refuses the main worktree and dirty, staged, untracked, or ignored files; it never uses `--force`, recursive deletion, or an automatic prune. Callers must stop writers before explicitly requesting pristine cleanup.

`task_state -> accepted` means verified completion and remains the app's cue to perform real delivery. Failure/cancel/takeover cues are `EventKind.lifecycle`, `component=dispatch`, `action=requested`. Orchestration does not emit `message_out`, `delivery`, `delivered`, or receipt records for a cue. The app sends to the real channel and records its actual delivery result, with its own durable terminal reconciliation.

## Verification

`python -m pytest tests/test_orchestration.py tests/test_app.py -q` covers the original pipeline, fail-closed artifact/reviewer checks, bounded rework, queue admission, cancellation, takeover, and worktree isolation. Stage regressions verify one role per dequeue, persisted evidence, all three completed-stage restart boundaries without replay, a pending outbox with every bus notification dropped, recovery beyond queue capacity and 1000 terminal records, foreign lease expiry without restart, cancellation during hashing, lease loss after an external effect, short-TTL heartbeat, compatible run-ID forwarding, independent required-artifact enforcement, terminal-event recovery after its task write, cancellation of a partially projected rework attempt, and lease release/heartbeat storage exceptions. Tests use injected fake roles and temporary SQLite databases/workspaces; they make no provider calls.
