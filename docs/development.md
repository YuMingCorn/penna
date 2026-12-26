# Development, Testing, and Packaging

[繁體中文](development.zh-TW.md)

This guide is for contributors working on **penna** itself.

---

## Environment setup

```bash
git clone https://github.com/YuMingCorn/penna.git
cd penna
uv sync --extra test
# or
pip install -e ".[test]"
```

Optional Playwright browser tests require:

```bash
pip install -e ".[browser,test]"
playwright install chromium
```

---

## Running checks and tests

Offline tests run without a live model server. On Windows consoles with non-UTF-8 locales, set `PYTHONUTF8=1` before running `pytest`.

```bash
# Unified verification gate (single source of truth matching CI)
uv run python scripts/verify.py --tier fast       # Ruff (incl. ANN401), AST guard, codemap, mypy-core, mypy-guard-scripts
uv run python scripts/verify.py --tier precommit  # + mypy-cli ratchet, deterministic startup probes, H1-H7 harness audit
uv run python scripts/verify.py --tier full       # + startup timing probes, full harness audit, full offline pytest
uv run python scripts/verify.py --tighten         # Regenerate codemap and monotonically lower arch_baseline.json ceilings

# Unit, property, proof, and architecture-layer tests
uv run pytest -n auto -m "not e2e and not terminal and not live_llm"

# Zero-mock E2E suites (real penna process + scripted HTTP model server)
uv run pytest -n auto tests/e2e -m "not e2e_tui and not terminal"

# Full-screen interactive TUI E2E tests (lower concurrency recommended)
uv run pytest -n 6 tests/e2e -m "e2e_tui or terminal"

# Real PTY terminal tests
uv run pytest -n auto tests/terminal
```

CI (`.github/workflows/ci.yml`) runs on Ubuntu and Windows across Python 3.11, 3.12, and 3.13.

---

## Verification & architecture gates

- **Unified static & layer guardrails:** `scripts/verify.py` orchestrates `ruff` (including `ANN401` banning bare `Any` in function annotations), `scripts/guard.py` (enforcing the eleven-package DAG, zero runtime cycles, hard `quality.bare_any` zero-tolerance across params/returns/`AnnAssign`/unions, complexity cap `<= 40`, monotonic baselines in `scripts/arch_baseline.json`, and zero mocks in `tests/e2e/test_*.py` and `tests/terminal/test_*.py`), `mypy --strict`, `scripts/startup_probe.py` cold-start budgets, and `scripts/harness_audit.py` (H1–H7 WAL/trace/TUI/cache/CI/cross-OS invariants).
- **Property & proof tests:** Hypothesis property suites (`tests/test_props_*.py`) and invariant checks (`tests/test_prove_*.py`) cover permissions, redaction, WAL replay, rewind isolation, compaction, memory integrity, plugins, and settings.

---

## Live benchmarks

Run the deterministic evaluation suite against any local OpenAI-compatible server (see [benchmarks/README.md](../benchmarks/README.md) for all six tracks, Harbor presets, and 3-tier ephemeral dependencies):

```bash
uv run python benchmarks/run_bench.py --list-tracks
uv run python benchmarks/run_bench.py --show-deps
uv run python benchmarks/run_bench.py --track all --profile smoke --dry-run
uv run python benchmarks/run_bench.py \
  --track workspace --tier 1 --trials 3 --metering-proxy \
  --harnesses minimal,penna \
  --base-url http://127.0.0.1:8080/v1 \
  --model <model-id> \
  --timeout 300
```

---

## Packaging & releases

Penna uses SemVer `0.x` versioning: minor versions introduce features or breaking changes, and patch versions ship fixes.

Build a pure-Python wheel and source distribution:

```bash
uv build --out-dir dist
```

Release workflow:

1. Update `__version__` in `src/penna/__init__.py`.
2. Add the release entry to `CHANGELOG.md`.
3. Create an annotated tag and push it (for example, `git tag -a v0.10.0 -m "v0.10.0"` and `git push origin v0.10.0`).

Pushing a version tag (for example, `v0.10.0`) triggers `.github/workflows/release.yml`, which builds the wheel, sdist, and Windows, Linux, and macOS standalone bundles (`onedir` archives plus `SHA256SUMS.txt`) from `packaging/penna.spec` and publishes them to [GitHub Releases](https://github.com/YuMingCorn/penna/releases).

Legacy local Windows-only bundler (separate from `.github/workflows/release.yml`):

```bash
uv run --python 3.12 --no-project --with pyinstaller --with . python packaging/build_exe.py
```

`packaging/build_exe.py` builds and smoke-tests a local Windows bundle under `dist/release/` only and is not used by the automated release workflow.

---

## Suggested code reading paths

- **Top-down:** `src/penna/cli/__init__.py::main` -> `src/penna/cli/launch.py` -> `src/penna/cli/app.py` & `src/penna/cli/session_runner.py` (`build`, `run_session`) -> `src/penna/runtime/core/loop.py::TurnRunner` -> `src/penna/model/pool.py`, `src/penna/runtime/core/executor.py`, `src/penna/permission/engine.py`, `src/penna/context/` (`session.py`, `compact.py`, `compact_clearing.py`, `rehydration.py`).
- **Bottom-up:** `src/penna/utils/` -> `src/penna/utils/events.py` -> `src/penna/context/config.py` -> `src/penna/tools/base.py` & `src/penna/tools/archive.py` -> `src/penna/model/client.py` -> `src/penna/permission/engine.py` -> `src/penna/runtime/core/executor.py` -> `src/penna/runtime/agent/agent.py` -> `src/penna/runtime/core/loop.py` -> `src/penna/cli/`.
