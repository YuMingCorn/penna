# Development, testing, and packaging

[繁體中文](development.zh-TW.md)

This guide explains how contributors set up a local development environment, run verification gates and benchmarks, build packages, and publish releases for `penna`.

## Set up the environment

Clone the repository and install test dependencies with `uv` or `pip`:

```bash
git clone https://github.com/YuMingCorn/penna.git
cd penna
uv sync --extra test
# Or install with pip
pip install -e ".[test]"
```

If you run optional Playwright browser tests, install the `browser` extra and Chromium:

```bash
pip install -e ".[browser,test]"
playwright install chromium
```

### Build the Web Studio frontend (`web/`)

The local Web Studio frontend lives under `web/` and uses TypeScript 5.8, React 19, and Vite 6. Building it requires Node.js. The build writes bundled assets into `src/penna/web/static/`, which Python packaging and PyInstaller include as package data:

```bash
cd web
npm ci
npm run typecheck   # tsc --noEmit
npm run build       # tsc --noEmit && vite build -> ../src/penna/web/static/
```

For hot-reloading development, start `penna web --no-browser` on port `8765` in one terminal and `npm run dev` on port `5173` in another. Vite proxies `/api` and `/ws` to `127.0.0.1:8765`.

## Run checks and tests

Offline tests run without a live model server. On Windows consoles with non-UTF-8 locales, set `PYTHONUTF8=1` before running `pytest`.

```bash
# Unified verification gate matching CI
uv run python scripts/verify.py --tier fast       # Ruff (incl. ANN401), AST guard, codemap, mypy-core, mypy-guard-scripts
uv run python scripts/verify.py --tier precommit  # + mypy-cli caps, deterministic startup probes, H1-H11 harness audit
uv run python scripts/verify.py --tier full       # + startup timing probes, full harness audit, full offline pytest
uv run python scripts/verify.py --tighten         # Regenerate codemap and lower arch_baseline.json ceilings

# Unit, property, proof, and architecture-layer tests
uv run pytest -n auto -m "not e2e and not terminal and not live_llm"

# Zero-mock E2E suites (real penna process and scripted HTTP model server)
uv run pytest -n auto tests/e2e -m "not e2e_tui and not terminal"

# Fullscreen interactive TUI E2E tests (lower concurrency recommended)
uv run pytest -n 6 tests/e2e -m "e2e_tui or terminal"

# Real PTY terminal tests
uv run pytest -n auto tests/terminal
```

CI in `.github/workflows/ci.yml` runs on Ubuntu and Windows across Python 3.11, 3.12, and 3.13.

## Verification and architecture gates

- **Static and layer checks (`scripts/verify.py`).** Runs `ruff` (including `ANN401` banning bare `Any` in annotations) and `mypy --strict` across all 11 non-CLI subpackages.
- **AST and baseline guard (`scripts/guard.py`).** Enforces the 12-package acyclic DAG, zero runtime cycles, zero bare `Any` (`quality.bare_any`), a complexity cap of `40`, non-increasing ceilings in `scripts/arch_baseline.json`, and zero mocks in `tests/e2e/test_*.py` and `tests/terminal/test_*.py`.
- **Startup and audit probes.** `scripts/startup_probe.py` enforces cold-start module and memory budgets. `scripts/harness_audit.py` checks H1 through H11 invariants across WAL, trace, TUI quiescence, render caches, CI, test determinism, lazy barrels, cross-OS behavior, PyInstaller packaging parity, startup preload serialization, and KV-cache / single-slot compaction.
- **Property and proof suites.** Hypothesis suites (`tests/test_props_*.py`) and invariant checks (`tests/test_prove_*.py`) test permissions, redaction, WAL replay, rewind isolation, compaction, memory integrity, plugins, Web UI protocols, and settings.

## Run live pre-release dogfooding

Reusable, self-contained dogfooding scripts live under `scripts/dogfood/` and exercise real `penna web`, PTY/ConPTY TUI, `penna -p`, and `ModelPool` flows against loopback OpenAI SSE servers without mocks. See [scripts/dogfood/README.md](../scripts/dogfood/README.md) for prerequisites and `--out-dir` options.

```bash
uv run python scripts/dogfood/exam_stress.py      # Deterministic 5-scenario stress harness
uv run python scripts/dogfood/dogfood_web.py      # Live Playwright Web Studio E2E (requires browser extra)
uv run python scripts/dogfood/dogfood_tui.py      # Live PTY/ConPTY TUI, CLI, overflow & Tier-1 routing
uv run python scripts/dogfood/ui_previews.py      # Standalone Web + 2x TUI visual preview gallery
```

## Run live benchmarks

Run the deterministic benchmark suite against any local OpenAI-compatible server. See [the benchmark guide](../benchmarks/README.md) for all six tracks, Harbor presets, and three-tier ephemeral dependencies.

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

## Packaging and releases

Penna follows SemVer `0.x` versioning. Minor versions add features or breaking changes, and patch versions ship fixes.

Build a pure-Python wheel and source distribution:

```bash
uv build --out-dir dist
```

Follow these steps to publish a release:

1. Update `__version__` in `src/penna/__init__.py`.
2. Add the release entry to `CHANGELOG.md`.
3. Create an annotated Git tag and push it, for example `git tag -a v0.12.0 -m "v0.12.0"` followed by `git push origin v0.12.0`.

Pushing a version tag triggers `.github/workflows/release.yml`. That workflow builds the wheel, source distribution, and Windows, Linux, and macOS standalone `onedir` archives plus `SHA256SUMS.txt` from `packaging/penna.spec`, then publishes them to [GitHub Releases](https://github.com/YuMingCorn/penna/releases).

To build and smoke-test a local Windows bundle under `dist/release/` outside the automated workflow, run the legacy local bundler:

```bash
uv run --python 3.12 --no-project --with pyinstaller --with . python packaging/build_exe.py
```

## Code reading paths

- **Top-down.** Start at `src/penna/cli/__init__.py::main`, then follow `src/penna/cli/launch.py`, `src/penna/cli/app.py`, and `src/penna/cli/session_runner.py` (`build` and `run_session`). For the Web Studio path, read `src/penna/web/server.py` and `src/penna/web/manager.py`. Continue to `src/penna/runtime/core/loop.py::TurnRunner`, `src/penna/model/pool.py`, `src/penna/runtime/core/executor.py`, `src/penna/permission/engine.py`, and `src/penna/context/` (`session.py`, `compact.py`, `compact_clearing.py`, `compact_incremental.py`, and `rehydration.py`).
- **Bottom-up.** Start at `src/penna/config/` and `src/penna/utils/` (`events.py` and `attachments/`). Next, read `src/penna/context/config.py`, `src/penna/tools/base.py`, `src/penna/tools/archive.py`, `src/penna/model/client.py`, `src/penna/permission/engine.py`, `src/penna/runtime/core/executor.py`, `src/penna/runtime/agent/agent.py`, `src/penna/runtime/core/loop.py`, `src/penna/web/`, and `src/penna/cli/`.
