# Penna Architecture

[繁體中文](ARCHITECTURE.zh-TW.md)

Penna is a local terminal coding and data-analysis agent harness. This document maps module boundaries, execution flow, and core runtime invariants. Domain terms are defined in [GLOSSARY.md](../GLOSSARY.md).

## Package Boundaries

`src/penna/` is organized into eleven domain subpackages enforced by `tests/test_architecture_layers.py`:

- `config/`: constants, defaults, layered setting specs, permission modes/rules, and runtime tuning bounds.
- `utils/`: atomic file I/O, cross-process locks, secret redaction, path safety, shell helpers, and typed runtime events (`events.py`).
- `sandbox/`: OS sandboxing backends (Windows Job Object / Linux bubblewrap / macOS seatbelt / Docker / WSL) and domain-allowlist HTTP proxy (`proxy.py`).
- `trace/`: lossless execution trace recorder, observability log, diagnostics, redaction, and SFT/ATIF trajectory exporters (`recorder.py`, `diagnostics.py`, `export.py`, `observability.py`).
- `model/`: OpenAI-compatible streaming client, native providers (Anthropic, Gemini, OpenAI Codex), pricing, dialect capability negotiation, structured JSON-schema outputs (`structured.py`), `RepetitionDetector`, `ModelPool` with `tier1`/`tier2` slot-aware dispatch, fail-closed `PermissionClassifier`, and circuit breakers.
- `context/`: append-only `Session` WAL, `ProjectContext` (project instructions, `skills/`, `plugins/`), scoped `memory/` store with background extraction and consolidation, frozen-prefix system prompt assembly, and multi-layer compaction with `<context-pointer>` recovery and `splitTurn` boundary handling.
- `permission/`: deterministic `PermissionEngine` with six modes (including three-tier `auto` fast-path), lexical `Bash` policy, workspace trust gate, git-tree **Checkpoint** snapshots, and policy-driven tool visibility.
- `task/`: file-locked session **Task** DAG store with owner handoff, background runner, and git **Worktree Isolation**.
- `tools/`: built-in tool registry (`files/` for `Read`/`Glob`/`Grep`/`Edit`/`Write`/`images`, `Bash`, `Agent`, `Task*`, `Skill`, `ToolSearch`, `Monitor`, `AskUser`, `MergeWorktree`, `WebFetch`, optional `WebSearch` and `Browser`), modern MCP client package (`mcp/`), AST symbols, and pre-permission `Tool.validate_args`.
- `runtime/`: `agent/` state container (`RunConfig`, `RuntimeServices`, `AgentScope`, `defs`), `core/` (`TurnRunner` loop, `StreamingToolExecutor`, three-layer **Tiered Loop Guard**, `CompactionManager`, hooks), and `subagent/` (`AgentRegistry`, runner with forced tool-less wrap-up and **Partial Handoff**, policy).
- `cli/`: lazy-loaded startup (`launch.py` early alt-screen frame + background preload), `screen/` (`prompt_toolkit` fullscreen TUI), `render/` inline turn & card renderer, `panels/` 6-key D-pad **Slot-Action List** modal panels (`SettingsPanel`, `PluginsPanel`, `ActivityPanel`, `MemoryPanel`, `PagerPanel`; ADR 0012), `commands/` slash command dispatcher, `-p` single-shot pipe runner (with deferred orchestration tools and zero ephemeral settings writes), `trace_cli.py`, and ACP JSON-RPC 2.0 `stdio` adapter (`acp.py`).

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
3. **Cross-Workspace KV-Cache Prefix Stability & Context Pointers**: The frozen `system` message contains only static blocks (`BASE`/`BASE_LEAN`, shell guidance, language, static `<env>`), while volatile per-workspace state (`Working directory`, `Is git repo`, `Remote target`, date, permission mode) lives in late-bound `<system-reminder>` and empty read-only `<memory>` is omitted so `system` and `tools` remain byte-identical across workspaces. Truncated or compacted outputs persist on disk behind structured `<context-pointer>` references readable via `Read(offset, limit)` or `Grep`.
4. **Non-Blocking UI & Resilient Subagents**: The TUI event loop never runs blocking disk locks or subprocess clones. Subagents run with isolated per-child token budgets, forced tool-less wrap-up on `max_turns`, deterministic **Partial Handoff** on abnormal exit, and default shared-workspace writer serialization when worktrees are unavailable.

## Verification Layers

1. **Static & Layer Gates**: `mypy --strict` across all ten non-CLI subpackages, `ruff` static checks, and `tests/test_architecture_layers.py` (acyclic package DAG and zero mocks in `tests/e2e/test_*.py`).
2. **Unit, Property & Invariant Suites (`tests/test_*.py`)**: Hypothesis property models, compaction/stream/persistence proofs, sandbox and permission boundary tests, WAL crash recovery, and behavioral replay gates.
3. **Zero-Mock E2E & Real-PTY Suites (`tests/e2e/`, `tests/terminal/`)**: Real subprocess, loopback HTTP, filesystem/git, and ConPTY/PTY tests covering wire failures, recovery, plugins/MCP, failover, and concurrency.
4. **Live Harness Benchmarks (`benchmarks/`)**: Objective public datasets run against local model endpoints.
