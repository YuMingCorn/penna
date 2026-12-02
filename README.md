# GIGA_Harness

[繁體中文 README](README.zh-TW.md) | [Windows Setup, Distribution & IP/API Key Guide](docs/SETUP_AND_DISTRIBUTION.md) | [Docs Index](docs/README.md)

GIGA_Harness is a local coding agent that runs on OpenAI-compatible models such as Qwen on Strata or cloud APIs. It provides a typed async-generator agent loop, 24 built-in tools, deferred tool loading (`ToolSearch`), a JSON-RPC 2.0 MCP stdio client, AST symbol outline and `RepoMap`, six permission modes with a self-model classifier, a project-local folder trust gate, git-tree checkpointing (`/rewind`), three-layer context compaction, hooks, persistent memory, task dependency graphs, subagents, team mailboxes, git worktree isolation, a live status line, an interactive CLI input layer, and a four-layer terminal React renderer.

- Package name: `giga` (`agent_harness` Python import package)
- CLI commands: `giga`, `giga-harness`, `giga harness`, or `python -m agent_harness`
- Branding: `GIGA_Harness` with a blue `G` logo (`#3b82f6`)
- Version: `0.8.0` (`agent_harness/__init__.py`)
- Runtime requirements: Python 3.11 or newer, plus `openai`, `httpx`, `rich`, and `python-dotenv`
- Architecture: six-domain design (UI, Tools, Tasks, State, Memory, Hooks) over a hand-written async generator (see [ADR 0001](docs/adr/0001-async-generator-core-without-langgraph.md) and [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md))

```text
User -> cli.py / input_layer.py -> loop.query() -> model stream -> typed Event stream
                                        |                                |
                                        +-> permissions, tools,          +-> render.py (Rich + status line)
                                            compaction, hooks, session   +-> screen.py (--tui full screen)
```

## 1. Repository layout

`agent_harness` is organized into 8 concept-aligned domain subpackages (45 modules, 12,819 lines) with AST-enforced layer boundaries (`agent_harness/tests/test_architecture_layers.py`):

```text
agent_harness/              Installable Python package (giga v0.8.0)
├── __init__.py __main__.py Public library API (query, AgentContext, Event) and CLI entry
├── runtime/                Agent loop (loop.py), 28 typed events, hooks, shared usage ledger
├── model/                  Multi-backend client (Strata/llama.cpp/Ollama/vLLM), ModelPool, thinking, classifier
├── context/                Config, layered settings, KV-cache prompt, AGENTS/Skill/Memory, sliding compaction, sessions
├── permission/             Six-mode rule engine, workspace trust gate, non-invasive git-tree checkpointing (/rewind)
├── task/                   File-locked task graph, subagents, long-lived teammates, git worktree isolation
├── tools/                  24+ tools, deferred ToolSearch, 3-pass fuzzy Edit + diagnostics, AST symbols, Playwright, MCP (stdio + HTTP/SSE)
├── cli/                    CLI app, 31 slash commands (/model, /mcp, /diff, /plan, /build, /rewind), InputRouter, Rich renderer
├── tui/                    4-layer terminal React renderer (library)
├── tests/                  536+ offline unit, property, cassette, and AST layer tests
└── demos/                  Step-by-step live model verification guides

docs/                       Architecture (with Mermaid diagrams), status, statecharts, ADRs
scripts/eval_closeness.py   14-task multi-trial local-model parity benchmark (pass@1, pass^k, p50/p95)
scripts/test_scorecard.py   Unified coverage, unit pass-rate, and live eval quality scorecard
.github/workflows/ci.yml    Ubuntu and Windows CI matrix (Python 3.11, 3.12, 3.13) with branch coverage
```

Regenerate the file and line counts with this command:

```bash
python -c "import glob; from pathlib import Path; [print(g, len(glob.glob(p)), sum(len(Path(f).read_text(encoding='utf-8').splitlines()) for f in glob.glob(p))) for g, p in [('core','agent_harness/*.py'),('tools','agent_harness/tools/*.py'),('tui','agent_harness/tui/*.py')]]"
```

## 2. Capabilities

| Capability | Current behavior | Key modules |
|---|---|---|
| Agent loop | Runs each request as a typed async event stream with stop reasons `end_turn`, `max_turns`, `token_budget`, `blocked`, `hook_stop`, `error`, and `interrupted`. | `loop.py`, `events.py` |
| Thinking output | Separates `reasoning_content` or `<think>` blocks from final text. Toggle display with `/thinking`. Thinking stays in the transcript and is not resent to the model. | `thinking.py`, `model.py` |
| Tools | Provides 21 tools covering files, Bash with background jobs, web fetch, Playwright browser, skills, memory, tasks, subagents, team messaging, and worktree merges. | `tools/` |
| Permission governance | Combines allow, ask, and deny rules, a hard deny list, a read-only command whitelist, and six modes (`default`, `acceptEdits`, `plan`, `bypassPermissions`, `dontAsk`, `auto`). | `permissions.py`, `classifier.py`, `settings.py` |
| Context compaction | Runs three layers: clears old tool outputs at 64k tokens, summarizes conversation at 100k tokens, and retries once after forced compaction on overflow. | `compact.py`, `loop.py` |
| Token ledger and status line | Shares one usage ledger across lead, subagents, and teammates. Renders a live single-line status bar in TTY mode and omits ANSI control codes in pipes. | `usage.py`, `render.py`, `cli.py` |
| Interactive CLI input | Uses a single stdin owner (`InputRouter`) with arrow-key choice menus, `/` command completion, `/menu`, and exact non-TTY fallback when `prompt_toolkit` is absent or stdin is piped. | `input_layer.py`, `commands.py` |
| Full-screen TUI | `--tui` or `AGENT_TUI=1` opens a full-screen layout: a scrollable transcript (PgUp/PgDn, mouse wheel), a status line, and an input box fixed at the bottom. Lines sent while a request runs become steering input. Keys pressed in the first 0.5 s after a permission prompt opens are ignored. The transcript is printed back to the terminal on exit. | `cli/screen.py` |
| Terminal React renderer | Implements a pure-Python four-layer TUI engine: cell rasterizer, flexbox layout, React reconciler with hooks and subtree blit caching, and host components. | `tui/` |
| Project context | Loads layered `AGENTS.md`, `agent.md`, and `CLAUDE.md` files with `@import`, on-demand `SKILL.md` files, and `MEMORY.md` indices. | `context.py`, `tools/project.py` |
| Hooks | Supports 10 lifecycle events via `settings.json` shell commands or Python callbacks. Exit code 2 or `{"decision": "block"}` blocks the action. | `hooks.py` |
| Tasks, teams, and worktrees | Stores file-locked dependency graphs in `.agent/tasks/`, supports one-shot subagents and long-lived teammates with mailboxes, and isolates `isolation=worktree` tasks in dedicated git branches. | `tasks.py`, `subagent.py`, `team.py`, `worktree.py` |

## 3. Quickstart

Run these commands to install dependencies, create your configuration file, and start GIGA_Harness in a target repository.

1. Sync the workspace with `uv` (or install in editable mode with `pip`):

```bash
uv sync --package giga --extra test
```

2. Create the user configuration file at `~/.giga/.env` (Windows: `%USERPROFILE%\.giga\.env`):

```bash
uv run giga --init
```

3. Open `~/.giga/.env`, set `OPENAI_BASE_URL` (for example `http://127.0.0.1:8080/v1`), and start the agent:

```bash
uv run giga --workdir D:\code\your-repo
```

4. To use the full-screen layout (scrollable transcript, input box fixed at the bottom), pass `--tui`:

```bash
uv run giga --tui --workdir D:\code\your-repo
```

Your model endpoint must support streaming OpenAI-compatible `/chat/completions` and function calling. Set `AGENT_CONTEXT_TOKENS` in `.env` to match your server `--context` limit. At startup, GIGA_Harness queries `/props` and warns if the values differ.

## 4. CLI flags and slash commands

Flags: `--init`, `-p` / `--print`, `--workdir`, `--mode`, `--base-url`, `--model`, `--api-key`, `--continue`, `--resume ID`, `--no-thinking`, `--tui`, `--trust`, `--version`.

Single-shot mode (`-p`) runs without interactive prompts and denies any tool call that requires confirmation. Pass `--trust` (or set `AGENT_TRUST=1`) when targeting an untrusted folder in non-interactive mode. It exits with code `0` on `end_turn` and `1` otherwise.

Interactive mode registers 29 slash commands in `agent_harness/commands.py` (`test_commands.py::test_help_lists_every_handler` enforces parity between `COMMANDS` and `HANDLERS`):

| Group | Commands |
|---|---|
| General | `/help`, `/menu`, `/exit` |
| Plan and build | `/plan [request]`, `/build [instruction]`, `/tasks` |
| Status | `/usage` (`/tokens`, `/cost`), `/status`, `/context`, `/session` |
| Conversation and rollback | `/sessions`, `/new`, `/resume [id]`, `/clear`, `/compact [instruction]`, `/rewind [id]` |
| Permissions and trust | `/mode [mode]`, `/permissions` (`/perm`, `/rules`), `/allow <rule>`, `/deny <rule>`, `/tools`, `/trust [add|remove]` |
| Configuration | `/model [name]`, `/settings [ip|api-key|model] [value]` (`/config`), `/thinking`, `/language [lang]`, `/hooks`, `/team`, `/worktrees` |

Permission modes (rule checks always run before the mode default):

| Mode | Behavior |
|---|---|
| `default` | Asks you to approve each mutating operation. |
| `acceptEdits` | Auto-approves file edits inside the workspace and asks for other mutations. |
| `plan` | Allows read-only tools and blocks all mutations. |
| `bypassPermissions` | Allows all tool calls except deny rules and the hard deny list. |
| `dontAsk` | Allows tool calls without prompting while still emitting `PermissionDecision` events. |
| `auto` | Routes prompts to an independent LLM classifier (`classifier.py`) and falls back to asking on timeout or `ASK`. |

## 5. Documentation map

See [docs/README.md](docs/README.md) for the full documentation index and maintenance rules.

| Document | Purpose |
|---|---|
| [agent_harness/README.md](agent_harness/README.md) | Package manual covering installation, environment variables, permission rules, hooks, and Python API. |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Layer overview, import dependency graph, `query()` sequence, disk state, and module responsibilities. |
| [docs/status.md](docs/status.md) | Authoritative reference of implemented behavior, test baseline, and known limits. |
| [docs/statechart.md](docs/statechart.md) | State diagrams for the loop, permissions, compaction, teammates, and tasks. |
| [docs/design.md](docs/design.md) | Historical design intent and milestone plan. |
| [docs/adr/](docs/adr/) | Architecture decision records (ADR 0001, ADR 0002, ADR 0003). |
| [CONTEXT.md](CONTEXT.md) | Canonical glossary of domain terms. |
| [agent_harness/demos/](agent_harness/demos/) | Live-model demonstration guides for each milestone. |

## 6. Development and testing

Run the full automated test suite from the repository root:

```bash
python -m pytest agent_harness/tests -q
```

All tests run offline without a live LLM server. The suite executes 389 tests (`388 passed, 1 skipped` when Playwright Chromium is absent), including 9 Hypothesis property-based suites (1,350+ generated edge-case trials), 4 real-provider SSE cassette replay tests, and a real stdio MCP subprocess test. Live 8-task evaluation via `scripts/eval_closeness.py` scored `8 / 8` (`1.00` coding Closeness vs Claude Code baseline).

## 7. Packaging and distribution

One wheel provides both the CLI (`giga` and `giga-harness`) and the Python library (`from agent_harness import query, AgentContext, Event`). All runtime dependencies are pure Python, so the build produces a single cross-platform `py3-none-any` wheel.

### Build from the repository root

```bash
uv build --package giga --out-dir dist
```

This command builds `dist/giga-0.8.0-py3-none-any.whl` and `dist/giga-0.8.0.tar.gz`. The wheel includes `agent_harness/.env.example`, `agent_harness/tools/`, and `agent_harness/tui/`, and excludes `.env`.

### Install from the wheel

```bash
uv tool install dist/giga-0.8.0-py3-none-any.whl
```

Optional extras:

```bash
pip install "giga[interactive]"                              # Arrow-key menus via prompt_toolkit
pip install "giga[browser]" && playwright install chromium   # Browser tool
pip install "giga[test]"                                     # Test dependencies
```

### Verify in a clean virtual environment

```bash
uv venv smoke --python 3.12
uv pip install --python smoke/Scripts/python.exe dist/giga-0.8.0-py3-none-any.whl
smoke/Scripts/giga.exe --version
smoke/Scripts/giga-harness.exe --version
GIGA_HOME="$PWD/smoke_home" smoke/Scripts/giga.exe --init
```

GitHub Actions runs this test, build, and clean-venv smoke sequence automatically on Ubuntu and Windows across Python 3.11, 3.12, and 3.13 in [.github/workflows/ci.yml](.github/workflows/ci.yml).
