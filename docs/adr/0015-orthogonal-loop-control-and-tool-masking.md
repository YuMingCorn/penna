# Replace overlapping loop patches with orthogonal structural invariants

Status: Implemented (extends ADR 0004, ADR 0005, and ADR 0011)
Date: 2026-12-15

Dogfooding traces on real coding and data-analysis sessions exposed severe infinite loops caused by five overlapping reactive guards fighting each other: `CallBreaker` (`src/penna/runtime/executor.py`) returned identical `[circuit_open]` strings up to 64 consecutive turns without escalating and kept dead `is_looping` SHA-1 hashing; `Read`'s `_read_ledger` (`src/penna/tools/files.py`) returned 2,000-char `_loop_breaker` excerpts whose changing hashes fooled `LoopGuard` into resetting intercept and compaction counters; `LoopGuard` (`src/penna/runtime/loop_guard.py`) never invalidated entries on compaction and embedded mutation-biased heuristics (`_bash_since_edit`, `MAX_COMPACTIONS_WITHOUT_MUTATION`) that aborted read-only analysis workflows; and **Plan Mode** left write tools exposed in the model schema, causing 21-turn denial loops patched by exact-arg `policy_denials`.

We replace those overlapping patches with four orthogonal structural invariants:
1. **Policy-driven tool masking**: `plan` mode and read-only **Subagents** hide mutating tools from the model's active tool schema at source rather than returning repeated runtime permission denials.
2. **Unified canonical Stuck Detector**: one deterministic state machine (`src/penna/runtime/loop_guard.py`) tracks normalized `(tool_name, canonical_args, outcome)` across repeated successes, repeated failures, alternating ping-pong cycles, and `thinking_runaway`, invalidating read fingerprints whenever compaction removes tool outputs from `session.messages` and deleting dead `CallBreaker.is_looping`, `Read._loop_breaker`, `_bash_since_edit`, and `MAX_COMPACTIONS_WITHOUT_MUTATION`.
3. **Graceful `doom_loop` escalation**: after one structured steer opportunity, a repeated loop never feeds identical error text back into the model's autoregressive decoding loop; interactive runs prompt the user to continue, redirect, or stop, while non-interactive runs halt cleanly with a bounded `TerminalError` report.
4. **Independent compaction health breaker**: `src/penna/runtime/compaction.py` owns its own 3-consecutive-failure disablement and 3-immediate-refill thrash detector without conflating cheap Layer-1 output clearing with full summarization or task progress.

## Considered options

- Keep all five reactive layers and add targeted patches on top (`[circuit_open]` stop cap, plan-mode denial counter, compaction invalidation in `LoopGuard`). We rejected stacking a sixth patch because overlapping state machines with divergent keys and lifetimes caused the original failures and make long-horizon behavior impossible to reason about.
- Add an LLM-based semantic loop judge on by default (like Gemini CLI's Stage 2 detector). We kept default loop detection strictly deterministic per ADR 0005 to preserve local single-slot throughput and fail-closed predictability.
- Keep mutating tools visible in **Plan Mode** to avoid any tool-schema diff on mode switch. We rejected leaving write schemas visible because switching modes already appends mode blocks at the system prompt tail and trace evidence proved local models repeatedly call visible `Write`/`Edit` tools despite text warnings.

## Consequences

- `src/penna/permission/engine.py` and `src/penna/runtime/agent.py` mask mutating tools whenever the effective permission mode is `plan`.
- `src/penna/tools/files.py` checks `Read` in-context deduplication via `tool_call_id` presence in `session.messages` and never emits `_loop_breaker` truncation excerpts or registers dedup stubs as novel progress.
- `src/penna/runtime/executor.py`, `src/penna/runtime/loop.py`, and `src/penna/runtime/loop_guard.py` converge onto one canonical stuck-state lifecycle, verified by `.agents/skills/verify-tool-turn-lifecycle/ToolTurnLifecycle.tla` (TLC) and a deterministic behavioral eval gate (`tests/test_behavioral_eval_gate.py` (new)).

## Verification and acceptance criteria

ADR 0015 moves from `Proposed` to `Implemented` only when all checks below pass:

- **Plan-mode tool masking (`tests/test_behavioral_eval_gate.py`, `tests/e2e/test_e2e_security_redteam.py`)**: in `plan` mode, mutating tool schemas (`Write`, `Edit`, `MultiEdit`, `NotebookEdit`, `MergeWorktree`, `TaskCreate`, `TaskUpdate`, `KillShell`) are absent from `main_request()["tools"]` while `Bash` remains policy-filtered for read-only inspection, eliminating write-denial loops.
- **Unified Stuck Detector and `doom_loop` escalation (`tests/test_behavioral_eval_gate.py`, `tests/e2e/test_agent_core.py`, `tests/e2e/test_e2e_compaction_loop_torture.py`)**: repeated failing `Bash` calls, ping-pong alternations (including `Bash`/`TaskUpdate` and `Edit`/revert cycles), and `thinking_runaway` converge cleanly in `<= 6` turns (interactive `doom_loop` prompt or bounded non-interactive `TerminalError`) instead of spinning 64 turns; compaction clears read fingerprints so post-compaction re-reads succeed cleanly; read-only research and data-analysis sessions with `> 5` compactions never false-abort.
- **Compaction health isolation (`tests/e2e/test_e2e_compaction_loop_torture.py`)**: 3 consecutive summary failures disable auto-compact cleanly without killing the user turn; 3 immediate refill-thrashes stop with an actionable breakdown of the largest context consumers.
- **Formal turn lifecycle (`ToolTurnLifecycle.tla`)**: TLC passes all 7 safety and liveness properties with zero violations.
