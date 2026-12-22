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
# Strict type checking and ruff static gates (matches CI)
uv run mypy
uvx ruff check --select F821,F401,F811,F841,F823,B023,B018,B904,B007,I001,RUF022,UP035,TID252 src/penna benchmarks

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

- **Package & complexity guardrails:** `tests/test_architecture_layers.py` enforces the eleven-package boundaries under `src/penna/`, complexity/deferred-import ratchets, and forbids mocks in `tests/e2e/test_*.py`.
- **Property & proof tests:** Hypothesis property suites (`tests/test_props_*.py`) and invariant checks (`tests/test_prove_*.py`) cover permissions, redaction, WAL replay, rewind isolation, compaction, memory integrity, plugins, and settings.

---

## Live benchmarks

Run the objective benchmark suite against any local OpenAI-compatible server:

```bash
uv run python benchmarks/fetch_datasets.py --core
uv run python benchmarks/run_bench.py \
  --tier 1 \
  --harnesses penna,mcode \
  --base-url http://127.0.0.1:8080/v1 \
  --model <model-id> \
  --timeout 300
```

---

## Packaging & releases

Build a pure-Python wheel and source distribution:

```bash
uv build --out-dir dist
```

Build and smoke-test the Windows standalone installer bundle (`dist/release/`) with PyInstaller:

```bash
uv run --python 3.12 --no-project --with pyinstaller --with . python packaging/build_exe.py
```

Pushing a version tag (e.g., `v0.8.0`) triggers `.github/workflows/release.yml`, which builds the wheel, sdist, and Windows / Linux / macOS single-file executables from `packaging/penna.spec` and publishes them to [GitHub Releases](https://github.com/YuMingCorn/penna/releases).

---

## Suggested code reading paths

- **Top-down:** `src/penna/cli/__init__.py::main` -> `src/penna/cli/launch.py` -> `src/penna/cli/app.py` (`build`, `run_session`) -> `src/penna/runtime/core/loop.py::TurnRunner` -> `src/penna/model/pool.py`, `src/penna/runtime/core/executor.py`, `src/penna/permission/engine.py`, `src/penna/context/`.
- **Bottom-up:** `src/penna/utils/` -> `src/penna/utils/events.py` -> `src/penna/context/config.py` -> `src/penna/tools/base.py` -> `src/penna/model/client.py` -> `src/penna/permission/engine.py` -> `src/penna/runtime/core/executor.py` -> `src/penna/runtime/agent/agent.py` -> `src/penna/runtime/core/loop.py` -> `src/penna/cli/`.
