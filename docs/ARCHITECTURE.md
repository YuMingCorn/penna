# Penna Architecture

Penna is a local terminal coding and data-analysis agent harness. This document is the single high-level map of module boundaries, data flow, and architectural invariants. Domain terms live in [GLOSSARY.md](../GLOSSARY.md); irreversible trade-offs live in [docs/adr/](./adr/).

## Package Boundaries

`src/penna/` is organized into nine subpackages (`tests/test_architecture_layers.py` enforces layer hygiene):

- `config/`: constants, defaults, and runtime tuning bounds.
- `utils/`: atomic file I/O, bounded cross-process locks, and path/text helpers.
- `model/`: OpenAI-compatible streaming client, stream `RepetitionDetector`, `ModelPool` with `tier1`/`tier2` slot-aware dispatch (ADR 0014), and node circuit breakers.
- `context/`: append-only `Session` WAL, `ProjectContext` (`AGENTS.md`, **Skills**, **Plugin Packs**, **Plugin Marketplaces**), **Memory Store** / **Memory Extraction**, modular static+dynamic system prompt (ADR 0002), and compaction with **Context Pointers**.
- `permission/`: deterministic `PermissionEngine`, lexical `Bash` policy, workspace trust gate, **Checkpoint** snapshots, and policy-driven tool visibility.
- `task/`: session **Task** DAG store with owner handoff and **Worktree Isolation** metadata (ADR 0008).
- `tools/`: built-in tool registry (`Read`, `Glob`, `Grep`, `Edit`, `Write`, `Bash`, `Agent`, `Task*`, `Skill`, `ToolSearch`, `Monitor`, `AskUser`, `MergeWorktree`, optional `Browser`) governed by ADR 0004.
- `runtime/`: `Agent` state container (`RunConfig`, `RuntimeServices`, `AgentScope`), `TurnRunner` loop, `StreamingToolExecutor`, **Tiered Loop Guard** (ADR 0017), `CompactionManager`, `AgentRegistry`, subagent runner, and trace recorder.
- `cli/`: `prompt_toolkit` fullscreen TUI (`FullScreen`), inline turn renderer, fixed single-line status bar, modal panels (`SettingsPanel`, `PluginsPanel`, `ActivityPanel` via `Ctrl+G`, `PagerPanel`, ADR 0009, ADR 0010, and ADR 0018), slash command dispatcher, and completion.

## Core Turn Flow

```
User Input -> Slash / Multi-Skill Expansion -> TurnRunner.prepare_turn
  -> ModelPool.stream (frozen static prefix + dynamic tail + policy-masked tools)
  -> StreamingToolExecutor (read-only early launch, serialized writes after Checkpoint)
  -> Stuck Detector & Compaction (Context Pointers on spill/clear/summary)
  -> Event Stream -> CLI Renderer / Session WAL / Trace
```

## Four Orthogonal Runtime Invariants

1. **Deterministic Control Plane (ADR 0005)**: Safety boundaries, permissions, workspace trust, **Checkpoint** before mutation, and loop control live in deterministic Python code, not model compliance.
2. **Policy-Driven Tool Masking and Tiered Loop Guard (ADR 0017)**: Read-only modes (**Plan Mode**, `Explore` and `Plan` subagents) omit mutating tool schemas at source. A peelable three-layer **Tiered Loop Guard** (`Rule`, `State`, and `LLM`, with independent default-on toggles) tracks normalized tool outcomes, range-aware read progress, and `thinking_runaway`, invalidates read state on compaction, escalates via `doom_loop` (user confirmation or bounded `TerminalError`) instead of repeating identical error strings, and runs Tier 3 fail-open inside `TurnRunner.evaluate_termination()` after `CommitTurn`. Compaction owns its own failure and refill-thrash breakers.
3. **KV-Cache Prefix Stability & Context Pointers (ADR 0002, ADR 0004)**: System prompts order slow-changing blocks first (`BASE`, `<env>` without volatile date, `<shell-notes>`, `<language>`, `~/.penna/system-append.md`, project context) and volatile mode blocks last. Truncated or compacted outputs persist under user-side session storage and leave a structured `<context-pointer>` readable via `Read(offset, limit)` or `Grep`.
4. **Non-Blocking Terminal & Isolated Concurrency (ADR 0007, ADR 0009, ADR 0010, ADR 0013, ADR 0018)**: The TUI asyncio event loop never runs blocking disk locks, full-directory hashes, or `git clone` subprocesses. Startup memory and task status snapshots are read-only and off-thread. **Plugin Packs** load declarative **Skills** and **Named Agents** immediately under `<Prefix>:<name>`, while bundled `hooks` and `mcpServers` remain disabled until explicit user approval.

## Verification Pyramid (ADR 0016)

Detailed submodule architecture, decision flowcharts, and sequence diagrams live in [internal/README.md](../internal/README.md).

1. **Static & Layer Gates**: `uv run mypy` (strict on `runtime`, `context`, `model`) and `tests/test_architecture_layers.py` (enforcing zero mocks in `tests/e2e/test_*.py`) + `tests/test_spec_consistency.py`.
2. **Core Invariant Floor (`tests/test_*.py`, 38 suites)**: Hypothesis property tests, formal policy/compaction/stream/persistence proofs, security containment boundaries, OS process-tree cleanup, WAL crash recovery, and the behavioral eval gate (`tests/test_behavioral_eval_gate.py`).
3. **Aggressive Zero-Mock Offline E2E & Terminal Suites (`tests/e2e/`, `tests/terminal/`)**: 1,100+ real subprocess, loopback HTTP, NTFS/git, and ConPTY E2E tests covering wire chaos, Windows filesystem chaos, process/signal recovery, security red-teaming, compaction/loop torture, plugins/skills/MCP, failover routing, and multi-instance concurrency.
4. **Formal Turn-Lifecycle Model**: `.agents/skills/verify-tool-turn-lifecycle/ToolTurnLifecycle.tla` checked exhaustively by TLC whenever `executor.py`, `loop.py`, `session.py`, `client.py`, or `pool.py` changes.
5. **Live Harness Benchmark (`benchmarks/`)**: Objective zero-auth public datasets (Aider Polyglot Python, DABench, DABstep, FinanceBench, RepoQA, Security IPI, BFCL) run sequentially against local model endpoints with head-to-head `mcode` A/B scorecards.
