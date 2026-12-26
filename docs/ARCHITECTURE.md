# Penna architecture

[繁體中文](ARCHITECTURE.zh-TW.md)

Penna is a local coding and data-analysis agent with a terminal UI and a loopback Web Studio UI. This reference describes its package boundaries, turn execution flow, runtime invariants, and verification layers. Domain terms are defined in [GLOSSARY.md](../GLOSSARY.md).

## Package boundaries

`src/penna/` splits into twelve domain subpackages (219 Python files, 105,347 lines). `tests/test_architecture_layers.py` and `scripts/guard.py` enforce an acyclic dependency graph across them. Run `uv run python scripts/codemap.py` to regenerate the AST index in `CODEBASE_MAP.md`.

| Subpackage | Responsibility |
|---|---|
| `config/` | Constants, defaults, layered setting specs, permission modes and rules, and runtime tuning bounds. |
| `utils/` | Atomic file I/O, cross-process locks, multimodal user attachments (`attachments.py`), secret redaction, path safety, remote SSH URI helpers, shell helpers, and typed runtime events (`events.py`). |
| `sandbox/` | OS sandboxing backends (Windows Job Object, Linux bubblewrap, macOS seatbelt, Docker, WSL) and the domain-allowlist HTTP proxy (`proxy.py`). |
| `trace/` | Lossless execution trace recorder, observability log, diagnostics, redaction, and SFT and ATIF trajectory exporters (`recorder.py`, `diagnostics.py`, `export.py`, `observability.py`). |
| `model/` | OpenAI-compatible streaming client, native providers (Anthropic, Gemini, OpenAI Codex), pricing, dialect capability negotiation, JSON-schema structured outputs (`structured.py`), `RepetitionDetector`, `ModelPool` with `tier1` and `tier2` slot-aware dispatch, fail-closed `PermissionClassifier`, and circuit breakers. |
| `context/` | Append-only `Session` WAL with background single-writer batching (`session.py`), `ProjectContext` (project instructions, `skills/`, `plugins/`), scoped `memory/` store with background extraction and consolidation, frozen-prefix system prompt assembly, and multi-layer compaction (`compact.py`, `compact_clearing.py`, `rehydration.py`, `precompute.py`) with `<context-pointer>` recovery and `splitTurn` handling. |
| `permission/` | Deterministic `PermissionEngine` with six modes (including the three-tier `auto` fast path), lexical `Bash` policy, read-deny filters (`read_filters.py`), workspace trust gate, git-tree **Checkpoint** snapshots, and policy-driven tool visibility. |
| `task/` | File-locked session **Task** DAG store with owner handoff, background runner, and git **Worktree Isolation**. |
| `tools/` | Built-in tool registry (`files/` for `Read`, `Glob`, `Grep`, `Edit`, `Write`, and `images`, plus `NotebookEdit`, `Bash`, `BashOutput`, `Monitor`, `KillShell`, `Agent`, `Task*`, `Skill`, `ToolSearch`, `AskUser`, `EnterPlanMode`, `ExitPlanMode`, `MergeWorktree`, `EnterWorktree`, `ExitWorktree`, `WebFetch`, deferred `ReadSessionArchive` over Session WAL in `archive.py`, optional `WebSearch`, and `Browser`), single-pipe SSH remote workspace backend (`remote/`), MCP client package (`mcp/` with `ListMcpResources` and `ReadMcpResource`), AST symbols, and pre-permission `Tool.validate_args`. |
| `runtime/` | `agent/` state container (`RunConfig`, `RuntimeServices`, `AgentScope`, `defs`, `wiring`), `core/` (`TurnRunner`, `StreamingToolExecutor`, three-layer **Tiered Loop Guard**, `CompactionManager`, hooks, replay), and `subagent/` (`AgentRegistry`, runner with forced tool-less wrap-up and **Partial Handoff**, policy, slots, timeline). |
| `web/` | Local loopback Starlette and Uvicorn ASGI server (`server.py`, `cli_entry.py`), `OriginGuardMiddleware` and path containment (`security.py`), backpressure WebSocket hub (`hub.py`), unified `ApprovalBroker` (`approvals.py`), multi-project `SessionManager` (`manager.py`, `projects.py`), REST routes (`routes_core.py`, `routes_files.py`, `routes_manage.py`), and the prebuilt React SPA in `src/penna/web/static/`. |
| `cli/` | Lazy-loaded startup (`launch.py` early alt-screen frame and background preload), `session_runner.py` session execution loop, `screen/` (`prompt_toolkit` fullscreen TUI), `render/` inline renderer with Sunset theme, `panels/` 6-key directional **Slot-Action List** panels (`SettingsPanel`, `PluginsPanel`, `ActivityPanel`, `MemoryPanel`, `PagerPanel`), `commands/` slash dispatcher (44 commands including `/attach`), `-p` pipe runner, `trace_cli.py`, and the ACP JSON-RPC 2.0 `stdio` adapter (`acp.py`). |

## Core turn flow

```text
User Input (text or UserAttachment) -> Slash and Multi-Skill Expansion -> TurnRunner.prepare_turn
  -> ModelPool.stream (frozen static prefix + dynamic tail + policy-masked tools)
  -> StreamingToolExecutor (pre-permission validate_args, read-only early launch,
     permission and OS sandbox checks, serialized writes after Checkpoint)
  -> Tiered Loop Guard and Compaction (Context Pointers on spill, clear, or summary)
  -> Subagent Wrap-up or Partial Handoff and Two-Tier Budgets
  -> Event Stream -> CLI, Web Studio (HTTP and WebSocket), ACP, SDK, Session WAL, Execution Trace
```

## Core runtime invariants

1. **Deterministic control plane.** Safety boundaries, permissions, workspace trust, OS sandboxing, pre-mutation **Checkpoint** snapshots, pre-permission `Tool.validate_args`, and loop breakers execute in Python code rather than relying on model compliance.
2. **Policy-driven tool masking and Tiered Loop Guard.** Read-only modes (`plan`, `Explore`, and `Plan` subagents) omit mutating tool schemas before the request leaves the client. A peelable three-layer **Tiered Loop Guard** (`Rule`, `State`, `LLM`) stops exact repeats, cycles, denial or format loops, and runaway thinking.
3. **Cross-workspace KV-cache prefix stability, Context Pointers, and WAL archive retrieval.** The frozen `system` message contains only static blocks (`BASE` or `BASE_LEAN`, shell guidance, language, and static `<env>`). Volatile workspace fields (`Working directory`, `Is git repo`, `Remote target`, date, and permission mode) move into late-bound `<system-reminder>` messages, and empty read-only `<memory>` blocks are omitted. As a result, `system` and `tools` stay byte-identical across workspaces. Truncated or compacted outputs persist on disk behind structured `<context-pointer>` references readable via `Read(offset, limit)` or `Grep`, and compacted conversation spans stay queryable on demand through the deferred `ReadSessionArchive` tool.
4. **Non-blocking UI and resilient subagents.** Neither the TUI event loop nor the Web Studio server blocks on disk locks or subprocess clones. Each subagent runs with an isolated token budget, forced tool-less wrap-up at `max_turns`, deterministic **Partial Handoff** on abnormal exit, and serialized shared-workspace writes when git worktrees are unavailable.

## Verification layers

1. **Static, layer, startup, and audit gates (`scripts/verify.py`).** Eleven non-CLI subpackages (including `web/`) and all guard scripts pass `mypy --strict`, while `cli/` errors are ratcheted per file. `ruff` (including `ANN401`) and `scripts/guard.py` enforce zero bare `Any` (`quality.bare_any`), zero runtime module or subpackage cycles, monotonic debt baselines (`scripts/arch_baseline.json`), and zero mocks in `tests/e2e/test_*.py` and `tests/terminal/test_*.py`. `scripts/startup_probe.py` enforces cold-start module and memory budgets, and `scripts/harness_audit.py` verifies deterministic WAL, trace, TUI quiescence, render-cache, CI, barrel, and cross-OS hygiene invariants (H1 through H8).
2. **Unit, property, and invariant suites (`tests/test_*.py`).** Hypothesis property models, compaction and stream proofs, sandbox and permission boundary tests, WAL crash recovery, Web UI protocol tests, and behavioral replay tests.
3. **Zero-mock E2E and real-PTY suites (`tests/e2e/`, `tests/terminal/`).** Real subprocess, loopback HTTP, filesystem, git, and ConPTY or PTY tests covering wire failures, recovery, plugins, MCP, failover, and concurrency.
4. **Live model benchmarks (`benchmarks/`).** Public datasets graded deterministically against local model endpoints.
