# Penna architecture

[繁體中文](ARCHITECTURE.zh-TW.md)

Penna is a local coding and data-analysis agent with a terminal UI and a loopback Web Studio UI. This reference describes its package boundaries, turn execution flow, runtime invariants, and verification layers. Domain terms are defined in [GLOSSARY.md](../GLOSSARY.md).

## Package boundaries

`src/penna/` splits into 12 domain subpackages. `tests/test_architecture_layers.py` and `scripts/guard.py` enforce an acyclic dependency graph across them. Run `uv run python scripts/codemap.py` to regenerate the AST index and file counts.

| Subpackage | Responsibility |
|---|---|
| `config/` | Constants, defaults, layered setting specs, permission modes and rules, and runtime tuning bounds. |
| `utils/` | Atomic file I/O, cross-process locks, multimodal user attachments (`attachments/` with `models.py`, `codecs.py`, and `store.py`), secret redaction, path safety, remote SSH URI helpers, shell helpers, typed runtime events, and `ActivityRegistry` (`events.py`). |
| `sandbox/` | OS sandboxing backends (Windows `mxc` and Job Object, Linux `bwrap` with `--unshare-net` and `AF_UNIX` proxy bridge, macOS seatbelt, Docker, and WSL) and the domain-allowlist HTTP proxy (`proxy.py`). |
| `trace/` | Lossless execution trace recorder, observability log, diagnostics, redaction, and SFT and ATIF trajectory exporters (`recorder.py`, `diagnostics.py`, `export.py`, `observability.py`). |
| `model/` | OpenAI-compatible streaming client, native providers (Anthropic, Gemini, and OpenAI Codex), pricing, dialect negotiation, strict finite/bounded sampling validation (`sampling.py`), JSON Schema structured outputs (`structured.py`), `RepetitionDetector`, `Endpoint` EWMA latency estimation, `EndpointScheduler` (`scheduler.py`), and `ModelPool` (`pool.py`, `node_config.py`, `dispatch.py` with single-pass `DispatchSnapshot`, and `breaker.py` with generation-tokenized `CircuitBreaker`) supporting speed-aware `tier1` routing, `tier2` slot dispatch, and atomic `reload_from_settings()`. |
| `context/` | Append-only `Session` WAL with background single-writer batching (`session.py`), event-sourced inbox state (`session_inbox.py` with `SessionInboxState` and `SessionInboxMixin`), crash recovery (`session_recovery.py`), controller gating (`session_controller.py`), and `permission_mode` replay/trust downgrade detection (`session_mode.py`), `ProjectContext` (project instructions, `skills/`, and `plugins/`), scoped `memory/` store (`store.py`, `index.py`, `manifest.py`, `recall.py`, `safety.py`, `budgets.py`, `extract.py`, and `wal.py`) with adaptive water-filling budgets, background extraction and consolidation, frozen-prefix system prompt assembly, and multi-layer compaction (`compact.py`, `compact_clearing.py`, `compact_incremental.py`, `rehydration.py`, `precompute.py`) with `<context-pointer>` recovery, sidecar anchored incremental merging, overflow context-limit calibration, and `splitTurn` handling. |
| `permission/` | Deterministic `PermissionEngine` (`engine.py`, `rule_match.py` with `RuleIndex`, `auto_tier.py`, and `bash_views.py`) with six modes (including the deterministic `auto` fast path), recursive-descent Shell AST parser and evaluator for read-only Bash classification (`bash_ast.py`), lexical `Bash` policy, read-deny filters (`read_filters.py`), workspace trust gate, git-tree **Checkpoint** snapshots, and policy-driven tool visibility. |
| `task/` | File-locked session **Task** DAG store with owner handoff, background runner, and Git **Worktree Isolation**. |
| `tools/` | Built-in tool registry (`files/` for `Read`, `Glob`, `Grep`, `Edit`, `Write`, and `images`, plus `NotebookEdit`, `Bash`, `BashOutput`, `Monitor`, `KillShell`, `Agent`, `Task*`, `Skill`, `ToolSearch`, `AskUser`, `EnterPlanMode`, `ExitPlanMode`, `MergeWorktree`, `EnterWorktree`, `ExitWorktree`, `WebFetch`, deferred `ReadSessionArchive` over Session WAL in `archive.py`, deferred `LspQuery` and warm post-edit diagnostics in `lsp.py`, optional `WebSearch`, and `Browser`), single-pipe SSH remote workspace backend (`remote/`), MCP client (`mcp/` with `ListMcpResources` and `ReadMcpResource`), AST symbols, and pre-permission `Tool.validate_args`. |
| `runtime/` | `agent/` state container (`RunConfig`, `RuntimeServices`, `AgentScope`, `defs`, `wiring`), `core/` (`TurnRunner`, `StreamingToolExecutor`, three-layer **Tiered Loop Guard**, `CompactionPipeline`, hooks, and replay), and `subagent/` (`AgentRegistry`, runner with forced tool-less wrap-up and **Partial Handoff**, policy, slots, and timeline). |
| `web/` | Local loopback Starlette and Uvicorn ASGI server (`server.py`, `cli_entry.py`) with graceful zero-project startup, `OriginGuardMiddleware` and path containment (`security.py`), backpressure WebSocket hub (`hub.py`), unified `ApprovalBroker` (`approvals.py`), multi-project `SessionManager` (`manager.py`, `projection.py` with structured `statusNotice` projection, `turns.py`, `projects.py`, `session_wiring.py` for approved plugin hooks and MCP servers), REST routes (`routes_core.py`, `routes_files.py` with >2 MiB read-only guard, `routes_manage.py` including FIFO Turn Queue, Background Jobs, and Session Tasks), and the React SPA source under `web/src/` (`styles/app.css` importing modular CSS partials plus `tokens.css`, and `markdown/` split into `parser.ts`, `blocks.ts`, `inline.ts`, `types.ts`, and `highlight.ts`) bundled into `src/penna/web/static/`. |
| `cli/` | Lazy-loaded startup (`launch.py` early alt-screen frame and background preload), `session_runner.py` session loop, `screen/` (`prompt_toolkit` fullscreen TUI across `fullscreen.py`, `attachments.py`, `bindings.py`, `controls.py`, `overlays.py`, and `transcript.py`), `render/` inline renderer with newline-gated `markdown_stream.py` and Sunset theme, `panels/` six-key directional **Slot-Action List** panels (`panel.py`, `settings_models.py`, `settings_views.py`, `SettingsPanel`, `PluginsPanel`, `ActivityPanel`, `MemoryPanel`, `PagerPanel`), `commands/` slash dispatcher (`session_cmd.py`, `context_cmd.py`, `workspace_cmd.py`, including `/attach`), `-p` pipe runner, `trace_cli.py`, `gc_cli.py`, and the ACP JSON-RPC 2.0 `stdio` adapter (`acp.py` with `session/set_mode` and validated base64 `image` prompts). |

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

1. **Deterministic control plane.** Safety boundaries, permissions, workspace trust, OS sandboxing, pre-mutation **Checkpoint** snapshots, pre-permission `Tool.validate_args`, and loop breakers run in Python code instead of relying on model compliance.
2. **Policy-driven tool masking and Tiered Loop Guard.** Read-only modes (`plan`, `Explore`, and `Plan` subagents) omit mutating tool schemas before the request leaves the client. The three-layer **Tiered Loop Guard** (`Rule`, `State`, and `LLM`) stops exact repeats, cycles, denial or format loops, and runaway thinking. Each layer can be disabled independently.
3. **Cross-workspace KV-cache prefix stability.** The frozen `system` message contains only static blocks (`BASE` or `BASE_LEAN`, shell guidance, language, and static `<env>`). Volatile workspace fields (`Working directory`, `Is git repo`, `Remote target`, date, and permission mode) move into late-bound `<system-reminder>` messages. Empty read-only `<memory>` blocks are omitted, so `system` and `tools` stay byte-identical across workspaces.
4. **Lossless compaction pointers and WAL archive retrieval.** Truncated or compacted outputs persist on disk behind `<context-pointer>` references readable with `Read(offset, limit)` or `Grep`. Compacted conversation turns stay queryable on demand through the deferred `ReadSessionArchive` tool.
5. **Non-blocking UI and resilient subagents.** Neither the TUI event loop nor the Web Studio server blocks on disk locks or subprocess clones. Each subagent runs with an isolated token budget, forced tool-less wrap-up at `max_turns`, deterministic **Partial Handoff** on abnormal exit, and serialized shared-workspace writes when Git worktrees are unavailable.

## Verification layers

1. **Static, layer, startup, and audit gates (`scripts/verify.py`).** Eleven non-CLI subpackages (including `web/`) and all guard scripts pass `mypy --strict`. Errors in `cli/` are capped per file in `scripts/arch_baseline.json`. `ruff` (including `ANN401`) and `scripts/guard.py` enforce zero bare `Any` (`quality.bare_any`), zero runtime cycles, non-increasing debt baselines, and zero mocks in `tests/e2e/test_*.py` and `tests/terminal/test_*.py`. `scripts/startup_probe.py` enforces cold-start module and memory budgets. `scripts/harness_audit.py` checks deterministic WAL, trace, TUI quiescence, render-cache, CI, test-determinism, barrel, cross-OS, PyInstaller packaging parity, startup preload serialization, and KV-cache / single-slot compaction invariants (H1 through H11).
2. **Unit, property, and invariant suites (`tests/test_*.py`).** Hypothesis property models, compaction and stream proofs, sandbox and permission boundary tests, WAL crash recovery, Web UI protocol tests, and behavioral replay tests.
3. **Zero-mock E2E and real-PTY suites (`tests/e2e/` and `tests/terminal/`).** Real subprocess, loopback HTTP, filesystem, Git, and ConPTY or PTY tests covering wire failures, recovery, plugins, MCP, failover, and concurrency.
4. **Live model benchmarks (`benchmarks/`).** Public datasets graded deterministically against local model endpoints.
