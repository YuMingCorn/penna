<p align="center"><img src="assets/penna-icon.svg" width="128" alt="penna quill icon"></p>
<h1 align="center">penna</h1>
<p align="center">Local terminal agent harness for OpenAI-compatible, Anthropic, Gemini, and OpenAI Codex models.</p>
<p align="center">
  <a href="docs/quick-start.md">Quick Start</a> ·
  <a href="docs/python-sdk.md">Python SDK</a> ·
  <a href="docs/ARCHITECTURE.md">Architecture</a> ·
  <a href="docs/development.md">Development</a> ·
  <a href="README.zh-TW.md">繁體中文</a>
</p>

## What it is

`penna` runs a local coding and data-analysis agent in your terminal, over Unix pipes (`-p`), in ACP-compatible editors (`penna acp`), or embedded in Python (`query()`). It connects to local OpenAI-compatible servers (vLLM, SGLang, Ollama, llama.cpp, LM Studio) and native Anthropic, Gemini, and OpenAI Codex APIs.

Install `penna` on your own machine against your own endpoints. Do not run it as a shared multi-user service.

## Install

### Standalone executable (no Python, uv, or git required)

```powershell
# Windows (PowerShell)
irm https://raw.githubusercontent.com/YuMingCorn/penna/master/install.ps1 | iex
```

```cmd
:: Windows (Command Prompt / CMD)
curl -fsSL https://raw.githubusercontent.com/YuMingCorn/penna/master/install.cmd -o "%TEMP%\penna-install.cmd" && call "%TEMP%\penna-install.cmd" && del "%TEMP%\penna-install.cmd"
```

```bash
# Linux (x64) / macOS (Apple Silicon)
curl -fsSL https://raw.githubusercontent.com/YuMingCorn/penna/master/install.sh | sh
```

After the installer finishes, run `penna` directly in the same terminal (or any newly opened terminal).

### From source (Python 3.11+)

```bash
uv tool install git+https://github.com/YuMingCorn/penna.git
# or with pip
pip install "git+https://github.com/YuMingCorn/penna.git"
```

Prebuilt archives and `SHA256SUMS.txt` are also published on [GitHub Releases](https://github.com/YuMingCorn/penna/releases/latest).

## How to use

### 1. Interactive terminal (TUI)

```bash
cd your-project
penna
```

A fresh install starts with an empty model pool. Run `/model` to add an endpoint (or run `penna setup` beforehand), or pass flags directly:

```bash
penna --base-url http://127.0.0.1:11434/v1 --model qwen3-coder:30b --api-key ollama
```

Common slash commands inside the TUI: `/model`, `/settings`, `/mode`, `/rewind`, `/agents`, `/plugins`, `/memory`, `/mcp`, `/jobs`, `/trace`, `/diff`, `/context`, `/trust`, `/help`. Modal panels use a uniform 6-key D-pad **Slot-Action List** (`↑`/`↓`/`←`/`→`/`Enter`/`Esc`) with inline row actions and cancel-default confirmations (ADR 0012).

### 2. Headless / CI pipes (`-p`)

```bash
penna -p "Summarize the failing tests" --output-format text
penna -p "Extract API routes" --output-format json --output-schema schema.json
penna -p "Inspect build logs" --output-format stream-json
```

### 3. Execution traces & replay

Enable lossless tracing with `--trace` (or `PENNA_TRACE=1`), then inspect, diagnose cache invalidations, replay, or export:

```bash
penna trace inspect <run-dir> [--json] [--html report.html]
penna trace cache <run-dir>
penna trace diff <run-a> <run-b>
penna trace replay <run-dir> [--strict] [--export-pytest test_case.py]
penna trace export <run-dir> -o out.jsonl --format sft|atif
```

### 4. Editor integration (ACP) & Python SDK

- **ACP stdio server:** `penna acp` (JSON-RPC 2.0 over `stdio` for ACP-compatible editors).
- **Python SDK:** `from penna import Agent, PermissionResult, query` — see [docs/python-sdk.md](docs/python-sdk.md).

## CLI reference

### Flags

| Flag | Purpose |
|---|---|
| `--workdir <dir>` | Target workspace directory (default: current directory). |
| `--base-url <url>` | Model API base URL for this run. |
| `--model <id>` | Model identifier for this run. |
| `--api-key <key>` | API key for this run (persistent keys live in `~/.penna/.env`). |
| `--effort <level>` | Reasoning effort level (`low`, `medium`, `high`, provider-dependent). |
| `--mode <mode>` | Permission mode: `default`, `acceptEdits`, `plan`, `auto`, `dontAsk`, `bypassPermissions` (`bypass`). |
| `-p`, `--print [prompt]` | Non-interactive single-shot mode (exits `0` on `end_turn`, `1` otherwise). |
| `--output-format <fmt>` | Output format for `-p`: `text`, `json`, or `stream-json`. |
| `--output-schema <file>` | JSON Schema file constraining `-p` final output. |
| `--continue` / `--resume <id>` | Resume the latest or a specific saved session in `--workdir`. |
| `--tui` / `--no-tui` | Force full-screen TUI or inline terminal output. |
| `--trust` | Trust project hooks, MCP servers, and rules in non-interactive runs. |
| `--allow-memory-write` | Allow memory writes in `-p` mode. |
| `--trace` | Record lossless execution trace for this run. |
| `--init` / `--version` | Alias for `penna setup` / print version. |

### Subcommands

| Subcommand | Purpose |
|---|---|
| `penna setup` | Initialize `~/.penna/settings.json` and `~/.penna/.env`. |
| `penna config [list\|get\|set\|reset]` | Read or edit layered settings (`user`, `project`, `local`). |
| `penna plugin [list\|add\|install\|remove\|enable\|disable\|trust\|untrust\|marketplace]` | Manage plugin packs and marketplaces. |
| `penna skills [name\|add\|remove]` | List, inspect, install, or remove skills. |
| `penna trace [inspect\|cache\|diff\|replay\|export]` | Inspect, diagnose, replay, and export recorded execution traces. |
| `penna acp` | Start the Agent Client Protocol (`stdio`) server. |

## Repository layout

```text
src/penna/
├── __init__.py          Public Python SDK exports (Agent, Event, PermissionResult, query)
├── cli/                 CLI flags, slash commands, fullscreen TUI, Rich renderer, ACP server
├── config/              Layered settings schema, permission modes/rules, and tunable defaults
├── context/             Session WAL, prompt assembly, compaction, memory, skills, plugins
├── model/               OpenAI/Anthropic/Gemini/Codex clients, pricing, ModelPool, structured outputs
├── permission/          Six-mode rule engine, Bash lexical policy, trust gate, git checkpoints
├── runtime/             Agent container, core turn loop, streaming executor, LoopGuard, subagents
├── sandbox/             OS sandboxing backends (Job Object, bubblewrap, seatbelt, Docker, WSL) and proxy
├── task/                Task DAG store, background runner, git worktree isolation
├── tools/               Files, documents, Bash, Monitor, WebFetch/WebSearch, Browser, AST, MCP
├── trace/               Lossless execution trace recorder, diagnostics, redaction, SFT/ATIF export
└── utils/               File locks, secret redaction, path safety, shell helpers, typed events

docs/                    Quick start, Python SDK, architecture, development guide
tests/                   Unit, property, zero-mock E2E, and real-PTY terminal suites
benchmarks/              Public dataset runners for local model evaluation
packaging/               PyInstaller spec and standalone installer builder
install.ps1 / install.cmd / install.sh  Single-command binary installers
```

## Docs

- [Quick Start](docs/quick-start.md) — installation, model setup, permission modes, tracing
- [Python SDK](docs/python-sdk.md) — embedding `Agent`, `query()`, events, and permission callbacks
- [Architecture](docs/ARCHITECTURE.md) — package boundaries, turn flow, invariants
- [Development](docs/development.md) — running tests, `mypy`, benchmarks, and packaging
- [Benchmarks](benchmarks/README.md) ([繁體中文](benchmarks/README.zh-TW.md)) — reproducible AA Public, Agentic Workspace, and Harbor evaluations, baseline reuse, and offline regrading
- [Glossary](GLOSSARY.md) — domain terms used across code and docs

## License

MIT
