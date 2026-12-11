---
name: verify-tool-turn-lifecycle
description: Formally verify Penna's streaming tool execution, early-launch prefix gating, stream restart/abort handling, write-tool serialization, checkpointing, and session tool-call/result pairing with TLA+ and TLC. Use before finishing any change to src/penna/runtime/executor.py, src/penna/runtime/loop.py, src/penna/context/session.py (repair/_unanswered), src/penna/model/client.py (tool call SSE deltas), or src/penna/model/pool.py (StreamRestart).
---

# Verify Streaming Tool Turn Lifecycle

This skill checks six safety properties and deadlock freedom across Penna's streaming tool execution, early-launch background preparation, stream restart and abort paths, user interruption, mid-turn steering (Ctrl+Enter / Alt+S), and session repair using a TLA+ model checked exhaustively by TLC.

## Properties Checked

- `NoUnapprovedToolRun`: No tool executes unless permission and `before_tool` hooks allow it. Harm if broken: Penna runs a tool the user denied or never approved.
- `NoEarlyWriteRun`: No mutating tool starts executing early during streaming, including after `before_tool` hook input rewrites. Harm if broken: a file edit or mutating command runs speculatively before stream completion, permission prompts, or checkpoints.
- `NoConcurrentWithWrite`: Whenever a mutating tool executes, no other tool is executing concurrently in the foreground batch, as an unclaimed early-launched task, or as an unawaited task from a prior `StreamRestart`. Harm if broken: a write modifies workspace files while another read or abandoned tool still touches the workspace.
- `NoDuplicateExecution`: No tool call in a committed turn executes `_run_tool` more than once. Harm if broken: the same tool call runs twice in one turn, wasting work or duplicating side effects.
- `CheckpointBeforeMutation`: On a lead agent, no mutating tool starts before `CheckpointManager.snapshot` is taken. Harm if broken: `/rewind` cannot restore files modified by the turn.
- `SessionPairingExact`: At every terminal phase (`committed`, `aborted_stream`, `interrupted`, `steered_stream`, `steered_batch`), every committed assistant `tool_call` has exactly one matching `role="tool"` message in `session.messages`, and an uncommitted turn has zero `tool` messages. Harm if broken: the conversation history becomes invalid and subsequent model API calls fail with HTTP 400.
- `NoDeadlock`: Every non-terminal state has an enabled transition until the turn terminates and background tasks finish unwinding.

## Coverage Record

Last verified sync commit: `62f7681b446fcd3b459cb52eb9b939054fc56791`

Covered files and functions:
- `src/penna/runtime/loop.py`:
  - `TurnRunner.stream_model_turn` -> `StreamFinishWithCalls`, `StreamAbortOrError`
  - `TurnRunner._take` -> `StreamStartCall1`, `StreamStartCall2`, `StreamLateArgsDeltaCall1`, `StreamRestart`
  - `TurnRunner._discard_repetition` -> `StreamAbortOrError`
  - `TurnRunner.execute_tool_batch` -> `CommitTurn`
  - `TurnRunner.interrupt`, `TurnRunner._close_pending`, `query` -> `UserInterrupt`
  - `TurnRunner._steerable`, `TurnRunner._discard_for_steering` -> `SteerMidStream`
  - `TurnRunner.execute_tool_batch` (steered batch) -> `SteerMidBatch`
- `src/penna/runtime/executor.py`:
  - `StreamingToolExecutor.maybe_launch` -> `StreamStartCall2`
  - `StreamingToolExecutor._prepare_early`, `_prepare` -> `EarlyPrepareFinish`
  - `StreamingToolExecutor.adopt_finished_early_results`, `cancel_nowait`, `cancel` -> `UserInterrupt`, `StreamRestart`, `StreamAbortOrError`, `EarlyTaskUnwind`, `AbandonedTaskFinish`
  - `StreamingToolExecutor._claim`, `finish`, `_finish` -> `FinishClaim`, `FinishResolveClaimed`, `FinishResolveFresh`
  - `StreamingToolExecutor._checkpoint` -> `FinishCheckpoint`
  - `StreamingToolExecutor._drain_while` (steer_signal race), `_finish` steered batch path (`STEER_SKIPPED`) -> `SteerMidBatch`
  - `StreamingToolExecutor._run_call`, `_execute`, `_run_tool` -> `FgStart`, `FgFinish`, `EarlyTaskFinish`
- `src/penna/context/session.py`:
  - `Session.repair`, `_unanswered` -> `UserInterrupt`
- `src/penna/model/client.py`:
  - `OpenAIModel.stream` (forwarding interleaved `ToolCallArgsDelta` by SSE index) -> `StreamLateArgsDeltaCall1`
- `src/penna/model/pool.py`:
  - `ModelPool._stream_chain` (yielding `ev.StreamRestart` mid-stream) -> `StreamRestart`

## Step 1: Check Whether Your Change Touches Covered Code

Run this diff against the last verified sync commit:

```powershell
git diff 62f7681b446fcd3b459cb52eb9b939054fc56791 -- src/penna/runtime/executor.py src/penna/runtime/loop.py src/penna/context/session.py src/penna/model/client.py src/penna/model/pool.py
```

Also inspect uncommitted edits in those files (`git diff -- ...`). If any covered function changed shape (split/merged `await` points, new cancellation/claim/batching guard, changed `StreamRestart` settlement, or changed `repair()` behavior), update `.agents/skills/verify-tool-turn-lifecycle/ToolTurnLifecycle.tla` from the code BEFORE running TLC.

## Step 2: Run the Check and Read Every Result with `/statechart`

Model files:
- Spec: `.agents/skills/verify-tool-turn-lifecycle/ToolTurnLifecycle.tla`
- Config: `.agents/skills/verify-tool-turn-lifecycle/ToolTurnLifecycle.cfg`
- Plain-English view: `.agents/skills/verify-tool-turn-lifecycle/ToolTurnLifecycle.view.mjs`

Ensure pinned TLC (`tla2tools.jar` v1.7.4) is cached outside the repo (requires Java 11 or later on `PATH`):

```powershell
$jarDir = Join-Path $env:LOCALAPPDATA "tlaplus\v1.7.4"
New-Item -ItemType Directory -Force -Path $jarDir | Out-Null
$jar = Join-Path $jarDir "tla2tools.jar"
if (-not (Test-Path $jar)) {
    Invoke-WebRequest -Uri "https://github.com/tlaplus/tlaplus/releases/download/v1.7.4/tla2tools.jar" -OutFile $jar
}
```

Set `TLA2TOOLS` to `$env:LOCALAPPDATA\tlaplus\v1.7.4\tla2tools.jar`, then invoke `/statechart` on `.agents/skills/verify-tool-turn-lifecycle/ToolTurnLifecycle.tla` with its `.cfg` and `.view.mjs` files, writing output to a fresh temporary directory outside this repository.

`/statechart` runs TLC, checks every invariant in the config, prints the shortest counterexample path in plain words for each violation, and draws a state chart when all invariants pass (or bug-path charts when states exceed the chart budget).

## Step 3: Tell a Real Bug from a Modeling Error

Whenever TLC reports a violated invariant:
1. Read the shortest counterexample trace from `/statechart` step by step.
2. Map each step back to the exact Python lines listed in the Coverage Record above.
3. Replay the exact step sequence against real `penna.runtime.loop.query` and `penna.runtime.executor.StreamingToolExecutor` (using `uv run pytest` or a temporary script in `$env:TEMP` with `tests.agent_factory.make_agent`).
4. If every step executes in real Python and violates the property, it is a real product bug. Keep the failing invariant in the model and report the bug; never weaken the invariant or hide the transition to make TLC pass.
5. If a step in the trace is impossible in the real Python code (for example, a missing guard in the TLA+ action), fix the TLA+ model to match the real code and rerun `/statechart`.

## Step 4: Update Verification and Sync Commit for Intended Changes

When you intentionally change covered product code:
1. Update `ToolTurnLifecycle.tla` so every changed transition matches the new Python code (keeping each indivisible sync block as one step and each `await`/`yield` boundary as an interleaving point).
2. Only change an invariant in `ToolTurnLifecycle.tla` or `ToolTurnLifecycle.cfg` if the product promise itself changed intentionally, and document the reason and evidence.
3. Rerun `/statechart`. If an invariant that previously failed now passes because you fixed a product bug, verify the check can still fail by briefly breaking the fix in a scratch copy of the model and confirming TLC catches it.
4. Update the Coverage Record and move the `Last verified sync commit` hash forward ONLY after you have confirmed that `ToolTurnLifecycle.tla` accurately describes the code at the new commit and `/statechart` produces the expected result.

## Known Baseline Findings (verified at `62f7681b446fcd3b459cb52eb9b939054fc56791`)

At `62f7681b446fcd3b459cb52eb9b939054fc56791`, TLC checks 4,406 distinct reachable states (8,137 states generated, <1 second):
- **Hold**: `NoUnapprovedToolRun`, `NoEarlyWriteRun`, `NoConcurrentWithWrite`, `NoDuplicateExecution`, `CheckpointBeforeMutation`, `SessionPairingExact`, `NoDeadlock`.
- **Fail**: None. Both baseline bugs from `e781deed4691d792a43ebba22d725324a4560909` remain resolved, and both new mid-turn steering transitions (`SteerMidStream`, `SteerMidBatch`) are verified:
  1. Late `ToolCallArgsDelta` / unclaimed early launches: `_finish` parses and validates `c.raw_args` first, `_claim(c, args)` matches on `(id, name)` and validated canonical `args` (reusing identical parsed args without duplicate execution, while invalid late deltas set `c.error`), and `_settle_unclaimed(claimed)` cancels and settles all unclaimed early `prep`/`task` futures before `_checkpoint` and foreground batches.
  2. `StreamRestart`: `TurnRunner.stream_model_turn` awaits `turn.executor.cancel()` before `_take` swaps to the fresh executor, settling any thread-backed early tasks before the restarted stream can run a write tool.
  3. Mid-turn steering (`SteerMidStream` and `SteerMidBatch`): reachability confirmed via temporary `phase /= "steered_stream"` and `phase /= "steered_batch"` invariants; mutation confirmed by dropping tool messages from `SteerMidBatch` and observing `SessionPairingExact` fail.

## Scope, Bounds, and Exclusions

- Verified bounds: 1 model turn, `Calls = {1, 2}` (Python call indices 0 and 1), `max_parallel = 2`, lead agent with checkpoints enabled, at most one `StreamRestart` (`streamGen` in `{1, 2}`), distinct `tool_call_id`s per turn, at most one mid-turn steer per turn (both steering actions are terminal; the next turn is outside the model).
- Assumptions: `Session.append` and `Session.repair` complete atomically in-process without disk failure; `PermissionEngine` rules and `bash_policy` classification are verified separately in `tests/test_prove_permission.py` and `tests/test_prove_bash_policy.py`.
- Not covered:
  - Steering that arrives just as an `Answered` text turn ends (`evaluate_termination` -> `NextTurn`): it runs no tools, so it is tested in `tests/test_mid_turn_injection.py` instead of modeled.
  - `prev.prep` chaining between two early-launched calls (`executor.py:286-287`), which requires at least 3 tool calls in one turn because `maybe_launch(k)` only fires when a higher-index `ToolCallStart` arrives.
  - The precompute compaction strategy's background Sidecar (`context/precompute.py`, `loop._precompute_phase`): it sends model requests only, runs no tool and appends no message, so it cannot reach the modelled turn lifecycle; its Swap replaces messages between turns like the synchronous compaction (not modeled; tested in `tests/test_compact_precompute.py`).
  - Multi-turn `CallBreaker` streak/denial memory across turns, `EventQueue` overflow/backpressure, `_post` (`after_call`) hook output rewriting, compaction between turns, and subagent/worktree concurrency (`task/store.py`, `tools/worktree.py`).
