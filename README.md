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

`penna` runs in your terminal, in a local browser UI (`penna web`), over Unix pipes (`-p`), as an Agent Client Protocol server (`penna acp`), or inside Python via `query()`. Connect it to local OpenAI-compatible servers (vLLM, SGLang, Ollama, llama.cpp, LM Studio) or native Anthropic, Gemini, and OpenAI Codex endpoints. Install it on your own machine against your own model endpoints, and do not expose it as a shared multi-user service.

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

Common slash commands inside the TUI include `/model`, `/settings`, `/mode`, `/attach`, `/artifact`, `/rewind`, `/agents`, `/plugins`, `/memory`, `/mcp`, `/jobs`, `/trace`, `/diff`, `/context`, `/trust`, and `/help`. Both the TUI and Web UI share the Sunset dark palette and support file drag-and-drop, clipboard image paste, and multimodal attachments. The TUI renders assistant output through a newline-gated streaming Markdown buffer with syntax highlighting, and writes raw output in `-p` and non-TTY modes. Modal panels use a 6-key directional **Slot-Action List** (`↑`, `↓`, `←`, `→`, `Enter`, `Esc`) with inline row actions and cancel-default confirmations.

### Local Web Studio (`penna web`)

Start the loopback-only browser interface to work across multiple local projects and sessions over the same `~/.penna/` state and approval queue:

```bash
penna web
penna web --workdir /path/to/repo --port 8765 --no-browser
```

`penna web` binds strictly to `127.0.0.1` (or `localhost` and `::1`), serves the prebuilt React frontend from `src/penna/web/static/`, and requires no Node.js runtime. It degrades gracefully to a zero-project state when launched from a home or root directory, wires approved plugin hooks and MCP servers into sessions, and includes a WAL-backed FIFO Turn Queue with mid-turn Steering and crash-recovery banner, versioned Session Artifacts with CSP-sandboxed preview, Rewind timeline, hub-and-spoke Background Subagents and Session Tasks panels and APIs, streaming GFM rendering, read-only tool group folding, a Trust Downgrade banner, >2 MB read-only file protection, `MemoryPanel` search/filter, slash commands, and live skills hot-reload.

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

- Start the JSON-RPC 2.0 `stdio` editor server with `penna acp`, supporting `session/set_mode` and validated base64 `image` prompts.
- Embed the agent in Python with `from penna import Agent, PermissionResult, query`. See [docs/python-sdk.md](docs/python-sdk.md).

## Feature overview

| Area | Summary | Guide |
|---|---|---|
| Slash commands and tools | 46 slash commands, TUI streaming Markdown, shortcuts, `!cmd` escape, `/attach`, `/artifact`, eager built-in tools (`LspQuery` with warm post-edit diagnostics, `WebSearch`), and MCP-only `ToolSearch`. | [Commands and tools](docs/guides/commands-and-tools.md) |
| Lifecycle hooks & sandbox | 13 hook events, 4 handler types, fail-closed Shell AST policy, `bwrap` `AF_UNIX` network bridge, Windows `mxc` backend, and domain-allowlist proxy. | [Hooks and sandbox](docs/guides/hooks-and-sandbox.md) |
| Skills & plugin packs | Ranked skill discovery, `SKILL.md` frontmatter, marketplaces, trust-gated hooks and MCP. | [Skills and plugins](docs/guides/skills-and-plugins.md) |
| Memory, inbox & subagents | Repo-scoped memory with SHA-256 manifest and Memory WAL, Event-Sourced Session Inbox with Steering, hub-and-spoke subagents (`idle` cold wake, `send`/`ask_lead`, Join Barriers), task DAG, and Git worktree isolation. | [Memory and subagents](docs/guides/memory-and-subagents.md) |
| KV-cache & scheduling | Frozen system prefix, `EndpointScheduler` (`P0`-`P3` prefix-affinity & turn leases), and Cache-Safe Fork compaction for single-slot local servers. | [Architecture](docs/ARCHITECTURE.md) |
| Editor ACP server | JSON-RPC 2.0 `stdio` server, permission option mapping, client config. | [Editor ACP](docs/guides/editor-acp.md) |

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
| `penna plugin [list\|add\|install\|update\|remove\|enable\|disable\|trust\|untrust\|marketplace]` | Manage plugin packs and marketplaces (alias `plugins`; `update` alias `upgrade`). |
| `penna skills [name\|add\|remove]` | List, inspect, install, or remove skills. |
| `penna trace [inspect\|cache\|diff\|replay\|export]` | Inspect, diagnose cache misses, diff, replay, and export recorded traces. |
| `penna gc [--dry-run] [--older-than <days>] [--yes]` | Preview or prune expired session bundles and stale temporary artifacts. |
| `penna update [--check] [--version <tag>] [--force] [--yes]` | Self-update standalone or source installations from GitHub Releases with SHA-256 verification (alias `upgrade`). |
| `penna web [--host] [--port] [--workdir] [--no-browser]` | Start the local loopback Web Studio UI (`127.0.0.1:8765` by default). |
| `penna acp` | Run the Agent Client Protocol `stdio` server. |

## MCP servers

Configure MCP servers under the `mcpServers` key in one of these files.

- `~/.penna/settings.json` (user scope)
- `.penna/settings.json` (project scope)
- `.penna/settings.local.json` (local scope)
- `.penna/mcp.json` (project only). It accepts `{"mcpServers": {...}}` or a bare map of server objects.

Plugin packs can also bundle a `.mcp.json` file. Those servers stay disabled until you run `/plugins trust <prefix>`.

### Transport examples

Use `command` and `args` for a `stdio` server. The `env` and `cwd` fields are optional.

```json
{
  "mcpServers": {
    "docs": {
      "command": "npx",
      "args": ["-y", "@example/mcp-docs"],
      "env": {
        "DOCS_MODE": "local"
      },
      "cwd": "."
    }
  }
}
```

Use `url` for a Streamable HTTP server. The `headers` and `trust` fields are optional.

```json
{
  "mcpServers": {
    "api": {
      "url": "https://example.com/mcp",
      "headers": {
        "Authorization": "Bearer YOUR_TOKEN"
      },
      "trust": true
    }
  }
}
```

### Trust, permissions, and management

Project MCP servers stay skipped until you trust the workspace with `/trust` in the TUI or `--trust` in `-p` mode. Registered tools load as deferred tools named `mcp__<server>__<tool>`. Tools are not read-only by default, so `default` mode prompts before running them and `plan` mode denies them. Penna honors a server's `readOnlyHint` annotation only when you set `"trust": true` on that server.

Use `/mcp` to inspect server status, `/mcp reload` to reconnect all servers, or `/mcp reconnect <server>` to reconnect one server.

For remote servers that use OAuth 2.1, the CLI reads and refreshes pre-populated tokens from `~/.penna/mcp_oauth_tokens.json`. Interactive browser OAuth login is not wired in the CLI.

## SSH remote targets

Run `penna` against a remote POSIX workspace over a single OpenSSH pipe.

```bash
# SCP-style
penna --ssh user@host:/path/to/repo
penna --ssh user@host:~/repo

# URI-style
penna --ssh ssh://user@host:2222/path/to/repo

# Omit the path from --ssh and pass --workdir
penna --ssh user@host --workdir /path/to/repo
```

You need OpenSSH `ssh` on your local `PATH` and `python3` (standard library only) on the remote host. Local `ssh` uses your `~/.ssh/config`, `ProxyJump` settings, and keys. You do not need to install `penna` on the remote host.

The TUI, model endpoints, API keys, permission engine, and session WAL stay local. Workspace tools run through an inline Python worker over a single SSH `stdio` pipe.

### v1 limitations

- Remote project `.penna/settings.json`, hooks, MCP servers, memory writes, checkpoints (`/rewind`), worktrees, and background shell jobs are disabled.
- Remote `Bash` runs without a remote OS sandbox. Local permission prompts remain enforced.

## Repository layout

```text
src/penna/
├── __init__.py          Public Python SDK exports (Agent, Event, PermissionResult, query)
├── cli/                 CLI flags, slash commands, fullscreen TUI, Rich renderer, ACP server
├── config/              Layered settings schema, permission rules, and tunable defaults
├── context/             Session WAL, Event-Sourced Session Inbox, prompt assembly, Cache-Safe Fork compaction, memory WAL, skills, plugins
├── model/               OpenAI, Anthropic, Gemini, and Codex clients, ModelPool, EndpointScheduler, dialect negotiation, structured outputs
├── permission/          Six-mode deterministic rule engine, fail-closed Shell AST policy, trust gate, git checkpoints
├── runtime/             Agent container, turn loop, streaming executor, LoopGuard, hub-and-spoke subagents
├── sandbox/             OS sandboxing (mxc, Job Object, bwrap with AF_UNIX proxy, seatbelt, Docker, WSL) and proxy
├── task/                Task DAG store, background runner, git worktree isolation
├── tools/               Files, notebooks, documents, Bash, Monitor, WebFetch, WebSearch, Browser, AST, live LSP, MCP, SSH remote
├── trace/               Lossless execution trace recorder, diagnostics, redaction, SFT and ATIF export
├── utils/               File locks, attachments, secret redaction, path safety, shell helpers, typed events
└── web/                 Loopback Starlette and Uvicorn ASGI server, WebSocket hub, ApprovalBroker, bundled static SPA

web/                     TypeScript, React, and Vite frontend source (builds into src/penna/web/static/)
docs/                    Quick start, Python SDK, architecture, development guide, and feature guides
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
| [Commands and tools](docs/guides/commands-and-tools.md) | All 46 slash commands, TUI shortcuts, and eager built-in, MCP deferred, and optional tools. |
| [Hooks and sandbox](docs/guides/hooks-and-sandbox.md) | 13 lifecycle hook events, handler types, OS sandboxing backends, and allowlist proxy. |
| [Skills and plugins](docs/guides/skills-and-plugins.md) | Ranked skill sources, `SKILL.md` frontmatter, plugin packs, marketplaces, and trust gates. |
| [Memory and subagents](docs/guides/memory-and-subagents.md) | Scoped memory store, extraction, named agents, task DAG, worktrees, and `/jobs`. |
| [Editor ACP](docs/guides/editor-acp.md) | Running `penna acp` over JSON-RPC 2.0 `stdio` with editor configuration. |
| [Python SDK](docs/python-sdk.md) | Embedding `Agent`, `query()`, event streams, and permission callbacks. |
| [Architecture](docs/ARCHITECTURE.md) | Twelve subpackage boundaries, turn data flow, and runtime invariants. |
| [Development](docs/development.md) | Running tests, `mypy`, verification gates, and packaging. |
| [Benchmarks](benchmarks/README.md) | Six evaluation tracks, peer CLI runners (`opencode`, `codex`, `claude-code`, `mini-swe-agent`, `aider`), Harbor resource headroom, multi-trial `pass@k`/`pass^k`, and `MeteringProxy`. |
| [Glossary](GLOSSARY.md) | Canonical domain terms used across code and documentation. |
| [Changelog](CHANGELOG.md) | Release history and version notes. |
| [Contributing](CONTRIBUTING.md) | Contribution workflow, verification gates, and pull request checklist. |
| [Security](SECURITY.md) | Threat model and vulnerability reporting guidance. |

## License

MIT
