# Enforce subagent partial handoff, two-tier budget isolation, and shared-workspace write serialization

Status: Implemented (extends ADR 0001, ADR 0008, ADR 0011, and ADR 0014)
Date: 2026-12-16

Production multi-subagent traces (123 **Subagent** runs across long coding and wiki-maintenance sessions) surfaced three structural failure modes in delegated execution: (1) 100% of abnormal **Subagent** exits (`max_turns`, `token_budget`, `doom_loop`) returned empty `(no final report)` payloads, blinding the lead agent to partial edits on disk; (2) sharing a single request `BudgetLedger` across parent and all **Background Subagents** let one stalled sibling or long parent turn assassinate unrelated healthy background workers; and (3) launching up to 8 concurrent mutating **Background Subagents** against a dirty or non-git shared workspace caused 41 external-modification `Edit` collisions, silent file overwrites, and >78-second local GPU slot starvation.

We establish three coordinated runtime contracts for **Subagents**:

1. **Forced tool-less wrap-up and deterministic Partial Handoff.**
   - When a **Subagent** reaches its recoverable `max_turns` ceiling, `TurnRunner` executes one final wrap-up turn with `tools=[]` (`tool_choice="none"` where supported), prompted via a `user`/reminder message (never an `assistant` prefill, which breaks thinking models) to report completed work and remaining items.
   - When a **Subagent** halts on an unrecoverable condition (`token_budget`, `doom_loop`, unexpected error, or an empty wrap-up turn), Penna skips any extra LLM call and synthesizes a zero-cost deterministic **Partial Handoff** from the child's session: modified/created file paths, the last 3 key tool outcomes/errors, the last non-empty assistant text, and the persisted child transcript path.
   - All **Subagent** return payloads escape internal control tags (such as `<system-reminder>` and `<task-reminder>`) before injection into parent context to prevent cross-agent tag forgery.
2. **Two-tier hybrid token budget isolation.**
   - Every **Subagent** receives its own independent auto token budget (`window * 25`, fallback `2,000,000`, configurable). Exhausting a child's budget halts only that **Subagent** with a **Partial Handoff** and never terminates sibling **Background Subagents**.
   - The outer request auto ceiling (`max_query_tokens == 0`, `window * 100`) tracks aggregate spend to prevent unbounded $N \times N$ delegation loops, but when reached it stops the lead turn and rejects new `Agent(action="spawn")` calls without retroactively killing already-running healthy **Background Subagents**.
   - An explicit user-configured hard cap (`max_query_tokens > 0`) remains a strict global kill switch across lead and all active **Subagents**.
3. **Shared-workspace writer serialization and slot-aligned concurrency defaults.**
   - When **Worktree Isolation** is unavailable (dirty git tree under `isolation="auto"`, non-git workspace, or `isolation="none"`), read-only **Subagents** (`Explore`, `Plan`, and `plan`-mode children) run in parallel while mutating **Background Subagents** automatically queue behind a single active shared-workspace writer, surfaced as `queued (shared workspace)` in `Agent(action="status")`, the live footer, and the `Ctrl+G` activity viewer.
   - `Agent(action="spawn")` adds an explicit `isolation="shared"` opt-in for callers that partition files disjointly and deliberately accept concurrent shared-workspace writes.
   - When `MAX_BACKGROUND_TASKS` is not manually overridden, the effective concurrency cap derives from available background slots across healthy `tier1`/`tier2` **Model Nodes** clamped to `[2, 8]`, preventing local low-slot GPU starvation while preserving explicit user overrides.

## Considered options

- **Add advisory per-file write locks across concurrent non-worktree Subagents.** We rejected per-file locks (consistent with Claude Code, Codex CLI, Cursor, and OpenCode) because file locks leak or deadlock on crashes/cancellations and fail to protect cross-file invariants such as build artifacts, lockfiles, and `.git/index`. **Worktree Isolation** remains the sole concurrent write-isolation boundary; outside it, default writer serialization plus explicit `isolation="shared"` gives predictable safety without lock-state complexity.
- **Reject a second non-worktree mutating spawn with a tool error instead of auto-queueing.** We rejected hard spawn errors because local models tend to retry or poll repeatedly when `Agent(action="spawn")` errors; internal serialization completes queued writers cleanly with zero retry churn while keeping queue state visible in the UI.
- **Inject a text-only wind-down warning at `max_turns - 2` while keeping tools enabled, or skip LLM wrap-up completely.** We rejected text-only warnings with active tools because models routinely ignore wrap-up prose and keep emitting tool calls; forcing `tools=[]` for one final turn on `max_turns` (while falling back to deterministic **Partial Handoff** for unrecoverable stops) guarantees bounded, non-empty handoffs.
- **Remove the outer request budget ceiling completely when isolating Subagent budgets.** We rejected dropping outer guardrails because an unconstrained orchestrator can still trigger $N \times N$ delegation burn; separating per-child caps from an outer spawn-gating auto ceiling (plus explicit hard `max_query_tokens`) isolates siblings without losing runaway protection.

## Consequences

- `src/penna/runtime/loop.py` and `src/penna/runtime/subagent.py` implement the single forced `tools=[]` wrap-up turn on `max_turns`, deterministic **Partial Handoff** synthesis on abnormal stops, and control-tag escaping on subagent results (alongside persistent collision-free subagent IDs and `depth == 0` scoping for `<task-reminder>`).
- `src/penna/runtime/limits.py`, `src/penna/runtime/agent.py`, and `src/penna/context/config.py` separate per-**Subagent** `BudgetLedger` instances from the outer request ledger and distinguish auto (`window * 100`, spawn-gating) from explicit `max_query_tokens > 0` (hard stop).
- `src/penna/runtime/subagent.py` adds `isolation="shared"` to the `Agent` schema, introduces a shared-workspace writer queue for mutating non-worktree **Background Subagents**, surfaces `queued (shared workspace)` through `AgentRegistry` / `ActivityPanel` (ADR 0018), and derives the default `max_background_tasks` ceiling from `ModelPool` slot capacity clamped to `[2, 8]`.
- `GLOSSARY.md` adds **Partial Handoff** and updates **Worktree Isolation** to document default shared-workspace writer serialization.

## Verification and acceptance criteria

ADR 0019 moves from `Proposed` to `Implemented` only when all checks below pass:

- **Forced wrap-up and Partial Handoff (`tests/test_subagent_handoff.py`, `tests/e2e/test_e2e_subagent_tasks_trace.py`).** Hitting `max_turns` executes one `tools=[]` user-prompted summary turn; hitting `token_budget`, `doom_loop`, or empty wrap-up returns a deterministic **Partial Handoff** listing modified files, recent tool outcomes, and transcript path with zero extra LLM calls; embedded `<system-reminder>` / `<task-reminder>` tags in child output are escaped.
- **Two-tier budget isolation (`tests/test_subagent_budget.py`).** A runaway **Subagent** exceeding `window * 25` halts itself with **Partial Handoff** without killing sibling **Background Subagents**; hitting outer auto `window * 100` blocks new spawns and stops lead without killing in-flight healthy siblings; explicit `max_query_tokens > 0` terminates lead and active children.
- **Shared-workspace serialization and slot-aligned cap (`tests/test_subagent_shared_write.py`).** On dirty/non-git repos without `isolation="shared"`, parallel `Explore`/`Plan` **Subagents** run concurrently while two mutating **Background Subagents** serialize cleanly with visible `queued (shared workspace)` status; `isolation="shared"` permits concurrent writers; default `max_background_tasks` clamps probed background slots to `[2, 8]` while honoring manual overrides.
- **Formal turn lifecycle (`.agents/skills/verify-tool-turn-lifecycle/ToolTurnLifecycle.tla`).** TLC passes all safety and liveness properties with zero violations after any `src/penna/runtime/loop.py` or `src/penna/runtime/executor.py` edit.
