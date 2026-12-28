# Penna Live Dogfooding Suite

Reusable, self-contained pre-release verification scripts that exercise real Penna subprocesses, local loopback OpenAI SSE servers, real PTY/ConPTY terminals, and Playwright Chromium with zero mocks of the Penna runtime.

Every script accepts `--out-dir` (defaulting under `<temp>/penna-dogfood/...`) and works cross-platform with no hardcoded user paths.

## Prerequisites

- Base dev/test environment: `uv sync --extra test`
- For `dogfood_web.py` and `ui_previews.py`: install Playwright and Chromium:

```bash
uv sync --extra browser --extra test
uv run playwright install chromium
```

## Scripts

### 1. Deterministic 5-scenario exam stress harness (`exam_stress.py`)

Checks 1M-char `.txt`/`.docx`/`.docs` & 50-page ASCII-header PDF bounds, 25-topic memory consolidation completeness, model parameter injection defense, small-window compaction bounds / slot-reservation cancellation cleanup, and Tier-1 10x latency-skew routing:

```bash
uv run python scripts/dogfood/exam_stress.py
uv run python scripts/dogfood/exam_stress.py --out-dir .scratch/dogfood/exam
```

### 2. Live Web Studio Playwright dogfood (`dogfood_web.py`)

Launches a real `penna web` server against a loopback OpenAI SSE server and drives Chromium through mid-stream Stop, SubagentsPanel 5s+ retention, Plugin Pack update toast & re-approval, 600px narrow viewport layout, >2 MiB read-only file protection, 25-topic MemoryPanel filtering/verification, and model node API validation:

```bash
uv run python scripts/dogfood/dogfood_web.py
uv run python scripts/dogfood/dogfood_web.py --out-dir .scratch/dogfood/web
```

### 3. Live TUI / CLI / ModelPool dogfood (`dogfood_tui.py`)

Drives real fullscreen PTY/ConPTY sessions via `tests.terminal.driver`, `penna -p`, and a live `ModelPool` across all 5 scenarios (streaming + Esc interrupt, `/memory` panel scrolling & preview, `/model`/`/config`/`settings.json` parameter guards, 1M-char docs + 4096 overflow calibration, and Tier-1 10x speed skew). Pass optional scenario numbers to run a subset:

```bash
uv run python scripts/dogfood/dogfood_tui.py
uv run python scripts/dogfood/dogfood_tui.py 1 2 --out-dir .scratch/dogfood/tui
```

### 4. Standalone UI preview gallery (`ui_previews.py`)

Captures the full set of Web Studio screenshots (welcome, live thinking, streaming, mid-stream stopped, folded tools, approval bar, subagents retained, files editor, >2 MiB read-only, 25-topic memory, rewind timeline, plugins toast & narrow 600px, models/routing, trust downgrade banner) plus 2x rendered ConPTY TUI frames (welcome, streaming, interrupted + follow-up, `/memory` scroll, parameter guard) into `--out-dir` with a `manifest.json`:

```bash
uv run python scripts/dogfood/ui_previews.py
uv run python scripts/dogfood/ui_previews.py --out-dir .scratch/dogfood/ui-previews
```

Both `dogfood_web.py` and `ui_previews.py` also accept `--chromium /path/to/chrome` if you want to override Playwright's bundled browser binary.
