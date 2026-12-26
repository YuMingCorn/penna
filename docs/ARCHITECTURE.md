# Penna architecture

[繁體中文](ARCHITECTURE.zh-TW.md)

Penna is a local terminal coding and data-analysis agent. This document describes its package boundaries, turn execution flow, runtime invariants, and verification layers. Domain terms are defined in [GLOSSARY.md](../GLOSSARY.md).

## Package boundaries

`src/penna/` splits into eleven domain subpackages. `tests/test_architecture_layers.py` enforces an acyclic dependency graph across them.

| Subpackage | Responsibility |
|---|---|
| `config/` | Constants, defaults, layered setting specs, permission modes and rules, and runtime tuning bounds. |
| `utils/` | Atomic file I/O, cross-process locks, secret redaction, path safety, shell helpers, and typed runtime events (`events.py`). |
| `sandbox/` | OS sandboxing backends (Windows Job Object, Linux bubblewrap, macOS seatbelt, Docker, WSL) and the domain-allowlist HTTP proxy (`proxy.py`). |
| `trace/` | Lossless execution trace recorder, observability log, diagnostics, redaction, and SFT and ATIF trajectory exporters (`recorder.py`, `diagnostics.py`, `export.py`, `observability.py`). |
| `model/` | OpenAI-compatible streaming client, native providers (Anthropic, Gemini, OpenAI Codex), pricing, dialect capability negotiation, JSON-schema structured outputs (`structured.py`), `RepetitionDetector`, `ModelPool` with `tier1` and `tier2` slot-aware dispatch, fail-closed `PermissionClassifier`, and circuit breakers. |
| `context/` | Append-only `Session` WAL with background single-writer batching (`session.py`), `ProjectContext` (project instructions, `skills/`, `plugins/`), scoped `memory/` store with background extraction and consolidation, frozen-prefix system prompt assembly, and multi-layer compaction (`compact.py`, `compact_clearing.py`, `rehydration.py`, `precompute.py`) with `<context-pointer>` recovery and `splitTurn` handling. |
| `permission/` | Deterministic `PermissionEngine` with six modes (including the three-tier `auto` fast path), lexical `Bash` policy, workspace trust gate, git-tree **Checkpoint** snapshots, and policy-driven tool visibility. |
| `task/` | File-locked session **Task** DAG store with owner handoff, background runner, and git **Worktree Isolation**. |
| `tools/` | Built-in tool registry (`files/` for `Read`, `Glob`, `Grep`, `Edit`, `Write`, and `images`, plus `Bash`, `Agent`, `Task*`, `Skill`, `ToolSearch`, `Monitor`, `AskUser`, `MergeWorktree`, `WebFetch`, deferred `ReadSessionArchive` over Session WAL in `archive.py`, optional `WebSearch`, and `Browser`), single-pipe SSH remote workspace backend (`remote/`), MCP client package (`mcp/`), AST symbols, and pre-permission `Tool.validate_args`. |
| `runtime/` | `agent/` state container (`RunConfig`, `RuntimeServices`, `AgentScope`, `defs`), `core/` (`TurnRunner`, `StreamingToolExecutor`, three-layer **Tiered Loop Guard**, `CompactionManager`, hooks), and `subagent/` (`AgentRegistry`, runner with forced tool-less wrap-up and **Partial Handoff**, policy). |
| `cli/` | Lazy-loaded startup (`launch.py` early alt-screen frame and background preload), `session_runner.py` session execution loop, `screen/` (`prompt_toolkit` fullscreen TUI), `render/` inline renderer, `panels/` 6-key directional **Slot-Action List** panels (`SettingsPanel`, `PluginsPanel`, `ActivityPanel`, `MemoryPanel`, `PagerPanel`), `commands/` slash dispatcher, `-p` pipe runner (deferring orchestration tools and avoiding ephemeral settings writes), `trace_cli.py`, and the ACP JSON-RPC 2.0 `stdio` adapter (`acp.py`). |

## Core turn flow

```text
User Input -> Slash and Multi-Skill Expansion -> TurnRunner.prepare_turn
  -> ModelPool.stream (frozen static prefix + dynamic tail + policy-masked tools)
  -> StreamingToolExecutor (pre-permission validate_args, read-only early launch,
     permission and OS sandbox checks, serialized writes after Checkpoint)
  -> Tiered Loop Guard and Compaction (Context Pointers on spill, clear, or summary)
  -> Subagent Wrap-up or Partial Handoff and Two-Tier Budgets
  -> Event Stream -> CLI, ACP, SDK, Session WAL, Execution Trace
```

## Core runtime invariants

1. **Deterministic control plane.** Safety boundaries, permissions, workspace trust, OS sandboxing, pre-mutation **Checkpoint** snapshots, pre-permission `Tool.validate_args`, and loop breakers execute in Python code rather than relying on model compliance.
2. **Policy-driven tool masking and Tiered Loop Guard.** Read-only modes (`plan`, `Explore`, and `Plan` subagents) omit mutating tool schemas before the request leaves the client. A peelable three-layer **Tiered Loop Guard** (`Rule`, `State`, `LLM`) stops exact repeats, cycles, denial or format loops, and runaway thinking.
3. **Cross-workspace KV-cache prefix stability, Context Pointers, and WAL archive retrieval.** The frozen `system` message contains only static blocks (`BASE` or `BASE_LEAN`, shell guidance, language, and static `<env>`). Volatile workspace fields (`Working directory`, `Is git repo`, `Remote target`, date, and permission mode) move into late-bound `<system-reminder>` messages, and empty read-only `<memory>` blocks are omitted. As a result, `system` and `tools` stay byte-identical across workspaces. Truncated or compacted outputs persist on disk behind structured `<context-pointer>` references readable via `Read(offset, limit)` or `Grep`, and compacted conversation spans stay queryable on demand through the deferred `ReadSessionArchive` tool.
4. **Non-blocking UI and resilient subagents.** The TUI event loop avoids blocking disk locks and subprocess clones. Each subagent runs with an isolated token budget, forced tool-less wrap-up at `max_turns`, deterministic **Partial Handoff** on abnormal exit, and serialized shared-workspace writes when git worktrees are unavailable.

## Verification layers

1. **Static, layer, startup, and harness gates (`scripts/verify.py`).** Ten non-CLI subpackages and all guard scripts pass `mypy --strict`, while `cli/` errors are ratcheted per file. `ruff` (including `ANN401`) and `scripts/guard.py` enforce zero bare `Any` (`quality.bare_any`), zero runtime module/subpackage cycles, monotonic debt baselines (`scripts/arch_baseline.json`), and zero mocks in `tests/e2e/test_*.py` and `tests/terminal/test_*.py`. `scripts/startup_probe.py` enforces cold-start module and memory budgets, and `scripts/harness_audit.py` verifies deterministic WAL, trace, TUI quiescence, render-cache, CI, and cross-OS hygiene invariants (H1–H7).
2. **Unit, property, and invariant suites (`tests/test_*.py`).** Hypothesis property models, compaction and stream proofs, sandbox and permission boundary tests, WAL crash recovery, and behavioral replay tests.
3. **Zero-mock E2E and real-PTY suites (`tests/e2e/`, `tests/terminal/`).** Real subprocess, loopback HTTP, filesystem, git, and ConPTY or PTY tests covering wire failures, recovery, plugins, MCP, failover, and concurrency.
4. **Live model benchmarks (`benchmarks/`).** Public datasets graded deterministically against local model endpoints.
