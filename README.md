<p align="center"><img src="assets/penna-icon.svg" width="128" alt="penna quill icon"></p>
<h1 align="center">penna</h1>
<p align="center">Local terminal coding and data-analysis agent for OpenAI-compatible servers and native Anthropic, Gemini, and OpenAI Codex APIs.</p>
<p align="center">
  <a href="docs/quick-start.md">Quick start</a> ·
  <a href="docs/python-sdk.md">Python SDK</a> ·
  <a href="docs/ARCHITECTURE.md">Architecture</a> ·
  <a href="docs/development.md">Development</a> ·
  <a href="benchmarks/README.md">Benchmarks</a> ·
  <a href="README.zh-TW.md">繁體中文</a>
</p>

`penna` runs in your terminal, over Unix pipes (`-p`), as an Agent Client Protocol server (`penna acp`), or inside Python via `query()`. Connect it to local OpenAI-compatible servers (vLLM, SGLang, Ollama, llama.cpp, LM Studio) or native Anthropic, Gemini, and OpenAI Codex endpoints. Install it on your own machine against your own model endpoints, and do not expose it as a shared multi-user service.

## Install

### Standalone executable

These single-command installers require no Python, `uv`, or `git`.

```powershell
# Windows (PowerShell)
irm https://raw.githubusercontent.com/YuMingCorn/penna/master/install.ps1 | iex
```

```cmd
:: Windows (Command Prompt)
curl -fsSL https://raw.githubusercontent.com/YuMingCorn/penna/master/install.cmd -o "%TEMP%\penna-install.cmd" && call "%TEMP%\penna-install.cmd" && del "%TEMP%\penna-install.cmd"
```

```bash
# Linux (x64) and macOS (Apple Silicon)
curl -fsSL https://raw.githubusercontent.com/YuMingCorn/penna/master/install.sh | sh
```

When the installer exits, run `penna --version` in the same terminal or a new one. Prebuilt archives and `SHA256SUMS.txt` are published on [GitHub Releases](https://github.com/YuMingCorn/penna/releases/latest).

### From source

Source installs require Python 3.11 or newer.

```bash
uv tool install git+https://github.com/YuMingCorn/penna.git
# or with pip
pip install "git+https://github.com/YuMingCorn/penna.git"
```

## Quick start

Initialize `~/.penna/settings.json` and `~/.penna/.env`, or pass your model endpoint directly on the first run.

```bash
penna --base-url http://127.0.0.1:11434/v1 --model qwen3-coder:30b --api-key ollama
```

A fresh install starts with an empty model pool. Inside the interactive terminal, run `/model` to save an endpoint permanently, or run `penna setup` before starting.

Common slash commands inside the TUI include `/model`, `/settings`, `/mode`, `/rewind`, `/agents`, `/plugins`, `/memory`, `/mcp`, `/jobs`, `/trace`, `/diff`, `/context`, `/trust`, and `/help`. Modal panels use a 6-key directional **Slot-Action List** (`↑`, `↓`, `←`, `→`, `Enter`, `Esc`) with inline row actions and cancel-default confirmations.

### Headless pipes

Run a single prompt non-interactively with `-p`. The command exits `0` on `end_turn` and `1` otherwise.

```bash
penna -p "Summarize the failing tests" --output-format text
penna -p "Extract API routes" --output-format json --output-schema schema.json
penna -p "Inspect build logs" --output-format stream-json
```

### Execution traces and replay

Pass `--trace` (or set `PENNA_TRACE=1`) to write a lossless execution trace. Use the `trace` subcommand offline to inspect runs, diagnose KV-cache invalidations, compare two runs, replay tool calls, or export training data.

```bash
penna trace inspect <run-dir> [--json] [--html report.html]
penna trace cache <run-dir>
penna trace diff <run-a> <run-b>
penna trace replay <run-dir> [--strict] [--export-pytest test_case.py]
penna trace export <run-dir> -o out.jsonl --format sft|atif
```

### Editor integration and Python SDK

- Start the JSON-RPC 2.0 `stdio` editor server with `penna acp`.
- Embed the agent in Python with `from penna import Agent, PermissionResult, query`. See [docs/python-sdk.md](docs/python-sdk.md).

## Commands and flags

### Flags

| Flag | Default | Behavior |
|---|---|---|
| `--workdir <dir>` | Current directory | Set the target workspace directory. |
| `--ssh <target>` | Unset | Connect to a remote SSH POSIX workspace (`[user@]host[:/path]` or `ssh://[user@]host[:port][/path]`). |
| `--base-url <url>` | Saved pool | Override the model API base URL for this run. |
| `--model <id>` | Saved pool | Override the model identifier for this run. |
| `--api-key <key>` | `~/.penna/.env` | Override the API key for this run. |
| `--effort <level>` | Provider default | Set reasoning effort (`low`, `medium`, or `high`, provider-dependent). |
| `--mode <mode>` | `default` | Set permission mode (`default`, `acceptEdits`, `plan`, `auto`, `dontAsk`, `bypassPermissions`, or alias `bypass`). |
| `-p`, `--print [prompt]` | Interactive | Run one prompt non-interactively and exit (`0` on `end_turn`, `1` otherwise). |
| `--output-format <fmt>` | `text` | Choose `-p` output format (`text`, `json`, or `stream-json`). |
| `--output-schema <file>` | Unset | Constrain `-p` final output to a JSON Schema file. |
| `--continue`, `--resume <id>` | New session | Resume the latest session or a specific session ID in `--workdir`. |
| `--tui`, `--no-tui` | `--tui` | Force fullscreen TUI or inline terminal output (also `AGENT_TUI=0`). |
| `--trust` | Off | Trust project hooks, MCP servers, and rules in non-interactive runs. |
| `--allow-memory-write` | Off | Allow memory writes in `-p` mode (read-only by default). |
| `--trace` | Off | Record a lossless execution trace under the user traces directory. |
| `--init`, `--version` | None | Alias for `penna setup`, or print the package version. |

### Subcommands

| Subcommand | Behavior |
|---|---|
| `penna setup` | Create `~/.penna/settings.json` and `~/.penna/.env`. |
| `penna config [list\|get\|set\|reset]` | Read or edit layered settings (`user`, `project`, `local`). |
| `penna plugin [list\|add\|install\|remove\|enable\|disable\|trust\|untrust\|marketplace]` | Manage plugin packs and marketplaces (alias `plugins`). |
| `penna skills [name\|add\|remove]` | List, inspect, install, or remove skills. |
| `penna trace [inspect\|cache\|diff\|replay\|export]` | Inspect, diagnose cache misses, diff, replay, and export recorded traces. |
| `penna acp` | Run the Agent Client Protocol `stdio` server. |

## Repository layout

```text
src/penna/
├── __init__.py          Public Python SDK exports (Agent, Event, PermissionResult, query)
├── cli/                 CLI flags, slash commands, fullscreen TUI, Rich renderer, ACP server
├── config/              Layered settings schema, permission rules, and tunable defaults
├── context/             Session WAL, prompt assembly, compaction, memory, skills, plugins
├── model/               OpenAI, Anthropic, Gemini, and Codex clients, pricing, ModelPool, structured outputs
├── permission/          Six-mode rule engine, Bash lexical policy, trust gate, git checkpoints
├── runtime/             Agent container, turn loop, streaming executor, LoopGuard, subagents
├── sandbox/             OS sandboxing (Job Object, bubblewrap, seatbelt, Docker, WSL) and proxy
├── task/                Task DAG store, background runner, git worktree isolation
├── tools/               Files, documents, Bash, Monitor, WebFetch, WebSearch, Browser, AST, MCP
├── trace/               Lossless execution trace recorder, diagnostics, redaction, SFT and ATIF export
└── utils/               File locks, secret redaction, path safety, shell helpers, typed events

docs/                    Quick start, Python SDK, architecture, development guide
tests/                   Unit, property, zero-mock E2E, and real-PTY terminal suites
benchmarks/              Reproducible public benchmark suite for local model endpoints
packaging/               PyInstaller spec and standalone installer build scripts
install.ps1              Windows PowerShell binary installer
install.cmd              Windows Command Prompt binary installer
install.sh               Linux and macOS shell binary installer
```

## Documentation

| Guide | Contents |
|---|---|
| [Quick start](docs/quick-start.md) | Installation, model setup, permission modes, and tracing. |
| [Python SDK](docs/python-sdk.md) | Embedding `Agent`, `query()`, event streams, and permission callbacks. |
| [Architecture](docs/ARCHITECTURE.md) | Eleven subpackage boundaries, turn data flow, and runtime invariants. |
| [Development](docs/development.md) | Running tests, `mypy`, verification gates, and packaging. |
| [Benchmarks](benchmarks/README.md) | One-time model config, AA Public, Agentic Workspace, and Harbor runs, baseline reuse, and offline regrading. |
| [Glossary](GLOSSARY.md) | Canonical domain terms used across code and documentation. |

## License

MIT
