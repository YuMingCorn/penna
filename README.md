# penna

[繁體中文 README](README.zh-TW.md) | [Windows Setup, Distribution & IP/API Key Guide](docs/SETUP_AND_DISTRIBUTION.md) | [Docs Index](docs/README.md)

penna is a local agent that runs on OpenAI-compatible models, such as Qwen on Strata or a cloud API. It started as a coding agent for one developer. It also serves accounting and admin staff: it reads Excel, Word, PowerPoint, and PDF files and writes Excel and Word files, runs in a browser with `penna web`, and gives IT a managed settings file and an audit log.

The coding side has a typed async-generator agent loop, deferred tool loading (`ToolSearch`), an MCP client (stdio and Streamable HTTP), AST `SymbolOutline` and `RepoMap`, six permission modes with an LLM classifier, a folder trust gate, git-tree checkpoints (`/rewind`), three-layer context compaction, hooks, persistent memory, task dependency graphs, subagents, team mailboxes, git worktree isolation, a live status line, and a full-screen TUI.

- Package name: `penna` (also the Python import name)
- CLI commands: `penna` or `python -m penna`
- Branding: `penna` with a feather quill icon and a sky-blue accent (`#38bdf8`); design source in `docs/penna-ui/`
- Version: defined once in `src/penna/__init__.py`; `penna --version` prints it
- Runtime requirements: Python 3.11 or newer, plus `httpx`, `rich`, `python-dotenv`, `prompt_toolkit`, and `pypdf`
- Architecture: seven subpackages over a hand-written async generator. See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

```text
User -> cli/app.py, cli/screen.py, cli/web.py -> runtime/loop.query() -> model stream -> typed Event stream
                                                       |                                 |
                                                       +-> permissions, tools,           +-> cli/render.py (Rich + status line)
                                                           compaction, hooks, audit log  +-> cli/screen.py (default), cli/web.py (penna web)
```

## 1. Repository layout

`penna` has 7 subpackages with 58 modules and 18,259 lines, not counting `__init__.py` files. `tests/test_architecture_layers.py` enforces the import boundaries between them.

```text
src/penna/                  Installable Python package
├── __init__.py __main__.py Public library API (query, AgentContext, Event) and CLI entry
├── runtime/                Agent loop, typed events, hooks, usage ledger, audit log, post-edit checks
├── model/                  httpx SSE client (Strata, llama.cpp, Ollama, vLLM), ModelPool, sampling, thinking, classifier
├── context/                Config, layered and managed settings, prompt profiles, AGENTS.md, skills, memory, compaction, sessions
├── permission/             Six-mode rule engine, protected files, Bash policy, workspace trust gate, git-tree checkpoints
├── task/                   File-locked task graph, subagents, long-lived teammates, git worktree isolation
├── tools/                  Files, Bash, web, browser, AST symbols, Office documents, spreadsheets, Word output, tasks, MCP
└── cli/                    CLI, 33 slash commands, InputRouter, Rich renderer, full-screen TUI, penna web, admin check

tests/                      Offline test suite: unit, property, cassette, and AST layer tests

docs/                       Architecture (with Mermaid diagrams), status, statecharts, setup guide
scripts/eval_closeness.py   14-task multi-trial local-model parity benchmark (pass@1, pass^k, p50/p95)
scripts/test_scorecard.py   Unified coverage, unit pass-rate, and live eval quality scorecard
scripts/bench_startup.py    Startup time benchmark against a local stub server
.github/workflows/ci.yml    Ubuntu and Windows CI matrix (Python 3.11, 3.12, 3.13) with branch coverage
```

Regenerate the module and line counts with this command:

```bash
python -c "from pathlib import Path; fs=[f for d in ['runtime','model','context','permission','task','tools','cli'] for f in Path('src', 'penna', d).glob('*.py') if f.name != '__init__.py']; print(len(fs), sum(len(f.read_text(encoding='utf-8').splitlines()) for f in fs))"
```

## 2. Capabilities

| Capability | Current behavior | Key modules |
|---|---|---|
| Agent loop | Runs each request as a typed async event stream with stop reasons `end_turn`, `max_turns`, `token_budget`, `blocked`, `hook_stop`, `error`, and `interrupted`. When you stop an answer, the transcript records it, so the model does not continue that answer unless you ask. | `runtime/loop.py`, `runtime/events.py` |
| Thinking output | Separates `reasoning_content` or `<think>` blocks from final text. Toggle display with `/thinking`. Thinking stays in the transcript and is not resent to the model. | `model/thinking.py`, `model/client.py` |
| Model client | Streams `/chat/completions` over `httpx` and parses the SSE stream itself. The `openai` SDK is no longer a dependency. Startup probes the backend endpoints concurrently, and `--help` and `--version` answer without loading the agent. | `model/client.py`, `cli/__init__.py` |
| Model errors | When a model call fails, penna says in plain Chinese what happened and what to do, then gives the technical detail for IT. Passwords in URLs are masked. | `model/client.py` |
| Tools | With default settings, the `coding` profile registers 25 tools: files, Bash with background jobs, web fetch, Playwright browser, AST symbols, skills, memory, tasks, subagents, worktree merges, and the Office tools below. `SymbolOutline` and `RepoMap` load on demand through `ToolSearch`. The terminal REPL adds 3 team tools. A deny rule without a scope, such as `"Bash"`, hides that tool from the model. | `tools/` |
| Office documents | `Read` reads `.xlsx`, `.docx`, `.pptx`, and `.pdf` files, and text in Big5 or UTF-16. `WriteSpreadsheet` creates Excel files and `WriteDocument` creates Word files. `UpdateSpreadsheet` writes changes into a copy of a workbook and leaves the source file unchanged. `AggregateCells` computes exact totals, filtered sums, and group subtotals without Bash. | `tools/documents.py`, `tools/spreadsheet.py`, `tools/spreadsheet_update.py`, `tools/spreadsheet_calc.py`, `tools/document_write.py` |
| Assistant profiles | `profile=office` replaces the coding prompt with one for accounting and admin staff and drops the task and worktree tools (20 tools instead of 25). `coding` is the default. | `context/prompt.py`, `cli/app.py` |
| Permission governance | Combines allow, ask, and deny rules, a hard deny list, a read-only command whitelist, and six modes (`default`, `acceptEdits`, `plan`, `bypassPermissions`, `dontAsk`, `auto`). Edits to `.git`, `.env`, `AGENTS.md`, and `.agent/` (except `worktrees/` and `plans/`) ask in `default`, `acceptEdits`, and `auto` mode, and **Always allow** does not cover them. **Always allow** on an ordinary edit adds `Edit(./**)`, which covers only the workspace. | `permission/engine.py`, `model/classifier.py`, `context/settings.py` |
| Managed settings and audit log | IT places a managed settings file at a fixed path. It pins model and config keys, adds deny rules, disables permission modes, and can require a JSON Lines audit log of every tool call. If the file cannot be read, penna does not start. `penna admin check` validates the file before you deploy it. | `context/settings.py`, `runtime/audit.py`, `cli/admin.py` |
| Browser UI | `penna web` serves a page on `127.0.0.1` with a random token per launch. It runs the same agent, permission rules, and audit log as the terminal. Uploads and downloads also obey the permission rules. `penna web --shortcut` puts a desktop shortcut for a folder on Windows. | `cli/web.py`, `cli/web_page.py`, `cli/shortcut.py` |
| Context compaction | Runs three layers: clears old tool outputs at 64k tokens, summarizes conversation at 100k tokens, and retries once after forced compaction on overflow. | `context/compact.py`, `runtime/loop.py` |
| Token ledger and status line | Shares one usage ledger across lead, subagents, and teammates. Renders a live single-line status bar in TTY mode and omits ANSI control codes in pipes. | `runtime/usage.py`, `cli/render.py`, `cli/app.py` |
| Interactive CLI input | Uses a single stdin owner (`InputRouter`) with arrow-key choice menus, `/` command completion, `/menu`, and exact non-TTY fallback when stdin is piped. While a request runs, an input line stays open at the bottom: lines sent with Enter become steering input for the next turn, and a permission prompt or AskUser form that appears takes the terminal over (the typed draft is kept, and keys pressed in the first 0.5 s do not answer it). | `cli/input_layer.py`, `cli/steering.py`, `cli/commands.py` |
| Full-screen TUI | The default in a terminal (`--no-tui` or `AGENT_TUI=0` turns it off; `-p` and piped input never use it). A full-screen layout: a scrollable transcript (PgUp/PgDn, mouse wheel), a status line, and an input box fixed at the bottom. Lines sent while a request runs become steering input. Keys pressed in the first 0.5 s after a permission prompt opens are ignored. The transcript is printed back to the terminal on exit. | `cli/screen.py` |
| Project context | Loads layered `.agent/AGENTS.md`, `AGENTS.md`, and `agent.md` files with `@import`, on-demand `SKILL.md` files, and `MEMORY.md` indices. | `context/project.py`, `tools/project.py` |
| Hooks | Supports 27 lifecycle events via `settings.json` shell commands or Python callbacks. Exit code 2 or `{"decision": "block"}` blocks the action. | `runtime/hooks.py` |
| Tasks, teams, and worktrees | Stores file-locked dependency graphs in `.agent/tasks/`, supports one-shot subagents and long-lived teammates with mailboxes, and isolates `isolation=worktree` tasks in dedicated git branches. | `task/store.py`, `task/subagent.py`, `task/team.py`, `task/worktree.py` |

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

## 4. CLI flags and slash commands

Flags: `--init`, `-p` / `--print`, `--output-format text|json|stream-json`, `--workdir`, `--mode`, `--base-url`, `--model`, `--api-key`, `--continue`, `--resume ID`, `--no-thinking`, `--tui` / `--no-tui`, `--trust`, `--web`, `--port`, `--no-browser`, `--shortcut`, `--version`.

Subcommands:

| Subcommand | Effect |
|---|---|
| `penna setup` | Creates `~/.penna/.env` and exits. `--init` is an alias. |
| `penna config [list|get|set|reset] ...` | Runs `/config` without a model connection. |
| `penna skills [name|add <source>|remove <name>]` | Lists, installs, or removes skills. |
| `penna web [--port N] [--no-browser] [--shortcut]` | Runs penna in the browser on this computer. `--shortcut` creates a desktop shortcut on Windows. |
| `penna admin check [file]` | Validates a managed settings file without a model connection. It exits with code `1` when the file has a problem. |

Single-shot mode (`-p`) runs without interactive prompts and denies any tool call that requires confirmation. A folder that has no project command hooks, no project MCP servers and no model-endpoint override opens with no trust question. A folder that has any of them and is not yet trusted opens in restricted mode: penna skips those project items, prints one notice on stderr that says how to trust the folder, and chat and file work run as usual. Pass `--trust` (or set `AGENT_TRUST=1`) to load them in non-interactive mode. The trust list lives in `~/.penna/trust.json` (`PENNA_HOME` moves it). It exits with code `0` on `end_turn` and `1` otherwise.

Interactive mode registers 33 slash commands with the `@command` decorator in `src/penna/cli/commands.py`. `test_commands.py::test_help_lists_every_handler` checks that `/help` lists every handler.

| Group | Commands |
|---|---|
| General | `/help`, `/menu`, `/exit` (`/quit`, `/q`) |
| Plan and build | `/plan [request]`, `/init [notes]`, `/build [instruction]`, `/diff [stat]`, `/tasks` |
| Status | `/usage` (`/tokens`, `/cost`), `/status`, `/context`, `/session` |
| Conversation and rollback | `/sessions` (`/ls-sessions`), `/new`, `/resume [id]`, `/clear`, `/compact [instruction]`, `/rewind [id]` |
| Permissions and trust | `/mode [mode]`, `/permissions` (`/perm`, `/rules`), `/allow <rule>`, `/deny <rule>`, `/tools`, `/trust [add|remove]` |
| Configuration | `/model [name]`, `/settings [list|get|set|reset]` (`/config`), `/mcp [status|reconnect]`, `/skills [name|add|remove]`, `/thinking`, `/language [lang]`, `/hooks`, `/team`, `/worktrees` |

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

## 5. Documentation map

See [docs/README.md](docs/README.md) for the full documentation index and maintenance rules.

| Document | Purpose |
|---|---|
| [docs/penna-manual.zh-TW.md](docs/penna-manual.zh-TW.md) | Package manual covering installation, environment variables, permission rules, managed settings, the audit log, Office files, `penna web`, hooks, and Python API. |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Layer overview, import dependency graph, `query()` sequence, disk state, and module responsibilities. |
| [docs/status.md](docs/status.md) | Authoritative reference of implemented behavior, test baseline, and known limits. |
| [docs/statechart.md](docs/statechart.md) | State diagrams for the loop, permissions, compaction, teammates, and tasks. |
| [docs/SETUP_AND_DISTRIBUTION.md](docs/SETUP_AND_DISTRIBUTION.md) | Windows install, packaging, model address and API key setup, and the desktop shortcut. |
| [docs/design.md](docs/design.md) | Historical design intent and milestone plan. |
| [GLOSSARY.md](GLOSSARY.md) | Glossary of project terms. |

## 6. Development and testing

Every commit that changes `src/penna/` bumps the version: run `python scripts/bump_version.py "what changed"`, which raises the version and adds an entry to [CHANGELOG.md](CHANGELOG.md). Run `git config core.hooksPath .githooks` once per clone, and a commit that forgets the bump is refused.

Run the full automated test suite from the repository root:

```bash
python -m pytest -q
```

All tests run offline without a live LLM server. On Windows with a cp950 locale, set `PYTHONUTF8=1` first.

On 2026-12-03 the suite had 80 test files and gave `1496 passed, 2 skipped` in 65 seconds on Python 3.14 (Windows). One test skips when Playwright is not installed. The other skips when the account cannot create symbolic links.

## 7. Packaging and distribution

One wheel provides both the CLI (`penna`) and the Python library (`from penna import query, AgentContext, Event`). All runtime dependencies are pure Python, so the build produces a single cross-platform `py3-none-any` wheel.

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
