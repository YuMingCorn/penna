# Commands, shortcuts, and tools

[繁體中文](commands-and-tools.zh-TW.md)

This reference lists all 46 registered slash commands, interactive TUI shortcuts, and built-in, deferred, and optional tools in Penna.

## Slash commands

Run `/help` inside an interactive session to print the command list. Type `/` to open the inline completion menu.

### Session and navigation

| Command | Aliases | Arguments | Behavior |
|---|---|---|---|
| `/help` | None | None | Prints the slash command summary. |
| `/exit` | `/quit`, `/q` | None | Exits Penna. In fullscreen mode, pressing `Ctrl+D` twice on an empty composer also exits. |
| `/new` | None | None | Starts a new session and keeps the previous session WAL on disk. |
| `/clear` | None | None | Clears the viewport and conversation context without restarting runtime services. |
| `/resume` | None | None | Opens a picker to resume a saved session in the current workspace. |
| `/sessions` | `/ls-sessions` | None | Lists saved sessions for the current workspace, or deletes an inactive session via `/sessions delete <id> [--with-traces]`. |
| `/session` | None | None | Prints the current session WAL file path. |
| `/takeover` | None | None | Acquires write controller ownership of a read-only session and reloads its latest WAL state from disk. |
| `/attach` | None | `<path> [prompt]` | Attaches an image or file to the next user message. Drag-and-drop and `Ctrl+V` or `Alt+V` clipboard paste also work in the fullscreen composer. |
| `/copy` | None | None | Copies the last assistant reply or the last fenced code block to the clipboard. |
| `/pager` | None | None | Opens the fullscreen pager for the most recent spilled tool output file. |
| `/artifact` | `/artifacts` | `[id]` | Opens the session Artifacts review panel to inspect, switch versions, approve, request changes, export, or delete versioned session deliverables. |
| `/select` | None | None | Toggles native terminal mouse selection mode (same as `F2`). |
| `/rewind` | None | None | Rolls back conversation history, workspace files from a checkpoint, or both, without changing Git history. |
| `/compact` | None | `[instructions]` | Runs context compaction immediately, with optional focus instructions. |
| `/recap` | None | `[focus]` | Generates a read-only summary of goals, changes, open tasks, and next steps. |
| `/btw` | None | `<question>` | Asks a read-only side question on an auxiliary node without adding it to conversation history. |
| `/diff` | None | None | Displays uncommitted `git diff` changes in the current workspace. |

### Models, settings, and telemetry

| Command | Aliases | Arguments | Behavior |
|---|---|---|---|
| `/model` | None | None | Displays or switches the active model node and opens the **Models** settings tab. |
| `/effort` | None | None | Shows or switches reasoning effort when the active provider supports it. |
| `/language` | None | None | Shows or switches the assistant reply language. |
| `/settings` | `/config` | None | Opens the interactive **Settings** panel (`Config`, `Models`, and `Constants` across `user` and `project` scopes). |
| `/usage` | `/tokens`, `/cost` | None | Opens the **Usage** tab in **Settings** showing token usage and context occupancy. |
| `/status` | None | None | Opens the **Status** tab in **Settings** showing active model, permission mode, and runtime state. |
| `/stats` | None | None | Opens the **Stats** tab in **Settings** showing cumulative session metrics and daily activity. |
| `/context` | None | None | Breaks down token usage by prompt source, instructions, skills, and memory. |

### Permissions, trust, and approvals

| Command | Aliases | Arguments | Behavior |
|---|---|---|---|
| `/mode` | None | None | Switches the active permission mode (`default`, `acceptEdits`, `plan`, `auto`, `dontAsk`, or `bypassPermissions`). |
| `/permissions` | `/perm`, `/rules` | None | Lists the active permission mode and `allow`, `ask`, and `deny` rules. |
| `/allow` | None | `<rule>` | Adds a session-scoped allow rule, for example `/allow Bash(git *)`. |
| `/deny` | None | `<rule>` | Adds a session-scoped deny rule, for example `/deny Bash(rm *)`. |
| `/trust` | None | None | Views or updates workspace trust status in user-scoped `trust.json`. |
| `/approve` | None | None | Opens pending permission requests from background subagents (same as `Alt+A`). |

### Workflows, extensions, and inspection

| Command | Aliases | Arguments | Behavior |
|---|---|---|---|
| `/plan` | None | `[request]` | Switches to `plan` mode and asks the model to write a plan under `.penna/plans/`. |
| `/build` | None | None | Leaves `plan` mode, captures a checkpoint, and implements the saved plan. |
| `/init` | None | `[notes]` | Scans the repository and drafts a root `AGENTS.md`, prompting for confirmation if one exists. |
| `/tools` | None | None | Lists registered tools and their deferred or active state. |
| `/hooks` | None | None | Lists loaded lifecycle hooks and configuration errors. |
| `/mcp` | None | None | Inspects MCP servers, runs `/mcp reload` to reconnect all servers, or runs `/mcp reconnect <server>`. |
| `/skills` | None | `[name\|add\|remove]` | Lists skill sources, availability, and usage counts, prints a skill body, or installs and removes skills. |
| `/plugins` | `/plugin` | None | Opens the plugins panel or runs `list`, `reload`, `add`, `install`, `update` (alias `upgrade`), `remove`, `enable`, `disable`, `trust`, `untrust`, or `marketplace`. |
| `/memory` | None | None | Opens the memory panel or runs `status`, `list`, `show`, `delete`, `verify`, `rehash`, or `consolidate`. |
| `/agents` | None | None | Lists built-in, user, project, and plugin named agent definitions. |
| `/tasks` | None | None | Displays the full planned task list for the session. |
| `/worktrees` | None | None | Lists active task and subagent Git worktrees. |
| `/jobs` | None | None | Opens the **History Inspector** showing running and past background subagents, shell jobs, and system activity. |
| `/trace` | None | None | Toggles opt-in lossless execution tracing and exports traces to SFT or ATIF format. |

## Interactive TUI workflows and shortcuts

### Composer workflows

Use these composer shortcuts inside an interactive session:

- **Local shell escape (`!cmd`).** Prefix a prompt with `!` to run a shell command in the local workspace or remote SSH target. Local shell escapes bypass `plan` mode, redact detected secrets, and inject bounded output into the next turn.
- **File path completion (`@path`).** Type `@` to open the inline completion menu for workspace file paths.
- **Multimodal attachments (`/attach`).** Run `/attach <path> [prompt]`, drop files onto the fullscreen composer, or press `Ctrl+V` or `Alt+V` to paste clipboard images and file paths into the next turn.
- **Turn queue.** Submit follow-up input while a turn is running. Penna holds it in an ordered queue and delivers it at the next turn boundary without aborting active work.
- **Multiline input.** Press `Alt+Enter` or `Ctrl+J` in any terminal. `Shift+Enter` also inserts a newline when the terminal supports the kitty keyboard protocol.

### Key bindings

| Key | Context | Action |
|---|---|---|
| `Shift+Tab` | Composer | Cycles the active permission mode. |
| `Alt+A` | Composer | Opens pending background subagent approval requests. |
| `F2` | Transcript or composer | Toggles native terminal mouse selection mode for drag-to-copy. |
| `F3` | Transcript or composer | Copies the last assistant reply to the clipboard (native backend or OSC 52). |
| `Ctrl+O` | Transcript or composer | Toggles expanded transcript output. |
| `Ctrl+T` | Composer | Toggles the task checklist above the composer. |
| `Ctrl+L` | Anywhere | Clears terminal artifacts and redraws the full screen. |
| `Ctrl+C` | Running or composer | Clears input, cancels the completion menu, interrupts an active turn, or exits when pressed twice while idle. |
| `Ctrl+D` | Composer | Deletes forward when input is non-empty, or exits when empty (press twice in fullscreen mode). |
| `Esc` twice | Idle empty composer | Opens `/rewind`. |
| `?` | Empty composer | Toggles the keyboard shortcuts overlay. |
| `PageUp` or `PageDown` | Anywhere | Scrolls the transcript by one viewport height. |
| `Ctrl+Home` or `Ctrl+End` | Outside text fields | Jumps to the top or bottom of the transcript. |
| `Up` | Empty composer | Recalls the previous submitted prompt from input history. |
| `Down` | Empty composer | Moves focus into the live task dock below the status bar when items exist. |

### Modal panel navigation

Interactive panels (`/settings`, `/model`, `/memory`, `/plugins`, and `/jobs`) use a six-key directional **Slot-Action List** with no single-letter hotkeys:

- `Up` and `Down` move between rows.
- `Left` and `Right` select actions in the focused row's inline action strip.
- `Enter` activates the focused row, creation slot, or action button.
- `Esc` cancels the current subview or closes the panel.

Destructive buttons transform in place into a cancel-default confirmation pair.

## Built-in, deferred, and optional tools

All built-in tools load eagerly on Turn 0 so non-MCP sessions keep `tools[]` immutable for KV-cache prefix hits. **Deferred** loading through `ToolSearch` is reserved for external MCP tools, and `ToolSearch` is automatically omitted when no deferred tools are visible.

### Core tools from `default_tools()`

| Tool | Deferred | Purpose |
|---|---|---|
| `Read` | No | Reads text files, line ranges, Office (including `.docs` fallback) and PDF documents (`%PDF-` magic detection, default 20-page reads with `pages="21-40"` continuation hints), Jupyter notebooks, and images (magic-byte verified base64 attachments). Oversized single lines emit a `[TRUNCATED: ...]` notice. |
| `Write` | No | Creates, overwrites, or deletes workspace files and memory topic files inside configured memory directories. |
| `Edit` | No | Performs exact string replacements with CRLF and LF, trailing-whitespace, quote-folding, optional reindent tolerance, and warm post-edit LSP error diagnostics. |
| `Glob` | No | Finds files by glob pattern sorted newest first, skipping ignored directories and `.env` files. |
| `Grep` | No | Runs regex content search with `content`, `files_with_matches`, and `count` modes. |
| `NotebookEdit` | No | Performs cell-level replace, insert, and delete edits on Jupyter (`.ipynb`) notebooks locally and over SSH. |
| `Bash` | No | Executes shell commands inside the active OS sandbox, or over the SSH remote pipe when `--ssh` is set. |
| `BashOutput` | No | Takes a one-off snapshot of output from a detached background shell job. Do not poll it in a loop with `sleep`; use `Bash(run_in_background=true)` or `Monitor` for event-driven waiting. |
| `Monitor` | No | Streams new stdout lines from a command or background shell job into the active turn (preferred over `sleep` polling loops). |
| `KillShell` | No | Terminates a running background shell job. |
| `WebFetch` | No | Fetches HTTP or HTTPS content within `WEB_FETCH_MAX_BYTES`. |
| `AskUser` | No | Prompts the user with structured questions or choice pickers. |
| `ToolSearch` | No (MCP-only) | Searches and activates deferred MCP tool schemas on demand; automatically omitted when no deferred tools are visible. |
| `WriteArtifact` | No | Creates or updates a versioned session Artifact (plan, spec, design, report, walkthrough, diagram, visual, data, or note) inside the Session Bundle without touching the workspace; allowed in `plan` mode and untrusted workspaces (lead only). |
| `ReadArtifact` | No | Lists session Artifacts or reads a specific Artifact (latest or historical version) across lead and subagents. |
| `ReadSessionArchive` | No | Retrieves original conversation turns from the session WAL after compaction. |
| `SymbolOutline` | No | Extracts AST symbol outlines in local workspaces (omitted in SSH remote mode). |
| `RepoMap` | No | Builds a compact repository symbol map in local workspaces (omitted in SSH remote mode). |
| `LspQuery` | No | Queries an on-demand language server for `definition`, `references`, `hover`, `diagnostics`, or `document_symbols` in local workspaces (omitted in SSH remote mode). |
| `WebSearch` | No | Optional web search tool enabled only when a search provider is configured. |

### `WebSearch` provider configuration

Configure one provider under `webSearch` in user-scoped `~/.penna/settings.json` or through environment variables. Project settings cannot set `webSearch`.

| Provider | Default endpoint | Auth required | Environment variables |
|---|---|---|---|
| `searxng` | None (must set `base_url`) | No | `SEARXNG_URL`, `SEARXNG_BASE_URL` |
| `brave` | `https://api.search.brave.com/res/v1/web/search` | Yes | `BRAVE_API_KEY`, `BRAVE_SEARCH_API_KEY` |
| `tavily` | `https://api.tavily.com/search` | Yes | `TAVILY_API_KEY` |
| `exa` | `https://api.exa.ai/search` | Yes | `EXA_API_KEY` |

Cross-provider override environment variables are `PENNA_SEARCH_PROVIDER`, `PENNA_SEARCH_BASE_URL`, and `PENNA_SEARCH_API_KEY`. Supported JSON fields inside `webSearch` are `provider`, `base_url` (aliases `baseUrl`, `url`, and `endpoint`), `api_key` (alias `apiKey`), `api_key_env` (alias `apiKeyEnv`), and `timeout_s` (aliases `timeoutS` and `timeout`, default `15.0`).

```json
{
	"webSearch": {
		"provider": "searxng",
		"base_url": "http://127.0.0.1:8080",
		"timeout_s": 15.0
	}
}
```

### Runtime-attached and optional tools

| Tool | Source | Purpose |
|---|---|---|
| `Skill` | `attach_project()` | Loads an on-demand skill body and companion metadata from ranked skill sources or plugin packs. |
| `Agent` | `attach_subagents()` | Spawns a foreground or background subagent using built-in or custom named agent definitions. |
| `TaskCreate` | `attach_tasks()` | Creates a tracked task in the session task DAG store. |
| `TaskUpdate` | `attach_tasks()` | Updates task status, ownership, result, or dependencies. |
| `TaskList` | `attach_tasks()` | Lists all tasks in the current session. |
| `TaskGet` | `attach_tasks()` | Reads full details for a single task ID. |
| `EnterPlanMode` | `attach_plan_mode()` | Switches the session into read-only `plan` mode to draft a plan before mutating files. |
| `ExitPlanMode` | `attach_plan_mode()` | Presents the saved plan and requests user approval before leaving `plan` mode. |
| `MergeWorktree` | `attach_worktrees()` | Merges a completed `agent/task-<id>` branch with `git merge --no-ff` after mandatory user approval. |
| `EnterWorktree` | `attach_worktrees()` | Creates and switches into an isolated Git worktree branch locally or over a remote SSH target. |
| `ExitWorktree` | `attach_worktrees()` | Exits the active isolated Git worktree and returns to the primary workspace, keeping or removing the branch. |
| `Browser` | `attach_browser()` | Optional Playwright browser automation tool. Requires `pip install "penna[browser]"` and `playwright install chromium` (omitted from standalone bundles). |
| `ListMcpResources` | `MCPManager` | Deferred tool listing readable resources exposed by connected MCP servers. |
| `ReadMcpResource` | `MCPManager` | Deferred tool reading a single MCP resource URI from a connected server. |
| `mcp__<server>__<tool>` | `MCPManager` | Dynamically registered deferred tools from configured MCP servers. |
