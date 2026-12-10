<p align="center"><img src="assets/penna-icon.svg" width="128" alt="penna quill icon"></p>
<h1 align="center">penna</h1>
<p align="center">A local agent for OpenAI-compatible models. It writes code, reads and writes Office files, and runs in a full-screen terminal. Each person runs it on their own computer against their own model server.</p>
<p align="center"><a href="README.zh-TW.md">繁體中文 README</a> · <a href="CHANGELOG.md">Changelog</a></p>

## 1. Concept

penna is an agent that runs on any OpenAI-compatible chat completions endpoint. The endpoint can be a model on your own machine or network (vLLM, SGLang, Ollama, llama.cpp, LM Studio) or a cloud API. It also talks to the native Anthropic, Gemini and OpenAI (Codex) APIs: run `/config set provider anthropic` and restart, or give one model node `"provider": "anthropic"` in `models.nodes`. penna sends your request to the model, runs the tools that the model calls, asks you before it changes anything, and shows the work as it happens.

penna started as a coding agent for one developer. It now serves two groups of users:

- Developers who want a coding agent on a local or self-hosted model. penna edits files, runs commands, searches code, and uses subagents and git worktrees for larger tasks.
- Accounting and admin staff. penna reads Excel, Word, PowerPoint, and PDF files, and writes Excel and Word files.

Each person installs penna on their own computer and connects it to their own model server. Do not run penna as a shared service for many users: the agent would then act with the service account's access to every user's files.

## 2. Design

The center of penna is `query()` in `src/penna/runtime/loop.py`. It is an async generator that runs one request as a loop: call the model, run the tools it asks for, and decide whether to run another turn. Each step yields a typed event. The full-screen terminal, the inline terminal, and single-shot `-p` mode all read the same event stream. An `Agent` has three parts: frozen settings (`RunConfig`), services that the whole agent tree shares (`RuntimeServices`), and the state of one agent (`AgentScope`).

penna has 25 built-in tools for files, shell commands, the web, a Playwright browser, code symbols, Office documents, tasks, and subagents. Some tools load only when the model asks for them through `ToolSearch`, so the prompt stays small for local models. An MCP client (stdio and Streamable HTTP) adds tools from MCP servers. A server's `readOnlyHint` counts only when its entry in `mcp.json` has `"trust": true`. Without it, the server's tools prompt in `default` mode and are denied in `plan` mode, because a server can declare any hint it likes. When a stdio server fails to start or times out, the error shows the last lines it wrote to stderr. Skills are `SKILL.md` folders that load on demand.

Every tool call goes through the permission engine: deny, ask, and allow rules, a hard deny list, and six permission modes, one of which asks a model classifier instead of you. A folder trust check stops a project from running its own hooks or MCP servers until you trust the folder. Before the first file change in a request, penna takes a git-tree checkpoint that `/rewind` can restore. Before `/rewind` restores a checkpoint, it saves the current files as a new checkpoint, so you can undo the rewind.

The context subsystem compacts the conversation in three layers as it grows, keeps two memory folders (one for the user, shared by every project, and one per project), and writes each session as an append-only event log. After a crash, penna reloads the log and tells you and the model which tool calls did not finish. Every model call goes through the model pool. On a connection error, a timeout or a 502, 503 or 504 response, the pool switches to the next node, and it sends a broken stream again.

The code is eight subpackages under `src/penna/`: seven for the concepts above (`cli`, `context`, `model`, `permission`, `runtime`, `task`, `tools`) and `utils` for small standard-library helpers. `tests/test_architecture_layers.py` enforces the import boundaries between them.

```text
User -> cli/app.py, cli/screen.py -> runtime/loop.query() -> model stream -> typed Event stream
                                         |                                 |
                                         +-> permissions, tools,           +-> cli/render.py (Rich + status line)
                                             compaction, hooks             +-> cli/screen.py (default)
```

### How to read this codebase

Pick one of two reading paths.

- **Top-down**, if you want to follow one request. Start at the `penna` command and go down: `cli/__init__.py::main`, then `cli/launch.py` (start-up and the folder trust check), `cli/app.py::build` (assembles the `Agent`), `cli/app.py::run_session` (the interactive loop), `runtime/loop.py::TurnRunner` (the request loop), `model/pool.py` and `runtime/executor.py` with `permission/engine.py` (model calls, and tool calls with permission checks), and last `context/` (settings, sessions, memory, compaction).
- **Bottom-up**, if you want to know the data types first. No module imports another module in a cycle at import time, so you can read in import order: `utils/`, `model/repetition.py` and `runtime/events.py` first, then `context/config.py` and `tools/base.py`, then `model/client.py` and `permission/engine.py`, then `runtime/executor.py`, `runtime/agent.py` and `runtime/loop.py`, and `cli/` last.

The checks that catch mistakes are listed in [Development and testing](#development-and-testing).

## 3. Quick start

1. Install penna. On Windows, run this in PowerShell:

   ```powershell
   irm https://raw.githubusercontent.com/OWNER/penna/master/scripts/install.ps1 | iex
   ```

   On Linux or macOS, run:

   ```bash
   curl -fsSL https://raw.githubusercontent.com/OWNER/penna/master/scripts/install.sh | sh
   ```

2. Create your configuration files in `~/.penna/` (Windows: `%USERPROFILE%\.penna\`) and point penna at your model server:

   ```bash
   penna setup --base-url http://127.0.0.1:11434/v1 --model qwen3-coder:30b --api-key ollama
   ```

   `penna setup` writes `~/.penna/settings.json`, a complete file that lists every setting and tunable constant with its default, and `~/.penna/.env`, which holds only the API key (any value for a local server without one). The flags are optional: `--base-url` and `--model` go into `settings.json` as your own values, `--api-key` goes into `.env`. An existing file is never overwritten. When a later release changes a default, values you did not touch follow it and one startup line lists the change; values you set are kept. `/config reload` re-reads the file after you edit it by hand.

3. Open `~/.penna/settings.json` to adjust anything else. In the `model` block, `base_url` is the server address, `name` is the model (leave empty to use the first model the server lists), and `context_tokens` must equal the server's real context window. Keep keys and tokens out of this file: they belong in `.env`.

4. Go to the folder you want to work in and start penna:

   ```bash
   cd your-project
   penna
   ```

Your model server must support streaming `/chat/completions` with function calling. At startup, penna asks the server for its context window and warns when the `context_tokens` setting differs.

## 4. Install

penna needs Python 3.11 or newer, except for the prebuilt executables. The install scripts set up Python for you.

### One-line install script

| System | Command |
|---|---|
| Windows (PowerShell) | `irm https://raw.githubusercontent.com/OWNER/penna/master/scripts/install.ps1 \| iex` |
| Linux and macOS | `curl -fsSL https://raw.githubusercontent.com/OWNER/penna/master/scripts/install.sh \| sh` |

Each script does three things:

1. It installs [uv](https://docs.astral.sh/uv/) with the official uv installer when `uv` is not on your `PATH`.
2. It runs `uv tool install --python 3.12` on the wheel from the latest GitHub release. uv downloads Python 3.12 when you do not have it.
3. It prints the next steps: `penna setup`, then edit `~/.penna/settings.json` and `~/.penna/.env`, then `penna`.

To install from another source, set `PENNA_SOURCE` before you run the script. The value can be a git URL, a wheel file or URL, or a local folder:

```bash
curl -fsSL https://raw.githubusercontent.com/OWNER/penna/master/scripts/install.sh | PENNA_SOURCE=git+https://github.com/OWNER/penna.git sh
```

```powershell
$env:PENNA_SOURCE = "D:\src\penna"; irm https://raw.githubusercontent.com/OWNER/penna/master/scripts/install.ps1 | iex
```

To update penna, run the script again. If the `penna` command is not found afterwards, run `uv tool update-shell` and open a new terminal.

### Prebuilt executable

Each [GitHub release](https://github.com/OWNER/penna/releases/latest) has single-file executables that need no Python:

| System | Download | Contents |
|---|---|---|
| Windows x64 | [penna-windows-x64.zip](https://github.com/OWNER/penna/releases/latest/download/penna-windows-x64.zip) | `penna.exe` |
| Linux x64 | [penna-linux-x64.tar.gz](https://github.com/OWNER/penna/releases/latest/download/penna-linux-x64.tar.gz) | `penna` |

Unpack the archive and put the file in a folder on your `PATH`. The executable leaves out the Playwright `Browser` tool. The Python calculation scripts of the `office` profile expect a Python installation. Use the install script when you need them.

### Windows installer

`packaging/build_exe.py` writes four executables and `latest.json` to `dist/release/`:

| File | Purpose |
|---|---|
| `penna-setup.exe` | Installs penna. It contains the other three executables, so you can hand it out alone |
| `penna.exe` | penna itself |
| `update.exe` | Updates penna |
| `uninstall.exe` | Removes penna |

1. Run `penna-setup.exe`. It installs the executables to `%LOCALAPPDATA%\Programs\penna`, adds that folder to your user `PATH` (placed ahead of any other `penna` already on your user `PATH`), and registers penna in the Windows **Apps** list. If another `penna` binary is still found on `PATH`, `penna-setup.exe` and `update.exe` print a warning naming it.
2. Open a new terminal and run `penna --version`.

To update, run `update.exe`. It reads `latest.json` from the update source and downloads only a newer version. It checks the SHA-256 of every file before it replaces any. If one file fails the check, no file changes. The default update source is the folder that held `penna-setup.exe` at install time. To use another source, pass a folder or an http(s) URL to `update.exe`, or set `PENNA_UPDATE_SOURCE`. `update.exe --check` reports a newer version without downloading it. If replacing a file fails partway, `update.exe` puts the files it already replaced back to the old version. A file that the update added for the first time is moved aside. If a file cannot be restored, the message names it. Run `update.exe` again.

To uninstall, remove penna in **Settings > Apps**, or run `uninstall.exe`. It deletes only the files penna installed, and it refuses a folder without `install.json`. It keeps `~/.penna` (settings, sessions, traces, memory) unless you answer `y` at the prompt or pass `--purge`.

To publish a new version, run `uv run --no-project --with pyinstaller --with-editable . python packaging/build_exe.py`, then copy all of `dist/release/` to the update source.

### From source

Clone the repository, then install with uv or pip:

```bash
uv tool install .                 # installs the penna command
uv sync --extra test              # or: a development environment in .venv
pip install -e ".[test]"          # or: pip in your own virtual environment
```

On Windows, `install.bat` in the repository root builds a wheel with uv and installs the `penna` command from it.

Optional extras:

```bash
pip install "penna[browser]" && playwright install chromium   # Browser tool
pip install "penna[test]"                                     # Test dependencies
```

## 5. Reference

### Repository layout

```text
src/penna/                  Installable Python package
├── __init__.py __main__.py Public library API (query, Agent, Event) and CLI entry
├── runtime/                Agent loop (TurnRunner), the Agent object, typed events, run limits and token budget, hooks, usage ledger, post-edit checks
├── model/                  httpx SSE client (vLLM, SGLang, Ollama, llama.cpp), ModelPool, sampling, thinking, classifier
├── context/                Config, layered settings, prompt profiles, AGENTS.md, skills, memory, compaction, sessions
├── permission/             Six-mode rule engine, protected files, Bash policy, workspace trust gate, git-tree checkpoints
├── task/                   File-locked task graph, subagents, background tasks, git worktree isolation
├── tools/                  Files, Bash, web, browser, AST symbols, Office documents, spreadsheets, Word output, tasks, MCP
├── cli/                    CLI, slash commands, InputRouter, Rich renderer, full-screen TUI, color themes
└── utils/                  Standard-library helpers: file locks, JSON parsing, secret redaction, duration and byte formatting, pricing, observability, temporary and private files

tests/                      Offline test suite: unit, property, cassette, and AST layer tests
assets/penna-icon.svg       The quill icon
packaging/                  PyInstaller spec and entry script for the release executables
scripts/install.ps1         One-line installer for Windows
scripts/install.sh          One-line installer for Linux and macOS
scripts/verify.py           Fast test loop while you change code; --full is the gate before you land
scripts/penna_lint.py       AST lint: each rule is a bug class penna already shipped; known findings are in penna_lint_allowlist.txt
scripts/bump_version.py     Raises the version and adds a CHANGELOG.md entry; .githooks/pre-commit checks it
scripts/coupling_report.py  Import-coupling report: module counts, import cycles, fan-in and fan-out
scripts/check_doc_refs.py   Checks that code references in README*.md point at real code
scripts/eval_closeness.py   Multi-trial local-model parity benchmark (pass@1, pass^k, p50/p95)
scripts/test_scorecard.py   Unified coverage, unit pass-rate, and live eval quality scorecard
scripts/bench_startup.py    Startup time benchmark against a local stub server
verify-penna/               Small-model static code audit tool
.githooks/pre-commit        Refuses a commit that changes src/penna/ without a version bump, or that adds a lint finding
.github/workflows/          CI (ci.yml) and the release build (release.yml)
```

- Package and import name: `penna`. Commands: `penna` or `python -m penna`.
- Version: defined once in `src/penna/__init__.py`. `penna --version` prints it.
- Runtime dependencies: `httpx`, `rich`, `python-dotenv`, `prompt_toolkit`, and `pypdf`.
- Branding: the quill icon in `assets/penna-icon.svg`. The color themes are in `src/penna/cli/theme.py`. The default theme, `nebula`, uses a sky-blue accent (`#38bdf8`).

### Capabilities

| Capability | Current behavior | Key modules |
|---|---|---|
| Agent loop | Runs each request as a typed async event stream with stop reasons `end_turn`, `max_turns`, `token_budget`, `stop_blocked`, `hook_stop`, `error`, and `interrupted`. When you stop an answer, the transcript records it, so the model does not continue that answer unless you ask. | `runtime/loop.py`, `runtime/events.py` |
| Session log and crash recovery | Writes each session as an append-only event log (`.jsonl`): messages, compactions, cleared tool-output markers (`clear_outputs`), checkpoints, cancelled turns, the start and end of subagents, background tasks and background Bash jobs, and usage. Raw tool outputs stay intact on disk while reload replays cleared outputs, and `Session.model_messages` sanitizes truncated or unparseable tool-call JSON arguments without mutating stored history. Loading a session after a crash cuts a torn last line, closes each tool call that never finished (it says whether you stopped it or the process ended, and for a tool that can change files, that the state on disk is unknown), rebuilds the `/rewind` list, and tells the model which background work was lost. | `context/session.py`, `permission/checkpoint.py` |
| Limits | Every tool call has a time limit: 120 s by default, and a tool can set its own of at most 3600 s. Default hard limits: 8 tool calls at once per agent, 4 subagents at once, 16 subagents per request, a depth of 3, 8 background subagents and 8 background Bash jobs. `CallBreaker` refuses repeated identical failing calls after 3 failures in a row and also breaks identical-output succeeding tool loops. Counts reset when a mutating call succeeds or output changes. Each request has a token budget (`AGENT_MAX_QUERY_TOKENS`; 0 means automatic, never unlimited) that its subagents draw from. | `runtime/agent.py`, `runtime/executor.py`, `runtime/limits.py` |
| Thinking output | Separates `reasoning_content` or `<think>` blocks from final text. In the full screen a thinking run is one collapsed block (`✻ 思考 N 字`, a character count that updates while it streams) that Ctrl+O expands; with `--no-tui` or `-p` only that one-line count is printed. There is no switch to turn thinking display on or off. Thinking stays in the transcript and is not resent to the model. | `model/thinking.py`, `model/client.py` |
| Model client | Streams `/chat/completions` over `httpx` and parses the SSE stream itself, without the `openai` SDK. At startup it asks the model server for the model name and the context window at the same time. `--help`, `--version`, and `penna config` answer without loading the full agent. Reasoning effort (`--effort`, `/effort`, `AGENT_EFFORT`, or `penna config set effort`) maps to each provider's native field (`reasoning_effort` for OpenAI-compatible servers, `reasoning.effort` for Codex, `output_config.effort` for supported Anthropic models, and `thinkingLevel` or `thinkingBudget` for Gemini) and is omitted when the active model does not support it. | `model/client.py`, `cli/__init__.py` |
| Model failover | Every model call goes through the model pool: the lead, subagents, compaction, the permission classifier, memory selection (off by default; `/config set memory_select true` or `AGENT_MEMORY_SELECT=1` turns it on), and prompt hooks. When more than one node is configured, a connection error, stream read or protocol error, timeout, 502, 503, or 504 switches to the next node in `fallback_order`. When a stream breaks after the answer has started, penna settles any early-launched tool tasks, discards the partial answer, and sends the request again after a backoff (0.5 s, then 1 s, at most 2 times), on a backup node when there is one. When a response stops because of `finish_reason="length"`, penna records it in the trace and emits a truncation notice. When the model repeats itself in a loop, penna cuts the output and asks once more with a warning. A second loop in a row stops the request. This repetition guard is on by default for the `local` model profile and off for `frontier` (`AGENT_REPETITION_GUARD`). | `model/pool.py`, `runtime/loop.py` |
| Model errors | When a model call fails, penna says in plain Chinese what happened and what to do, then gives the technical detail for IT. Passwords in URLs are masked. | `model/client.py` |
| Tools | With default settings, the `coding` profile registers 25 tools for files, Bash with background jobs, web fetch, Playwright browser, AST symbols, skills, tasks, subagents, worktree merges, and the Office tools below. Memory has no tool of its own: the model reads and writes the memory folders with `Read`, `Write`, and `Edit`. `SymbolOutline` and `RepoMap` load on demand through `ToolSearch`. A deny rule without a scope, such as `"Bash"`, hides that tool from the model. | `tools/` |
| Office documents | `Read` reads `.xlsx`, `.docx`, `.pptx`, and `.pdf` files, and text in Big5 or UTF-16. `WriteSpreadsheet` creates Excel files and `WriteDocument` creates Word files. `UpdateSpreadsheet` writes changes into a copy of a workbook and leaves the source file unchanged. `AggregateCells` computes exact totals, filtered sums, and group subtotals without Bash. | `tools/documents.py`, `tools/spreadsheet.py`, `tools/spreadsheet_update.py`, `tools/spreadsheet_calc.py`, `tools/document_write.py` |
| Assistant profiles | `profile=office` replaces the coding prompt with one for accounting and admin staff and drops the task and worktree tools. It also sends the four Office tools on every turn, which `coding` loads on demand through `ToolSearch`. `coding` is the default. | `context/prompt.py`, `cli/app.py` |
| Permission governance | Combines allow, ask, and deny rules, a hard deny list, a read-only command whitelist, safe quoted non-shell heredoc stripping, and six modes (`default`, `acceptEdits`, `plan`, `bypassPermissions`, `dontAsk`, `auto`). Edits to protected files ask in `default`, `acceptEdits`, and `auto` mode, and **Always allow** does not cover them. The protected files are anything inside a `.git` folder, the project `.penna/` folder except `worktrees/` and `plans/`, the whole user-level `~/.penna/` folder (it holds your keys and trust list), `.env` files, `AGENTS.md`, and `agent.md`. **Always allow** on an ordinary edit adds `Edit(./**)`, which covers only the workspace. `Read` and `Edit` deny rules, and `Write(path)` deny rules, also bind Bash file commands that penna recognizes (`cat`, `head`, `tail`, `sed`, `tee`, `cp`, `rm`, and similar) and the targets of `>`, `>>`, and `<`; this is best effort, not a security boundary (globs, `$VAR`, `cd`, and scripts that open files themselves are not seen). A bare `Write` deny rule (no path) only hides the Write tool and does not bind Bash. | `permission/engine.py`, `model/classifier.py`, `context/settings.py` |
| Training data from traces | Each run's trace stores the exact request and the full response (text, reasoning, tool calls) of every model call. `penna trace export <traces dir> -o train.jsonl` writes one `{messages, tools, meta}` line per lead turn in OpenAI chat format. |
| Context compaction | Runs three layers with read-compaction loop protection across 64k, 128k, and 256k windows. Layer 1 clears old tool outputs when the conversation reaches 72% of the context window (`compact_clear_ratio`, 0.72), only replaces outputs when the placeholder actually saves tokens, persists clears via append-only `clear_outputs` WAL markers, skips redundant re-reads of unchanged files, and tracks a file-read ledger. After two consecutive low-yield clears while still above the clear threshold, penna escalates directly to Layer 2. Layer 2 summarizes the conversation at 85% of the window (`compact_threshold`, 0.85), preserving recent read state and syncing the status bar context meter immediately when compaction finishes. Both ratios apply to the window minus the tokens kept for output (8,000, at most a fifth of the window). `AGENT_COMPACT_CLEAR_TOKENS` and `AGENT_COMPACT_SUMMARY_TOKENS` can cap these points in tokens; both are 0 (no cap) in both model profiles. Layer 3 runs when the server reports that the context is too long: penna shortens the long messages, forces layer 2, and retries once. The opt-in `precompute` strategy (`compaction_strategy`, default `sync`) writes the summary in the background before it is needed: at 80% of the summary point (`compact_precompute_ratio`) penna starts a background summary, sent as three staggered requests when the prefix is at least 100,000 tokens (`compact_shard_min_tokens`) and as one request otherwise, and at the summary point it swaps the finished summary in with a recovery header and the recent messages kept. User messages stay word for word; when a swap would shrink the conversation by less than 12% (`COMPACT_MIN_REDUCTION_RATIO`), long tool output in the kept recent messages may be shortened. `compact_swap_cap_tokens` caps the summary point (0 = off), and `compact_user_messages_budget` (8,000 tokens) sizes the summary section that lists every user message. Under `precompute` Layer 1 does not run on its own: the clear point equals the summary point. A summary reply that was cut off (repetition guard, `length`, or `max_tokens`) counts as failed: penna retries once, then falls back. If the background summary failed or the conversation changed under it, penna falls back to the synchronous summary. When a summary reply leaves out the list of user messages, penna rebuilds that section from the earlier header and the messages since, word for word, and says so on the compaction line. Subagents always use `sync`. | `context/compact.py`, `context/precompute.py`, `runtime/compaction.py` |
| Settings | Every setting comes from one source order, lowest to highest: built-in default, the packaged `.env`, a Generated Default in the User file (a value penna wrote itself; shown as `user（自動產生）`), `~/.penna/.env`, the User file `~/.penna/settings.json` (values you set), the project `.penna/settings.json`, the project `.env`, `.penna/settings.local.json`, real environment variables, and command-line flags. `/config get <key>` shows the value in force, the source it came from, and the values it hides. The User file lists every setting and tunable constant; `~/.penna/settings.baseline.json` records which values penna wrote, so a later release can update the defaults you never touched. `/config reload` re-reads the files without a restart (a Restart-Bound constant is listed and applies at the next start); `/config set` and `/config reset` write the User file unless you pass `--scope local` or `--scope project`; `/config reset` restores a default. API keys live only in `.env` files: `/model add --api-key` and `/settings api-key` store the key as `PENNA_KEY_<NODE>` in `~/.penna/.env` and write only its variable name to JSON. When a write lands below a higher source, the command says which source is really in force. The `/settings` panel has a Constants tab (`/` filters, `s` changes the target file, `r` resets); a constant that sizes something built at startup takes effect after a restart. | `config/sources.py`, `config/defaults.py`, `context/settings.py`, `context/user_file.py`, `cli/panel.py` |
| Token ledger and status line | Each agent keeps its own usage and cost record, and a subagent's live progress, tokens, and cost roll up into its lead's ledger. Renders a live single-line status bar in TTY mode, updates immediately after compaction, formats per-command durations (`Ns`, `XmYs`, `XhYmZs`), and omits ANSI control codes in pipes. | `runtime/usage.py`, `utils/pricing.py`, `utils/humanize.py`, `cli/render.py`, `cli/app.py` |
| Interactive CLI input | Uses a single stdin owner (`InputRouter`) with inline arrow-key choice menus (including direct `(type something)` custom input without pressing Tab), `/` command completion, guided `/model add`, a keyboard panel on a bare `/model` (↑/↓ select a node, Enter switches the lead for this session, `a` add, `e` edit, `d` remove with a second key to confirm, `p`/`P` probe one or all nodes in the background, Tab to role routing and the write scope; `/model list` prints the table), `/menu`, shared Ctrl+A and Ctrl+Shift selection/deletion across text fields including `/settings`, and exact non-TTY fallback when stdin is piped. While a request runs, Enter queues the message for after the current turn, while Ctrl+Enter (or Alt+S in terminals without the kitty keyboard protocol or modifyOtherKeys) injects immediately: it stops the model stream or the running tool batch at once and starts the next turn with the instruction; a permission prompt or inline AskUser form opens below the live transcript without clearing the screen (the typed draft is kept, and keys pressed in the first 0.5 s do not answer it). | `cli/input_layer.py`, `cli/steering.py`, `cli/commands.py` |
| Full-screen TUI | The default in a terminal (`--no-tui` or `AGENT_TUI=0` turns it off; `-p` and piped input never use it). A full-screen layout: a scrollable transcript (PgUp/PgDn, mouse wheel, Ctrl+Home/Ctrl+End to jump to the top or back to the bottom; a "new output" badge shows on the divider when output arrives while you are scrolled up), an activity line above the divider while a request runs (what penna is doing and for how long, formatted as `Ns` / `XmYs` / `XhYmZs`), a one-row status line (task, context level synced immediately on compaction against the real thresholds, background-summary state under `precompute`, tokens and turns, last request time, and the permission-mode hint without cluttering the input prompt; in `default` mode a narrow terminal drops the hint, then the token details, the last request time and the background-summary state; in other modes the hint goes last, because it is the only place that shows the mode; `/usage` shows cost), and an input box fixed at the bottom. Each tool call is one card in the transcript that updates in place (running, done, error, interrupted), Bash safely caps massive outputs with a tail summary and per-command elapsed time, and Ctrl+O expands or collapses every card whose output was cut, at once and without moving the line at the top of the view; while expanded, new cards arrive expanded. The model's thinking collapses to one line ("✻ 思考 N 字") that Ctrl+O also expands. Esc interrupts a running request, and also a slash command that waits on the model, such as `/compact` or `/recap`. Ctrl+L redraws the screen, and `?` on an empty input shows the shortcut list. A paste longer than 10 lines or 1,000 characters shows in the input box as one line (`[貼上的文字 #N，共 L 行]`) and is sent in full. Lines sent while a request runs either queue on Enter or inject immediately on Ctrl+Enter / Alt+S; queued items wait in a preview above the input box and enter the transcript only when penna uses them, and Up on an empty input takes the newest one back without a trace. The permission prompt lists deny first, and Enter denies. Keys pressed in the first 0.5 s after a permission prompt opens are ignored. `/exit` tears down MCP servers and background tasks concurrently and restores the terminal promptly. The transcript is printed back to the terminal on exit. `/theme` switches the color theme (`nebula`, `sunset`, `forest`, `sakura`) for the running session, and `PENNA_THEME` sets the theme at startup. Shift+Enter adds a line in terminals that support the kitty keyboard protocol (penna turns it on at startup and off on exit; `PENNA_KITTY_KEYS=0` leaves it off); Alt+Enter and Ctrl+J work everywhere. Synchronized output (DEC 2026) is used when the terminal reports it (`PENNA_SYNC_OUTPUT=1`/`0` forces it on/off). In VS Code on Windows a flag counts as 2 cells (`PENNA_FLAG_WIDTH=2`/`4` sets it). | `cli/screen.py`, `cli/term.py`, `cli/theme.py` |
| Project context | Loads layered `.penna/AGENTS.md`, `AGENTS.md`, and `agent.md` files with `@import`, hot-reloaded `SKILL.md` files directly invocable via `/<skill>` without restarting, and the `MEMORY.md` indexes of the user memory folder (`~/.penna/memory`) and the project memory folder. Project rules and project memory override user memory. Writes to the user memory folder always ask first, because every project loads it. | `context/project.py`, `context/memory.py`, `tools/project.py` |
| Hooks | Supports thirteen lifecycle events (`before_tool`, `after_tool`, `after_edit`, `on_stop`, `on_error`, `on_permission_denied`, `session_start`, `session_end`, `user_prompt_submit`, `subagent_start`, `subagent_stop`, `before_compact`, `after_compact`) through `settings.json` hooks of type `command`, `http`, or `prompt` (one model call), or Python callbacks. Every hook requires a positive time limit (`timeout: 0` and malformed hook groups are reported as load errors). Exit code 2 or `{"decision": "block"}` blocks the action; unexpected script crashes or timeouts fail open by default. | `runtime/hooks.py` |
| Named agents and Monitor | Named subagents are Markdown files in `~/.penna/agents/` (user) and `.penna/agents/` (project; skipped in restricted mode) with frontmatter `name`, `description`, `tools`, `disallowedTools`, `model`, `permissionMode`, and `maxTurns`; the body is added before the subagent rules. The `Agent` tool gets a `subagent_type` choice only when definitions exist, `/agents` lists them, and `subagent_start`/`subagent_stop` hooks match on the agent type (`general-purpose` for an unnamed one). `Monitor` runs a command in the background and sends each stdout line to the model as an event (lines within 200 ms form one event; default time limit 300 s, at most 1800 s; more than 30 lines a minute stops it). `Bash` permission rules also bind `Monitor`, and `KillShell` stops it. When the lead agent is idle and a background job, monitor, or task has news, penna starts a turn by itself (at most 5 in a row, not while you are typing). | `runtime/agent_defs.py`, `tools/bash.py`, `cli/idle_wake.py` |
| Tasks and worktrees | Stores file-locked dependency graphs in `.penna/tasks/` with lenient parameter coercion and schema normalization for model calls, runs one-shot subagents in the foreground or the background with live progress and cost roll-up, and isolates `isolation=worktree` tasks in dedicated git branches. | `task/store.py`, `runtime/subagent.py`, `task/runner.py`, `task/worktree.py` |
| Observability | Writes structured JSONL telemetry (`events.jsonl`) covering five pillars: application lifecycle, critical functional paths, component dataflow, resource utilization with sustained RSS growth detection, and full error context with secret redaction. | `utils/observability.py`, `runtime/trace.py` |

### CLI flags and slash commands

Flags: `--init`, `-p` / `--print`, `--output-format text|json|stream-json`, `--workdir`, `--mode` (the six modes below, or `bypass` for `bypassPermissions`), `--base-url`, `--model`, `--effort`, `--api-key`, `--continue`, `--resume ID`, `--tui` / `--no-tui`, `--trust`, `--version`.

| Subcommand | Effect |
|---|---|
| `penna setup` | Creates or completes `~/.penna/settings.json` (every setting and constant with its default) and a key-only `~/.penna/.env`, then exits. `--base-url` and `--model` write your own values into `settings.json`; `--api-key` writes the key into a new `.env`. `--init` is an alias. |
| `penna config [list|get|set|reset] ...` | Runs `/config` (the alias of `/settings`) through a fast config path without building the agent or connecting to a model. |
| `penna skills [name|add <source> [name...]|remove <name>]` | Lists, shows, installs, or removes skills. |

Single-shot mode (`-p`) runs without interactive prompts and denies any tool call that requires confirmation. penna checks the project settings files (`.penna/settings.json`, `.penna/settings.local.json`, `.penna/mcp.json`) and the project `.env` for items that run code or change where requests go: `command` and `http` hooks, `postEditChecks` commands, MCP servers, model-endpoint or proxy overrides, and project `allow` rules or a default mode that acts without asking (`bypassPermissions`, `auto`). `dontAsk` is not on that list: it only denies, so it is stricter than `default`. A folder that has none of them opens with no trust question. In an interactive terminal, penna asks once whether you trust a folder that has any of them; pressing Ctrl-C at that prompt exits immediately with code 130 without opening the screen or saving trust. In single-shot mode, such a folder opens in restricted mode when it is not yet trusted: penna skips those project items, prints one notice on stderr that says how to trust the folder, and chat and file work run as usual. Pass `--trust` (or set `AGENT_TRUST=1`) to load them in non-interactive mode. The trust list lives in `~/.penna/trust.json` (`PENNA_HOME` moves it). It exits with code `0` on `end_turn` and `1` otherwise.

Interactive mode registers its slash commands with the `@command` decorator in `src/penna/cli/commands.py`. Type `/help` for the full list; `test_commands.py::test_help_lists_every_handler` checks that it lists every handler.

Permission modes (rule checks always run before the mode default):

| Mode | Behavior |
|---|---|
| `default` | Asks you to approve each mutating operation. |
| `acceptEdits` | Auto-approves file edits inside the workspace (except `.git` folders, the project `.penna/` other than worktrees and plans, the user-level `~/.penna/`, `.env` files and `AGENTS.md`) and asks for other mutations. |
| `plan` | Allows read-only tools and blocks all mutations. MCP tools are denied unless their server is marked `"trust": true` and the tool declares `readOnlyHint`. |
| `bypassPermissions` | Allows ordinary tool calls without prompting. Deny rules and the hard deny list still deny. Ask rules, Bash commands whose content penna cannot see (`bash -c`, `xargs`, `eval`), and worktree merges still prompt. |
| `dontAsk` | Denies every call that would ask, without prompting (the same as Claude Code). Calls that an allow rule or a `before_tool` hook approves, and read-only calls, run as usual. Ask rules, Bash commands whose content penna cannot see (`bash -c`, `xargs`, `eval`), protected files, and worktree merges are denied too; a hook `allow` does not lift them. |
| `auto` | Routes prompts to an independent LLM classifier (`model/classifier.py`) and falls back to asking on timeout or `ASK`. Edits to protected files never go to the classifier. |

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

An `Agent` has three parts. `agent.config` (`RunConfig`) is the frozen settings: permission mode, turn limit, token budget, and run limits; change it with `agent.reconfigure(...)`. `agent.services` (`RuntimeServices`) holds what the whole agent tree shares: permissions, hooks, the model pool, background work, and checkpoints. `agent.scope` (`AgentScope`) holds what each agent owns: its working directory, model, tools, session, and usage. Helpers such as `use_project`, `use_tasks`, `enable_subagents`, `use_browser`, and `use_worktrees` attach the optional parts.

### Upgrading to 0.1.0

- **Project folders.** The key of `~/.penna/projects/<key>/` is now `<name>-<16 hex>`, a hash of the full normalized path. `foo-bar`, `foo/bar` and `foo.bar` no longer share sessions, traces and memory.
  - On first start, penna renames an old-key folder to the new key when every run in it has a `~/.penna` trace manifest that names this path, and prints one line.
  - It leaves a folder it cannot prove in place and prints why. Examples: a folder that holds only `memory/` (the usual case when you always start penna in a subfolder of the repo, because project memory is keyed by the git root), or `trace_dir=project`. Move such a folder to the new key by hand; the note names both paths.
- **Memory.** There are two scopes: user (`~/.penna/memory`, loaded by every project; each write asks first) and project. The approval for a user-scope write shows the full path and content.
- **`-p` text mode.** stdout holds only the answer; notices, tool cards and status lines go to stderr. A built-in command such as `-p "/compact"` exits with code 2 and is not sent to the model.
- **Compaction.** Under the `sync` strategy the summary uses the six-section "Context Compaction" prompt. The compaction flow moved to `runtime/compaction.py` (a pipeline of stages). Python callers: `main_request(agent)` is now `agent.main_request()`, and `compact_now` imports from `penna.runtime.compaction`.
- **Replay.** `scripts/replay_compaction.py` replays recorded compaction requests from traces with another summary prompt and scores how many identifiers the summary keeps. By default it sends requests only to a local or private-network `--base-url` (`--allow-remote` lifts this).

### Upgrading from 0.0.21 or earlier

Versions 0.0.22 to 0.0.33 rebuilt the runtime. Check these items when you upgrade:

- **Hooks.** `settings.json` hooks accept only these thirteen events: `before_tool`, `after_tool`, `after_edit`, `on_stop`, `on_error`, `on_permission_denied` (runs when a tool call is denied; its payload has `tool_name`, `tool_input` and `reason`; it only notifies), and the lifecycle events below. `session_start` (payload `source`: `startup`, `resume` or `clear`; its `additionalContext` reaches the model once, with the next message that is not blocked) and `session_end` (payload `reason`: `exit`, `clear` or `other`) bracket a conversation; `-p` runs them too. `user_prompt_submit` (payload `prompt`) runs before a message goes to the model: exit code 2 or `{"decision": "block"}` drops the message, shows the reason to the user and ends the request with `hook_stop`, and `additionalContext` is appended to the message. `subagent_start` (payload `agent_type`, `description`, `prompt`) and `subagent_stop` (payload `agent_type`, `description`, `stop_reason`, `final_text`) run around a subagent and only notify. `before_compact` (payload `trigger`: `manual` for `/compact`, `auto` for the threshold) and `after_compact` (payload `trigger`, `tokens_before`, `tokens_after`) run once per compaction of the lead agent and only notify. A `matcher` is a regular expression on the tool name for tool events, on `agent_type` for the subagent events, on `trigger` for the compact events, on `source` for `session_start` and on `reason` for `session_end`; `on_stop` and `user_prompt_submit` ignore it. An `after_tool` hook can return `updatedOutput` to replace the output of an MCP tool; for a built-in tool it is ignored with one warning. Old names such as `PreToolUse`, `PostToolUse`, and `Stop` are not loaded, and penna shows an error at startup. Map them as follows: `PreToolUse` to `before_tool`; `PostToolUse` to `after_tool`, which runs after every executed call (failed ones included), or to `after_edit` when the hook only needs to run after a file edit; `PostToolUseFailure` to `on_error`; `Stop` to `on_stop`, which runs when the lead or a subagent stops (the payload has `agent_name` and `depth`, so a hook can tell them apart); `SubagentStart` and `SubagentStop` to `subagent_start` and `subagent_stop`; `SessionStart`, `SessionEnd` and `UserPromptSubmit` to `session_start`, `session_end` and `user_prompt_submit`; `PreCompact` and `PostCompact` to `before_compact` and `after_compact`. The other old events have no replacement. A hook script that reads `hook_event_name` from stdin now receives the new name, so update the script as well as the settings.
- **Hook types.** The `agent` hook type is removed. Use `command`, `http`, or `prompt`.
- **Team.** The team feature is removed: the `SpawnTeammate`, `SendMessage`, and `TeamStatus` tools, the `/team` command, `AGENT_TEAM`, `AGENT_TEAM_MAX_MEMBERS`, and the `teammate` model role. penna ignores `teammate` in `models.routing` and reports it as an error in `models.sampling`.
- **Token budget.** `AGENT_MAX_QUERY_TOKENS=0` now means automatic (the context window × 100, or 5 million when the window is unknown). It no longer means unlimited.
- **Python API.** `AgentContext` is now `Agent`, built with `Agent.create(...)`. `query()` takes the agent (`query(prompt, agent, can_use_tool=...)`) instead of `ctx=` and `session=`.
- **Behaviour.** With one model node, a broken stream is now sent again up to 2 times. The first repetition loop in a request is cut and the model answers again with a warning; only a second loop in a row stops the request.

### Development and testing

Every commit that changes `src/penna/` bumps the version: run `python scripts/bump_version.py "what changed"`, which raises the version and adds an entry to [CHANGELOG.md](CHANGELOG.md). Run `git config core.hooksPath .githooks` once per clone, and a commit that forgets the bump is refused.

Run the tests from the repository root. All tests run offline without a live LLM server.

```bash
python scripts/verify.py          # while you change code: only the affected tests
python scripts/verify.py --full   # before you land: every test in parallel, then verify-penna
```

`scripts/verify.py` sets `PYTHONUTF8=1`. When you call pytest yourself on a Windows cp950 locale, set it first.

Other checks:

- `python scripts/penna_lint.py` must end with `0 new, 0 stale`. The pre-commit hook also runs it on the staged files.
- `tests/test_architecture_layers.py` fails on an import that goes up a layer without an entry in its exception list, and on an import cycle between modules.
- When a Hypothesis property test finds a failing input, pin it with `@example(...)`, not `@seed`.
- `python scripts/coupling_report.py` recomputes the coupling numbers. It reports and never fails.
- `python scripts/check_doc_refs.py` checks that the code references in the READMEs still exist. tests/test_doc_refs.py runs it on every pytest run.

CI has two jobs in [.github/workflows/ci.yml](.github/workflows/ci.yml). The `gates` job (Ubuntu, Python 3.13) runs `mypy --strict` on `runtime`, `context`, and `model`, the layering and concurrency-bound tests, the deterministic eval and cassette replay, the SIGKILL crash-recovery test, the run-limit and breaker tests, and the failover tests. The `test-and-package` job runs the full suite with branch coverage on Ubuntu and Windows across Python 3.11, 3.12, and 3.13, then the scorecard, the wheel build, and a clean-venv smoke test.

Python 3.11 is the oldest supported version, and some `asyncio` behaviour differs there. Before you land a change to asyncio code, also run the suite on 3.11 (`uv sync --python 3.11 --extra test`).

### Packaging and releases

One wheel provides both the CLI (`penna`) and the Python library (`from penna import query, Agent, Event`). All runtime dependencies are pure Python, so the build produces a single cross-platform `py3-none-any` wheel. The wheel includes `penna/.env.example` and excludes `.env`.

```bash
uv build --out-dir dist           # dist/penna-<version>-py3-none-any.whl and dist/penna-<version>.tar.gz
```

To check a wheel in a clean virtual environment:

```bash
uv venv smoke --python 3.12
uv pip install --python smoke/Scripts/python.exe dist/penna-<version>-py3-none-any.whl
smoke/Scripts/penna.exe --version
PENNA_HOME="$PWD/smoke_home" smoke/Scripts/penna.exe --init
```

Push a tag such as `v0.0.74` to publish a release. [.github/workflows/release.yml](.github/workflows/release.yml) builds the wheel and the sdist, builds the Windows and Linux executables with PyInstaller from [packaging/penna.spec](packaging/penna.spec), checks that each executable prints its version and creates a `.env`, and attaches all four files to the GitHub release.

### Documentation map

| Document | Purpose |
|---|---|
| [verify-penna/README.md](verify-penna/README.md) | The small-model static code audit tool. |
| [CHANGELOG.md](CHANGELOG.md) | One entry per version, with the commit, the subsystems touched and the behaviour changes (Traditional Chinese). |
