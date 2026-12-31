# Changelog

All notable changes to Penna are documented in this file.

The format follows [Keep a Changelog 1.1.0](https://keepachangelog.com/en/1.1.0/).
This project follows [Semantic Versioning 2.0.0](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.15.1] - 2026-12-31

### Added

- **Offline KV-Cache Regression Gate & 2×2 Topology Stability Suite (#85, #86)**:
  - Enabled the zero-GPU 1-slot KV-cache loopback gate (`benchmarks/manifests/harness_gate_v1.json`) in `ci.yml` (`jobs.gates`) and `release.yml` (`jobs.dist`) with per-harness GitHub Step Summary tables.
  - Added the 2×2 topology stability suite (`1N×1S`, `1N×MS`, `MN×1S`, `MN×MS`) across offline loopback stress tests and live multi-endpoint runner harnesses.
- **Git-Derived File Ceilings & Architecture Ratchets (#89)**:
  - Replaced the flat 1,500-LOC cap in `scripts/guard.py` with git-derived non-increasing line ceilings for legacy files, tightened cyclomatic complexity (`<= 25`) and fanout (`<= 15`) caps, and enabled `--strict-stale` baseline validation in CI.
- **Zero-Debt ACP Typing & Session Inbox Wire Fixtures (#91)**:
  - Zeroed out `src/penna/cli/acp.py` type debt and pinned deterministic Python-to-TypeScript wire contract fixtures for `SessionInbox` and Web Studio frames.

### Fixed

- **Session WAL Teardown & Zero-Leak Test Enforcement (#81, #94)**: Joined background WAL fsync threads deterministically on `Session.close()`, eliminated fsync owner races, and enforced zero leaked threads or asyncio tasks in pytest teardown.
- **CI Determinism & Windows Artifact Cache Staleness (#82, #97)**: Widened tight scheduler test timeouts, closed the H6 nested `asyncio.timeout` audit blind spot, and keyed `cached_pending_artifacts()` on `(st_mtime_ns, st_size, st_ino)` to prevent stale counts inside Windows NTFS 15.625 ms timestamp ticks.
- **Release Gate Integrity (#83)**: Gated `.github/workflows/release.yml` on a passing `master` `ci.yml` run for the exact tagged commit SHA, serialized executable builds behind `dist`, and enforced paired `CHANGELOG.md` headings.
- **Benchmark Telemetry, Secret Redaction & Peer `uvx` Fallback (#96)**: Enabled vLLM `--enable-prompt-tokens-details` for cached-token telemetry in `scripts/colab_bench.py`, redacted `--env` secrets in failure logs, and hardened `ExternalPeerCliRunner` `uvx` fallback and host cache pinning.
- **Documentation Governance & Web Envelope Validation (#84, #91)**: Synced `SECURITY.md`, `docs/ARCHITECTURE.md`, and audit range docs with SSOT checks in `tests/test_docs_sync.py`, and enforced strict Web Studio attachment kinds.

## [0.15.0] - 2026-12-31

### Added

- **Event-Sourced Session Inbox & Hub-and-Spoke Subagent Messaging (ADR 0015)**:
  - Replaced ephemeral in-memory turn queues with durable, WAL-backed `SessionInbox` (`src/penna/context/session_inbox.py`, `src/penna/context/session_recovery.py`) featuring monotonic `seq_id` offsets, Claim-Check attachment externalization, separate `turn.lock` vs WAL `session.lock`, Lead Controller lease fencing (`src/penna/context/session_controller.py`), and durable idempotent `"recovery_dismissed"` crash-recovery state.
  - Upgraded Background Subagents into a Hub-and-Spoke lifecycle with `idle` state, WAL-backed cold wake (`src/penna/runtime/subagent/cold_wake.py`, `spawn_prep.py`), bidirectional lead/subagent messaging (`send`/`ask_lead` in `src/penna/runtime/subagent/messaging.py`), non-blocking Join Barriers (`barrier`), Priority Mailbox dispatch, structured cancellation with irreversible tombstones, and preserved idle worktrees until explicit `MergeWorktree` or `Agent(action="stop")`.
  - Converged TUI (`src/penna/cli/inbox_wiring.py`, `startup_ui.py`) and Web Studio (`src/penna/web/inbox_ops.py`, `rewind_ops.py`, `web/src/hooks/useSessionTurnActions.ts`, `web/src/components/chat/RecoveryBanner.tsx`) onto one strict head-of-line FIFO Turn Queue, Step-boundary Steering, cancellation draft restoration, and non-auto-executing crash recovery banner.
- **KV-Cache Discipline, Endpoint Request Scheduler, Fail-Closed Shell AST & Memory WAL (ADR 0014, #67-#78)**:
  - Added unified `EndpointScheduler` and `TurnLease` in `ModelPool` (`src/penna/model/scheduler.py`, `src/penna/runtime/core/turn_lease.py`) with `P0`-`P3` priorities, prefix affinity, aging, step-boundary soft yield, human-wait grace, queue-wait timeout exclusion, failover, and hot-reload isolation.
  - Replaced the LLM permission classifier with a deterministic fail-closed Shell AST policy (`src/penna/permission/bash_ast.py`), routed LoopGuard Tier 3 to `loop_judge` (`src/penna/runtime/core/loop_judge.py`), and added bounded disk Memory WAL (`src/penna/context/memory/wal.py`).
  - Added balanced Clear-at-Ingest, O(N) cost-aware Stage-1 clearing (`src/penna/context/compact_clearing.py`), Cache-Safe Fork compaction for 1-slot endpoints (`src/penna/runtime/core/compaction_fork.py`), effort-scaled thinking caps, and refill-thrash diagnostics.
- Added permanent Hypothesis property and state-machine regression suites (`tests/test_inbox_and_runner_properties.py`, `tests/test_r9_forge_properties.py`) alongside unit suites for Session Inbox, Hub-and-Spoke subagents, and Forge optimizations.

### Changed

- **Repo-Wide Architecture Decomposition & Zero Actionable Type Debt**:
  - Eliminated 100% of oversized Python modules (`3 -> 0`), oversized TypeScript files (`1 -> 0`), and high-fanout modules (`5 -> 0`, reducing `cli/app.py` fanout from `37 -> 3` while preserving `import_cli_app` startup budget) by extracting focused modules across `context/`, `runtime/`, `web/`, `cli/`, and `web/src/`.
  - Tightened `scripts/arch_baseline.json` strictly downward across all actionable non-WIP modules (`any_usage` `1,264 -> 56`, `mypy_cli_errors` `281 -> 3` verified on both `win32` and `linux`, `noqa_unjustified` `59 -> 3`, `dynamic_attr_key` `56 -> 9`, `broad_except` `109 -> 64`, `deferred_imports` `95 -> 46`) and tightened CLI startup budgets.
  - Updated `GLOSSARY.md` with `Background Subagent` idle/resume semantics, `Session Inbox`, `Priority Mailbox`, and `Join Barrier`.
- **Benchmarked Speed & Memory Improvements (13/13 SHA-256 bit-identical)**:
  - Accelerated rewind timeline construction (`253.2x` Web / `229.8x` CLI), inbox pending scans (`36.0x`, `11.2x` less peak RAM), workspace file tree listing (`16.2x`), file walk/grep (`9.14x` / `7.07x` / `2.36x`, `42.5%-77.0%` less peak RAM), session stats (`1.69x`, `-97.9%` peak RAM), and compaction clearing/JSON parsing (`1.33x-1.51x`, `31.5%-73.9%` less peak RAM).

### Fixed

- Fixed Windows Python 3.11 early `Ctrl+C` startup race in `ProactorEventLoop.__init__()` and teardown ordering (`src/penna/cli/launch.py`).
- Fixed 12 Hypothesis state-machine counterexamples and 7 crash-idempotency edge cases across `Session`, `SessionInbox`, and `BackgroundTaskRunner`.
- Fixed MCP `list_tools()` pagination cursor cycles, reconnect `_activated` slot leaks, and idempotent `start_one()`/`close_all()` teardown (`src/penna/tools/mcp/client.py`).
- Fixed `_PromptHistoryAdapter` missing `record()` in ConPTY TUI history (`src/penna/cli/input_layer.py`), empty `MergeWorktree` approval prompt (`src/penna/permission/engine.py`), and undeclared `Config` attribute shadowing in `/config reload` (`src/penna/cli/commands/settings_cmd.py`).
- Fixed Web Studio mobile CSS cascade inversion (`app.css` / `responsive.css`), `390x844` popover clipping, `RecoveryBanner` reload resurrection, and WCAG AA disabled-button contrast (`>= 5.9:1`).

## [0.14.2] - 2026-12-30

### Changed

- Loaded all built-in tools eagerly on Turn 0 (`SymbolOutline`, `RepoMap`, `LspQuery`, `NotebookEdit`, `ReadSessionArchive`, `BashOutput`, `WebSearch`, `EnterWorktree`, `ExitWorktree`) and removed `-p` print-mode built-in deferral (`defer_in_print`), eliminating mid-session Token-0 `tools[]` mutations and KV-cache busts in non-MCP sessions (`src/penna/tools/`, `src/penna/cli/app.py`, `src/penna/context/prompt.py`, `src/penna/runtime/agent/defs.py`, `src/penna/runtime/core/compaction.py`).
- Reserved `ToolSearch` and `<deferred-tools>` strictly for external MCP tools and automatically omitted `ToolSearch` from `ToolRegistry.schemas(include_deferred=False)` whenever no visible deferred tools exist (`src/penna/tools/base.py`).
- Updated English and Traditional Chinese tool reference guides (`docs/guides/commands-and-tools.md`, `docs/guides/commands-and-tools.zh-TW.md`).

### Fixed

- Omitted `--high-mem` for single-shape Colab GPUs (`L4`, `G4`, `H100`) that reject `shape=hm` with HTTP 400, enforced `vllm>=0.36.0`, and supported reusing an already-running remote model server (`scripts/colab_bench.py`, `tests/test_colab_bench.py`).
- Hardened benchmark offline cassette replay (`--resume` stale-attempt turn eviction), `CanItEdit` uninstalled-package filtering with cap backfill, multi-session trace retention, and v1 result bundle packaging (`benchmarks/core/cassette_replay.py`, `benchmarks/core/metering_proxy.py`, `benchmarks/run_bench.py`, `benchmarks/runners.py`, `benchmarks/suites/coding_ext.py`, `tests/test_cassette_replay.py`, `tests/test_bench_packaging_and_traces.py`).

## [0.14.1] - 2026-12-29

### Added

- Standard harness evaluation gate and offline record-replay cassette harness (`benchmarks/manifests/harness_gate_v1.json`, `benchmarks/core/cassette_replay.py`, `benchmarks/core/metering_proxy.py`, `benchmarks/run_bench.py`):
  - Enforces dual KV-cache invariants (`prefix_retention_pct >= 95%` and `steady_state_kv_hit_pct >= 90%`), 0 unexpected cache busts, and 0 LLM-compaction/summary calls in single-slot mode via `--gate`.
  - Supports `--record-cassette <dir>` and `--replay-cassette <dir>` for zero-GPU deterministic offline regression replay with strict prompt-prefix and schema matching.
- Automated Google Colab GPU benchmark runner (`scripts/colab_bench.py`):
  - Provisions Colab GPUs via `colab` CLI over OpenSSH port-forwarding, auto-applies `qwen4` tool/reasoning parsers and `--trust-remote-code` for Qwen4 models, supports `--phase coverage` (100% full security & core harness probes + deduplicated stratified workspace/AA/open pools), skips `raw` on tool-mandatory tracks, deduplicates `open_livecodebench`, records cassettes by default, and guarantees VM shutdown in `finally`.
- Added harness audit guardrails `H9` (1-slot LLM compaction block), `H10` (KV prefix stability & aux eviction attribution), and `H11` (Windows-safe timing/mtime test hygiene) in `scripts/harness_audit.py`.

### Fixed

- Fixed PyInstaller standalone binary crash when invoking bundled skills (`packaging/penna_entry.py`, #61).
- Fixed shared-KV prefix cache busting on single-slot servers, blocked LLM-based compaction and summarization on 1-slot endpoints to keep main-conversation KV residency intact, and accurately attributed auxiliary-request KV evictions in `penna trace` diagnostics (`src/penna/context/project.py`, `src/penna/model/dialect.py`, `src/penna/model/dispatch.py`, `src/penna/runtime/agent/agent.py`, `src/penna/runtime/core/compaction.py`, `src/penna/runtime/core/compaction_sidecar.py`, `src/penna/runtime/core/loop.py`, `src/penna/trace/diagnostics.py`, #62).
- Fixed `/plugins` panel returning to the main screen unexpectedly after actions instead of staying on-page (`src/penna/cli/commands/plugins_cmd.py`, `src/penna/cli/panels/plugins.py`, `src/penna/cli/screen/fullscreen.py`, `src/penna/cli/screen/overlays.py`, #63).
- Fixed missing memory activity visibility in TUI and memory extraction wiring (`src/penna/cli/interactive.py`, `src/penna/context/memory/extract.py`, #64).
- Widened `FileMemoryStore` racy-mtime window from `20ms` to `100ms` (`src/penna/context/memory/store.py`) and pinned test clock in `tests/test_memory_hygiene_and_write_guard.py` to prevent Windows coarse-tick CI flakes.

## [0.14.0] - 2026-12-29

### Added

- Versioned Session Artifacts across core storage, tools, Plan Mode, compaction, TUI, and Web Studio (ADR 0013):
  - Added `ArtifactStore` (`src/penna/context/artifacts.py`) inside each Session Bundle (`bundle/artifacts/`) with validated identifiers, locked atomic `manifest.json` (`0600`/`0700` permissions), linear `.history/<id>/v<N>.<ext>` revision snapshots, strict bounds (2 MB per artifact, 100 artifacts per session, 20 revisions per artifact), static format allowlist (`markdown`, `html`, `svg`, `text`, `code`, `json`, `png`, `webp`, `jpg`), raster magic and dimension inspection via `inspect_image_bytes`, Windows reserved device-name rejection, and atomic cleanup via `delete_session_data()`.
  - Added always-on `WriteArtifact` (lead-only, auto-allowed in Plan Mode and untrusted workspaces without touching `<workdir>`) and read-only `ReadArtifact` (list, paginated text read, raster image attachment, and read-only legacy `plans/<session>.md` fallback) in `src/penna/tools/artifacts.py`, plus `ArtifactWritten` and `ArtifactUpdated` events (`src/penna/utils/events.py`).
  - Transitioned `ExitPlanMode` (`src/penna/tools/plan_mode.py`) to write approved plans as `kind="plan"` Session Artifacts while preserving legacy plan read compatibility, and appended a bounded one-line-per-artifact catalog to post-compaction recovery headers without mutating the Frozen System Prefix (`src/penna/context/compact.py`, `src/penna/runtime/core/compaction.py`).
  - Added TUI `/artifact` (alias `/artifacts`, plus `/artifact <id>`) fullscreen 6-key D-pad **Slot-Action List** modal and CJK-wrapped versioned reader (`src/penna/cli/panels/artifact.py`, `src/penna/cli/commands/artifact_cmd.py`) with browser preview, approve, feedback injection into Turn Queue, workspace export, cancel-default delete, inline `ArtifactWritten` Transcript Cards, status bar pending-review badge, and Session Controller Lock read-only enforcement.
  - Added Web Studio session-scoped artifact REST endpoints and CSP-sandboxed preview route (`src/penna/web/routes_artifacts.py`, `<iframe sandbox="allow-scripts">` without `allow-same-origin` and `connect-src 'none'`), WebSocket Reconciliation Ledger frames, inline `ArtifactCard`, collapsible right-side `ArtifactDrawer` (full-width overlay at `<=900px`), and read-only controller lock enforcement.
- CLI self-updater `penna update` (`src/penna/cli/update_cli.py`, aliases `upgrade`):
  - Supports `--check`, `--version <TAG>`, `--force`, and `--yes` against GitHub Releases with mandatory `SHA256SUMS.txt` verification, PEP 440 semver comparison (including `.postN`), editable vs `uv tool` / `pip` vs standalone PyInstaller binary detection, Windows deferred PowerShell swap with rollback cleanup, POSIX atomic rename swap, and release workflow `update --help` executable smoke verification.
- Runtime stress hardening and Web background wakeup:
  - Added `WebIdleWake` (`src/penna/web/session_wiring.py`) with `MAX_AUTO_WAKES=5` and `0.15s` debounce so idle Web sessions automatically wake when Background Subagents finish while respecting read-only controller locks.
  - Added Context Pointer spillover (`spill_subagent_output()` and `format_subagent_report_with_spill()` in `src/penna/runtime/subagent/policy.py`) for oversized (>100 KB) subagent reports and bounded `<background-task-done>` fan-in batches (`MAX_BG_NOTICE_BATCH_CHARS=24_000` in `src/penna/runtime/core/loop.py`) so simultaneous subagent completions never overflow the parent context window or drop peer reports.

### Changed

- Bounded `TaskStore` to `MAX_TASKS_PER_STORE=200` (`src/penna/task/store.py`), eliminated duplicate full-store scans on task ID allocation, offloaded `TaskCreate` writes via `asyncio.to_thread` (`src/penna/tools/tasks.py`), and capped `task_reminder_hook` to 20 open tasks (`src/penna/runtime/core/loop.py`).
- Deduplicated task lists in compaction recovery headers via bounded `TaskStore.render_compact(25)` (`src/penna/context/compact.py`).
- Compressed core always-on tool schemas (`WriteArtifact`, `ReadArtifact`, `Monitor`, `AskUser`, `Grep`) to keep the total always-on tool schema payload within the 8,000-byte Frozen System Prefix budget.
- Updated `GLOSSARY.md`, `CODEMAP.md`, `docs/guides/commands-and-tools.md`, `docs/guides/commands-and-tools.zh-TW.md`, and tightened three ceilings in `scripts/arch_baseline.json`.

### Fixed

- Fixed Windows `ArtifactStore` concurrent reader/writer lock contention by guarding manifest reads with `file_lock` and writing `manifest.json` before unlinking pruned history files (`src/penna/context/artifacts.py`).
- Fixed concurrent subagent spawn-limit over-admission by reserving background slots synchronously before worktree creation and cleaning untouched empty branches on aborted spawns (`src/penna/runtime/subagent/runner.py`, `src/penna/task/worktree.py`).
- Fixed global `--version` flag interception of `penna update --version <TAG>` (`src/penna/cli/__init__.py`) and excluded `site-packages`/`dist-packages` from editable install detection (`src/penna/cli/update_cli.py`).
- Fixed Web Studio stale `selectedVersion` 404 races on artifact switch, narrow-viewport drawer layout, duplicate Turn 2 `ArtifactCard` state attribution, and toast overlap (`web/src/components/chat/ArtifactDrawer.tsx`, `web/src/components/chat/ArtifactCard.tsx`, `web/src/styles/artifacts.css`, `web/src/styles/modals.css`).
- Cleaned up legacy `plans/<session>.md` files during `delete_session_data()` (`src/penna/context/session_layout.py`).

## [0.13.2] - 2026-12-29

### Changed

- Architecture and modularization:
  - Ordered `CODEMAP.md` layers topologically and classified `__main__.py` under `<root>` (`scripts/codemap.py`).
  - Deduplicated classifier fallback constants (`CLASSIFIER_DISABLED_JUDGES_REASON`, `CLASSIFIER_UNAVAILABLE_ROUTE_REASON` in `penna.permission.engine`) and `ActivityRegistry` (`penna.utils.events`).
  - Decomposed 8 oversized hotspots: `src/penna/utils/attachments/` (4-file package: `__init__.py`, `codecs.py`, `models.py`, `store.py`), `src/penna/context/memory/` (5-file core DAG: `store.py`, `index.py`, `manifest.py`, `recall.py`, `safety.py`), `src/penna/model/` (4-file star DAG: `pool.py`, `breaker.py`, `dispatch.py`, `node_config.py`), `src/penna/permission/` (4-file DAG: `engine.py`, `auto_tier.py`, `bash_views.py`, `rule_match.py`), `src/penna/cli/commands/` (`session_cmd.py`, `context_cmd.py`, `workspace_cmd.py`), `src/penna/cli/panels/` (`panel.py`, `settings_models.py`, `settings_views.py`) and `src/penna/cli/screen/` (`fullscreen.py`, `attachments.py`, plus extracted helpers in `bindings.py`, `controls.py`, and `overlays.py`), `web/src/styles/` (11 CSS partials imported by `app.css`), and `web/src/markdown/` (4-file split: `parser.ts`, `blocks.ts`, `inline.ts`, `types.ts`).
  - Pruned 28 zero-importer re-exports across `cli/commands/`, `context/session.py`, `runtime/agent/agent.py`, and `web/manager.py`.
  - Added English module docstrings to reach 0 `missing_module_docstrings` across all 252 Python modules in `src/penna/`.
  - Lowered 14 numeric ceilings and removed 104 legacy entries (90 `missing_module_docstrings`, 8 `oversized_modules`, 2 `deferred_imports`, 1 `any_usage`, 1 `high_fanout_modules`, 1 `web_oversized_files`, and 1 `mypy_cli_errors`) in `scripts/arch_baseline.json`.
- Performance and memory:
  - Fused AST and tokenize passes in `scripts/guard.py` and released parsed trees after inspection: 5.03x faster (`7.34s` to `1.46s`) and 24.1x lower peak RAM (`227.6` to `9.4 MiB`).
  - Optimized `src/penna/utils/attachments/`: `save_bytes_cold` -63.2% latency and -99.6% peak RAM; `ext+hyd_cold` -41.9% latency and -26.7% peak RAM.
  - Added `RuleIndex` in `src/penna/permission/rule_match.py`: 1.54x faster single Bash evaluation and 86.35x faster 200-rule lookup.
  - Optimized `FileMemoryStore`: 1.90x faster lint and 1.24x faster warm recall.
  - Introduced single-pass `DispatchSnapshot` in `src/penna/model/dispatch.py`: -20.3% `for_subagent` latency and 55% to 60% fewer lock/config unwraps.
- Verification and tooling:
  - Added 14 Hypothesis property tests in `tests/test_props_forge_v9.py` and 3 `fast-check` property tests in `web/src/__tests__/props_v9.test.ts`.
  - Completed TLA+/TLC verification (`12,032` states, `0` errors), strict `test-slop-audit` hardening, zero-mock dogfooding, and 32-screenshot visual verification.
  - Replaced plain cache tuples with a `NamedTuple` entry in `src/penna/context/memory/store.py` and restored rationale comments in `src/penna/cli/screen/`.

### Fixed

- Fixed `PermissionEngine.remember()` unsuggestable Bash command escalation (`src/penna/permission/engine.py`).
- Guarded `Endpoint.record_latency()` against ms-overflow to `inf`, invalid `alpha`, and IEEE-754 floor drift (`src/penna/model/endpoint.py`).
- Preserved corrupt `.hashes.json` manifests with a `## Integrity notice` block and lock-guarded `delete_memory()` (`src/penna/context/memory/manifest.py`, `src/penna/context/memory/store.py`).
- Added monotonic generation tokens to `CircuitBreaker` (`src/penna/model/breaker.py`) and atomic transactional `ModelPool.reload_from_settings()` (`src/penna/model/pool.py`).
- Enforced `16,384` px / `64,000,000` px image limits (`src/penna/utils/attachments/codecs.py`) and closed the `stat`/read TOCTOU window using `os.fstat(f.fileno())` (`src/penna/utils/attachments/store.py`).
- Surfaced canonical disabled-classifier notices in TUI `/mode auto` and `/permissions` (`src/penna/cli/commands/workspace_cmd.py`).
- Sorted `/memory` topic and missing-entry display lists deterministically by `(scope, rel.lower(), rel)` on equal mtimes (`src/penna/cli/commands/memory_cmd.py`, `src/penna/cli/panels/memory.py`).

## [0.13.1] - 2026-12-29

### Added

- Memory lifecycle visibility and hygiene across runtime, TUI, headless JSON, Trace, and Web Studio:
  - Added `MemoryExtracted` and `MemoryConsolidated` runtime events (`src/penna/utils/events.py`), wired `activity_registry` (`kind="memory"`, `long_lived=False`) into `consolidate_project_store()` and `maybe_consolidate_project_store()`, and mirrored memory lifecycle events into `Trace` (`src/penna/trace/recorder.py`) while staying quiet on no-op passes.
  - Tightened memory write prompt guidance, added non-blocking `lint_memory_topic()` (`[memory-lint]` warnings for descriptions over 80 chars or files over 4 KB UTF-8), and rejected `Write` overwrites of existing unread memory files unless read first (`src/penna/context/memory/store.py`, `src/penna/tools/files/edit.py`).
  - Added single-line dim `MemoryRecall(...)`, `MemoryExtract(...)`, and `MemoryConsolidate(...)` markers in TUI (`src/penna/cli/render/renderer.py`), a transient dim memory-activity line above the composer, and headless `stream-json` serialization (`src/penna/cli/render/json_out.py`).
  - Added Web Studio WebSocket broadcasts and WAL reload projection for memory recall, extraction, consolidation, compaction boundaries, and sidecar status, rendered via expandable `MemoryEventPill`, hairline `CompactionBoundaryDivider` (visually distinct from `Bash` tool cards), and `LiveHarnessActivityStrip`.
- Added the 34-state real-UI dogfood preview suite (`scripts/dogfood/ui_previews.py`) covering Web Studio and TUI PTY states including streaming, thinking, subagents, memory lifecycle, and compaction.

### Fixed

- Projected thinking blocks (`_thinking`) from session WAL on Web Studio reload so historical reasoning panels survive page refresh.
- Fixed seven TUI and Web Studio issues caught by the real UI preview suite: TUI `/compact` failure notice accuracy (`脈絡壓縮未套用` instead of false success), `/memory verify` / `/memory status` multi-line wrapping and integrity display, Web Studio `ChatView` React hook ordering (`#310`), single warning icon rendering on failed compaction/sidecar pills, subagent dock/panel alignment, and Web approval/modal layout polish.

## [0.13.0] - 2026-12-28

### Added

- Plugin and marketplace update flows across CLI, TUI, and Web Studio (`/plugin update [<prefix>|--all] [--scope user|project] [--source <source>]` with alias `upgrade`, `penna plugin update`, and marketplace `update`/`refresh`), `NEW_SESSION_NOTICE` reminders on plugin mutations, and Web Studio session wiring for approved plugin hooks and MCP servers.
- Session WAL `permission_mode` replay and Workspace Trust downgrade detection (`src/penna/context/session_mode.py`) with a TUI downgrade notice and Web `TrustDowngradeBanner`.
- Anchored incremental compaction convergence for `SidecarSummarizer` with circuit breaker protection, slot gating, `COMPACT_CLEAR_MIN_TOKENS` (`16_000`), and tuned defaults (`COMPACT_SOFT_RATIO` `0.55`, `COMPACT_PRECOMPUTE_RATIO` `0.82`).
- Web Studio UX upgrades: read-only tool group folding, SI token formatting, wider chat layout, structured `statusNotice` pills (`interrupted`, `error`, `crashed`) that hide raw LLM stop instructions, `MemoryPanel` search/filter with selection retention, and TUI `MemoryPanel` visible-range indicator (`第 X–Y / N 筆`).
- Scale, model, and document resilience: `src/penna/context/memory/budgets.py` with adaptive water-filling across up to 40 topics and `omitted_topics` consolidation cooldown gating; `Endpoint` EWMA latency estimation and `ModelPool` speed-aware Tier-1 routing; strict finite and bounded model parameter validation (`parse_sampling`, `parse_limit`, `parse_timeout`, `parse_context_tokens`, `sanitize_extra_body`) with `repetition_penalty` upper bound `10.0`; `.docs` DOCX fallback, `%PDF-` binary magic detection, bounded default 20-page PDF reads with `pages=` continuation hints, oversized single-line `Read` truncation notices, and runtime HTTP 400 overflow context-limit calibration (`parse_overflow_context_limit`, `clamp_summary_budget`).

### Changed

- System prompt and `Bash`/`BashOutput` tool guidance direct event-driven waiting to `Bash(run_in_background=true)` and `Monitor` (`BashOutput` is a one-off snapshot only).
- Merged TUI live thinking progress into the activity bar and deduplicated the done summary.
- Disabled Web `FilesView` editing and saving (with a backend >2 MiB empty-SHA guard) for oversized, truncated, or binary files, and offloaded Web memory store routes via `asyncio.to_thread`.
- Treated HTTP `422` alongside `400` for rejected-parameter drop retries, invalidated `slots_cache` on endpoint semaphore shrinks, blocked `SlotReservation.hold()` re-entry after release, and enforced `allow_nan=False` when saving `settings.json`.
- Tightened architecture baseline ceilings in `scripts/arch_baseline.json`.

### Fixed

- Degraded gracefully to a zero-project state when `penna web` starts from a home or root directory.
- Resolved Round 3 and Round 4 Web, TUI, and plugin dogfooding issues: first-message WebSocket race, background subagent eviction during live Web views (`pause_eviction=True`), 600px narrow-viewport `PluginsPanel` topbar/card wrapping and localized restart banner, deduplicated concise plugin-update toasts, sidebar chat jump, silent `/clear`, badge contrast, and preserved background approvals and composer focus across turns.
- Fixed compaction and memory safety defects: `_check_base_inflation` on untruncated tails, `SlotReservation` cleanup on dispatch or extract cancellation, immediate propagation of non-retryable 4xx/overflow errors in sidecar shards, small-window (2K/4K/8K) cooldown clamping and proportional budget scaling, and accurate path-only memory recall tracking.

## [0.12.1] - 2026-12-28

### Added

- Bilingual benchmark guide and peer-eval CLI documentation (`benchmarks/README.md`, `benchmarks/README.zh-TW.md`, `benchmarks/harbor/README.md`).
- H7 POSIX PTY `TIOCSCTTY` controlling-terminal and `os.waitpid(WNOHANG)` child-reaping hygiene checks plus the opt-in `--check-rulesets` CI required-check drift detector in `scripts/harness_audit.py`.
- Zero-ceiling `quality.packed_lines` guardrail (>200-char non-string/non-comment code lines) in `scripts/guard.py`.
- Benchmark documentation sync checks in `tests/test_docs_sync.py` and contract tests for auxiliary `sampling` forwarding, Harbor YAML schema, and LSP `atexit` cleanup in `tests/test_peer_eval_and_incremental_compact.py`.

### Fixed

- Attached a POSIX controlling terminal (`TIOCSCTTY` zero-fork exec trampoline) in `tests/terminal/driver.py` and added startup `SIGINT` handling (`_StartupSigintGuard`) in `src/penna/cli/launch.py`, resolving `macos-smoke` startup `Ctrl+C` timeouts.

## [0.12.0] - 2026-12-27

### Added

- Session Bundles, Session Controller Lock leases, and explicit session garbage collection via `penna gc` (ADR 0014).
- Web Studio streaming GFM rendering, slash command support, live Skills hot-reload, and the client-side Reconciliation Ledger.
- Web Studio FIFO Turn Queue (`/api/projects/{project_id}/sessions/{session_id}/queue`), Background Jobs and Session Tasks APIs and panels, and two-stage `PermissionClassifier` wiring.
- Windows native Microsoft Execution Containers (`mxc`) sandbox backend in `src/penna/sandbox/sandbox.py` and `sandbox_backend` config choices.
- On-demand pure-stdlib async JSON-RPC 2.0 LSP client and manager (`src/penna/tools/lsp.py`), deferred read-only `LspQuery` tool, warm post-edit error diagnostics in `edit_file`, and `atexit` subprocess cleanup.
- Newline-gated `StreamingMarkdownBuffer` (`src/penna/cli/render/markdown_stream.py`) wired into `Renderer` with syntax highlighting and raw pipe bypass for `-p` and non-TTY output.
- Anchored incremental compaction (`src/penna/context/compact_incremental.py`) with summary tag sanitization, delta header splitting, uncleared delta preservation, and shrink-before-drop tightening.
- Opt-in two-stage cached `PermissionClassifier` controlled by `classifier_two_stage` (`AGENT_CLASSIFIER_TWO_STAGE`).
- Peer CLI benchmark runners (`opencode`, `codex`, `claude-code`, `mini-swe-agent`, `aider`), Harbor `override_cpus` and `override_memory_mb` headroom mapping (`--resource-headroom`), `--peer-arena-extended`, and infrastructure-noise detection above 1% (`INFRA_NOISE_THRESHOLD = 0.01`).
- ACP `session/set_mode` method and validated base64 `image` content blocks in `session/prompt`, setting `promptCapabilities.image` to `true`.
- Vitest and `fast-check` frontend test setup, Forge v8 Hypothesis and `fast-check` properties, and stateful proofs for Session Controller Lock/GC, `WsHub`, and `ApprovalBroker`.

### Changed

- Linux `bwrap` sandboxing now passes `--unshare-net` unconditionally and bridges domain-allowlisted proxy traffic through a `0600` `AF_UNIX` socket.
- Decomposed `src/penna/web/manager.py` into `projection.py`, `turns.py`, and `manager.py`, and split `ChatView` and `App` into modular chat components and hooks.
- Unified CI verification for Web typecheck, Vitest, static bundle freshness, and codemap generation, and added file-size and fan-out ratchets in `scripts/guard.py`.
- Optimized Web hub broadcasting, session scanning, projection memory, streaming Markdown parsing, code highlighting, skills discovery, and path containment.
- Pruned 16 zero-caller legacy public APIs, removed 43 private import aliases, deleted dead web code and unused CSS, and lowered ceilings in `scripts/arch_baseline.json`.

### Fixed

- Sent `Sampling(effort="none")` by default on compaction, `SidecarSummarizer`, and Stage 1 classifier calls when no explicit user effort is set, and forwarded `sampling` through `ModelPool`, `FailoverModel`, `RoleModel`, and `TracedAuxModel` to prevent 2-slot reasoning-model stalls.
- Eliminated Web Studio streaming and typing lag, fixed folder picker scrolling, isolated streaming cache mode, added a lazy error boundary, and normalized static `index.html` line endings to LF.
- Fixed the Reconciliation Ledger same-millisecond fence defect.
- Guarded Win32 `ctypes` under `mypy`, enforced UTF-8 encoding in test subprocesses, and hardened a wall-clock timing test in CI.

## [0.11.0] - 2026-12-26

### Added

- Local Web Studio UI (`penna web`) over loopback Starlette and Uvicorn with a bundled React SPA (`src/penna/web/static/`), `OriginGuardMiddleware`, a backpressure WebSocket hub, `ApprovalBroker`, multi-project `SessionManager`, Open Folder, and Workspace Trust.
- Multimodal user attachments (`UserAttachment`, `/attach`, drag-and-drop, clipboard image paste, and browser image preview) across the CLI, TUI, Web Studio, and Python SDK.
- Claude Code Tier-1 tools (`NotebookEdit`, `EnterPlanMode`, `ExitPlanMode`, `EnterWorktree`, and `ExitWorktree`) with local and remote SSH parity.
- Deferred `ReadSessionArchive` tool over the Session WAL for reading older archived turns on demand.
- Benchmark ecosystem updates including `MeteringProxy`, multi-trial `pass@k` and `pass^k` statistics, Harbor and Inspect bridges, a Google Colab benchmark runner notebook, ablation, subagent collaboration, tiered open-source tracks, Execution Trace v2 preservation, and one-time local model sampling config.
- H1 through H8 audit checks in `scripts/harness_audit.py`, wired into `scripts/verify.py --tier precommit`.
- Static AST verification of the embedded `WORKER_SOURCE` string in `scripts/guard.py`.
- Hypothesis property tests and bounded stateful invariant proofs for v0.9 and v0.10 bug classes.
- Bilingual English and Traditional Chinese documentation across `docs/` and `docs/guides/`, backed by `tests/test_docs_sync.py`.

### Changed

- Unified the TUI and Web Studio on the Sunset dark palette and the Quill Transcript layout (`docs/DESIGN.md`), removing `/theme` and multi-theme switching.
- Extracted `context/compact_clearing.py` and `context/rehydration.py` (Arch W4) and `cli/session_runner.py` (Arch W5).
- Decomposed remaining functions with cyclomatic complexity above 40 in core and CLI modules, removed dead internal helpers and duplicate code, and tightened `scripts/arch_baseline.json` ceilings.
- Optimized streaming, SSE framing, WAL replay, compaction, trace diagnostics, batch trace writes, memory scans, worktree git spawns, and cold-start import chains.
- Reduced long-session heap retention across trace buffers, transcript cards, subagents, and `/btw`.
- Eliminated bare `Any` across the codebase, enforced Ruff `ANN401` and `quality.bare_any`, and reduced `assert_in_src`, `silent_except_pass`, and `cast_usage` baselines to zero.
- Hardened release and install workflows with macOS smoke tests and installer SHA-256 verification.
- Aligned live dock `Esc`, left action strip, background subagents, and skill read policy across CLI, runtime, and permissions.

### Fixed

- Used `asyncio.timeout` in the `WsClient` write loop on Python 3.11 and fixed the 390px narrow-viewport Web Studio layout.
- Recorded the `MeteringProxy` ledger before flushing non-stream and 502 responses, fixed discovery-probe 404 accounting, fixed the AgentDojo `utility_under_attack` grading key, and passed `timeout_s` to `OpenAIModel` in `eval_memory_recall`.
- Computed SHA-256 via `.NET` in `install.ps1`, restored Windows `CTRL_C_EVENT` on TUI launch, and deferred `SIGINT` during `import asyncio` in `src/penna/cli/launch.py`.
- Flushed `pending_disk` before reloading Session WAL data from disk, isolated batch trace writer errors, aligned open-call keys, and restored `MODEL_TIERS` and lazy barrel exports.
- Stopped modal redraw spin loops, fixed gap-free trace sequence numbers, cached welcome `Segments`, resolved CI trace and WAL races, enabled Git longpaths, and stabilized Windows and macOS CI suites.
- Used quote-aware lexing in opaque permission checks and preserved non-interactive denial reasons.

## [0.10.0] - 2026-12-23

### Changed

- Migrated modal panels and the Live Task Dock to the 6-key Slot-Action List (ADR 0012).
- Updated subagent prompts and compressed the top 8 tool schemas.
- Tightened `mypy` and `any_usage` baselines after the TUI refactor.

### Fixed

- Eliminated cross-workdir KV-cache leaks, redesigned proportional base prompts, and trimmed `-p` startup cost.
- Preserved remote SSH bash wording and `.claude/` skill authoring rules.
- Fixed SciCode and IFBench graders and added baseline reuse with offline regrading.

## [0.9.0] - 2026-12-23

### Added

- Remote Target support over SSH using a single-pipe pure-stdlib stdio worker (ADR 0011).
- Benchmark environment bootstrapper, cross-platform Harbor launcher, resume, bounded workers, endpoint preflight, and portable result bundles.
- Forge v6 Hypothesis property tests and invariant proofs for remote targets, permissions, and compaction.

### Changed

- Broke the `cli` import cycle, extracted `permission/read_filters.py`, and locked zero import cycles.
- Cut startup module counts and optimized compaction and WAL paths.
- Removed 51 `PLC0414` re-export aliases and enabled `PLC0414` in Ruff.
- Removed the dead editor module and unused session helper.

### Fixed

- Resolved 6 Forge v6 compaction and remote target defects.
- Completed IFBench verifiers, SciCode and GPQA gating, and Tier 3 workspace coverage.

## [0.8.0] - 2026-12-22

### Added

- Onedir standalone release bundles, `install.cmd` for Command Prompt, and hardened release workflow.
- TUI, settings, and model UX overhaul with Wave 2 cold-start optimizations (`v0.8.0-beta.2`).

### Changed

- Removed unused `Ctrl+G`, `Alt+J`, and double-`Ctrl+D` exit shortcuts.
- Limited push CI runs to `master` to avoid duplicate pull request runs.

### Fixed

- Resolved architecture gates, `bwrap` symlink binds, TUI probe races, and cross-platform test regressions (`v0.8.0-beta.1`).

## [0.7.0] - 2026-12-17

### Added

- Denial and format breakers (ADR 0017) and subagent handoff, budgets, and shared-write queue (ADR 0019).
- Three-tier auto permission split, compaction `splitTurn`, memory consolidation, and native skill path support.
- Hysteresis subagent footer, merged cards, and Storybook-style previews.

### Changed

- Aligned git-root trust, tiered loop guard, and post-compaction file rehydration.
- Updated ADRs and glossary to retire ADR 0015 and record ADR 0017 and ADR 0018.

## [0.6.0] - 2026-12-16

### Added

- Tier 1 and Tier 2 objective benchmark tasks, graders, and zero-mock E2E architecture gate.
- Wire, filesystem, and process chaos E2E tests.

### Changed

- Replaced mocked unit tests with 38 core invariant suites and expanded zero-mock E2E coverage (ADR 0016).
- Compacted `/plugins` help output and auto-faded finished subagents and completed tasks.

### Fixed

- Resolved 48 QA defects across plugins, settings, memory, compaction, context, security, runtime, model, tools, and CLI.
- Blocked Windows device names and NUL paths in file tools.
- Fixed open-stdin hangs, subcommand argument order, dead-port fast-fail, and `Read` context pointers.

## [0.5.0] - 2026-12-14

### Added

- Plugin packs (ADR 0013), slot-aware model dispatch (ADR 0014), and unified TUI panels.

### Fixed

- Bundled skills in packages, hardened installer swaps and broadcast ABI, and added a release verification gate.

## [0.4.0] - 2026-12-13

### Added

- Memory architecture v2, subagent orchestration (ADR 0011), and TUI semantic summaries (ADR 0012).
- Stronger exploration tool guidance for file and symbol tools.

## [0.3.0] - 2026-12-12

Initial tracked `0.3.0` release tag in git history. See `git show v0.3.0` for details.

[Unreleased]: https://github.com/YuMingCorn/penna/compare/v0.15.1...HEAD
[0.15.1]: https://github.com/YuMingCorn/penna/compare/v0.15.0...v0.15.1
[0.15.0]: https://github.com/YuMingCorn/penna/compare/v0.14.2...v0.15.0
[0.12.0]: https://github.com/YuMingCorn/penna/compare/v0.11.0...v0.12.0
[0.11.0]: https://github.com/YuMingCorn/penna/compare/v0.10.0...v0.11.0
[0.10.0]: https://github.com/YuMingCorn/penna/compare/v0.9.0...v0.10.0
[0.9.0]: https://github.com/YuMingCorn/penna/compare/v0.8.0...v0.9.0
[0.8.0]: https://github.com/YuMingCorn/penna/compare/v0.7.0...v0.8.0
[0.7.0]: https://github.com/YuMingCorn/penna/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/YuMingCorn/penna/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/YuMingCorn/penna/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/YuMingCorn/penna/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/YuMingCorn/penna/releases/tag/v0.3.0
