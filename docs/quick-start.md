# Quick start

[繁體中文](quick-start.zh-TW.md)

This guide shows how to install `penna`, connect your first model endpoint, launch the terminal UI or local Web Studio, and run offline trace analysis.

Install `penna` on your own machine and connect it to your own model server. Do not run `penna` as a shared multi-user service.

## Install penna

Source installations require Python 3.11 or newer. Prebuilt standalone executables require no Python runtime.

### Install a prebuilt executable

Run the command for your operating system to install the standalone binary:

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

When the installer exits, run `penna --version` to verify the installation. The command prints the installed version number.

### Install from source

Install from source with `uv` or `pip`:

```bash
uv tool install git+https://github.com/YuMingCorn/penna.git
# Or install from a local clone
uv tool install .
pip install -e .
```

If you need the optional Playwright `Browser` tool, install the `browser` extra and Chromium:

```bash
pip install "penna[browser] @ git+https://github.com/YuMingCorn/penna.git" && playwright install chromium
```

### Download prebuilt binaries

Download release archives directly from [GitHub Releases](https://github.com/YuMingCorn/penna/releases/latest).

| Platform | Archive |
|---|---|
| Windows x64 | `penna-windows-x64.zip` (`penna.exe`) |
| Linux x64 | `penna-linux-x64.tar.gz` (`penna`) |
| macOS Apple Silicon | `penna-macos-arm64.tar.gz` (`penna`) |

Standalone executables omit the optional Playwright `Browser` tool.

## Connect a model and start

Open a project directory and start `penna`:

```bash
cd your-project
penna
```

A fresh installation starts with an empty model pool. Nothing connects to a remote endpoint until you configure one.

Your model server must support streaming `/chat/completions` with function calling, or implement a supported native Anthropic, Gemini, or OpenAI Codex API.

### Configure a model interactively with `/model`

Interactive panels use six-key directional navigation (`Up`, `Down`, `Left`, `Right`, `Enter`, and `Esc`) with inline row actions and no single-letter hotkeys.

1. Run `/model` to open the **Models** tab in **Settings**.
2. Move to the bottom **[+ 新增模型…]** creation slot and press `Enter` to add a **Model Node**. Pick a provider template or enter an OpenAI-compatible, Anthropic, Gemini, or OpenAI Codex endpoint.
3. Select the node's inline **[探測]** action or the toolbar **[全部探測]** button to run a 5-second `GET /models` health probe. The panel shows the measured latency or failure reason.
4. Assign a role route (`lead`, `subagent`, `classifier`, or `compact`) or a model tier (`tier1` or `tier2`).

Penna stores API keys in `~/.penna/.env` and never writes them to `settings.json`.

### Configure a model from the command line

Initialize `~/.penna/settings.json` and `~/.penna/.env` without opening the TUI:

```bash
penna setup --base-url http://127.0.0.1:11434/v1 --model qwen3-coder:30b --api-key ollama
```

To test a model for one session without saving it, pass connection flags directly:

```bash
penna --base-url http://127.0.0.1:11434/v1 --model qwen3-coder:30b --api-key ollama
```

## Everyday CLI usage

### Interactive slash commands

Run `/help` inside a session to list every registered slash command. Common zero-argument commands open interactive pickers or panels:

- `/model` manages model nodes and role routes.
- `/settings` edits `Config`, `Models`, and `Constants` across `user` and `project` scopes.
- `/mode` switches the active permission mode.
- `/attach <path> [prompt]` attaches an image or file to the next message. You can also drop files onto the fullscreen composer or press `Ctrl+V` or `Alt+V` to paste from the clipboard.
- `/rewind` branches conversation history, restores workspace files from a checkpoint, or performs both.
- `/jobs` opens the **History Inspector** for running and recent background activity.
- `/agents` lists named agent definitions.
- `/plugins`, `/memory`, `/mcp`, `/trace`, `/diff`, `/context`, and `/trust` manage extensions, memory, diagnostics, and workspace trust.

### Local Web Studio (`penna web`)

Start the loopback browser interface on `127.0.0.1:8765`:

```bash
penna web
penna web --workdir /path/to/repo --port 8765 --no-browser
```

Web Studio shares `~/.penna/` state, the model pool, the memory store, and the approval queue with the TUI. Drag-and-drop, clipboard paste, and image previews work in the browser composer.

### Single-shot and Unix pipe mode (`-p`)

Run a single prompt non-interactively in scripts or automation:

```bash
penna -p "Summarize the failing tests" --output-format text
penna -p "Extract API routes" --output-format json --output-schema schema.json
penna -p "Inspect build logs" --output-format stream-json
```

Single-shot mode denies calls that require interactive approval. It exits `0` on `end_turn` and `1` otherwise. Project hooks, MCP servers, and project rules stay skipped in untrusted workspaces unless you pass `--trust` or set `AGENT_TRUST=1`.

### Common flags and subcommands

Common flags are `--workdir`, `--ssh`, `--mode`, `--base-url`, `--model`, `--effort`, `--api-key`, `--output-format`, `--output-schema`, `--continue`, `--resume <id>`, `--tui`, `--no-tui`, `--trust`, `--allow-memory-write`, `--trace`, and `--version`.

| Subcommand | Purpose |
|---|---|
| `penna setup` | Initializes `~/.penna/settings.json` and `~/.penna/.env` (alias `--init`). |
| `penna config [list\|get\|set\|reset]` | Reads or writes layered settings (`user`, `project`, and `local`). |
| `penna plugin [list\|add\|install\|remove\|enable\|disable\|trust\|untrust\|marketplace]` | Manages plugin packs and marketplaces (alias `plugins`). |
| `penna skills [name\|add\|remove]` | Lists, inspects, installs, or removes skills. |
| `penna trace [inspect\|cache\|diff\|replay\|export]` | Inspects, attributes KV-cache misses, diffs, replays, or exports traces. Secret redaction is on by default, and `--no-redact` disables it. |
| `penna web [--host] [--port] [--workdir] [--no-browser]` | Starts the loopback Web Studio UI (`127.0.0.1:8765` by default). |
| `penna acp` | Starts the Agent Client Protocol `stdio` server. |

## Permission modes

Explicit `allow`, `deny`, and `ask` rules always evaluate before the mode default.

| Mode | Behavior |
|---|---|
| `default` | Prompts before every state-mutating tool call. |
| `acceptEdits` | Auto-approves ordinary workspace edits except `.git`, `.penna/`, `~/.penna/`, `.env`, and `AGENTS.md`. Prompts for shell commands and other mutations. |
| `plan` | Enforces read-only access. Hides mutating tools from the model and blocks all workspace changes. |
| `auto` | Auto-approves read-only calls, non-sensitive in-workspace file writes, and in-workspace hard-sandboxed `Bash` calls (excluding protected paths, config dirs, secret env vars, and `unsandboxed=true`). Prompts for everything else. |
| `dontAsk` | Denies any call that would prompt. Read-only and rule-approved calls still run. |
| `bypassPermissions` | Allows ordinary calls without prompting (alias `--mode bypass`). Hard deny rules, protected control paths, opaque shell wrappers, and worktree merges still require confirmation. |

## Opt-in execution tracing

Execution trace recording is off by default (`trace_enabled = false`). Session WAL persistence stays on for `/resume`, `/rewind`, and crash recovery.

Enable lossless tracing when debugging or collecting trajectories:

```bash
penna --trace
# Or set the environment variable
PENNA_TRACE=1 penna
```

You can toggle tracing mid-session with `/trace`. Inspect, analyze, replay, or export recorded runs with `penna trace` (secret redaction is on by default):

```bash
penna trace inspect ~/.penna/projects/<workdir>/traces/<run-id> --html report.html
penna trace cache ~/.penna/projects/<workdir>/traces/<run-id>
penna trace replay ~/.penna/projects/<workdir>/traces/<run-id> --strict
penna trace export ~/.penna/projects/<workdir>/traces/<run-id> -o out.jsonl --format sft
penna trace export ~/.penna/projects/<workdir>/traces/<run-id> -o out.ndjson --format atif
```

## Next steps

Read the feature guides under `docs/guides/` for full command references and configuration details:

- [Commands, shortcuts, and tools](guides/commands-and-tools.md)
- [Hooks and OS sandboxing](guides/hooks-and-sandbox.md)
- [Skills and plugin packs](guides/skills-and-plugins.md)
- [Memory, subagents, and worktrees](guides/memory-and-subagents.md)
- [Editor integration with ACP](guides/editor-acp.md)
