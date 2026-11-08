# Phase 10 — Local autonomous exploration

Exploration chooses a research question within a locally configured charter, proposes a testable hypothesis and bounded experiment, and requests approval. An approved proposal enters the existing planner → executor → independent reviewer pipeline. Acceptance requires the orchestration reviewer and independently verified expected artifacts; a model's claim alone is insufficient.

## Opt-in charter

`ExplorationConfig` defaults to `enabled=False`, `goal=''`, a 3600-second interval, three proposal attempts per UTC day, 20,000 total tokens per UTC day, 600 seconds per approved task, and eight turns per role. Permitted tools are the intersection of configured tools with `read`, `glob`, `grep`, `write`, and `edit`.

The desktop's explicit local action supplies the charter and enables exploration. Proposal review is always required. Scheduling can create proposals but cannot approve them. Rejection never submits a task. Exploration never supplies shell, arbitrary network tools, remote delivery, or publication capabilities. The application must expose exploration mutation APIs only to the local desktop and enforce tool restrictions in the runtime, including a read-only proposal rule.

## Integration contract

Construct `ExplorationManager(config, storage, bus, orchestrator, planner=None)`. Public methods are asynchronous:

- `start()` reconciles durable state and starts scheduling only with explicit enablement and a nonempty goal.
- `stop()` cancels and gathers scheduling, deadline watchers, proposal calls, role calls, and approval submissions; active exploration tasks are cancelled through orchestration.
- `propose_now()` returns `{ok, proposal}` or `{ok: false, error, ...}`.
- `approve(proposal_id)` returns `{ok, proposal, task_id}`; concurrent or repeated approval is idempotent. An approval already dispatching may return an empty task ID until the original submission completes.
- `reject(proposal_id)` returns a boolean and accepts pending proposals only.
- `snapshot()` returns configuration, scheduling state, the latest 50 proposals, and today's budget. It reconciles terminal or expired tasks before returning.
- `on_task_event(event)` receives orchestration `task_state` events. It checks the stored task before accepting a terminal event as authoritative.
- `token_budget_for_task(task_id)` returns the remaining reserved token pool, or zero for unavailable, expired, unknown, or currently executing tasks.
- `record_usage(task_id, usage)` supports direct integrations; it must not be called again for calls made through `execute()`.
- `execute(execute_callable, **kwargs)` wraps every exploration pipeline role. It adds `token_budget` to the runner's existing keyword arguments, enforces cancellation and the shared persisted deadline, and settles usage automatically.

The injected proposal runner accepts `text`, `session_id`, `task_id`, `workspace`, `cancel_event`, `role='exploration'`, and `token_budget`. It returns `{ok, output, usage}`. The application provides provider credentials and the read-only rule. No provider client is constructed by this module.

The injected role runner receives the usual pipeline arguments plus `token_budget`. The application must enforce the supplied budget across input, output, retries, and all turns, and must intersect `allowed_tools` and cap `max_turns` before calling the engine. The manager refuses unreserved tasks; it does not fall through to unrestricted execution.

## Proposal validation and dispatch

The proposal model must return one JSON object with exactly:

```json
{
  "question": "A useful local research question",
  "hypothesis": "A falsifiable claim",
  "experiment": "A bounded experiment using local file tools",
  "acceptance": ["A concrete, independently checkable condition"],
  "expected_artifacts": ["out/evidence.json", "out/conclusion.txt"]
}
```

JSON fences, extra fields, malformed or empty values, oversized content, empty evidence lists, absolute paths, drive-qualified paths, backslashes, empty path segments, and traversal are rejected. Text is data for the restricted runtime, never evaluated as code or shell commands.

Approval persists a dispatch intention before submission. The task has session `explore:<proposal-id>` and origin:

```json
{
  "channel": "local",
  "chat_id": "desktop",
  "sender_id": "local-user",
  "exploration_id": "explore-<32 hex characters>",
  "expected_artifacts": ["out/evidence.json", "out/conclusion.txt"]
}
```

The task goal includes the question, hypothesis, approved experiment, artifact paths, and requirement to report evidence including negative results. Acceptance includes the proposed criteria and expected artifacts. Orchestration generates the task workspace and unions `origin.expected_artifacts` into independent artifact validation, even when later model roles omit those paths.

If a worker starts before `submit()` returns, the manager binds the task through its persisted origin. If submission raises or is cancelled after task creation, recovery locates and cancels that task. A process restart reconciles dispatch intentions with stored tasks without blindly submitting a second task. An unresolved intention remains unavailable for reapproval until its persisted deadline expires, then fails closed.

## UTC budgets and durable scheduling

One CAS-protected KV document, `exploration:v1`, stores proposals, daily ledgers, in-flight allocations, paused reason, revision, and `next_due`. A process-local async lock reduces contention; SQLite `kv_compare_set` provides atomic coordination across manager instances and processes. No changes to the storage schema are required.

Every proposal attempt reserves one daily task slot and a fair share of the day's remaining tokens before the model is called. Failed model calls and invalid proposals still consume the slot. Approval on the same day does not consume another slot. A proposal approved or executed on a later UTC day transfers its remaining reservation and consumes a slot on that new day. Old unspent reservations are released; historical token usage remains assigned to the day of the call. Active historical ledgers and the latest seven days are retained.

Planning receives at most 2048 tokens and at most approximately one quarter of the proposal's pool. Pipeline planning receives approximately one quarter of the remaining pool, execution receives approximately two thirds, and review receives the remaining pool. In-flight allocations are durably removed from the spendable pool before a runner starts, so concurrent roles cannot spend the same reservation. Unused tokens return to the pool after actual usage is settled. Terminal/rejected proposals release unused tokens but do not refund task slots or actual usage.

Usage supports `total_tokens`, `input_tokens`/`output_tokens`, and `prompt_tokens`/`completion_tokens`; aliases are not counted twice. Explicit cache input token fields count when present. Missing or invalid usage conservatively consumes the entire call allocation, including exceptions and cancellations. Late actual usage can correct a provisional charge caused by a racing terminal event. A runner that reports exceeding its supplied allocation is failed, cancelled, fully accounted, and pauses automatic scheduling. Preventing such an overrun before the request is the injected engine's responsibility.

A persisted task deadline covers queueing and the entire approved pipeline, including gaps between roles and rework. Each call receives only the remaining time. A tracked deadline watcher cancels queued/active tasks even without another role call; restart reconstructs watchers from durable state. Proposal generation also has a bounded deadline, while pending review has no countdown.

Scheduling advances durable `next_due` before attempting generation, preventing duplicate due-time claims across instances. It waits in bounded intervals rather than spinning. Missing planners and credential failures persist a paused reason and stop automatic retries. An explicit local proposal retry after configuration changes clears the pause when it successfully reserves a new attempt. `enabled=False` starts no scheduler. Errors remain visible rather than being converted into success.

History is capped at 50 proposals. Old terminal entries may be evicted; active proposals are never silently evicted. If all 50 entries require review or execution, proposal generation refuses until the user resolves some of them.

## Verification

Run the deterministic suite with the existing environment:

```powershell
& "D:/grok/miniagent/.venv/Scripts/python.exe" -m pytest "D:/grok/miniagent/tests/test_exploration.py" -q
```

The suite uses a fake model and fake orchestrator against real SQLite storage. It covers explicit opt-in, persistence before network calls, review requirements, concurrent reservation and approval across separate storage connections, restart recovery, daily rollover, bounded history, model failures, malformed JSON and unsafe paths, shared role budgets, actual and unknown usage, runner overruns, queue deadlines, cancellation cleanup, interrupted dispatches, and terminal-event accounting races. It performs no paid model calls or remote publications.
