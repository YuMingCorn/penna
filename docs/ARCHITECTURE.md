# Penna Architecture

Penna is a local terminal coding and data-analysis agent harness. This document is the single high-level map of module boundaries, data flow, and architectural invariants. Domain terms live in [GLOSSARY.md](../GLOSSARY.md); irreversible trade-offs live in [docs/adr/](./adr/).

## Package Boundaries

`src/penna/` is organized into nine subpackages (`tests/test_architecture_layers.py` enforces layer hygiene):

- `config/`: constants, defaults, and runtime tuning bounds.
- `utils/`: atomic file I/O, bounded cross-process locks, and path/text helpers.
- `model/`: OpenAI-compatible streaming client, stream `RepetitionDetector`, `ModelPool` with `tier1`/`tier2` slot-aware dispatch (ADR 0014), fail-closed `PermissionClassifier` with deterministic environment facts and truncation markers (ADR 0005), and node circuit breakers.
- `context/`: append-only `Session` WAL, `ProjectContext` (`AGENTS.md`, **Skills** with bundled `skill-creator` protected from plugin budget starvation, **Plugin Packs**, **Plugin Marketplaces**), **Memory Store** / zero-tool **Memory Extraction** and threshold-gated **Memory Consolidation** (ADR 0007), modular static+dynamic system prompt (ADR 0002), and compaction with **Context Pointers** and `splitTurn` boundary handling.
- `permission/`: deterministic `PermissionEngine` with three-tier `auto` mode fast-path (ADR 0005), lexical `Bash` policy, workspace trust gate, **Checkpoint** snapshots, and policy-driven tool visibility.
- `task/`: session **Task** DAG store with owner handoff and **Worktree Isolation** metadata (ADR 0008).
- `tools/`: built-in tool registry (`Read`, `Glob`, `Grep`, `Edit`, `Write`, `Bash`, `Agent`, `Task*`, `Skill`, `ToolSearch`, `Monitor`, `AskUser`, `MergeWorktree`, optional `Browser`) governed by ADR 0004, with pre-permission `Tool.validate_args` and UTF-8/BOM-aware binary detection.
- `runtime/`: `Agent` state container (`RunConfig`, `RuntimeServices`, `AgentScope`), `TurnRunner` loop, `StreamingToolExecutor`, **Tiered Loop Guard** with Tier-1 argument-agnostic denial/format breakers (ADR 0017), `CompactionManager`, `AgentRegistry`, subagent runner with forced tool-less wrap-up, deterministic **Partial Handoff**, two-tier token budgets, and shared-workspace writer serialization (ADR 0019), and trace recorder.
- `cli/`: `prompt_toolkit` fullscreen TUI (`FullScreen`), inline turn renderer, zero-jitter fixed single-line status bar with hysteresis footer, modal panels (`SettingsPanel`, `PluginsPanel`, `ActivityPanel` via `Ctrl+G`, `PagerPanel`, ADR 0009, ADR 0010, and ADR 0018), slash command dispatcher, and completion.

## Core Turn Flow

```
User Input -> Slash / Multi-Skill Expansion -> TurnRunner.prepare_turn
  -> ModelPool.stream (frozen static prefix + dynamic tail + policy-masked tools)
  -> StreamingToolExecutor (pre-permission validate_args, read-only early launch,
     three-tier auto permission, serialized writes after Checkpoint)
  -> Tiered Loop Guard & Compaction (Context Pointers on spill/clear/summary)
  -> Subagent Wrap-up / Partial Handoff & Two-Tier Budgets (ADR 0019)
  -> Event Stream -> CLI Renderer / Session WAL / Trace
```

## Four Orthogonal Runtime Invariants

1. **Deterministic Control Plane (ADR 0005)**: Safety boundaries, permissions, workspace trust, **Checkpoint** before mutation, pre-permission `Tool.validate_args`, and loop control live in deterministic Python code, not model compliance. In `auto` mode, non-sensitive workspace-local `Write`/`Edit` pass deterministically backed by **Checkpoint** and Git rollback while protected paths prompt directly and `Bash`/network/MCP/external actions stay behind the fail-closed `PermissionClassifier`.
2. **Policy-Driven Tool Masking and Tiered Loop Guard (ADR 0017)**: Read-only modes (**Plan Mode**, `Explore` and `Plan` subagents) omit mutating tool schemas at source. A peelable three-layer **Tiered Loop Guard** (`Rule`, `State`, and `LLM`, with independent default-on toggles) enforces exact-repeat, cycle (`k = 2..6`), argument-agnostic `classifier`/`hook` denial and format-error breakers, range-aware read progress, and `thinking_runaway`, invalidates read state on compaction, escalates via interactive `ask` or `doom_loop`, and runs Tier 3 fail-open inside `TurnRunner.evaluate_termination()` after `CommitTurn`. Compaction owns its own failure and refill-thrash breakers.
3. **KV-Cache Prefix Stability & Context Pointers (ADR 0002, ADR 0004, ADR 0007)**: System prompts order slow-changing blocks first (`BASE`, `<env>` declaring `.penna/skills/` without volatile date, `<shell-notes>`, `<language>`, `~/.penna/system-append.md`, project context with prioritized bundled `skill-creator`) and volatile mode blocks last. Truncated or compacted outputs persist under user-side session storage and leave a structured `<context-pointer>` readable via `Read(offset, limit)` or `Grep`. **Memory Extraction** excludes harness workarounds and transient progress, injects the authoritative date, and triggers zero-tool **Memory Consolidation** asynchronously when store thresholds and cooldowns are met.
4. **Non-Blocking Terminal & Resilient Subagent Concurrency (ADR 0009, ADR 0010, ADR 0013, ADR 0018, ADR 0019)**: The TUI asyncio event loop never runs blocking disk locks, full-directory hashes, or `git clone` subprocesses, and presents a fixed single-line status bar plus on-demand `Ctrl+G` modal activity viewer. Every **Subagent** runs with an independent per-child token budget (`window * 25`) under an outer auto spawn-gating ceiling (`window * 100`) or explicit hard cap, finishes `max_turns` with one forced `tools=[]` wrap-up turn and abnormal exits with a zero-LLM **Partial Handoff**, escapes internal control tags, and serializes non-worktree mutating **Background Subagents** unless callers opt into `isolation="shared"`.

## Architecture and Flow Diagrams

High-resolution 4K PNG and lossless vector SVG diagrams live in [docs/diagrams/](./diagrams/):

| Diagram | Scope | Files |
|---|---|---|
| System overview | Nine-package Layered Hub overview, control plane, runtime core, and persistence | [PNG](./diagrams/penna-architecture.png) / [SVG](./diagrams/penna-architecture.svg) |
| Main turn sequence | End-to-end streaming turn, early read preparation, Checkpoint, Loop Guard, and Subagent wrap-up | [PNG](./diagrams/penna-main-loop-sequence.png) / [SVG](./diagrams/penna-main-loop-sequence.svg) |
| Permission decision flow | Workspace Trust Gate, pre-permission `validate_args`, three-tier `auto` split, and classifier escalation | [PNG](./diagrams/penna-sub-permission-flow.png) / [SVG](./diagrams/penna-sub-permission-flow.svg) |
| Compaction pipeline | Spill, Layer-1 clear, Layer-2 `splitTurn` summary, `Sidecar` precompute, and rehydration | [PNG](./diagrams/penna-sub-compaction-flow.png) / [SVG](./diagrams/penna-sub-compaction-flow.svg) |
| Memory lifecycle | M3 store, anti-pollution extraction, SHA-256 CAS, and threshold-gated background consolidation | [PNG](./diagrams/penna-sub-memory-flow.png) / [SVG](./diagrams/penna-sub-memory-flow.svg) |
| Model pool & routing | `tier1`/`tier2` slot-aware `dispatch_auxiliary`, `/slots` probing, and circuit breakers | [PNG](./diagrams/penna-sub-model-pool.png) / [SVG](./diagrams/penna-sub-model-pool.svg) |
| Tools, tasks & subagents | Built-in tools, Task DAG, two-tier subagent budgets, Partial Handoff, and shared-workspace queue | [PNG](./diagrams/penna-sub-tools-task.png) / [SVG](./diagrams/penna-sub-tools-task.svg) |
| CLI, TUI & context | Zero-jitter status bar, `Ctrl+G` ActivityPanel, prompt assembly, Plugin Packs, and Skills | [PNG](./diagrams/penna-sub-cli-context.png) / [SVG](./diagrams/penna-sub-cli-context.svg) |

## Verification Pyramid (ADR 0016)

1. **Static & Layer Gates**: `uv run mypy` (strict on `runtime`, `context`, `model`; 46 source files) and `tests/test_architecture_layers.py` (enforcing zero mocks in `tests/e2e/test_*.py`) + `tests/test_spec_consistency.py`.
2. **Core Invariant Floor (`tests/test_*.py`, 50 suites)**: Hypothesis property tests, formal policy/compaction/stream/persistence proofs, security containment boundaries, OS process-tree cleanup, WAL crash recovery, ADR 0017/0018/0019 invariant suites, and the behavioral eval gate (`tests/test_behavioral_eval_gate.py`).
3. **Aggressive Zero-Mock Offline E2E & Terminal Suites (`tests/e2e/`, `tests/terminal/`, 29 files)**: 1,200+ real subprocess, loopback HTTP, NTFS/git, and ConPTY E2E tests covering wire chaos, Windows filesystem chaos, process/signal recovery, security red-teaming, compaction/loop torture, plugins/skills/MCP, failover routing, and multi-instance concurrency.
4. **Formal Turn-Lifecycle Model**: `.agents/skills/verify-tool-turn-lifecycle/ToolTurnLifecycle.tla` checked exhaustively by TLC (12,032 generated / 6,960 distinct states, depth 20, 0 errors) whenever `executor.py`, `loop.py`, `session.py`, `client.py`, or `pool.py` changes.
5. **Live Harness Benchmark (`benchmarks/`)**: Objective zero-auth public datasets (Aider Polyglot Python, DABench, DABstep, FinanceBench, RepoQA, Security IPI, BFCL) run sequentially against local model endpoints with head-to-head `mcode` A/B scorecards.
