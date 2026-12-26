# Memory, subagents, and worktrees

[繁體中文](memory-and-subagents.zh-TW.md)

This guide explains Penna's repository-scoped memory store, foreground and background subagents, named agent definitions, task DAG tools, and Git worktree isolation.

## Persistent memory store

Penna stores durable repository notes in a single repository-scoped directory shared across Git worktrees of the same repository.

### Storage location and reserved files

Path resolution follows this order in `resolve_stores()` (`src/penna/context/memory/store.py`):

1. `PENNA_MEMORY_PATH_OVERRIDE` environment variable (ignored if defined only in a project `.env` file).
2. User-scoped `autoMemoryDirectory` setting.
3. `<config_dir>/projects/<repo-root-key>/memory` (default).

Each memory store contains markdown topic notes (`type` values: `user`, `feedback`, `project`, or `reference`) and these reserved files:

- `MEMORY.md`: topic index loaded up to `MEMORY_INDEX_MAX_LINES` (`200`) lines and `MEMORY_INDEX_MAX_BYTES` (`25 KB`).
- `.hashes.json`: **Memory Hash Manifest** storing expected SHA-256 digests for every topic file. Penna checks digests before writes to detect conflicts (`MemoryConflictError`) and warns on external edits.
- `.index.lock`, `.consolidation.lock`, `.consolidation.json`: file locks and consolidation state.

### Recall, extraction, and consolidation

Configure memory behavior with these settings keys:

| Key | Default / choices | Behavior |
|---|---|---|
| `auto_memory` | `bool` | Enables or disables loading and writing memory (restart-bound). |
| `memory_recall` | `auto`, `index_only`, `keyword`, `llm` | Controls how relevant topic notes are recalled without mutating the frozen system prefix. |
| `memory_extraction` | `true` | Runs zero-tool background distillation after trusted interactive turns. |
| `memory_extraction_skip_external` | `true` | Skips extraction on slices containing web or MCP external tool output. |

Background extraction batches every `3` turns (`DEFAULT_TURN_BATCH_TURNS`) with a `120.0` second timeout (`MEMORY_EXTRACTION_TIMEOUT_S`), yielding mid-conversation batches on single-slot endpoints. Pre-compaction extraction waits up to `15.0` seconds (`PRE_COMPACT_EXTRACTION_TIMEOUT_S`).

Consolidation is a manual or threshold-gated zero-tool pass that merges overlapping notes and prunes stale entries. Default thresholds in `src/penna/context/memory/extract.py` are `CONSOLIDATION_MIN_TOPICS = 2`, `CONSOLIDATION_INDEX_BUDGET_RATIO = 0.80`, `CONSOLIDATION_COOLDOWN_SECONDS = 86400`, and `CONSOLIDATION_MIN_SESSIONS = 5`.

### Write boundaries and `/memory`

Memory is strictly read-only for subagents, untrusted workspaces, and single-shot `-p` runs. Pass `--allow-memory-write` with `-p` only when you explicitly want non-interactive memory writes in a trusted workspace.

Use `/memory` to open the interactive memory panel, or run subcommands:

- `/memory status`: show store path, limits, and manifest state.
- `/memory list`: list indexed topic notes.
- `/memory show <name>` and `/memory delete <name>`: inspect or remove a topic note.
- `/memory verify`: verify all topic files against `.hashes.json`.
- `/memory rehash`: rebuild `.hashes.json` after intentional manual edits.
- `/memory consolidate`: trigger a consolidation pass now.

## Subagents and named agents

The `Agent` tool spawns a child agent with an isolated context window and tool loop.

- **Foreground subagent**: runs synchronously and blocks the parent tool call until completion.
- **Background subagent**: runs outside the active turn while you keep working. Approval requests enter the **Permission Queue** and open with `/approve` or `Alt+A`.

### Built-in named agents

| Name | Role | Tool and permission ceiling |
|---|---|---|
| `General` (alias `general-purpose`) | Full-tool multi-step worker | Inherits parent tools, skills, memory, and static prefix. |
| `Explore` | Fast read-only codebase investigator | `permissionMode: plan`, `maxTurns: 20`, excludes `Edit`, `Write`, `MergeWorktree`, `Skill`. |
| `Plan` | Read-only architecture planner | `permissionMode: plan`, `maxTurns: 30`, excludes `Edit`, `Write`, `MergeWorktree`. |
| `Worker` | Scoped implementation subagent | Prefers worktree isolation, inherits parent tools, skills, memory, and static prefix. |

### Custom named agent files

Define custom agents as markdown files with frontmatter in:

- `~/.penna/agents/<name>.md` (user scope)
- `.penna/agents/<name>.md` (project scope; overrides user scope with the same name; requires workspace trust)

Supported frontmatter fields from `AGENT_KNOWN_FIELDS`:

| Field | Required | Behavior |
|---|---|---|
| `name` | Yes | Identifier matching `[A-Za-z0-9][\w.-]*`. |
| `description` | Yes | Listed in the `Agent` tool description. |
| `tools` | No | Allowlist (comma-separated or YAML list). Parenthesized suffixes such as `Bash(git status)` are stripped. |
| `disallowedTools` | No | Tools removed from the inherited set. |
| `model` | No | Model node name, tier hint, or `inherit`. |
| `permissionMode` | No | Narrowed against the parent permission mode (cannot widen beyond parent). |
| `maxTurns` | No | Turn cap bounded by the global `subagent_max_turns` setting. |
| `background` | No | Boolean defaulting invocations to background execution. |

List all loaded built-in, user, project, and plugin agents with `/agents`.

## Tasks, worktrees, and history inspector

### Task DAG tools

When `attach_tasks()` is wired, the session uses a file-locked task store with dependency blocking:

- `TaskCreate`: add a new planned task.
- `TaskUpdate`: change status, owner, result, or dependencies.
- `TaskList` and `TaskGet`: inspect all tasks or a single task record.

Toggle the inline task checklist above the composer with `Ctrl+T`. Run `/tasks` to view the full list.

### Git worktree isolation

Tasks and subagents can run in isolated Git worktrees on branches named `agent/task-<worktree_id>` so concurrent edits never collide in the main directory.

- Run `/worktrees` to list active worktrees.
- Call `EnterWorktree` and `ExitWorktree` to switch the lead session into or out of an isolated worktree (locally or over SSH).
- Call `MergeWorktree` with a `worktree_id` (or `taskId`) to merge a completed branch with `git merge --no-ff`. Every merge requires explicit user approval. On conflict, Penna runs `git merge --abort`, leaves the main workspace untouched, and marks any linked task `needs_attention`.

### History inspector (`/jobs`)

Run `/jobs` to open the **History Inspector** modal viewer. It lists active, queued, completed, failed, and cancelled background activity, including background subagents, background shell jobs, and transient system tasks such as memory extraction and precomputed summaries. Press `Enter` on an entry to view its structured transcript cards or shell output.
