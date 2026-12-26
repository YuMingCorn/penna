# Changelog

All notable changes to Penna are documented in this file.

The format follows [Keep a Changelog 1.1.0](https://keepachangelog.com/en/1.1.0/).
This project follows [Semantic Versioning 2.0.0](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Deferred `ReadSessionArchive` tool over the Session WAL for reading older archived turns on demand.
- H1 through H6 audit checks in `scripts/harness_audit.py`, wired into `scripts/verify.py --tier precommit`.
- Static AST verification of the embedded `WORKER_SOURCE` string in `scripts/guard.py`.
- Hypothesis property tests and bounded stateful invariant proofs for v0.9 and v0.10 bug classes.
- Benchmark ablation, subagent collaboration, tiered open-source tracks, Execution Trace v2 preservation, and one-time local model sampling config.

### Changed

- Extracted `context/compact_clearing.py` and `context/rehydration.py` (Arch W4) and `cli/session_runner.py` (Arch W5).
- Decomposed remaining functions with cyclomatic complexity above 40 in core and CLI modules.
- Removed dead internal helpers and duplicate code across subpackages.
- Optimized streaming, SSE framing, WAL replay, compaction, trace diagnostics, batch trace writes, memory scans, worktree git spawns, and cold-start import chains.
- Reduced long-session heap retention across trace buffers, transcript cards, subagents, and `/btw`.
- Eliminated bare `Any` across the codebase and enforced Ruff `ANN401` and `quality.bare_any`.
- Reduced `assert_in_src`, `silent_except_pass`, and `cast_usage` baselines to zero.
- Synced public documentation with ADR 0007, ADR 0010 through 0012, `ReadSessionArchive`, and typing checks.

### Fixed

- Flushed `pending_disk` before reloading Session WAL data from disk.
- Isolated batch trace writer errors, aligned open-call keys, and restored `MODEL_TIERS` export.
- Stopped modal redraw spin loops, fixed gap-free trace sequence numbers, and cached welcome `Segments`.
- Resolved CI trace and WAL races and sharded CI jobs to stay under 5 minutes.
- Used quote-aware lexing in opaque permission checks and preserved non-interactive denial reasons.
- Deferred `SIGINT` during `import asyncio` in `src/penna/cli/launch.py` to avoid the Windows Python 3.11 Ctrl+C import `TypeError`.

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

[Unreleased]: https://github.com/YuMingCorn/penna/compare/v0.10.0...HEAD
[0.10.0]: https://github.com/YuMingCorn/penna/compare/v0.9.0...v0.10.0
[0.9.0]: https://github.com/YuMingCorn/penna/compare/v0.8.0...v0.9.0
[0.8.0]: https://github.com/YuMingCorn/penna/compare/v0.7.0...v0.8.0
[0.7.0]: https://github.com/YuMingCorn/penna/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/YuMingCorn/penna/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/YuMingCorn/penna/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/YuMingCorn/penna/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/YuMingCorn/penna/releases/tag/v0.3.0
