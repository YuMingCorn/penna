# penna

[繁體中文 README](README.zh-TW.md) | [Manual (Traditional Chinese)](docs/penna-manual.zh-TW.md)

penna is a local agent that runs on OpenAI-compatible models, such as Qwen on Strata or a cloud API. It started as a coding agent for one developer. It also serves accounting and admin staff: it reads Excel, Word, PowerPoint, and PDF files and writes Excel and Word files, runs in a browser with `penna web`, and gives IT a managed settings file and an audit log.

The coding side has a typed async-generator agent loop, deferred tool loading (`ToolSearch`), an MCP client (stdio and Streamable HTTP), AST `SymbolOutline` and `RepoMap`, six permission modes with an LLM classifier, a folder trust gate, git-tree checkpoints (`/rewind`), three-layer context compaction, hooks, persistent memory, task dependency graphs, subagents with hard limits, git worktree isolation, a crash-safe session event log, model failover for every role, a live status line, and a full-screen TUI.

- Package name: `penna` (also the Python import name)
- CLI commands: `penna` or `python -m penna`
- Branding: `penna` with a feather quill icon and a sky-blue accent (`#38bdf8`); design source in `docs/penna-ui/`
- Version: defined once in `src/penna/__init__.py`; `penna --version` prints it
- Runtime requirements: Python 3.11 or newer, plus `httpx`, `rich`, `python-dotenv`, `prompt_toolkit`, and `pypdf`
- Architecture: seven subpackages over a hand-written async generator. `tests/test_architecture_layers.py` enforces the import boundaries.

```text
User -> cli/app.py, cli/screen.py, cli/web.py -> runtime/loop.query() -> model stream -> typed Event stream
                                                       |                                 |
                                                       +-> permissions, tools,           +-> cli/render.py (Rich + status line)
                                                           compaction, hooks, audit log  +-> cli/screen.py (default), cli/web.py (penna web)
```

## 1. Repository layout

`penna` has 7 subpackages. `tests/test_architecture_layers.py` enforces the import boundaries between them.

```text
src/penna/                  Installable Python package
├── __init__.py __main__.py Public library API (query, Agent, Event) and CLI entry
├── runtime/                Agent loop (TurnRunner), the Agent object, typed events, run limits and token budget, hooks, usage ledger, audit log, post-edit checks
├── model/                  httpx SSE client (Strata, llama.cpp, Ollama, vLLM), ModelPool, sampling, thinking, classifier
├── context/                Config, layered and managed settings, prompt profiles, AGENTS.md, skills, memory, compaction, sessions
├── permission/             Six-mode rule engine, protected files, Bash policy, workspace trust gate, git-tree checkpoints
├── task/                   File-locked task graph, subagents, background tasks, git worktree isolation
├── tools/                  Files, Bash, web, browser, AST symbols, Office documents, spreadsheets, Word output, tasks, MCP
└── cli/                    CLI, slash commands, InputRouter, Rich renderer, full-screen TUI, penna web, admin check

tests/                      Offline test suite: unit, property, cassette, and AST layer tests

docs/                       User manual (Traditional Chinese) and dated audit reports
scripts/eval_closeness.py   Multi-trial local-model parity benchmark (pass@1, pass^k, p50/p95)
scripts/test_scorecard.py   Unified coverage, unit pass-rate, and live eval quality scorecard
scripts/bench_startup.py    Startup time benchmark against a local stub server
scripts/verify.py           Fast test loop while you change code; --full is the gate before you land
.github/workflows/ci.yml    Ubuntu and Windows CI matrix (Python 3.11, 3.12, 3.13) with branch coverage
```

## 2. Capabilities

| Capability | Current behavior | Key modules |
|---|---|---|
| Agent loop | Runs each request as a typed async event stream with stop reasons `end_turn`, `max_turns`, `token_budget`, `stop_blocked`, `hook_stop`, `error`, and `interrupted`. When you stop an answer, the transcript records it, so the model does not continue that answer unless you ask. | `runtime/loop.py`, `runtime/events.py` |
| Session log and crash recovery | Writes each session as an append-only event log (`.jsonl`): messages, compactions, checkpoints, cancelled turns, the start and end of subagents, background tasks and background Bash jobs, and usage. Loading a session after a crash cuts a torn last line, closes each tool call that never finished (it says whether you stopped it or the process ended, and for a tool that can change files, that the state on disk is unknown), rebuilds the `/rewind` list, and tells the model which background work was lost. | `context/session.py`, `permission/checkpoint.py` |
| Limits | Every tool call has a time limit: 120 s by default, and a tool can set its own of at most 3600 s. Default hard limits: 8 tool calls at once per agent, 4 subagents at once, 16 subagents per request, a depth of 3, 8 background subagents and 8 background Bash jobs. After the same call (same tool and arguments) fails 3 times in a row, penna refuses to run it again until a call that can change files succeeds. Each request has a token budget (`AGENT_MAX_QUERY_TOKENS`; 0 means automatic, never unlimited) that its subagents draw from. | `runtime/agent.py`, `runtime/executor.py`, `runtime/limits.py` |
| Thinking output | Separates `reasoning_content` or `<think>` blocks from final text. In the full screen a thinking run is one collapsed block (`✻ 思考 N 字`, a character count that updates while it streams) that Ctrl+O expands; with `--no-tui` or `-p` only that one-line count is printed. There is no switch to turn thinking display on or off. Thinking stays in the transcript and is not resent to the model. | `model/thinking.py`, `model/client.py` |
| Model client | Streams `/chat/completions` over `httpx` and parses the SSE stream itself. The `openai` SDK is no longer a dependency. Startup probes the backend endpoints concurrently, and `--help` and `--version` answer without loading the agent. | `model/client.py`, `cli/__init__.py` |
| Model failover | Every model call goes through the model pool: the lead, subagents, compaction, the permission classifier, memory selection, and prompt hooks. A connection error, timeout, 502, 503, or 504 switches to a backup node. When a stream breaks after the answer has started, penna discards the partial answer and sends the request again after a backoff (0.5 s, then 1 s, at most 2 times), on a backup node when there is one. When the model repeats itself in a loop, penna cuts the output and asks once more with a warning. A second loop in a row stops the request. | `model/pool.py`, `runtime/loop.py` |
| Model errors | When a model call fails, penna says in plain Chinese what happened and what to do, then gives the technical detail for IT. Passwords in URLs are masked. | `model/client.py` |
| Tools | With default settings, the `coding` profile registers tools for files, Bash with background jobs, web fetch, Playwright browser, AST symbols, skills, memory, tasks, subagents, worktree merges, and the Office tools below. `SymbolOutline` and `RepoMap` load on demand through `ToolSearch`. A deny rule without a scope, such as `"Bash"`, hides that tool from the model. | `tools/` |
| Office documents | `Read` reads `.xlsx`, `.docx`, `.pptx`, and `.pdf` files, and text in Big5 or UTF-16. `WriteSpreadsheet` creates Excel files and `WriteDocument` creates Word files. `UpdateSpreadsheet` writes changes into a copy of a workbook and leaves the source file unchanged. `AggregateCells` computes exact totals, filtered sums, and group subtotals without Bash. | `tools/documents.py`, `tools/spreadsheet.py`, `tools/spreadsheet_update.py`, `tools/spreadsheet_calc.py`, `tools/document_write.py` |
| Assistant profiles | `profile=office` replaces the coding prompt with one for accounting and admin staff and drops the task and worktree tools. It also sends the four Office tools on every turn, which `coding` loads on demand through `ToolSearch`. `coding` is the default. | `context/prompt.py`, `cli/app.py` |
| Permission governance | Combines allow, ask, and deny rules, a hard deny list, a read-only command whitelist, and six modes (`default`, `acceptEdits`, `plan`, `bypassPermissions`, `dontAsk`, `auto`). Edits to `.git`, `.env`, `AGENTS.md`, and `.agent/` (except `worktrees/` and `plans/`) ask in `default`, `acceptEdits`, and `auto` mode, and **Always allow** does not cover them. **Always allow** on an ordinary edit adds `Edit(./**)`, which covers only the workspace. | `permission/engine.py`, `model/classifier.py`, `context/settings.py` |
| Managed settings and audit log | IT places a managed settings file at a fixed path. It pins model and config keys, adds deny rules, disables permission modes, and can require a JSON Lines audit log of every tool call. If the file cannot be read, penna does not start. `penna admin check` validates the file before you deploy it. | `context/settings.py`, `runtime/audit.py`, `cli/admin.py` |
| Browser UI | `penna web` serves a page on `127.0.0.1` with a random token per launch. It runs the same agent, permission rules, and audit log as the terminal. Uploads and downloads also obey the permission rules. `penna web --shortcut` puts a desktop shortcut for a folder on Windows. | `cli/web.py`, `cli/web_page.py`, `cli/shortcut.py` |
| Context compaction | Runs three layers: clears old tool outputs at 64k tokens, summarizes conversation at 100k tokens, and retries once after forced compaction on overflow. | `context/compact.py`, `runtime/loop.py` |
| Token ledger and status line | Each agent keeps its own usage record, and a subagent's usage adds up into its lead's. Renders a live single-line status bar in TTY mode and omits ANSI control codes in pipes. | `runtime/usage.py`, `cli/render.py`, `cli/app.py` |
| Interactive CLI input | Uses a single stdin owner (`InputRouter`) with arrow-key choice menus, `/` command completion, `/menu`, and exact non-TTY fallback when stdin is piped. While a request runs, an input line stays open at the bottom: lines sent with Enter become steering input for the next turn, and a permission prompt or AskUser form that appears takes the terminal over (the typed draft is kept, and keys pressed in the first 0.5 s do not answer it). | `cli/input_layer.py`, `cli/steering.py`, `cli/commands.py` |
| Full-screen TUI | The default in a terminal (`--no-tui` or `AGENT_TUI=0` turns it off; `-p` and piped input never use it). A full-screen layout: a scrollable transcript (PgUp/PgDn, mouse wheel, Ctrl+Home/Ctrl+End to jump to the top or back to the bottom; a "new output" badge shows on the divider when output arrives while you are scrolled up), an activity line above the divider while a request runs (what penna is doing and for how long), a one-row status line (task, context level against the real compaction thresholds, tokens, last request time, and the permission-mode hint; a narrow terminal drops the hint, then the token details, then the last request time), and an input box fixed at the bottom. Each tool call is one card in the transcript that updates in place (running, done, error, interrupted), and Ctrl+O expands or collapses the latest card whose output was cut without moving the line at the top of the view. The model's thinking collapses to one line ("✻ 思考 N 字") that Ctrl+O also expands. Lines sent while a request runs become steering input; they wait in a preview above the input box and enter the transcript only when penna uses them (injected into the model, run as the next prompt, or run as a command), and Up on an empty input takes the newest one back without a trace. The permission prompt lists deny first, and Enter denies. Keys pressed in the first 0.5 s after a permission prompt opens are ignored. The transcript is printed back to the terminal on exit. Synchronized output (DEC 2026) is used when the terminal reports it (`PENNA_SYNC_OUTPUT=1`/`0` forces it on/off). In VS Code on Windows a flag counts as 2 cells (`PENNA_FLAG_WIDTH=2`/`4` sets it). | `cli/screen.py`, `cli/term.py` |
| Project context | Loads layered `.agent/AGENTS.md`, `AGENTS.md`, and `agent.md` files with `@import`, on-demand `SKILL.md` files, and `MEMORY.md` indices. | `context/project.py`, `tools/project.py` |
| Hooks | Supports six lifecycle events (`before_tool`, `after_tool`, `after_edit`, `on_stop`, `on_error`, `on_permission_denied`) through `settings.json` hooks of type `command`, `http`, or `prompt` (one model call), or Python callbacks. Every hook has a time limit. Exit code 2 or `{"decision": "block"}` blocks the action. | `runtime/hooks.py` |
| Tasks and worktrees | Stores file-locked dependency graphs in `.agent/tasks/`, runs one-shot subagents in the foreground or the background, and isolates `isolation=worktree` tasks in dedicated git branches. | `task/store.py`, `task/subagent.py`, `task/runner.py`, `task/worktree.py` |

[docs/penna-manual.zh-TW.md](docs/penna-manual.zh-TW.md) describes the managed settings file, the audit log, the profiles, the Office tools, and `penna web` in detail (in Traditional Chinese).

## 3. Quickstart

Run these commands to install dependencies, create your configuration file, and start penna in a target repository.

1. Sync the workspace with `uv` (or install in editable mode with `pip`):

```bash
uv sync --extra test
```

2. Create the user configuration file at `~/.penna/.env` (Windows: `%USERPROFILE%\.penna\.env`):

```bash
uv run penna --init
```

3. Open `~/.penna/.env`, set `OPENAI_BASE_URL` (for example `http://127.0.0.1:8080/v1`), and start the agent:

```bash
uv run penna --workdir D:\code\your-repo
```

4. In a terminal, penna opens the full-screen layout (scrollable transcript, input box fixed at the bottom). To print into the terminal's own scrollback instead, pass `--no-tui` or set `AGENT_TUI=0`:

```bash
uv run penna --no-tui --workdir D:\code\your-repo
```

5. To work in a browser instead of a terminal, run `penna web`. It opens a page on `127.0.0.1`:

```bash
uv run penna web --workdir D:\code\your-folder
```

Your model endpoint must support streaming OpenAI-compatible `/chat/completions` and function calling. Set `AGENT_CONTEXT_TOKENS` in `.env` to match your server `--context` limit. At startup, penna queries `/props` and warns if the values differ.

### Upgrading from 0.0.21 or earlier

Version 0.0.22 to 0.0.33 rebuilt the runtime. Check these items when you upgrade:

- **Hooks.** `settings.json` hooks accept only six events: `before_tool`, `after_tool`, `after_edit`, `on_stop`, `on_error`, and `on_permission_denied` (runs when a tool call is denied; its payload has `tool_name`, `tool_input` and `reason`; it only notifies). An `after_tool` hook can return `updatedOutput` to replace the output of an MCP tool; for a built-in tool it is ignored with one warning. Old names such as `PreToolUse`, `PostToolUse`, and `Stop` are not loaded, and penna shows an error at startup. Map them as follows: `PreToolUse` to `before_tool`; `PostToolUse` to `after_tool`, which runs after every executed call (failed ones included), or to `after_edit` when the hook only needs to run after a file edit; `PostToolUseFailure` to `on_error`; `Stop` and `SubagentStop` to `on_stop`, which runs when the lead or a subagent stops (the payload has `agent_name` and `depth`, so a hook can tell them apart). The other old events have no replacement. A hook script that reads `hook_event_name` from stdin now receives the new name, so update the script as well as the settings.
- **Hook types.** The `agent` hook type is removed. Use `command`, `http`, or `prompt`.
- **Team.** The team feature is removed: the `SpawnTeammate`, `SendMessage`, and `TeamStatus` tools, the `/team` command, `AGENT_TEAM`, `AGENT_TEAM_MAX_MEMBERS`, and the `teammate` model role. penna ignores `teammate` in `models.routing` and reports it as an error in `models.sampling`.
- **Token budget.** `AGENT_MAX_QUERY_TOKENS=0` now means automatic (the context window × 100, or 5 million when the window is unknown). It no longer means unlimited.
- **Python API.** `AgentContext` is now `Agent`, built with `Agent.create(...)`. `query()` takes the agent (`query(prompt, agent, can_use_tool=...)`) instead of `ctx=` and `session=`.
- **Behaviour.** With one model node, a broken stream is now sent again up to 2 times. The first repetition loop in a request is cut and the model answers again with a warning; only a second loop in a row stops the request.

## 4. CLI flags and slash commands

Flags: `--init`, `-p` / `--print`, `--output-format text|json|stream-json`, `--workdir`, `--mode`, `--base-url`, `--model`, `--api-key`, `--continue`, `--resume ID`, `--tui` / `--no-tui`, `--trust`, `--web`, `--port`, `--no-browser`, `--shortcut`, `--version`.

Subcommands:

| Subcommand | Effect |
|---|---|
| `penna setup` | Creates `~/.penna/.env` and exits. `--init` is an alias. |
| `penna config [list|get|set|reset] ...` | Runs `/config` without a model connection. |
| `penna skills [name|add <source>|remove <name>]` | Lists, installs, or removes skills. |
| `penna web [--port N] [--no-browser] [--shortcut]` | Runs penna in the browser on this computer. `--shortcut` creates a desktop shortcut on Windows. |
| `penna admin check [file]` | Validates a managed settings file without a model connection. It exits with code `1` when the file has a problem. |

Single-shot mode (`-p`) runs without interactive prompts and denies any tool call that requires confirmation. A folder that has no project command hooks, no project MCP servers and no model-endpoint override opens with no trust question. A folder that has any of them and is not yet trusted opens in restricted mode: penna skips those project items, prints one notice on stderr that says how to trust the folder, and chat and file work run as usual. Pass `--trust` (or set `AGENT_TRUST=1`) to load them in non-interactive mode. The trust list lives in `~/.penna/trust.json` (`PENNA_HOME` moves it). It exits with code `0` on `end_turn` and `1` otherwise.

Interactive mode registers its slash commands with the `@command` decorator in `src/penna/cli/commands.py`. Type `/help` for the full list; `test_commands.py::test_help_lists_every_handler` checks that it lists every handler.

When a managed settings file sets `allowManagedPermissionRulesOnly`, `/allow` and **Always allow** have no effect, and the confirmation prompt does not offer **Always allow**.

Permission modes (rule checks always run before the mode default):

| Mode | Behavior |
|---|---|
| `default` | Asks you to approve each mutating operation. |
| `acceptEdits` | Auto-approves file edits inside the workspace (except `.git`, `.agent/` other than worktrees and plans, `.env` and `AGENTS.md`) and asks for other mutations. |
| `plan` | Allows read-only tools and blocks all mutations. |
| `bypassPermissions` | Allows all tool calls except deny rules and the hard deny list. |
| `dontAsk` | Allows tool calls without prompting while still emitting `PermissionDecision` events. |
| `auto` | Routes prompts to an independent LLM classifier (`model/classifier.py`) and falls back to asking on timeout or `ASK`. Edits to protected files never go to the classifier. |

A managed settings file can disable any mode except `default` and `plan`. penna then treats a disabled mode as `default`.

### Python library

The same package works as a library. `query()` yields the same typed events that the CLI renders:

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

    async def can_use_tool(req):              # req: events.PermissionRequest
        return PermissionResult(allow=True)   # or PermissionResult(False, "reason")

    try:
        async for event in query("Fix the tests", agent, can_use_tool=can_use_tool):
            print(event.type, event.to_dict())
    finally:
        await agent.services.aclose()

asyncio.run(main())
```

An `Agent` has three parts. `agent.config` (`RunConfig`) is the frozen settings: permission mode, turn limit, token budget, and run limits; change it with `agent.reconfigure(...)`. `agent.services` (`RuntimeServices`) holds what the whole agent tree shares: permissions, hooks, the model pool, background work, checkpoints, and the audit log. `agent.scope` (`AgentScope`) holds what each agent owns: its working directory, model, tools, session, and usage. The manual lists the `use_project`, `use_tasks`, `enable_subagents`, `use_browser`, and `use_worktrees` helpers.

## 5. Documentation map

| Document | Purpose |
|---|---|
| [docs/penna-manual.zh-TW.md](docs/penna-manual.zh-TW.md) | Package manual covering installation, environment variables, permission rules, managed settings, the audit log, Office files, `penna web`, hooks, model failover, run limits, the session log and crash recovery, and the Python API. |
| [docs/penna-architecture-surgery-report-2026-12-05.md](docs/penna-architecture-surgery-report-2026-12-05.md) | Before-and-after measurements of the runtime rebuild in 0.0.22 to 0.0.33, with the command output (Traditional Chinese). |
| [verify-penna/README.md](verify-penna/README.md) | The code audit and post-deploy verification tool for `penna web`, and its known findings. |
| [CHANGELOG.md](CHANGELOG.md) | One entry per version, with the commit, the subsystems touched and the behaviour changes (Traditional Chinese). |
| [docs/penna-subsystems.zh-TW.md](docs/penna-subsystems.zh-TW.md) | Where the common agent subsystems (Engine, Tools, Skills, Plugins, Permissions, Hooks, Commands, MCP, Memory, Coordinator) live in penna, and which of them penna does not have (Traditional Chinese). |
| [docs/penna-request-walkthrough.html](docs/penna-request-walkthrough.html) | One real request traced through every subsystem, with diagrams that add one part at a time. The run comes from [docs/penna-request-walkthrough-demo.py](docs/penna-request-walkthrough-demo.py), where only the model is scripted (Traditional Chinese). |

## 6. Development and testing

Every commit that changes `src/penna/` bumps the version: run `python scripts/bump_version.py "what changed"`, which raises the version and adds an entry to [CHANGELOG.md](CHANGELOG.md). Run `git config core.hooksPath .githooks` once per clone, and a commit that forgets the bump is refused.

Run the tests from the repository root. All tests run offline without a live LLM server.

```bash
python scripts/verify.py          # while you change code: only the affected tests
python scripts/verify.py --full   # before you land: every test in parallel, then verify-penna
```

`scripts/verify.py` sets `PYTHONUTF8=1`. When you call pytest yourself on a Windows cp950 locale, set it first.

CI has two jobs in [.github/workflows/ci.yml](.github/workflows/ci.yml). The `gates` job (Ubuntu, Python 3.13) runs `mypy --strict` on `runtime`, `context`, and `model`, the layering and concurrency-bound tests, the deterministic eval and cassette replay, the SIGKILL crash-recovery test, the run-limit and breaker tests, and the failover tests. The `test-and-package` job runs the full suite with branch coverage, the scorecard, the wheel build, and a clean-venv smoke test (see section 7).

Python 3.11 is the oldest supported version, and some `asyncio` behaviour differs there. Before you land a change to asyncio code, also run the suite on 3.11 (`uv sync --python 3.11 --extra test`).

## 7. Packaging and distribution

One wheel provides both the CLI (`penna`) and the Python library (`from penna import query, Agent, Event`). All runtime dependencies are pure Python, so the build produces a single cross-platform `py3-none-any` wheel.

### Build from the repository root

```bash
uv build --out-dir dist
```

This command builds `dist/penna-<version>-py3-none-any.whl` and `dist/penna-<version>.tar.gz`. The wheel includes `penna/.env.example` and every `penna` subpackage, and excludes `.env`.

### Install from the wheel

```bash
uv tool install dist/penna-<version>-py3-none-any.whl
```

Optional extras:

```bash
pip install "penna[browser]" && playwright install chromium   # Browser tool
pip install "penna[test]"                                     # Test dependencies
```

`prompt_toolkit` is now a core dependency. The `interactive` extra still exists so that old install commands keep working.

### Verify in a clean virtual environment

```bash
uv venv smoke --python 3.12
uv pip install --python smoke/Scripts/python.exe dist/penna-<version>-py3-none-any.whl
smoke/Scripts/penna.exe --version
PENNA_HOME="$PWD/smoke_home" smoke/Scripts/penna.exe --init
```

GitHub Actions runs this test, build, and clean-venv smoke sequence automatically on Ubuntu and Windows across Python 3.11, 3.12, and 3.13 in [.github/workflows/ci.yml](.github/workflows/ci.yml).
