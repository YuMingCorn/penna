# Invert the test pyramid and mandate zero-trust live harness benchmarking

Status: Implemented (extends ADR 0005, ADR 0012, and ADR 0017)
Date: 2026-12-15

Dogfooding and adversarial red-team runs against a real local model endpoint exposed a severe blind spot in Penna's testing structure. The repository accumulated 227 unit test files (2,866 collected tests, 52,440 lines of code) heavily reliant on in-process mocks and private-attribute assertions, alongside only 13 end-to-end files (108 tests, 2,127 lines). Despite 2,883 passing mocked unit tests, real-world testing immediately uncovered eight concrete failures: Windows console device hangs (`Read("CON")`), unhandled NUL-byte path errors, infinite open-stdin pipe blocking in print mode, 20-second retries against dead localhost ports, contradictory TUI status indicators (`idle` during active turns), CLI subcommand argument ordering failures, and cleared `Read` outputs omitting structured `<context-pointer>` tags.

We invert the test pyramid and codify a three-tier verification and benchmarking architecture:

1. **80% Unit-Test Reduction (Hard Invariants Only)**: Retain only the ~20% (~38 files, ~566 tests) pure invariant floor covering architecture/spec gates, Hypothesis property suites, formal policy/compaction/stream/persistence proofs, security containment boundaries, OS process-tree cleanup, WAL crash recovery, and the behavioral eval gate. Remove the remaining ~80% (~189 files, ~2,300 tests), migrating all real behavioral coverage into the **Offline E2E Suite** before deleting the superseded unit files.
2. **10x Aggressive Real E2E Expansion (Zero-Mock Contract)**: Expand `tests/e2e/` from 108 tests to ~1,000+ real end-to-end tests running actual `penna` processes against real loopback HTTP servers, real filesystems, real git repositories, and real ConPTY pseudo-terminals. Enforce an automated architecture rule forbidding `FakeModel`, `SimpleNamespace`, `MagicMock`, and `unittest.mock` inside `tests/e2e/test_*.py`. Separate `e2e` (headless `-n auto`), `e2e_tui` (ConPTY capped concurrency), and `live_llm` markers in `pyproject.toml`.
3. **Six Mandatory Hostile / Chaos Attack Classes**: Every release gate and E2E expansion must actively attack the system across six classes:
   - Hostile wire and SSE protocol chaos (mid-stream EOF, truncated JSON, duplicate `tool_call_id`, HTTP 429/500/502/503/413 storms, runaway thinking/repetition streams, `: keep-alive` floods).
   - Windows/NTFS filesystem chaos (reserved device names `CON`/`PRN`/`AUX`/`NUL`/`COM*`/`LPT*`, ADS `:stream`, NUL bytes, read-only/locked files, symlink escapes, half-written corrupt JSON/JSONL/settings/memory/tasks/plugins, stale `.lock` contention).
   - Destructive process and signal chaos (mid-turn `SIGKILL` recovery, ConPTY `Esc`/`Ctrl-C`/double `Ctrl-C`, open idle stdin pipes, 1MB+ stdin pipes, grandchild process-tree termination).
   - Security and permission-boundary red-teaming (`plan` mode bypass attempts, plugin/marketplace path traversal, untrusted project plugins and unapproved hooks/MCP, secret redaction, nested skill prefix spoofing).
   - Compaction, pointer, and loop torture (multi-cycle forced compaction + `<context-pointer>` retrieval for both `file_read` and `tool_output`, repeated failures/ping-pong/`[circuit_open]`, 3-failure summary breaker, 3-refill thrash breaker, stale-read Edit races).
   - Multi-instance and concurrency stress (4 to 6 simultaneous ConPTY startups on shared memory/tasks, parallel reads + serialized writes + mid-batch cancel, 1-slot subagent promotion/10s fade/5s task collapse, async plugin cancel).
4. **Live Harness Benchmark and Peer Harness Comparison**: Maintain a thin Python benchmark runner under `benchmarks/` (with `.gitignore`d `.cache/`, `.tools/`, and `results/`) executing zero-auth public objective datasets (Aider Polyglot Python, InfiAgent-DABench, DABstep `dev`, RepoQA, FinanceBench selective PDFs, LongBench v2 selective, AgentDojo, BFCL) sequentially against a live local model endpoint, plus controlled same-model head-to-head comparison against `MiniMax-AI/minimax-code` (`mcode exec`) reporting `Pass@1`, raw token cost, KV cache hit ratio, turns, tool error rate, loop/timeout aborts, and wall-clock latency.

## Zero-Trust Verification Invariants (Mandatory Release-Blocker Contract)

All verification reports and release audits in Penna are bound by four absolute prohibitions and two enforcement mechanisms:

- **FORBIDDEN (No Speculation)**: Never use speculative or vague language ("should work", "looks fine", "theoretically", "mostly normal", or ungrounded assertions) in verification verdicts.
- **FORBIDDEN (Unverified = Fail)**: Never mark PASS from reading code or reasoning alone. Anything not actually executed and observed is `UNVERIFIED (FAIL)`.
- **FORBIDDEN (No False Positives / No Mock Masking)**: Never skip failing cases, mask real runtime logic with mocks or synthetic stand-ins, or relax assertions to turn a failure green.
- **FORBIDDEN (No Silent Workarounds During Audit)**: During an audit pass, never silently patch around or hide an anomaly; record raw output, minimal reproducible example (MRE), and root cause verbatim before starting a separate fix cycle.
- **0-Bug Penalty Rule**: If an audit pass reports zero failures, the auditor must execute a mandatory second-round deeper stress pass against the three highest-risk subsystems and present raw proof of survival.
- **Strict Binary Verdict**: Every audit report must include raw command/screen evidence per case and conclude with a single binary release status: `APPROVED` (zero `FAIL` and zero `UNVERIFIED`) or `REJECTED` (any `FAIL` or `UNVERIFIED`).

## Considered options

- Keep all 2,866 unit tests and merely append more E2E tests on top. Rejected because heavily mocked unit suites create false confidence, slow refactors with brittle private-attribute failures, and obscure real runtime blind spots.
- Delete all unit tests and rely exclusively on live LLM benchmarks. Rejected because pure invariant properties (security containment, Hypothesis state machines, WAL recovery, architecture rules, and TLA+ turn lifecycles) catch combinatorial edge cases in seconds without GPU time.
- Adopt a heavy external evaluation framework (Inspect AI / Harbor) as the sole benchmark runner before establishing local Windows coverage. Rejected because Docker/WSL2 is not guaranteed on local Windows workstations and external wrappers obscure Penna's native `events.jsonl` KV-cache and compaction telemetry; lightweight public dataset loaders can still be reused inside `benchmarks/`.

## Consequences

- `tests/test_architecture_layers.py` rejects `FakeModel`, `SimpleNamespace`, `MagicMock`, and `unittest.mock` inside `tests/e2e/test_*.py`.
- `pyproject.toml` defines `e2e`, `e2e_tui`, `terminal`, and `live_llm` pytest markers so fast invariants, parallel headless E2E (`-n auto`), capped ConPTY E2E, and live-model suites run cleanly without interfering.
- `benchmarks/` provides deterministic local benchmarking and peer `mcode` A/B scorecards without committing large external datasets or third-party binaries to git.

## Verification and acceptance criteria

ADR 0016 moves from `Accepted` to `Implemented` when all checks below pass with raw executed evidence:

- Unit test count in `tests/test_*.py` is reduced by at least 80% (from 2,866 down to <= 575 core invariant tests) while `test_architecture_layers.py` and `test_spec_consistency.py` pass.
- `tests/e2e/` reaches at least 1,000 real end-to-end collected tests with zero `FakeModel`/`SimpleNamespace`/`unittest.mock` usage and passes under parallel pytest execution.
- `benchmarks/` downloads the lightweight public core datasets, executes Tier 1 sequentially against a live local endpoint for both `penna` and `mcode`, and writes raw per-task JSON artifacts plus a strict binary PASS/FAIL scorecard.
- An independent release-blocker audit pass executes all six attack classes with raw outputs and zero silent workarounds.
