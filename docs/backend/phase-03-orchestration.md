# Phase 03 — Orchestration (svior/orchestration/)

Status: **implemented and verified**; `tests/test_orchestration.py` — 38 passed.
(The agent session's own pytest run was blocked by a temporary tool-classifier
outage; the coordinator ran the final suite: full project 138 passed, 1 skipped.
Three test bugs found during integration — bare coroutine in `asyncio.wait`,
an unrecorded short-circuited reviewer call, and two cases missing the
fail-closed artifact file — were fixed in the tests, not the pipeline.)

## What ships

`svior.orchestration.Orchestrator` — bounded-queue task orchestration with an
atomic-lease worker pool and a plan -> execute -> review pipeline.

```python
Orchestrator(storage, bus, executor, workspace_root: Path,
             workers: int = 2, queue_size: int = 32, *,
             max_rework: int = 1, role_timeout: float = 900.0,
             lease_ttl: float = 60.0, heartbeat: float = 20.0,
             use_worktree: bool = False, keep_worktrees: bool = False)
```

- `executor` is an **injected async callable** with kwargs
  `text, session_id, task_id, workspace, cancel_event, role` returning
  `{"ok": bool, "output": str, "usage": dict, "artifacts": [str]}`.
  The engine behind it is external (app/engine provides it). Orchestration
  never touches an LLM provider itself — no fake success is possible: an
  absent provider surfaces as `ok=False` and the task ends `failed`.
- Public API: `await start()`, `await stop()`,
  `task = await submit(goal, title="", acceptance=None, origin=None,
  session_id="local", workspace=None)`, `await cancel(task_id) -> bool`,
  `await takeover(task_id) -> bool`. Task listing goes through
  `storage.list_tasks` (no duplicate API on the orchestrator).

## Modules

| File | Role |
| --- | --- |
| `orchestrator.py` | queue, workers, pipeline, events, recovery |
| `lease.py` | CAS leases with TTL + heartbeat |
| `artifacts.py` | traversal, freshness, sha256 verification |
| `reviewer.py` | explicit-JSON verdict parsing, fail-closed |
| `worktree.py` | optional per-task git worktree isolation |

## Pipeline per attempt

1. **planner** — produces the actual plan (JSON `{steps: [...], artifacts: [...]}`;
   `plan` alias accepted, free text tolerated). Task state `queued → leased → planned`.
2. **executor** — executes the plan in the task workspace. State `executing`.
3. **artifact verification** — every artifact path claimed by the executor or
   declared by the plan is verified on disk: relative path, no `..`, resolves
   inside the workspace (symlink-safe), exists, modified after run start.
   Hashes (`sha256`) + sizes are stored on the Run and in an `artifacts` event.
4. **reviewer** — independent review of the execution output plus the verified
   artifact evidence. Must return explicit JSON
   `{"verdict": "accept"|"fail", "reason": "..."}`. **Fail-closed**: prose,
   missing/malformed JSON, or an invalid verdict value all count as `fail`.
   Model claims alone are never accepted.

A task reaches `accepted` **only** when the reviewer verdict is `accept` AND
every requested artifact is present and fresh. `accepted` means **verified**:
there is no `delivered` state and no internal `delivery` event. The app
performs the real channel delivery on the `task_state -> accepted` event
and stores the receipt via `storage.add_receipt` afterwards. Otherwise:
bounded rework (`attempts <= max_rework`, default 1) then `failed`. Infra
errors (executor exception, malformed result, role timeout) go through the
same bounded-retry path; lease loss does not burn an attempt — the run is
left for recovery. Rework re-enqueue happens **after** the current lease is
released, so another worker cannot pop the entry, fail the lease CAS and
strand the task in `queued`.

`task.result["output"]` always carries a (4000-char truncated) execution
output string for delivery; `task.result` also carries `accepted`,
`verdict_reason`, `artifacts` (path+sha256+size), `usage`.

## Events (persistent state)

Every transition is appended to storage (`storage.append_event`, which assigns
`event.id`) **then** published to the bus as the same instance. Per the main
integration contract, the app subscribes to all bus events and appends only
those with `event.id is None` — orchestration events are therefore never
double-appended. Kinds used: `task_created`, `task_state`, `run_state`,
`artifacts`, `message_out`, `takeover`, `error`, `lifecycle`.

`message_out` events are origin-notification cues for failed / cancelled /
takeover / queue-full tasks (payload `task_id/title/state/ok/session_id/
origin/summary`). Real delivery (including QQ-origin replies) and receipt
storage (`storage.add_receipt`) are the app's responsibility; orchestration
never claims a delivery happened.

## Leases, cancellation, recovery

- Lease claim is `kv_compare_set` under key `orch:lease:<task_id>` — atomic
  even across processes sharing the database. Heartbeat renews TTL; a failed
  renewal (stolen lease) aborts the run.
- `cancel()`/`takeover()` set the task's `cancel_event`, which is passed into
  every executor call and also races each call — the executor task is
  cancelled, so uncooperative executors cannot stall the pipeline.
- `start()` recovery: interrupted tasks (`leased/planned/executing/reviewing`)
  get requeued (consuming one attempt) or failed when attempts are exhausted;
  `queued/rework/created` tasks are re-enqueued. **Only expired/released/
  corrupt leases are reclaimed** — a valid lease from a live process is never
  stolen. `stop()` cancels tracked retry timers, marks dangling runs `error`;
  task recovery happens on the next `start()`.
- `submit()` on a full queue **fails the task explicitly** (state `failed`,
  reason "task queue full", `message_out` cue emitted) — never orphaned.

## Worktree (optional, safe)

With `use_worktree=True` and the submitted workspace inside a git repo, tasks
run in a detached worktree under `%TEMP%/svior-worktrees/<task_id>`. Only
`git worktree add --detach` / `worktree remove` are ever run — no branches,
no commits, no writes to the user's tree; any git failure degrades to running
directly in the workspace dir. Off by default.

## Testing

`tests/test_orchestration.py` — ~30 tests, all with a scripted in-process
executor (no network): pipeline accept (roles, kwargs, plan pass-through,
usage merge, hash match, persisted events), artifact missing/stale/traversal
rejection, reviewer fail-closed (garbage/invalid/missing verdict), bounded
rework, provider-absent -> failed, executor exception/malformed result,
queue-full explicit failure, 2-worker drain, cancel before/during run,
takeover, role timeout, all three recovery paths, lease TTL/renew/steal,
worktree isolation + cleanup (skipped when git is absent).

## Limitations / known gaps

- Single asyncio loop per Orchestrator instance; cross-*process* safety comes
  from CAS leases, but queue hand-off is in-memory (a second process would
  need its own queue against the same DB — leases still prevent double runs).
- Reviewer is prompt-based (same injected executor, different role); a
  sufficiently confused reviewer could be manipulated by executor output
  text. Fail-closed parsing bounds but does not eliminate this.
- No `kv_delete` in shared storage: released leases leave small tombstones.
- Worktree requires the repo to have at least one commit (HEAD must exist);
  repos without commits degrade to the plain workspace.
- Delivery receipts and QQ-origin replies are out of scope here (app side).
- On `stop()`, in-flight executor calls are cancelled and their runs marked
  `error`; the interrupted tasks are retried only on the next `start()`.
