# GIGA_Harness Architecture

> Authoritative architecture reference for the 8 concept-aligned subpackages of `agent_harness` (`giga` v0.8.0, 45 domain modules, 12,819 lines).
> Layer boundaries documented here are mechanically enforced by [test_architecture_layers.py](../agent_harness/tests/test_architecture_layers.py).

## 1. Eight Concept-Aligned Subpackages

```mermaid
flowchart TD
    Entry["__main__.py / giga CLI"] --> CLI["cli/ (app, commands, input_layer, render, banner)"]
    CLI --> TUI["tui/ (4-layer terminal React renderer)"]
    CLI --> Runtime["runtime/ (loop, events, hooks, usage)"]
    CLI --> Model["model/ (client, pool, thinking, classifier)"]
    CLI --> Context["context/ (config, settings, prompt, project, compact, session)"]
    CLI --> Permission["permission/ (engine, trust, checkpoint)"]
    CLI --> Task["task/ (store, subagent, team, worktree)"]
    CLI --> Tools["tools/ (files, bash, shell, browser, symbols, mcp, ...)"]
    Task --> Runtime
    Runtime --> Model
    Runtime --> Context
    Runtime --> Permission
    Runtime --> Tools
    Runtime --> Task
    Model --> Runtime
    Model --> Context
    Context --> Runtime
    Permission --> Context
    Permission --> Tools
    Tools --> Task
```

### Enforced Boundary Rules (AST Lint)

- `runtime/`, `model/`, `context/`, `permission/`, `task/`, and `tools/` **must never import** `cli/` or `tui/`.
- `model/`, `context/`, and `permission/` **must never import** `task/`, `cli/`, or `tui/`.
- Top-level package root (`agent_harness/`) contains only `__init__.py` (public library API) and `__main__.py` (CLI entry point).

## 2. Multi-Node Model Pool and Low-Compute Offloading

```mermaid
flowchart LR
    CLI["cli/app.py"] --> Pool["model/pool.py (ModelPool)"]
    Loop["runtime/loop.py"] --> Pool
    Sub["task/subagent.py"] --> Pool
    Team["task/team.py"] --> Pool

    Pool -->|"lead / default (max_concurrency=2)"| N1["Primary GPU Node\nStrata / vLLM / llama.cpp"]
    Pool -->|"optional routing: subagent / classifier / compact"| N2["Low-Compute Node\nOllama / llama.cpp 7B"]
    Pool -.->|"explicit fallback_order on 502/503/504/connect before first event"| N2
```

- Each node in `ModelPool` owns an independent `OpenAIModel` instance and `asyncio.Semaphore` (default `max_concurrency=2`, configurable per node), preventing classifier, compaction, or subagent calls from starving the primary GPU.
- `cli/app.py` binds the classifier node (`pool.for_role("classifier")`), `runtime/loop.py` selects the compaction node (`pool.for_role("compact")`) and invokes `stream_with_fallback("lead", ...)` when `fallback_order` is configured and `ctx.model` is the active lead model.
- `OpenAIModel.probe_backend()` auto-detects `Strata` / `llama.cpp` (`/props`), `vLLM` (`/v1/models` `max_model_len`), and `Ollama` (`/api/tags` + `/api/show`) under a shared deadline with fast-fail on unreachable hosts.
- `repair_tool_json()` and `extract_inline_tool_calls()` recover malformed JSON arguments and `<tool_call>` text blocks emitted by local models.

## 3. Request Execution Lifecycle

```mermaid
sequenceDiagram
    participant U as User (cli/input_layer.py)
    participant A as CLI (cli/app.py)
    participant L as Loop (runtime/loop.py)
    participant M as ModelPool (model/pool.py)
    participant P as Permission & Checkpoint
    participant T as Tools & MCP (tools/)

    U->>A: Prompt / slash command
    A->>L: query(prompt, ctx, session)
    L->>L: UserPromptSubmit hooks + KV-cache static-prefix system prompt
    L->>L: Sliding-window compaction check (context/compact.py)
    L->>M: stream_with_fallback("lead", messages, non-deferred schemas)
    M-->>L: ThinkingDelta / TextDelta / ToolCallStart / Usage
    L->>P: PreToolUse hooks -> PermissionEngine.check_async()
    P->>P: Auto git-tree snapshot before first mutating tool (permission/checkpoint.py)
    L->>T: Parallel read-only batch / sequential mutating tools + syntax diagnostics
    T-->>L: ToolResult (unified diff + [diagnostic] if syntax error)
    L-->>A: Typed Event stream -> cli/render.py + live status line
```

## 4. Subpackage and Module Reference

| Subpackage | Modules | Lines | Responsibility |
|---|---|---|---|
| `runtime/` | `loop.py`, `events.py`, `hooks.py`, `usage.py` | 1,340 | Hand-written async-generator `query()` loop, 28 typed event dataclasses, 10 lifecycle hooks, shared multi-agent token ledger. |
| `model/` | `client.py`, `pool.py`, `thinking.py`, `classifier.py` | 773 | Multi-backend OpenAI streaming client, JSON/inline tool-call recovery, multi-node `ModelPool`, `<think>` splitter, auto-mode LLM classifier. |
| `context/` | `config.py`, `settings.py`, `prompt.py`, `project.py`, `compact.py`, `session.py` | 1,036 | Layered `.env` and `.agent/settings*.json` loader, KV-cache-stable prompt blocks, `AGENTS.md`/`SKILL.md`/`MEMORY.md` loader, 3-layer sliding-window compaction, JSONL sessions. |
| `permission/` | `engine.py`, `trust.py`, `checkpoint.py` | 878 | Six permission modes, allow/ask/deny rules, read-only Bash whitelist, workspace trust gate, non-invasive git-tree `/rewind` checkpointing. |
| `task/` | `store.py`, `subagent.py`, `team.py`, `worktree.py` | 883 | File-locked task dependency graph, one-shot subagents with optional node/tier offloading, long-lived teammates with mailboxes, git worktree isolation. |
| `tools/` | `base.py`, `files.py`, `bash.py`, `shell.py`, `web.py`, `browser.py`, `project.py`, `symbols.py`, `tasks.py`, `worktree.py`, `mcp.py` | 2,386 | 24+ tools, deferred `ToolSearch`, 3-pass fuzzy `Edit` with stale-read guard and syntax diagnostics, AST `SymbolOutline`/`RepoMap`, Playwright browser, MCP stdio + Streamable HTTP/SSE client & manager. |
| `cli/` | `app.py`, `commands.py`, `input_layer.py`, `render.py`, `banner.py` | 2,610 | CLI entrypoint, 31 slash commands (`/model`, `/mcp`, `/plan`, `/build`, `/diff`, `/rewind`, ...), single-reader `InputRouter`, Rich renderer, live status bar, blue G banner. |
| `tui/` | `cell.py`, `components.py`, `diff.py`, `layout.py`, `react.py`, `style.py`, `term.py`, `textwidth.py` | 2,913 | Pure-Python 4-layer terminal React renderer with flexbox layout, hooks, subtree blit cache, and DECSTBM scroll optimization. |

## 5. Disk State Layout

```text
<workdir>/.agent/
├── settings.json           Project permissions, hooks, multi-node models, mcpServers
├── settings.local.json     Machine-local overrides (Always Allow rules, /model, /settings)
├── mcp.json                Optional dedicated MCP stdio / Streamable HTTP server config
├── trust.json              Persisted trusted workspace directories
├── plans/<session_id>.md   Saved /plan artifacts injected into /build
├── sessions/<id>.jsonl     Main, subagent, and teammate transcripts
├── tasks/<list>/<id>.json  File-locked shared task dependency graph
├── mailboxes/<agent>.jsonl Persistent teammate mailbox logs
├── worktrees/task-<id>/    Isolated git worktrees for isolation=worktree tasks
└── memory/MEMORY.md        Project memory index and topic files
```
