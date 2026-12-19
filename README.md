<p align="center"><img src="assets/penna-icon.svg" width="128" alt="penna quill icon"></p>
<h1 align="center">penna</h1>
<p align="center">A local terminal agent for OpenAI-compatible, Anthropic, Gemini, and OpenAI Codex models. It edits files, runs shell commands, reads text, images, and common documents, and runs on your machine against your own model server.</p>
<p align="center"><a href="README.zh-TW.md">繁體中文 README</a> · <a href="docs/ARCHITECTURE.md">Architecture</a> · <a href="GLOSSARY.md">Glossary</a> · <a href="CHANGELOG.md">Changelog (0.7.0)</a></p>

## Overview

penna connects a local terminal session to any OpenAI-compatible chat completions endpoint, including vLLM, SGLang, Ollama, llama.cpp, LM Studio, and cloud APIs. It also supports native Anthropic, Gemini, and OpenAI Codex APIs. After you add a model node in `/model`, penna sends prompts to that server, runs tool calls, asks before changing files, and streams progress.

You can edit files, run shell commands, search code and AST symbols, read text, images, and documents (PDF, DOCX, XLSX, PPTX) read-only through `Read`, and isolate parallel work with background subagents and git worktrees.

Install penna on your own computer and point it at your own model server. Do not run penna as a shared multi-user service. A shared service runs under one account and exposes every user's files to that account.

## Quick start

1. Install penna with the Windows standalone installer, a prebuilt executable, or `uv tool install .`.
2. Open your project directory and start penna:

   ```bash
   cd your-project
   penna
   ```

   A fresh start opens with an empty model pool, zero model nodes, and unassigned role routes for `lead`, `subagent`, `classifier`, and `compact`. Slash commands work right away. If you send chat text before adding a model node, penna prints a hint to open `/model`.

3. Run `/model` to open the **Models** tab in `/settings`. Press `a` to add a model node, enter your endpoint details or pick a provider template, and press `p` to run a 5-second `GET /models` health probe. Assign role routes (`lead`, `subagent`, `classifier`, `compact`) or `tier1` and `tier2` tiers. Edits save atomically. API keys live only in `~/.penna/.env` and never enter `settings.json`.
4. You can also initialize `~/.penna/settings.json` and `~/.penna/.env` with `penna setup`, or pass flags at launch:

   ```bash
   penna --base-url http://127.0.0.1:11434/v1 --model qwen3-coder:30b --api-key ollama
   ```

penna no longer adopts a legacy top-level `model.base_url` entry without `models.nodes`. Configure endpoints through `/model`, `models.nodes`, CLI flags, or environment variables. Run `/config reload` after you edit settings files by hand.

Your model server must support streaming `/chat/completions` with function calling, or implement a supported native Anthropic, Gemini, or OpenAI Codex API. At startup, penna queries the server for its context window and warns when `context_tokens` differs.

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

Run `penna-setup.exe` to install the executables under `%LOCALAPPDATA%\Programs\penna`, prepend that directory to your user `PATH`, and register penna in Windows Apps. Open a new terminal and run `penna --version` to verify.

Run `update.exe` to upgrade from the original install directory, a local folder, an HTTP or HTTPS URL, or `PENNA_UPDATE_SOURCE`. It checks every file's SHA-256 before replacing any file and rolls back partial failures. Run `update.exe --check` to check for updates without downloading.

Remove penna through Windows Settings under Apps or by running `uninstall.exe`. It deletes only files tracked in `install.json` and keeps `~/.penna` unless you confirm removal or pass `--purge`.

### Prebuilt executable

Each [GitHub release](https://github.com/OWNER/penna/releases/latest) publishes single-file executables that do not need a Python runtime:

| System | Download | Contents |
|---|---|---|
| Windows x64 | [penna-windows-x64.zip](https://github.com/OWNER/penna/releases/latest/download/penna-windows-x64.zip) | `penna.exe` |
| Linux x64 | [penna-linux-x64.tar.gz](https://github.com/OWNER/penna/releases/latest/download/penna-linux-x64.tar.gz) | `penna` |

Extract the archive and put the binary on your `PATH`. The standalone executable omits the optional Playwright `Browser` tool.

### From source

Clone the repository and install with `uv` or `pip`:

```bash
uv tool install .
uv sync --extra test
pip install -e ".[test]"
```

Install optional extras when you need them:

```bash
pip install "penna[browser]" && playwright install chromium
pip install "penna[test]"
```

## Architecture and repository layout

The core loop lives in `query()` inside `src/penna/runtime/loop.py`. It runs each request as an async generator that calls the model, executes tools, checks stop conditions, and yields typed events. The full-screen TUI, inline terminal, and single-shot `-p` mode consume the same event stream.

`Agent` in `src/penna/runtime/agent.py` splits state into three parts. `RunConfig` holds frozen run settings. `RuntimeServices` holds shared services such as permissions, hooks, the model pool, background tasks, and checkpoints. `AgentScope` holds per-agent state such as the working directory, model, tools, session, and usage ledger.

```text
User -> cli/app.py, cli/screen/ -> runtime/loop.query() -> model stream -> typed Event stream
                                        |                                  |
                                        +-> permissions, tools,            +-> cli/render.py (Rich + status line)
                                            compaction, hooks              +-> cli/screen/ (default TUI)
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

tests/                      80 unit suites, 23 zero-mock E2E files, 6 VT terminal files
benchmarks/                 Public datasets and penna vs mcode A/B benchmark runner (ADR 0016)
docs/                       Architecture overview (ARCHITECTURE.md), 4K PNG/SVG diagrams, and ADR 0001 to 0021
packaging/                  PyInstaller spec, entry script, and Windows installer builder
assets/                     Quill icon SVG
GLOSSARY.md                 Project domain language
CHANGELOG.md                Version history in Traditional Chinese
.github/workflows/          CI gates and release workflows
```

- Package and import name is `penna`, invoked with `penna` or `python -m penna`.
- Version is defined once in `src/penna/__init__.py` and printed by `penna --version`.
- Runtime dependencies are `httpx`, `rich`, `python-dotenv`, `prompt_toolkit`, and `pypdf`.
- Themes live in `src/penna/cli/theme.py` and default to `nebula`. Branding uses `assets/penna-icon.svg`.

### Reading paths

- **Top-down.** Start at `src/penna/cli/__init__.py::main`. Read `src/penna/cli/launch.py` for startup and folder trust, `src/penna/cli/app.py::build` for agent assembly, and `src/penna/cli/app.py::run_session` for the interactive loop. Follow `src/penna/runtime/loop.py::TurnRunner` into `src/penna/model/pool.py`, `src/penna/runtime/executor.py`, `src/penna/permission/engine.py`, and `src/penna/context/`.
- **Bottom-up.** Modules import without cycles. Start at `src/penna/utils/`, `src/penna/model/repetition.py`, `src/penna/runtime/events.py`, `src/penna/context/config.py`, and `src/penna/tools/base.py`. Continue through `src/penna/model/client.py`, `src/penna/permission/engine.py`, `src/penna/runtime/executor.py`, `src/penna/runtime/agent.py`, `src/penna/runtime/loop.py`, and `src/penna/cli/`.

## Capabilities

| Area | Behavior | Key modules |
|---|---|---|
| Model pool and slot routing | Fresh starts begin with an empty pool. `/model` opens the **Models** tab in `/settings` with 5-second `GET /models` health probes, `llama.cpp` `/slots` probing, and atomic saves. `ModelPool.dispatch_auxiliary` routes auxiliary roles (`subagent`, `compact`, `memory`, `classifier`) across `tier1` and `tier2` while keeping one lead slot reserved (ADR 0014). Single-node 429 and 5xx failures fail fast without multi-layer retries. Truncated SSE streams without `[DONE]` or `finish_reason` fail explicitly. | `src/penna/model/pool.py`, `src/penna/model/client.py`, `src/penna/cli/model_panel.py` |
| Tools, documents, and safety | Built-in file, shell, web, task, and subagent tools plus optional Playwright `Browser` share one core. Specialized tools load on demand through `ToolSearch` (ADR 0004). `Read` inspects text, validated images (PNG chunk, JPEG, GIF, WebP, and BMP checks), and documents (PDF, DOCX, XLSX, PPTX with size and line caps). `Write` and `Edit` enforce SHA-256 stale-read checks, block Windows reserved device names, NTFS Alternate Data Streams (`:`), and trailing dots or spaces, and refuse to overwrite binary documents. | `src/penna/tools/`, `src/penna/tools/mcp.py`, `src/penna/context/prompt.py` |
| Full-screen TUI and panels | Turn-level actions stay inline (ADR 0010). `/settings` (`Config`, `Models`, `Constants`), `/model`, `/plugins` (`/plugin`), and `/pager` follow one keyboard panel contract (ADR 0009). All three editable `/settings` tabs expose only `user` and `project` scopes through a Row-1 **寫入範圍** two-step `Enter` picker; `local` (`.penna/settings.local.json`) stays reserved for runtime-managed overrides such as remembered permission approvals and `/effort`. Keys in `USER_SCOPE_KEYS` (`theme`, `llm_judges_enabled`) show read-only when `project` is selected. The fixed single-line status bar pairs with the `Alt+J` `ActivityPanel`, which now has both **activity** and **named agents** tabs (ADR 0018). The main screen uses light-terminal-safe `dim` and `reverse` styles instead of dark hex blocks, auto-expires notices after 4 seconds, lists `F2` select mode in welcome tips, shows a dynamic `↓` dock hint when the task bar is visible, and collapses completed task lists at turn boundaries. | `src/penna/cli/screen/`, `src/penna/cli/activity_panel.py`, `src/penna/cli/agent_panel.py`, `src/penna/cli/panel.py`, `src/penna/cli/plugins_panel.py`, `src/penna/cli/pager.py`, `src/penna/cli/banner.py` |
| Zero-argument slash commands | Interactive workflows open pickers or panels with no required arguments. This covers `/trust`, `/agents`, `/copy`, `/diff`, `/mcp`, `/context`, `/trace`, `/settings`, `/model`, `/plugins`, `/memory`, `/rewind`, `/theme`, `/effort`, and `/mode`. You do not have to memorize subcommands or flags inside the TUI. | `src/penna/cli/commands/` |
| Execution trace and trajectory export | Execution trace recording is off by default (`trace_enabled = false`). Enable it with `--trace`, `PENNA_TRACE=1`, `trace_enabled = true`, or mid-session `/trace`. Traces write under user scope (`~/.penna/projects/<workdir>/traces/<run-id>/`). The `Session` WAL stays on for `/resume`, `/rewind`, and crash recovery. `penna trace export` projects raw traces into OpenAI Chat SFT JSONL (`--format sft`) or Harbor ATIF v2.0 NDJSON (`--format atif`) with secret redaction on by default (ADR 0021). | `src/penna/runtime/trace.py`, `src/penna/runtime/trace_export.py`, `src/penna/context/session.py` |
| Plugin packs and skills | Declarative plugin packs load from `~/.penna/plugins/`, trusted `.penna/plugins/`, and `pluginPaths` under `<Prefix>:<name>` namespaces (ADR 0013). Project skills cannot hijack installed plugin prefixes. `<env>` declares `.penna/skills/` as penna's native skill authoring path. Marketplace installs enforce a git URL allowlist, run asynchronously through `spawn_tree` with `Esc` cancel, and keep bundled `hooks` and `mcpServers` disabled until you approve them per scope. `/plugins reload` refreshes hooks and stops removed MCP servers. Multi-skill inline prompts preserve newlines, indentation, and case-sensitive names. | `src/penna/context/plugins.py`, `src/penna/context/project.py`, `src/penna/cli/plugins_panel.py`, `src/penna/cli/commands/` |
| Memory M3 and consolidation | `FileMemoryStore` manages user memory (`~/.penna/memory`) and per-repository project memory with locked atomic `MEMORY.md` sync and `.hashes.json` SHA-256 CAS checks (`verify_hashes=True` warns on external edits). `is_safe_memory_root` blocks custom memory paths targeting `.git` or `~/.penna`. Zero-tool `MemoryExtractor` skips workarounds and session logs, injects the current date, and pairs with threshold-gated background memory consolidation on trusted startup and `/memory consolidate` with `[MISSING ON DISK]` path checks (ADR 0007). | `src/penna/context/memory.py`, `src/penna/context/memory_extract.py`, `src/penna/cli/app.py`, `src/penna/tools/files.py` |
| Context compaction and pointers | Truncated outputs, Layer-1 `ToolOutputClearer`, and Layer-2 `LLMSummarizer` emit `<context-pointer>` tags readable with `Read(offset, limit)` or `Grep`. Compaction strips transient reminders, handles `splitTurn` suffix splitting, rehydrates files after compaction, scales down to 4096-token windows, runs optional `precompute` 3-shard sidecar summaries with `carry_forward`, and isolates its 3-fail auto-disable and 3-refill thrash breakers. | `src/penna/runtime/compaction.py`, `src/penna/context/compact.py`, `src/penna/context/precompute.py` |
| Trust gate, `auto` mode, LoopGuard, and subagents | Workspace trust scanning checks `.env`, `settings.json`, `settings.local.json`, `mcp.json`, plugins, skills, agents, and `constants`. In `auto` mode, non-sensitive workspace-local `Write` and `Edit` pass deterministically backed by checkpoints or git, protected paths prompt directly, and `Bash`, network, MCP, and external actions go through the fail-closed `PermissionClassifier` (ADR 0005). `plan` mode and read-only subagents hide mutating tools from the model schema. The peelable three-layer tiered loop guard (`Rule`, `State`, `LLM`) adds Tier-1 argument-agnostic denial and format-error breakers (ADR 0017). Subagents enforce two-tier token budgets, a forced `tools=[]` wrap-up on `max_turns`, deterministic partial handoff reports, control-tag escaping, and default shared-workspace writer serialization (ADR 0019). | `src/penna/permission/trust.py`, `src/penna/permission/engine.py`, `src/penna/runtime/loop_guard.py`, `src/penna/runtime/subagent.py` |

## CLI flags, subcommands, and permission modes

Supported flags are `--init`, `-p`, `--print`, `--output-format text|json|stream-json`, `--workdir`, `--mode`, `--base-url`, `--model`, `--effort`, `--api-key`, `--continue`, `--resume ID`, `--tui`, `--no-tui`, `--trust`, `--allow-memory-write`, `--trace`, and `--version`. Pass `bypass` as a shorthand for `bypassPermissions` with `--mode`.

| Subcommand | Effect |
|---|---|
| `penna setup` | Creates or completes `~/.penna/settings.json` and key-only `~/.penna/.env`, then exits. Accepts `--base-url`, `--model`, and `--api-key`. Alias is `--init`. |
| `penna config [list|get|set|reset]` | Reads or writes layered settings (`user`, `project`, `local`) without loading the full agent or connecting to a model. |
| `penna plugin\|plugins [list\|add\|install\|remove\|enable\|disable\|trust\|untrust\|marketplace]` | Manages plugin packs and marketplaces across `user` and `project` scopes (`--trust` includes trusted project plugins). |
| `penna skills [name|add <source> [name...]|remove <name>]` | Lists, inspects, installs, or removes skills. |
| `penna trace export <path> -o <out.jsonl> --format sft|atif` | Exports a single run or a traces directory to OpenAI Chat SFT JSONL or Harbor ATIF v2.0 NDJSON. Secret redaction is on by default (`--no-redact` disables it; `--agents lead|all` and `--include-errors` also apply). |

Single-shot `-p` mode runs without interactive prompts, denies ask-gated calls, and exits with code `0` on `end_turn` or `1` otherwise. When a repository defines project hooks, `postEditChecks`, MCP servers, endpoint overrides, or auto-approving permission rules, interactive mode asks once before loading them and saves trust in `~/.penna/trust.json`. Non-interactive mode skips untrusted project items unless you pass `--trust` or set `AGENT_TRUST=1`.

Type `/help` in an interactive session to list every slash command registered in `src/penna/cli/commands/`.

### Permission modes

Rule checks always run before the mode default:

| Mode | Behavior |
|---|---|
| `default` | Prompts before every mutating tool call. |
| `acceptEdits` | Auto-approves workspace edits outside `.git`, project `.penna/` except `worktrees/` and `plans/`, user `~/.penna/`, `.env` files, and `AGENTS.md`. Prompts for all other mutations. |
| `plan` | Allows read-only tools and blocks all mutations. Denies MCP tools unless the server has `"trust": true` and declares `readOnlyHint`. |
| `bypassPermissions` | Allows ordinary calls without prompting. Deny rules and the hard deny list still block. Ask rules, control-file and critical-path guards (`source="guard"`), opaque shell invocations, and worktree merges still prompt and cannot be overridden by `before_tool` allow hooks. |
| `dontAsk` | Denies every call that would prompt. Read-only calls and calls approved by allow rules or `before_tool` hooks still run. |
| `auto` | Uses a three-tier split (ADR 0005). Read-only calls and allow rules pass first. Non-sensitive workspace-local `Write` and `Edit` pass deterministically backed by checkpoints or git. Protected paths prompt directly. `Bash`, network, MCP, and external actions go to `PermissionClassifier` with environment facts and truncation markers, failing closed to `ask`. |

### Python library

The `penna` package exposes the same `query()` event stream for Python callers:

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

## Highlights in 0.7.0

- **Opt-in execution traces and dual trajectory export (ADR 0021).** Recording is off by default (`trace_enabled = false`) and turns on with `--trace`, `PENNA_TRACE=1`, `trace_enabled = true`, or mid-session `/trace`. `Session` WAL remains on for recovery. `penna trace export <path> -o <out.jsonl> --format sft|atif` writes OpenAI Chat SFT JSONL or Harbor ATIF v2.0 NDJSON with secret redaction on by default.
- **Unified `/settings` scopes and zero-argument commands (ADR 0009).** `/settings` (`Config`, `Models`, `Constants`) exposes only `user` and `project` scopes via a Row-1 **寫入範圍** picker, keeping `local` for runtime-managed overrides. `/trust`, `/agents` (with a built-in named agents tab in `ActivityPanel`), `/copy`, `/diff`, `/mcp`, `/context`, `/trace`, `/settings`, `/model`, `/plugins`, `/memory`, `/rewind`, `/theme`, `/effort`, and `/mode` work with zero arguments.
- **Main-screen TUI polish.** Light-terminal-safe `dim` and `reverse` styles replace hardcoded dark hex blocks. Notices expire after 4 seconds. Welcome tips list `F2` select mode, the composer dock displays a dynamic `↓` hint when tasks are visible, and completed task lists collapse reliably at turn boundaries.
- **Subagent resilience and write serialization (ADR 0019).** Subagents run one forced `tools=[]` wrap-up turn on `max_turns`, produce deterministic partial handoff reports on `token_budget`, `doom_loop`, or errors, escape control tags, isolate per-child budgets (`window * 25`) under an outer auto ceiling (`window * 100`) or hard cap, serialize non-worktree mutating background writers behind `queued (shared workspace)`, and clamp default `max_background_tasks` to `[2, 8]` based on probed slots.
- **Tiered LoopGuard and three-tier `auto` mode (ADR 0017, ADR 0005).** Independent `Rule`, `State`, and `LLM` layers add range-aware read tracking, post-compaction file rehydration, pre-permission `Tool.validate_args`, and Tier-1 argument-agnostic denial and format-error breakers. In `auto` mode, non-sensitive workspace-local `Write` and `Edit` pass deterministically while `PermissionClassifier` checks `Bash`, network, MCP, and external calls.
- **Status bar, compaction, and memory consolidation (ADR 0018, ADR 0007).** The fixed single-line status bar pairs with the `Alt+J` `ActivityPanel`, `splitTurn` compaction, NUL and UTF-8 BOM `Read` hygiene, anti-pollution memory extraction, and threshold-gated background memory consolidation. `.penna/skills/` is declared as the native authoring path.

See [CHANGELOG.md](CHANGELOG.md) for the full release history.

## Development, testing, verification, and packaging

Offline tests run without a live model server. On Windows consoles with non-UTF-8 locales, set `PYTHONUTF8=1` before you run `pytest`.

```bash
uv run mypy
uv run pytest -n auto -m "not e2e and not terminal and not live_llm"
uv run pytest -n auto tests/e2e -m "not e2e_tui and not terminal"
uv run pytest -n 6 tests/e2e -m "e2e_tui or terminal"
uv run pytest -n auto tests/terminal
```

Run the live objective benchmark suite against a local OpenAI-compatible server:

```bash
uv run python benchmarks/fetch_datasets.py --core
uv run python benchmarks/run_bench.py --tier 1 --harnesses penna,mcode --base-url http://127.0.0.1:8080/v1 --model <model-id> --timeout 300
```

`uv run mypy` checks `src/penna/runtime`, `src/penna/context`, and `src/penna/model` in strict mode as configured in `pyproject.toml`. CI in `.github/workflows/ci.yml` runs on Ubuntu and Windows across Python 3.11, 3.12, and 3.13.

### Formal verification and local performance

- **Invariant and zero-mock E2E suites.** Hypothesis property models (`tests/test_props_*.py`), proof checks (`tests/test_prove_*.py`), architecture layer gates (`tests/test_architecture_layers.py` forbidding mocks in `tests/e2e/test_*.py`), and 23 E2E test files verify permissions, shell redaction, WAL replay, rewind isolation, compaction, memory integrity, plugins, and settings.
- **TLA+ and TLC turn-lifecycle model.** `.agents/skills/verify-tool-turn-lifecycle/ToolTurnLifecycle.tla` models streaming tool execution, early read preparation, `StreamRestart`, interruption, checkpoints, and session pairing across 12,032 generated states (6,960 distinct states) with 7 checked safety and deadlock-freedom properties.
- **Local runtime optimizations.** Unstyled streaming text writes directly without Rich layout overhead. `RepetitionDetector` uses C-level `str.rfind` suffix scanning. `PermissionEngine` precompiles deny regexes and caches per-scope path resolution and pure Bash parses. `RepoMap` caches AST symbol outlines by `(path, mtime_ns, size)`. Startup memory and task snapshots load without blocking.

Build a cross-platform pure-Python wheel and source archive with `uv`:

```bash
uv build --out-dir dist
```

Build and smoke-test the Windows standalone installer bundle in `dist/release/` with PyInstaller:

```bash
uv run --python 3.12 --no-project --with pyinstaller --with . python packaging/build_exe.py
```

Pushing a version tag such as `v0.7.0` triggers `.github/workflows/release.yml`, which builds the wheel, sdist, and Windows and Linux executables from `packaging/penna.spec` and publishes them to the GitHub release.

## Documentation map

| Document | Purpose |
|---|---|
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Package boundaries, turn flow, invariants, and verification pyramid. |
| [GLOSSARY.md](GLOSSARY.md) | Domain terms for model routing, background execution, context, memory, traces, and benchmarks. |
| [docs/adr/0001-async-subagents-with-queued-permissions.md](docs/adr/0001-async-subagents-with-queued-permissions.md) | Running subagents in the background by default with queued permissions. |
| [docs/adr/0002-no-project-level-system-prompt-override.md](docs/adr/0002-no-project-level-system-prompt-override.md) | Keeping `/init` scoped to `AGENTS.md` without project system prompt overrides. |
| [docs/adr/0003-semver-release-gated-versioning.md](docs/adr/0003-semver-release-gated-versioning.md) | Release-gated Semantic Versioning 2.0.0. |
| [docs/adr/0004-general-agent-core-and-tool-admission.md](docs/adr/0004-general-agent-core-and-tool-admission.md) | Unified agent core and bounded deferred tool admission. |
| [docs/adr/0005-deterministic-control-plane-and-entropy-bounds.md](docs/adr/0005-deterministic-control-plane-and-entropy-bounds.md) | Deterministic control-plane gating and fail-closed LLM judges. |
| [docs/adr/0006-terminal-first-mutable-software-and-unix-pipes.md](docs/adr/0006-terminal-first-mutable-software-and-unix-pipes.md) | Terminal-first pipes and structured `-p` output contracts. |
| [docs/adr/0007-background-memory-extraction-and-scope-boundary.md](docs/adr/0007-background-memory-extraction-and-scope-boundary.md) | Zero-tool background memory extraction and scope boundaries. |
| [docs/adr/0008-unified-task-subagent-worktree-lifecycle.md](docs/adr/0008-unified-task-subagent-worktree-lifecycle.md) | Unified task, subagent, and worktree lifecycle management. |
| [docs/adr/0009-unix-tui-panel-interaction-contract.md](docs/adr/0009-unix-tui-panel-interaction-contract.md) | Unix TUI panel keyboard, confirmation, and unified `user`/`project` scope contract. |
| [docs/adr/0010-inline-turn-flow-and-single-queue-tui.md](docs/adr/0010-inline-turn-flow-and-single-queue-tui.md) | Inline turn flow, single-queue input, unified rewind, and `!` shell escape. |
| [docs/adr/0011-builtin-subagents-depth-and-slot-aware-dispatch.md](docs/adr/0011-builtin-subagents-depth-and-slot-aware-dispatch.md) | Built-in workflow subagents, nesting depth cap, and slot-aware concurrency. |
| [docs/adr/0012-dedicated-exploration-tools-and-honest-tui-display.md](docs/adr/0012-dedicated-exploration-tools-and-honest-tui-display.md) | Exploration tool guidance and honest TUI semantic summaries. |
| [docs/adr/0013-global-declarative-plugin-packs.md](docs/adr/0013-global-declarative-plugin-packs.md) | User-global declarative plugin packs with `<Prefix>:<name>` namespacing. |
| [docs/adr/0014-unified-tier1-tier2-slot-aware-dispatch.md](docs/adr/0014-unified-tier1-tier2-slot-aware-dispatch.md) | Unified `tier1` and `tier2` slot-aware auxiliary model dispatch and `llama.cpp` `/slots` caching. |
| [docs/adr/0016-test-pyramid-inversion-and-live-harness-benchmarking.md](docs/adr/0016-test-pyramid-inversion-and-live-harness-benchmarking.md) | Unit-test pruning, zero-mock E2E expansion, zero-trust QA contract, and live benchmarks. |
| [docs/adr/0017-tiered-peelable-loop-guard.md](docs/adr/0017-tiered-peelable-loop-guard.md) | Peelable three-layer tiered loop guard (`Rule`, `State`, `LLM`) and Tier-1 denial and format breakers. |
| [docs/adr/0018-zero-jitter-status-bar-and-modal-activity-viewer.md](docs/adr/0018-zero-jitter-status-bar-and-modal-activity-viewer.md) | Fixed single-line status bar, hysteresis footer, and `Alt+J` modal activity viewer. |
| [docs/adr/0019-subagent-resilience-budget-isolation-and-shared-write-serialization.md](docs/adr/0019-subagent-resilience-budget-isolation-and-shared-write-serialization.md) | Forced tool-less subagent wrap-up, deterministic partial handoff, two-tier token budgets, and shared-workspace write serialization. |
| [docs/adr/0020-capability-negotiated-model-configuration.md](docs/adr/0020-capability-negotiated-model-configuration.md) | Capability-negotiated model configuration and constrained TUI controls. |
| [docs/adr/0021-opt-in-execution-trace-and-dual-trajectory-export.md](docs/adr/0021-opt-in-execution-trace-and-dual-trajectory-export.md) | Opt-in execution tracing and dual SFT and ATIF v2.0 trajectory export. |
| [CHANGELOG.md](CHANGELOG.md) | Release-gated Semantic Versioning 2.0.0 policy and version history in Traditional Chinese. |
