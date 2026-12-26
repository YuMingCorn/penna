# Quick Start

[繁體中文](quick-start.zh-TW.md)

This guide covers installing `penna`, connecting your first model endpoint, launching the TUI or local Web Studio, and running offline trace analysis.

> **Single-user design:** Install penna on your own machine and point it at your own model server. Do not run penna as a shared multi-user service.

---

## 1. Install

penna requires **Python 3.11+** when installed from source. Prebuilt standalone executables require no Python runtime.

### One-line install (prebuilt executable, no Python required)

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

### From source (`uv` or `pip`)

```bash
uv tool install git+https://github.com/YuMingCorn/penna.git
# or from a local clone
uv tool install .
pip install -e .
```

Optional extras:

```bash
# Optional Playwright browser automation tool
pip install "penna[browser] @ git+https://github.com/YuMingCorn/penna.git" && playwright install chromium
```

### Prebuilt binaries & Windows installer

Download directly from [GitHub Releases](https://github.com/YuMingCorn/penna/releases/latest):

| Platform | Archive |
|---|---|
| Windows x64 | `penna-windows-x64.zip` (`penna.exe`) |
| Linux x64 | `penna-linux-x64.tar.gz` (`penna`) |
| macOS Apple Silicon | `penna-macos-arm64.tar.gz` (`penna`) |

Note that standalone executables omit the optional Playwright `Browser` tool.

---

## 2. Connect a model and start

Open a project directory and launch penna:

```bash
cd your-project
penna
```

A fresh install starts with an empty model pool so nothing connects until you configure an endpoint.

### Option A: Interactive setup (`/model`)

All interactive panels use six-key D-pad navigation (`↑`/`↓`/`←`/`→`, `Enter`, `Esc`) with inline action strips and no single-letter hotkeys:

1. Type `/model` to open the **Models** tab in `/settings`.
2. Navigate to the bottom `[+ 新增模型…]` Creation Slot and press `Enter` to add a **Model Node** (pick a provider template or enter your own OpenAI-compatible, Anthropic, Gemini, or OpenAI Codex endpoint).
3. Use a node's inline `[探測]` action or the top toolbar `[全部探測]` button to run a 5-second `GET /models` health probe.
4. Assign a role route (`lead`, `subagent`, `classifier`, `compact`) or `tier1`/`tier2` tiers.

API keys are stored only in `~/.penna/.env` and never written to `settings.json`.

### Option B: CLI setup wizard or launch flags

Initialize `~/.penna/settings.json` and `~/.penna/.env` non-interactively:

```bash
penna setup --base-url http://127.0.0.1:11434/v1 --model qwen3-coder:30b --api-key ollama
```

Or pass connection flags directly for a single run:

```bash
penna --base-url http://127.0.0.1:11434/v1 --model qwen3-coder:30b --api-key ollama
```

> Your model server must support streaming `/chat/completions` with function calling, or implement a supported native Anthropic, Gemini, or OpenAI Codex API.

---

## 3. Everyday CLI usage

### Interactive slash commands

Type `/help` inside a session to list every slash command. Common zero-argument commands open interactive pickers or panels:

- `/model`: manage model nodes and role routes.
- `/settings`: edit `Config`, `Models`, and `Constants` across `user` and `project` scopes.
- `/mode`: switch permission modes.
- `/attach <path> [prompt]`: attach an image or file to the next message (drag-and-drop and `Ctrl+V` or `Alt+V` clipboard paste also work in the fullscreen composer).
- `/rewind`: branch conversation history, restore workspace files from a checkpoint, or both.
- `/jobs`: open the History Inspector for running and recent background activity.
- `/agents`: list named agent definitions.
- `/plugins`, `/memory`, `/mcp`, `/trace`, `/diff`, `/context`, `/trust`.

### Local Web Studio (`penna web`)

Launch the local browser interface bound to loopback (`127.0.0.1:8765` by default):

```bash
penna web
penna web --workdir /path/to/repo --port 8765 --no-browser
```

The Web Studio shares the same `~/.penna/` state, model pool, memory store, and approval queue as the TUI. Drag-and-drop, clipboard paste, and image preview work directly in the browser composer.

### Single-shot & Unix pipe mode (`-p`)

Run penna headlessly in scripts or CI:

```bash
penna -p "Summarize the failing tests" --output-format text
penna -p "Extract API routes" --output-format json --output-schema schema.json
penna -p "Inspect build logs" --output-format stream-json
```

Single-shot mode denies interactive prompts and exits `0` on `end_turn` or `1` otherwise. Untrusted project hooks, MCP servers, and rules are skipped unless you pass `--trust` or set `AGENT_TRUST=1`.

### CLI flags & subcommands

Common flags: `--workdir`, `--ssh`, `--mode`, `--base-url`, `--model`, `--effort`, `--api-key`, `--output-format`, `--output-schema`, `--continue`, `--resume <id>`, `--tui`, `--no-tui`, `--trust`, `--allow-memory-write`, `--trace`, `--version`.

| Subcommand | Purpose |
|---|---|
| `penna setup` | Initialize `~/.penna/settings.json` and `~/.penna/.env` (alias: `--init`). |
| `penna config [list\|get\|set\|reset]` | Read or write layered settings (`user`, `project`, `local`). |
| `penna plugin [list\|add\|install\|remove\|enable\|disable\|trust\|untrust\|marketplace]` | Manage plugin packs and marketplaces (alias: `plugins`). |
| `penna skills [name\|add\|remove]` | List, inspect, install, or remove skills. |
| `penna trace [inspect\|cache\|diff\|replay\|export]` | Inspect, attribute KV-cache hits, diff, deterministically replay, or export execution traces (redacted by default; pass `--no-redact` to disable). |
| `penna web [--host] [--port] [--workdir] [--no-browser]` | Start the local loopback Web Studio UI (`127.0.0.1:8765` by default). |
| `penna acp` | Start the Agent Client Protocol (`stdio`) server. |

---

## 4. Permission modes

Explicit allow/deny/ask rules always run before the mode default:

| Mode | Behavior |
|---|---|
| `default` | Prompts before every mutating tool call. |
| `acceptEdits` | Auto-approves ordinary workspace edits (excluding `.git`, `.penna/`, `~/.penna/`, `.env`, `AGENTS.md`); prompts for shell and other mutations. |
| `plan` | Read-only mode. Hides mutating tools from the model and blocks all workspace changes. |
| `auto` | Auto-approves read-only calls and non-sensitive workspace edits (backed by checkpoints/git); routes `Bash`, network, MCP, and external calls to the fail-closed `PermissionClassifier`. |
| `dontAsk` | Denies any call that would prompt; read-only and rule-approved calls still run. |
| `bypassPermissions` | Allows ordinary calls without prompting (`--mode bypass`). Hard deny rules, protected control-path guards, opaque shell wrappers, and worktree merges still require confirmation. |

---

## 5. Opt-in execution tracing

Execution trace recording is **off by default** (`trace_enabled = false`), while lightweight session WAL persistence remains on for `/resume`, `/rewind`, and crash recovery.

Enable full lossless tracing when debugging or collecting trajectories:

```bash
penna --trace
# or
PENNA_TRACE=1 penna
```

You can also toggle tracing mid-session with `/trace`, then inspect, analyze, replay, or export recorded runs (secret redaction is enabled by default):

```bash
penna trace inspect ~/.penna/projects/<workdir>/traces/<run-id> --html report.html
penna trace cache ~/.penna/projects/<workdir>/traces/<run-id>
penna trace replay ~/.penna/projects/<workdir>/traces/<run-id> --strict
penna trace export ~/.penna/projects/<workdir>/traces/<run-id> -o out.jsonl --format sft
penna trace export ~/.penna/projects/<workdir>/traces/<run-id> -o out.ndjson --format atif
```

---

## 6. Next steps

Read the feature guides under `docs/guides/` for full reference and setup details:

- [Commands, shortcuts, and tools](guides/commands-and-tools.md)
- [Hooks and OS sandboxing](guides/hooks-and-sandbox.md)
- [Skills and plugin packs](guides/skills-and-plugins.md)
- [Memory, subagents, and worktrees](guides/memory-and-subagents.md)
- [Editor integration with ACP](guides/editor-acp.md)
