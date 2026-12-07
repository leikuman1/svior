# Repository Map & Verification

- **Backend (`svior/`)**: Python + FastAPI + Native OpenAI SDK + SQLite.
  - Regression suite: `uv run pytest -q`
- **Frontend (`webui/`)**: React 19 + TypeScript + Vite; production output builds directly into `svior/web/static/`.
  - Typecheck & build: `cd webui && npm run check && npm run build`
  - Dev server (proxies `/api` & `/health` to `127.0.0.1:8000`): `cd webui && npm run dev`
- **Production Deploy (SSH)**: Frontend edits must be built into `svior/web/static/` and pushed to `origin/main` first; when the local SSH alias `svior-agent` is configured, deploy and verify health via `ssh -o BatchMode=yes svior-agent "~/deploy.sh"`.
- **Local State Isolation**: Never commit `data/`, `.env`, or `svior.json`. When running live servers or browser verification, always use an isolated temporary config and `data_dir` so the user's `data/svior.db` and settings remain untouched.

# Visual & Design System

**Pure Monochrome Native Desktop Craft (Things / Finder aesthetic).**

- Always reuse semantic tokens from `webui/src/styles/tokens.css`. Never hardcode decorative brand colors, gradients, neon accents, or glowing shadows.
- Reserve semantic status colors (`--status-ok`, `--status-warn`, `--status-error`) strictly for connection status, approvals, task outcomes, and error feedback — never for primary buttons or decoration.
- Maintain symmetric high-contrast light and dark modes (inverted black-on-white / white-on-black primary actions and active selections).
- Establish hierarchy with hairline dividers, spacing, and typography rather than nested decorative cards.

# Frontend Development — Performance First

## Core Principle
**Smoothness and responsiveness are non-negotiable.** Visual polish must never come at the cost of interaction speed.

Priority order:
1. Correctness and accessibility
2. Interaction responsiveness
3. Smooth scrolling and animations
4. Visual polish

## Rules

**1. Interaction First**
- Every user action should receive immediate visual feedback; prefer optimistic UI where safe (e.g., clearing the composer on submit while keeping failed sends retryable).
- Never delay interactions to finish an animation; animations must be interruptible and reversible.

**2. Animation & Motion Discipline**
- Target 60 FPS using `transform` and `opacity`. Avoid animating layout properties (`width`, `height`, `top`, `left`, `margin`) or expensive blurs/shadows.
- Never use `transition: all`. Use `will-change` only when justified by profiling.
- Keep transitions short and purposeful; respect `prefers-reduced-motion`.

**3. Rendering & Effect Stability**
- Avoid unnecessary React re-renders (`memo` / `useMemo` for heavy lists and Markdown blocks).
- Keep `useEffect` dependencies stable; never place inline callbacks or rapidly changing state inside polling or WebSocket setup effects. Guard async polling loops against overlapping in-flight requests.
- Clean up all event listeners, timers, `matchMedia` listeners, observers, WebSockets, and animation frames on unmount.

**4. Browser Verification**
- Never claim an interface is smooth or working solely because the build passed — verify it in a real browser.
- Inspect **both** JS console/page errors **and** network traffic (confirm zero fetch storms, zero failed requests), and verify desktop and mobile viewports have zero horizontal overflow.

# Security & Architecture Invariants

- Never render Markdown, model output, or user text with `dangerouslySetInnerHTML` or `innerHTML`; render tokenized React nodes and sanitize link protocols (`http:`, `https:`, `mailto:`).
- Never log, return, or persist raw API keys or tokens in responses or events; preserve credential redaction across REST, WebSocket, and streamed deltas (including secrets split across chunks).
- Route high-frequency ephemeral events (such as `EventKind.llm_delta`) through `EventBus.publish_ephemeral` so they never bloat SQLite event journaling or bus history.

## Prompt, Tool Affordance & Eval Discipline

- **Static tool-namespace affordance (KV-Cache safe)**: Whenever adding or updating a `ToolProvider` namespace (e.g. `mcp:*`, `node:*`, or future device/service providers), ensure (1) the static `system` prefix explains the namespace's real execution boundary and instructs the model to verify live capability via its current tools rather than relying on earlier conversation turns, (2) tool descriptors include minimal static origin context (e.g. device/OS/workspaces), and (3) volatile runtime state (`online`/`offline`, `last_seen`, timestamps) NEVER enters `system` so KV-Cache prefixes remain byte-identical across reconnects.
- **Debugging "tool registered but model refuses"**: Before altering network or auth layers, verify three things together: (1) `prompt_tokens` delta confirming the new tool schemas actually entered the LLM request, (2) the exact outgoing `system + tools` payload, and (3) `context:history:<scope>` for prior refusal turns causing in-context anchoring.
- **Real-model behavioral check**: Mock tests validate protocol and orchestration, not model affordance. Any change to `system` prompt boundaries, tool descriptions, or a new `ToolProvider` must be verified against a live LLM — including contradictory/refusal prior history — and covered by a regression case in `evals/cases.jsonl`.

# Code Quality & Delivery

## Readability First
- Prioritize readability and maintainability over brevity.
- Use descriptive names, single-responsibility functions/components, and explicit control flow.
- Avoid dense one-liners, nested ternaries, and premature abstractions.
- Separate high-level workflows from low-level implementation and follow existing project conventions.

## Refactoring Safety, Phase Docs & Engineering Knowledge Base
- Preserve existing behavior, public API contracts, and test assertions unless explicitly changing them.
- Run relevant tests and builds after structural changes, and review the diff for readability before finishing.
- For multi-phase work, record each completed phase in `docs/front/phase-xx-*.md` or `docs/backend/phase-xx-*.md` and update the phase index in `README.md`.
- Preserve durable engineering knowledge in `docs/` (never clutter `AGENTS.md` itself with individual incidents):
  - Non-trivial bug fixes (cross-channel, concurrency, caching, architecture): append a concise row (symptom → root cause → fix) to `docs/bugs/README.md`.
  - Substantial performance investigations/optimizations: write a concise report with real before/after measurements under `docs/performance/`.
  - Model, prompt, or schema ablation evaluations: archive test setup, exact prompts/variants, and measured results under `docs/evals/`.
