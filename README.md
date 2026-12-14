<p align="center"><img src="assets/penna-icon.svg" width="128" alt="penna quill icon"></p>
<h1 align="center">penna</h1>
<p align="center">A general-purpose local terminal agent for OpenAI-compatible, Anthropic, Gemini, and OpenAI Codex models. It edits files, runs shell commands, inspects text, images, and common documents, and runs on your own machine against your own model server.</p>
<p align="center"><a href="README.zh-TW.md">繁體中文 README</a> · <a href="docs/release-0.2.0.md">Release 0.2.0</a> · <a href="GLOSSARY.md">Glossary</a> · <a href="CHANGELOG.md">Changelog</a></p>

## Overview

penna connects local terminal sessions to any OpenAI-compatible chat completions endpoint, including vLLM, SGLang, Ollama, llama.cpp, LM Studio, and cloud APIs. It also supports native Anthropic, Gemini, and OpenAI Codex APIs. After you add a Model Node in `/model`, penna sends prompts to that server, runs model-requested tools, asks before mutating files, and streams live progress.

penna is a general-purpose local terminal agent for editing files, running shell commands, searching codebases and AST symbols, inspecting text, images, and common document formats (PDF, DOCX, XLSX, PPTX) read-only through `Read`, and isolating parallel work with Background Subagents and Worktree Isolation.

Each person installs penna on their own computer and connects it to their own model server. Do not run penna as a shared multi-user service. A shared service runs under one account and exposes every user's files to that account.

## Quick start

1. Install penna with the Windows standalone installer, a prebuilt executable, or `uv tool install .`.
2. Open your project directory and start penna:

   ```bash
   cd your-project
   penna
   ```

   A fresh start opens with an empty model pool, zero Model Nodes, and unassigned Role Routes for `lead`, `subagent`, `classifier`, and `compact`. Slash commands work immediately. Sending chat text without a configured Model Node prints a hint to open `/model`.

3. Run `/model` to add your first Model Node. Press `a` to open the blank inline form, enter your endpoint details or select a provider template, and press `p` to run a 5-second live `GET /models` Health Probe. Assign Role Routes with arrow keys and press `Ctrl+S` to save atomically. API keys live only in `~/.penna/.env` and never enter `settings.json`.
4. You can also initialize `~/.penna/settings.json` and `~/.penna/.env` with `penna setup`, or pass explicit flags at launch:

   ```bash
   penna --base-url http://127.0.0.1:11434/v1 --model qwen3-coder:30b --api-key ollama
   ```

penna no longer auto-adopts a legacy top-level `model.base_url` entry without `models.nodes`. Configure endpoints through `/model`, `models.nodes`, explicit CLI flags, or environment variables. Run `/config reload` after editing settings files by hand.

Your model server must support streaming `/chat/completions` with function calling, or implement a supported native Anthropic, Gemini, or OpenAI Codex API. At startup, penna queries the configured server for its context window and warns when `context_tokens` differs.

## Install

penna requires Python 3.11 or newer, except when you run the prebuilt executables.

### Windows standalone installer

`packaging/build_exe.py` writes four executables and `latest.json` into `dist/release/`:

| File | Purpose |
|---|---|
| `penna-setup.exe` | Standalone installer that bundles the other three executables. |
| `penna.exe` | Single-file penna executable. |
| `update.exe` | SHA-256 verified updater. |
| `uninstall.exe` | Uninstaller for installed files. |
| `latest.json` | Release version and SHA-256 digests for `update.exe`. |

Run `penna-setup.exe` to install the executables under `%LOCALAPPDATA%\Programs\penna`, prepend that directory to your user `PATH`, and register penna in Windows Apps. Open a new terminal and verify with `penna --version`.

Run `update.exe` to upgrade from the original install directory, a passed folder or HTTP or HTTPS URL, or `PENNA_UPDATE_SOURCE`. It verifies every file's SHA-256 before replacing any file and rolls back partial failures. Run `update.exe --check` to check versions without downloading.

Remove penna through Windows Settings under Apps or by running `uninstall.exe`. It deletes only files tracked in `install.json` and keeps `~/.penna` unless you confirm removal or pass `--purge`.

### Prebuilt executable

Each [GitHub release](https://github.com/OWNER/penna/releases/latest) publishes single-file executables that require no Python runtime:

| System | Download | Contents |
|---|---|---|
| Windows x64 | [penna-windows-x64.zip](https://github.com/OWNER/penna/releases/latest/download/penna-windows-x64.zip) | `penna.exe` |
| Linux x64 | [penna-linux-x64.tar.gz](https://github.com/OWNER/penna/releases/latest/download/penna-linux-x64.tar.gz) | `penna` |

Extract the archive and place the binary on your `PATH`. The standalone executable omits the optional Playwright `Browser` tool.

### From source

Clone the repository and install with `uv` or `pip`:

```bash
uv tool install .
uv sync --extra test
pip install -e ".[test]"
```

Install optional extras when needed:

```bash
pip install "penna[browser]" && playwright install chromium
pip install "penna[test]"
```

## Architecture and repository layout

The core loop lives in `query()` inside `src/penna/runtime/loop.py`. It runs each request as an async generator that calls the model, executes tools, checks stop conditions, and yields typed events. The full-screen TUI, the inline terminal, and single-shot `-p` mode consume the same event stream.

`Agent` in `src/penna/runtime/agent.py` splits state into three parts. `RunConfig` holds frozen run settings. `RuntimeServices` holds tree-wide shared services such as permissions, hooks, the model pool, background tasks, and checkpoints. `AgentScope` holds per-agent state such as the working directory, model, tools, session, and usage ledger.

```text
User -> cli/app.py, cli/screen.py -> runtime/loop.query() -> model stream -> typed Event stream
                                         |                                 |
                                         +-> permissions, tools,           +-> cli/render.py (Rich + status line)
                                             compaction, hooks             +-> cli/screen.py (default TUI)
```

The codebase lives under nine subpackages in `src/penna/`, enforced by `tests/test_architecture_layers.py`:

```text
src/penna/                  Installable Python package
├── __init__.py __main__.py Public library API and CLI entry
├── cli/                    CLI, slash commands, InputRouter, Rich renderer, full-screen TUI, themes
├── config/                 Layered setting sources and tunable constants
├── context/                Config, prompts, AGENTS.md, skills, memory, compaction, sessions
├── model/                  httpx SSE client, native providers, ModelPool, sampling, thinking, classifier
├── permission/             Six-mode rule engine, protected files, Bash policy, trust gate, checkpoints
├── runtime/                TurnRunner, Agent, typed events, limits, hooks, usage ledger, traces
├── task/                   File-locked task graph, background runner, git worktree isolation
├── tools/                  Files, document reading, Bash, Monitor, web, browser, AST symbols, tasks, MCP
└── utils/                  File locks, JSON parsing, secret redaction, pricing, observability

tests/                      Offline unit, property, cassette, terminal, e2e, and architecture tests
docs/                       Release notes and architecture decision records
packaging/                  PyInstaller spec, entry script, and Windows installer builder
assets/                     Quill icon SVG
GLOSSARY.md                 Project domain language
CHANGELOG.md                Version history in Traditional Chinese
.github/workflows/          CI gates and release workflows
```

- Package and import name is `penna`, invoked with `penna` or `python -m penna`.
- Version is defined once in `src/penna/__init__.py` and printed by `penna --version`.
- Runtime dependencies are `httpx`, `rich`, `python-dotenv`, `prompt_toolkit`, and `pypdf`.
- Branding uses `assets/penna-icon.svg` and color themes in `src/penna/cli/theme.py`, defaulting to `nebula`.

### Reading paths

- **Top-down.** Start at `src/penna/cli/__init__.py::main`, then read `src/penna/cli/launch.py` for startup and folder trust, `src/penna/cli/app.py::build` for agent assembly, and `src/penna/cli/app.py::run_session` for the interactive loop. Follow `src/penna/runtime/loop.py::TurnRunner` into `src/penna/model/pool.py`, `src/penna/runtime/executor.py`, `src/penna/permission/engine.py`, and `src/penna/context/`.
- **Bottom-up.** Modules import without cycles, so start at `src/penna/utils/`, `src/penna/model/repetition.py`, `src/penna/runtime/events.py`, `src/penna/context/config.py`, and `src/penna/tools/base.py`. Continue through `src/penna/model/client.py`, `src/penna/permission/engine.py`, `src/penna/runtime/executor.py`, `src/penna/runtime/agent.py`, `src/penna/runtime/loop.py`, and `src/penna/cli/`.

## Capabilities

| Area | Behavior | Key modules |
|---|---|---|
| Model pool and probes | Fresh starts begin with an empty pool and unassigned Role Routes. The single-panel `/model` draft editor edits nodes and routes in memory, runs live 5-second `GET /models` Health Probes, and saves atomically on `Ctrl+S`. Default chat calls use a 15-second connect retry budget and a 60-second first-byte read timeout with live retry progress and `Esc` cancel. Multi-node setups fail over across `fallback_order` and map reasoning effort per provider. | `src/penna/model/pool.py`, `src/penna/model/client.py`, `src/penna/cli/model_panel.py` |
| Tools and document reading | A single general-purpose core registers built-in file, shell, web, task, and subagent tools plus optional Playwright `Browser`, and defers specialized tools through `ToolSearch`. `Read` inspects text, images, and common document formats (PDF, DOCX, XLSX, PPTX) read-only, while `Write` and `Edit` refuse to overwrite binary document formats with raw text. MCP over stdio and Streamable HTTP requires `"trust": true` before trusting `readOnlyHint`. The system prompt directs the model to run commands directly via `Bash` instead of creating temporary `.sh` or `.ps1` scripts. | `src/penna/tools/`, `src/penna/tools/mcp.py`, `src/penna/context/prompt.py` |
| Full-screen TUI and shortcuts | The default terminal UI keeps turn-level actions inline (ADR 0010) and uses ADR 0009 modal panels for `/model`, `/config`, `/jobs`, and `PagerPanel`. Approvals show a bounded colored diff for `Edit`/`Write` or the full command and working directory for `Bash` before prompting, and background Permission Queue items defer behind a status badge while you type (`Alt+A` or `/approve` opens them). Press `Enter` while running to queue input for the next turn boundary without aborting active tools, `Esc` to cancel immediately (never clearing typed text), double `Esc` on an empty prompt or `/rewind` to branch conversation and restore checkpoints, `!` to run a local shell command that bypasses Plan Mode and injects redacted output, `Ctrl+A` for start-of-line, `F2`/`/select` for native drag-select, `F3`/`/copy [last|code]` for clipboard copy with OSC 52 fallback, `F4`/`Ctrl+B`/`/bg` to background subagents, `Ctrl+O` to toggle expanded cards, and `/pager` to inspect spilled outputs over 400 lines. `/context` renders a themed rounded panel with a segmented horizontal token bar and a category breakdown table across all four themes. Cross-session Input History keeps up to 100 entries, showing `N/N history` at rest and `↑ pos/N history` while browsing. An 80-column four-tier status bar protects safety indicators, and exit guards confirm before stopping live background work. | `src/penna/cli/screen.py`, `src/penna/cli/views.py`, `src/penna/cli/shell_escape.py`, `src/penna/cli/clipboard.py`, `src/penna/cli/keymap.py`, `src/penna/cli/theme.py` |
| Background subagents and Monitor | The `Agent` tool starts a Background Subagent by default with `background=True`, queues ask-gated calls in the interactive Permission Queue, and accepts `isolation="worktree"` for Worktree Isolation. You can stop individual foreground subagents from the agent panel and define named agents in `.penna/agents/` and `~/.penna/agents/`. `Monitor` attaches a Monitor Stream to a new command or an existing background `job_id`, `/jobs` opens a live viewer supporting `u` detach and `x`/`d` kill, and idle wake runs up to 5 turns. | `src/penna/runtime/subagent.py`, `src/penna/runtime/agent_defs.py`, `src/penna/tools/bash.py`, `src/penna/cli/jobs_panel.py`, `src/penna/cli/idle_wake.py` |
| Skills, project rules, and `/resume` | Layered `AGENTS.md` files support `@import`, and `/init` manages `AGENTS.md` only with no project-level system prompt override. Skills load on demand across ranked Skill Sources ordered across project and personal `.penna`, `.agents`, `.claude`, `.gemini`, and `skillPaths`, with source labels in `/skills`. `/resume` computes active message counts, marks `/clear` sessions, clears the screen on switch, replays the last 4 turns, and prints a `/recap` hint for a Session Recap without spending model tokens. | `src/penna/context/project.py`, `src/penna/context/session.py`, `src/penna/context/recap.py`, `src/penna/cli/commands.py` |
| Memory and SHA-256 integrity | User Memory in `~/.penna/memory` and per-repository Project Memory use `FileMemoryStore` with locked atomic `sync_index` and immediate `MEMORY.md` refresh. Each Memory Store keeps a `.hashes.json` Memory Hash Manifest that checks SHA-256 digests before writes to reject conflicts and warns about external edits. Includes `DeleteMemory`, `/memory [list|show|delete|verify|rehash]`, and project `.env` blocks on `PENNA_MEMORY_PATH_OVERRIDE` and `PENNA_DISABLE_AUTO_MEMORY`. | `src/penna/context/memory.py`, `src/penna/tools/files.py`, `src/penna/cli/commands.py` |
| Permissions, checkpoints, compaction, and hooks | Six permission modes, deny, ask, and allow rules, protected file checks, and a folder trust gate guard project hooks, MCP servers, and overrides. `before_tool` hooks only pre-approve mode-default asks and never override `guard`, `rule`, or `memory` checks. `TaskStore` and `WorktreeManager` enforce a strict `task_id` allowlist, local `!` shell escape neutralizes opening and closing wrapper tags case-insensitively within `max_chars`, and `MemoryExtractor` rejects Windows reserved device names while preserving watermark monotonicity across concurrent resets. Unified `/rewind` and idle double `Esc` track rewind epochs to isolate active branch checkpoints while preserving history on disk and saving an automatic undo checkpoint first. Context compaction runs in three layers with optional background `precompute`, 13 hook events support `command`, `http`, and `prompt` handlers, and `penna trace export` exports JSONL traces into OpenAI chat format. | `src/penna/permission/engine.py`, `src/penna/permission/checkpoint.py`, `src/penna/context/memory_extract.py`, `src/penna/runtime/compaction.py`, `src/penna/runtime/hooks.py`, `src/penna/runtime/trace_export.py` |

## CLI flags, subcommands, and permission modes

Supported flags are `--init`, `-p`, `--print`, `--output-format text|json|stream-json`, `--workdir`, `--mode`, `--base-url`, `--model`, `--effort`, `--api-key`, `--continue`, `--resume ID`, `--tui`, `--no-tui`, `--trust`, and `--version`. Pass `bypass` as a shorthand for `bypassPermissions` with `--mode`.

| Subcommand | Effect |
|---|---|
| `penna setup` | Creates or completes `~/.penna/settings.json` and key-only `~/.penna/.env`, then exits. Accepts `--base-url`, `--model`, and `--api-key`. Alias is `--init`. |
| `penna config [list|get|set|reset]` | Reads or writes layered settings through a fast path without loading the full agent or connecting to a model. |
| `penna skills [name|add <source> [name...]|remove <name>]` | Lists, inspects, installs, or removes skills. |
| `penna trace export <traces dir> -o train.jsonl` | Exports lead turns from recorded JSONL traces into OpenAI chat format. |

Single-shot `-p` mode runs without interactive prompts, denies ask-gated calls, and exits with code `0` on `end_turn` or `1` otherwise. When a repository defines project hooks, `postEditChecks`, MCP servers, endpoint overrides, or auto-approving permission rules, interactive mode asks once before loading them and stores trust in `~/.penna/trust.json`. Non-interactive mode skips untrusted project items unless you pass `--trust` or set `AGENT_TRUST=1`.

Type `/help` in an interactive session to list every slash command registered in `src/penna/cli/commands.py`.

### Permission modes

Rule checks always run before the mode default:

| Mode | Behavior |
|---|---|
| `default` | Prompts before every mutating tool call. |
| `acceptEdits` | Auto-approves workspace edits outside `.git`, project `.penna/` except `worktrees/` and `plans/`, user `~/.penna/`, `.env` files, and `AGENTS.md`. Prompts for all other mutations. |
| `plan` | Allows read-only tools and blocks all mutations. Denies MCP tools unless the server has `"trust": true` and declares `readOnlyHint`. |
| `bypassPermissions` | Allows ordinary calls without prompting. Deny rules and the hard deny list still block, while ask rules, Penna control-file and critical-path guards (`source="guard"`), opaque shell invocations, and worktree merges still prompt and cannot be overridden by `before_tool` allow hooks. |
| `dontAsk` | Denies every call that would prompt. Read-only calls and calls approved by allow rules or `before_tool` hooks still run. |
| `auto` | Routes ask decisions to the LLM classifier in `src/penna/model/classifier.py` and falls back to prompting on timeout or `ASK`. Protected file edits always prompt directly. |

### Python library

The `penna` package exposes the same `query()` event stream for programmatic use:

```python
import asyncio
from pathlib import Path
from penna import Agent, PermissionResult, query
from penna.model.client import OpenAIModel
from penna.context.session import Session

async def main():
    workdir = Path(".")
    model = OpenAIModel(base_url="http://127.0.0.1:8080/v1", api_key="local")
    agent = Agent.create(workdir, model, Session.create(workdir))

    async def can_use_tool(req):
        return PermissionResult(allow=True)

    try:
        async for event in query("Fix the tests", agent, can_use_tool=can_use_tool):
            print(event.type, event.to_dict())
    finally:
        await agent.services.aclose()

asyncio.run(main())
```

Update frozen settings on `agent.config` with `agent.reconfigure(...)`. Attach optional modules with `use_project`, `use_tasks`, `enable_subagents`, `use_browser`, and `use_worktrees`.

## Upgrading to 0.2.0

- **Empty default model pool.** Fresh starts create zero Model Nodes and leave `lead`, `subagent`, `classifier`, and `compact` Role Routes unassigned. Legacy top-level `model.base_url` without `models.nodes` is no longer auto-adopted. Open `/model` or pass explicit launch flags.
- **Single-panel `/model` editor and live probes.** Model Nodes, Role Routes, and blank inline forms live inside one draft panel saved atomically on `Ctrl+S`. Health Probes run live 5-second `GET /models` requests, and chat calls use a 15-second connect retry budget with a 60-second read timeout.
- **Background subagents by default.** `Agent` defaults to `background=True`, queues ask-gated tool calls in the interactive Permission Queue, and accepts `isolation="worktree"`. Pass `background=False` to wait in the foreground, or press `F4` or `Ctrl+B` on empty input to move a foreground subagent to the background.
- **Terminal selection, copy, `/jobs`, and `/resume`.** Press `F2` to toggle native drag-select, `F3` or `/copy [last|code]` to copy to the OS clipboard or OSC 52, and `/jobs` or `/monitor` to inspect and kill background work. `/resume` replays active message counts, marks `/clear` sessions, replays the last 4 turns on switch, and prints a `/recap` hint.
- **SHA-256 memory integrity and multi-source Skills.** Each Memory Store keeps a `.hashes.json` Memory Hash Manifest, locks `sync_index`, adds `DeleteMemory` and `/memory [list|show|delete|verify|rehash]`, and blocks memory path overrides in untrusted project `.env` files. Skills discover automatically across ranked `.penna`, `.agents`, `.claude`, `.gemini`, and `skillPaths` sources.

See [CHANGELOG.md](CHANGELOG.md) for older 0.1.0 and 0.0.x migration notes.

## Development, testing, verification, and packaging

All tests run offline without a live model server. On Windows consoles with non-UTF-8 locales, set `PYTHONUTF8=1` before running `pytest`.

```bash
uv run pytest
uv run pytest tests/test_architecture_layers.py
uv run mypy
```

`uv run mypy` checks `src/penna/runtime`, `src/penna/context`, and `src/penna/model` in strict mode according to `pyproject.toml`. CI in `.github/workflows/ci.yml` runs on Ubuntu and Windows across Python 3.11, 3.12, and 3.13. Because Python 3.11 has minor `asyncio` differences, test async changes under Python 3.11 with `uv sync --python 3.11 --extra test`.

### Formal verification and local performance

- **Property and invariant suites.** Hypothesis property tests and stateful models (`tests/test_props_*.py`) plus bounded and exhaustive invariant proofs (`tests/test_prove_*.py`) lock permission lattices, shell redaction, WAL replay, rewind branch isolation, compaction monotonicity, memory boundaries, and concurrency limits.
- **TLA+ and TLC turn-lifecycle model.** `.agents/skills/verify-tool-turn-lifecycle/ToolTurnLifecycle.tla` models streaming tool execution, early read preparation, `StreamRestart`, interruption, checkpoints, and session pairing across 3,588 distinct states with 7 checked safety and deadlock-freedom properties.
- **Local runtime optimizations.** Unstyled streaming text writes directly without Rich layout overhead, `RepetitionDetector` uses C-level `str.rfind` suffix scanning, `PermissionEngine` precompiles deny regexes and caches per-scope path resolution and pure Bash parses, `RepoMap` caches AST symbol outlines by `(path, mtime_ns, size)`, TUI task fragments and frozen system prompt token estimates are memoized, and `penna.runtime.agent` defers heavy runtime imports. Per-event WAL file locking and denied-file read isolation remain strict.

Build a cross-platform pure-Python wheel and source archive with `uv`:

```bash
uv build --out-dir dist
```

Build the Windows standalone installer bundle in `dist/release/` with PyInstaller:

```bash
uv run --python 3.12 --no-project --with pyinstaller --with . python packaging/build_exe.py
```

Pushing a version tag such as `v0.2.0` triggers `.github/workflows/release.yml`, which builds the wheel, sdist, and Windows and Linux executables from `packaging/penna.spec` and publishes them to the GitHub release.

## Documentation map

| Document | Purpose |
|---|---|
| [GLOSSARY.md](GLOSSARY.md) | Canonical domain terms for model routing, background execution, context, and memory. |
| [docs/adr/0001-async-subagents-with-queued-permissions.md](docs/adr/0001-async-subagents-with-queued-permissions.md) | Decision record for running subagents in the background by default with queued permissions. |
| [docs/adr/0002-no-project-level-system-prompt-override.md](docs/adr/0002-no-project-level-system-prompt-override.md) | Decision record for keeping `/init` scoped to `AGENTS.md` without project system prompt overrides. |
| [docs/adr/0003-semver-release-gated-versioning.md](docs/adr/0003-semver-release-gated-versioning.md) | Decision record for adopting release-gated Semantic Versioning 2.0.0. |
| [docs/adr/0004-general-agent-core-and-tool-admission.md](docs/adr/0004-general-agent-core-and-tool-admission.md) | Decision record for unifying the agent core and bounding deferred tool admission. |
| [docs/adr/0005-deterministic-control-plane-and-entropy-bounds.md](docs/adr/0005-deterministic-control-plane-and-entropy-bounds.md) | Decision record for deterministic control-plane gating and fail-closed LLM judges. |
| [docs/adr/0006-terminal-first-mutable-software-and-unix-pipes.md](docs/adr/0006-terminal-first-mutable-software-and-unix-pipes.md) | Decision record for terminal-first pipes and structured `-p` output contracts. |
| [docs/adr/0007-background-memory-extraction-and-scope-boundary.md](docs/adr/0007-background-memory-extraction-and-scope-boundary.md) | Decision record for zero-tool background memory extraction and scope boundaries. |
| [docs/adr/0008-unified-task-subagent-worktree-lifecycle.md](docs/adr/0008-unified-task-subagent-worktree-lifecycle.md) | Decision record for unified task, subagent, and worktree lifecycle management. |
| [docs/adr/0009-unix-tui-panel-interaction-contract.md](docs/adr/0009-unix-tui-panel-interaction-contract.md) | Decision record for the Unix TUI panel keyboard and confirmation contract. |
| [docs/adr/0010-inline-turn-flow-and-single-queue-tui.md](docs/adr/0010-inline-turn-flow-and-single-queue-tui.md) | Decision record for inline turn flow, single-queue input, unified rewind, and `!` shell escape. |
| [docs/adr/0011-builtin-subagents-depth-and-slot-aware-dispatch.md](docs/adr/0011-builtin-subagents-depth-and-slot-aware-dispatch.md) | Decision record for built-in workflow subagents, nesting depth cap, and slot-aware concurrency. |
| [docs/adr/0012-dedicated-exploration-tools-and-honest-tui-display.md](docs/adr/0012-dedicated-exploration-tools-and-honest-tui-display.md) | Decision record for exploration tool guidance and honest TUI semantic summaries. |
| [docs/adr/0013-global-declarative-plugin-packs.md](docs/adr/0013-global-declarative-plugin-packs.md) | Decision record for user-global declarative Plugin Packs with `<Prefix>:<name>` namespacing. |
| [docs/adr/0014-unified-tier1-tier2-slot-aware-dispatch.md](docs/adr/0014-unified-tier1-tier2-slot-aware-dispatch.md) | Decision record for unified tier1/tier2 slot-aware auxiliary model dispatch and `llama.cpp` `/slots` caching. |
| [CHANGELOG.md](CHANGELOG.md) | Release-gated Semantic Versioning 2.0.0 policy and version history in Traditional Chinese. |
