# Penna Architecture

[繁體中文](ARCHITECTURE.zh-TW.md)

Penna is a local terminal coding and data-analysis agent harness. This document maps module boundaries, execution flow, and core runtime invariants. Domain terms are defined in [GLOSSARY.md](../GLOSSARY.md).

## Package Boundaries

`src/penna/` is organized into nine acyclic subpackages enforced by `tests/test_architecture_layers.py`:

- `config/`: constants, defaults, layered setting specs, and runtime tuning bounds.
- `utils/`: atomic file I/O, cross-process locks, secret redaction, OS sandboxing (`sandbox.py`, `sandbox_proxy.py`), pricing, and observability.
- `model/`: OpenAI-compatible streaming client, native providers (Anthropic, Gemini, OpenAI Codex), dialect capability negotiation, structured JSON-schema outputs (`structured.py`), `RepetitionDetector`, `ModelPool` with `tier1`/`tier2` slot-aware dispatch, fail-closed `PermissionClassifier`, and circuit breakers.
- `context/`: append-only `Session` WAL, `ProjectContext` (project instructions, skills, plugin packs, marketplaces), scoped memory store with background extraction and consolidation, frozen-prefix system prompt assembly, and multi-layer compaction with `<context-pointer>` recovery and `splitTurn` boundary handling.
- `permission/`: deterministic `PermissionEngine` with six modes (including three-tier `auto` fast-path), lexical `Bash` policy, workspace trust gate, git-tree **Checkpoint** snapshots, and policy-driven tool visibility.
- `task/`: file-locked session **Task** DAG store with owner handoff, background runner, and git **Worktree Isolation**.
- `tools/`: built-in tool registry (`Read`, `Glob`, `Grep`, `Edit`, `Write`, `Bash`, `Agent`, `Task*`, `Skill`, `ToolSearch`, `Monitor`, `AskUser`, `MergeWorktree`, `WebFetch`, optional `WebSearch` and `Browser`), modern MCP client (`mcp.py`, `mcp_http.py`, `mcp_oauth.py`, `mcp_elicitation.py`), AST symbols, and pre-permission `Tool.validate_args`.
- `runtime/`: `Agent` state container (`RunConfig`, `RuntimeServices`, `AgentScope`), `TurnRunner` loop, `StreamingToolExecutor`, three-layer **Tiered Loop Guard**, `CompactionManager`, `AgentRegistry`, subagent runner with forced tool-less wrap-up and **Partial Handoff**, and lossless execution trace + diagnostics/replay (`trace.py`, `trace_export.py`, `trace_diagnostics.py`, `trace_replay.py`, `trace_cli.py`).
- `cli/`: `prompt_toolkit` fullscreen TUI, inline turn renderer, fixed single-line status bar, modal panels (`SettingsPanel`, `PluginsPanel`, `ActivityPanel`, `PagerPanel`), slash command dispatcher, `-p` single-shot pipe runner, and ACP JSON-RPC 2.0 `stdio` adapter (`acp.py`).

## Core Turn Flow

```text
User Input -> Slash / Multi-Skill Expansion -> TurnRunner.prepare_turn
  -> ModelPool.stream (frozen static prefix + dynamic tail + policy-masked tools)
  -> StreamingToolExecutor (pre-permission validate_args, read-only early launch,
     permission & OS sandbox checks, serialized writes after Checkpoint)
  -> Tiered Loop Guard & Compaction (Context Pointers on spill/clear/summary)
  -> Subagent Wrap-up / Partial Handoff & Two-Tier Budgets
  -> Event Stream -> CLI / ACP / SDK / Session WAL / Execution Trace
```

## Core Runtime Invariants

1. **Deterministic Control Plane**: Safety boundaries, permissions, workspace trust, OS sandboxing, **Checkpoint** before mutation, pre-permission `Tool.validate_args`, and loop breakers live in deterministic Python code rather than model compliance.
2. **Policy-Driven Tool Masking & Tiered Loop Guard**: Read-only modes (`plan`, `Explore`, `Plan` subagents) omit mutating tool schemas at source. A peelable three-layer **Tiered Loop Guard** (`Rule`, `State`, `LLM`) bounds exact repeats, cycles, denial/format loops, and runaway thinking.
3. **KV-Cache Prefix Stability & Context Pointers**: System prompts place slow-changing blocks first and volatile reminders outside the static prefix. Truncated or compacted outputs persist on disk behind structured `<context-pointer>` references readable via `Read(offset, limit)` or `Grep`.
4. **Non-Blocking UI & Resilient Subagents**: The TUI event loop never runs blocking disk locks or subprocess clones. Subagents run with isolated per-child token budgets, forced tool-less wrap-up on `max_turns`, deterministic **Partial Handoff** on abnormal exit, and default shared-workspace writer serialization when worktrees are unavailable.

## Verification Layers

1. **Static & Layer Gates**: `mypy --strict` across the eight non-CLI subpackages, `ruff` static checks, and `tests/test_architecture_layers.py` (acyclic package DAG and zero mocks in `tests/e2e/test_*.py`).
2. **Unit, Property & Invariant Suites (`tests/test_*.py`)**: Hypothesis property models, compaction/stream/persistence proofs, sandbox and permission boundary tests, WAL crash recovery, and behavioral replay gates.
3. **Zero-Mock E2E & Real-PTY Suites (`tests/e2e/`, `tests/terminal/`)**: Real subprocess, loopback HTTP, filesystem/git, and ConPTY/PTY tests covering wire failures, recovery, plugins/MCP, failover, and concurrency.
4. **Live Harness Benchmarks (`benchmarks/`)**: Objective public datasets run against local model endpoints.
